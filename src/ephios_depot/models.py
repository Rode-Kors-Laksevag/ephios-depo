import re
from collections import Counter
from datetime import date, datetime, time, timedelta

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import MinValueValidator
from django.db import models, transaction
from django.forms import CharField, IntegerField
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from recurrence.fields import RecurrenceField

from ephios.modellogging.log import (
    ModelFieldsLogConfig,
    add_log_recorder,
    dont_log,
    register_model_for_logging,
    update_log,
)
from ephios.modellogging.recorders import DerivedFieldsLogRecorder, InstanceActionType
from ephios_depot import repeats
from ephios_depot.dynamic_preferences_registry import DepotDeviationType
from ephios_depot.integrations import (
    documents_installed,
    get_deviation_model,
    get_vehicle_booking_model,
    get_vehicle_model,
    has_deviations,
    has_documents,
    vehicle_content_type,
    vehicle_content_type_id,
)
from ephios_depot.notifications import EquipmentShortfallNotification

# Session key for the checkout purpose while equipment is selected.
CHECKOUT_SESSION_KEY = "depot_checkout"

# Locks are taken in the order user, vehicle, drive, record, equipment (lowest id first).


def _document_link_log_recorders(equipment):
    if not has_documents() or not hasattr(Equipment, "document_links"):
        return []
    try:
        from ephios_documents.models import DocumentLinkLogRecorder
    except ImportError:
        return []
    return [DocumentLinkLogRecorder(Equipment.document_links.field)]


def natural_key(name):
    """Order shelf places the way they are read: "A-2" comes before "A-10"."""
    return [
        (1, int(part), "") if part.isdigit() else (0, 0, part)
        for part in re.split(r"(\d+)", str(name or ""))
        if part
    ]


def shelf_order(piece):
    if piece.is_location:
        return natural_key(piece.name), piece.pk or 0, ""
    return natural_key(piece.location.name if piece.location_id else ""), piece.location_id or 0, piece.title


def by_shelf(equipment):
    return sorted(equipment, key=shelf_order)


def reports_deviations():
    """Whether runs and check outs report deviations: only while ephios_deviations is installed and on."""
    return has_deviations()


def plan_vehicle_id(plan):
    """The vehicle pk if ``plan`` targets a Vehicle via GenericForeignKey, else None."""
    vct_id = vehicle_content_type_id()
    if (
        vct_id is not None
        and plan.target_object_id is not None
        and plan.target_content_type_id == vct_id
    ):
        return plan.target_object_id
    return None


def vehicle_plans_q(vehicles=None):
    """Q matching MaintenancePlans whose generic target is a Vehicle (or one of ``vehicles``)."""
    vct = vehicle_content_type()
    if vct is None:
        return models.Q(pk__in=[])
    base = models.Q(target_content_type=vct)
    if vehicles is None:
        return base & models.Q(target_object_id__isnull=False)
    if isinstance(vehicles, models.QuerySet):
        return base & models.Q(target_object_id__in=vehicles.values("pk"))
    Vehicle = get_vehicle_model()
    ids = [v.pk if (Vehicle is not None and isinstance(v, Vehicle)) else v for v in vehicles]
    if not ids:
        return models.Q(pk__in=[])
    return base & models.Q(target_object_id__in=ids)


def hydrate_vehicle_refs(records):
    """Bulk-load optional drive and vehicle objects for an iterable of DepotRecord instances."""
    records = list(records)
    if not records:
        return records
    Vehicle = get_vehicle_model()
    VehicleBooking = get_vehicle_booking_model()
    drive_ids = {r.drive_id for r in records if r.drive_id}
    vehicle_ids = {r.vehicle_id for r in records if r.vehicle_id}
    drives = (
        VehicleBooking.objects.select_related("vehicle", "current_driver").in_bulk(drive_ids)
        if drive_ids and VehicleBooking is not None
        else {}
    )
    vehicles = Vehicle.objects.in_bulk(vehicle_ids) if vehicle_ids and Vehicle is not None else {}
    for r in records:
        r._drive_cache = drives.get(r.drive_id) if r.drive_id else None
        r._vehicle_cache = vehicles.get(r.vehicle_id) if r.vehicle_id else None
    return records


def hydrate_workorder_vehicles(orders):
    """Bulk-load optional vehicle objects for an iterable of WorkOrder instances."""
    orders = list(orders)
    if not orders:
        return orders
    Vehicle = get_vehicle_model()
    vehicle_ids = {o.vehicle_id for o in orders if o.vehicle_id}
    vehicles = Vehicle.objects.in_bulk(vehicle_ids) if vehicle_ids and Vehicle is not None else {}
    for o in orders:
        o._vehicle_cache = vehicles.get(o.vehicle_id) if o.vehicle_id else None
    return orders


# ---------------------------------------------------------------------------
# Equipment inventory, storage locations, contents, and packing lists
# ---------------------------------------------------------------------------


class EquipmentLocationQuerySet(models.QuerySet):
    def viewable_by(self, user):
        return self if user.has_perm("depot.view_equipment_location") else self.none()


class EquipmentQuerySet(models.QuerySet):
    def viewable_by(self, user):
        return self if user.has_perm("depot.view_equipment") else self.none()

    def changeable_by(self, user):
        return self if user.has_perm("depot.change_equipment") else self.none()

    def with_related(self):
        return self.select_related("location").prefetch_related("contents")


class EquipmentManager(models.Manager.from_queryset(EquipmentQuerySet)):
    def get_queryset(self):
        return super().get_queryset().filter(is_location=self.model.IS_LOCATION)


class Equipment(models.Model):
    """A piece of equipment, or with is_location set a shelf place, which EquipmentLocation shows."""

    IS_LOCATION = False

    title = models.CharField(max_length=100, verbose_name=_("Title"))
    location = models.ForeignKey(
        "EquipmentLocation",
        on_delete=models.PROTECT,
        null=True,
        db_index=False,
        verbose_name=_("Location"),
    )
    is_location = models.BooleanField(default=False, editable=False)
    name = models.CharField(max_length=50, verbose_name=_("Name"))
    icon = models.CharField(
        max_length=50, default="box", verbose_name=_("Icon"), help_text="FontAwesome icon name"
    )
    # Stock may go below zero: a checkout that finds too little is recorded, not refused.
    amount = models.IntegerField(default=1, verbose_name=_("Amount"))
    fixed_amount = models.BooleanField(default=False, verbose_name=_("Disable inventory tracking"))
    min_amount = models.PositiveIntegerField(
        null=True, blank=True, verbose_name=_("Minimum amount")
    )
    if documents_installed():
        document_links = GenericRelation("documents.DocumentLink", related_query_name="equipment")

    objects = EquipmentManager()

    def __str__(self):
        return f"{self.location} {self.title}" if self.location_id else str(self.title)

    class Meta:
        verbose_name = _("Equipment")
        verbose_name_plural = _("Equipment")
        indexes = [models.Index(fields=["location"], name="equipment_location_idx")]

    def save(self, *args, **kwargs):
        self.is_location = self.IS_LOCATION
        return super().save(*args, **kwargs)

    def get_absolute_url(self):
        if self.is_location:
            return reverse("depot:equipment_locations")
        return reverse("depot:equipment_detail", args=[self.pk])

    def may_change(self, user):
        return user.has_perm("depot.change_equipment")

    @property
    def owned_amount(self):
        """What the depot has: the shelf and the pieces a checkout has out."""
        if self.fixed_amount:
            return float("inf")
        return self.amount + DepotItem.objects.out().filter(equipment=self).count()

    @transaction.atomic
    def add_amount(
        self,
        user,
        delta,
        notes,
        *,
        allow_reserved_shortfall=False,
        authorised=False,
    ):
        """Move the amount by delta, reading it under the lock so two movers cannot race."""
        equipment = Equipment.objects.select_for_update().get(pk=self.pk)
        amount = equipment.amount if equipment.fixed_amount else equipment.amount + delta
        if not authorised and not user.has_perm("depot.change_equipment"):
            raise PermissionDenied
        owned = equipment.owned_amount - equipment.amount + amount
        shortfall = max(0, -owned)
        if shortfall and amount < equipment.amount and not allow_reserved_shortfall:
            raise ValidationError(
                gettext("This amount would leave too little equipment for existing bookings.")
            )
        delta = amount - equipment.amount
        if not delta:
            return None, shortfall
        equipment.amount = amount
        equipment.save(update_fields=["amount"])
        entry = EquipmentLog.objects.create(
            equipment=equipment,
            actor=user,
            quantity_delta=delta,
            quantity_after=amount,
            notes=notes,
        )
        return entry, shortfall


