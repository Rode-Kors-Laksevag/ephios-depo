from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from django.urls import reverse
from guardian.shortcuts import assign_perm, remove_perm

from ephios.core.models import UserProfile
from ephios.modellogging.models import LogEntry
from ephios_depot.models import DepotOrder
from ephios_depot.models import Equipment, EquipmentLocation
from tests.conftest import derived
from tests.conftest import EquipmentOrderTestCase


class EquipmentOrderTests(EquipmentOrderTestCase):
    def test_a_line_names_the_equipment_it_asks_for(self):
        run = self.depot_run([{"id": f"{self.equipment.pk}", "reason": "2 bandages, 1 blanket"}])
        equipment_order = run.create_equipment_order(self.user)
        self.assertEqual(equipment_order.status, DepotOrder.Status.REQUESTED)
        self.assertEqual(equipment_order.reference, f"PO-{equipment_order.pk:04d}")
        self.assertEqual(
            equipment_order.lines,
            [
                {
                    "equipment": self.equipment.pk,
                    "title": "Akuttsekk",
                    "location": "B-13",
                    "reason": "2 bandages, 1 blanket",
                }
            ],
        )

    def test_a_maintenance_that_asks_for_nothing_raises_no_order(self):
        self.assertIsNone(self.depot_run([]).create_equipment_order(self.user))
        self.assertFalse(DepotOrder.objects.exists())

    def test_equipment_the_maintenance_did_not_cover_is_refused(self):
        other = Equipment.objects.create(
            title="Annen sekk", location=self.equipment.location, amount=1
        )
        run = self.depot_run([
            {"id": f"{other.pk}", "title": "Annen sekk", "quantity": 1, "reason": "Missing"}
        ])
        with self.assertRaisesMessage(ValidationError, "Check the form and try again."):
            run.create_equipment_order(self.user)
        self.assertFalse(DepotOrder.objects.exists())

    def test_the_orders_are_listed_and_read_back_one_by_one(self):
        run = self.depot_run([
            {
                "id": f"{self.equipment.pk}",
                "title": "Akuttsekk",
                "quantity": 2,
                "reason": "Low stock",
            }
        ])
        equipment_order = run.create_equipment_order(self.user)
        listed = self.client.get(reverse("depot:equipment_order_list"))
        self.assertEqual(list(listed.context["equipment_orders"]), [equipment_order])
        self.assertContains(listed, equipment_order.reference)
        self.assertNotContains(listed, run.reference)
        self.assertContains(listed, "Requested")
        self.assertContains(listed, "Order request")
        self.assertContains(listed, "1 missing")
        self.assertContains(listed, equipment_order.default_delivery.strftime("%d/%m"))
        self.assertContains(listed, "Expected delivery")
        self.assertContains(
            listed, reverse("depot:equipment_order_detail", args=[equipment_order.pk])
        )
        detail = self.client.get(reverse("depot:equipment_order_detail", args=[equipment_order.pk]))
        self.assertContains(detail, equipment_order.reference)
        self.assertContains(detail, reverse("depot:history_detail", args=[run.pk]))
        self.assertContains(detail, "B-13 Akuttsekk")
        self.assertContains(detail, "Low stock")
        self.assertNotContains(detail, "Low stock × 2")


