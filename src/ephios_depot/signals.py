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
from ephios.core.plugins import is_receiver_path_enabled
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
from ephios_depot.integrations import (
    get_deviation_model,
    get_deviation_type_model,
    get_vehicle_booking_model,
    get_vehicle_model,
    vehicle_content_type,
    vehicles_installed,
)
from ephios_depot.models import (
    DepotDeviationLink,
    DepotRecord,
    MaintenancePlan,
    WorkOrder,
    hydrate_workorder_vehicles,
    log_run,
    plan_vehicle_id,
    reports_deviations,
)
from ephios_depot.notifications import (
    VEHICLE_MAINTENANCE_PERMISSIONS,
    EquipmentNotification,
    MaintenanceDueNotification,
)
from ephios_depot.views.landing import depot_action_buttons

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

NON_DEPOT_NAV_PAGES = {
    "booking_packing",
    "checkout_packing_list",
    "checkout_booking_packing",
    "set_deviation_category",
    *EQUIPMENT_URL_NAMES,
    *PACKING_LIST_URL_NAMES,
}
DEPOT_VIEW_PERMISSIONS = ("depot.manage_equipment", "depot.view_equipment")


@receiver(insert_html, sender=HTML_HEAD, dispatch_uid="ephios_depot.signals.depot_css")
def depot_css(sender, request, **kwargs):
    return format_html('<link rel="stylesheet" href="{}">', static("depot/depot.css"))


@receiver(nav_link, dispatch_uid="ephios_depot.signals.nav_link")
def add_nav_link(sender, request, **kwargs):
    links = []
    match = getattr(request, "resolver_match", None)
    in_app = bool(match and match.app_name == "depot")
    if depot_action_buttons(request.user):
        links.append({
            "label": _("Depot"),
            "url": reverse("depot:landing"),
            "active": in_app and match.url_name not in NON_DEPOT_NAV_PAGES,
        })
    if request.user.has_perm("depot.view_equipment"):
        links.append({
            "label": _("Equipment"),
            "url": reverse_lazy("depot:equipment_list"),
            "active": in_app and match.url_name in EQUIPMENT_URL_NAMES,
        })
    if request.user.has_perm("depot.view_equipment_list"):
        links.append({
            "label": _("Packing lists"),
            "url": reverse_lazy("depot:equipmentlist_list"),
            "active": in_app and match.url_name in PACKING_LIST_URL_NAMES,
        })
    return links


@receiver(
    insert_html,
    sender="deviation_settings",
    dispatch_uid="ephios_depot.signals.deviation_settings",
)
def deviation_settings(sender, request, **kwargs):
    if not (request.user.has_perm("deviations.change_deviationtype") and reports_deviations()):
        return ""
    DeviationType = get_deviation_type_model()
    if DeviationType is None or not DeviationType.objects.exists():
        return ""
    from ephios_depot.views.deviation_settings import DepotDeviationCategoryForm

    return render_to_string(
        "depot/fragments/deviation_category_setting.html",
        {"form": DepotDeviationCategoryForm()},
        request=request,
    )


@receiver(
    register_group_permission_fields,
    dispatch_uid="ephios_depot.signals.register_group_permission_fields",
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
                permissions=["depot.view_equipment", "depot.view_equipment_location"],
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
                    "depot.add_equipment",
                    "depot.change_equipment",
                    "depot.delete_equipment",
                    "depot.add_equipment_location",
                    "depot.change_equipment_location",
                    "depot.delete_equipment_location",
                ],
            ),
        ),
        (
            "packing_view",
            PermissionField(
                label=_("Can view packing lists"),
                help_text=_("If checked, users in this group can view packing lists."),
                permissions=["depot.view_equipment_list"],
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
                    "depot.add_equipment_list",
                    "depot.change_equipment_list",
                    "depot.delete_equipment_list",
                ],
            ),
        ),
        (
            "equipment_manage",
            PermissionField(
                label=_("Can perform a depot control"),
                help_text=_("If checked, users in this group can use Depot Control."),
                permissions=["depot.manage_equipment"],
            ),
        ),
        (
            "equipment_order_approve",
            PermissionField(
                label=_("Can manage equipment orders"),
                help_text=_(
                    "If checked, users in this group can approve, reject and receive equipment orders."
                ),
                permissions=["depot.approve_equipment_order", "depot.receive_equipment_order"],
            ),
        ),
    ]


@receiver(
    register_notification_types,
    dispatch_uid="ephios_depot.signals.register_equipment_notification_types",
)
def register_equipment_notification_types(sender, **kwargs):
    return EquipmentNotification.__subclasses__()


