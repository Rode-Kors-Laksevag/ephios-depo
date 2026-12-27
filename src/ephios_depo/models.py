from collections import Counter
from datetime import date, datetime, time, timedelta

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models, transaction
from django.forms import CharField, IntegerField
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext_lazy as _

from ephios.core.plugins import is_receiver_path_enabled
from ephios.modellogging.log import (
    ModelFieldsLogConfig,
    add_log_recorder,
    dont_log,
    register_model_for_logging,
    update_log,
)
from ephios.modellogging.recorders import DerivedFieldsLogRecorder, InstanceActionType
from ephios_depo.integrations import (
    deviations_installed,
    get_deviation_model,
)
from ephios_depo.dynamic_preferences_registry import DepotDeviationType
from ephios_depo.notifications import EquipmentShortfallNotification
from ephios_resourcekits import repeats
from ephios_resourcekits.models import (
    Equipment,
    EquipmentList,
    EquipmentListItem,
    EquipmentLog,
    MaintenancePlan,
    by_shelf,
    shelf_order,
    use_current_names,
)
from ephios_vehicles.models import Vehicle, VehicleBooking

# Session key for the checkout purpose while equipment is selected.
CHECKOUT_SESSION_KEY = "depo_checkout"

# Locks are taken in the order user, vehicle, drive, record, equipment (lowest id first).


def reports_deviations():
    """Whether runs and check outs report deviations: only while ephios_deviations is installed and on."""
    return deviations_installed() and is_receiver_path_enabled("ephios_deviations")


def vehicle_content_type():
    """ContentType for ephios_vehicles.Vehicle (cached by Django's ContentTypeManager)."""
    return ContentType.objects.get_for_model(Vehicle)


def plan_vehicle_id(plan):
    """The vehicle pk if ``plan`` targets a Vehicle via GenericForeignKey, else None."""
    if (
        plan.target_object_id is not None
        and plan.target_content_type_id == vehicle_content_type().pk
    ):
        return plan.target_object_id
    return None


def vehicle_plans_q(vehicles=None):
    """Q matching MaintenancePlans whose generic target is a Vehicle (or one of ``vehicles``)."""
    base = models.Q(target_content_type=vehicle_content_type())
    if vehicles is None:
        return base & models.Q(target_object_id__isnull=False)
    if isinstance(vehicles, models.QuerySet):
        return base & models.Q(target_object_id__in=vehicles.values("pk"))
    ids = [vehicle.pk if isinstance(vehicle, Vehicle) else vehicle for vehicle in vehicles]
    return base & models.Q(target_object_id__in=ids)


def open_deviations_for(user, *, equipment=None, vehicle=None):
    """Open deviations visible to ``user`` for an equipment piece or vehicle, or None when deviations is off."""
    if not reports_deviations():
        return None
    Deviation = get_deviation_model()
    if Deviation is None:
        return None
    qs = Deviation.objects.viewable_by(user).open()
    if equipment is not None:
        linked = DepoDeviationLink.objects.filter(equipment=equipment).values("deviation_id")
        return qs.filter(
            models.Q(
                subject_content_type=ContentType.objects.get_for_model(Equipment),
                subject_object_id=equipment.pk,
            )
            | models.Q(pk__in=linked)
        ).distinct()
    if vehicle is not None:
        linked = DepoDeviationLink.objects.filter(vehicle=vehicle).values("deviation_id")
        return qs.filter(
            models.Q(
                subject_content_type=vehicle_content_type(),
                subject_object_id=vehicle.pk,
            )
            | models.Q(pk__in=linked)
        ).distinct()
    return qs


def log_run(deviation, record):
    """Name the run in the history entry the deviation's next save or deletion writes."""
    add_log_recorder(deviation, DerivedFieldsLogRecorder(lambda __: {_("Depo record"): record}))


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


