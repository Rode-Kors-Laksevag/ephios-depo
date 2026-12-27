"""End-to-end tests proving unified ephios-depot works 100% standalone on pure stock ephios."""

from datetime import timedelta

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from guardian.shortcuts import assign_perm

from ephios.core.models import Notification, UserProfile
from ephios_depot.models import (
    DepotItem,
    DepotOrder,
    DepotRecord,
    Equipment,
    EquipmentContent,
    EquipmentList,
    EquipmentListItem,
    EquipmentLocation,
    MaintenancePlan,
    WorkOrder,
)
from ephios_depot.notifications import MaintenanceDueNotification
from ephios_depot.signals import notify_due_maintenance
from tests.conftest import only


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
class StandaloneStockDepotTests(TestCase):
    """Verify every equipment, packing-list, control, checkout, order, and maintenance workflow
    running ephios-depot alone on pure stock ephios with zero companion plugins."""

    def setUp(self):
        self.user = UserProfile.objects.create(
            email="depot@example.test",
            display_name="Depot Lead",
            is_staff=True,
        )
        for perm in (
            "depot.view_equipment",
            "depot.add_equipment",
            "depot.change_equipment",
            "depot.delete_equipment",
            "depot.view_equipment_location",
            "depot.add_equipment_location",
            "depot.change_equipment_location",
            "depot.delete_equipment_location",
            "depot.view_equipment_list",
            "depot.add_equipment_list",
            "depot.change_equipment_list",
            "depot.delete_equipment_list",
            "depot.manage_equipment",
            "depot.approve_equipment_order",
            "depot.receive_equipment_order",
        ):
            assign_perm(perm, self.user)
        self.client.force_login(self.user)
        self.shelf = EquipmentLocation.objects.create(name="Shelf A-1", icon="box")
        self.kit = Equipment.objects.create(title="First Aid Kit", location=self.shelf, amount=3)
        EquipmentContent.objects.create(piece=self.kit, item="Bandages", amount=5)
        self.radio = Equipment.objects.create(title="VHF Radio", location=self.shelf, amount=2)
        self.packing_list = EquipmentList.objects.create(name="Search Pack", description="Standard kit")
        EquipmentListItem.objects.create(equipment_list=self.packing_list, equipment=self.kit)

    def test_all_landing_inventory_packing_and_depot_pages_standalone(self):
        with only("ephios_depot"):
            for url in (
                reverse("depot:landing"),
                reverse("depot:overview"),
                reverse("depot:schedule"),
                reverse("depot:equipment_order_list"),
                reverse("depot:history"),
                reverse("depot:equipment_list"),
                reverse("depot:equipment_detail", args=[self.kit.pk]),
                reverse("depot:equipment_maintenance", args=[self.kit.pk]),
                reverse("depot:equipment_locations"),
                reverse("depot:equipmentlist_list"),
                reverse("depot:equipmentlist_detail", args=[self.packing_list.pk]),
            ):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200, url)

            pdf = self.client.get(reverse("depot:equipmentlist_detail_pdf", args=[self.packing_list.pk]))
            self.assertEqual(pdf.status_code, 200)
            self.assertEqual(pdf["Content-Type"], "application/pdf")

    def test_full_control_run_with_equipment_order_and_history(self):
        with only("ephios_depot"):
            start_page = self.client.get(reverse("depot:control_start"))
            self.assertEqual(start_page.status_code, 200)
            self.assertContains(start_page, "First Aid Kit")

            start = self.client.post(
                reverse("depot:control_start"),
                {"confirm": "true", "pieces": [self.kit.pk, self.radio.pk]},
            )
            self.assertEqual(start.status_code, 302)
            run = DepotRecord.objects.get(flow=DepotRecord.Flow.CONTROL, completed_at=None)

            control_url = reverse("depot:control", args=[run.pk])
            self.assertEqual(self.client.get(control_url).status_code, 200)

            order_url = reverse("depot:control_order", args=[run.pk, self.kit.pk])
            self.assertEqual(self.client.get(order_url).status_code, 200)
            res = self.client.post(order_url, {"reason": "Refill bandages"})
            self.assertRedirects(res, control_url)

            complete = self.client.post(
                control_url,
                {"ok": [self.kit.pk, self.radio.pk], "next": "complete"},
            )
            self.assertRedirects(complete, reverse("depot:overview"))
            run.refresh_from_db()
            self.assertIsNotNone(run.completed_at)
            self.assertEqual(run.results[str(self.kit.pk)]["title"], "First Aid Kit")
            self.assertEqual(run.results[str(self.kit.pk)]["location"], "Shelf A-1")

            hist = self.client.get(reverse("depot:history"))
            self.assertContains(hist, "Depot Lead")
            detail = self.client.get(reverse("depot:history_detail", args=[run.pk]))
            self.assertEqual(detail.status_code, 200)
            self.assertContains(detail, "First Aid Kit")

            order = DepotOrder.objects.get(record=run)
            self.assertEqual(order.status, DepotOrder.Status.REQUESTED)
            order_detail = reverse("depot:equipment_order_detail", args=[order.pk])
            self.assertEqual(self.client.get(order_detail).status_code, 200)
            self.client.post(order_detail, {"approved": "true", "line": ["0"]})
            order.refresh_from_db()
            self.assertEqual(order.status, DepotOrder.Status.APPROVED)
            self.client.post(order_detail, {"line": ["0"]})
            order.refresh_from_db()
            self.assertEqual(order.status, DepotOrder.Status.RECEIVED)

    def test_checkout_with_packing_list_and_checkin_standalone(self):
        with only("ephios_depot"):
            start = self.client.post(
                reverse("depot:checkout_start"),
                {"purpose": "other", "other_purpose": "Weekend exercise"},
            )
            self.assertRedirects(start, reverse("depot:checkout_packing_list"))

            pick_lists = self.client.post(
                reverse("depot:checkout_packing_list"),
                {"plans": [self.packing_list.pk]},
            )
            self.assertRedirects(pick_lists, reverse("depot:checkout_booking_packing"))

            pick_page = self.client.get(reverse("depot:checkout_booking_packing"))
            self.assertEqual(pick_page.status_code, 200)
            self.assertContains(pick_page, "First Aid Kit")

            done = self.client.post(
                reverse("depot:checkout_booking_packing"),
                {"packed": [self.kit.pk]},
            )
            self.assertEqual(done.status_code, 302)

            self.kit.refresh_from_db()
            self.assertEqual(self.kit.amount, 2)
            self.assertEqual(self.kit.owned_amount, 3)

            checkout = DepotRecord.objects.get(flow=DepotRecord.Flow.CHECK_OUT)
            self.assertEqual(checkout.purpose, "Weekend exercise")
            self.assertEqual(checkout.items.out().count(), 1)
            self.assertEqual(checkout.items.out().first().equipment, self.kit)

            overview = self.client.get(reverse("depot:overview"))
            self.assertContains(overview, "Weekend exercise")
            checkout_detail = self.client.get(reverse("depot:checkout_detail", args=[checkout.pk]))
            self.assertEqual(checkout_detail.status_code, 200)
            self.assertContains(checkout_detail, "First Aid Kit")

            start_ci = self.client.post(
                reverse("depot:checkin"),
                {"checkout": [checkout.pk], "confirm": "true", "pieces": [self.kit.pk]},
            )
            self.assertEqual(start_ci.status_code, 302)
            ci_run = DepotRecord.objects.get(flow=DepotRecord.Flow.CHECK_IN, completed_at=None)
            complete_ci = self.client.post(
                reverse("depot:checkin_control", args=[ci_run.pk]),
                {"ok": [self.kit.pk], "next": "complete"},
            )
            self.assertRedirects(complete_ci, reverse("depot:overview"))
            checkout.refresh_from_db()
            self.assertIsNotNone(checkout.completed_at)
            self.assertEqual(DepotItem.objects.out().count(), 0)
            self.kit.refresh_from_db()
            self.assertEqual(self.kit.amount, 3)

    def test_maintenance_schedule_work_order_notification_and_run_standalone(self):
        with only("ephios_depot"):
            today = timezone.localdate()
            add_url = reverse("depot:maintenance_add")
            self.assertEqual(self.client.get(add_url).status_code, 200)
            res = self.client.post(
                add_url,
                {
                    "equipment": self.radio.pk,
                    "maintenance_title": "Battery check",
                    "maintenance_description": "Test radio battery and charge.",
                    "start_date": today.isoformat(),
                    "start_time": "08:00",
                    "end_date": today.isoformat(),
                    "end_time": "09:00",
                    "maintenance_repeats": "RRULE:FREQ=WEEKLY",
                },
            )
            self.assertRedirects(res, reverse("depot:schedule"))

            plan = MaintenancePlan.objects.get()
            self.assertEqual(plan.subject, self.radio)
            work_order = WorkOrder.objects.get(plan=plan, record=None)
            self.assertEqual(work_order.subject, self.radio)

            notify_due_maintenance(sender=None)
            notif = Notification.objects.get(slug=MaintenanceDueNotification.slug, user=self.user)
            self.assertFalse(MaintenanceDueNotification.is_obsolete(notif))
            self.assertIn(f"/wo/{work_order.pk}/", MaintenanceDueNotification.get_actions(notif)[0][1])

            wo_page = self.client.get(reverse("depot:work_order", args=[work_order.pk]))
            self.assertEqual(wo_page.status_code, 200)
            self.assertContains(wo_page, "Battery check")

            start = self.client.post(
                reverse("depot:maintenance_select"),
                {"plan": [plan.pk], "pieces": [self.radio.pk], "confirm": "true"},
            )
            self.assertRedirects(start, reverse("depot:maintenance_control", args=[work_order.pk]))
            finish = self.client.post(
                reverse("depot:maintenance_control", args=[work_order.pk]),
                {"ok": [self.radio.pk], "next": "complete"},
            )
            self.assertRedirects(finish, reverse("depot:schedule"))

            plan.refresh_from_db()
            self.assertEqual(plan.next_due, today + timedelta(days=7))
            self.assertTrue(MaintenanceDueNotification.is_obsolete(notif))
            self.assertEqual(WorkOrder.objects.open().filter(plan=plan).count(), 1)

            remove_res = self.client.post(reverse("depot:maintenance_remove", args=[plan.pk]))
            self.assertRedirects(remove_res, reverse("depot:schedule"))
            plan.refresh_from_db()
            self.assertFalse(plan.enabled)
            self.assertEqual(WorkOrder.objects.open().filter(plan=plan).count(), 0)
