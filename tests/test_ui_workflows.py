from datetime import timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from guardian.shortcuts import assign_perm

from ephios.core.models import UserProfile
from ephios_depo.forms import ScheduleFilterForm
from ephios_depo.models import DepoItem, DepoOrder, DepoRecord
from ephios_resourcekits.models import Equipment, EquipmentLocation, MaintenancePlan
from tests.conftest import enable_plugins
from tests.conftest import scheduled, set_schedule


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
class DepoWorkflowTests(TestCase):
    def setUp(self):
        self.user = UserProfile.objects.create(email="ui@example.test", is_superuser=True)
        self.client.force_login(self.user)
        self.location = EquipmentLocation.objects.create(name="B-1")
        self.pieces = [
            Equipment.objects.create(title=title, location=self.location, amount=5)
            for title in ("Radio", "Blanket")
        ]
        self.order = DepoOrder.objects.create(
            user=self.user,
            purpose="Restock rescue equipment",
            lines=[
                {
                    "equipment": piece.pk,
                    "title": piece.title,
                    "location": self.location.name,
                    "reason": "Replacement",
                    "requested": 2,
                    "received": 0,
                }
                for piece in self.pieces
            ],
        )
        self.url = reverse("depo:equipment_order_detail", args=[self.order.pk])

    def test_decisions_apply_only_to_selected_items_and_rejected_items_cannot_be_received(self):
        page = self.client.get(self.url)
        self.assertContains(page, 'name="expected"')
        self.order.refresh_from_db()
        self.assertTrue(all("status" not in line for line in self.order.lines))
        self.client.post(
            self.url,
            {"approved": "true", "confirm": "true", "line": ["0"], "expected": "2026-11-12"},
        )
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, DepoOrder.Status.REQUESTED)
        self.assertEqual([line["status"] for line in self.order.lines], ["approved", "requested"])
        self.assertEqual(self.order.lines[0]["expected"], "2026-11-12")
        stale = self.client.post(self.url, {"approved": "false", "line": ["0"]}, follow=True)
        self.assertContains(stale, "Unable to complete this action.")
        self.client.post(self.url, {"approved": "false", "line": ["1"]})
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, DepoOrder.Status.APPROVED)
        with self.assertRaises(ValidationError):
            self.order.receive(self.user, [0, 1])
        self.order.receive(self.user, [0])
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, DepoOrder.Status.RECEIVED)
        self.assertEqual([line["status"] for line in self.order.lines], ["received", "rejected"])
        self.assertEqual(self.order.lines[0]["received_on"], str(timezone.localdate()))
        # an order is a note per box: receiving it moves no stock
        self.pieces[0].refresh_from_db()
        self.assertEqual(self.pieces[0].amount, 5)

    def test_missing_invalid_and_unauthorized_decisions_leave_the_order_unchanged(self):
        for selection in ([], ["-1"], ["2"], ["not-a-number"]):
            for confirmed in ({}, {"confirm": "true"}):
                self.client.post(self.url, {"approved": "true", "line": selection, **confirmed})
                self.order.refresh_from_db()
                self.assertEqual(self.order.status, DepoOrder.Status.REQUESTED)
                self.assertTrue(all("status" not in line for line in self.order.lines))
        outsider = UserProfile.objects.create(email="outsider-ui@example.test")
        with self.assertRaises(PermissionDenied):
            self.order.decide(outsider, True, positions=[0])
        with self.assertRaises(PermissionDenied):
            self.order.receive(outsider, [0])

    def test_receiving_one_line_leaves_the_other_approved(self):
        self.order.decide(self.user, True, positions=[0, 1])
        self.order.receive(self.user, [0])
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, DepoOrder.Status.APPROVED)
        self.assertEqual([line["status"] for line in self.order.lines], ["received", "approved"])
        self.order.receive(self.user, [1])
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, DepoOrder.Status.RECEIVED)

    def test_an_order_is_found_by_its_number(self):
        run = DepoRecord.objects.create(
            user=self.user,
            order_items=[{"id": str(self.pieces[0].pk), "reason": "More radios"}],
        )
        DepoItem.objects.create(record=run, equipment=self.pieces[0])
        order = run.create_equipment_order(self.user)
        self.assertEqual(order.reference, f"PO-{order.pk:04d}")
        page = self.client.get(reverse("depo:equipment_order_list"), {"query": order.reference})
        self.assertEqual(list(page.context["equipment_orders"]), [order])
        self.assertContains(page, order.reference)

    def test_schedule_filters_dates_status_and_equipment_without_altering_due_dates(self):
        today = timezone.localdate()
        for piece, days in zip(self.pieces, (-2, 5)):
            set_schedule(piece, enabled=True, next_due=today + timedelta(days=days))
        form = ScheduleFilterForm({
            "query": "Radio",
            "search_type": "equipment",
            "kinds": ["overdue"],
        })
        plans = MaintenancePlan.objects.all()
        self.assertEqual(list(form.filter_equipment(plans)), [scheduled(self.pieces[0])])
        form = ScheduleFilterForm({"date_from": today.isoformat()})
        self.assertEqual(list(form.filter_equipment(plans)), [scheduled(self.pieces[1])])

    def test_maintenance_settings_are_available_from_equipment_only_with_edit_permission(self):
        enable_plugins(self)
        piece = self.pieces[0]
        plan = MaintenancePlan.objects.create(
            equipment=piece, enabled=True, next_due=timezone.localdate()
        )
        member = UserProfile.objects.create(email="maintenance-ui@example.test")
        assign_perm("resourcekits.view_equipment", member)
        assign_perm("depo.manage_equipment", member)
        self.client.force_login(member)
        detail = reverse("depo:work_order", args=[piece.work_orders.get(record=None).pk])
        settings = reverse("depo:maintenance_settings", args=[plan.pk])
        self.assertNotContains(self.client.get(detail), f'href="{settings}"')
        assign_perm("resourcekits.change_equipment", member)
        self.assertContains(self.client.get(detail), f'href="{settings}"')
        self.assertEqual(self.client.get(settings).status_code, 200)
