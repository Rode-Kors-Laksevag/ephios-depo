from datetime import UTC, datetime, timedelta
from math import cos, radians

from django.conf import settings
from django.db.models import Max, Min, Q
from django.db.models.signals import post_delete, post_save, pre_delete
from django.dispatch import receiver
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _

from ephios.core.models import Notification
from ephios.core.signals import (
    HTML_HEAD,
    insert_html,
    nav_link,
    periodic_signal,
    register_group_permission_fields,
)
from ephios.extra.bootstrap import render_alert
from ephios.extra.permissions import PermissionField
from ephios.modellogging.log import update_log
from ephios.modellogging.recorders import InstanceActionType
from ephios_depo._compat import (
    HTML_TYPE_FORM,
    buttons_for,
    geozone_position,
    get_deviation_model,
    get_deviation_type_model,
    next_page,
)
from ephios_depo.dynamic_preferences_registry import (
    DepotDeviationType,
    VehicleDeviationType,
)
from ephios_depo.models import (
    DepoDeviationLink,
    DepoItem,
    WorkOrder,
    log_run,
    open_deviations_for,
    plan_vehicle_id,
    reports_deviations,
    vehicle_content_type,
)
from ephios_depo.notifications import (
    VEHICLE_MAINTENANCE_PERMISSIONS,
    MaintenanceDueNotification,
)
from ephios_depo.views.landing import DEPO_BUTTONS, RESOURCEKITS_FALLBACK_BUTTONS
from ephios_depo.views.packing import PackingListView
from ephios_resourcekits.models import MaintenancePlan
from ephios_resourcekits.signals import (
    checked_out_amount,
    packing_list_view,
)
from ephios_vehicles.models import Vehicle, VehicleTracker
from ephios_vehicles.signals import maintenance_due

PACKING_LIST = PackingListView.as_view()
# The packing pages belong to the drive or check out being packed, not to the Depo section.
PACKING_PAGES = {"booking_packing", "checkout_packing_list", "checkout_booking_packing"}
DEPOT_VIEW_PERMISSIONS = ("depo.manage_equipment", "resourcekits.view_equipment")


def geozone():
    """The configured home position and radius (default 300 m) each way, or None if unconfigured."""
    position = geozone_position()
    if position is None:
        return None
    latitude, longitude = position
    radius_meters = getattr(settings, "DEPO_GEOZONE_RADIUS_METERS", 300)
    north = radius_meters / 111_111.0
    east = north / max(cos(radians(latitude)), 1e-6)
    return Q(
        latitude__range=(latitude - north, latitude + north),
        longitude__range=(longitude - east, longitude + east),
    )


@receiver(insert_html, sender=HTML_HEAD, dispatch_uid="ephios_depo.signals.depo_css")
def depo_css(sender, request, **kwargs):
    return format_html('<link rel="stylesheet" href="{}">', static("depo/depo.css"))


@receiver(nav_link, dispatch_uid="ephios_depo.signals.nav_link")
def add_nav_link(sender, request, **kwargs):
    if not buttons_for(request, "depo", DEPO_BUTTONS, fallback=RESOURCEKITS_FALLBACK_BUTTONS):
        return []
    return [
        {
            "label": _("Depo"),
            "url": reverse("depo:landing"),
            "active": bool(
                request.resolver_match
                and request.resolver_match.app_name == "depo"
                and request.resolver_match.url_name not in PACKING_PAGES
            ),
        }
    ]


@receiver(
    register_group_permission_fields,
    dispatch_uid="ephios_depo.signals.register_group_permission_fields",
)
def group_permission_fields(sender, **kwargs):
    return [
        (
            "equipment_manage",
            PermissionField(
                label=_("Can perform a depo control"),
                help_text=_("If checked, users in this group can use Depo Control."),
                permissions=["depo.manage_equipment"],
            ),
        ),
        (
            "equipment_order_approve",
            PermissionField(
                label=_("Can manage equipment orders"),
                help_text=_(
                    "If checked, users in this group can approve, reject and receive equipment orders."
                ),
                permissions=["depo.approve_equipment_order", "depo.receive_equipment_order"],
            ),
        ),
    ]


PAGE_AFTER = {
    "sar_drive_started": "resourcekits:equipmentlist_list",
    "drive_ended": "depo:overview",
}


def page_after(sender, request, after, **kwargs):
    if after not in PAGE_AFTER or not request.user.has_perm("depo.manage_equipment"):
        return None
    return reverse(PAGE_AFTER[after])


if next_page is not None:
    next_page.connect(page_after, dispatch_uid="ephios_depo.signals.page_after")


@receiver(packing_list_view, dispatch_uid="ephios_depo.signals.packing_list_view")
def provide_packing_list_view(sender, request, **kwargs):
    return PACKING_LIST if request.user.has_perm("depo.manage_equipment") else None