class DepoRecordQuerySet(models.QuerySet):
    def active(self):
        """A run still being counted, or a checkout that still has equipment out."""
        return self.filter(completed_at__isnull=True)

    def emptied(self):
        """Open runs that hold nothing any more: no piece or vehicle, no deviation and no order."""
        return self.active().filter(
            items=None, deviation_links=None, order_items=[], vehicle=None
        )

    def open_for(self, user, flow):
        """The user's open runs of this flow."""
        return self.active().filter(flow=flow, user=user)

    def returnable(self):
        """Check outs whose equipment may be checked in: made by hand, or on a drive that is over."""
        return self.filter(flow=DepoRecord.Flow.CHECK_OUT).filter(
            models.Q(drive__isnull=True) | models.Q(drive__closed_at__isnull=False)
        )

    def with_people(self):
        return self.select_related("drive__vehicle", "drive__current_driver", "user", "vehicle")

    def with_counts(self):
        """How many pieces a record holds and how many are done: back, or on a completed record."""
        done = models.Q(items__checked_in_at__isnull=False) | models.Q(completed_at__isnull=False)
        return self.annotate(
            total=models.Count("items", distinct=True),
            returned=models.Count("items", filter=done, distinct=True),
        ).order_by(*self.model._meta.ordering)

    def viewable_by(self, user):
        if user.has_perm("resourcekits.view_equipment"):
            return self
        return self.filter(results={})


class DepoRecordManager(models.Manager.from_queryset(DepoRecordQuerySet)):
    def get_queryset(self):
        return super().get_queryset().exclude(flow=DepoRecord.ORDER)

    def open_for_drive(self, user, drive):
        """The check out a drive takes its equipment out on, made when it first takes any."""
        purpose = (drive.purpose or drive.location)[:100]
        return self.get_or_create(
            drive=drive,
            defaults={"flow": DepoRecord.Flow.CHECK_OUT, "purpose": purpose, "user": user},
        )[0]

    def packed_ids(self, drive):
        """The equipment this drive has taken off the shelf and not checked in."""
        return set(
            DepoItem.objects
            .out()
            .filter(record__drive=drive)
            .values_list("equipment_id", flat=True)
        )

    def set_packed(self, drive, equipment_ids):
        """Take the packed equipment out on the drive's check out, reporting any shortfall."""
        new = set(equipment_ids) - self.packed_ids(drive)
        if not new:
            return
        plans = EquipmentList.objects.filter(pk__in=drive.plan_ids())
        checkout = self.open_for_drive(drive.current_driver, drive)
        checkout.take(drive.current_driver, new, plans)

    @transaction.atomic
    def start_run(self, user, flow, equipment, checkouts=(), plans=(), vehicle=None):
        """Open a control, maintenance or check in over these pieces, or a maintenance of a vehicle.

        The user's own open one that holds nothing any more makes way; any other second open one
        of the flow is an IntegrityError.
        """
        if not user.has_perm("depo.manage_equipment"):
            raise PermissionDenied
        permitted = self.returnable().filter(pk__in=checkouts)
        if set(checkouts) - set(permitted.values_list("pk", flat=True)):
            raise PermissionDenied
        self.emptied().filter(user=user, flow=flow).delete()
        run = self.create(user=user, flow=flow, plans=list(plans), vehicle=vehicle)
        if flow == DepoRecord.Flow.MAINTENANCE:
            served = run_plans(equipment, run.plans, [vehicle] if vehicle else ())
            waiting = WorkOrder.objects.open().filter(record__user=None)
            waiting.filter(plan__in=served.values()).update(record=run)
        piece_ids = [piece.pk for piece in equipment]
        out = list(DepoItem.objects.out().filter(record__in=checkouts, equipment__in=piece_ids))
        counted = set(piece_ids) - {taken.equipment_id for taken in out}
        DepoItem.objects.bulk_create([
            *(
                DepoItem(record=run, equipment_id=taken.equipment_id, returns=taken)
                for taken in out
            ),
            *(DepoItem(record=run, equipment_id=pk) for pk in sorted(counted)),
        ])
        return run

    def report_short(self, user, short, checkout, names):
        """Report what a check out left short in one deviation on it, naming the packing lists."""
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
        DepoDeviationLink.objects.bulk_create(
            DepoDeviationLink(record=checkout, deviation_id=deviation.pk, equipment=piece)
            for piece in piece_list
        )
        if EquipmentShortfallNotification is not None:
            EquipmentShortfallNotification.send(deviation, acting_user=user)


