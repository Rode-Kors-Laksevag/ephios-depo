from datetime import date

from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from ephios.core.models import Notification
from ephios.core.services.notifications.types import AbstractNotificationHandler
from ephios.core.templatetags.settings_extras import make_absolute
from ephios.extra.permissions import ObjectSupportingModelBackend
from ephios_depot.integrations import get_vehicle_model, is_vehicle_instance

try:
    from ephios_deviations.notifications import NewDeviationNotification
except ImportError:
    NewDeviationNotification = None

# Whoever may set a vehicle's maintenance: they work in the depot and may change vehicles.
VEHICLE_MAINTENANCE_PERMISSIONS = ["depot.manage_equipment", "vehicles.change_vehicle"]


def needs_restock(amount, min_amount):
    return amount is not None and min_amount is not None and amount < min_amount


if NewDeviationNotification is not None:

    class EquipmentShortfallNotification(NewDeviationNotification):
        slug = "deviations_equipment_shortfall"
        title = _("Equipment went out short")

        @classmethod
        def get_subject(cls, notification):
            return _("Equipment missing: {deviation}").format(
                deviation=notification.data["deviation_title"]
            )

else:
    EquipmentShortfallNotification = None


class EquipmentNotification(AbstractNotificationHandler):
    @classmethod
    def send(cls, equipment, **additional_data):
        for user in ObjectSupportingModelBackend().with_perm("depot.change_equipment"):
            Notification.objects.create(
                slug=cls.slug,
                user=user,
                data={
                    "equipment": equipment.pk,
                    "equipment_title": str(equipment),
                    **additional_data,
                },
            )

    @classmethod
    def is_obsolete(cls, notification):
        from ephios_depot.models import Equipment

        try:
            equipment = Equipment.objects.get(pk=notification.data["equipment"])
        except Equipment.DoesNotExist:
            return True
        return not equipment.may_change(notification.user) or not cls.still_wanted(equipment)

    @classmethod
    def get_rows(cls, notification):
        return [(_("Equipment"), notification.data["equipment_title"])]

    @classmethod
    def get_actions(cls, notification):
        pk = notification.data["equipment"]
        url = reverse("depot:equipment_detail", kwargs={"pk": pk})
        return [(str(_("View equipment")), make_absolute(url))]

    @classmethod
    def get_subject(cls, notification):
        return cls.subject.format(equipment=notification.data["equipment_title"])

    @classmethod
    def get_body(cls, notification):
        return cls.body.format(equipment=notification.data["equipment_title"])


class EquipmentRestockNotification(EquipmentNotification):
    slug = "equipment_restock"
    title = _("Equipment stock below minimum")
    subject = _("{equipment} stock below minimum")
    body = _("There is less {equipment} left than there should be.")

    @classmethod
    def get_heading(cls, notification):
        return _("Low stock of {equipment}").format(equipment=notification.data["equipment_title"])

    @classmethod
    def get_lead(cls, notification):
        return _("The stock is below the minimum quantity.")

    @classmethod
    def get_rows(cls, notification):
        from ephios_depot.models import Equipment

        equipment = Equipment.objects.get(pk=notification.data["equipment"])
        rows = [(_("In stock"), equipment.owned_amount), (_("Minimum"), equipment.min_amount)]
        return super().get_rows(notification) + rows

    @classmethod
    def still_wanted(cls, equipment):
        return needs_restock(equipment.owned_amount, equipment.min_amount)


class MaintenanceDueNotification(EquipmentNotification):
    slug = "maintenance_due"
    title = _("Equipment requires maintenance")
    subject = _("{equipment} requires maintenance")
    body = _("{equipment} is due for maintenance.")

    @classmethod
    def send(cls, equipment, **additional_data):
        """A vehicle's maintenance goes to whoever may set it: in the depot, and changing vehicles."""
        if not is_vehicle_instance(equipment):
            super().send(equipment, **additional_data)
            return
        backend = ObjectSupportingModelBackend()
        depot, vehicles = (backend.with_perm(name) for name in VEHICLE_MAINTENANCE_PERMISSIONS)
        data = {"vehicle": equipment.pk, "equipment_title": str(equipment), **additional_data}
        for user in vehicles.filter(pk__in=depot):
            Notification.objects.create(slug=cls.slug, user=user, data=data)

    @classmethod
    def get_lead(cls, notification):
        return ""

    @classmethod
    def get_rows(cls, notification):
        due = date.fromisoformat(str(notification.data["due"]))
        subject = (
            [(_("Vehicle"), notification.data["equipment_title"])]
            if "vehicle" in notification.data
            else super().get_rows(notification)
        )
        return [*subject, (_("Due date"), f"{due:%d.%m.%Y}")]

    @classmethod
    def still_wanted(cls, equipment):
        return equipment.maintenance_plans.filter(
            enabled=True, next_due__lte=timezone.localdate()
        ).exists()

    @classmethod
    def is_obsolete(cls, notification):
        """A reminder is done with once its work order is started or closed."""
        from ephios_depot.models import Equipment, WorkOrder

        data = notification.data
        if "vehicle" in data:
            if not notification.user.has_perms(VEHICLE_MAINTENANCE_PERMISSIONS):
                return True
            Vehicle = get_vehicle_model()
            if Vehicle is None or not Vehicle.objects.filter(pk=data["vehicle"]).exists():
                return True
            return not WorkOrder.objects.filter(
                pk=data["work_order"], vehicle_id=data["vehicle"], record=None
            ).exists()
        if super().is_obsolete(notification):
            return True
        if "work_order" not in data:
            return False
        return not Equipment.objects.filter(
            pk=data["equipment"], work_orders__pk=data["work_order"], work_orders__record=None
        ).exists()

    @classmethod
    def get_actions(cls, notification):
        if "work_order" not in notification.data:
            return super().get_actions(notification)
        url = reverse("depot:work_order", kwargs={"pk": notification.data["work_order"]})
        return [(str(_("Maintenance")), make_absolute(url))]
