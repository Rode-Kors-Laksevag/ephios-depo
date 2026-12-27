import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from guardian.shortcuts import assign_perm, remove_perm

from ephios.core.models import UserProfile
from ephios.modellogging.models import LogEntry
from ephios_depot.dynamic_preferences_registry import DepotDeviationType
from ephios_depot.models import DepotItem, DepotOrder, DepotRecord
from ephios_deviations.models import Deviation
from ephios_depot.models import Equipment, EquipmentContent, EquipmentLocation
from ephios_vehicles.models import Vehicle
from tests.conftest import derived


class HistoryTests(TestCase):
    def setUp(self):
        self.user = UserProfile.objects.create(
            email="history@example.test", display_name="History Tester"
        )
        self.other = UserProfile.objects.create(email="other-technician@example.test")
        self.equipment = Equipment.objects.create(
            title="Current equipment name",
            location=EquipmentLocation.objects.create(name="Current shelf"),
            amount=8,
            min_amount=3,
        )
        assign_perm("depot.manage_equipment", self.user)
        assign_perm("depot.view_equipment", self.user)
        self.client.force_login(self.user)
        self.url = reverse("depot:history")

    def record(
        self,
        *,
        user=None,
        equipment=None,
        results=None,
        completed_at=None,
        flow="control",
        returns=None,
    ):
        selected = equipment or [self.equipment]
        if results is None:
            results = {
                str(piece.pk): {
                    "id": str(piece.pk),
                    "title": "Recorded equipment",
                    "location": "Recorded shelf",
                    "amount": 2,
                    "minAmount": 3,
                    "finding": "Low stock",
                    "ok": True,
                    "contents": [],
                }
                for piece in selected
            }
        record = DepotRecord.objects.create(
            user=user or self.user,
            flow=flow,
            completed_at=completed_at or timezone.now(),
            summary="Completed maintenance",
            results=results,
        )
        for piece in selected:
            DepotItem.objects.create(record=record, equipment=piece, returns=returns)
        return record

    def check_out(self, purpose, *, user=None, completed_at=None):
        return DepotRecord.objects.create(
            flow="check_out", purpose=purpose, user=user or self.user, completed_at=completed_at
        )

    def detail(self, record):
        return reverse("depot:history_detail", args=[record.pk])

    def listed(self, client=None):
        return [row.pk for row in (client or self.client).get(self.url).context["records"]]

    def test_flows_keep_their_labels_in_a_pill_or_badge(self):
        labels = {
            DepotRecord.Flow.CHECK_IN: "badge text-bg-info",
            DepotRecord.Flow.CHECK_OUT: "badge text-bg-primary",
        }
        for flow in [*labels, DepotRecord.Flow.CONTROL, DepotRecord.Flow.MAINTENANCE]:
            self.record(flow=flow)
        page = self.client.get(self.url)
        for flow, classes in labels.items():
            self.assertContains(page, f'<span class="{classes}">{flow.label}</span>', html=True)
        # A control has no car, and the kind is not a badge of its own.
        self.assertNotContains(page, "me-1 badge text-bg-secondary")

    def test_history_shows_equipment_counts_by_kind_without_status_pills(self):
        now = timezone.now()
        expected = {}
        other_equipment = Equipment.objects.create(
            title="Second piece", location=self.equipment.location
        )
        for returned in range(3):
            checkout = self.check_out("Exercise", completed_at=now if returned == 2 else None)
            for index, equipment in enumerate((self.equipment, other_equipment)):
                DepotItem.objects.create(
                    record=checkout,
                    equipment=equipment,
                    checked_out_at=now,
                    checked_in_at=now if index < returned else None,
                )
            expected[checkout.pk] = "dolly", "2"
        kinds = {
            DepotRecord.Flow.CHECK_IN: ("dolly fa-flip-horizontal", "1/1"),
            DepotRecord.Flow.CONTROL: ("clipboard-check", "1"),
            DepotRecord.Flow.MAINTENANCE: ("clipboard-check", "1"),
        }
        for flow, kind in kinds.items():
            for finding in ("", "Low stock"):
                record = self.record(flow=flow)
                record.results[str(self.equipment.pk)]["finding"] = finding
                record.save(update_fields=["results"])
                expected[record.pk] = kind

        page = self.client.get(self.url).content.decode()
        rows = re.findall(
            r'<li class="list-group-item[^\"]*" id="piece-(\d+)">(.*?)</li>', page, re.DOTALL
        )
        self.assertEqual(len(rows), len(expected))
        for pk, row in rows:
            icon, count = expected[int(pk)]
            with self.subTest(record=pk):
                self.assertIn(
                    f'<span class="fas fa-{icon}" aria-hidden="true"></span> {count}</span>', row
                )
                self.assertNotIn("fa-list", row)
                self.assertNotIn("badge rounded-pill", row)

    def test_manual_deviation_without_stock_shortage_warns_on_record_and_equipment(self):
        record = self.record(flow="maintenance")
        record.results[str(self.equipment.pk)]["finding"] = ""
        record.save(update_fields=["results"])
        deviation = Deviation.objects.create(
            subject=self.equipment,
            title="Broken switch",
            type=DepotDeviationType.get_value(),
            status=Deviation.Statuses.REPORTED,
            submitter=self.user,
            submitter_email=self.user.email,
        )
        record.link_deviation(deviation, equipment=self.equipment)
        page = self.client.get(self.detail(record))
        self.assertContains(page, "mannequin-danger")
        self.assertNotContains(page, ">Passed</span>")

    def test_lost_equipment_closes_checkout_without_claiming_a_physical_return(self):
        checkout = self.check_out("Lost on exercise")
        taken = DepotItem.objects.create(
            record=checkout, equipment=self.equipment, checked_out_at=timezone.now()
        )
        amount = self.equipment.amount
        taken.bring_back(self.user, lost=True)
        self.equipment.refresh_from_db()
        self.assertEqual(self.equipment.amount, amount)
        page = self.client.get(reverse("depot:checkout_detail", args=[checkout.pk]))
        checkout.refresh_from_db()
        self.assertIsNotNone(checkout.completed_at)
        self.assertNotContains(page, ">Returned</span>")

    def test_another_browser_reads_the_saved_record_and_its_original_labels(self):
        record = self.record()
        order = DepotOrder.objects.create(record=record, user=self.user)
        record.order_items = [
            {
                "id": str(self.equipment.pk),
                "title": "Ordered item",
                "location": "Order shelf",
                "quantity": 2,
                "reason": "Torn",
            }
        ]
        record.save(update_fields=["order_items"])
        Equipment.objects.filter(pk=self.equipment.pk).update(
            title="Renamed equipment", min_amount=20
        )
        browser = Client()
        browser.force_login(self.user)
        self.assertEqual(self.listed(browser), [record.pk])
        history = browser.get(self.url)
        self.assertContains(history, f'href="{self.detail(record)}"')
        saved = browser.get(self.detail(record))
        self.assertContains(saved, "Recorded equipment")
        self.assertContains(saved, "Completed maintenance")
        self.assertNotContains(saved, "2 / 3")
        self.assertContains(saved, "mannequin-warning", 1)
        self.assertNotContains(saved, ">Failed</span>")
        self.assertNotContains(saved, "Low stock")
        self.assertNotContains(saved, "Torn × 2")
        self.assertContains(saved, reverse("depot:equipment_order_detail", args=[order.pk]))
        self.assertNotContains(saved, "Renamed equipment")

    def test_a_record_without_orders_omits_the_empty_order_section(self):
        saved = self.client.get(self.detail(self.record(results={})))
        self.assertNotContains(saved, "text-bg-warning")
        self.assertNotContains(saved, "Order cart is empty")

    def test_history_lists_everyones_completed_records_but_no_open_run(self):
        mine = self.record()
        other = self.record(user=self.other)
        active = DepotRecord.objects.create(user=self.user)
        DepotItem.objects.create(record=active, equipment=self.equipment)
        self.assertCountEqual(self.listed(), [mine.pk, other.pk])
        self.assertEqual(self.client.get(self.detail(other)).status_code, 200)
        self.assertEqual(self.client.get(self.detail(active)).status_code, 404)

    def test_deleted_equipment_snapshot_requires_global_visibility_and_remains_complete(self):
        record = self.record()
        remove_perm("depot.view_equipment", self.user)
        self.equipment.delete()
        self.assertFalse(record.equipment.exists())
        self.assertEqual(self.listed(), [])
        self.assertEqual(self.client.get(self.detail(record)).status_code, 404)

        assign_perm("depot.view_equipment", self.user)
        self.assertEqual(self.listed(), [record.pk])
        self.assertContains(self.client.get(self.detail(record)), "Recorded equipment")

        remove_perm("depot.view_equipment", self.user)
        self.assertEqual(self.listed(), [])
        self.assertEqual(self.client.get(self.detail(record)).status_code, 404)

    def test_history_requires_maintenance_permission_even_for_an_order_approver(self):
        record = self.record()
        remove_perm("depot.manage_equipment", self.user)
        assign_perm("depot.approve_equipment_order", self.user)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.get(self.detail(record)).status_code, 403)

    def test_the_record_page_escapes_text(self):
        record = self.record(
            results={
                str(self.equipment.pk): {
                    "id": str(self.equipment.pk),
                    "title": "<script>equipment</script>",
                    "location": "Shelf & store",
                    "amount": 0,
                    "minAmount": 1,
                    "finding": "Low stock",
                    "contents": [],
                }
            }
        )
        record.summary = "<img src=x>"
        record.save(update_fields=["summary"])
        page = self.client.get(self.detail(record))
        self.assertContains(page, "&lt;script&gt;equipment&lt;/script&gt;")
        self.assertContains(page, "Shelf &amp; store")
        self.assertContains(page, "&lt;img src=x&gt;")
        self.assertContains(page, f'href="{self.url}"')

    def test_completed_date_is_local_and_history_is_ordered_by_completion(self):
        first = self.record(completed_at=datetime(2026, 9, 29, 23, 30, tzinfo=UTC))
        second = self.record(completed_at=first.completed_at + timedelta(hours=1))
        with timezone.override("Europe/Oslo"):
            history = self.client.get(self.url)
        self.assertEqual([row.pk for row in history.context["records"]], [second.pk, first.pk])
        self.assertContains(history, date_format(date(2026, 9, 30), "SHORT_DATE_FORMAT"), count=2)

    def test_older_records_are_not_dropped_after_fifty_controls(self):
        records = [self.record() for _ in range(51)]
        self.assertEqual(len(self.listed()), 51)
        self.assertEqual(self.client.get(self.detail(records[0])).status_code, 200)

    def test_the_history_lives_under_the_control_pages(self):
        self.assertEqual(self.url, "/depot/control/history/")
        self.assertEqual(
            self.detail(self.record()), f"/depot/control/history/{DepotRecord.objects.get().pk}/"
        )

    def test_the_history_lists_controls_check_ins_and_check_outs_by_type(self):
        control = self.record()
        out = self.check_out("Kurs")
        back = self.check_out("Øvelse", completed_at=timezone.now())
        self.check_out("Someone else's", user=self.other)
        taken = DepotItem.objects.create(
            record=out, equipment=self.equipment, checked_out_at=timezone.now()
        )
        check_in = self.record(flow="check_in", returns=taken)
        run = self.record(flow="maintenance")
        page = self.client.get(self.url)
        self.assertEqual(
            {(str(row), row.get_flow_display()) for row in page.context["records"]},
            {
                (control.reference, "Depot Control"),
                (check_in.reference, "Check in"),
                (run.reference, "Maintenance"),
                ("Kurs", "Check out"),
                ("Øvelse", "Check out"),
                ("Someone else's", "Check out"),
            },
        )
        self.assertContains(page, reverse("depot:checkout_detail", args=[out.pk]))
        self.assertContains(page, reverse("depot:checkout_detail", args=[back.pk]))

    def test_every_history_row_links_to_a_page_that_opens(self):
        now = timezone.now()
        back = self.check_out("AKSJON", completed_at=now)
        taken = DepotItem.objects.create(
            record=back, equipment=self.equipment, checked_out_at=now, checked_in_at=now
        )
        out = self.check_out("Kurs")
        DepotItem.objects.create(record=out, equipment=self.equipment, checked_out_at=now)
        self.record(flow="check_in", returns=taken)
        self.record()
        self.record(flow="maintenance")
        page = self.client.get(self.url).content.decode()
        rows = re.findall(
            r'<li class="list-group-item[^"]*" id="piece-\d+">(.*?)</li>', page, re.DOTALL
        )
        self.assertEqual(len(rows), 5)
        for row in rows:
            link = re.search(r'href="([^"]+)"', row)
            self.assertIsNotNone(link, row)
            self.assertEqual(self.client.get(link[1]).status_code, 200, link[1])
        returned = self.client.get(reverse("depot:checkout_detail", args=[back.pk]))
        self.assertContains(returned, "Current equipment name")
        self.assertContains(returned, f'btn-primary" href="{self.url}"')
        still_out = self.client.get(reverse("depot:checkout_detail", args=[out.pk]))
        self.assertContains(still_out, f'btn-primary" href="{reverse("depot:overview")}"')

    def test_the_history_can_be_searched_and_filtered(self):
        old = self.record(completed_at=datetime(2026, 9, 1, 10, tzinfo=UTC))
        clean = self.record(
            results={
                str(self.equipment.pk): {
                    "id": str(self.equipment.pk),
                    "title": "Radio",
                    "location": "Shelf B",
                    "amount": 5,
                    "minAmount": 1,
                    "finding": "",
                }
            }
        )
        self.check_out("Kurs")

        def labels(**params):
            return {str(row) for row in self.client.get(self.url, params).context["records"]}

        self.assertEqual(labels(), {old.reference, clean.reference, "Kurs"})
        self.assertEqual(labels(query="tester"), {old.reference, clean.reference, "Kurs"})
        self.assertEqual(labels(query="nobody"), set())
        self.assertEqual(labels(query="radio"), set())
        self.assertEqual(labels(kinds=["check_out"]), {"Kurs"})
        self.assertEqual(labels(kinds=["control"]), {old.reference, clean.reference})
        self.assertEqual(
            labels(kinds=["control", "check_out"]), {old.reference, clean.reference, "Kurs"}
        )
        self.assertEqual(labels(kinds=["maintenance"]), set())
        self.assertEqual(labels(date_to="2026-09-30"), {old.reference})
        self.assertEqual(labels(date_from="2026-10-01"), {clean.reference, "Kurs"})
        self.assertEqual(labels(date="not a date"), {old.reference, clean.reference, "Kurs"})

    def test_a_chosen_type_is_narrowed_to_its_equipment_or_vehicle(self):
        stretcher = Equipment.objects.create(title="Stretcher", location=self.equipment.location)
        car = Vehicle.objects.create(name="History car")
        control = self.record()
        other = self.record(equipment=[stretcher])
        out = DepotRecord.objects.create(
            flow="check_out", purpose="Kurs", user=self.user, vehicle=car
        )
        taken = DepotItem.objects.create(
            record=out, equipment=stretcher, checked_out_at=timezone.now()
        )
        back = self.record(flow="check_in", equipment=[stretcher], returns=taken)

        def labels(**params):
            return {str(row) for row in self.client.get(self.url, params).context["records"]}

        # A piece is found by its shelf and title as they read together, or by a part of either.
        self.assertEqual(
            labels(kinds=["control"], piece="shelf current equipment"), {control.reference}
        )
        # Spaces and hyphens do not count: "Unit 51" is on the shelf "Unit 5-1".
        self.assertEqual(
            labels(kinds=["control"], piece="Currentshelf current-equip"), {control.reference}
        )
        self.assertEqual(
            labels(kinds=["control", "check_out", "check_in"], piece=" stretch "),
            {other.reference, "Kurs", back.reference},
        )
        self.assertEqual(
            labels(kinds=["check_in", "check_out"], piece="history car"), {"Kurs", back.reference}
        )
        self.assertEqual(labels(kinds=["control"], piece="history car"), set())
        # The field shows once a type is chosen, so without a type it narrows nothing.
        self.assertEqual(
            labels(piece="stretch"), {control.reference, other.reference, "Kurs", back.reference}
        )
        page = self.client.get(self.url)
        import ephios_depot

        depot_css = (Path(ephios_depot.__file__).parent / "static/depot/depot.css").read_text(
            encoding="utf-8"
        )
        self.assertIn("#filter-form:not(:has(#id_kinds :checked)) #div_id_piece", depot_css)
        self.assertContains(page, 'id="div_id_piece"')
        self.assertContains(page, 'name="piece" placeholder="Search for…"')
        self.assertNotContains(page, 'for="id_piece"')

    def test_the_second_date_of_the_filter_has_no_text_of_its_own(self):
        page = self.client.get(self.url)
        self.assertContains(page, 'for="id_date_from"')
        self.assertContains(page, 'name="date_to" aria-label="To"')
        self.assertNotContains(page, 'for="id_date_to"')

    def complete(self, flow, pieces, checkouts=()):
        run = DepotRecord.objects.start_run(self.user, flow, pieces, [c.pk for c in checkouts])
        run.results = {str(piece.pk): "1" for piece in pieces}
        run.save(update_fields=["results"])
        with transaction.atomic():
            run.complete(self.user)
        return DepotRecord.objects.get(pk=run.pk)

    def test_a_check_in_is_named_after_its_check_outs_on_its_row_and_page(self):
        second = Equipment.objects.create(title="Second piece", location=self.equipment.location)
        taken = [self.check_out("SAR"), self.check_out("")]
        for checkout, piece in zip(taken, (self.equipment, second), strict=True):
            DepotItem.objects.create(record=checkout, equipment=piece, checked_out_at=timezone.now())
        check_in = self.complete(DepotRecord.Flow.CHECK_IN, [self.equipment, second], taken)
        self.assertEqual(check_in.purpose, "SAR")
        self.assertContains(self.client.get(self.url), '<h5 class="mb-0 text-break">SAR</h5>', 2)
        page = self.client.get(self.detail(check_in))
        self.assertContains(page, "<title>SAR")
        self.assertContains(
            page, '<h1 class="card-title fw-bold fs-1 text-break">SAR</h1>', html=True
        )

    def test_completing_a_check_in_logs_the_completion_without_a_name_change(self):
        checkout = self.check_out("SAR")
        DepotItem.objects.create(
            record=checkout, equipment=self.equipment, checked_out_at=timezone.now()
        )
        run = DepotRecord.objects.start_run(
            self.user, DepotRecord.Flow.CHECK_IN, [self.equipment], [checkout.pk]
        )
        DepotRecord.objects.filter(pk=run.pk).update(results={str(self.equipment.pk): "1"})
        with transaction.atomic():
            DepotRecord.objects.get(pk=run.pk).complete(self.user)
        completion = LogEntry.objects.filter(
            content_type__model="depotrecord", content_object_id=run.pk
        ).first()
        self.assertIn("field-completed_at", completion.data)
        self.assertNotIn("field-purpose", completion.data)
        self.assertEqual(derived(completion), {"Returned": [[], [str(self.equipment)]]})
        self.assertEqual(DepotRecord.objects.get(pk=run.pk).purpose, "SAR")
        returned = LogEntry.objects.get(
            content_type__model="depotrecord", content_object_id=checkout.pk, action_type="change"
        )
        self.assertIn("field-completed_at", returned.data)

    def test_a_completed_control_keeps_the_contents_it_counted(self):
        EquipmentContent.objects.create(
            piece=self.equipment, item="Batteries", amount=4, expiry_date=date(2027, 3, 1)
        )
        control = self.complete(DepotRecord.Flow.CONTROL, [self.equipment])
        EquipmentContent.objects.update(amount=9, expiry_date=None)
        page = self.client.get(self.detail(control))
        self.assertContains(page, "Batteries × 4")
        self.assertContains(page, date_format(date(2027, 3, 1), "SHORT_DATE_FORMAT"))
        self.assertNotContains(page, "Batteries × 9")