class OrderStatus(models.TextChoices):
    REQUESTED = "requested", _("Requested")
    APPROVED = "approved", _("Approved")
    REJECTED = "rejected", _("Rejected")
    RECEIVED = "received", _("Received")


class DepoRecord(models.Model):
    # An equipment order is a record of its own type; DepoOrder shows those.
    ORDER = "order"

    class Flow(models.TextChoices):
        CHECK_IN = "check_in", _("Check in")
        CHECK_OUT = "check_out", _("Check out")
        CONTROL = "control", _("Depo Control")
        MAINTENANCE = "maintenance", _("Maintenance")

        @property
        def route(self):
            """The url name prefix of the flow's pages; a check in and a maintenance have their own."""
            return {"check_in": "depo:checkin_", "maintenance": "depo:maintenance_"}.get(
                self.value, "depo:"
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
        related_name="depo_records",
        verbose_name=_("Responsible"),
    )
    # Check out only: the drive the equipment went out on; empty for one made by hand.
    drive = models.ForeignKey(
        "vehicles.VehicleBooking",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        db_index=False,
        related_name="depo_records",
        verbose_name=_("Drive"),
    )
    # The vehicle chosen when equipment was checked out by hand, or the one a maintenance is of.
    vehicle = models.ForeignKey(
        "vehicles.Vehicle",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="depo_records",
        verbose_name=_("Vehicle"),
    )
    purpose = models.CharField(max_length=100, blank=True, verbose_name=_("Purpose"))
    started_at = models.DateTimeField(default=timezone.now, verbose_name=_("Started"))
    # When a run was completed, or when the last item of a check out came back.
    completed_at = models.DateTimeField(null=True, blank=True, verbose_name=_("Completed"))
    summary = models.TextField(blank=True)
    results = models.JSONField(default=dict)
    order_items = models.JSONField(default=list)
    next_dates = models.JSONField(default=dict)
    notes = models.JSONField(default=dict)
    # The maintenance plans picked for a maintenance; an unpicked piece serves its soonest due.
    plans = models.JSONField(default=list)
    # An equipment order: its status, who decided it and when, its lines, and the run that asked
    # for it. The order's requester is the user, its time started_at.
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

    objects = DepoRecordManager()

    @classmethod
    def active_for(cls, user, flow=Flow.CONTROL):
        return cls.objects.open_for(user, flow).first()

    class Meta:
        permissions = [
            ("manage_equipment", _("Can perform a depo control")),
        ]
        ordering = ["-started_at", "-pk"]
        verbose_name = _("Depo record")
        verbose_name_plural = _("Depo records")
        constraints = [
            models.UniqueConstraint(
                fields=["user", "flow"],
                name="depocontrol_one_open_run",
                condition=models.Q(completed_at__isnull=True)
                & ~models.Q(flow__in=["check_out", "order", "maintenance"]),
            ),
            models.UniqueConstraint(
                fields=["drive"],
                name="depocontrol_one_per_drive",
                condition=models.Q(drive__isnull=False),
            ),
        ]
        indexes = [
            models.Index(fields=["flow", "completed_at"], name="depocontrol_flow_idx"),
            models.Index(fields=["record"], name="depocontrol_record_idx"),
            models.Index(fields=["user"], name="depocontrol_user_idx"),
            models.Index(fields=["vehicle"], name="depocontrol_vehicle_idx"),
        ]

    def __str__(self):
        return self.purpose or self.reference

    @property
    def equipment(self):
        return Equipment.objects.filter(pk__in=self.items.values("equipment"))

    @property
    def orders(self):
        return DepoOrder.objects.filter(record=self)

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
        return not self.drive_id or bool(self.drive.closed_at)

    @property
    def car(self):
        """The vehicle a check out went in, or the one a check in's pieces came back from.

        A drive without a vehicle went by private car.
        """
        if self.drive_id:
            return self.drive.vehicle or _("Private car")
        if self.flow == self.Flow.CHECK_IN:
            returned = (item.returns.record.car for item in self.items.all() if item.returns_id)
            return next(filter(None, returned), None)
        return self.vehicle

    @property
    def on_vehicle(self):
        """Whether this is the maintenance of a vehicle; such a run holds no equipment."""
        return self.flow == self.Flow.MAINTENANCE and self.vehicle_id is not None

    @property
    def responsible(self):
        """The driver of a drive's check out, otherwise whoever did it."""
        return self.drive.current_driver if self.drive_id else self.user

    @property
    def passed(self):
        """Whether every piece of a completed run passed."""
        return all(result.get("ok") for result in self.results.values())

    @property
    def finding_count(self):
        """How many pieces a run counted with a finding."""
        return sum(bool(entry["finding"]) for entry in self.results.values())

    @property
    def has_linked_deviations(self):
        """Whether this record has any linked deviations (uses prefetch cache when prefetched)."""
        return reports_deviations() and bool(self.deviation_links.all())

    def linked_deviations(self, *, only_when_enabled=True):
        """QuerySet of Deviation rows linked to this record, or None if ephios_deviations is not installed."""
        Deviation = get_deviation_model()
        if Deviation is None:
            return None
        if only_when_enabled and not reports_deviations():
            return Deviation.objects.none()
        return Deviation.objects.filter(pk__in=self.deviation_links.values("deviation_id"))

    def link_deviation(self, deviation, *, equipment=None, vehicle=None):
        """Associate a Deviation with this record and optional equipment or vehicle."""
        return DepoDeviationLink.objects.get_or_create(
            record=self,
            deviation_id=deviation.pk,
            equipment=equipment,
            vehicle=vehicle,
        )[0]

    @transaction.atomic
    def take(self, user, equipment_ids, plans):
        """Take one of each piece not already out off the shelf, even when the shelf is empty.

        Returns, per piece, how far the shelf went below zero, which it reports in one deviation.
        """
        if not user.has_perm("depo.manage_equipment"):
            raise PermissionDenied
        record = DepoRecord.objects.select_for_update().get(pk=self.pk)
        if record.completed_at is not None:
            raise ValidationError(_("Unable to complete this action."))
        new = sorted(
            set(equipment_ids) - set(record.items.out().values_list("equipment_id", flat=True))
        )
        items = list(EquipmentListItem.objects.filter(equipment_list__in=plans, equipment__in=new))
        use_current_names(item.contents for item in items)
        listed = merged_contents((item.equipment_id, item.contents) for item in items)
        now = timezone.now()
        DepoItem.objects.bulk_create(
            DepoItem(record=record, equipment_id=pk, checked_out_at=now, contents=listed.get(pk))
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
        DepoRecord.objects.report_short(user, short, self, names)
        return short

    def returning(self):
        """The still-out items a check in run brings back."""
        return DepoItem.objects.out().filter(returned_by__record=self)

    def listed(self):
        """What each piece a check in brings back went out with, unless one went out on its own."""
        returned = DepoItem.objects.filter(returned_by__record=self)
        alone = returned.filter(contents__isnull=True).values("equipment")
        planned = returned.exclude(equipment__in=alone)
        return merged_contents(planned.values_list("equipment", "contents"))

    def pieces(self):
        """Each piece of the run by shelf, with how it was answered and the lines its card lists."""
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
        """Each piece with how the run answered it; a vehicle's maintenance answers its vehicle."""
        from ephios_depo.forms import MaintenanceSettingsForm

        ordered = {row["id"]: row["reason"] for row in self.order_items}
        coming_back = out = Counter()
        plans = {}
        if self.on_vehicle:
            pieces = [self.vehicle]
        else:
            coming_back = Counter(self.returning().values_list("equipment_id", flat=True))
            out = Counter(
                DepoItem.objects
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
                # A piece reported without being ticked OK did not come back.
                piece.counted = piece.expected if piece.ok or not piece.reported else piece.amount
                # Pieces still out on another checkout are the depot's; low stock is what it has.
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
        """The date a maintenance makes a plan due again: the one chosen for its piece, else its own."""
        chosen = parse_date(self.next_dates.get(str(plan.subject_id), ""))
        return chosen or next_maintenance(plan)

    def complete(self, user):
        """Complete a run its caller has locked, inside the caller's transaction."""
        if not user.has_perm("depo.manage_equipment"):
            raise PermissionDenied
        checkouts = self.returning().values("record")
        list(
            VehicleBooking.objects
            .select_for_update(of=("self",))
            .filter(depo_records__in=checkouts)
            .order_by("pk")
        )
        list(
            DepoRecord.objects
            .select_for_update(of=("self",))
            .filter(pk__in=checkouts)
            .order_by("pk")
        )
        permitted = DepoRecord.objects.returnable()
        if DepoRecord.objects.filter(pk__in=checkouts).exclude(pk__in=permitted).exists():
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
        # After completed_at, so each plan's next work order opens beside the closed one.
        for plan in plans:
            if plan.pk in passed and plan.enabled:
                plan.work_orders.filter(record=None).update(record=self)
                plan.next_due = self.next_date_of(plan)
                plan.enabled = plan.next_due is not None
            # Saved either way, so a job that did not pass opens its next work order still due.
            plan.save(update_fields=["next_due", "enabled"])
        # update() stores the name without a line in the record's edit history.
        DepoRecord.objects.filter(pk=self.pk).update(purpose=purpose)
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
        """Raise the order this run asks for, or nothing when it asks for nothing."""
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
        return DepoOrder.objects.create(record=self, user=user, lines=lines)


register_model_for_logging(
    DepoRecord,
    ModelFieldsLogConfig(
        # A running control saves itself as it is filled in; its draft is not the history.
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
        ]
    ),
)


@dont_log
class DepoDeviationLink(models.Model):
    """Links a DepoRecord to an optional ephios_deviations.Deviation without a cross-app FK."""

    record = models.ForeignKey(
        DepoRecord,
        on_delete=models.CASCADE,
        db_index=False,
        related_name="deviation_links",
        verbose_name=_("Record"),
    )
    deviation_id = models.PositiveBigIntegerField()
    equipment = models.ForeignKey(
        "resourcekits.Equipment",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="depo_deviation_links",
    )
    vehicle = models.ForeignKey(
        "vehicles.Vehicle",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="depo_deviation_links",
    )

    class Meta:
        indexes = [
            models.Index(fields=["record"], name="depodevlink_record_idx"),
            models.Index(fields=["deviation_id"], name="depodevlink_deviation_idx"),
            models.Index(fields=["equipment"], name="depodevlink_equipment_idx"),
            models.Index(fields=["vehicle"], name="depodevlink_vehicle_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["record", "deviation_id", "equipment"],
                condition=models.Q(equipment__isnull=False),
                name="depodevlink_record_dev_eq_uniq",
            ),
            models.UniqueConstraint(
                fields=["record", "deviation_id", "vehicle"],
                condition=models.Q(vehicle__isnull=False),
                name="depodevlink_record_dev_veh_uniq",
            ),
        ]


class DepoItemQuerySet(models.QuerySet):
    def out(self):
        """The pieces a check out has taken and not yet got back."""
        return self.filter(record__flow=DepoRecord.Flow.CHECK_OUT, checked_in_at__isnull=True)


@dont_log
class DepoItem(models.Model):
    """One piece on a record: taken out by a check out, returned by a check in, or counted by a run."""

    record = models.ForeignKey(
        DepoRecord,
        on_delete=models.CASCADE,
        db_index=False,
        related_name="items",
        verbose_name=_("Record"),
    )
    equipment = models.ForeignKey(
        "resourcekits.Equipment",
        on_delete=models.CASCADE,
        db_index=False,
        related_name="depo_items",
        verbose_name=_("Equipment"),
    )
    # Check out only: when it was taken, and when it came back; empty while it is still out.
    checked_out_at = models.DateTimeField(null=True, blank=True, verbose_name=_("Checked out"))
    checked_in_at = models.DateTimeField(null=True, blank=True, verbose_name=_("Checked in"))
    # Check out only: the contents its packing plans listed; None when it was taken on its own.
    contents = models.JSONField(null=True, blank=True)
    # Check in only: the checked-out item this piece brings back.
    returns = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="returned_by",
        verbose_name=_("Returns"),
    )

    objects = DepoItemQuerySet.as_manager()

    class Meta:
        ordering = ["pk"]
        verbose_name = _("Depo item")
        verbose_name_plural = _("Depo items")
        constraints = [
            models.UniqueConstraint(
                fields=["record", "equipment"],
                name="depocontrol_item_once",
                condition=models.Q(checked_in_at__isnull=True, returns__isnull=True),
            )
        ]
        indexes = [
            models.Index(fields=["record"], name="depocontrol_item_record_idx"),
            models.Index(fields=["equipment"], name="depocontrol_item_equipment_idx"),
            models.Index(fields=["returns"], name="depocontrol_item_returns_idx"),
        ]

    def __str__(self):
        return self.equipment.title

    @transaction.atomic
    def bring_back(self, user, *, lost=False):
        """Check this item in, raising the stock by one even past what bookings have reserved.

        A lost item is closed without raising the stock, and the stock history says so.
        """
        drive = (
            VehicleBooking.objects
            .select_for_update(of=("self",))
            .filter(depo_records=self.record_id)
            .first()
        )
        record = DepoRecord.objects.select_for_update().get(pk=self.record_id)
        if not user.has_perm("depo.manage_equipment"):
            raise PermissionDenied
        if drive is not None and drive.closed_at is None:
            raise ValidationError(_("Check the equipment in once the drive has ended."))
        now = timezone.now()
        if not DepoItem.objects.out().filter(pk=self.pk).update(checked_in_at=now):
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