@receiver(checked_out_amount, dispatch_uid="ephios_depo.signals.checked_out_amount")
def count_checked_out(sender, equipment, **kwargs):
    return DepoItem.objects.out().filter(equipment=equipment).count()


@receiver(periodic_signal, dispatch_uid="ephios_depo.signals.notify_due_maintenance")
def notify_due_maintenance(sender, **kwargs):
    sent = Notification.objects.filter(slug=MaintenanceDueNotification.slug)
    due = WorkOrder.objects.select_related("equipment__location", "vehicle").filter(
        record=None, plan__enabled=True, due__lte=timezone.localdate()
    )
    for order in due:
        day = order.due.isoformat()
        if not sent.filter(data__work_order=order.pk, data__due=day).exists():
            MaintenanceDueNotification.send(order.subject, due=day, work_order=order.pk)


@receiver(
    insert_html,
    sender="equipment_actions",
    dispatch_uid="ephios_depo.signals.equipment_actions",
)
def equipment_actions(sender, request, equipment, **kwargs):
    if request.user.has_perm("depo.manage_equipment"):
        active = " active" if request.resolver_match.url_name == "equipment_maintenance" else ""
        return format_html(
            '<li class="nav-item"><a class="nav-link{}" href="{}">{}</a></li>',
            active,
            reverse("depo:equipment_maintenance", args=[equipment.pk]),
            _("General"),
        )
    return ""


@receiver(
    post_save, sender=MaintenancePlan, dispatch_uid="ephios_depo.signals.open_work_order"
)
def open_work_order(sender, instance, **kwargs):
    """An enabled plan always keeps one open work order, due when the plan is (if it has a date)."""
    open_orders = WorkOrder.objects.filter(plan=instance, record=None)
    title = instance.maintenance_title or ""
    if not instance.enabled:
        open_orders.delete()
    elif not open_orders.update(title=title, due=instance.next_due) and not (
        instance.work_orders.open().exists()
    ):
        vehicle_id = plan_vehicle_id(instance)
        if instance.equipment_id is None and vehicle_id is None:
            return
        WorkOrder.objects.create(
            equipment_id=instance.equipment_id,
            vehicle_id=vehicle_id,
            plan=instance,
            title=title,
            due=instance.next_due,
        )


@receiver(
    post_delete,
    sender=Vehicle,
    dispatch_uid="ephios_depo.signals.cleanup_vehicle_maintenance_plans",
)
def cleanup_vehicle_maintenance_plans(sender, instance, **kwargs):
    """Remove generic MaintenancePlans targeting a deleted vehicle."""
    MaintenancePlan.objects.filter(
        target_content_type=vehicle_content_type(),
        target_object_id=instance.pk,
    ).delete()


def report_vehicle(vehicle, since, title, text, **values):
    """Open a deviation on the vehicle in the configured vehicle category, unless one
    of this title was opened after since."""
    if not reports_deviations():
        return
    Deviation = get_deviation_model()
    if Deviation is None:
        return
    from ephios_deviations.notifications import NewDeviationNotification

    title = title.format(vehicle=vehicle.name)
    if Deviation.objects.for_subject(vehicle).filter(title=title, created__gt=since).exists():
        return
    note = _("This deviation was created automatically.")
    text = f"{text.format(vehicle=vehicle.name, **values)}\n\n{note}"
    kind = VehicleDeviationType.get_value()
    deviation = Deviation.report(None, title, text, subject=vehicle, type=kind)
    NewDeviationNotification.send(deviation)


@receiver(periodic_signal, dispatch_uid="ephios_depo.signals.report_vehicles")
def report_vehicles(sender, **kwargs):
    """Out of the geozone with no drive in progress (once per trip out), and low fuel two hours
    into a stay in it (once per drop below the limit), each open a deviation."""
    if not reports_deviations():
        return
    zone = geozone()
    if zone is None:
        return
    for vehicle in Vehicle.objects.exclude(sender=""):
        limit = vehicle.fuel_limit
        last = VehicleTracker.objects.filter(imei=vehicle.sender).aggregate(
            home=Max("recorded_at", filter=zone),
            out=Max("recorded_at", filter=Q(latitude__isnull=False) & ~zone),
            full=Max("recorded_at", filter=Q(fuel__gte=limit or 0)),
        )
        home, out = last["home"], last["out"]
        full = last["full"] or datetime.min.replace(tzinfo=UTC)
        if home and out and out > home and not vehicle.bookings.unfinished().exists():
            text = _("{vehicle} has left the geozone without a registered driver, {time}.")
            when = date_format(timezone.localtime(home), "SHORT_DATETIME_FORMAT")
            report_vehicle(vehicle, home, _("Unregistered driving in {vehicle}"), text, time=when)
        wait = max(full, out or full)
        low = None not in (vehicle.fuel, limit) and vehicle.fuel < limit
        if low and home and home > wait and wait < timezone.now() - timedelta(hours=2):
            # xgettext:no-python-format
            text = _("The fuel level on {vehicle} is {fuel} %, the minimum level is {minimum} %.")
            title = _("Low fuel on {vehicle}")
            report_vehicle(vehicle, full, title, text, fuel=vehicle.fuel, minimum=limit)


