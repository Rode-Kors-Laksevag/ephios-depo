from datetime import datetime, time
from functools import reduce
from operator import or_

from django import forms
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, Value
from django.db.models.functions import Concat, Replace
from django.forms import BaseModelFormSet, formset_factory, modelformset_factory
from django.forms.formsets import DELETION_FIELD_NAME
from django.forms.models import inlineformset_factory
from django.forms.utils import from_current_timezone
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_select2.forms import ModelSelect2Widget, Select2MultipleWidget, Select2Widget

from ephios.extra.widgets import CustomDateInput, MarkdownTextarea
from ephios_depot.integrations import (
    get_vehicle_booking_model,
    get_vehicle_model,
    has_vehicles,
    vehicles_installed,
)
from ephios_depot.models import (
    DepotItem,
    DepotOrder,
    DepotRecord,
    Equipment,
    EquipmentContent,
    EquipmentList,
    EquipmentLocation,
    EquipmentLog,
    MaintenancePlan,
    by_shelf,
    hydrate_vehicle_refs,
    vehicle_plans_q,
)
from ephios_depot.notifications import EquipmentRestockNotification, needs_restock
from ephios_depot.repeats import RepeatsField, fit


def order_choices(field, items):
    choices = [(obj.pk, str(obj)) for obj in items]
    field.choices = (
        [("", field.empty_label), *choices] if field.empty_label is not None else choices
    )


def booking_period(form, repeats_field, zone):
    """The start and end of the form's date and time fields, or None when missing or invalid."""
    data = form.cleaned_data
    period = None
    if all(data.get(name) for name in ["start_date", "start_time", "end_date", "end_time"]):
        start = from_current_timezone(datetime.combine(data["start_date"], data["start_time"]))
        end = from_current_timezone(datetime.combine(data["end_date"], data["end_time"]))
        if end > start:
            period = start, end
        else:
            target = "end_date" if form.fields["end_time"].widget.is_hidden else "end_time"
            form.add_error(target, _("The end must be after the start."))
    if period and data.get(repeats_field) is not None:
        try:
            data[repeats_field] = fit(data[repeats_field], period[0].astimezone(zone))
        except ValidationError as error:
            form.add_error(repeats_field, error)
    return period


class SearchDateFilterForm(forms.Form):
    query = forms.CharField(
        label=_("Search"),
        widget=forms.TextInput(attrs={"placeholder": _("Search for…")}),
        required=False,
    )
    date_from = forms.DateField(widget=CustomDateInput, required=False, label=_("Date"))
    date_to = forms.DateField(
        widget=CustomDateInput(attrs={"aria-label": _("To")}), required=False, label=_("To")
    )

    def filter_date(self, queryset, field):
        if self.cleaned_data["date_from"]:
            queryset = queryset.filter(**{f"{field}__gte": self.cleaned_data["date_from"]})
        if self.cleaned_data["date_to"]:
            queryset = queryset.filter(**{f"{field}__lte": self.cleaned_data["date_to"]})
        return queryset


# ---------------------------------------------------------------------------
# Equipment, Storage Locations, Contents & Packing Lists forms
# ---------------------------------------------------------------------------


