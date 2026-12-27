from datetime import date

from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from ephios.core.models import Notification
from ephios.core.templatetags.settings_extras import make_absolute
from ephios.extra.permissions import ObjectSupportingModelBackend
from ephios_resourcekits.models import Equipment
from ephios_resourcekits.notifications import EquipmentNotification
from ephios_vehicles.models import Vehicle

try:
    from ephios_deviations.notifications import NewDeviationNotification
except ImportError:
    NewDeviationNotification = None

# Whoever may set a vehicle's maintenance: they work in the depot and may change vehicles.
VEHICLE_MAINTENANCE_PERMISSIONS = ["depo.manage_equipment", "vehicles.change_vehicle"]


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


class MaintenanceDueNotification(EquipmentNotification):
    slug = "maintenance_due"
    title = _("Equipment requires maintenance")
    subject = _("{equipment} requires maintenance")
    body = _("{equipment} is due for maintenance.")

    @classmethod
    def send(cls, equipment, **additional_data):
        """A vehicle's maintenance goes to whoever may set it: in the depot, and changing vehicles."""
        if not isinstance(equipment, Vehicle):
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
        data = notification.data
        if "vehicle" in data:
            if not notification.user.has_perms(VEHICLE_MAINTENANCE_PERMISSIONS):
                return True
            model, key = Vehicle, "vehicle"
        else:
            if super().is_obsolete(notification):
                return True
            if "work_order" not in data:
                return False
            model, key = Equipment, "equipment"
        return not model.objects.filter(
            pk=data[key], work_orders__pk=data["work_order"], work_orders__record=None
        ).exists()

    @classmethod
    def get_actions(cls, notification):
        if "work_order" not in notification.data:
            return super().get_actions(notification)
        url = reverse("depo:work_order", kwargs={"pk": notification.data["work_order"]})
        return [(str(_("Maintenance")), make_absolute(url))]
