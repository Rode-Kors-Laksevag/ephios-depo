from datetime import timedelta

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from ephios.core.models import UserProfile
from ephios_depo.dynamic_preferences_registry import DepotDeviationType
from ephios_depo.models import DepoRecord
from ephios_depo.notifications import MaintenanceDueNotification
from ephios_deviations.models import Deviation
from ephios_resourcekits.models import Equipment, EquipmentLocation
from tests.conftest import scheduled, set_schedule, url_pk, weekly


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
class MaintenanceDebtTests(TestCase):
    def setUp(self):
        self.user = UserProfile.objects.create(
            email="maintenance-debt@example.test", is_superuser=True
        )
        self.client.force_login(self.user)
        self.today = timezone.localdate()
        self.shelf = EquipmentLocation.objects.create(name="A-1")
        self.piece = set_schedule(
            Equipment.objects.create(title="Radio", location=self.shelf, amount=1),
            enabled=True,
            next_due=self.today,
            **weekly(self.today),
        )
        self.unscheduled = Equipment.objects.create(
            title="Spare radio", location=self.shelf, amount=1
        )

    @property
    def plan(self):
        return scheduled(self.piece)

    def start_run(self):
        return DepoRecord.objects.start_run(self.user, DepoRecord.Flow.MAINTENANCE, [self.piece])

    def finish(self, run):
        response = self.client.post(
            reverse("depo:maintenance_control_summary", args=[url_pk(run)]),
            {"order_title": "Replacement battery"},
        )
        self.assertRedirects(response, reverse("depo:schedule"))
        run.refresh_from_db()
        self.assertIsNotNone(run.completed_at)
        self.piece.refresh_from_db()

    def test_a_deviation_alone_does_not_retire_one_off_maintenance(self):
        set_schedule(self.piece, maintenance_repeats="")
        run = self.start_run()
        deviation = Deviation.objects.create(
            title="Dead battery",
            description="The radio still needs its battery replaced.",
            type=DepotDeviationType.get_value(),
            status=Deviation.Statuses.DRAFT,
            subject=self.piece,
            submitter=self.user,
            submitter_email=self.user.email,
        )
        run.link_deviation(deviation, equipment=self.piece)
        self.finish(run)
        self.assertTrue(self.plan.enabled)
        self.assertEqual(self.plan.next_due, self.today)
        deviation.refresh_from_db()
        self.assertEqual(deviation.status, Deviation.Statuses.REPORTED)

    def test_an_order_alone_does_not_advance_recurring_maintenance(self):
        run = self.start_run()
        run.order_items = [{"id": str(self.piece.pk), "quantity": 1, "reason": "Battery"}]
        run.save(update_fields=["order_items"])
        self.finish(run)
        self.assertTrue(self.plan.enabled)
        self.assertEqual(self.plan.next_due, self.today)
        self.assertTrue(run.orders.exists())

    def test_confirming_equipment_ok_advances_the_maintenance(self):
        run = self.start_run()
        response = self.client.post(
            reverse("depo:maintenance_control", args=[url_pk(run)]),
            {"ok": [self.piece.pk], "next": "complete"},
        )
        self.assertRedirects(response, reverse("depo:schedule"))
        self.piece.refresh_from_db()
        self.assertTrue(self.plan.enabled)
        self.assertEqual(self.plan.next_due, self.today + timedelta(days=7))

    def test_an_unfiltered_maintenance_start_only_offers_and_starts_scheduled_equipment(self):
        url = reverse("depo:maintenance_select")
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertEqual([piece.pk for piece in page.context["equipment"]], [self.piece.pk])
        response = self.client.post(url, {"confirm": "true", "pieces": [self.piece.pk]})
        self.assertEqual(response.status_code, 302)
        run = DepoRecord.objects.open_for(self.user, DepoRecord.Flow.MAINTENANCE).get()
        self.assertEqual(list(run.equipment), [self.piece])

    def test_an_explicit_inactive_piece_is_not_started_even_on_a_scheduled_shelf(self):
        url = reverse("depo:maintenance_select")
        selection = {"piece": [self.unscheduled.pk]}
        page = self.client.post(url, selection)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(self.unscheduled, page.context["equipment"])
        self.client.post(url, {**selection, "confirm": "true", "pieces": [self.unscheduled.pk]})
        self.assertFalse(
            DepoRecord.objects
            .open_for(self.user, DepoRecord.Flow.MAINTENANCE)
            .filter(items__equipment=self.unscheduled)
            .exists()
        )

    def equipment_data(self, title):
        return {
            "contents-TOTAL_FORMS": 0,
            "contents-INITIAL_FORMS": 0,
            "title": title,
            "location": self.shelf.pk,
            "amount": 1,
            "next_due": (self.today + timedelta(days=10)).isoformat(),
        }

    def test_equipment_create_omits_the_old_date_field_and_ignores_a_stale_post(self):
        url = reverse("resourcekits:equipment_add")
        self.assertNotContains(self.client.get(url), 'name="next_due"')
        self.assertEqual(self.client.post(url, self.equipment_data("New radio")).status_code, 302)
        added = scheduled(Equipment.objects.get(title="New radio"))
        self.assertIsNone(added.next_due)
        self.assertFalse(added.enabled)

    def test_equipment_edit_omits_the_old_date_field_and_preserves_the_plan(self):
        url = reverse("resourcekits:equipment_edit", args=[self.piece.pk])
        self.assertNotContains(self.client.get(url), 'name="next_due"')
        self.assertEqual(self.client.post(url, self.equipment_data("Radio")).status_code, 302)
        self.piece.refresh_from_db()
        self.assertEqual(self.plan.next_due, self.today)
        self.assertTrue(self.plan.enabled)

    def test_disabled_maintenance_is_not_due_for_a_notification(self):
        self.assertTrue(MaintenanceDueNotification.still_wanted(self.piece))
        set_schedule(self.piece, enabled=False)
        self.assertFalse(MaintenanceDueNotification.still_wanted(self.piece))