EquipmentLocationManager = EquipmentManager.from_queryset(EquipmentLocationQuerySet)


class EquipmentLocation(Equipment):
    IS_LOCATION = True

    objects = EquipmentLocationManager()

    def __str__(self):
        return self.name

    def may_change(self, user):
        return user.has_perm("depot.change_equipment_location")

    class Meta:
        proxy = True
        permissions = [
            ("view_equipment_location", _("Can view equipment locations")),
            ("add_equipment_location", _("Can add equipment locations")),
            ("change_equipment_location", _("Can change equipment locations")),
            ("delete_equipment_location", _("Can delete equipment locations")),
        ]
        verbose_name = _("Location")
        verbose_name_plural = _("Locations")


register_model_for_logging(EquipmentLocation, ModelFieldsLogConfig())

register_model_for_logging(
    Equipment,
    ModelFieldsLogConfig(
        unlogged_fields=["id", "amount"],
        initial_recorders_func=_document_link_log_recorders,
    ),
)


class MaintenancePlan(models.Model):
    """A maintenance schedule for a piece of equipment or an optional generic target model."""

    equipment = models.ForeignKey(
        Equipment,
        on_delete=models.CASCADE,
        related_name="maintenance_plans",
        null=True,
        blank=True,
        db_index=False,
    )
    target_content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        related_name="+",
        null=True,
        blank=True,
        db_index=False,
    )
    target_object_id = models.PositiveIntegerField(null=True, blank=True)
    target = GenericForeignKey("target_content_type", "target_object_id")
    next_due = models.DateField(null=True, blank=True, verbose_name=_("Next maintenance"))
    enabled = models.BooleanField(default=False, verbose_name=_("Scheduled maintenance"))
    maintenance_title = models.CharField(max_length=200, blank=True, verbose_name=_("Title"))
    maintenance_starts_at = models.DateTimeField(null=True, blank=True, verbose_name=_("Start"))
    maintenance_ends_at = models.DateTimeField(null=True, blank=True, verbose_name=_("End"))
    maintenance_repeats = RecurrenceField(blank=True, verbose_name=_("Repeats"))
    maintenance_description = models.TextField(blank=True, verbose_name=_("Description"))

    class Meta:
        verbose_name = _("Maintenance")
        indexes = [
            models.Index(fields=["equipment"], name="maintenanceplan_equipment_idx"),
            models.Index(
                fields=["target_content_type", "target_object_id"],
                name="maintenanceplan_target_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    equipment__isnull=False,
                    target_content_type__isnull=True,
                    target_object_id__isnull=True,
                )
                | models.Q(
                    equipment__isnull=True,
                    target_content_type__isnull=False,
                    target_object_id__isnull=False,
                ),
                name="maintenanceplan_one_subject",
            )
        ]

    def __str__(self):
        return self.maintenance_title or str(self.subject)

    @property
    def is_vehicle(self):
        return self.equipment_id is None and plan_vehicle_id(self) is not None

    @property
    def subject(self):
        return self.equipment if self.equipment_id is not None else self.target

    @property
    def subject_id(self):
        return self.equipment_id if self.equipment_id is not None else self.target_object_id


def plan_subject(plan):
    if plan.equipment_id is not None:
        return Equipment, plan.equipment_id
    if plan.target_content_type_id is not None:
        model = plan.target_content_type.model_class()
        if model is not None:
            return model, plan.target_object_id
    return MaintenancePlan, plan.pk


register_model_for_logging(
    MaintenancePlan,
    ModelFieldsLogConfig(
        unlogged_fields=[
            "id",
            "equipment",
            "target_content_type",
            "target_object_id",
            "target",
            "maintenance_repeats",
        ],
        initial_recorders_func=lambda plan: [
            repeats.RepeatsLogRecorder(MaintenancePlan._meta.get_field("maintenance_repeats"))
        ],
        attach_to_func=plan_subject,
    ),
)


@dont_log
class EquipmentLog(models.Model):
    equipment = models.ForeignKey(
        Equipment, on_delete=models.PROTECT, related_name="history", db_index=False
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        db_index=False,
    )
    quantity_delta = models.IntegerField(default=0)
    quantity_after = models.IntegerField(null=True, blank=True)
    notes = models.TextField()
    recorded_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-recorded_at", "-pk"]
        indexes = [
            models.Index(fields=["equipment", "recorded_at"], name="equipment_log_equipment_time"),
            models.Index(fields=["equipment"], name="equipment_log_equipment_idx"),
            models.Index(fields=["actor"], name="equipment_log_actor_idx"),
        ]


class EquipmentListQuerySet(models.QuerySet):
    def viewable_by(self, user):
        return self if user.has_perm("depot.view_equipment_list") else self.none()


class EquipmentListManager(models.Manager.from_queryset(EquipmentListQuerySet)):
    def get_queryset(self):
        return super().get_queryset().filter(kind=self.model.KIND)


