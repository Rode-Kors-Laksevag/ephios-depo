from datetime import timedelta

from django.contrib.auth.models import Group
from django.db import IntegrityError, connection, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from guardian.shortcuts import assign_perm, remove_perm

from ephios.core.models import Notification, UserProfile
from ephios.modellogging.models import LogEntry
from ephios_depot.models import DepotRecord, MaintenancePlan, WorkOrder, vehicle_plans_q
from ephios_depot.notifications import MaintenanceDueNotification
from ephios_depot.signals import notify_due_maintenance
from ephios_deviations.models import Deviation, DeviationType
from ephios_depot.models import Equipment, EquipmentLocation
from ephios_vehicles.forms import VehicleForm
from ephios_vehicles.models import Booking, BookingType, Vehicle
from tests.conftest import enable_plugins
from tests.conftest import MAINTENANCE, weekly
from tests.conftest import VehicleTestCase


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
class VehicleMaintenanceTests(VehicleTestCase):
    """The depot keeps a vehicle's maintenance on the vehicle itself, with no equipment between."""

    def setUp(self):
        enable_plugins(self)
        # Whoever maintains in the depot and may change vehicles; equipment is not theirs to change.
        for permission in ("depot.manage_equipment", "depot.view_equipment"):
            assign_perm(permission, self.booker)
        self.client.force_login(self.booker)
        self.due = timezone.localdate() + timedelta(days=3)
        self.plan = MaintenancePlan.objects.create(
            target=self.car,
            enabled=True,
            next_due=self.due,
            maintenance_title="Oil change",
            maintenance_description="Change the oil and the filter.",
            **weekly(self.due),
        )
        self.open = WorkOrder.objects.get(plan=self.plan, record=None)
        self.kind = BookingType.objects.inspection_booking_type()
        now = timezone.now()
        for title, start, is_inspection in (("Past service", -20, True), ("Coming service", 10, False)):
            Booking.objects.create(
                title=title,
                type=self.kind,
                vehicle=self.car,
                booked_by=self.booker,
                is_vehicle_inspection=is_inspection,
                blocks_capacity=not is_inspection,
                starts_at=now + timedelta(days=start),
                ends_at=now + timedelta(days=start, hours=2),
            )
        self.booked = timezone.localdate(now + timedelta(days=10))
        self.page = reverse("vehicles:vehicle_detail", args=[self.car.pk])
        self.edit = reverse("vehicles:vehicle_edit", args=[self.car.pk])
        self.as_booking = f"?vehicle={self.car.pk}&amp;type={self.kind.pk}"
        self.select = reverse("depot:maintenance_select")
        self.run_page = reverse("depot:maintenance_control", args=[self.open.pk])
        self.work_order = reverse("depot:work_order", args=[self.open.pk])

    def add_url(self, vehicle):
        return f"{reverse('depot:maintenance_add')}?vehicle={vehicle.pk}"

    def card(self, page, heading):
        """What the card of that heading holds on the page."""
        return page.content.decode().split(f'aria-label="{heading}"')[1].split("</section>")[0]

    def done(self, title="Brake check"):
        """A work order of the car that a maintenance has passed."""
        run = DepotRecord.objects.create(
            flow=DepotRecord.Flow.MAINTENANCE,
            user=self.booker,
            vehicle=self.car,
            completed_at=timezone.now(),
        )
        return WorkOrder.objects.create(vehicle=self.car, plan=self.plan, title=title, record=run)

    def start(self, *orders):
        return self.client.post(
            self.select,
            {
                "plan": [order.plan_id for order in orders],
                "vehicles": [order.vehicle_id for order in orders],
                "confirm": "true",
            },
        )

    def test_maintenance_is_added_to_a_vehicle_from_its_own_page(self):
        page = self.client.get(reverse("vehicles:vehicle_detail", args=[self.boat.pk]))
        self.assertContains(page, self.add_url(self.boat))
        # The menu adds it in the depot, not as a booking of the maintenance kind.
        self.assertNotContains(page, f"?vehicle={self.boat.pk}&amp;type={self.kind.pk}")
        form_page = self.client.get(self.add_url(self.boat))
        self.assertContains(form_page, 'value="Boat 66" disabled')
        self.assertNotIn("equipment", form_page.context["form"].fields)
        saved = self.client.post(self.add_url(self.boat), MAINTENANCE)
        self.assertRedirects(saved, self.boat.get_absolute_url())
        plan = MaintenancePlan.objects.get(vehicle_plans_q([self.boat]))
        self.assertEqual(
            (plan.equipment, plan.enabled, plan.maintenance_title),
            (None, True, "Service equipment"),
        )
        order = WorkOrder.objects.get(plan=plan)
        self.assertEqual(
            (order.vehicle, order.equipment, order.record, str(order.due)),
            (self.boat, None, None, "2026-10-01"),
        )
        # The vehicle's edit history tells of it, as a piece's history tells of its own.
        (entry,) = LogEntry.objects.filter(
            content_object_id=plan.pk, content_type__model="maintenanceplan"
        )
        self.assertEqual(entry.attached_to_object, self.boat)

    def test_adding_to_a_vehicle_asks_for_the_right_to_change_vehicles_not_equipment(self):
        # Equipment is added to maintenance by whoever may change equipment.
        self.assertEqual(self.client.get(reverse("depot:maintenance_add")).status_code, 403)
        self.assertEqual(self.client.get(self.add_url(self.boat)).status_code, 200)
        for unknown in ("0", "x"):
            url = f"{reverse('depot:maintenance_add')}?vehicle={unknown}"
            self.assertEqual(self.client.get(url).status_code, 404)
        for permission in (
            "depot.manage_equipment",
            "depot.view_equipment",
            "depot.change_equipment",
        ):
            assign_perm(permission, self.viewer)
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(self.add_url(self.boat)).status_code, 403)
        self.assertEqual(self.client.post(self.add_url(self.boat), MAINTENANCE).status_code, 403)
        self.assertFalse(MaintenancePlan.objects.filter(vehicle_plans_q([self.boat])).exists())
        # Nor may they change or remove what a vehicle has.
        for name in ("depot:maintenance_settings", "depot:maintenance_remove"):
            self.assertEqual(self.client.get(reverse(name, args=[self.plan.pk])).status_code, 404)

    def test_the_depot_lists_the_vehicle_s_maintenance_and_it_is_done_there(self):
        schedule = reverse("depot:schedule")
        listed = self.client.get(schedule)
        self.assertContains(listed, "Vehicle 51")
        self.assertContains(listed, "Oil change")
        self.assertContains(listed, self.work_order)
        self.assertContains(self.client.get(schedule, {"query": "cle 51"}), self.work_order)
        self.assertNotContains(self.client.get(schedule, {"query": "no such"}), self.work_order)
        order_page = self.client.get(self.work_order)
        self.assertContains(order_page, "Vehicle 51")
        self.assertContains(order_page, "Change the oil and the filter.")
        self.assertContains(order_page, f'href="{self.car.get_absolute_url()}"')
        self.assertContains(order_page, "fa-car-side")
        self.assertContains(order_page, f'name="vehicles" value="{self.car.pk}"')
        self.assertRedirects(self.start(self.open), self.run_page)
        run = DepotRecord.objects.get(work_orders=self.open)
        self.assertEqual((run.vehicle, run.items.count()), (self.car, 0))
        run_page = self.client.get(self.run_page)
        self.assertContains(run_page, "Vehicle 51")
        self.assertContains(run_page, "Vehicle OK")
        self.assertNotContains(run_page, "Equipment OK")
        self.assertNotContains(run_page, "Reorder items")
        # Nothing is reordered for a vehicle.
        order_form = reverse("depot:maintenance_control_order", args=[self.open.pk, self.car.pk])
        self.assertEqual(self.client.get(order_form).status_code, 404)
        self.client.post(order_form, {"reason": "Oil"})
        self.assertEqual(DepotRecord.objects.get(pk=run.pk).order_items, [])
        # Unanswered, it is not complete.
        self.client.post(self.run_page, {"next": "complete"})
        self.assertIsNone(DepotRecord.objects.get(pk=run.pk).completed_at)
        completed = self.client.post(
            self.run_page,
            {"ok": self.car.pk, f"note-{self.car.pk}": "New filter fitted", "next": "complete"},
        )
        self.assertRedirects(completed, schedule)
        run.refresh_from_db()
        result = run.results[str(self.car.pk)]
        self.assertIsNotNone(run.completed_at)
        self.assertEqual(
            (result["title"], result["location"], result["ok"], result["contents"]),
            ("Vehicle 51", "", True, []),
        )
        self.assertEqual(result["maintenance"]["maintenance_title"], "Oil change")
        self.open.refresh_from_db()
        self.plan.refresh_from_db()
        self.assertEqual(self.open.record, run)
        # The plan is due a week on, with its next work order open on the vehicle.
        self.assertEqual(self.plan.next_due, self.due + timedelta(days=7))
        following = WorkOrder.objects.get(plan=self.plan, record=None)
        self.assertEqual((following.vehicle, following.due), (self.car, self.plan.next_due))
        # It reads in the depot's history and on its work order as any maintenance does.
        self.assertContains(self.client.get(reverse("depot:history")), self.work_order)
        for url in (reverse("depot:history_detail", args=[run.pk]), self.work_order):
            page = self.client.get(url)
            self.assertContains(page, "Vehicle 51")
            self.assertContains(page, "New filter fitted")
            self.assertContains(page, "fa-car-side")

    def test_a_next_date_chosen_in_the_maintenance_is_when_the_vehicle_is_due_again(self):
        self.start(self.open)
        chosen = self.due + timedelta(days=30)
        self.client.post(
            self.run_page,
            {"ok": self.car.pk, f"next-{self.car.pk}": chosen.isoformat(), "next": "complete"},
        )
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.next_due, chosen)

    def test_vehicles_and_equipment_ticked_together_are_each_maintained(self):
        assign_perm("depot.change_equipment", self.booker)
        piece = Equipment.objects.create(
            title="Radio", location=EquipmentLocation.objects.create(name="A-1")
        )
        boat_plan = MaintenancePlan.objects.create(
            target=self.boat, enabled=True, next_due=self.due, **weekly(self.due)
        )
        piece_plan = MaintenancePlan.objects.create(
            equipment=piece, enabled=True, next_due=self.due, **weekly(self.due)
        )
        plans = [self.plan.pk, boat_plan.pk, piece_plan.pk]
        picking = self.client.post(self.select, {"plan": plans})
        self.assertContains(picking, 'name="vehicles"', count=2)
        self.assertContains(picking, 'name="pieces"', count=1)
        self.assertEqual(
            {name: len(picking.context["form"][name].value()) for name in ("pieces", "vehicles")},
            {"pieces": 1, "vehicles": 2},
        )
        # Nothing ticked offers every vehicle and piece that has maintenance.
        everything = self.client.get(self.select)
        self.assertContains(everything, 'name="vehicles"', count=2)
        self.assertContains(everything, 'name="pieces"', count=1)
        # A vehicle's plan ticked alone offers that vehicle and no piece.
        alone = self.client.post(self.select, {"plan": [boat_plan.pk]})
        self.assertContains(alone, 'name="vehicles"', count=1)
        self.assertNotContains(alone, 'name="pieces"')
        self.assertContains(alone, "Boat 66")
        # A vehicle that was not ticked is not offered, so it cannot be slipped in.
        only_car = self.client.post(
            self.select,
            {"plan": [self.plan.pk], "vehicles": [self.car.pk, self.boat.pk], "confirm": "true"},
        )
        self.assertRedirects(only_car, self.run_page)
        self.assertFalse(DepotRecord.objects.filter(vehicle_id=self.boat.pk).exists())
        DepotRecord.objects.all().delete()
        started = self.client.post(
            self.select,
            {
                "plan": plans,
                "vehicles": [self.car.pk, self.boat.pk],
                "pieces": [piece.pk],
                "confirm": "true",
            },
        )
        self.assertRedirects(started, self.run_page)
        # Each has its own open run; a vehicle's run holds no piece and still stands.
        runs = DepotRecord.objects.filter(flow=DepotRecord.Flow.MAINTENANCE, completed_at=None)
        self.assertEqual(runs.count(), 3)
        self.assertEqual(
            set(runs.values_list("vehicle_id", flat=True)), {self.car.pk, self.boat.pk, None}
        )
        # They are worked one after another.
        boat_order = WorkOrder.objects.get(plan=boat_plan)
        following = self.client.post(self.run_page, {"ok": self.car.pk, "next": "complete"})
        self.assertRedirects(following, reverse("depot:maintenance_control", args=[boat_order.pk]))

    def test_a_maintenance_needs_a_vehicle_or_a_piece_ticked(self):
        response = self.client.post(self.select, {"plan": [self.plan.pk], "confirm": "true"})
        self.assertContains(response, "Check the form and try again.")
        self.assertFalse(DepotRecord.objects.exists())

    def test_a_deviation_reported_in_the_maintenance_is_on_the_vehicle(self):
        self.start(self.open)
        report = reverse("depot:maintenance_control_deviation", args=[self.open.pk, self.car.pk])
        form = self.client.get(report).context["form"]
        self.assertNotIn("equipment", form.fields)
        self.assertNotIn("packing_plan", form.fields)
        self.assertTrue(form.fields["vehicle"].disabled)
        other = reverse("depot:maintenance_control_deviation", args=[self.open.pk, self.boat.pk])
        self.assertRedirects(self.client.get(other), self.work_order)
        reported = self.client.post(
            report,
            {
                "title": "Worn brake pads",
                "description": "The front pads are worn down.",
                "type": DeviationType.objects.first().pk,
                "priority": Deviation.Priorities.HIGH,
                "vehicle": self.boat.pk,
            },
        )
        self.assertRedirects(reported, self.run_page)
        deviation = Deviation.objects.get()
        self.assertEqual(
            (deviation.subject, deviation.status),
            (self.car, Deviation.Statuses.DRAFT),
        )
        # Reported without being ticked OK, the job is not passed: it stays due on a new work order.
        summary = reverse("depot:maintenance_control_summary", args=[self.open.pk])
        self.assertRedirects(self.client.post(self.run_page, {"next": "complete"}), summary)
        self.assertContains(self.client.get(summary), "Vehicle 51")
        self.client.post(summary)
        deviation.refresh_from_db()
        self.plan.refresh_from_db()
        self.assertEqual(deviation.status, Deviation.Statuses.REPORTED)
        self.assertEqual(self.plan.next_due, self.due)
        self.assertTrue(WorkOrder.objects.filter(plan=self.plan, record=None).exists())
        assign_perm("deviations.view_deviation", self.booker)
        # It shows on the vehicle and on the closed work order, and opens like any deviation.
        self.assertContains(self.client.get(self.page), "Worn brake pads")
        self.assertContains(self.client.get(deviation.get_absolute_url()), "Worn brake pads")
        self.assertContains(self.client.get(self.work_order), deviation.get_absolute_url())
        self.assertContains(self.client.get(reverse("depot:schedule")), "depot-mark-deviation")
        # The history marks the work order by it, also once someone has named a piece on it.
        deviation.subject = Equipment.objects.create(title="Jack")
        deviation.save(update_fields=["subject_content_type", "subject_object_id"])
        history = self.client.get(reverse("depot:history"))
        self.assertContains(history, self.work_order)
        self.assertContains(history, "depot-mark-deviation")

    def test_the_vehicle_s_page_shows_what_the_depot_keeps_of_it(self):
        done = self.done()
        page = self.client.get(self.page)
        # What is due and what is done each open their work order in the depot.
        self.assertContains(page, self.work_order)
        self.assertContains(page, reverse("depot:work_order", args=[done.pk]))
        self.assertContains(page, "Brake check")
        # The bookings that are over are not the history any more.
        self.assertNotContains(page, "Past service")
        # A booking of a maintenance type is a booking: the maintenance card is the depot's alone.
        self.assertIn("Coming service", self.card(page, "Upcoming bookings"))
        self.assertNotIn("Coming service", self.card(page, "Upcoming maintenance"))
        self.assertIn(self.work_order, self.card(page, "Upcoming maintenance"))
        self.assertNotContains(page, "Nothing planned.")
        # Maintenance is added in the depot, on the vehicle itself.
        self.assertContains(page, self.add_url(self.car))
        self.assertNotContains(page, self.as_booking)
        edit = self.client.get(self.edit)
        self.assertContains(edit, "Brake check")
        self.assertNotContains(edit, "Past service")

    def test_without_access_to_the_depot_the_bookings_stay(self):
        self.done()
        remove_perm("depot.manage_equipment", self.booker)
        for url in (self.page, self.edit):
            page = self.client.get(url)
            self.assertContains(page, "Past service")
            self.assertNotContains(page, "Brake check")
            self.assertNotContains(page, reverse("depot:maintenance_add"))
        self.assertContains(self.client.get(self.page), self.as_booking)

    def test_nothing_due_in_the_depot_and_nothing_booked_reads_as_nothing_planned(self):
        Booking.objects.all().delete()
        page = self.client.get(reverse("vehicles:vehicle_detail", args=[self.boat.pk]))
        self.assertContains(page, "Nothing planned.", count=2)
        self.assertContains(page, "No maintenance recorded yet.")

    def test_the_vehicle_list_keeps_a_maintenance_booking_with_the_bookings(self):
        # Also when the booking comes before what the depot has due.
        WorkOrder.objects.filter(pk=self.open.pk).update(due=self.booked + timedelta(days=1))
        page = self.client.get(reverse("vehicles:vehicle_list"))
        card = next(card for card in page.context["vehicles"] if card.pk == self.car.pk)
        self.assertEqual(card.next_maintenance, self.booked + timedelta(days=1))
        self.assertEqual(card.next_booking.title, "Coming service")
        self.assertIn("Coming service", self.card(page, "Upcoming bookings"))
        self.assertNotIn("Coming service", self.card(page, "Upcoming maintenance"))
        self.assertIn(self.work_order, self.card(page, "Upcoming maintenance"))

    def test_the_vehicle_list_names_what_is_due_in_the_depot(self):
        Booking.objects.all().delete()
        vehicles = reverse("vehicles:vehicle_list")
        self.client.get(vehicles)  # warm caches before comparing query counts
        with CaptureQueriesContext(connection) as before:
            page = self.client.get(vehicles)
        self.assertContains(page, self.work_order)
        self.assertNotContains(page, "No upcoming maintenance.")
        # Adding more vehicles with open work orders does not multiply queries.
        for n in range(3):
            extra = Vehicle.objects.create(name=f"Extra {n}")
            MaintenancePlan.objects.create(
                target=extra, enabled=True, next_due=self.due, maintenance_title=f"Check {n}"
            )
        with CaptureQueriesContext(connection) as after:
            page = self.client.get(vehicles)
        self.assertEqual(len(after), len(before))
        self.assertContains(page, "Check 2")
        # Without access to the depot there is no work order to open.
        remove_perm("depot.manage_equipment", self.booker)
        page = self.client.get(vehicles)
        self.assertNotContains(page, self.work_order)
        self.assertContains(page, "No upcoming maintenance.")

    def test_the_maintenance_of_a_vehicle_is_changed_and_removed_like_a_piece_s(self):
        settings = reverse("depot:maintenance_settings", args=[self.plan.pk])
        page = self.client.get(settings)
        self.assertContains(
            page, '<label class="form-label" for="schedule-equipment">Vehicle</label>'
        )
        self.assertContains(page, ">Vehicle 51</option>")
        saved = self.client.post(settings, {**MAINTENANCE, "maintenance_title": "Oil and filter"})
        self.assertRedirects(saved, reverse("depot:schedule"))
        self.open.refresh_from_db()
        self.assertEqual((self.open.title, str(self.open.due)), ("Oil and filter", "2026-10-01"))
        remove = reverse("depot:maintenance_remove", args=[self.plan.pk])
        self.assertContains(self.client.get(remove), "remove the vehicle Vehicle 51 from")
        self.assertRedirects(self.client.post(remove), reverse("depot:schedule"))
        self.plan.refresh_from_db()
        self.assertFalse(self.plan.enabled)
        self.assertFalse(WorkOrder.objects.filter(plan=self.plan).exists())

    def test_whoever_may_change_vehicles_is_reminded_once_when_a_vehicle_is_due(self):
        def reminders():
            notify_due_maintenance(None)
            return list(Notification.objects.filter(slug=MaintenanceDueNotification.slug))

        # Someone who may change vehicles and has no work in the depot could not open it.
        driver = UserProfile.objects.create(email="driver@example.test", display_name="Driver")
        driver.groups.add(Group.objects.get(name="Bookers"))
        self.assertEqual(reminders(), [])
        today = timezone.localdate()
        WorkOrder.objects.filter(pk=self.open.pk).update(due=today)
        (reminder,) = reminders()
        self.assertEqual(len(reminders()), 1)
        self.assertEqual(
            (reminder.user, reminder.data["vehicle"], reminder.data["work_order"]),
            (self.booker, self.car.pk, self.open.pk),
        )
        self.assertNotIn("equipment", reminder.data)
        self.assertEqual(
            str(MaintenanceDueNotification.get_subject(reminder)),
            "Vehicle 51 requires maintenance",
        )
        rows = [
            (str(label), value) for label, value in MaintenanceDueNotification.get_rows(reminder)
        ]
        self.assertEqual(rows, [("Vehicle", "Vehicle 51"), ("Due date", f"{today:%d.%m.%Y}")])
        self.assertIn(self.work_order, MaintenanceDueNotification.get_actions(reminder)[0][1])
        self.assertFalse(MaintenanceDueNotification.is_obsolete(reminder))
        # It is done with for someone who may no longer set the vehicle's maintenance.
        remove_perm("depot.manage_equipment", self.booker)
        reminder.user = UserProfile.objects.get(pk=self.booker.pk)
        self.assertTrue(MaintenanceDueNotification.is_obsolete(reminder))
        assign_perm("depot.manage_equipment", self.booker)
        reminder.user = UserProfile.objects.get(pk=self.booker.pk)
        self.assertFalse(MaintenanceDueNotification.is_obsolete(reminder))
        # Started, the reminder has done its job.
        self.start(self.open)
        self.assertTrue(MaintenanceDueNotification.is_obsolete(reminder))

    def test_a_plan_maintains_either_a_piece_or_a_vehicle(self):
        piece = Equipment.objects.create(
            title="Radio", location=EquipmentLocation.objects.create(name="A-1")
        )
        for subject in ({}, {"equipment": piece, "target": self.car}):
            with self.assertRaises(IntegrityError), transaction.atomic():
                MaintenancePlan.objects.create(**subject)

    def test_a_vehicle_removed_takes_its_maintenance_with_it(self):
        done = self.done()
        self.boat_plan = MaintenancePlan.objects.create(target=self.boat, enabled=True)
        Booking.objects.all().delete()
        self.car.delete()
        self.assertEqual(list(MaintenancePlan.objects.all()), [self.boat_plan])
        self.assertFalse(WorkOrder.objects.filter(pk__in=[self.open.pk, done.pk]).exists())
        # What was done stays in the depot's history.
        self.assertTrue(DepotRecord.objects.filter(pk=done.record_id).exists())
        for url in (
            reverse("depot:schedule"),
            reverse("depot:history"),
            reverse("depot:history_detail", args=[done.record_id]),
        ):
            self.assertEqual(self.client.get(url).status_code, 200)

    def test_the_vehicle_form_names_no_depot_equipment(self):
        self.assertNotIn("equipment", VehicleForm(instance=self.car).fields)
        self.assertNotContains(self.client.get(self.edit), "Depot equipment")