class EquipmentForm(forms.ModelForm):
    class Meta:
        model = Equipment
        fields = ["title", "location", "amount", "fixed_amount", "min_amount"]

    def __init__(self, *args, user, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if not self.instance.pk:
            self.initial["amount"] = None
        else:
            self.fields["amount"].show_hidden_initial = True
        self.fields["amount"].disabled = self.instance.fixed_amount
        order_choices(self.fields["location"], by_shelf(self.fields["location"].queryset))

    def clean_amount(self):
        amount = self.cleaned_data["amount"]
        shown = self.instance.amount
        if self.instance.pk and (posted := self.data.get(self["amount"].html_initial_name)):
            shown = self.fields["amount"].to_python(posted)
        self.amount_change = amount - shown if self.instance.pk else 0
        if self.amount_change and shown != self.instance.amount:
            raise forms.ValidationError(
                _(
                    "The amount changed to %(amount)s while this page was open. Check it and save again."
                )
                % {"amount": self.instance.amount}
            )
        return amount

    @transaction.atomic
    def save(self, commit=True):
        if not commit:
            return super().save(commit=False)
        if not self.instance.pk:
            equipment = super().save()
            EquipmentLog.objects.create(
                equipment=equipment,
                actor=self.user,
                quantity_delta=equipment.amount,
                quantity_after=equipment.amount,
                notes="Initial amount",
            )
        else:
            super().save(commit=False)
            Equipment.objects.select_for_update().get(pk=self.instance.pk)
            fields = ["title", "location", "fixed_amount", "min_amount"]
            if self.instance.fixed_amount:
                fields.append("amount")
            self.instance.save(update_fields=fields)
            self.instance.refresh_from_db()
            equipment = self.instance
            if self.amount_change:
                equipment.add_amount(
                    self.user, self.amount_change, "Changed when editing the equipment"
                )
                equipment.refresh_from_db()
        owned = equipment.owned_amount
        out = owned - equipment.amount
        before = self.initial
        if needs_restock(owned, equipment.min_amount) and not needs_restock(
            before["amount"] + out if before.get("amount") is not None else None,
            before.get("min_amount"),
        ):
            EquipmentRestockNotification.send(equipment, acting_user=self.user)
        return equipment


class EquipmentContentForm(forms.ModelForm):
    amount = forms.IntegerField(min_value=1, required=False, label=_("Amount"))
    expiry_date = forms.DateField(required=False, label=_("Expiry date"), widget=CustomDateInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance.pk:
            self.initial["amount"] = None


EquipmentContentFormset = inlineformset_factory(
    Equipment,
    EquipmentContent,
    fk_name="piece",
    form=EquipmentContentForm,
    fields=["item", "amount", "expiry_date"],
    extra=0,
)


class BaseEquipmentLocationFormset(BaseModelFormSet):
    def get_queryset(self):
        return by_shelf(super().get_queryset())

    def add_fields(self, form, index):
        super().add_fields(form, index)
        if form.instance.pk:
            del form.fields[DELETION_FIELD_NAME]


EquipmentLocationFormset = modelformset_factory(
    EquipmentLocation,
    formset=BaseEquipmentLocationFormset,
    can_delete=True,
    extra=0,
    fields=["name", "icon"],
)


class PackingContentForm(forms.Form):
    item = forms.ChoiceField(
        label=_("Item"),
        widget=Select2Widget(attrs={"data-placeholder": _("Choose an item")}),
    )
    amount = forms.CharField(label=_("Amount"), max_length=100)

    def __init__(self, *args, choices, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["item"].choices = [("", ""), *choices]


PackingContentFormset = formset_factory(PackingContentForm, extra=0, can_delete=True)


class EquipmentListForm(forms.ModelForm):
    class Meta:
        model = EquipmentList
        fields = ["name", "description"]
        labels = {"name": _("Title")}
        widgets = {"description": MarkdownTextarea}

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        equipment = Equipment.objects.viewable_by(user).with_related()
        ordered = by_shelf(equipment)
        items = (
            list(self.instance.items.filter(equipment__in=equipment)) if self.instance.pk else []
        )
        saved = {item.equipment_id: item.contents for item in items}
        self.content_choices = {}
        choices = []
        for piece in ordered:
            rows = {str(content.pk): content.item for content in piece.contents.all()}
            for content in saved.get(piece.pk, ()):
                rows.setdefault(str(content["id"]), content["item"])
            if rows:
                self.content_choices.update({key: (piece, name) for key, name in rows.items()})
                choices.append((str(piece), list(rows.items())))
        self.sections = []
        for required, title in EquipmentList.SECTIONS:
            prefix = "" if required else "optional_"
            field = f"{prefix}equipment"
            rows = [item for item in items if item.required == required]
            self.fields[field] = forms.ModelMultipleChoiceField(
                queryset=equipment,
                required=False,
                label=_("Equipment"),
                initial=[item.equipment_id for item in rows],
                widget=Select2MultipleWidget,
            )
            order_choices(self.fields[field], ordered)
            initial = [
                {"item": str(content["id"]), "amount": content["amount"]}
                for item in rows
                for content in item.contents
            ]
            contents = (
                PackingContentFormset(
                    self.data if self.is_bound else None,
                    initial=initial,
                    prefix=f"{prefix}contents",
                    form_kwargs={"choices": choices},
                )
                if choices
                else None
            )
            self.sections.append({
                "title": title,
                "required": required,
                "equipment": self[field],
                "contents": contents,
            })

    def clean(self):
        data = super().clean()
        self.selected = {}
        for section in self.sections:
            contents = section["contents"]
            if contents is not None and not contents.is_valid():
                continue
            selected = {equipment.pk: [] for equipment in data.get(section["equipment"].name, [])}
            for row in contents.cleaned_data if contents is not None else []:
                if row and not row.get("DELETE"):
                    equipment, name = self.content_choices[row["item"]]
                    if equipment.pk not in selected:
                        continue
                    selected[equipment.pk].append({
                        "id": int(row["item"]),
                        "item": name,
                        "amount": row["amount"],
                    })
            if self.selected.keys() & selected.keys():
                raise forms.ValidationError(_("Choose each equipment in only one section."))
            self.selected.update({
                equipment_id: {"required": section["required"], "contents": rows}
                for equipment_id, rows in selected.items()
            })
        return data

    def is_valid(self):
        valid = super().is_valid()
        return all([
            valid,
            *(
                section["contents"] is None or section["contents"].is_valid()
                for section in self.sections
            ),
        ])

    def save(self, commit=True):
        equipment_list = super().save(commit)
        if commit:
            items = equipment_list.items
            items.filter(equipment__in=self.fields["equipment"].queryset).exclude(
                equipment_id__in=self.selected
            ).delete()
            for equipment_id, values in self.selected.items():
                items.update_or_create(equipment_id=equipment_id, defaults=values)
        return equipment_list


# ---------------------------------------------------------------------------
# Depot Control, Maintenance, Checkout & Order Filter forms
# ---------------------------------------------------------------------------


def responsible_matches(query):
    """The records whose responsible person's name holds the query, as DepotRecord.responsible."""
    match = Q(drive_id__isnull=True, user__display_name__icontains=query)
    if (VehicleBooking := get_vehicle_booking_model()) is not None:
        drive_ids = list(
            VehicleBooking.objects.filter(current_driver__display_name__icontains=query)
            .values_list("pk", flat=True)
        )
        if drive_ids:
            match |= Q(drive_id__in=drive_ids)
    return match


def car_matches(lookup, value):
    """The records whose car matches the lookup: a drive's vehicle, else the one picked."""
    Vehicle = get_vehicle_model()
    VehicleBooking = get_vehicle_booking_model()
    if Vehicle is None or VehicleBooking is None:
        return Q(pk__in=[])
    vehicle_ids = list(Vehicle.objects.filter(**{lookup: value}).values_list("pk", flat=True))
    if not vehicle_ids:
        return Q(pk__in=[])
    drive_ids = list(
        VehicleBooking.objects.filter(vehicle_id__in=vehicle_ids).values_list("pk", flat=True)
    )
    match = Q(drive_id__isnull=True, vehicle_id__in=vehicle_ids)
    if drive_ids:
        match |= Q(drive_id__in=drive_ids)
    return match


class MaintenanceSettingsForm(forms.ModelForm):
    """A piece's maintenance schedule."""

    start_date = forms.DateField(widget=CustomDateInput, label=_("Start date"))
    start_time = forms.TimeField(widget=forms.HiddenInput, label=_("Start time"))
    end_date = forms.DateField(widget=CustomDateInput, label=_("End date"))
    end_time = forms.TimeField(widget=forms.HiddenInput, label=_("End time"))
    maintenance_repeats = RepeatsField()

    class Meta:
        model = MaintenancePlan
        fields = ["maintenance_title", "maintenance_repeats", "maintenance_description"]
        widgets = {"maintenance_description": forms.Textarea(attrs={"rows": 3})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ("maintenance_title", "maintenance_description"):
            self.fields[name].required = True
        piece, day = self.instance, self.instance.next_due or timezone.localdate()
        start, end = (
            timezone.localtime(moment) if moment else None
            for moment in (piece.maintenance_starts_at, piece.maintenance_ends_at)
        )
        self.initial.update(
            start_date=day,
            start_time=start.time() if start else time.min,
            end_date=day + (end.date() - start.date()) if start else day,
            end_time=end.time() if end else time(23, 59),
        )

    def clean(self):
        data = super().clean()
        zone = timezone.get_current_timezone()
        if period := booking_period(self, "maintenance_repeats", zone):
            data["maintenance_starts_at"], data["maintenance_ends_at"] = period
            data["next_due"] = data["start_date"]
        return data

    @property
    def schedule(self):
        names = list(self._meta.fields)
        if (
            self.instance.pk is None
            or {"start_date", "start_time", "end_date", "end_time"} & set(self.changed_data)
            or (
                self.instance.maintenance_starts_at is None
                and "maintenance_repeats" in self.changed_data
            )
        ):
            names += ["maintenance_starts_at", "maintenance_ends_at", "next_due"]
        return {name: self.cleaned_data[name] for name in names}

    @property
    def snapshot(self):
        return {
            field.name: field.field.widget.format_value(field.value())  # ty: ignore[missing-argument]
            for field in self
        }


class MaintenanceAddForm(MaintenanceSettingsForm):
    equipment = forms.ModelChoiceField(
        label=_("Equipment"),
        queryset=Equipment.objects.none(),
        widget=ModelSelect2Widget(search_fields=["title__icontains", "location__name__icontains"]),
    )

    def __init__(self, *args, equipment, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["equipment"].queryset = equipment.order_by("location__name", "title")


class CheckoutForm(forms.Form):
    """What equipment is taken out for.

    When ephios-vehicles is enabled, a running drive can be picked directly; otherwise
    or when Other is chosen, a typed purpose is entered.
    """

    OTHER = "other"

    purpose = forms.ChoiceField(label=_("Purpose"), choices=[], widget=Select2Widget)
    other_purpose = forms.CharField(label=_("Other purpose"), max_length=100)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.drives = {}
        if has_vehicles() and (VehicleBooking := get_vehicle_booking_model()) is not None:
            self.drives = {
                f"drive-{drive.pk}": drive
                for drive in VehicleBooking.objects.unfinished().select_related("vehicle")
            }
        self.fields["purpose"].choices = [
            ("", "---------"),
            *(
                (key, f"{drive.vehicle or _('Private car')} - {drive.purpose or drive.location}")
                for key, drive in self.drives.items()
            ),
            (self.OTHER, _("Other")),
        ]
        if not self.drives and not self.is_bound:
            self.initial.setdefault("purpose", self.OTHER)
        if self.is_bound and self.data.get(self.add_prefix("purpose")) != self.OTHER:
            self.fields["other_purpose"].required = False
        self.fields["other_purpose"].widget.use_required_attribute = lambda initial: False

    def clean(self):
        data = super().clean()
        choice = data.get("purpose")
        drive = self.drives.get(choice)
        data["vehicle"] = drive.vehicle if drive else None
        if drive:
            data["purpose"] = (drive.purpose or drive.location)[:100]
        elif choice == self.OTHER:
            data["purpose"] = data.get("other_purpose")
        return data


class DepotListFilterForm(SearchDateFilterForm):
    search_type = forms.ChoiceField(
        label=_("Type"),
        required=False,
        choices=[
            ("all", _("All")),
            ("person", _("Person")),
            ("location", _("Location")),
            ("equipment", _("Equipment")),
        ],
    )
    kinds = forms.MultipleChoiceField(
        label=_("Status"),
        required=False,
        widget=forms.SelectMultiple(attrs={"class": "flex-grow-1 h-0"}),
    )

    def scope_match(self, scopes, extra=None):
        if selected := scopes.get(self.cleaned_data["search_type"]):
            return selected
        return (
            reduce(or_, scopes.values(), extra)
            if extra is not None
            else reduce(or_, scopes.values())
        )


class ControlHistoryFilterForm(DepotListFilterForm):
    search_type = None
    piece = forms.CharField(
        required=False,
        widget=forms.TextInput(
            attrs={"placeholder": _("Search for…"), "aria-label": _("Equipment or vehicle")}
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["query"].label = _("Responsible")
        self.fields["kinds"].label = _("Type")
        self.fields["kinds"].choices = DepotRecord.Flow.choices

    def filter_records(self, records):
        if not self.is_valid():
            return records
        data = self.cleaned_data
        if query := data["query"].strip():
            records = records.filter(responsible_matches(query))
        if data["kinds"]:
            records = records.filter(flow__in=data["kinds"])
            if piece := data["piece"].strip():
                in_car = DepotRecord.objects.filter(car_matches("name__icontains", piece))
                name = Concat("equipment__location__name", "equipment__title")
                items = DepotItem.objects.annotate(
                    name=Replace(Replace(name, Value(" ")), Value("-"))
                ).filter(
                    Q(name__icontains=piece.replace(" ", "").replace("-", ""))
                    | Q(returns__record__in=in_car)
                )
                records = records.filter(Q(pk__in=in_car) | Q(pk__in=items.values("record")))
        return self.filter_date(records, "when__date")


class ScheduleFilterForm(DepotListFilterForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["search_type"].choices = [
            (value, label)
            for value, label in self.fields["search_type"].choices
            if value != "person"
        ]
        self.fields["kinds"].choices = [
            ("scheduled", _("Scheduled")),
            ("today", _("Due today")),
            ("overdue", _("Overdue")),
        ]

    def filter_equipment(self, equipment):
        if not self.is_valid():
            return equipment
        data = self.cleaned_data
        if query := data["query"]:
            eq_match = Q(equipment__title__icontains=query)
            if (Vehicle := get_vehicle_model()) is not None:
                eq_match |= vehicle_plans_q(Vehicle.objects.filter(name__icontains=query))
            equipment = equipment.filter(
                self.scope_match({
                    "location": Q(equipment__location__name__icontains=query),
                    "equipment": eq_match,
                })
            )
        if data["kinds"]:
            today = timezone.localdate()
            statuses = {
                "scheduled": Q(next_due__gt=today),
                "today": Q(next_due=today),
                "overdue": Q(next_due__lt=today),
            }
            equipment = equipment.filter(reduce(or_, (statuses[kind] for kind in data["kinds"])))
        return self.filter_date(equipment, "next_due")


class CheckoutFilterForm(DepotListFilterForm):
    def __init__(self, *args, checkouts, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["search_type"].choices = [
            *self.fields["search_type"].choices,
            ("purpose", _("Purpose")),
        ]
        vehicles = {}
        if vehicles_installed():
            for rec in hydrate_vehicle_refs(checkouts):
                if rec.drive_id and rec.drive is not None:
                    vehicles[str(rec.drive.vehicle_id or "private")] = (
                        rec.drive.vehicle.name if rec.drive.vehicle_id else _("Private car")
                    )
                elif rec.vehicle_id and rec.vehicle is not None:
                    vehicles[str(rec.vehicle_id)] = rec.vehicle.name
        self.fields["kinds"].label = _("Assigned to")
        self.fields["kinds"].choices = sorted(vehicles.items(), key=lambda item: str(item[1]))

    def filter_checkouts(self, checkouts):
        if not self.is_valid():
            return checkouts
        data = self.cleaned_data
        if query := data["query"]:
            match = self.scope_match(
                {
                    "person": responsible_matches(query),
                    "purpose": Q(purpose__icontains=query),
                    "location": Q(items__equipment__location__name__icontains=query),
                    "equipment": Q(items__equipment__title__icontains=query),
                },
                extra=car_matches("name__icontains", query),
            )
            checkouts = checkouts.filter(pk__in=checkouts.filter(match).values("pk"))
        if data["kinds"]:
            vehicles = [kind for kind in data["kinds"] if kind != "private"]
            match = car_matches("id__in", vehicles) if vehicles else Q(pk__in=[])
            if (
                "private" in data["kinds"]
                and (VehicleBooking := get_vehicle_booking_model()) is not None
            ):
                private_drive_ids = list(
                    VehicleBooking.objects.filter(vehicle__isnull=True).values_list("pk", flat=True)
                )
                match |= Q(drive_id__in=private_drive_ids)
            checkouts = checkouts.filter(match)
        return self.filter_date(checkouts, "started_at__date")


class EquipmentOrderFilterForm(DepotListFilterForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["kinds"].choices = DepotOrder.Status.choices

    def filter_orders(self, orders):
        if not self.is_valid():
            return orders
        data = self.cleaned_data
        if data["kinds"]:
            orders = orders.filter(status__in=data["kinds"])
        orders = self.filter_date(orders, "started_at__date")
        query = data["query"].casefold()
        if not query:
            return orders
        if data["search_type"] == "person":
            return orders.filter(user__display_name__icontains=query)
        scope = {"location": ["location"], "equipment": ["title"]}.get(data["search_type"])
        matches = []
        for order in orders:
            values = [
                line.get(field, "")
                for line in order.lines
                for field in scope or ("title", "location", "reason")
            ]
            if not scope:
                person = order.user.get_full_name() if order.user else ""
                values += [order.title, order.reference, order.record, person]
            if any(query in str(value or "").casefold() for value in values):
                matches.append(order.pk)
        return orders.filter(pk__in=matches)


class ControlStartForm(forms.Form):
    pieces = forms.ModelMultipleChoiceField(queryset=Equipment.objects.none(), required=False)

    def __init__(self, *args, pieces, vehicles=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["pieces"].queryset = pieces
        if vehicles is not None:
            self.fields["vehicles"] = forms.ModelMultipleChoiceField(
                queryset=vehicles, required=False
            )
        else:
            self.fields["vehicles"] = forms.MultipleChoiceField(choices=(), required=False)

    def clean(self):
        data = super().clean()
        if not data.get("pieces") and not data.get("vehicles"):
            self.add_error("pieces", _("Check the form and try again."))
        return data


class ControlOrderForm(forms.Form):
    reason = forms.CharField(
        label=_("Contents to order"),
        max_length=250,
        widget=forms.Textarea(attrs={"rows": 4, "placeholder": _("What should be ordered?")}),
    )