class EquipmentList(models.Model):
    """A packing list, an item on one, or a content line of a piece of equipment."""

    PACKING, ITEM, CONTENT = "packing", "item", "content"
    KIND = PACKING
    SECTIONS = (
        (True, _("Required equipment")),
        (False, _("Consider bringing")),
    )

    name = models.CharField(max_length=100)
    description = models.TextField(blank=True, default="", verbose_name=_("Description"))
    kind = models.CharField(
        max_length=12,
        choices=[(PACKING, "Packing list"), (ITEM, "Packing list item"), (CONTENT, "Content")],
    )
    equipment_list = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        related_name="items",
        null=True,
        db_index=False,
    )
    equipment = models.ForeignKey(
        Equipment,
        on_delete=models.PROTECT,
        related_name="list_items",
        null=True,
        db_index=False,
    )
    checked = models.BooleanField(default=False)
    contents = models.JSONField(default=list, blank=True)
    required = models.BooleanField(default=True)
    piece = models.ForeignKey(
        Equipment,
        on_delete=models.CASCADE,
        related_name="contents",
        null=True,
        db_index=False,
    )
    item = models.CharField(max_length=100, verbose_name=_("Item"))
    amount = models.PositiveIntegerField(
        default=1,
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
        verbose_name=_("Amount"),
    )
    expiry_date = models.DateField(null=True, blank=True, verbose_name=_("Expiry date"))

    objects = EquipmentListManager()
    rows = models.Manager()

    class Meta:
        verbose_name = _("Packing list")
        verbose_name_plural = _("Packing lists")
        permissions = [
            ("view_equipment_list", _("Can view packing plans")),
            ("add_equipment_list", _("Can add packing plans")),
            ("change_equipment_list", _("Can change packing plans")),
            ("delete_equipment_list", _("Can delete packing plans")),
        ]
        default_manager_name = "rows"
        ordering = ["name", "pk"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(kind__in=["packing", "item", "content"]),
                name="equipment_list_kind_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(amount__gte=1), name="equipment_content_positive_amount"
            ),
            models.UniqueConstraint(
                fields=["equipment_list", "equipment"], name="unique_equipment_list_equipment"
            ),
        ]
        indexes = [
            models.Index(fields=["equipment_list"], name="list_item_equipment_list_idx"),
            models.Index(fields=["equipment"], name="list_item_equipment_idx"),
            models.Index(fields=["piece"], name="content_equipment_idx"),
        ]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        if self.kind == self.ITEM and self.equipment_list_id:
            return reverse("depot:equipmentlist_detail", args=[self.equipment_list_id])
        if self.kind == self.CONTENT and self.piece_id:
            return reverse("depot:equipment_detail", args=[self.piece_id])
        return reverse("depot:equipmentlist_detail", args=[self.pk])

    def save(self, *args, **kwargs):
        if self.equipment_list_id:
            self.kind = self.ITEM
        elif self.piece_id:
            self.kind = self.CONTENT
        else:
            self.kind = self.PACKING
        return super().save(*args, **kwargs)


register_model_for_logging(EquipmentList, ModelFieldsLogConfig())


class EquipmentListItem(EquipmentList):
    KIND = EquipmentList.ITEM

    objects = EquipmentListManager()

    class Meta:
        proxy = True
        default_permissions = ()

    def __str__(self):
        return f"{self.equipment_list}: {self.equipment}"


register_model_for_logging(
    EquipmentListItem,
    ModelFieldsLogConfig(
        unlogged_fields=["id", "checked"],
        attach_to_func=lambda item: (EquipmentList, item.equipment_list_id),
    ),
)


class EquipmentContent(EquipmentList):
    KIND = EquipmentList.CONTENT

    objects = EquipmentListManager()

    class Meta:
        proxy = True
        default_permissions = ()
        ordering = ["pk"]

    def __str__(self):
        amount = f" × {self.amount}" if self.amount is not None else ""
        return f"{self.item}{amount} · {self.expiry_date or '-'}"


register_model_for_logging(EquipmentContent, ModelFieldsLogConfig())


def use_current_names(groups):
    """Rename the saved content lines in each group to their content's current name."""
    lines = [line for group in groups for line in group]
    names = dict(
        EquipmentContent.objects.filter(pk__in=[line["id"] for line in lines]).values_list(
            "pk", "item"
        )
    )
    for line in lines:
        line["item"] = names.get(line["id"], line["item"])


# ---------------------------------------------------------------------------
# Depot control, check-out/check-in, equipment orders, and work orders
# ---------------------------------------------------------------------------


def open_deviations_for(user, *, equipment=None, vehicle=None):
    """Open deviations visible to ``user`` for an equipment piece or vehicle, or None when deviations is off."""
    if not reports_deviations():
        return None
    Deviation = get_deviation_model()
    if Deviation is None:
        return None
    qs = Deviation.objects.viewable_by(user).open()
    if equipment is not None:
        linked = DepotDeviationLink.objects.filter(equipment=equipment).values("deviation_id")
        return qs.filter(
            models.Q(
                subject_content_type=ContentType.objects.get_for_model(Equipment),
                subject_object_id=equipment.pk,
            )
            | models.Q(pk__in=linked)
        ).distinct()
    if vehicle is not None:
        vct = vehicle_content_type()
        linked = DepotDeviationLink.objects.filter(vehicle_id=vehicle.pk).values("deviation_id")
        match = models.Q(pk__in=linked)
        if vct is not None:
            match |= models.Q(subject_content_type=vct, subject_object_id=vehicle.pk)
        return qs.filter(match).distinct()
    return qs


def log_run(deviation, record):
    """Name the run in the history entry the deviation's next save or deletion writes."""
    add_log_recorder(deviation, DerivedFieldsLogRecorder(lambda __: {_("Depot record"): record}))


def next_maintenance(piece):
    """The next repeat after today and after the day the piece was due."""
    if not piece.maintenance_repeats or piece.maintenance_starts_at is None:
        return None
    day = max(timezone.localdate(), piece.next_due or date.min)
    following = repeats.next_after(
        piece.maintenance_repeats,
        timezone.localtime(piece.maintenance_starts_at),
        timezone.make_aware(datetime.combine(day, time.max)),
    )
    return following and timezone.localtime(following).date()


def plans_by_shelf(plans):
    """The plans of the pieces by shelf, then those of the vehicles by name."""
    return sorted(
        plans,
        key=lambda plan: (
            (False, shelf_order(plan.equipment))
            if plan.equipment_id
            else (True, str(plan.target or ""))
        ),
    )


def run_plans(equipment, picked, vehicles=()):
    """The plan a maintenance serves on each piece or vehicle: the one picked, else the soonest due."""
    match = models.Q(equipment__in=equipment)
    if vehicles:
        match |= vehicle_plans_q(vehicles)
    plans = MaintenancePlan.objects.filter(match, enabled=True)
    chosen = {}
    for plan in sorted(
        plans, key=lambda plan: (plan.pk not in picked, plan.next_due or date.max, plan.pk)
    ):
        chosen.setdefault((plan.equipment_id is None, plan.subject_id), plan)
    return chosen


def merged_contents(pairs):
    """Each piece's content lines from (piece, lines) pairs, a line listed twice kept once."""
    merged = {}
    for pk, contents in pairs:
        lines = merged.setdefault(pk, [])
        lines += [content for content in contents if content not in lines]
    return merged


def tone(ok, ordered, reported, finding=False):
    """A depot card's icon colour on every page: an order and a deviation split it, else red, yellow or green."""
    if ordered and reported:
        return "split"
    if reported:
        return "danger"
    if ordered or finding:
        return "warning"
    return "success" if ok else ""


class DepotRecordQuerySet(models.QuerySet):
    def active(self):
        return self.filter(completed_at__isnull=True)

    def emptied(self):
        return self.active().filter(
            items=None, deviation_links=None, order_items=[], vehicle_id__isnull=True
        )

    def open_for(self, user, flow):
        return self.active().filter(flow=flow, user=user)

    def returnable(self):
        qs = self.filter(flow=DepotRecord.Flow.CHECK_OUT)
        VehicleBooking = get_vehicle_booking_model()
        if VehicleBooking is None:
            return qs.filter(drive_id__isnull=True)
        unfinished = list(VehicleBooking.objects.unfinished().values_list("pk", flat=True))
        if not unfinished:
            return qs
        return qs.exclude(drive_id__in=unfinished)

    def with_people(self):
        return self.select_related("user")

    def with_counts(self):
        done = models.Q(items__checked_in_at__isnull=False) | models.Q(completed_at__isnull=False)
        return self.annotate(
            total=models.Count("items", distinct=True),
            returned=models.Count("items", filter=done, distinct=True),
        ).order_by(*self.model._meta.ordering)

    def viewable_by(self, user):
        if user.has_perm("depot.view_equipment"):
            return self
        return self.filter(results={})


