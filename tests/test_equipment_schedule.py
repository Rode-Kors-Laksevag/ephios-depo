from datetime import date, timedelta

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from ephios.core.models import Notification, UserProfile
from ephios.core.services.notifications.types import enabled_notification_types
from ephios.core.signals import register_group_permission_fields, register_notification_types
from ephios_depo.notifications import MaintenanceDueNotification
from ephios_depo.signals import notify_due_maintenance
from ephios_resourcekits.models import Equipment, EquipmentLocation
from tests.conftest import LOCAL_PLUGINS, only
from tests.conftest import scheduled, set_schedule

EMPTY_CONTENTS = {"contents-TOTAL_FORMS": 0, "contents-INITIAL_FORMS": 0}
WITHOUT_DEPO = [plugin for plugin in LOCAL_PLUGINS if plugin != "ephios_depo"]


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
class EquipmentScheduleTests(TestCase):
    """What Depo Control adds to the equipment pages, and that it is gone with Depo Control off."""

    def setUp(self):
        self.user = UserProfile.objects.create(
            email="equipment-schedule@example.test", display_name="Schedule", is_superuser=True
        )
        self.client.force_login(self.user)
        self.equipment = Equipment.objects.create(
            title="Batteries", amount=10, location=EquipmentLocation.objects.create(name="Store")
        )
        self.edit = reverse("resourcekits:equipment_edit", args=[self.equipment.pk])

    def save_form(self, next_due):
        return self.client.post(
            self.edit,
            {
                **EMPTY_CONTENTS,
                "title": "Batteries",
                "location": self.equipment.location_id,
                "amount": 10,
                "next_due": next_due,
            },
        )

    def test_the_equipment_form_cannot_change_the_maintenance_date(self):
        set_schedule(self.equipment, enabled=True, next_due=date(2026, 10, 1))
        page = self.client.get(self.edit)
        self.assertNotContains(page, 'name="next_due"')
        self.assertEqual(self.save_form("2026-11-01").status_code, 302)
        self.assertEqual(scheduled(self.equipment).next_due, date(2026, 10, 1))
        self.assertTrue(scheduled(self.equipment).enabled)
        self.assertNotContains(
            self.client.get(reverse("resourcekits:equipment_add")), 'name="next_due"'
        )
        added = self.client.post(
            reverse("resourcekits:equipment_add"),
            {
                **EMPTY_CONTENTS,
                "title": "Vests",
                "location": self.equipment.location_id,
                "amount": 3,
                "next_due": "2026-12-24",
            },
        )
        self.assertEqual(added.status_code, 302)
        vests = Equipment.objects.get(title="Vests")
        self.assertIsNone(scheduled(vests).next_due)
        self.assertFalse(scheduled(vests).enabled)
        self.assertEqual(vests.history.get().quantity_after, 3)

    def test_a_stale_equipment_form_does_not_change_the_plan_or_send_a_notification(self):
        due = timezone.localdate() + timedelta(days=5)
        set_schedule(self.equipment, enabled=True, next_due=due)
        for value in (timezone.localdate().isoformat(), ""):
            self.assertEqual(self.save_form(value).status_code, 302)
        notify_due_maintenance(None)
        self.assertFalse(Notification.objects.filter(slug=MaintenanceDueNotification.slug).exists())
        self.assertEqual(scheduled(self.equipment).next_due, due)
        self.assertTrue(scheduled(self.equipment).enabled)

    def test_the_equipment_form_shows_no_schedule_while_depo_control_is_off(self):
        set_schedule(self.equipment, enabled=True, next_due=date(2026, 10, 1))
        with only(*WITHOUT_DEPO):
            self.assertNotContains(self.client.get(self.edit), "next_due")
            self.assertEqual(self.save_form("2027-01-01").status_code, 302)
            types = [notification.slug for notification in enabled_notification_types()]
        self.assertEqual(scheduled(self.equipment).next_due, date(2026, 10, 1))
        self.assertIn("equipment_restock", types)

    def test_the_maintenance_notification_keeps_its_place_after_the_restock_notification(self):
        types = [notification.slug for notification in enabled_notification_types()]
        restock = types.index("equipment_restock")
        self.assertEqual(types[restock : restock + 2], ["equipment_restock", "maintenance_due"])

    def test_resourcekits_answers_core_signals_in_its_turn_though_its_signals_load_early(self):
        for signal, modules in (
            (
                register_group_permission_fields,
                {
                    "ephios_depo.signals",
                    "ephios_deviations.signals",
                    "ephios_resourcekits.receivers",
                    "ephios_vehicles.receivers",
                },
            ),
            (
                register_notification_types,
                {
                    "ephios_deviations.signals",
                    "ephios_resourcekits.receivers",
                    "ephios_vehicles.receivers",
                },
            ),
        ):
            answered = {receiver.__module__ for receiver, __ in signal.send(None)}
            with self.subTest(signal=signal):
                self.assertTrue(modules.issubset(answered), modules - answered)