class EquipmentOrderDecisionTests(EquipmentOrderTestCase):
    def approved_order(self, order_items):
        equipment_order = self.depot_run(order_items).create_equipment_order(self.user)
        equipment_order.decide(
            self.user, approved=True, positions=range(len(equipment_order.lines))
        )
        return equipment_order

    def test_an_order_is_decided_once_and_the_decision_is_recorded(self):
        equipment_order = self.depot_run([
            {
                "id": f"{self.equipment.pk}",
                "title": "Akuttsekk",
                "quantity": 1,
                "reason": "Low stock",
            }
        ]).create_equipment_order(self.user)
        equipment_order.decide(
            self.user, approved=True, positions=range(len(equipment_order.lines))
        )
        equipment_order.refresh_from_db()
        self.assertEqual(equipment_order.status, DepotOrder.Status.APPROVED)
        self.assertEqual(equipment_order.decided_by, self.user)
        self.assertIsNotNone(equipment_order.decided_at)
        self.assertEqual(
            equipment_order.lines[0]["expected"], str(equipment_order.default_delivery)
        )
        with self.assertRaisesMessage(ValidationError, "Unable to complete this action."):
            equipment_order.decide(
                self.user, approved=False, positions=range(len(equipment_order.lines))
            )

    def test_receiving_marks_the_line_received_and_moves_no_stock(self):
        equipment_order = self.approved_order([
            {
                "id": f"{self.equipment.pk}",
                "title": "Akuttsekk",
                "quantity": 3,
                "reason": "Low stock",
            }
        ])
        equipment_order.receive(self.user, [0])
        self.equipment.refresh_from_db()
        equipment_order.refresh_from_db()
        self.assertEqual(self.equipment.amount, 2)
        self.assertIn("received_on", equipment_order.lines[0])
        self.assertEqual(equipment_order.status, DepotOrder.Status.RECEIVED)
        self.assertFalse(self.equipment.history.exists())

    def test_the_history_reads_the_order_line_by_line(self):
        equipment_order = self.approved_order([
            {"id": f"{self.equipment.pk}", "title": "Akuttsekk", "quantity": 2, "reason": "Low"}
        ])
        entries = LogEntry.objects.filter(
            content_type=ContentType.objects.get_for_model(DepotOrder),
            content_object_id=equipment_order.pk,
        ).order_by("pk")
        self.assertEqual(
            [derived(entry) for entry in entries],
            [
                {"B-13 Akuttsekk": ["", "Requested"]},
                {"B-13 Akuttsekk": ["Requested", "Approved"]},
            ],
        )
        data = str(entries.values_list("data", flat=True))
        for hidden in ("field-lines", "field-decided_by", "field-started_at"):
            self.assertNotIn(hidden, data)

    def test_an_order_nobody_approved_cannot_be_received(self):
        equipment_order = self.depot_run([
            {
                "id": f"{self.equipment.pk}",
                "title": "Akuttsekk",
                "quantity": 1,
                "reason": "Low stock",
            }
        ]).create_equipment_order(self.user)
        with self.assertRaisesMessage(ValidationError, "Unable to complete this action."):
            equipment_order.receive(self.user, [0])

    def test_receiving_asks_only_for_the_permission_to_receive(self):
        equipment_order = self.approved_order([
            {
                "id": f"{self.equipment.pk}",
                "title": "Akuttsekk",
                "quantity": 1,
                "reason": "Low stock",
            }
        ])
        receiver = UserProfile.objects.create(email="goods@example.test", display_name="Goods")
        with self.assertRaises(PermissionDenied):
            equipment_order.receive(receiver, [0])
        assign_perm("depot.receive_equipment_order", receiver)
        receiver = UserProfile.objects.get(pk=receiver.pk)
        equipment_order.receive(receiver, [0])
        equipment_order.refresh_from_db()
        self.assertEqual(equipment_order.status, DepotOrder.Status.RECEIVED)


