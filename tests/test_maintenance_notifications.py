from datetime import timedelta

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from ephios.core.models import Notification, UserProfile
from ephios_depot.models import DepotRecord, change_schedule
from ephios_depot.notifications import MaintenanceDueNotification
from ephios_depot.signals import notify_due_maintenance
from ephios_depot.models import Equipment, EquipmentLocation
from tests.conftest import MAINTENANCE, scheduled, set_schedule


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
class MaintenanceNotificationTests(TestCase):
    def setUp(self):
        self.user = UserProfile.objects.create(email="planner@example.test", is_superuser=True)
        self.client.force_login(self.user)
        self.piece = Equipment.objects.create(
            title="Radio", location=EquipmentLocation.objects.create(name="A-1"), amount=1
        )
        self.today = timezone.localdate()
        self.data = {
            **MAINTENANCE,
            "start_date": self.today.isoformat(),
            "end_date": self.today.isoformat(),
            "maintenance_title": "Test battery",
        }
        self.add = reverse("depot:maintenance_add")

    @property
    def edit(self):
        return reverse("depot:maintenance_settings", args=[scheduled(self.piece).pk])

    def notified(self):
        """The due dates the planner has been told about once the periodic task has run."""
        notify_due_maintenance(None)
        return [
            notification.data["due"]
            for notification in Notification.objects.filter(
                slug=MaintenanceDueNotification.slug, user=self.user
            ).order_by("pk")
        ]

    def test_adding_due_maintenance_notifies_once_when_the_periodic_task_runs(self):
        response = self.client.post(self.add, {**self.data, "equipment": self.piece.pk})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Notification.objects.exists())
        self.assertEqual(self.notified(), [self.today])
        self.assertEqual(self.client.post(self.edit, self.data).status_code, 302)
        self.assertEqual(self.notified(), [self.today])

    def test_future_maintenance_notifies_once_its_day_is_due(self):
        set_schedule(
            self.piece,
            enabled=True,
            next_due=self.today + timedelta(days=5),
        )
        self.assertEqual(self.notified(), [])
        self.assertEqual(self.client.post(self.edit, self.data).status_code, 302)
        self.assertEqual(self.notified(), [self.today])

    def test_each_due_date_notifies_once(self):
        overdue = self.today - timedelta(days=7)
        set_schedule(self.piece, enabled=True, next_due=overdue)
        self.assertEqual(self.notified(), [overdue])
        self.assertEqual(self.notified(), [overdue])
        change_schedule(scheduled(self.piece), next_due=self.today)
        self.assertEqual(self.notified(), [overdue, self.today])

    def test_an_inactive_due_date_does_not_notify(self):
        set_schedule(self.piece, next_due=self.today)
        self.assertEqual(self.notified(), [])
        self.assertFalse(MaintenanceDueNotification.still_wanted(self.piece))

    def test_activating_an_already_due_standalone_date_notifies_once(self):
        set_schedule(self.piece, next_due=self.today)
        response = self.client.post(self.add, {**self.data, "equipment": self.piece.pk})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.post(self.edit, self.data).status_code, 302)
        self.assertEqual(self.notified(), [self.today])
        self.assertTrue(scheduled(self.piece).enabled)

    def test_removal_retires_due_notifications_and_keeps_the_plan_metadata(self):
        response = self.client.post(self.add, {**self.data, "equipment": self.piece.pk})
        self.assertEqual(response.status_code, 302)
        notify_due_maintenance(None)
        notification = Notification.objects.get(
            slug=MaintenanceDueNotification.slug, user=self.user
        )
        self.assertFalse(MaintenanceDueNotification.is_obsolete(notification))
        self.assertEqual(
            self.client.post(
                reverse("depot:maintenance_remove", args=[scheduled(self.piece).pk])
            ).status_code,
            302,
        )
        plan = scheduled(self.piece)
        self.assertFalse(plan.enabled)
        self.assertIsNone(plan.next_due)
        self.assertEqual(plan.maintenance_title, "Test battery")
        self.assertTrue(MaintenanceDueNotification.is_obsolete(notification))

    def test_a_reminder_is_per_work_order_and_ends_once_it_is_started(self):
        set_schedule(self.piece, enabled=True, next_due=self.today)
        second = Equipment.objects.create(title="Tent", location=self.piece.location)
        set_schedule(second, enabled=True, next_due=self.today)
        self.assertEqual(self.notified(), [self.today, self.today])
        order = scheduled(self.piece).work_orders.get()
        reminder = Notification.objects.get(user=self.user, data__work_order=order.pk)
        self.assertIn(
            reverse("depot:work_order", args=[order.pk]),
            MaintenanceDueNotification.get_actions(reminder)[0][1],
        )
        DepotRecord.objects.start_run(self.user, DepotRecord.Flow.MAINTENANCE, [self.piece])
        self.assertTrue(MaintenanceDueNotification.is_obsolete(reminder))
