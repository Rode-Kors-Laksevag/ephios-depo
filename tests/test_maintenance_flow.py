from datetime import date, timedelta
from unittest import mock

from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from guardian.shortcuts import assign_perm

from ephios.core.models import UserProfile
from ephios_depot.models import DepotItem, DepotRecord
from ephios_deviations.models import Deviation, DeviationType
from ephios_depot.models import Equipment, EquipmentContent, EquipmentLocation
from tests.conftest import MAINTENANCE, scheduled, set_schedule, url_pk, weekly

FLOWS = {
    "control": "depot:control",
    "check_in": "depot:checkin_control",
    "maintenance": "depot:maintenance_control",
}


class MaintenanceFlowTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.user = UserProfile.objects.create(
            email="maintain@example.test", display_name="Ingrid", is_superuser=True
        )
        self.client.force_login(self.user)
        self.shelf_a = EquipmentLocation.objects.create(name="A-1")
        self.shelf_b = EquipmentLocation.objects.create(name="B-2")
        late = self.today - timedelta(days=3)
        self.radio = self.piece("Radio", self.shelf_a, due=late)
        self.bag = self.piece("Bag", self.shelf_a, due=self.today)
        self.tent = self.piece("Tent", self.shelf_b, due=self.today + timedelta(days=5))
        self.jacket = set_schedule(
            Equipment.objects.create(title="Jacket", location=self.shelf_b), next_due=late
        )

    def piece(self, title, shelf, due):
        return set_schedule(
            Equipment.objects.create(title=title, location=shelf),
            enabled=True,
            next_due=due,
            **weekly(due),
        )

    def select(self, *pieces, ticked=None):
        data = {
            "piece": [piece.pk for piece in pieces],
            "confirm": "true",
            "pieces": [piece.pk for piece in ticked or pieces],
        }
        return self.client.post(reverse("depot:maintenance_select"), data)

    def open_run(self, flow="maintenance", piece=None):
        runs = DepotRecord.objects.filter(user=self.user, flow=flow, completed_at__isnull=True)
        return runs.get(items__equipment=piece) if piece else runs.get()

    def start_check_in(self):
        run = DepotRecord.objects.create(user=self.user, flow="check_in")
        DepotItem.objects.create(record=run, equipment=self.radio)
        return run

    def ok(self, run, *pieces):
        run.refresh_from_db()
        ticked = [int(pk) for pk in run.results]
        self.client.post(
            reverse("depot:maintenance_control", args=[url_pk(run)]),
            {"ok": [*ticked, *(piece.pk for piece in pieces)]},
        )

    def test_a_maintenance_sets_the_next_date_chosen_on_its_page(self):
        self.select(self.radio, self.bag)
        run = self.open_run(piece=self.radio)
        page = self.client.get(reverse("depot:maintenance_control", args=[url_pk(run)]))
        suggested = self.today + timedelta(days=4)
        self.assertContains(page, f'name="next-{self.radio.pk}" value="{suggested:%Y-%m-%d}"')
        march = date(self.today.year + 1, 3, 15)
        self.client.post(
            reverse("depot:maintenance_control", args=[url_pk(run)]),
            {"ok": [self.radio.pk], f"next-{self.radio.pk}": march.isoformat()},
        )
        self.client.post(reverse("depot:maintenance_control_summary", args=[url_pk(run)]))
        run = self.open_run(piece=self.bag)
        self.ok(run, self.bag)
        self.client.post(reverse("depot:maintenance_control_summary", args=[url_pk(run)]))
        self.radio.refresh_from_db()
        self.bag.refresh_from_db()
        self.assertEqual(scheduled(self.radio).next_due, march)
        self.assertEqual(scheduled(self.bag).next_due, self.today + timedelta(days=7))

    def test_a_next_date_left_as_suggested_is_not_stored_on_the_run(self):
        self.select(self.radio)
        run = self.open_run()
        page = reverse("depot:maintenance_control", args=[url_pk(run)])
        suggested = self.today + timedelta(days=4)
        self.client.post(page, {f"next-{self.radio.pk}": suggested.isoformat()})
        run.refresh_from_db()
        self.assertEqual(run.next_dates, {})
        march = date(self.today.year + 1, 3, 15)
        self.client.post(page, {f"next-{self.radio.pk}": march.isoformat()})
        run.refresh_from_db()
        self.assertEqual(run.next_dates, {str(self.radio.pk): march.isoformat()})

    def test_a_maintenance_card_lists_no_contents_and_keeps_a_comment(self):
        EquipmentContent.objects.create(piece=self.radio, item="Battery", amount=2)
        self.select(self.radio)
        run = self.open_run()
        page = reverse("depot:maintenance_control", args=[url_pk(run)])
        self.assertNotContains(self.client.get(page), "Battery")
        self.client.post(page, {"ok": [self.radio.pk], f"note-{self.radio.pk}": " Loose antenna "})
        self.assertContains(self.client.get(page), ">Loose antenna</textarea>")
        self.client.post(reverse("depot:maintenance_control_summary", args=[url_pk(run)]))
        detail = reverse("depot:history_detail", args=[url_pk(run)])
        self.assertContains(self.client.get(detail), "Loose antenna")

    def test_a_depot_control_never_moves_a_maintenance_date(self):
        self.client.post(
            reverse("depot:control_start"),
            {"confirm": "true", "pieces": [self.radio.pk, self.bag.pk]},
        )
        run = self.open_run("control")
        page = self.client.get(reverse("depot:control", args=[url_pk(run)]))
        self.assertNotContains(page, f'name="next-{self.radio.pk}"')
        self.client.post(
            reverse("depot:control", args=[url_pk(run)]), {"ok": [self.radio.pk, self.bag.pk]}
        )
        self.client.post(reverse("depot:control_summary", args=[url_pk(run)]))
        run.refresh_from_db()
        self.assertIsNotNone(run.completed_at)
        for piece, due in ((self.radio, self.today - timedelta(days=3)), (self.bag, self.today)):
            piece.refresh_from_db()
            self.assertEqual(scheduled(piece).next_due, due)

    def test_maintaining_selected_pieces_runs_from_the_schedule_to_the_history(self):
        schedule = self.client.get(reverse("depot:schedule"))
        for piece in (self.radio, self.bag, self.tent):
            self.assertContains(schedule, f'name="plan" value="{scheduled(piece).pk}"')
        self.assertNotContains(schedule, self.jacket.title)
        start = self.client.post(
            reverse("depot:maintenance_select"), {"piece": [self.radio.pk, self.tent.pk]}
        )
        self.assertContains(start, "Select all")
        self.assertEqual(start.context["equipment"], [self.radio, self.tent])
        self.assertCountEqual(
            start.context["form"]["pieces"].value(), [str(self.radio.pk), str(self.tent.pk)]
        )
        everything = self.client.post(
            reverse("depot:maintenance_select"),
            {
                "piece": [self.radio.pk, self.tent.pk],
                "pieces": [self.radio.pk],
                "all": "1",
            },
        )
        self.assertEqual(everything.context["equipment"], [self.radio, self.tent])
        self.assertEqual(everything.context["piece_ids"], [self.radio.pk, self.tent.pk])
        self.assertCountEqual(
            everything.context["form"]["pieces"].value(), [str(self.radio.pk), str(self.tent.pk)]
        )
        self.assertFalse(DepotRecord.objects.exists())
        response = self.select(self.radio, self.tent, ticked=[self.radio])
        run = self.open_run()
        self.assertRedirects(response, reverse("depot:maintenance_control", args=[url_pk(run)]))
        self.assertEqual(list(run.equipment.all()), [self.radio])
        page = self.client.get(response["Location"])
        self.assertContains(page, "Radio")
        self.assertNotContains(page, "Tent")
        summary = reverse("depot:maintenance_control_summary", args=[url_pk(run)])
        self.assertRedirects(
            self.client.get(summary), reverse("depot:maintenance_control", args=[url_pk(run)])
        )
        self.client.post(
            reverse("depot:maintenance_control", args=[url_pk(run)]),
            {"ok": [self.radio.pk]},
        )
        self.assertEqual(self.client.get(summary).status_code, 200)
        done = self.client.post(summary, follow=True)
        self.assertRedirects(done, reverse("depot:schedule"))
        self.assertNotContains(done, "alert-success")
        self.radio.refresh_from_db()
        self.assertEqual(scheduled(self.radio).next_due, self.today + timedelta(days=4))
        self.tent.refresh_from_db()
        self.assertEqual(scheduled(self.tent).next_due, self.today + timedelta(days=5))
        self.assertContains(
            done, date_format(self.today + timedelta(days=4), "SHORT_DATE_FORMAT")
        )
        run.refresh_from_db()
        self.assertEqual(run.flow, "maintenance")
        self.assertIsNotNone(run.completed_at)
        history = self.client.get(reverse("depot:history"))
        self.assertEqual(
            [(row.flow, row.get_flow_display()) for row in history.context["records"]],
            [("maintenance", "Maintenance")],
        )
        self.assertContains(history, '<h5 class="mb-0 text-break">Maintenance</h5>', html=True)
        self.assertEqual(
            self.client.get(reverse("depot:history_detail", args=[url_pk(run)])).status_code,
            200,
        )

    def test_every_ticked_piece_is_maintained_and_pushed_a_repeat_on(self):
        """Each moves to its next weekly day after today, and after the day it was due."""
        self.select(self.radio, self.bag, self.tent)
        for piece in (self.radio, self.bag, self.tent):
            run = self.open_run(piece=piece)
            self.assertEqual(list(run.equipment.all()), [piece])
            self.ok(run, piece)
            self.client.post(reverse("depot:maintenance_control_summary", args=[url_pk(run)]))
        for piece, days in ((self.radio, 4), (self.bag, 7), (self.tent, 12)):
            piece.refresh_from_db()
            self.assertEqual(scheduled(piece).next_due, self.today + timedelta(days=days))
        self.jacket.refresh_from_db()
        self.assertEqual(scheduled(self.jacket).next_due, self.today - timedelta(days=3))

    def test_the_start_ticks_the_due_pieces_and_starts_only_the_ticked_ones(self):
        start = self.client.get(reverse("depot:maintenance_select"))
        self.assertCountEqual(
            start.context["form"]["pieces"].value(), [str(self.radio.pk), str(self.bag.pk)]
        )
        self.client.post(
            reverse("depot:maintenance_select"), {"confirm": "true", "pieces": [self.radio.pk]}
        )
        self.assertEqual(list(self.open_run().equipment.all()), [self.radio])

    def test_an_unscheduled_piece_is_never_maintenance(self):
        set_schedule(self.jacket, next_due=None)
        start = reverse("depot:maintenance_select")
        self.client.post(start, {"confirm": "true", "pieces": [self.tent.pk, self.jacket.pk]})
        run = self.open_run()
        self.assertCountEqual(run.equipment.all(), [self.tent])
        self.ok(run, self.tent)
        self.client.post(reverse("depot:maintenance_control_summary", args=[url_pk(run)]))
        self.jacket.refresh_from_db()
        self.assertIsNone(scheduled(self.jacket).next_due)

    def test_a_deviation_on_a_maintenance_is_reported_on_its_own_pages_and_completes_it(self):
        self.select(self.radio)
        run = self.open_run()
        url = reverse("depot:maintenance_control_deviation", args=[url_pk(run), self.radio.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        response = self.client.post(
            url,
            {
                "title": "Dead battery",
                "description": "Does not charge.",
                "type": DeviationType.objects.get(title="Equipment and materials").pk,
                "priority": Deviation.Priorities.HIGH,
            },
        )
        self.assertRedirects(response, reverse("depot:maintenance_control", args=[url_pk(run)]))
        self.assertEqual(list(run.linked_deviations()), [Deviation.objects.get()])
        summary = reverse("depot:maintenance_control_summary", args=[url_pk(run)])
        self.assertContains(self.client.get(summary), "mannequin-danger")
        self.assertRedirects(self.client.post(summary), reverse("depot:schedule"))

    def test_an_order_from_a_maintenance_stays_on_its_own_pages(self):
        self.select(self.radio)
        run = self.open_run()
        order = reverse("depot:maintenance_control_order", args=[url_pk(run), self.radio.pk])
        control = reverse("depot:maintenance_control", args=[url_pk(run)])
        self.assertRedirects(self.client.post(order, {"reason": "2 batteries"}), control)
        self.assertNotContains(self.client.get(control), "2 batteries")
        self.assertContains(self.client.get(order), 'href="?remove=1"')

    def test_starting_a_work_order_in_progress_again_goes_back_to_its_page(self):
        self.select(self.radio)
        run = self.open_run()
        target = reverse("depot:maintenance_control", args=[url_pk(run)])
        for query in ({}, {"piece": [self.tent.pk]}, {"all": 1}):
            self.assertEqual(
                self.client.post(reverse("depot:maintenance_select"), query).status_code, 200
            )
        self.assertRedirects(self.select(self.radio), target)
        self.assertEqual(DepotRecord.objects.count(), 1)

    def test_several_work_orders_are_in_progress_at_once(self):
        self.select(self.radio)
        self.select(self.tent)
        for piece in (self.radio, self.tent):
            page = reverse("depot:maintenance_control", args=[url_pk(self.open_run(piece=piece))])
            self.assertContains(self.client.get(page), piece.title)
        self.assertEqual(DepotRecord.objects.count(), 2)

    def test_the_maintenance_pages_keep_compatible_routes_but_use_maintenance_labels(self):
        self.assertRegex(
            self.client.get(reverse("depot:control_start")).content.decode(), r"Depot Control\s*</h1>"
        )
        start = self.client.post(reverse("depot:maintenance_select"), {"piece": self.radio.pk})
        self.select(self.radio)
        run = self.open_run()
        pages = [
            start,
            *(
                self.client.get(reverse(f"depot:{name}", args=[url_pk(run)]))
                for name in ("maintenance_control", "maintenance_control_summary")
            ),
        ]
        self.assertEqual([page.status_code for page in pages], [200, 200, 302])
        for page in pages[:2]:
            self.assertRegex(page.content.decode(), r"Maintenance\s*</h1>")
            self.assertContains(page, "<title>Maintenance")
            self.assertNotRegex(page.content.decode(), r"Depot Control\s*</h1>")

    def test_a_control_a_check_in_and_a_maintenance_can_all_be_open_at_once(self):
        self.client.post(
            reverse("depot:control_start"),
            {"confirm": "true", "pieces": [self.radio.pk, self.bag.pk]},
        )
        self.start_check_in()
        self.select(self.radio)
        runs = {flow: self.open_run(flow) for flow in FLOWS}
        self.assertEqual(len({run.pk for run in runs.values()}), 3)
        self.assertRedirects(
            self.client.get(reverse("depot:control_start")),
            reverse("depot:control", args=[runs["control"].pk]),
        )
        self.assertEqual(self.client.get(reverse("depot:maintenance_select")).status_code, 200)
        self.assertRedirects(
            self.client.post(reverse("depot:checkin"), {"checkout": 0, "piece": self.radio.pk}),
            reverse("depot:checkin_control", args=[runs["check_in"].pk]),
        )
        overview = self.client.get(reverse("depot:overview"))
        self.assertContains(overview, f'href="{reverse("depot:control_start")}"')
        self.assertNotContains(
            overview, reverse("depot:maintenance_control", args=[url_pk(runs["maintenance"])])
        )
        self.ok(runs["maintenance"], self.radio)
        self.client.post(
            reverse("depot:maintenance_control_summary", args=[url_pk(runs["maintenance"])])
        )
        self.assertEqual(self.open_run("control"), runs["control"])
        self.assertEqual(self.open_run("check_in"), runs["check_in"])

    def test_each_flows_pages_are_not_found_for_the_other_flows_runs(self):
        self.client.post(
            reverse("depot:control_start"),
            {"confirm": "true", "pieces": [self.radio.pk, self.bag.pk]},
        )
        self.start_check_in()
        self.select(self.radio)
        runs = {flow: self.open_run(flow) for flow in FLOWS}
        for flow, run in runs.items():
            for other, name in FLOWS.items():
                if (flow == "maintenance") != (other == "maintenance"):
                    continue  # a maintenance page's number is its WO, not a run
                with self.subTest(run=flow, pages=other):
                    own = flow == other
                    pages = {"": 200, "_summary": 302}
                    for suffix, status in pages.items():
                        self.assertEqual(
                            self.client.get(reverse(name + suffix, args=[url_pk(run)])).status_code,
                            status if own else 404,
                            suffix,
                        )
                    self.assertEqual(
                        self.client.post(reverse(name, args=[url_pk(run)])).status_code == 404,
                        not own,
                    )
                    for suffix in ("_order", "_deviation"):
                        url = reverse(name + suffix, args=[url_pk(run), self.radio.pk])
                        self.assertEqual(
                            self.client.post(url).status_code in (200, 302), own, suffix
                        )
                        self.assertEqual(self.client.post(url).status_code == 404, not own, suffix)
                    self.assertEqual(
                        self.client.post(reverse(name + "_summary", args=[url_pk(run)])).status_code
                        == 404,
                        not own,
                    )
        for run in runs.values():
            run.refresh_from_db()
            self.assertIsNone(run.completed_at)


class ScheduleReachTests(TestCase):
    """What the schedule offers a person who may see equipment, by whether they may change it."""

    def setUp(self):
        shelf = EquipmentLocation.objects.create(name="A-1")
        self.mine = set_schedule(
            Equipment.objects.create(title="Mine", location=shelf), enabled=True
        )
        self.theirs = set_schedule(
            Equipment.objects.create(title="Theirs", location=shelf), enabled=True
        )
        self.free = Equipment.objects.create(title="Free", location=shelf)
        self.locked_free = Equipment.objects.create(title="Locked free", location=shelf)
        self.user = UserProfile.objects.create(email="scoped@example.test")
        assign_perm("depot.manage_equipment", self.user)
        assign_perm("depot.view_equipment", self.user)
        assign_perm("depot.change_equipment", self.user)
        self.client.force_login(self.user)

    def test_a_person_who_may_change_nothing_is_not_told_everything_is_in_depot_control(self):
        nobody = UserProfile.objects.create(email="reader@example.test")
        assign_perm("depot.manage_equipment", nobody)
        assign_perm("depot.view_equipment", nobody)
        self.client.force_login(nobody)
        schedule = self.client.get(reverse("depot:schedule"))
        self.assertContains(schedule, "Theirs")
        self.assertNotContains(schedule, reverse("depot:maintenance_add"))
        self.assertNotContains(schedule, "maintenance_remove")
        response = self.client.get(reverse("depot:maintenance_add"), follow=True)
        self.assertNotContains(response, "already in Depot Control", status_code=403)
        added = self.client.post(
            reverse("depot:maintenance_add"), {"equipment": self.free.pk, **MAINTENANCE}
        )
        self.assertEqual(added.status_code, 403)

    def test_a_scheduled_piece_takes_another_maintenance(self):
        for piece in Equipment.objects.all():
            set_schedule(piece, enabled=True)
        add = reverse("depot:maintenance_add")
        self.assertIn(self.mine, self.client.get(add).context["form"].fields["equipment"].queryset)
        data = {"equipment": self.mine.pk, **MAINTENANCE, "maintenance_title": "Ad-blue"}
        self.assertEqual(self.client.post(add, data).status_code, 302)
        self.assertEqual(self.mine.maintenance_plans.filter(enabled=True).count(), 2)
        self.assertContains(self.client.get(reverse("depot:schedule")), "Ad-blue")


class StartPagesShowDatesOnlyForScheduledPiecesTests(TestCase):
    def setUp(self):
        self.user = UserProfile.objects.create(email="dates@example.test", is_superuser=True)
        self.client.force_login(self.user)
        shelf = EquipmentLocation.objects.create(name="A-1")
        stale = timezone.localdate() - timedelta(days=9)
        self.removed = set_schedule(
            Equipment.objects.create(title="Removed", location=shelf), next_due=stale
        )
        self.scheduled = set_schedule(
            Equipment.objects.create(title="Scheduled", location=shelf),
            enabled=True,
            next_due=stale,
        )

    def test_only_the_maintenance_start_shows_due_dates_and_only_for_scheduled_pieces(self):
        control = self.client.post(reverse("depot:control_start"), {"all": 1})
        self.assertContains(control, "Removed")
        self.assertNotContains(control, "overdue")
        page = self.client.post(reverse("depot:maintenance_select"), {"all": 1})
        self.assertContains(page, "9 days overdue", count=1)
        self.assertContains(page, '<label class="stretched-link" for="pick-')
        rows = page.content.decode().split('id="piece-')
        self.assertTrue(any("Scheduled" in row and "9 days overdue" in row for row in rows))
        self.assertFalse(
            any("Removed" in row and ("overdue" in row or "Due today" in row) for row in rows)
        )


class AddEquipmentLocksOnlyInsideTheTransactionTests(TransactionTestCase):
    """Postgres refuses a locking query outside a transaction; SQLite is made to say the same."""

    def setUp(self):
        self.user = UserProfile.objects.create(email="locks@example.test", is_superuser=True)
        self.client.force_login(self.user)
        self.piece = Equipment.objects.create(
            title="Radio", location=EquipmentLocation.objects.create(name="A-1")
        )
        self.taken = set_schedule(
            Equipment.objects.create(title="Taken", location=self.piece.location),
            enabled=True,
        )

    def post(self, **changes):
        data = {"equipment": self.piece.pk, **MAINTENANCE} | changes
        with (
            mock.patch.object(connection.features, "has_select_for_update", True),
            mock.patch.object(connection.ops, "for_update_sql", return_value=""),
        ):
            response = self.client.post(reverse("depot:maintenance_add"), data)
            if hasattr(response, "render") and not response.is_rendered:
                response.render()
        return response

    def test_an_invalid_add_is_drawn_again_instead_of_failing(self):
        for changes in (
            {"end_time": "07:00"},
            {"start_date": "2026-02-31"},
        ):
            with self.subTest(changes=changes):
                self.assertEqual(self.post(**changes).status_code, 200)
        self.piece.refresh_from_db()
        self.assertFalse(scheduled(self.piece).enabled)

    def test_a_valid_add_still_saves(self):
        self.assertEqual(self.post().status_code, 302)
        self.piece.refresh_from_db()
        self.assertTrue(scheduled(self.piece).enabled)