class DepotRecordManager(models.Manager.from_queryset(DepotRecordQuerySet)):
    def get_queryset(self):
        return super().get_queryset().exclude(flow=DepotRecord.ORDER)

    def open_for_drive(self, user, drive):
        purpose = (drive.purpose or drive.location)[:100]
        record, __ = self.get_or_create(
            drive_id=drive.pk,
            defaults={"flow": DepotRecord.Flow.CHECK_OUT, "purpose": purpose, "user": user},
        )
        record._drive_cache = drive
        return record

    def packed_ids(self, drive):
        return set(
            DepotItem.objects
            .out()
            .filter(record__drive_id=drive.pk)
            .values_list("equipment_id", flat=True)
        )

    def set_packed(self, drive, equipment_ids):
        new = set(equipment_ids) - self.packed_ids(drive)
        if not new:
            return
        plans = EquipmentList.objects.filter(pk__in=drive.plan_ids())
        checkout = self.open_for_drive(drive.current_driver, drive)
        checkout.take(drive.current_driver, new, plans)

    @transaction.atomic
    def start_run(self, user, flow, equipment, checkouts=(), plans=(), vehicle=None):
        if not user.has_perm("depot.manage_equipment"):
            raise PermissionDenied
        permitted = self.returnable().filter(pk__in=checkouts)
        if set(checkouts) - set(permitted.values_list("pk", flat=True)):
            raise PermissionDenied
        self.emptied().filter(user=user, flow=flow).delete()
        run = self.create(
            user=user,
            flow=flow,
            plans=list(plans),
            vehicle_id=vehicle.pk if vehicle is not None else None,
        )
        if vehicle is not None:
            run._vehicle_cache = vehicle
        if flow == DepotRecord.Flow.MAINTENANCE:
            served = run_plans(equipment, run.plans, [vehicle] if vehicle else ())
            waiting = WorkOrder.objects.open().filter(record__user=None)
            waiting.filter(plan__in=served.values()).update(record=run)
        piece_ids = [piece.pk for piece in equipment]
        out = list(DepotItem.objects.out().filter(record__in=checkouts, equipment__in=piece_ids))
        counted = set(piece_ids) - {taken.equipment_id for taken in out}
        DepotItem.objects.bulk_create([
            *(
                DepotItem(record=run, equipment_id=taken.equipment_id, returns=taken)
                for taken in out
            ),
            *(DepotItem(record=run, equipment_id=pk) for pk in sorted(counted)),
        ])
        return run

    def report_short(self, user, short, checkout, names):
        if not short or not reports_deviations():
            return
        Deviation = get_deviation_model()
        if Deviation is None:
            return
        cause = checkout.drive or checkout
        pieces = Equipment.objects.in_bulk(short)
        piece_list = list(pieces.values())
        made = _("Made automatically by checkout")
        lines = {pk: _("%(count)d short") % {"count": count} for pk, count in short.items()}
        notes = [f"{_('Packing lists')}: {names}"] if names else []
        description = "\n".join([
            *(f"{pieces[pk]}: {line}" for pk, line in lines.items()),
            *notes,
            f"{made}: {cause}",
        ])
        subject = piece_list[0] if len(piece_list) == 1 else None
        reference = ", ".join(str(piece) for piece in piece_list)[:255]
        deviation = Deviation.report(
            user,
            _("Stock short after checkout – %(cause)s") % {"cause": cause},
            description,
            subject=subject,
            reference=reference,
            type=DepotDeviationType.get_value(),
        )
        DepotDeviationLink.objects.bulk_create(
            DepotDeviationLink(record=checkout, deviation_id=deviation.pk, equipment=piece)
            for piece in piece_list
        )
        if EquipmentShortfallNotification is not None:
            EquipmentShortfallNotification.send(deviation, acting_user=user)


class OrderStatus(models.TextChoices):
    REQUESTED = "requested", _("Requested")
    APPROVED = "approved", _("Approved")
    REJECTED = "rejected", _("Rejected")
    RECEIVED = "received", _("Received")


