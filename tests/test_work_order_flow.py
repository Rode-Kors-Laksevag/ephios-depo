from datetime import date, datetime, timedelta

import recurrence
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from guardian.shortcuts import assign_perm

from ephios.core.models import UserProfile
from ephios_depot import repeats
from ephios_depot.models import DepotRecord, MaintenancePlan, WorkOrder
from ephios_depot.models import Equipment, EquipmentLocation
from tests.conftest import weekly


class WorkOrderFlowTests(TestCase):
    def setUp(self):
        self.user = UserProfile.objects.create(email="work-orders@example.test")
        for permission in ("depot.manage_equipment", "depot.view_equipment"):
            assign_perm(permission, self.user)
        self.client.force_login(self.user)
        location = EquipmentLocation.objects.create(name="B-18")
        self.plans = [
            MaintenancePlan.objects.create(
                equipment=Equipment.objects.create(title=title, location=location),
                enabled=True,
                next_due=date(2026, 12, 2),
                maintenance_title=title,
                **weekly(date(2026, 12, 2)),
            )
            for title in ("Tablets", "GPS")
        ]

    def open_order(self, plan):
        return WorkOrder.objects.get(plan=plan, record=None)

    def test_an_open_work_order_starts_its_own_maintenance(self):
        order = self.open_order(self.plans[0])
        page = self.client.get(reverse("depot:work_order", args=[order.pk]))
        self.assertContains(page, 'name="confirm" value="true"')
        # Back on the left and the start on the right of one line.
        self.assertRegex(
            page.content.decode(),
            r'(?s)<div class="mb-3">\s*<a [^>]*action-navigate-back.*?</a>\s*<form [^>]*float-end',
        )
        response = self.client.post(
            reverse("depot:maintenance_select"),
            {"plan": self.plans[0].pk, "pieces": self.plans[0].equipment_id, "confirm": "true"},
        )
        run = DepotRecord.objects.get(flow=DepotRecord.Flow.MAINTENANCE, completed_at=None)
        self.assertRedirects(response, f"/depot/control/maintenance/wo/{order.pk}/control/")
        self.assertEqual(
            list(run.equipment.values_list("pk", flat=True)), [self.plans[0].equipment_id]
        )
        control = self.client.get(reverse("depot:maintenance_control", args=[order.pk]))
        self.assertContains(control, order.reference)

    def test_a_run_that_does_not_pass_closes_its_work_order_and_the_job_gets_a_new_one(self):
        order = self.open_order(self.plans[0])
        piece = self.plans[0].equipment_id
        self.client.post(
            reverse("depot:maintenance_select"),
            {"plan": self.plans[0].pk, "pieces": piece, "confirm": "true"},
        )
        page = reverse("depot:work_order", args=[order.pk])
        self.client.post(
            reverse("depot:maintenance_control_order", args=[order.pk, piece]), {"reason": "Tape"}
        )
        self.client.post(reverse("depot:maintenance_control_summary", args=[order.pk]))
        order.refresh_from_db()
        self.assertIsNotNone(order.record.completed_at)
        self.assertNotEqual(self.open_order(self.plans[0]).pk, order.pk)
        self.assertContains(self.client.get(page), order.reference)

    def test_ticked_work_orders_each_run_on_their_own_page(self):
        orders = [self.open_order(plan) for plan in self.plans]
        response = self.client.post(
            reverse("depot:maintenance_select"),
            {
                "plan": [plan.pk for plan in self.plans],
                "pieces": [plan.equipment_id for plan in self.plans],
                "confirm": "true",
            },
        )
        self.assertRedirects(response, reverse("depot:maintenance_control", args=[orders[0].pk]))
        for order in orders:
            order.refresh_from_db()
            self.assertEqual(list(order.record.equipment.all()), [order.equipment])
        self.client.post(reverse("depot:maintenance_control", args=[orders[1].pk]), {"remove": "1"})
        orders[1].refresh_from_db()
        self.assertIsNone(orders[1].record)
        self.assertEqual(WorkOrder.objects.filter(plan=self.plans[1]).count(), 1)

    def start(self, plan):
        return self.client.post(
            reverse("depot:maintenance_select"),
            {"plan": plan.pk, "pieces": plan.equipment_id, "confirm": "true"},
        )

    def test_the_work_order_page_shows_the_job_and_start_opens_the_work(self):
        order = self.open_order(self.plans[0])
        document = reverse("depot:work_order", args=[order.pk])
        work = reverse("depot:maintenance_control", args=[order.pk])
        self.assertRedirects(self.start(self.plans[0]), work)
        page = self.client.get(document)
        self.assertContains(page, "Tablets")
        self.assertNotContains(page, 'name="ok"')
        self.assertRedirects(self.start(self.plans[0]), work)
        self.client.post(work, {"remove": "1"})
        self.assertRedirects(self.client.post(work, {"remove": "1"}), document)

    def test_someone_elses_work_order_names_its_holder_and_offers_no_start(self):
        order = self.open_order(self.plans[0])
        holder = UserProfile.objects.create(email="kari@example.test", display_name="Kari Holder")
        for permission in ("depot.manage_equipment", "depot.view_equipment"):
            assign_perm(permission, holder)
        self.client.force_login(holder)
        self.start(self.plans[0])
        self.client.force_login(self.user)
        page = self.client.get(reverse("depot:work_order", args=[order.pk]))
        self.assertContains(page, "Kari Holder")
        self.assertNotContains(page, 'name="confirm"')
        self.assertRedirects(self.start(self.plans[0]), reverse("depot:work_order", args=[order.pk]))

    def test_a_reorder_only_job_closes_its_work_order_but_does_not_pass(self):
        order = self.open_order(self.plans[0])
        piece = self.plans[0].equipment_id
        self.start(self.plans[0])
        order_page = reverse("depot:maintenance_control_order", args=[order.pk, piece])
        self.client.post(order_page, {"reason": "Tape"})
        self.client.post(reverse("depot:maintenance_control_summary", args=[order.pk]))
        order.refresh_from_db()
        self.assertFalse(order.record.passed)
        page = self.client.get(reverse("depot:work_order", args=[order.pk]))
        self.assertContains(page, "mannequin-warning")
        self.assertNotContains(page, "mannequin-success")

    def test_two_ticked_jobs_on_one_piece_both_start(self):
        second = MaintenancePlan.objects.create(
            equipment_id=self.plans[0].equipment_id,
            enabled=True,
            next_due=date(2026, 12, 9),
            maintenance_title="Firmware",
            **weekly(date(2026, 12, 9)),
        )
        self.client.post(
            reverse("depot:maintenance_select"),
            {
                "plan": [self.plans[0].pk, second.pk],
                "pieces": self.plans[0].equipment_id,
                "confirm": "true",
            },
        )
        for plan in (self.plans[0], second):
            self.assertTrue(plan.work_orders.exclude(record=None).exists())
        self.assertEqual(DepotRecord.objects.filter(completed_at=None).count(), 2)

    def test_a_job_in_progress_cannot_be_removed(self):
        assign_perm("depot.change_equipment", self.user)
        order = self.open_order(self.plans[0])
        self.start(self.plans[0])
        remove = reverse("depot:maintenance_remove", args=[self.plans[0].pk])
        self.client.post(remove)
        self.plans[0].refresh_from_db()
        self.assertTrue(self.plans[0].enabled)
        self.assertTrue(WorkOrder.objects.filter(pk=order.pk).exists())

    def test_a_next_date_in_the_past_is_ignored(self):
        order = self.open_order(self.plans[0])
        piece = self.plans[0].equipment_id
        self.start(self.plans[0])
        work = reverse("depot:maintenance_control", args=[order.pk])
        yesterday = timezone.localdate() - timedelta(days=1)
        self.client.post(work, {"ok": [piece], f"next-{piece}": yesterday.isoformat()})
        self.client.post(reverse("depot:maintenance_control_summary", args=[order.pk]))
        self.plans[0].refresh_from_db()
        self.assertGreater(self.plans[0].next_due, timezone.localdate())

    def test_a_deleted_users_work_order_can_be_started_again(self):
        order = self.open_order(self.plans[0])
        holder = UserProfile.objects.create(email="gone@example.test")
        assign_perm("depot.manage_equipment", holder)
        DepotRecord.objects.start_run(holder, DepotRecord.Flow.MAINTENANCE, [order.equipment])
        holder.delete()
        response = self.start(self.plans[0])
        self.assertRedirects(response, reverse("depot:maintenance_control", args=[order.pk]))
        order.refresh_from_db()
        self.assertEqual(order.record.user, self.user)

    def test_editing_a_job_mid_run_keeps_the_work_orders_title(self):
        order = self.open_order(self.plans[0])
        self.start(self.plans[0])
        self.plans[0].maintenance_title = "Tablets and chargers"
        self.plans[0].save()
        order.refresh_from_db()
        self.assertEqual(order.title, "Tablets")
        self.assertEqual(self.plans[0].work_orders.count(), 1)

    def test_a_one_off_job_added_today_keeps_its_date(self):
        assign_perm("depot.change_equipment", self.user)
        piece = Equipment.objects.create(
            title="Stretcher", location=self.plans[0].equipment.location
        )
        add = reverse("depot:maintenance_add")
        form = self.client.get(add).context["form"]
        times = {
            name: form[name].value()
            for name in ("start_date", "start_time", "end_date", "end_time")
        }
        self.client.post(
            add,
            {
                "equipment": piece.pk,
                "maintenance_title": "Annual service",
                "maintenance_description": "Service it.",
                "maintenance_repeats": "",
                **times,
            },
        )
        plan = piece.maintenance_plans.get()
        self.assertEqual(plan.next_due, timezone.localdate())

    def test_a_monthly_repeat_on_the_last_day_falls_on_each_month_end(self):
        start = timezone.make_aware(datetime(2027, 1, 31, 8))
        schedule = recurrence.deserialize("RRULE:FREQ=MONTHLY;COUNT=3;BYMONTHDAY=-1")
        days = [
            day.date()
            for day in repeats.occurrences(schedule, start, start, start + timedelta(days=90))
        ]
        self.assertEqual(days, [date(2027, 1, 31), date(2027, 2, 28), date(2027, 3, 31)])

    def complete(self, plan, **answers):
        order = self.open_order(plan)
        self.start(plan)
        work = reverse("depot:maintenance_control", args=[order.pk])
        self.client.post(work, answers or {"ok": [plan.equipment_id]})
        self.client.post(reverse("depot:maintenance_control_summary", args=[order.pk]))
        order.refresh_from_db()
        return order

    def test_history_and_the_equipment_tab_open_the_work_order(self):
        assign_perm("depot.view_equipment", self.user)
        order = self.complete(self.plans[0])
        document = reverse("depot:work_order", args=[order.pk])
        self.assertContains(self.client.get(reverse("depot:history")), document)
        tab = reverse("depot:equipment_maintenance", args=[self.plans[0].equipment_id])
        self.assertContains(self.client.get(tab), document)

    def test_history_and_the_tab_take_the_same_queries_for_more_rows(self):
        def queries(url):
            with CaptureQueriesContext(connection) as captured:
                self.client.get(url)
            return len(captured)

        history = reverse("depot:history")
        tab = reverse("depot:equipment_maintenance", args=[self.plans[0].equipment_id])
        self.complete(self.plans[0])
        self.client.get(history)
        self.client.get(tab)
        before = queries(history), queries(tab)
        self.complete(self.plans[0])
        self.complete(self.plans[1])
        self.assertEqual((queries(history), queries(tab)), before)

    def start_both(self):
        return self.client.post(
            reverse("depot:maintenance_select"),
            {
                "plan": [plan.pk for plan in self.plans],
                "pieces": [plan.equipment_id for plan in self.plans],
                "confirm": "true",
            },
        )

    def finish(self, order):
        work = reverse("depot:maintenance_control", args=[order.pk])
        self.client.post(work, {"ok": [order.equipment_id]})
        return self.client.post(reverse("depot:maintenance_control_summary", args=[order.pk]))

    def test_ticked_work_orders_are_done_one_after_another_then_summed_up(self):
        first, second = (self.open_order(plan) for plan in self.plans)
        self.start_both()
        self.assertRedirects(
            self.finish(first), reverse("depot:maintenance_control", args=[second.pk])
        )
        done = reverse("depot:maintenance_done")
        self.assertRedirects(self.finish(second), done)
        summary = self.client.get(done)
        self.assertContains(summary, "Tablets")
        self.assertContains(summary, "GPS")

    def test_a_work_order_left_mid_set_is_not_in_the_summary(self):
        first, second = (self.open_order(plan) for plan in self.plans)
        self.start_both()
        self.client.post(reverse("depot:maintenance_control", args=[first.pk]), {"remove": "1"})
        self.assertRedirects(self.finish(second), reverse("depot:maintenance_done"))
        summary = self.client.get(reverse("depot:maintenance_done"))
        self.assertNotContains(summary, "Tablets")
        self.assertContains(summary, "GPS")

    def test_a_single_work_order_returns_to_the_list(self):
        order = self.open_order(self.plans[0])
        self.start(self.plans[0])
        self.assertRedirects(self.finish(order), reverse("depot:schedule"))

    def test_the_work_order_card_has_one_pill(self):
        order = self.open_order(self.plans[0])
        page = self.client.get(reverse("depot:work_order", args=[order.pk]))
        self.assertContains(page, "rounded-pill", 1)