@receiver(
    insert_html,
    sender=HTML_TYPE_FORM,
    dispatch_uid="ephios_depo.signals.deviation_type_warning",
)
def deviation_type_warning(sender, request, object, **kwargs):
    DeviationType = get_deviation_type_model()
    if (
        DeviationType is not None
        and isinstance(object, DeviationType)
        and object
        in (
            DepotDeviationType.get_value(),
            VehicleDeviationType.get_value(),
        )
    ):
        return render_alert(
            _(
                "This category is used by automatic deviations. We advise to not change its meaning."
            ),
            "warning",
            dismissible=False,
        )
    return ""


@receiver(
    insert_html,
    sender="vehicle_deviations",
    dispatch_uid="ephios_depo.signals.vehicle_deviations",
)
def vehicle_deviations(sender, request, vehicle, **kwargs):
    reports = open_deviations_for(request.user, vehicle=vehicle)
    if reports is None:
        return ""
    from ephios_deviations.views import list_context

    return render_to_string(
        "depo/fragments/vehicle_deviations.html",
        {"reports_deviations": True, **list_context(reports, request.user)},
        request=request,
    )


@receiver(
    insert_html,
    sender="vehicle_work_orders",
    dispatch_uid="ephios_depo.signals.vehicle_work_orders",
)
def vehicle_work_orders(sender, request, vehicle=None, vehicles=None, **kwargs):
    if not request.user.has_perms(DEPOT_VIEW_PERMISSIONS):
        return ""
    targets = [vehicle] if vehicle is not None else vehicles
    rows = WorkOrder.objects.open_for(request.user, vehicle__in=targets)
    # Stripped, so that no rows read as nothing to show.
    return render_to_string("depo/fragments/open_work_orders.html", {"rows": rows}).strip()


@receiver(
    insert_html,
    sender="vehicle_maintenance_history",
    dispatch_uid="ephios_depo.signals.vehicle_maintenance_history",
)
def vehicle_maintenance_history(sender, request, vehicle, **kwargs):
    if not request.user.has_perms(DEPOT_VIEW_PERMISSIONS):
        return ""
    return render_to_string(
        "vehicles/fragments/booking_list.html",
        {
            "heading": _("Maintenance history"),
            "icon": "history",
            "rows": WorkOrder.objects.done_for(vehicle=vehicle),
            "done": True,
            "items_template": "depo/fragments/open_work_orders.html",
            "nothing_here": _("No maintenance recorded yet."),
        },
    )


@receiver(
    insert_html,
    sender="vehicle_add_maintenance",
    dispatch_uid="ephios_depo.signals.vehicle_add_maintenance",
)
def vehicle_add_maintenance(sender, request, vehicle, **kwargs):
    if not request.user.has_perms(VEHICLE_MAINTENANCE_PERMISSIONS):
        return ""
    return format_html(
        '<li><a class="dropdown-item" href="{}?vehicle={}"><span class="fas fa-wrench"></span> {}</a></li>',
        reverse("depo:maintenance_add"),
        vehicle.pk,
        _("Add maintenance"),
    )


@receiver(maintenance_due, dispatch_uid="ephios_depo.signals.vehicle_maintenance_due")
def vehicle_maintenance_due(sender, vehicles, **kwargs):
    """The day the soonest open work order of each vehicle is due."""
    return dict(
        WorkOrder.objects
        .open()
        .filter(vehicle__in=vehicles, plan__enabled=True, due__isnull=False)
        .values("vehicle")
        .annotate(day=Min("due"))
        .values_list("vehicle", "day")
    )


def log_deleted_run_deviation(sender, instance, **kwargs):
    link = DepoDeviationLink.objects.filter(deviation_id=instance.pk).select_related("record").first()
    if link is not None:
        log_run(instance, link.record)
        update_log(instance, InstanceActionType.DELETE)


def cleanup_deleted_deviation_links(sender, instance, **kwargs):
    DepoDeviationLink.objects.filter(deviation_id=instance.pk).delete()


if (_Deviation := get_deviation_model()) is not None:
    pre_delete.connect(
        log_deleted_run_deviation,
        sender=_Deviation,
        dispatch_uid="ephios_depo.signals.log_deleted_run_deviation",
    )
    post_delete.connect(
        cleanup_deleted_deviation_links,
        sender=_Deviation,
        dispatch_uid="ephios_depo.signals.cleanup_deleted_deviation_links",
    )
