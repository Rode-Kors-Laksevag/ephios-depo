from django.apps import apps
from django.contrib.auth.management import create_permissions
from django.contrib.auth.models import Permission
from django.urls import reverse
from django.utils import timezone

from ephios.core.models import Notification, UserProfile
from ephios_depo.models import DepoOrder
from ephios_depo.notifications import MaintenanceDueNotification
from tests.conftest import CapabilityTestCase, only
from tests.conftest import set_schedule


class DepotCapabilityTests(CapabilityTestCase):
    def test_the_maintenance_notification_follows_the_change_grant(self):
        set_schedule(self.equipment, enabled=True, next_due=timezone.localdate())
        self.grant("resourcekits.change_equipment")
        handler = MaintenanceDueNotification
        handler.send(self.equipment)
        notification = Notification.objects.get(slug=handler.slug, user=self.user)
        self.assertFalse(handler.is_obsolete(notification))
        self.assertFalse(Notification.objects.filter(slug=handler.slug, user=self.other).exists())
        self.revoke("resourcekits.change_equipment")
        notification = Notification.objects.get(pk=notification.pk)
        self.assertTrue(handler.is_obsolete(notification))

    def test_the_depot_page_offers_only_what_the_user_holds(self):
        with only("ephios_depo", "ephios_resourcekits"):
            response = self.client.get(reverse("depo:landing"))
            self.assertAllowed(response)
            self.assertEqual([button["label"] for button in response.context["action_buttons"]], [])
            self.grant("resourcekits.view_equipment")
            response = self.client.get(reverse("depo:landing"))
            self.assertIn(
                "Equipment", [str(button["label"]) for button in response.context["action_buttons"]]
            )

    def test_the_order_permissions_belong_to_the_order_model_and_survive_a_migrate(self):
        names = (
            "depo.manage_equipment",
            "depo.approve_equipment_order",
            "depo.receive_equipment_order",
        )
        self.grant(*names)
        create_permissions(apps.get_app_config("depo"), verbosity=0)
        user = UserProfile.objects.get(pk=self.user.pk)
        for name in names:
            self.assertTrue(user.has_perm(name), name)
        orders = Permission.objects.filter(
            content_type__app_label="depo",
            codename__in=[name.split(".", 1)[1] for name in names[1:]],
        )
        self.assertEqual(
            {permission.content_type.model_class() for permission in orders}, {DepoOrder}
        )
