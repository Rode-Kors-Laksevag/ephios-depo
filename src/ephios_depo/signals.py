from datetime import UTC, datetime, timedelta
from math import cos, isfinite, radians

from django.db.models import Max, Min, ProtectedError, Q
from django.db.models.signals import post_delete, post_save, pre_delete
from django.dispatch import receiver
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from dynamic_preferences.registries import global_preferences_registry

from ephios.core.models import Notification
from ephios.core.signals import (
    HTML_HEAD,
    insert_html,
    nav_link,
    periodic_signal,
    register_group_permission_fields,
    register_notification_types,
    settings_sections,
)
from ephios.core.views.settings import SETTINGS_MANAGEMENT_SECTION_KEY
from ephios.extra.permissions import PermissionField
from ephios.modellogging.log import update_log
from ephios.modellogging.recorders import InstanceActionType
from ephios_depo.dynamic_preferences_registry import VehicleDeviationType
from ephios_depo.integrations import (
    get_deviation_model,
    get_vehicle_booking_model,
    get_vehicle_model,
    get_vehicle_tracker_model,
    has_vehicles,
    vehicle_content_type,
    vehicles_installed,
)
from ephios_depo.models import (
    DepoDeviationLink,
    DepoRecord,
    MaintenancePlan,
    WorkOrder,
    hydrate_workorder_vehicles,
    log_run,
    open_deviations_for,
    plan_vehicle_id,
    reports_deviations,
)
from ephios_depo.notifications import (
    VEHICLE_MAINTENANCE_PERMISSIONS,
    EquipmentNotification,
    MaintenanceDueNotification,
)
from ephios_depo.views.landing import depot_action_buttons

EQUIPMENT_URL_NAMES = frozenset({
    "equipment_list",
    "equipment_add",
    "equipment_edit",
    "equipment_delete",
    "equipment_detail",
    "equipment_locations",
    "equipment_location_delete",
})

PACKING_LIST_URL_NAMES = frozenset({
    "equipmentlist_list",
    "equipmentlist_create",
    "equipmentlist_edit",
    "equipmentlist_delete",
    "equipmentlist_detail",
    "equipmentlist_detail_pdf",
})

NON_DEPO_NAV_PAGES = {
    "booking_packing",
    "checkout_packing_list",
    "checkout_booking_packing",
    "settings",
    *EQUIPMENT_URL_NAMES,
    *PACKING_LIST_URL_NAMES,
}
DEPOT_VIEW_PERMISSIONS = ("depo.manage_equipment", "depo.view_equipment")


def geozone():
    """The configured home position and radius (default 300 m) each way, or None if unconfigured."""
    preferences = global_preferences_registry.manager()
    raw_lat = (preferences.get("depo__geozone_latitude", no_cache=True) or "").strip()
    raw_lon = (preferences.get("depo__geozone_longitude", no_cache=True) or "").strip()
    if not raw_lat or not raw_lon:
        return None
    try:
        latitude, longitude = float(raw_lat), float(raw_lon)
    except ValueError:
        return None
    if not (isfinite(latitude) and isfinite(longitude)):
        return None
    radius_meters = preferences.get("depo__geozone_radius_meters", no_cache=True) or 300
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
    links = []
    match = getattr(request, "resolver_match", None)
    in_app = bool(match and match.app_name == "depo")
    if depot_action_buttons(request.user):
        links.append({
            "label": _("Depo"),
            "url": reverse("depo:landing"),
            "active": in_app and match.url_name not in NON_DEPO_NAV_PAGES,
        })
    if request.user.has_perm("depo.view_equipment"):
        links.append({
            "label": _("Equipment"),
            "url": reverse_lazy("depo:equipment_list"),
            "active": in_app and match.url_name in EQUIPMENT_URL_NAMES,
        })
    if request.user.has_perm("depo.view_equipment_list"):
        links.append({
            "label": _("Packing lists"),
            "url": reverse_lazy("depo:equipmentlist_list"),
            "active": in_app and match.url_name in PACKING_LIST_URL_NAMES,
        })
    return links


@receiver(settings_sections, dispatch_uid="ephios_depo.signals.settings_sections")
def add_settings_section(sender, request, **kwargs):
    if not request.user.is_staff:
        return []
    match = request.resolver_match
    return [
        {
            "label": _("Depo"),
            "url": reverse("depo:settings"),
            "group": SETTINGS_MANAGEMENT_SECTION_KEY,
            "active": bool(match and match.app_name == "depo" and match.url_name == "settings"),
        }
    ]