class DepotRecord(models.Model):
    ORDER = "order"

    class Flow(models.TextChoices):
        CHECK_IN = "check_in", _("Check in")
        CHECK_OUT = "check_out", _("Check out")
        CONTROL = "control", _("Depot Control")
        MAINTENANCE = "maintenance", _("Maintenance")

        @property
        def route(self):
            return {"check_in": "depot:checkin_", "maintenance": "depot:maintenance_"}.get(
                self.value, "depot:"
            )

    flow = models.CharField(
        max_length=12, choices=Flow, default=Flow.CONTROL, verbose_name=_("Type")
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="depot_records",
        verbose_name=_("Responsible"),
    )
    # Optional ephios-vehicles integration IDs (decoupled so depot installs standalone on stock ephios).
    drive_id = models.PositiveBigIntegerField(null=True, blank=True, verbose_name=_("Drive"))
    vehicle_id = models.PositiveBigIntegerField(null=True, blank=True, verbose_name=_("Vehicle"))
    purpose = models.CharField(max_length=100, blank=True, verbose_name=_("Purpose"))
    started_at = models.DateTimeField(default=timezone.now, verbose_name=_("Started"))
    completed_at = models.DateTimeField(null=True, blank=True, verbose_name=_("Completed"))
    summary = models.TextField(blank=True)
    results = models.JSONField(default=dict)
    order_items = models.JSONField(default=list)
    next_dates = models.JSONField(default=dict)
    notes = models.JSONField(default=dict)
    plans = models.JSONField(default=list)
    status = models.CharField(
        max_length=10, choices=OrderStatus, blank=True, verbose_name=_("Status")
    )
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="+",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    lines = models.JSONField(default=list)
    record = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="+",
        verbose_name=_("Record"),
    )

    objects = DepotRecordManager()

    def __init__(self, *args, **kwargs):
        drive = kwargs.pop("drive", None)
        vehicle = kwargs.pop("vehicle", None)
        if drive is not None and "drive_id" not in kwargs:
            kwargs["drive_id"] = drive.pk
        if vehicle is not None and "vehicle_id" not in kwargs:
            kwargs["vehicle_id"] = vehicle.pk
        super().__init__(*args, **kwargs)
        if drive is not None:
            self._drive_cache = drive
        if vehicle is not None:
            self._vehicle_cache = vehicle

    @classmethod
    def active_for(cls, user, flow=Flow.CONTROL):
        return cls.objects.open_for(user, flow).first()

    class Meta:
        permissions = [
            ("manage_equipment", _("Can perform a depot control")),
        ]
        ordering = ["-started_at", "-pk"]
        verbose_name = _("Depot record")
        verbose_name_plural = _("Depot records")
        constraints = [
            models.UniqueConstraint(
                fields=["user", "flow"],
                name="depotcontrol_one_open_run",
                condition=models.Q(completed_at__isnull=True)
                & ~models.Q(flow__in=["check_out", "order", "maintenance"]),
            ),
            models.UniqueConstraint(
                fields=["drive_id"],
                name="depotcontrol_one_per_drive",
                condition=models.Q(drive_id__isnull=False),
            ),
        ]
        indexes = [
            models.Index(fields=["flow", "completed_at"], name="depotcontrol_flow_idx"),
            models.Index(fields=["record"], name="depotcontrol_record_idx"),
            models.Index(fields=["user"], name="depotcontrol_user_idx"),
            models.Index(fields=["vehicle_id"], name="depotcontrol_vehicle_idx"),
        ]

    def __str__(self):
        return self.purpose or self.reference

    @property
    def drive(self):
        if not self.drive_id:
            return None
        if hasattr(self, "_drive_cache"):
            return self._drive_cache
        VehicleBooking = get_vehicle_booking_model()
        if VehicleBooking is None:
            self._drive_cache = None
            return None
        self._drive_cache = (
            VehicleBooking.objects.select_related("vehicle", "current_driver")
            .filter(pk=self.drive_id)
            .first()
        )
        return self._drive_cache

    @drive.setter
    def drive(self, value):
        self.drive_id = value.pk if value is not None else None
        self._drive_cache = value

    @property
    def vehicle(self):
        if not self.vehicle_id:
            return None
        if hasattr(self, "_vehicle_cache"):
            return self._vehicle_cache
        Vehicle = get_vehicle_model()
        if Vehicle is None:
            self._vehicle_cache = None
            return None
        self._vehicle_cache = Vehicle.objects.filter(pk=self.vehicle_id).first()
        return self._vehicle_cache

    @vehicle.setter
    def vehicle(self, value):
        self.vehicle_id = value.pk if value is not None else None
        self._vehicle_cache = value

    @property
    def equipment(self):
        return Equipment.objects.filter(pk__in=self.items.values("equipment"))

    @property
    def orders(self):
        return DepotOrder.objects.filter(record=self)

    @property
    def reference(self):
        return f"EI-{self.pk:03d}"

    @property
    def count_icon(self):
        return {
            self.Flow.CHECK_OUT: "dolly",
            self.Flow.CHECK_IN: "dolly fa-flip-horizontal",
        }.get(self.flow, "clipboard-check")

    @property
    def returned_count(self):
        return getattr(self, "returned", None) if self.flow == self.Flow.CHECK_IN else None

    @property
    def is_returnable(self):
        if not self.drive_id:
            return True
        drive = self.drive
        return drive is None or bool(drive.closed_at)

    @property
    def car(self):
        if self.drive_id:
            drive = self.drive
            if drive is not None:
                return drive.vehicle or _("Private car")
            return None
        if self.flow == self.Flow.CHECK_IN:
            returned = (item.returns.record.car for item in self.items.all() if item.returns_id)
            return next(filter(None, returned), None)
        return self.vehicle

    @property
    def on_vehicle(self):
        return self.flow == self.Flow.MAINTENANCE and self.vehicle_id is not None

    @property
    def responsible(self):
        if self.drive_id and (drive := self.drive) is not None:
            return drive.current_driver
        return self.user

    @property
    def passed(self):
        return all(result.get("ok") for result in self.results.values())

    @property
    def finding_count(self):
        return sum(bool(entry["finding"]) for entry in self.results.values())

    @property
    def has_linked_deviations(self):
        return reports_deviations() and bool(self.deviation_links.all())

    def linked_deviations(self, *, only_when_enabled=True):
        Deviation = get_deviation_model()
        if Deviation is None:
            return None
        if only_when_enabled and not reports_deviations():
            return Deviation.objects.none()
        return Deviation.objects.filter(pk__in=self.deviation_links.values("deviation_id"))

    def link_deviation(self, deviation, *, equipment=None, vehicle=None):
        return DepotDeviationLink.objects.get_or_create(
            record=self,
            deviation_id=deviation.pk,
            equipment=equipment,
            vehicle_id=vehicle.pk if vehicle is not None else None,
        )[0]

    @transaction.atomic
    def take(self, user, equipment_ids, plans):
        if not user.has_perm("depot.manage_equipment"):
            raise PermissionDenied
        record = DepotRecord.objects.select_for_update().get(pk=self.pk)
        if record.completed_at is not None:
            raise ValidationError(_("Unable to complete this action."))
        new = sorted(
            set(equipment_ids) - set(record.items.out().values_list("equipment_id", flat=True))
        )
        items = list(EquipmentListItem.objects.filter(equipment_list__in=plans, equipment__in=new))
        use_current_names(item.contents for item in items)
        listed = merged_contents((item.equipment_id, item.contents) for item in items)
        now = timezone.now()
        DepotItem.objects.bulk_create(
            DepotItem(record=record, equipment_id=pk, checked_out_at=now, contents=listed.get(pk))
            for pk in new
        )
        taken = []
        add_log_recorder(
            self, DerivedFieldsLogRecorder(lambda __: {str(_("Checked out")): list(taken)})
        )
        taken.extend(
            str(piece)
            for piece in by_shelf(Equipment.objects.filter(pk__in=new).select_related("location"))
        )
        update_log(self, InstanceActionType.CHANGE)
        names = ", ".join(plans.order_by("name").values_list("name", flat=True))
        if drive := self.drive:
            to = f"{drive.title} ({drive.current_driver}, {drive.vehicle or 'private car'})"
        else:
            to = f"{self} ({user})"
        notes = f"{names or 'Equipment'} checked out to {to}"
        short = {}
        for pk in new:
            entry, __ = Equipment(pk=pk).add_amount(
                user, -1, notes, allow_reserved_shortfall=True, authorised=True
            )
            if entry and entry.quantity_after < 0:
                short[pk] = 1
        DepotRecord.objects.report_short(user, short, self, names)
        return short

    def returning(self):
        return DepotItem.objects.out().filter(returned_by__record=self)

    def listed(self):
        returned = DepotItem.objects.filter(returned_by__record=self)
        alone = returned.filter(contents__isnull=True).values("equipment")
        planned = returned.exclude(equipment__in=alone)
        return merged_contents(planned.values_list("equipment", "contents"))

    def pieces(self):
        if self.on_vehicle:
            return self.answered()
        equipment = self.equipment.with_related()
        pieces = self.answered(by_shelf(equipment))
        listed = self.listed()
        for piece in pieces:
            if piece.maintenance:
                piece.lines = []
                continue
            expiry = {content.pk: content.expiry_date for content in piece.contents.all()}
            piece.lines = (
                [{**line, "expiry_date": expiry.get(line["id"])} for line in listed[piece.pk]]
                if piece.pk in listed
                else list(piece.contents.all())
            )
        return pieces

    def answered(self, pieces=()):
        from ephios_depot.forms import MaintenanceSettingsForm

        ordered = {row["id"]: row["reason"] for row in self.order_items}
        coming_back = out = Counter()
        plans = {}
        if self.on_vehicle:
            pieces = [self.vehicle] if self.vehicle is not None else []
        else:
            coming_back = Counter(self.returning().values_list("equipment_id", flat=True))
            out = Counter(
                DepotItem.objects
                .out()
                .filter(equipment__in=[piece.pk for piece in pieces])
                .values_list("equipment_id", flat=True)
            )
            if self.flow == self.Flow.MAINTENANCE:
                plans = {pk: plan for (__, pk), plan in run_plans(pieces, self.plans).items()}
        field = "vehicle_id" if self.on_vehicle else "equipment_id"
        reported = (
            set(self.deviation_links.values_list(field, flat=True))
            if reports_deviations()
            else set()
        )
        orders = {order.subject_id: order for order in self.work_orders.select_related("plan")}
        plans |= {pk: order.plan for pk, order in orders.items() if order.plan}
        for piece in pieces:
            key = str(piece.pk)
            piece.ok = key in self.results
            piece.ordered, piece.order_reason = key in ordered, ordered.get(key, "")
            piece.reported, piece.note = piece.pk in reported, self.notes.get(key, "")
            piece.answered = piece.ok or piece.ordered or piece.reported
            if self.on_vehicle:
                piece.expected, piece.counted, piece.finding, piece.lines = 1, None, False, []
            else:
                piece.expected = piece.amount + coming_back[piece.pk]
                piece.counted = piece.expected if piece.ok or not piece.reported else piece.amount
                owned = piece.counted + out[piece.pk] - coming_back[piece.pk]
                low = piece.min_amount is not None and owned < piece.min_amount
                piece.finding = low and self.flow != self.Flow.MAINTENANCE
                if piece.fixed_amount:
                    piece.counted = piece.finding = None
            piece.work_order, piece.plan = orders.get(piece.pk), plans.get(piece.pk)
            piece.maintenance = piece.plan and MaintenanceSettingsForm(instance=piece.plan).snapshot
            piece.tone = tone(piece.ok, piece.ordered, piece.reported, piece.finding)
        return pieces

    def next_date_of(self, plan):
        chosen = parse_date(self.next_dates.get(str(plan.subject_id), ""))
        return chosen or next_maintenance(plan)

    def complete(self, user):
        if not user.has_perm("depot.manage_equipment"):
            raise PermissionDenied
        checkouts = list(self.returning().values_list("record_id", flat=True).distinct())
        if checkouts:
            if (VehicleBooking := get_vehicle_booking_model()) is not None:
                drive_ids = list(
                    DepotRecord.objects.filter(pk__in=checkouts, drive_id__isnull=False)
                    .values_list("drive_id", flat=True)
                    .distinct()
                )
                if drive_ids:
                    list(
                        VehicleBooking.objects
                        .select_for_update(of=("self",))
                        .filter(pk__in=drive_ids)
                        .order_by("pk")
                    )
            list(
                DepotRecord.objects
                .select_for_update(of=("self",))
                .filter(pk__in=checkouts)
                .order_by("pk")
            )
            permitted = DepotRecord.objects.returnable()
            if DepotRecord.objects.filter(pk__in=checkouts).exclude(pk__in=permitted).exists():
                raise PermissionDenied
        if self.on_vehicle:
            pieces = self.answered()
        else:
            selected = self.equipment.values("pk")
            visible = Equipment.objects.viewable_by(user).filter(pk__in=selected).values("pk")
            locked = Equipment.objects.select_for_update(of=("self",)).filter(pk__in=visible)
            pieces = self.answered(list(locked.with_related().order_by("pk")))
            if len(pieces) != len(selected):
                raise PermissionDenied
        if not all(piece.answered for piece in pieces):
            raise ValidationError(_("Check the form and try again."))
        passed = [piece.plan.pk for piece in pieces if piece.ok and piece.plan]
        done = [*passed, *self.work_orders.values_list("plan_id", flat=True)]
        plans = list(MaintenancePlan.objects.select_for_update().filter(pk__in=done).order_by("pk"))
        missing = {piece.pk for piece in pieces if piece.reported and not piece.ok}
        returning = list(
            self.returning().select_related("record", "equipment__location").order_by("pk")
        )
        back = []
        add_log_recorder(
            self, DerivedFieldsLogRecorder(lambda __: {str(_("Returned")): list(back)})
        )
        for item in returning:
            item.bring_back(user, lost=item.equipment_id in missing)
            if item.equipment_id not in missing:
                back.append(str(item.equipment))
            item.returned_by.exclude(record=self).delete()
        self.create_equipment_order(user)
        purpose = ", ".join(sorted({item.record.purpose for item in returning} - {""}))[:100]
        listed = {} if self.on_vehicle else self.listed()
        self.results = {
            str(piece.pk): {
                "id": str(piece.pk),
                "title": piece.name if self.on_vehicle else piece.title,
                "location": "" if self.on_vehicle else str(piece.location),
                "minAmount": None if self.on_vehicle else piece.min_amount,
                "amount": piece.counted,
                "finding": piece.finding,
                "ok": piece.ok,
                "maintenance": piece.maintenance,
                "contents": []
                if self.on_vehicle
                else listed[piece.pk]
                if piece.pk in listed
                else [
                    {"item": c.item, "amount": c.amount, "expiry_date": str(c.expiry_date or "")}
                    for c in piece.contents.all()
                ],
            }
            for piece in pieces
        }
        self.completed_at = timezone.now()
        self.save(update_fields=["results", "completed_at"])
        for plan in plans:
            if plan.pk in passed and plan.enabled:
                plan.work_orders.filter(record=None).update(record=self)
                plan.next_due = self.next_date_of(plan)
                plan.enabled = plan.next_due is not None
            plan.save(update_fields=["next_due", "enabled"])
        DepotRecord.objects.filter(pk=self.pk).update(purpose=purpose)
        if not reports_deviations():
            return
        Deviation = get_deviation_model()
        if Deviation is None:
            return
        from ephios_deviations.notifications import NewDeviationNotification

        for deviation in self.linked_deviations().filter(status=Deviation.Statuses.DRAFT):
            deviation.status = Deviation.Statuses.REPORTED
            deviation.save(update_fields=["status"])
            NewDeviationNotification.send(deviation, acting_user=user)

    @transaction.atomic
    def create_equipment_order(self, user):
        if not self.order_items:
            return None
        chosen = {
            str(equipment.pk): equipment for equipment in self.equipment.select_related("location")
        }
        lines = []
        for row in self.order_items:
            equipment = chosen.get(str(row["id"]))
            if equipment is None:
                raise ValidationError(_("Check the form and try again."))
            lines.append({
                "equipment": equipment.pk,
                "title": equipment.title,
                "location": equipment.location.name,
                "reason": CharField(max_length=250, strip=True).clean(row["reason"]),
            })
        return DepotOrder.objects.create(record=self, user=user, lines=lines)