class EquipmentOrderPageTests(EquipmentOrderTestCase):
    def completed_order(self):
        run = self.depot_run([
            {
                "id": f"{self.equipment.pk}",
                "title": "Akuttsekk",
                "quantity": 1,
                "reason": "Low stock",
            }
        ])
        return run.create_equipment_order(self.user)

    def test_receiving_requires_permission_a_selection_and_moves_no_stock(self):
        equipment_order = self.completed_order()
        equipment_order.decide(
            self.user, approved=True, positions=range(len(equipment_order.lines))
        )
        receiver = UserProfile.objects.create(email="comment-receiver@example.test")
        with self.assertRaises(PermissionDenied):
            equipment_order.receive(receiver, [])
        equipment_order.refresh_from_db()
        self.assertEqual(equipment_order.status, DepotOrder.Status.APPROVED)
        assign_perm("depot.receive_equipment_order", receiver)
        receiver = UserProfile.objects.get(pk=receiver.pk)
        for selection in ([], [1], ["x"]):
            with self.assertRaises(ValidationError):
                equipment_order.receive(receiver, selection)
        equipment_order.receive(receiver, [0])
        self.equipment.refresh_from_db()
        self.assertEqual(self.equipment.amount, 2)
        self.assertFalse(self.equipment.history.exists())

    def test_an_approver_moves_a_waiting_line_from_its_date(self):
        equipment_order = self.completed_order()
        detail = reverse("depot:equipment_order_detail", args=[equipment_order.pk])
        self.assertContains(self.client.get(detail), 'name="expected_line" value="0"')
        self.client.post(detail, {"expected_line": "0", "expected": "2026-12-01"})
        self.client.post(detail, {"approved": "true", "line": ["0"]})
        equipment_order.refresh_from_db()
        self.assertEqual(equipment_order.lines[0]["status"], DepotOrder.Status.APPROVED)
        self.assertEqual(equipment_order.lines[0]["expected"], "2026-12-01")
        self.client.post(detail, {"expected_line": "0", "expected": "2026-12-03"})
        for position in ("-1", "9", "x"):
            self.client.post(detail, {"expected_line": position, "expected": "2026-12-09"})
        equipment_order.refresh_from_db()
        self.assertEqual(equipment_order.lines[0]["expected"], "2026-12-03")

    def test_approving_then_receiving_moves_the_order_on_from_its_page(self):
        equipment_order = self.completed_order()
        detail = reverse("depot:equipment_order_detail", args=[equipment_order.pk])
        page = self.client.get(detail)
        self.assertContains(page, 'name="approved" value="true"')
        self.assertNotContains(page, "Record delivery")
        self.assertContains(page, 'name="expected"')
        approved = self.client.post(
            detail, {"approved": "true", "line": ["0"], "expected": "2026-11-12"}, follow=True
        )
        self.assertRedirects(approved, detail)
        self.assertContains(approved, "12/11")
        self.assertNotContains(approved, "alert-success")
        self.assertContains(approved, "Record delivery")
        self.assertContains(
            self.client.post(detail, {"approved": "false", "line": ["0"]}, follow=True),
            "Unable to complete this action.",
        )
        equipment_order.refresh_from_db()
        self.assertEqual(equipment_order.status, DepotOrder.Status.APPROVED)
        received = self.client.post(detail, {"line": ["0"]}, follow=True)
        self.assertNotContains(received, "alert-success")
        self.assertNotContains(received, "Record delivery")
        equipment_order.refresh_from_db()
        self.assertEqual(equipment_order.status, DepotOrder.Status.RECEIVED)
        self.equipment.refresh_from_db()
        self.assertEqual(self.equipment.amount, 2)

    def test_a_rejected_order_says_so(self):
        equipment_order = self.completed_order()
        detail = reverse("depot:equipment_order_detail", args=[equipment_order.pk])
        self.assertNotContains(
            self.client.post(detail, {"approved": "false", "line": ["0"]}, follow=True),
            "alert-success",
        )
        equipment_order.refresh_from_db()
        self.assertEqual(equipment_order.status, DepotOrder.Status.REJECTED)


class OrderPermissionTests(TestCase):
    def setUp(self):
        self.user = UserProfile.objects.create(email="scoped-orders@example.test")
        self.group = Group.objects.create(name="Scoped depot")
        self.user.groups.add(self.group)
        self.client.force_login(self.user)
        self.location = EquipmentLocation.objects.create(name="Permitted shelf")
        self.equipment = Equipment.objects.create(title="Bag", location=self.location)

    def order(self, *equipment):
        return DepotOrder.objects.create(
            user=self.user,
            lines=[
                {
                    "equipment": piece.pk,
                    "title": piece.title,
                    "location": piece.location.name,
                    "reason": "3 bandages",
                    "requested": 0,
                    "received": 0,
                }
                for piece in equipment
            ],
        )

    def listed(self):
        return list(
            self.client.get(reverse("depot:equipment_order_list")).context["equipment_orders"]
        )

    def test_orders_are_listed_to_whoever_may_see_the_equipment(self):
        assign_perm("depot.manage_equipment", self.group)
        order = self.order(self.equipment)
        self.assertEqual(self.listed(), [])
        assign_perm("depot.view_equipment", self.group)
        self.assertEqual(self.listed(), [order])

    def test_maintenance_approval_and_receipt_are_independent_group_capabilities(self):
        order = self.order(self.equipment)
        detail = reverse("depot:equipment_order_detail", args=[order.pk])
        assign_perm("depot.manage_equipment", self.group)
        assign_perm("depot.view_equipment", self.group)
        with self.assertRaises(PermissionDenied):
            order.decide(self.user, approved=True, positions=range(len(order.lines)))
        self.assertNotContains(self.client.get(detail), 'name="approved"')
        self.assertEqual(
            self.client.post(detail, {"approved": "true", "line": ["0"]}).status_code, 403
        )
        order.refresh_from_db()
        self.assertEqual(order.status, DepotOrder.Status.REQUESTED)
        remove_perm("depot.manage_equipment", self.group)
        assign_perm("depot.approve_equipment_order", self.group)
        self.assertEqual(
            self.client.post(
                detail, {"approved": "true", "confirm": "true", "line": ["0"]}
            ).status_code,
            302,
        )
        with self.assertRaises(PermissionDenied):
            order.receive(self.user, [])
        self.assertEqual(self.client.post(detail, {}).status_code, 403)
        remove_perm("depot.approve_equipment_order", self.group)
        assign_perm("depot.receive_equipment_order", self.group)
        self.assertEqual(self.client.post(detail, {"line": ["0"]}).status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, DepotOrder.Status.RECEIVED)
        self.equipment.refresh_from_db()
        self.assertEqual(self.equipment.amount, 1)


