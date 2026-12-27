import re
from datetime import date, timedelta
from unittest import mock

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, connection, transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from guardian.shortcuts import assign_perm

from ephios.core.models import UserProfile
from ephios.modellogging.models import LogEntry
from ephios_depot.dynamic_preferences_registry import DepotDeviationType
from ephios_depot.models import DepotItem, DepotOrder, DepotRecord
from ephios_deviations.models import Deviation
from ephios_depot.models import Equipment, EquipmentContent, EquipmentLocation
from tests.conftest import scheduled, set_schedule, url_pk, weekly


class ControlFlowTests(TestCase):
    def setUp(self):
        self.user = UserProfile.objects.create(
            email="technician@example.test", display_name="Technician", is_superuser=True
        )
        self.client.force_login(self.user)
        self.location = EquipmentLocation.objects.create(name="B-13")
        self.equipment = Equipment.objects.create(
            title="Akuttsekk", location=self.location, amount=1
        )

    def start(self, *pieces):
        return self.client.post(
            reverse("depot:control_start"),
            {"confirm": "true", "pieces": [piece.pk for piece in pieces]},
        )

    def control(self):
        return DepotRecord.objects.get(user=self.user, completed_at__isnull=True)

    def test_a_control_is_started_over_the_chosen_pieces_only(self):
        other = Equipment.objects.create(title="Samband", location=self.location)
        response = self.start(self.equipment)
        control = self.control()
        self.assertRedirects(response, reverse("depot:control", args=[control.pk]))
        self.assertEqual(list(control.equipment), [self.equipment])
        self.assertEqual(control.reference, f"EI-{control.pk:03d}")
        self.assertNotContains(self.client.get(response["Location"]), other.title)

    def test_leaving_a_control_returns_to_overview_and_reopening_resumes_saved_progress(self):
        self.start(self.equipment)
        control = self.control()
        page = reverse("depot:control", args=[control.pk])
        self.client.post(page, {"ok": [self.equipment.pk]})
        self.assertContains(
            self.client.get(page), f'href="?next={reverse("depot:overview")}">Back</a>'
        )
        self.assertNotContains(self.client.get(page), "/exit/")
        self.assertEqual(self.client.get(reverse("depot:overview")).status_code, 200)
        self.assertRedirects(self.client.get(reverse("depot:control_start")), page)
        deviation = Deviation.objects.create(
            title="Torn bag",
            description="Seen",
            submitter_email=self.user.email,
        )
        control.link_deviation(deviation, equipment=self.equipment)
        for method in (self.client.get, self.client.post):
            self.assertEqual(method(f"/depot/control/{control.pk}/exit/").status_code, 404)
        control.refresh_from_db()
        self.assertIsNone(control.completed_at)
        self.assertEqual(control.results, {str(self.equipment.pk): "1"})
        deviation.refresh_from_db()
        self.assertEqual(list(control.linked_deviations()), [deviation])

    def test_each_content_has_its_own_row_beside_its_expiry(self):
        EquipmentContent.objects.create(
            piece=self.equipment, item="Bandages", amount=3, expiry_date=date(2027, 4, 2)
        )
        EquipmentContent.objects.create(piece=self.equipment, item="Blanket", amount=1)
        samband = Equipment.objects.create(title="Samband", location=self.location)
        self.start(self.equipment, samband)
        page = self.client.get(reverse("depot:control", args=[self.control().pk]))
        self.assertContains(page, "B-13 Akuttsekk")
        self.assertContains(page, "B-13 Samband")
        self.assertContains(page, "Bandages × 3")
        self.assertContains(page, date_format(date(2027, 4, 2), "SHORT_DATE_FORMAT"))
        self.assertContains(page, "Blanket × 1")

    def test_the_start_page_ticks_no_due_maintenance_and_every_piece_on_request(self):
        due = set_schedule(
            Equipment.objects.create(
                title="Due", location=EquipmentLocation.objects.create(name="A-1")
            ),
            enabled=True,
            next_due=timezone.localdate(),
        )
        page = self.client.get(reverse("depot:control_start"))
        self.assertContains(page, 'class="row row-cols-1 row-cols-lg-2 g-3 mb-3"')
        self.assertNotContains(page, "depot-card-grid")
        self.assertIsNone(page.context["form"]["pieces"].value())
        self.assertNotContains(page, "Due today")
        everything = self.client.post(reverse("depot:control_start"), {"all": 1})
        self.assertCountEqual(
            everything.context["form"]["pieces"].value(), [str(due.pk), str(self.equipment.pk)]
        )

    def test_an_empty_selection_is_refused(self):
        response = self.start()
        self.assertContains(
            response,
            '<div id="messages"><div class="alert alert-danger" role="alert">'
            "Check the form and try again.</div></div>",
            html=True,
        )
        self.assertContains(response, "Check the form and try again.", count=1)
        self.assertFalse(DepotRecord.objects.exists())

    def test_failed_equipment_selection_does_not_leave_an_empty_open_control(self):
        def fail_selection(execute, sql, params, many, context):
            if sql.startswith("INSERT") and DepotItem._meta.db_table in sql:
                raise RuntimeError("Equipment selection failed")
            return execute(sql, params, many, context)

        with (
            connection.execute_wrapper(fail_selection),
            self.assertRaisesMessage(RuntimeError, "Equipment selection failed"),
        ):
            self.start(self.equipment)
        self.assertFalse(DepotRecord.objects.exists())

    def test_a_running_control_is_not_started_twice(self):
        self.start(self.equipment)
        self.assertEqual(self.client.get(reverse("depot:overview")).status_code, 200)
        self.assertRedirects(self.client.get(reverse("depot:index")), reverse("depot:overview"))
        self.start(self.equipment)
        self.assertEqual(DepotRecord.objects.count(), 1)

    def test_a_control_a_check_in_and_a_maintenance_each_run_on_their_own_pages_and_apart(self):
        names = {
            "control": "depot:control",
            "check_in": "depot:checkin_control",
            "maintenance": "depot:maintenance_control",
        }
        self.assertEqual(
            {flow: reverse(name, args=[7]) for flow, name in names.items()},
            {
                "control": "/depot/control/7/",
                "check_in": "/depot/control/checkin/7/",
                "maintenance": "/depot/control/maintenance/wo/7/control/",
            },
        )
        del names["maintenance"]
        runs = {flow: DepotRecord.objects.create(user=self.user, flow=flow) for flow in names}
        for flow, run in runs.items():
            self.assertEqual(DepotRecord.active_for(self.user, flow), run)
            for other, name in names.items():
                self.assertEqual(
                    self.client.get(reverse(name, args=[url_pk(run)])).status_code,
                    200 if other == flow else 404,
                )
        with self.assertRaises(IntegrityError), transaction.atomic():
            DepotRecord.objects.create(user=self.user, flow="check_in")

    def test_a_second_tab_starting_a_control_is_told_one_is_already_running(self):
        running = DepotRecord.objects.create(user=self.user)
        DepotItem.objects.create(record=running, equipment=self.equipment)
        with mock.patch.object(DepotRecord, "active_for", return_value=None):
            response = self.start(self.equipment)
        self.assertRedirects(response, reverse("depot:index"), fetch_redirect_response=False)
        self.assertEqual(DepotRecord.objects.count(), 1)

    def test_references_do_not_repeat_after_one_is_deleted(self):
        self.start(self.equipment)
        previous = self.control()
        reference = previous.reference
        previous.delete()
        self.start(self.equipment)
        self.assertNotEqual(self.control().reference, reference)

    def test_equipment_ok_toggles_and_is_saved_on_the_control(self):
        self.start(self.equipment)
        control = self.control()
        page = reverse("depot:control", args=[control.pk])
        self.assertRedirects(self.client.post(page, {"ok": [self.equipment.pk]}), page)
        self.assertEqual(self.control().results, {str(self.equipment.pk): "1"})
        self.assertContains(
            self.client.get(page),
            f'name="ok" value="{self.equipment.pk}" id="ok-{self.equipment.pk}" autocomplete="off" checked',
        )
        self.client.post(page)
        self.assertEqual(self.control().results, {})

    def test_an_answer_still_counts_when_the_stock_moves_meanwhile(self):
        self.start(self.equipment)
        self.client.post(
            reverse("depot:control", args=[self.control().pk]), {"ok": [self.equipment.pk]}
        )
        Equipment.objects.filter(pk=self.equipment.pk).update(amount=4)
        summary = self.client.get(reverse("depot:control_summary", args=[self.control().pk]))
        self.assertEqual(summary.status_code, 200)

    def test_a_clean_control_completes_from_the_check_page(self):
        self.start(self.equipment)
        control = self.control()
        page = self.client.get(reverse("depot:control", args=[control.pk]))
        self.assertNotContains(page, 'name="summary"')
        self.assertNotContains(page, "elements")
        response = self.client.post(
            reverse("depot:control", args=[control.pk]),
            {"ok": [self.equipment.pk], "next": "complete"},
        )
        self.assertRedirects(response, reverse("depot:overview"))
        control.refresh_from_db()
        self.assertIsNotNone(control.completed_at)
        self.assertEqual(control.results[str(self.equipment.pk)]["amount"], 1)
        self.assertEqual(self.equipment.depot_items.count(), 1)

    def test_direct_completion_still_requires_every_piece_to_be_checked(self):
        self.start(self.equipment)
        control = self.control()
        url = reverse("depot:control", args=[control.pk])
        self.assertRedirects(self.client.post(url, {"next": "complete"}), url)
        control.refresh_from_db()
        self.assertIsNone(control.completed_at)
        self.assertEqual(control.results, {})

    def test_direct_completion_preserves_returns_and_the_chosen_maintenance_date(self):
        checkout = DepotRecord.objects.create(user=self.user, flow=DepotRecord.Flow.CHECK_OUT)
        taken = DepotItem.objects.create(
            record=checkout, equipment=self.equipment, checked_out_at=timezone.now()
        )
        run = DepotRecord.objects.start_run(
            self.user, DepotRecord.Flow.CHECK_IN, [self.equipment], [checkout.pk]
        )
        self.assertRedirects(
            self.client.post(
                reverse("depot:checkin_control", args=[url_pk(run)]),
                {"ok": [self.equipment.pk], "next": "complete"},
            ),
            reverse("depot:overview"),
        )
        taken.refresh_from_db()
        checkout.refresh_from_db()
        self.equipment.refresh_from_db()
        self.assertIsNotNone(taken.checked_in_at)
        self.assertIsNotNone(checkout.completed_at)
        self.assertEqual(self.equipment.amount, 2)
        set_schedule(self.equipment, enabled=True, next_due=timezone.localdate())
        run = DepotRecord.objects.start_run(self.user, DepotRecord.Flow.MAINTENANCE, [self.equipment])
        due = timezone.localdate() + timedelta(days=28)
        self.assertRedirects(
            self.client.post(
                reverse("depot:maintenance_control", args=[url_pk(run)]),
                {"ok": [self.equipment.pk], "next": "complete", f"next-{self.equipment.pk}": due},
            ),
            reverse("depot:schedule"),
        )
        run.refresh_from_db()
        self.assertIsNotNone(run.completed_at)
        self.assertEqual(scheduled(self.equipment).next_due, due)

    def test_an_order_completes_directly_and_findings_are_reviewed_first(self):
        self.start(self.equipment)
        control = self.control()
        url = reverse("depot:control", args=[control.pk])
        summary = reverse("depot:control_summary", args=[control.pk])
        self.equipment.min_amount = 2
        self.equipment.save(update_fields=["min_amount"])
        self.assertRedirects(
            self.client.post(url, {"ok": [self.equipment.pk], "next": "complete"}), summary
        )
        control.refresh_from_db()
        self.assertIsNone(control.completed_at)
        self.equipment.min_amount = None
        self.equipment.save(update_fields=["min_amount"])
        self.client.post(
            reverse("depot:control_order", args=[control.pk, self.equipment.pk]),
            {"reason": "Bandages"},
        )
        self.assertRedirects(self.client.post(url, {"next": "complete"}), reverse("depot:overview"))
        control.refresh_from_db()
        self.assertIsNotNone(control.completed_at)
        order = control.orders.get()
        self.assertEqual([line["reason"] for line in order.lines], ["Bandages"])
        self.assertEqual(order.purpose, "")

    def test_the_order_is_edited_and_removed_from_its_own_page(self):
        self.start(self.equipment)
        control = self.control()
        order = reverse("depot:control_order", args=[control.pk, self.equipment.pk])
        page = self.client.get(order)
        self.assertContains(page, "B-13 Akuttsekk")
        self.assertNotContains(page, 'name="quantity"')
        self.assertNotContains(page, "card-title")
        self.assertContains(page, "Save order")
        self.assertContains(page, 'placeholder="What should be ordered?"')
        self.client.post(order, {"reason": "3 bandages"})
        self.assertRedirects(
            self.client.post(order, {"reason": "4 bandages"}),
            reverse("depot:control", args=[control.pk]),
        )
        self.assertEqual(
            self.control().order_items,
            [
                {
                    "id": str(self.equipment.pk),
                    "title": "Akuttsekk",
                    "location": "B-13",
                    "reason": "4 bandages",
                }
            ],
        )
        # the control shows the note on the box it was ordered for
        control_page = self.client.get(reverse("depot:control", args=[control.pk]))
        self.assertContains(control_page, "4 bandages")
        self.assertNotContains(control_page, "Order cart")
        self.assertEqual(self.client.get(order).context["form"].initial["reason"], "4 bandages")
        self.assertContains(self.client.post(order, {"reason": ""}), "This field is required.")
        removed = self.client.post(order, {"remove": ""})
        self.assertRedirects(removed, reverse("depot:control", args=[control.pk]))
        self.assertEqual(self.control().order_items, [])

    def test_each_flow_confirms_then_removes_only_the_chosen_pending_order(self):
        other = Equipment.objects.create(title="Radio", location=self.location)
        routes = {
            DepotRecord.Flow.CONTROL: "depot:control",
            DepotRecord.Flow.CHECK_IN: "depot:checkin_control",
            DepotRecord.Flow.MAINTENANCE: "depot:maintenance_control",
        }
        for flow, route in routes.items():
            with self.subTest(flow=flow):
                run = DepotRecord.objects.start_run(self.user, flow, [self.equipment, other])
                for piece in (self.equipment, other):
                    url = reverse(f"{route}_order", args=[url_pk(run), piece.pk])
                    page = self.client.get(url)
                    self.assertContains(page, "Save order")
                    self.assertContains(page, 'href="?remove=1"')
                    self.assertEqual(
                        self.client.post(url, {"reason": piece.title}).status_code, 302
                    )
                self.assertFalse(DepotOrder.objects.filter(record=run).exists())
                run.refresh_from_db()
                original = run.order_items
                url = reverse(f"{route}_order", args=[url_pk(run), self.equipment.pk])
                cart = reverse(route, args=[url_pk(run)])
                self.assertContains(self.client.get(url), 'href="?remove=1"')
                confirmation = self.client.get(f"{url}?remove=1")
                self.assertContains(confirmation, "Are you sure")
                self.assertContains(confirmation, "Delete")
                run.refresh_from_db()
                self.assertEqual(run.order_items, original)
                self.assertEqual(self.client.get(url).status_code, 200)
                run.refresh_from_db()
                self.assertEqual(run.order_items, original)
                self.assertRedirects(self.client.post(f"{url}?remove=1", {"remove": "1"}), cart)
                run.refresh_from_db()
                self.assertEqual(run.order_items, [original[1]])
                self.assertIsNone(run.completed_at)
                self.assertEqual(run.items.count(), 2)
                self.assertFalse(DepotOrder.objects.filter(record=run).exists())
                self.assertRedirects(self.client.post(url, {"remove": "1"}), cart)
                run.refresh_from_db()
                self.assertEqual(run.order_items, [original[1]])

    def test_pending_order_deletion_refuses_other_owners_outside_equipment_and_closed_runs(self):
        outsider = UserProfile.objects.create(email="outsider@example.test", is_superuser=True)
        outside = Equipment.objects.create(title="Outside", location=self.location)
        self.start(self.equipment)
        run = self.control()
        url = reverse("depot:control_order", args=[url_pk(run), self.equipment.pk])
        self.client.post(url, {"reason": "Replacement"})
        run.refresh_from_db()
        original = run.order_items
        self.client.force_login(outsider)
        self.assertEqual(self.client.get(f"{url}?remove=1").status_code, 404)
        self.assertEqual(self.client.post(url, {"remove": "1"}).status_code, 404)
        self.client.force_login(self.user)
        outside_url = reverse("depot:control_order", args=[url_pk(run), outside.pk])
        self.assertEqual(self.client.post(outside_url, {"remove": "1"}).status_code, 404)
        run.completed_at = timezone.now()
        run.save(update_fields=["completed_at"])
        self.assertEqual(self.client.get(f"{url}?remove=1").status_code, 404)
        self.assertEqual(self.client.post(url, {"remove": "1"}).status_code, 404)
        run.refresh_from_db()
        self.assertEqual(run.order_items, original)

    def test_the_summary_waits_for_every_piece_to_be_answered(self):
        self.start(self.equipment)
        control = self.control()
        summary = reverse("depot:control_summary", args=[control.pk])
        refused = self.client.get(summary, follow=True)
        self.assertContains(refused, "Check the form and try again.")
        self.assertEqual(self.client.post(summary).status_code, 302)
        self.assertIsNone(self.control().completed_at)
        self.client.post(
            reverse("depot:control_order", args=[control.pk, self.equipment.pk]), {"reason": "Tape"}
        )
        self.assertContains(self.client.get(summary), "mannequin-warning")

    def test_the_summary_lists_findings_and_the_order_without_action_columns(self):
        Equipment.objects.filter(pk=self.equipment.pk).update(min_amount=20)
        self.start(self.equipment)
        control = self.control()
        self.client.post(reverse("depot:control", args=[control.pk]), {"ok": [self.equipment.pk]})
        self.client.post(
            reverse("depot:control_order", args=[control.pk, self.equipment.pk]), {"reason": "Tape"}
        )
        summary = self.client.get(
            reverse("depot:control_summary", args=[control.pk])
        ).content.decode()
        self.assertEqual(re.findall(r'<h2 class="h4">(.*?)</h2>', summary), [])
        self.assertIn("mannequin-warning", summary)
        self.assertNotIn(">Failed</span>", summary)
        self.assertNotIn(">Tape</span>", summary)
        self.assertIn(f'id="piece-{self.equipment.pk}" class="card h-100"', summary)
        self.assertNotIn(f'id="piece-{self.equipment.pk}-order"', summary)
        self.assertNotIn(
            date_format(timezone.localtime(control.started_at), "SHORT_DATETIME_FORMAT"), summary
        )
        self.assertNotIn('name="order_title"', summary)
        for absent in ("Add to order", "Report deviation", ">Edit<", ">Remove<"):
            self.assertNotIn(absent, summary)

    def test_the_summary_page_completes_without_asking_for_a_title(self):
        Equipment.objects.filter(pk=self.equipment.pk).update(min_amount=20)
        self.start(self.equipment)
        control = self.control()
        page = reverse("depot:control", args=[control.pk])
        self.client.post(page, {"ok": [self.equipment.pk]})
        self.client.post(
            reverse("depot:control_order", args=[control.pk, self.equipment.pk]), {"reason": "Tape"}
        )
        summary = reverse("depot:control_summary", args=[control.pk])
        response = self.client.get(summary)
        self.assertNotContains(response, "<textarea")
        self.assertNotContains(response, 'name="order_title"')
        self.assertRedirects(self.client.post(summary), reverse("depot:overview"))
        control.refresh_from_db()
        self.assertIsNotNone(control.completed_at)
        self.assertEqual(control.orders.get().lines[0]["reason"], "Tape")

    def test_the_final_order_is_retained_when_the_control_completes(self):
        self.start(self.equipment)
        control = self.control()
        self.client.post(
            reverse("depot:control_order", args=[control.pk, self.equipment.pk]),
            {"reason": "3 bandages"},
        )
        completed = self.client.post(
            reverse("depot:control", args=[control.pk]), {"next": "complete"}, follow=True
        )
        self.assertRedirects(completed, reverse("depot:overview"))
        self.assertNotContains(completed, "alert-success")
        order = DepotOrder.objects.get()
        self.assertEqual([line["reason"] for line in order.lines], ["3 bandages"])
        control.refresh_from_db()
        self.assertIsNotNone(control.completed_at)
        for url in (
            reverse("depot:control", args=[control.pk]),
            reverse("depot:control_summary", args=[control.pk]),
        ):
            self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(
            self.client.post(
                reverse("depot:control", args=[control.pk]), {"ok": [self.equipment.pk]}
            ).status_code,
            404,
        )

    def test_what_a_running_control_holds_stays_out_of_the_change_log(self):
        self.start(self.equipment)
        control = self.control()
        for _ in range(3):
            self.client.post(
                reverse("depot:control", args=[control.pk]), {"ok": [self.equipment.pk]}
            )
        self.client.post(
            reverse("depot:control_order", args=[control.pk, self.equipment.pk]), {"reason": "Tape"}
        )
        entries = LogEntry.objects.filter(
            content_type=ContentType.objects.get_for_model(DepotRecord)
        )
        self.assertEqual(entries.filter(action_type="change").count(), 0)
        self.assertNotIn("results", str(entries.values_list("data", flat=True)))

    def test_another_technicians_control_is_not_found(self):
        other = UserProfile.objects.create(email="other@example.test", is_superuser=True)
        control = DepotRecord.objects.create(user=other)
        DepotItem.objects.create(record=control, equipment=self.equipment)
        for url in (
            reverse("depot:control", args=[control.pk]),
            reverse("depot:control_order", args=[control.pk, self.equipment.pk]),
        ):
            self.assertEqual(self.client.get(url).status_code, 404)