register_model_for_logging(
    DepotRecord,
    ModelFieldsLogConfig(
        unlogged_fields=[
            "id",
            "started_at",
            "results",
            "order_items",
            "next_dates",
            "notes",
            "plans",
            "status",
            "decided_by",
            "decided_at",
            "lines",
            "record",
            "drive_id",
            "vehicle_id",
        ]
    ),
)


@dont_log
class DepotDeviationLink(models.Model):
    """Links a DepotRecord to an optional ephios_deviations.Deviation without cross-app FKs."""

    record = models.ForeignKey(
        DepotRecord,
        on_delete=models.CASCADE,
        db_index=False,
        related_name="deviation_links",
        verbose_name=_("Record"),
    )
    deviation_id = models.PositiveBigIntegerField()
    equipment = models.ForeignKey(
        Equipment,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="depot_deviation_links",
    )
    vehicle_id = models.PositiveBigIntegerField(null=True, blank=True)

    def __init__(self, *args, **kwargs):
        vehicle = kwargs.pop("vehicle", None)
        if vehicle is not None and "vehicle_id" not in kwargs:
            kwargs["vehicle_id"] = vehicle.pk
        super().__init__(*args, **kwargs)

    class Meta:
        indexes = [
            models.Index(fields=["record"], name="depotdevlink_record_idx"),
            models.Index(fields=["deviation_id"], name="depotdevlink_deviation_idx"),
            models.Index(fields=["equipment"], name="depotdevlink_equipment_idx"),
            models.Index(fields=["vehicle_id"], name="depotdevlink_vehicle_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["record", "deviation_id", "equipment"],
                condition=models.Q(equipment__isnull=False),
                name="depotdevlink_record_dev_eq_uniq",
            ),
            models.UniqueConstraint(
                fields=["record", "deviation_id", "vehicle_id"],
                condition=models.Q(vehicle_id__isnull=False),
                name="depotdevlink_record_dev_veh_uniq",
            ),
        ]