class DepoOrderQuerySet(models.QuerySet):
    def viewable_by(self, user):
        # Approvers and receivers read every order, anyone else only while they may see equipment.
        if user.has_perm("depo.approve_equipment_order") or user.has_perm(
            "depo.receive_equipment_order"
        ):
            return self
        return self if user.has_perm("resourcekits.view_equipment") else self.none()

    def with_people(self):
        return self.select_related("record", "user", "decided_by")


class DepoOrderManager(models.Manager.from_queryset(DepoOrderQuerySet)):
    def get_queryset(self):
        return super().get_queryset().filter(flow=DepoRecord.ORDER)


class DepoOrder(DepoRecord):
    Status = OrderStatus

    objects = DepoOrderManager()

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
        self.flow = DepoRecord.ORDER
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
        """The date a line's state is about: its delivery, its rejection, or when it is expected."""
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
        """When the order is expected in full, or its last delivery or decision once closed."""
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
        """This order under its row lock; with a step, refused unless it still waits for that one."""
        equipment_order = DepoOrder.objects.select_for_update().get(pk=self.pk)
        if expected is not None and equipment_order.status != expected:
            raise ValidationError(_("Unable to complete this action."))
        return equipment_order

    def posted_lines(self, positions):
        """The line numbers a form posted, each one of this order's."""
        if not positions:
            raise ValidationError(_("Check the form and try again."))
        field = IntegerField(min_value=0, max_value=len(self.lines) - 1)
        return {field.clean(position) for position in positions}

    @transaction.atomic
    def decide(self, user, approved, positions, expected=None):
        if not user.has_perm("depo.approve_equipment_order"):
            raise PermissionDenied
        equipment_order = self.locked(DepoOrder.Status.REQUESTED)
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
        """Move the expected delivery of one line that is still to come."""
        if not user.has_perm("depo.approve_equipment_order"):
            raise PermissionDenied
        equipment_order = self.locked()
        line = {str(n): line for n, line in enumerate(equipment_order.lines)}.get(position)
        if not expected or line not in equipment_order.open_lines:
            raise ValidationError(_("Unable to complete this action."))
        line["expected"] = str(expected)
        equipment_order.save(update_fields=["lines"])

    @transaction.atomic
    def receive(self, user, positions):
        if not user.has_perm("depo.receive_equipment_order"):
            raise PermissionDenied
        equipment_order = self.locked(DepoOrder.Status.APPROVED)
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
    """Each line's status under the piece it asks for; the order's history reads line by line."""
    return {
        f"{line.get('location', '')} {line.get('title', '')}": (
            str(OrderStatus(status).label) if (status := order.line_status(line)) else ""
        )
        for line in order.lines
    }


