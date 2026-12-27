from datetime import time
from functools import reduce
from operator import or_

from django import forms
from django.db.models import Q, Value
from django.db.models.functions import Concat, Replace
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_select2.forms import ModelSelect2Widget, Select2Widget

from ephios.extra.widgets import CustomDateInput
from ephios_depo.models import DepoItem, DepoOrder, DepoRecord, vehicle_plans_q
from ephios_resourcekits.models import Equipment, MaintenancePlan
from ephios_resourcekits.repeats import RepeatsField
from ephios_vehicles.forms import SearchDateFilterForm, booking_period
from ephios_vehicles.models import Vehicle, VehicleBooking


def responsible_matches(query):
    """The records whose responsible person's name holds the query, as DepoRecord.responsible."""
    return Q(drive__current_driver__display_name__icontains=query) | Q(
        drive__isnull=True, user__display_name__icontains=query
    )


def car_matches(lookup, value):
    """The records whose car matches the lookup: a drive's vehicle, else the one picked."""
    return Q(**{f"drive__vehicle__{lookup}": value}) | Q(
        drive__isnull=True, **{f"vehicle__{lookup}": value}
    )


class MaintenanceSettingsForm(forms.ModelForm):
    """A piece's maintenance, set like a vehicle's maintenance booking."""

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
        # The form opens on the day the piece is due next, at the times of its maintenance.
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
        """The fields to save; the period only when one of its fields was changed."""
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
        """The plan as the texts the read-only maintenance block prints."""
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

    A running drive puts its vehicle and purpose on the checkout, or Other takes a typed purpose.
    """

    OTHER = "other"

    purpose = forms.ChoiceField(label=_("Purpose"), choices=[], widget=Select2Widget)
    other_purpose = forms.CharField(label=_("Other purpose"), max_length=100)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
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


class DepoListFilterForm(SearchDateFilterForm):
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
        """Build the Q for the chosen search_type, or OR all scopes when All is selected."""
        if selected := scopes.get(self.cleaned_data["search_type"]):
            return selected
        return (
            reduce(or_, scopes.values(), extra)
            if extra is not None
            else reduce(or_, scopes.values())
        )


class ControlHistoryFilterForm(DepoListFilterForm):
    search_type = None
    # Shown once a type is chosen: a search for the equipment or vehicle of its records.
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
        self.fields["kinds"].choices = DepoRecord.Flow.choices

    def filter_records(self, records):
        """The search matches the person who did a record, the driver for a drive's check out."""
        if not self.is_valid():
            return records
        data = self.cleaned_data
        if query := data["query"].strip():
            records = records.filter(responsible_matches(query))
        if data["kinds"]:
            records = records.filter(flow__in=data["kinds"])
            # Without a type the field is hidden, so what it holds is left out.
            if piece := data["piece"].strip():
                in_car = DepoRecord.objects.filter(car_matches("name__icontains", piece))
                # A piece is named by its shelf and title. Spaces and hyphens are left out,
                # so the vehicle "Unit 51" also finds what is on its shelf "Unit 5-1".
                name = Concat("equipment__location__name", "equipment__title")
                items = DepoItem.objects.annotate(
                    name=Replace(Replace(name, Value(" ")), Value("-"))
                ).filter(
                    # A check in went in the car its pieces came back from.
                    Q(name__icontains=piece.replace(" ", "").replace("-", ""))
                    | Q(returns__record__in=in_car)
                )
                records = records.filter(Q(pk__in=in_car) | Q(pk__in=items.values("record")))
        return self.filter_date(records, "when__date")


class ScheduleFilterForm(DepoListFilterForm):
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
            equipment = equipment.filter(
                self.scope_match({
                    "location": Q(equipment__location__name__icontains=query),
                    "equipment": Q(equipment__title__icontains=query)
                    | vehicle_plans_q(Vehicle.objects.filter(name__icontains=query)),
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


class CheckoutFilterForm(DepoListFilterForm):
    def __init__(self, *args, checkouts, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["search_type"].choices = [
            *self.fields["search_type"].choices,
            ("purpose", _("Purpose")),
        ]
        vehicles = {}
        for drive, drive_vehicle, drive_name, vehicle, name in checkouts.values_list(
            "drive_id", "drive__vehicle_id", "drive__vehicle__name", "vehicle_id", "vehicle__name"
        ):
            if drive:
                vehicles[str(drive_vehicle or "private")] = drive_name or _("Private car")
            elif vehicle:
                vehicles[str(vehicle)] = name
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
            # Keep the contents counts independent of the item that matched the search.
            checkouts = checkouts.filter(pk__in=checkouts.filter(match).values("pk"))
        if data["kinds"]:
            vehicles = [kind for kind in data["kinds"] if kind != "private"]
            match = car_matches("id__in", vehicles)
            if "private" in data["kinds"]:
                match |= Q(drive__isnull=False, drive__vehicle__isnull=True)
            checkouts = checkouts.filter(match)
        return self.filter_date(checkouts, "started_at__date")


class EquipmentOrderFilterForm(DepoListFilterForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["kinds"].choices = DepoOrder.Status.choices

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
    vehicles = forms.ModelMultipleChoiceField(queryset=Vehicle.objects.none(), required=False)

    def __init__(self, *args, pieces, vehicles=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["pieces"].queryset = pieces
        if vehicles is not None:
            self.fields["vehicles"].queryset = vehicles

    def clean(self):
        data = super().clean()
        # A maintenance of vehicles alone ticks no piece.
        if not data.get("pieces") and not data.get("vehicles"):
            self.add_error("pieces", _("Check the form and try again."))
        return data


class ControlOrderForm(forms.Form):
    reason = forms.CharField(
        label=_("Contents to order"),
        max_length=250,
        widget=forms.Textarea(attrs={"rows": 4, "placeholder": _("What should be ordered?")}),
    )