class DepotItemQuerySet(models.QuerySet):
    def out(self):
        return self.filter(record__flow=DepotRecord.Flow.CHECK_OUT, checked_in_at__isnull=True)


@dont_log
class DepotItem(models.Model):
    """One piece on a record: taken out by a check out, returned by a check in, or counted by a run."""

    record = models.ForeignKey(
        DepotRecord,
        on_delete=models.CASCADE,
        db_index=False,
        related_name="items",
        verbose_name=_("Record"),
    )
    equipment = models.ForeignKey(
        Equipment,
        on_delete=models.CASCADE,
        db_index=False,
        related_name="depot_items",
        verbose_name=_("Equipment"),
    )
    checked_out_at = models.DateTimeField(null=True, blank=True, verbose_name=_("Checked out"))
    checked_in_at = models.DateTimeField(null=True, blank=True, verbose_name=_("Checked in"))
    contents = models.JSONField(null=True, blank=True)
    returns = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="returned_by",
        verbose_name=_("Returns"),
    )

    objects = DepotItemQuerySet.as_manager()

    class Meta:
        ordering = ["pk"]
        verbose_name = _("Depot item")
        verbose_name_plural = _("Depot items")
        constraints = [
            models.UniqueConstraint(
                fields=["record", "equipment"],
                name="depotcontrol_item_once",
                condition=models.Q(checked_in_at__isnull=True, returns__isnull=True),
            )
        ]
        indexes = [
            models.Index(fields=["record"], name="depotcontrol_item_record_idx"),
            models.Index(fields=["equipment"], name="depot_item_equipment_idx"),
            models.Index(fields=["returns"], name="depotcontrol_item_returns_idx"),
        ]

    def __str__(self):
        return self.equipment.title

    @transaction.atomic
    def bring_back(self, user, *, lost=False):
        record = DepotRecord.objects.select_for_update().get(pk=self.record_id)
        drive = None
        if record.drive_id and (VehicleBooking := get_vehicle_booking_model()) is not None:
            drive = (
                VehicleBooking.objects
                .select_for_update(of=("self",))
                .filter(pk=record.drive_id)
                .first()
            )
        if not user.has_perm("depot.manage_equipment"):
            raise PermissionDenied
        if drive is not None and drive.closed_at is None:
            raise ValidationError(_("Check the equipment in once the drive has ended."))
        now = timezone.now()
        if not DepotItem.objects.out().filter(pk=self.pk).update(checked_in_at=now):
            return
        if lost and not self.equipment.fixed_amount:
            equipment = Equipment.objects.select_for_update().get(pk=self.equipment_id)
            EquipmentLog.objects.create(
                equipment=equipment,
                actor=user,
                quantity_after=equipment.amount,
                notes=f"Did not come back from {record}",
            )
        else:
            notes = f"Checked in from {record}"
            Equipment(pk=self.equipment_id).add_amount(
                user, 1, notes, allow_reserved_shortfall=True, authorised=True
            )
        if not record.items.out().exists():
            record.completed_at = now
            record.save(update_fields=["completed_at"])


LEAD_TIME = timedelta(days=7)


class DepotOrderQuerySet(models.QuerySet):
    def viewable_by(self, user):
        if user.has_perm("depot.approve_equipment_order") or user.has_perm(
            "depot.receive_equipment_order"
        ):
            return self
        return self if user.has_perm("depot.view_equipment") else self.none()

    def with_people(self):
        return self.select_related("record", "user", "decided_by")


class DepotOrderManager(models.Manager.from_queryset(DepotOrderQuerySet)):
    def get_queryset(self):
        return super().get_queryset().filter(flow=DepotRecord.ORDER)


class DepotOrder(DepotRecord):
    Status = OrderStatus

    objects = DepotOrderManager()

    class Meta:
        proxy = True
        permissions = [
            ("approve_equipment_order", _("Can approve equipment orders")),
            ("receive_equipment_order", _("Can receive equipment orders")),
        ]
        ordering = ["-started_at", "-pk"]
        verbose_name = _("Equipment order")
        verbose_name_plural = _("Equipment orders")

    def __str__(self):
        return self.reference

    def save(self, *args, **kwargs):
        self.flow = DepotRecord.ORDER
        self.status = self.status or OrderStatus.REQUESTED
        return super().save(*args, **kwargs)

    @property
    def reference(self):
        return f"PO-{self.pk:04d}"

    @property
    def title(self):
        reasons = (line.get("reason") or line.get("title") for line in self.lines)
        return self.purpose or next(filter(None, reasons), _("Order request"))

    def line_status(self, line):
        return line.get("status", self.status)

    def line_date(self, line):
        status = self.line_status(line)
        if status == self.Status.RECEIVED and line.get("received_on"):
            return parse_date(line["received_on"])
        if status == self.Status.REJECTED and line.get("decided_on"):
            return parse_date(line["decided_on"])
        return parse_date(line.get("expected") or "") or self.default_delivery

    @property
    def default_delivery(self):
        return timezone.localdate(self.started_at) + LEAD_TIME

    @property
    def open_lines(self):
        return [
            line
            for line in self.lines
            if self.line_status(line) in (self.Status.REQUESTED, self.Status.APPROVED)
        ]

    @property
    def delivery(self):
        return max(self.line_date(line) for line in self.open_lines or self.lines)

    def update_status_from_lines(self):
        statuses = {self.line_status(line) for line in self.lines}
        self.status = next(
            (
                status
                for status in (self.Status.REQUESTED, self.Status.APPROVED, self.Status.RECEIVED)
                if status in statuses
            ),
            self.Status.REJECTED,
        )

    def locked(self, expected=None):
        equipment_order = DepotOrder.objects.select_for_update().get(pk=self.pk)
        if expected is not None and equipment_order.status != expected:
            raise ValidationError(_("Unable to complete this action."))
        return equipment_order

    def posted_lines(self, positions):
        if not positions:
            raise ValidationError(_("Check the form and try again."))
        field = IntegerField(min_value=0, max_value=len(self.lines) - 1)
        return {field.clean(position) for position in positions}

    @transaction.atomic
    def decide(self, user, approved, positions, expected=None):
        if not user.has_perm("depot.approve_equipment_order"):
            raise PermissionDenied
        equipment_order = self.locked(DepotOrder.Status.REQUESTED)
        for line in equipment_order.lines:
            line.setdefault("status", equipment_order.status)
        positions = equipment_order.posted_lines(positions)
        if any(
            equipment_order.lines[position]["status"] != self.Status.REQUESTED
            for position in positions
        ):
            raise ValidationError(_("Unable to complete this action."))
        today = str(timezone.localdate())
        for position in positions:
            line = equipment_order.lines[position]
            line["status"] = self.Status.APPROVED if approved else self.Status.REJECTED
            line["decided_on"] = today
            if approved:
                line["expected"] = str(
                    expected or line.get("expected") or equipment_order.default_delivery
                )
        equipment_order.update_status_from_lines()
        equipment_order.decided_by = user
        equipment_order.decided_at = timezone.now()
        equipment_order.save(update_fields=["status", "lines", "decided_by", "decided_at"])

    @transaction.atomic
    def set_expected(self, user, position, expected):
        if not user.has_perm("depot.approve_equipment_order"):
            raise PermissionDenied
        equipment_order = self.locked()
        line = {str(n): line for n, line in enumerate(equipment_order.lines)}.get(position)
        if not expected or line not in equipment_order.open_lines:
            raise ValidationError(_("Unable to complete this action."))
        line["expected"] = str(expected)
        equipment_order.save(update_fields=["lines"])

    @transaction.atomic
    def receive(self, user, positions):
        if not user.has_perm("depot.receive_equipment_order"):
            raise PermissionDenied
        equipment_order = self.locked(DepotOrder.Status.APPROVED)
        positions = equipment_order.posted_lines(positions)
        today = str(timezone.localdate())
        for position, line in enumerate(equipment_order.lines):
            if position not in positions:
                continue
            if line["status"] != self.Status.APPROVED:
                raise ValidationError(_("Unable to complete this action."))
            line["status"] = self.Status.RECEIVED
            line["received_on"] = today
        equipment_order.update_status_from_lines()
        equipment_order.save(update_fields=["status", "lines"])