class CompletionTests(TestCase):
    def setUp(self):
        self.user = UserProfile.objects.create(
            email="control-completion@example.test", is_superuser=True
        )
        self.client.force_login(self.user)
        location = EquipmentLocation.objects.create(name="Store")
        self.radio = set_schedule(
            Equipment.objects.create(title="Radio", location=location, amount=2, min_amount=3),
            enabled=True,
            **weekly(timezone.localdate()),
        )
        self.bag = Equipment.objects.create(title="Bag", location=location, amount=2)
        self.run_record = DepotRecord.objects.create(
            user=self.user, summary="Done", results={str(self.radio.pk): "2", str(self.bag.pk): "2"}
        )
        for piece in (self.radio, self.bag):
            DepotItem.objects.create(record=self.run_record, equipment=piece)
        self.url = reverse("depot:control_summary", args=[self.run_record.pk])

    def complete(self):
        return self.client.post(self.url)

    def test_completion_records_what_the_shelf_holds_and_its_names(self):
        self.assertRedirects(self.complete(), reverse("depot:overview"))
        self.run_record.refresh_from_db()
        self.assertEqual(
            self.run_record.results[str(self.radio.pk)],
            {
                "id": str(self.radio.pk),
                "title": "Radio",
                "location": "Store",
                "minAmount": 3,
                "amount": 2,
                "finding": True,
                "ok": True,
                "maintenance": None,
                "contents": [],
            },
        )
        self.assertIsNotNone(self.run_record.completed_at)
        self.assertEqual(self.run_record.summary, "Done")
        self.radio.refresh_from_db()
        self.bag.refresh_from_db()
        self.assertEqual((self.radio.amount, self.bag.amount), (2, 2))
        self.assertFalse(self.radio.history.exists())
        self.assertIsNone(scheduled(self.radio).next_due)
        self.assertIsNone(scheduled(self.bag).next_due)
        self.assertEqual(self.complete().status_code, 404)

    def test_the_summary_lists_what_falls_short(self):
        summary = self.client.get(self.url)
        self.assertEqual(
            [
                piece.title
                for piece in summary.context["checked"]
                if piece.finding or piece.reported
            ],
            ["Radio"],
        )
        tones = {piece.title: piece.tone for piece in summary.context["checked"]}
        self.assertNotIn(tones["Radio"], ("", "success"))

    def test_the_summary_lists_a_piece_with_a_reported_deviation_as_a_finding(self):
        deviation = Deviation.objects.create(
            title="Torn strap",
            description="Torn",
            type=DepotDeviationType.get_value(),
            subject=self.bag,
            submitter_email=self.user.email,
            status=Deviation.Statuses.DRAFT,
        )
        self.run_record.link_deviation(deviation, equipment=self.bag)
        summary = self.client.get(self.url)
        self.assertEqual(
            [
                piece.title
                for piece in summary.context["checked"]
                if piece.finding or piece.reported
            ],
            ["Bag", "Radio"],
        )

    def test_a_maintenance_raises_no_low_stock_finding(self):
        DepotRecord.objects.filter(pk=self.run_record.pk).update(flow=DepotRecord.Flow.MAINTENANCE)
        self.run_record.refresh_from_db()
        url = reverse("depot:maintenance_control_summary", args=[url_pk(self.run_record)])
        self.assertFalse(any(piece.finding for piece in self.client.get(url).context["checked"]))
        self.client.post(url)
        self.run_record.refresh_from_db()
        self.assertIs(self.run_record.results[str(self.radio.pk)]["finding"], False)

    def test_completion_requires_the_users_own_open_control(self):
        other = UserProfile.objects.create(email="other-technician@example.test", is_superuser=True)
        self.client.force_login(other)
        self.assertEqual(self.complete().status_code, 404)
        self.run_record.refresh_from_db()
        self.assertIsNone(self.run_record.completed_at)

    def viewer(self):
        technician = UserProfile.objects.create(email="viewer@example.test")
        for permission in ("depot.manage_equipment", "depot.view_equipment"):
            assign_perm(permission, technician)
        self.client.force_login(technician)
        return technician

    def test_a_technician_who_may_not_change_equipment_completes_the_control(self):
        technician = self.viewer()
        DepotRecord.objects.filter(pk=self.run_record.pk).update(user=technician)
        self.assertRedirects(self.complete(), reverse("depot:overview"))
        self.run_record.refresh_from_db()
        self.assertIsNotNone(self.run_record.completed_at)
        self.radio.refresh_from_db()
        self.assertIsNone(scheduled(self.radio).next_due)

    def test_a_technician_who_may_not_change_equipment_completes_a_maintenance(self):
        technician = self.viewer()
        DepotRecord.objects.filter(pk=self.run_record.pk).update(
            user=technician, flow=DepotRecord.Flow.MAINTENANCE
        )
        self.run_record.refresh_from_db()
        url = reverse("depot:maintenance_control_summary", args=[url_pk(self.run_record)])
        self.assertRedirects(self.client.post(url), reverse("depot:schedule"))
        self.radio.refresh_from_db()
        self.assertEqual(scheduled(self.radio).next_due, timezone.localdate() + timedelta(days=7))

    def test_completing_needs_the_right_to_perform_a_depot_control(self):
        editor = UserProfile.objects.create(email="editor@example.test")
        for permission in ("view_equipment", "change_equipment"):
            assign_perm(f"depot.{permission}", editor)
        DepotRecord.objects.filter(pk=self.run_record.pk).update(user=editor)
        self.client.force_login(editor)
        self.assertEqual(self.complete().status_code, 403)
        self.run_record.refresh_from_db()
        with self.assertRaises(PermissionDenied):
            self.run_record.complete(editor)
        self.run_record.refresh_from_db()
        self.assertIsNone(self.run_record.completed_at)
        self.radio.refresh_from_db()
        self.assertIsNone(scheduled(self.radio).next_due)

    def test_a_control_holding_equipment_the_user_cannot_see_is_not_shown_or_completed(self):
        technician = UserProfile.objects.create(email="scoped@example.test")
        assign_perm("depot.manage_equipment", technician)
        DepotRecord.objects.filter(pk=self.run_record.pk).update(user=technician)
        self.client.force_login(technician)
        page = self.client.get(reverse("depot:control", args=[self.run_record.pk]))
        self.assertNotContains(page, "Radio", status_code=403)
        self.assertEqual(self.complete().status_code, 403)
        self.run_record.refresh_from_db()
        self.assertIsNone(self.run_record.completed_at)