@receiver(periodic_signal, dispatch_uid="ephios_depot.signals.notify_due_maintenance")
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
    dispatch_uid="ephios_depot.signals.equipment_actions",
)
def equipment_actions(sender, request, equipment, **kwargs):
    if request.user.has_perm("depot.manage_equipment"):
        active = " active" if request.resolver_match.url_name == "equipment_maintenance" else ""
        return format_html(
            '<li class="nav-item"><a class="nav-link{}" href="{}">{}</a></li>',
            active,
            reverse("depot:equipment_maintenance", args=[equipment.pk]),
            _("General"),
        )
    return ""


@receiver(
    post_save, sender=MaintenancePlan, dispatch_uid="ephios_depot.signals.open_work_order"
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
    DepotRecord.objects.filter(vehicle_id=instance.pk).update(vehicle_id=None)
    DepotDeviationLink.objects.filter(vehicle_id=instance.pk).update(vehicle_id=None)


def protect_deleted_drive(sender, instance, **kwargs):
    records = DepotRecord.objects.filter(drive_id=instance.pk)
    if not is_receiver_path_enabled("ephios_depot"):
        records.update(drive_id=None)
        return
    protected = list(records)
    if protected:
        raise ProtectedError(
            "Cannot delete drive with attached DepotRecord(s).",
            protected,
        )


@receiver(
    insert_html,
    sender="vehicle_work_orders",
    dispatch_uid="ephios_depot.signals.vehicle_work_orders",
)
def vehicle_work_orders(sender, request, vehicle=None, vehicles=None, **kwargs):
    if not request.user.has_perms(DEPOT_VIEW_PERMISSIONS):
        return ""
    targets = [vehicle] if vehicle is not None else vehicles
    rows = WorkOrder.objects.open_for(request.user, vehicle__in=targets)
    return render_to_string("depot/fragments/open_work_orders.html", {"rows": rows}).strip()


@receiver(
    insert_html,
    sender="vehicle_maintenance_history",
    dispatch_uid="ephios_depot.signals.vehicle_maintenance_history",
)
def vehicle_maintenance_history(sender, request, vehicle, **kwargs):
    if not request.user.has_perms(DEPOT_VIEW_PERMISSIONS):
        return ""
    return render_to_string(
        "depot/fragments/section_list.html",
        {
            "heading": _("Maintenance history"),
            "icon": "history",
            "rows": WorkOrder.objects.done_for(vehicle=vehicle),
            "done": True,
            "items_template": "depot/fragments/open_work_orders.html",
            "nothing_here": _("No maintenance recorded yet."),
        },
    )


@receiver(
    insert_html,
    sender="vehicle_add_maintenance",
    dispatch_uid="ephios_depot.signals.vehicle_add_maintenance",
)
def vehicle_add_maintenance(sender, request, vehicle, **kwargs):
    if not request.user.has_perms(VEHICLE_MAINTENANCE_PERMISSIONS):
        return ""
    return format_html(
        '<li><a class="dropdown-item" href="{}?vehicle={}"><span class="fas fa-wrench"></span> {}</a></li>',
        reverse("depot:maintenance_add"),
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
        vehicle_maintenance_due, dispatch_uid="ephios_depot.signals.vehicle_maintenance_due"
    )
    if (_Vehicle := get_vehicle_model()) is not None:
        post_delete.connect(
            cleanup_deleted_vehicle,
            sender=_Vehicle,
            dispatch_uid="ephios_depot.signals.cleanup_deleted_vehicle",
        )
    if (_VehicleBooking := get_vehicle_booking_model()) is not None:
        pre_delete.connect(
            protect_deleted_drive,
            sender=_VehicleBooking,
            dispatch_uid="ephios_depot.signals.protect_deleted_drive",
        )


# --- Optional ephios-deviations integrations ---


def log_deleted_run_deviation(sender, instance, **kwargs):
    if not is_receiver_path_enabled("ephios_depot"):
        return
    link = DepotDeviationLink.objects.filter(deviation_id=instance.pk).select_related("record").first()
    if link is not None:
        log_run(instance, link.record)
        update_log(instance, InstanceActionType.DELETE)


def cleanup_deleted_deviation_links(sender, instance, **kwargs):
    DepotDeviationLink.objects.filter(deviation_id=instance.pk).delete()


if (_Deviation := get_deviation_model()) is not None:
    pre_delete.connect(
        log_deleted_run_deviation,
        sender=_Deviation,
        dispatch_uid="ephios_depot.signals.log_deleted_run_deviation",
    )
    post_delete.connect(
        cleanup_deleted_deviation_links,
        sender=_Deviation,
        dispatch_uid="ephios_depot.signals.cleanup_deleted_deviation_links",
    )
