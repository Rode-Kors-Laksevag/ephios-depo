from datetime import datetime, time, timedelta

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from ephios.core.models import UserProfile
from ephios_depot.forms import MaintenanceSettingsForm
from ephios_depot.models import DepotItem, DepotRecord, change_schedule
from ephios_depot.models import Equipment, EquipmentLocation
from tests.conftest import scheduled, set_schedule, weekly, weekly_until


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
class MaintenanceLifecycleTests(TestCase):
    def setUp(self):
        self.user = UserProfile.objects.create(email="maintenance@example.test", is_superuser=True)
        self.client.force_login(self.user)
        self.today = timezone.localdate()
        self.piece = set_schedule(
            Equipment.objects.create(
                title="Radio", amount=1, location=EquipmentLocation.objects.create(name="A-1")
            ),
            enabled=True,
            next_due=self.today,
            maintenance_title="Replace battery",
            maintenance_description="Fit a new battery and test the radio.",
            **weekly(self.today - timedelta(days=7)),
        )
        self.plan = scheduled(self.piece)

    def complete(self, *, next_date=None, flow=DepotRecord.Flow.MAINTENANCE):
        run = DepotRecord.objects.create(
            user=self.user,
            flow=flow,
            results={str(self.piece.pk): "1"},
            next_dates={str(self.piece.pk): next_date.isoformat()} if next_date else {},
        )
        DepotItem.objects.create(record=run, equipment=self.piece)
        run.complete(self.user)
        run.refresh_from_db()
        self.piece.refresh_from_db()
        self.plan.refresh_from_db()
        return run

    def test_finishing_a_one_off_makes_equipment_available_for_new_maintenance(self):
        set_schedule(self.piece, maintenance_repeats="")
        self.complete()
        self.assertFalse(self.plan.enabled)
        self.assertIsNone(self.plan.next_due)
        page = self.client.get(reverse("depot:maintenance_add"))
        self.assertIn(self.piece, page.context["form"].fields["equipment"].queryset)
        self.assertNotContains(
            self.client.get(reverse("depot:schedule")), f'id="piece-{self.plan.pk}"'
        )

    def test_finishing_the_last_repeat_retires_the_plan(self):
        set_schedule(
            self.piece,
            maintenance_repeats=weekly_until(
                timezone.make_aware(datetime.combine(self.today, time(23, 59, 59)))
            ),
        )
        self.complete()
        self.assertFalse(self.plan.enabled)
        self.assertIsNone(self.plan.next_due)

    def test_a_manual_next_date_keeps_a_one_off_plan_active(self):
        set_schedule(self.piece, maintenance_repeats="")
        next_date = self.today + timedelta(days=2)
        self.complete(next_date=next_date)
        self.assertTrue(self.plan.enabled)
        self.assertEqual(self.plan.next_due, next_date)

    def test_history_keeps_the_completed_occurrence_when_the_plan_changes(self):
        run = self.complete()
        snapshot = run.results[str(self.piece.pk)]["maintenance"]
        self.assertEqual(
            snapshot,
            {
                "maintenance_title": "Replace battery",
                "maintenance_description": "Fit a new battery and test the radio.",
                "start_date": self.today.isoformat(),
                "start_time": "08:00:00",
                "end_date": self.today.isoformat(),
                "end_time": "09:00:00",
                "maintenance_repeats": "RRULE:FREQ=WEEKLY",
            },
        )
        self.assertEqual(self.plan.next_due, self.today + timedelta(days=7))
        change_schedule(
            self.plan,
            maintenance_title="Clean contacts",
            maintenance_description="A different task",
            next_due=self.today + timedelta(days=20),
        )
        run.refresh_from_db()
        self.assertEqual(run.results[str(self.piece.pk)]["maintenance"], snapshot)

    def test_an_ordinary_control_does_not_complete_scheduled_maintenance(self):
        run = self.complete(flow=DepotRecord.Flow.CONTROL)
        self.assertEqual(self.plan.next_due, self.today)
        self.assertTrue(self.plan.enabled)
        self.assertIsNone(run.results[str(self.piece.pk)]["maintenance"])

    def test_current_occurrence_keeps_local_times_and_multiday_span_across_dst(self):
        with timezone.override("Europe/Oslo"):
            self.plan.maintenance_starts_at = timezone.make_aware(datetime(2026, 10, 24, 20))
            self.plan.maintenance_ends_at = timezone.make_aware(datetime(2026, 10, 25, 8))
            self.plan.next_due = datetime(2026, 10, 31).date()
            initial = MaintenanceSettingsForm(instance=self.plan).initial
            self.assertEqual(initial["start_date"].isoformat(), "2026-10-31")
            self.assertEqual(initial["start_time"], time(20))
            self.assertEqual(initial["end_date"].isoformat(), "2026-11-01")
            self.assertEqual(initial["end_time"], time(8))