@receiver(
    register_group_permission_fields,
    dispatch_uid="ephios_depo.signals.register_group_permission_fields",
)
def group_permission_fields(sender, **kwargs):
    return [
        (
            "equipment_view",
            PermissionField(
                label=_("Can view equipment"),
                help_text=_(
                    "If checked, users in this group can view equipment and where it is stored."
                ),
                permissions=["depo.view_equipment", "depo.view_equipment_location"],
            ),
        ),
        (
            "equipment_change",
            PermissionField(
                label=_("Can edit equipment"),
                help_text=_(
                    "If checked, users in this group can add, edit and delete equipment and "
                    "equipment locations."
                ),
                permissions=[
                    "depo.add_equipment",
                    "depo.change_equipment",
                    "depo.delete_equipment",
                    "depo.add_equipment_location",
                    "depo.change_equipment_location",
                    "depo.delete_equipment_location",
                ],
            ),
        ),
        (
            "packing_view",
            PermissionField(
                label=_("Can view packing lists"),
                help_text=_("If checked, users in this group can view packing lists."),
                permissions=["depo.view_equipment_list"],
            ),
        ),
        (
            "packing_change",
            PermissionField(
                label=_("Can edit packing lists"),
                help_text=_(
                    "If checked, users in this group can create, edit and delete packing lists."
                ),
                permissions=[
                    "depo.add_equipment_list",
                    "depo.change_equipment_list",
                    "depo.delete_equipment_list",
                ],
            ),
        ),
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


@receiver(
    register_notification_types,
    dispatch_uid="ephios_depo.signals.register_equipment_notification_types",
)
def register_equipment_notification_types(sender, **kwargs):
    return EquipmentNotification.__subclasses__()


@receiver(periodic_signal, dispatch_uid="ephios_depo.signals.notify_due_maintenance")
def notify_due_maintenance(sender, **kwargs):
    sent = Notification.objects.filter(slug=MaintenanceDueNotification.slug)
    due = hydrate_workorder_vehicles(
        WorkOrder.objects.select_related("equipment__location").filter(
            record=None, plan__enabled=True, due__lte=timezone.localdate()
        )
    )
    for order in due:
        if order.subject is None:
            continue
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


# --- Optional ephios-vehicles integrations ---


def cleanup_deleted_vehicle(sender, instance, **kwargs):
    if (vct := vehicle_content_type()) is not None:
        MaintenancePlan.objects.filter(
            target_content_type=vct,
            target_object_id=instance.pk,
        ).delete()
    WorkOrder.objects.filter(vehicle_id=instance.pk).delete()
    DepoRecord.objects.filter(vehicle_id=instance.pk).update(vehicle_id=None)
    DepoDeviationLink.objects.filter(vehicle_id=instance.pk).update(vehicle_id=None)


def protect_deleted_drive(sender, instance, **kwargs):
    protected = list(DepoRecord.objects.filter(drive_id=instance.pk))
    if protected:
        raise ProtectedError(
            "Cannot delete drive with attached DepoRecord(s).",
            protected,
        )


def report_vehicle(vehicle, since, title, text, **values):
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
    if not (has_vehicles() and reports_deviations()):
        return
    zone = geozone()
    if zone is None:
        return
    Vehicle = get_vehicle_model()
    VehicleTracker = get_vehicle_tracker_model()
    if Vehicle is None or VehicleTracker is None:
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
        "depo/fragments/section_list.html",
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


def vehicle_maintenance_due(sender, vehicles, **kwargs):
    ids = [v.pk if hasattr(v, "pk") else v for v in vehicles]
    return dict(
        WorkOrder.objects
        .open()
        .filter(vehicle_id__in=ids, plan__enabled=True, due__isnull=False)
        .values("vehicle_id")
        .annotate(day=Min("due"))
        .values_list("vehicle_id", "day")
    )


if vehicles_installed():
    from ephios_vehicles.signals import maintenance_due

    maintenance_due.connect(
        vehicle_maintenance_due, dispatch_uid="ephios_depo.signals.vehicle_maintenance_due"
    )
    if (_Vehicle := get_vehicle_model()) is not None:
        post_delete.connect(
            cleanup_deleted_vehicle,
            sender=_Vehicle,
            dispatch_uid="ephios_depo.signals.cleanup_deleted_vehicle",
        )
    if (_VehicleBooking := get_vehicle_booking_model()) is not None:
        pre_delete.connect(
            protect_deleted_drive,
            sender=_VehicleBooking,
            dispatch_uid="ephios_depo.signals.protect_deleted_drive",
        )


# --- Optional ephios-deviations integrations ---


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