def order_lines(order):
    return {
        f"{line.get('location', '')} {line.get('title', '')}": (
            str(OrderStatus(status).label) if (status := order.line_status(line)) else ""
        )
        for line in order.lines
    }


register_model_for_logging(
    DepotOrder,
    ModelFieldsLogConfig(
        unlogged_fields=[
            "id",
            "flow",
            "started_at",
            "summary",
            "results",
            "order_items",
            "next_dates",
            "notes",
            "plans",
            "lines",
            "decided_by",
            "decided_at",
            "drive_id",
            "vehicle_id",
        ],
        initial_recorders_func=lambda order: [DerivedFieldsLogRecorder(order_lines)],
    ),
)


@transaction.atomic
def change_schedule(plan, **values):
    plan = MaintenancePlan.objects.select_for_update().get(pk=plan.pk)
    changed = [name for name, value in values.items() if getattr(plan, name) != value]
    for name in changed:
        setattr(plan, name, values[name])
    plan.save(update_fields=changed)


class WorkOrderQuerySet(models.QuerySet):
    def open(self):
        return self.filter(record__completed_at=None)

    def open_for(self, user, *, equipment=None, vehicle=None, vehicle__in=None):
        on_vehicle = vehicle is not None or vehicle__in is not None
        if vehicle is not None:
            filters = {"vehicle_id": vehicle.pk}
        elif vehicle__in is not None:
            ids = [v.pk if hasattr(v, "pk") else v for v in vehicle__in]
            filters = {"vehicle_id__in": ids}
        else:
            filters = {"equipment": equipment}
        qs = self.open().filter(plan__enabled=True, **filters).select_related("plan")
        if not on_vehicle:
            qs = qs.select_related("equipment__location").prefetch_related("equipment__contents")
        if reports_deviations() and (Deviation := get_deviation_model()) is not None:
            visible_open = Deviation.objects.viewable_by(user).open()
            subject_ct = vehicle_content_type() if on_vehicle else ContentType.objects.get_for_model(Equipment)
            field = "vehicle_id" if on_vehicle else "equipment_id"
            if subject_ct is not None:
                direct = visible_open.filter(
                    subject_content_type=subject_ct,
                    subject_object_id=models.OuterRef(field),
                )
                via_link = DepotDeviationLink.objects.filter(
                    **{field: models.OuterRef(field)},
                    deviation_id__in=visible_open.values("pk"),
                )
                qs = qs.annotate(has_deviation=models.Exists(direct) | models.Exists(via_link))
            else:
                qs = qs.annotate(has_deviation=models.Value(False, output_field=models.BooleanField()))
        else:
            qs = qs.annotate(has_deviation=models.Value(False, output_field=models.BooleanField()))
        if on_vehicle:
            orders = hydrate_workorder_vehicles(qs.order_by("pk"))
            orders.sort(key=lambda o: (o.vehicle.name if o.vehicle else "", o.pk))
            return orders
        return qs.order_by("pk")

    def done_for(self, *, equipment=None, vehicle=None):
        if vehicle is not None:
            qs = self.filter(vehicle_id=vehicle.pk)
        else:
            qs = self.filter(equipment=equipment).select_related("equipment__location")
        qs = (
            qs
            .exclude(record__completed_at=None)
            .select_related("record__user")
            .prefetch_related("record__deviation_links")
            .order_by("-record__completed_at")[:20]
        )
        orders = list(qs)
        if vehicle is not None:
            hydrate_workorder_vehicles(orders)
        hydrate_vehicle_refs(o.record for o in orders if o.record is not None)
        return orders


@dont_log
class WorkOrder(models.Model):
    """One job of a maintenance plan. It stays open until a maintenance of the piece or vehicle passes."""

    objects = WorkOrderQuerySet.as_manager()

    equipment = models.ForeignKey(
        Equipment,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        db_index=False,
        related_name="work_orders",
    )
    vehicle_id = models.PositiveBigIntegerField(null=True, blank=True)
    plan = models.ForeignKey(
        MaintenancePlan,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="work_orders",
    )
    record = models.ForeignKey(
        DepotRecord,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="work_orders",
    )
    title = models.CharField(max_length=200, blank=True)
    due = models.DateField(null=True, blank=True)

    def __init__(self, *args, **kwargs):
        vehicle = kwargs.pop("vehicle", None)
        if vehicle is not None and "vehicle_id" not in kwargs:
            kwargs["vehicle_id"] = vehicle.pk
        super().__init__(*args, **kwargs)
        if vehicle is not None:
            self._vehicle_cache = vehicle

    class Meta:
        indexes = [
            models.Index(fields=["equipment", "record"], name="workorder_equipment_idx"),
            models.Index(fields=["vehicle_id", "record"], name="workorder_vehicle_idx"),
            models.Index(fields=["record"], name="workorder_record_idx"),
            models.Index(fields=["plan", "record"], name="workorder_plan_idx"),
        ]

    @property
    def reference(self):
        return f"WO-{self.pk}"

    @property
    def vehicle(self):
        if not self.vehicle_id:
            return None
        if hasattr(self, "_vehicle_cache"):
            return self._vehicle_cache
        Vehicle = get_vehicle_model()
        if Vehicle is None:
            self._vehicle_cache = None
            return None
        self._vehicle_cache = Vehicle.objects.filter(pk=self.vehicle_id).first()
        return self._vehicle_cache

    @vehicle.setter
    def vehicle(self, value):
        self.vehicle_id = value.pk if value is not None else None
        self._vehicle_cache = value

    @property
    def is_vehicle(self):
        return self.vehicle_id is not None

    @property
    def subject(self):
        return self.vehicle if self.vehicle_id else self.equipment

    @property
    def subject_id(self):
        return self.vehicle_id or self.equipment_id