# The decision's user and time are the entry's own; the lines show through order_lines.
register_model_for_logging(
    DepoOrder,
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
            "drive",
            "vehicle",
        ],
        initial_recorders_func=lambda order: [DerivedFieldsLogRecorder(order_lines)],
    ),
)


@transaction.atomic
def change_schedule(plan, **values):
    """Change a maintenance plan under its row lock; saves only a change."""
    plan = MaintenancePlan.objects.select_for_update().get(pk=plan.pk)
    changed = [name for name, value in values.items() if getattr(plan, name) != value]
    for name in changed:
        setattr(plan, name, values[name])
    plan.save(update_fields=changed)


class WorkOrderQuerySet(models.QuerySet):
    def open(self):
        return self.filter(record__completed_at=None)

    def open_for(self, user, **subject):
        """Open work orders of one piece or these vehicles, annotated with open-deviation status."""
        on_vehicle = any(k.startswith("vehicle") for k in subject)
        field, related = (
            ("vehicle", "vehicle") if on_vehicle else ("equipment", "equipment__location")
        )
        qs = self.open().filter(plan__enabled=True, **subject).select_related("plan", related)
        if reports_deviations() and (Deviation := get_deviation_model()) is not None:
            visible_open = Deviation.objects.viewable_by(user).open()
            subject_ct = vehicle_content_type() if on_vehicle else ContentType.objects.get_for_model(Equipment)
            direct = visible_open.filter(
                subject_content_type=subject_ct,
                subject_object_id=models.OuterRef(f"{field}_id"),
            )
            via_link = DepoDeviationLink.objects.filter(
                **{f"{field}_id": models.OuterRef(f"{field}_id")},
                deviation_id__in=visible_open.values("pk"),
            )
            qs = qs.annotate(has_deviation=models.Exists(direct) | models.Exists(via_link))
        else:
            qs = qs.annotate(has_deviation=models.Value(False, output_field=models.BooleanField()))
        return (
            qs.order_by("vehicle__name", "pk")
            if on_vehicle
            else qs.prefetch_related("equipment__contents").order_by("pk")
        )

    def done_for(self, **subject):
        """The last 20 completed work orders of a piece or a vehicle, latest first."""
        related = "vehicle" if "vehicle" in subject else "equipment__location"
        return (
            self
            .filter(**subject)
            .exclude(record__completed_at=None)
            .select_related(related, "record__user", "record__drive__current_driver")
            .prefetch_related("record__deviation_links")
            .order_by("-record__completed_at")[:20]
        )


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
    vehicle = models.ForeignKey(
        "vehicles.Vehicle",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        db_index=False,
        related_name="work_orders",
    )
    plan = models.ForeignKey(
        MaintenancePlan,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="work_orders",
    )
    record = models.ForeignKey(
        DepoRecord,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=False,
        related_name="work_orders",
    )
    title = models.CharField(max_length=200, blank=True)
    due = models.DateField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["equipment", "record"], name="workorder_equipment_idx"),
            models.Index(fields=["vehicle", "record"], name="workorder_vehicle_idx"),
            models.Index(fields=["record"], name="workorder_record_idx"),
            models.Index(fields=["plan", "record"], name="workorder_plan_idx"),
        ]

    @property
    def reference(self):
        return f"WO-{self.pk}"

    @property
    def subject(self):
        """What the work order maintains: its vehicle, else its piece."""
        return self.vehicle if self.vehicle_id else self.equipment

    @property
    def subject_id(self):
        """The id its result is kept under: the vehicle's, else the piece's."""
        return self.vehicle_id or self.equipment_id
