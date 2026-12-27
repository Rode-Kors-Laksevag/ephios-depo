from django.db.models import Min, ProtectedError
from django.db.models.signals import post_delete, post_save, pre_delete
from django.dispatch import receiver
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _

from ephios.core.models import Notification
from ephios.core.signals import (
    HTML_HEAD,
    insert_html,
    nav_link,
    periodic_signal,
    register_group_permission_fields,
    register_notification_types,
)
from ephios.extra.permissions import PermissionField
from ephios.modellogging.log import update_log
from ephios.modellogging.recorders import InstanceActionType
from ephios_depo.integrations import (
    get_deviation_model,
    get_vehicle_booking_model,
    get_vehicle_model,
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
    *EQUIPMENT_URL_NAMES,
    *PACKING_LIST_URL_NAMES,
}
DEPOT_VIEW_PERMISSIONS = ("depo.manage_equipment", "depo.view_equipment")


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
            "label": _("Depot"),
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
                label=_("Can perform a depot control"),
                help_text=_("If checked, users in this group can use Depot Control."),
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