class OrderWorkflowTests(TestCase):
    def setUp(self):
        self.equipment = Equipment.objects.create(
            title="Order equipment",
            location=EquipmentLocation.objects.create(name="Order shelf"),
            amount=3,
        )
        self.order = DepotOrder.objects.create(
            lines=[
                {
                    "equipment": self.equipment.pk,
                    "title": "Order equipment",
                    "location": "Order shelf",
                    "reason": "2 bandages",
                    "requested": 0,
                    "received": 0,
                }
            ]
        )
        self.detail = reverse("depot:equipment_order_detail", args=[self.order.pk])

    def member(self, permission):
        user = UserProfile.objects.create(email=f"{permission}@example.test")
        assign_perm(f"depot.{permission}", user)
        self.client.force_login(user)
        return user

    def assert_order_workflow_visible(self):
        self.assertContains(self.client.get(reverse("depot:landing")), reverse("depot:index"))
        self.assertRedirects(
            self.client.get(reverse("depot:index")), reverse("depot:equipment_order_list")
        )
        for url in (
            reverse("depot:overview"),
            reverse("depot:control_start"),
            reverse("depot:history"),
        ):
            self.assertEqual(self.client.get(url).status_code, 403)
        listed = self.client.get(reverse("depot:equipment_order_list"))
        self.assertEqual(list(listed.context["equipment_orders"]), [self.order])
        self.assertNotContains(listed, reverse("depot:overview"))
        detail = self.client.get(self.detail)
        self.assertContains(detail, self.equipment.title)
        return detail

    def test_approver_can_read_and_decide_orders_without_maintenance_permission(self):
        self.member("approve_equipment_order")
        self.assertContains(self.assert_order_workflow_visible(), 'name="approved" value="true"')
        self.assertEqual(
            self.client.post(
                self.detail, {"approved": "true", "confirm": "true", "line": ["0"]}
            ).status_code,
            302,
        )
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, DepotOrder.Status.APPROVED)

    def test_receiver_can_read_and_receive_orders_without_maintenance_permission(self):
        self.member("receive_equipment_order")
        self.order.status = DepotOrder.Status.APPROVED
        self.order.lines[0]["status"] = DepotOrder.Status.APPROVED
        self.order.save(update_fields=["status", "lines"])
        detail = self.assert_order_workflow_visible()
        self.assertContains(detail, "Record delivery")
        self.assertNotContains(detail, 'name="approved"')
        self.assertEqual(self.client.post(self.detail, {"line": ["0"]}).status_code, 302)
        self.order.refresh_from_db()
        self.equipment.refresh_from_db()
        self.assertEqual(self.order.status, DepotOrder.Status.RECEIVED)
        self.assertEqual(self.equipment.amount, 3)

    def test_receiving_without_a_selection_says_why(self):
        self.member("receive_equipment_order")
        self.order.status = DepotOrder.Status.APPROVED
        self.order.save(update_fields=["status"])
        refused = self.client.post(self.detail, {}, follow=True)
        self.assertContains(refused, "Check the form and try again.")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, DepotOrder.Status.APPROVED)

    def test_revoking_order_permission_removes_the_page_list_and_detail(self):
        user = self.member("approve_equipment_order")
        remove_perm("depot.approve_equipment_order", user)
        self.assertNotContains(self.client.get(reverse("depot:landing")), reverse("depot:index"))
        for url in (reverse("depot:index"), reverse("depot:equipment_order_list"), self.detail):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(
            self.client.post(self.detail, {"approved": "true", "line": ["0"]}).status_code, 403
        )
