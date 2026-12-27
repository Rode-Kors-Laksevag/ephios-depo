from django.contrib.messages import get_messages
from django.urls import reverse

from ephios.core.models import UserProfile
from ephios_depot.models import DepotItem, DepotOrder, DepotRecord
from ephios_deviations.models import Deviation, DeviationType
from ephios_depot.models import (
    EquipmentList,
    EquipmentListItem,
    EquipmentLocation,
)
from ephios_vehicles.models import DriveType, Vehicle, VehicleBooking
from tests.conftest import (
    MAINTENANCE,
    CheckoutTestCase,
    checkouts,
    runs,
    set_schedule,
)


class StockIntegrityTests(CheckoutTestCase):
    """Whatever people click, the amount is what is on the shelf and the log adds up to it."""

    def setUp(self):
        super().setUp()
        self.initial = {self.bag.pk: 10, self.stretcher.pk: 4}

    def assertLedger(self):
        for piece in (self.bag, self.stretcher):
            piece.refresh_from_db()
            stock = piece.history.all()
            deltas = sum(stock.values_list("quantity_delta", flat=True))
            self.assertEqual(piece.amount, self.initial[piece.pk] + deltas, piece.title)
            if stock.exists():
                self.assertEqual(stock.first().quantity_after, piece.amount, piece.title)

    def out(self, piece):
        return DepotItem.objects.out().filter(equipment=piece).count()

    def colleague(self, email="colleague@example.test"):
        return UserProfile.objects.create(email=email, display_name=email, is_superuser=True)

    def start_check_in(self, checkout):
        pieces = checkout.items.out().values_list("equipment", flat=True)
        self.client.post(
            reverse("depot:checkin"),
            {"checkout": [checkout.pk], "confirm": "true", "pieces": list(pieces)},
        )
        return runs().get(completed_at=None, user=self.user_logged_in())

    def user_logged_in(self):
        return UserProfile.objects.get(pk=self.client.session["_auth_user_id"])

    def tick(self, run, piece, flow="checkin_control"):
        run.refresh_from_db()
        ticked = [int(pk) for pk in run.results]
        self.client.post(reverse(f"depot:{flow}", args=[run.pk]), {"ok": [*ticked, piece.pk]})

    def complete(self, run, flow="checkin_control"):
        return self.client.post(
            reverse(f"depot:{flow}_summary", args=[run.pk]),
            {"order_title": "Restock equipment"},
        )

    def report(self, run, piece):
        return self.client.post(
            reverse("depot:checkin_control_deviation", args=[run.pk, piece.pk]),
            {
                "title": "Missing",
                "description": "Did not come back.",
                "type": DeviationType.objects.get(title="Equipment and materials").pk,
                "priority": Deviation.Priorities.HIGH,
            },
        )

    def edit_page(self, piece):
        """What a browser would send back from the edit page as it was drawn."""
        form = self.client.get(reverse("depot:equipment_edit", args=[piece.pk])).context[
            "form"
        ]
        data = {"contents-TOTAL_FORMS": 0, "contents-INITIAL_FORMS": 0}
        for field in form:
            value = field.value()
            data[field.html_name] = "" if value is None else value
            if field.field.show_hidden_initial:
                data[field.html_initial_name] = field.initial
        return data

    def save_edit(self, piece, data, **changes):
        return self.client.post(
            reverse("depot:equipment_edit", args=[piece.pk]), data | changes
        )

    def messages(self, response):
        return [str(message) for message in get_messages(response.wsgi_request)]

    def test_01_a_drive_takes_one_of_each_off_the_shelf_and_logs_it(self):
        self.drive_out(end=False)
        self.assertEqual(self.shelf(), (9, 3))
        self.assertEqual((self.out(self.bag), self.out(self.stretcher)), (1, 1))
        self.assertLedger()

    def test_02_checking_everything_in_restores_the_shelf_and_the_log(self):
        self.check_in(self.drive_out())
        self.assertEqual(self.shelf(), (10, 4))
        self.assertEqual((self.out(self.bag), self.out(self.stretcher)), (0, 0))
        self.assertLedger()

    def test_03_a_piece_reported_missing_at_check_in_is_written_off(self):
        checkout = self.drive_out()
        run = self.start_check_in(checkout)
        self.tick(run, self.bag)
        self.report(run, self.stretcher)
        self.complete(run)
        self.assertEqual(self.shelf(), (10, 3))
        self.assertEqual(self.out(self.stretcher), 0)
        self.assertEqual(self.stretcher.owned_amount, 3)
        self.assertEqual(self.stretcher.history.first().notes, f"Did not come back from {checkout}")
        run.refresh_from_db()
        self.assertEqual(run.results[str(self.stretcher.pk)]["amount"], 3)
        self.assertEqual(self.rows(), [])
        self.assertLedger()

    def test_04_a_tick_made_before_the_stock_moved_still_counts(self):
        checkout = self.drive_out()
        run = self.start_check_in(checkout)
        self.tick(run, self.bag)
        self.tick(run, self.stretcher)
        self.by_hand(self.bag)
        self.assertEqual(self.shelf(), (8, 3))
        response = self.complete(run)
        self.assertNotIn("Check the form and try again.", self.messages(response))
        self.assertEqual(self.shelf(), (9, 4))
        self.assertLedger()

    def test_05_completing_a_check_in_twice_returns_the_equipment_once(self):
        checkout = self.drive_out()
        run = self.start_check_in(checkout)
        self.tick(run, self.bag)
        self.tick(run, self.stretcher)
        self.complete(run)
        self.assertEqual(self.complete(run).status_code, 404)
        self.assertEqual(self.shelf(), (10, 4))
        self.assertLedger()

    def test_06_two_people_checking_in_one_checkout_return_it_once(self):
        checkout = self.drive_out()
        first = self.start_check_in(checkout)
        self.client.force_login(self.colleague())
        second = self.start_check_in(checkout)
        for piece in (self.bag, self.stretcher):
            self.tick(second, piece)
        self.client.force_login(self.user)
        for piece in (self.bag, self.stretcher):
            self.tick(first, piece)
        self.complete(first)
        self.client.force_login(second.user)
        self.complete(second)
        second.refresh_from_db()
        self.assertIsNotNone(second.completed_at)
        self.assertEqual(self.shelf(), (10, 4))
        self.assertEqual(self.bag.history.filter(quantity_delta=1).count(), 1)
        self.assertLedger()

    def test_07_packing_the_same_piece_twice_takes_it_once(self):
        VehicleBooking.objects.start(
            self.user, self.vehicle, drive_type=DriveType.objects.sar_drive_type()
        )
        for __ in range(2):
            self.client.post(reverse("depot:booking_packing"), {"packed": [self.bag.pk]})
        self.assertEqual(self.shelf(), (9, 4))
        self.assertEqual(self.out(self.bag), 1)
        self.assertLedger()

    def test_08_unticking_a_packed_piece_does_not_put_it_back_on_the_shelf(self):
        VehicleBooking.objects.start(
            self.user, self.vehicle, drive_type=DriveType.objects.sar_drive_type()
        )
        packing = reverse("depot:booking_packing")
        self.client.post(packing, {"packed": [self.bag.pk, self.stretcher.pk]})
        response = self.client.post(packing, {"packed": [self.bag.pk]})
        self.assertEqual(self.messages(response), [])
        self.assertEqual(self.shelf(), (9, 3))
        self.assertEqual(self.out(self.stretcher), 1)
        self.assertLedger()

    def test_09_saving_an_edit_page_opened_before_a_checkout_keeps_the_checkout(self):
        edit = self.client.get(reverse("depot:equipment_edit", args=[self.bag.pk]))
        self.assertContains(edit, 'name="initial-amount" value="10"')
        page = self.edit_page(self.bag)
        self.drive_out()
        self.save_edit(self.bag, page, title="Akuttsekk rød")
        self.bag.refresh_from_db()
        self.assertEqual((self.bag.title, self.bag.amount), ("Akuttsekk rød", 9))
        self.check_in(checkouts().get())
        self.assertEqual(self.shelf(), (10, 4))
        self.assertLedger()

    def test_10_an_amount_typed_on_a_page_opened_before_a_checkout_is_refused(self):
        page = self.edit_page(self.bag)
        self.drive_out()
        response = self.save_edit(self.bag, page, amount=12)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].errors["amount"])
        self.assertEqual(self.shelf(), (9, 3))
        self.assertLedger()

    def test_11_an_amount_typed_while_pieces_are_out_counts_the_shelf(self):
        checkout = self.drive_out()
        self.save_edit(self.bag, self.edit_page(self.bag), amount=12)
        self.assertEqual(self.shelf(), (12, 3))
        self.check_in(checkout)
        self.assertEqual(self.shelf(), (13, 4))
        self.assertLedger()

    def test_12_taking_more_than_the_shelf_holds_goes_below_zero_and_comes_back(self):
        self.stretcher.amount = 0
        self.stretcher.save(update_fields=["amount"])
        self.initial[self.stretcher.pk] = 0
        checkout = self.drive_out()
        self.assertEqual(self.shelf(), (9, -1))
        self.assertTrue(Deviation.objects.filter(title__startswith="Stock short").exists())
        self.check_in(checkout)
        self.assertEqual(self.shelf(), (10, 0))
        result = runs().get().results[str(self.stretcher.pk)]
        self.assertEqual(result["amount"], 0)
        self.assertLedger()

    def test_13_two_people_taking_the_last_piece_are_both_recorded(self):
        self.stretcher.amount = 1
        self.stretcher.save(update_fields=["amount"])
        self.initial[self.stretcher.pk] = 1
        self.by_hand(self.stretcher, purpose="Kurs")
        self.client.force_login(self.colleague())
        self.by_hand(self.stretcher, purpose="Øvelse")
        self.assertEqual(self.shelf(), (10, -1))
        self.assertEqual(self.out(self.stretcher), 2)
        self.assertEqual(Deviation.objects.filter(title__startswith="Stock short").count(), 1)
        for checkout in checkouts():
            self.check_in(checkout)
        self.assertEqual(self.shelf(), (10, 1))
        self.assertLedger()

    def test_14_a_delivery_is_recorded_once_and_moves_no_stock(self):
        run = DepotRecord.objects.create(
            user=self.user,
            order_items=[{"id": str(self.bag.pk), "title": "Akuttsekk", "reason": "3 more"}],
        )
        DepotItem.objects.create(record=run, equipment=self.bag)
        order = run.create_equipment_order(self.user)
        order.decide(self.user, approved=True, positions=range(len(order.lines)))
        page = reverse("depot:equipment_order_detail", args=[order.pk])
        before = self.shelf()
        self.assertContains(self.client.get(page), "Record delivery")
        for __ in range(2):
            self.client.post(page, {"line": ["0"]})
        order.refresh_from_db()
        self.assertEqual(order.status, DepotOrder.Status.RECEIVED)
        self.assertIn("received_on", order.lines[0])
        self.assertEqual(self.shelf(), before)
        self.assertLedger()

    def test_15_depot_control_settings_saved_from_an_old_page_keep_the_stock(self):
        set_schedule(self.bag, enabled=True)
        settings = reverse("depot:maintenance_settings", args=[self.bag.pk])
        self.client.get(settings)
        checkout = self.drive_out()
        self.client.post(
            settings,
            MAINTENANCE,
        )
        self.client.post(reverse("depot:maintenance_remove", args=[self.bag.pk]), {})
        self.assertEqual(self.shelf(), (9, 3))
        self.check_in(checkout)
        self.assertEqual(self.shelf(), (10, 4))
        self.assertLedger()

    def test_16_equipment_moved_to_another_shelf_while_out_still_comes_back(self):
        checkout = self.drive_out()
        self.bag.location = EquipmentLocation.objects.create(name="C7")
        self.bag.save(update_fields=["location"])
        self.check_in(checkout)
        self.assertEqual(self.shelf(), (10, 4))
        self.assertLedger()

    def test_17_a_packing_list_edited_while_its_equipment_is_out_moves_no_stock(self):
        plan = EquipmentList.objects.create(name="Aksjon", kind=EquipmentList.PACKING)
        EquipmentListItem.objects.create(equipment_list=plan, equipment=self.bag)
        drive = VehicleBooking.objects.start(
            self.user, self.vehicle, drive_type=DriveType.objects.sar_drive_type()
        )
        drive.set_plans([plan.pk])
        DepotRecord.objects.set_packed(drive, [self.bag.pk])
        plan.items.all().delete()
        EquipmentListItem.objects.create(equipment_list=plan, equipment=self.stretcher)
        drive.set_plans([])
        self.assertEqual(self.shelf(), (9, 4))
        drive.end()
        self.check_in(DepotRecord.objects.active().filter(drive_id=drive.pk).first())
        self.assertEqual(self.shelf(), (10, 4))
        self.assertLedger()

    def test_18_equipment_that_is_out_cannot_be_deleted(self):
        self.drive_out()
        self.client.post(reverse("depot:equipment_delete", args=[self.bag.pk]))
        self.assertEqual(self.shelf(), (9, 3))
        self.assertEqual(self.out(self.bag), 1)

    def test_20_a_control_never_moves_the_stock_or_brings_anything_back(self):
        self.drive_out()
        self.client.post(
            reverse("depot:control_start"),
            {"confirm": "true", "pieces": [self.bag.pk, self.stretcher.pk]},
        )
        run = runs().get(completed_at=None)
        for piece in (self.bag, self.stretcher):
            self.tick(run, piece, flow="control")
        self.complete(run, flow="control")
        run.refresh_from_db()
        self.assertIsNotNone(run.completed_at)
        self.assertEqual(self.shelf(), (9, 3))
        self.assertEqual((self.out(self.bag), self.out(self.stretcher)), (1, 1))
        self.assertLedger()

    def test_21_a_hand_checkout_submitted_twice_takes_the_equipment_once(self):
        self.by_hand(self.bag)
        self.client.post(reverse("depot:checkout_booking_packing"), {"packed": [self.bag.pk]})
        self.assertEqual(checkouts().count(), 1)
        self.assertEqual(self.shelf(), (9, 4))
        self.assertLedger()

    def test_22_a_second_vehicle_checkout_of_the_same_piece_is_its_own_row(self):
        self.drive_out()
        other = Vehicle.objects.create(name="Second vehicle")
        drive = VehicleBooking.objects.start(
            self.colleague(), other, drive_type=DriveType.objects.sar_drive_type()
        )
        DepotRecord.objects.set_packed(drive, [self.bag.pk])
        drive.end()
        self.assertEqual(self.shelf(), (8, 3))
        for checkout in checkouts():
            self.check_in(checkout)
        self.assertEqual(self.shelf(), (10, 4))
        self.assertLedger()

    def test_23_an_order_from_a_control_arrives_without_moving_the_stock(self):
        self.client.post(
            reverse("depot:control_start"),
            {"confirm": "true", "pieces": [self.bag.pk, self.stretcher.pk]},
        )
        run = runs().get(completed_at=None)
        self.tick(run, self.stretcher, flow="control")
        self.client.post(
            reverse("depot:control_order", args=[run.pk, self.bag.pk]),
            {"reason": "Three new bags"},
        )
        self.complete(run, flow="control")
        order = DepotOrder.objects.get()
        self.assertEqual(order.lines[0]["reason"], "Three new bags")
        page = reverse("depot:equipment_order_detail", args=[order.pk])
        before = self.shelf()
        self.client.post(page, {"approved": "true", "confirm": "true", "line": ["0"]})
        self.assertContains(self.client.get(page), "Record delivery")
        self.client.post(page, {"line": ["0"]})
        order.refresh_from_db()
        self.assertEqual(order.status, DepotOrder.Status.RECEIVED)
        self.assertEqual(self.shelf(), before)
        self.assertLedger()

    def test_24_pieces_out_on_a_drive_are_not_low_stock(self):
        self.bag.min_amount = 10
        self.bag.save(update_fields=["min_amount"])
        self.drive_out()
        self.client.post(
            reverse("depot:control_start"),
            {"confirm": "true", "pieces": [self.bag.pk, self.stretcher.pk]},
        )
        run = runs().get(completed_at=None)
        for piece in (self.bag, self.stretcher):
            self.tick(run, piece, flow="control")
        self.complete(run, flow="control")
        run.refresh_from_db()
        self.assertIs(run.results[str(self.bag.pk)]["finding"], False)

    def test_26_pressing_equipment_ok_twice_leaves_it_ok(self):
        checkout = self.drive_out()
        run = self.start_check_in(checkout)
        for __ in range(2):
            self.tick(run, self.bag)
        self.tick(run, self.stretcher)
        self.complete(run)
        self.assertEqual(self.shelf(), (10, 4))
        self.assertLedger()

    def test_28_a_check_in_below_zero_records_the_stock_as_it_is(self):
        self.stretcher.amount = 0
        self.stretcher.save(update_fields=["amount"])
        self.initial[self.stretcher.pk] = 0
        self.by_hand(self.stretcher, purpose="Kurs")
        self.client.force_login(self.colleague())
        self.by_hand(self.stretcher, purpose="Øvelse")
        self.check_in(checkouts().order_by("pk").first())
        self.assertEqual(self.shelf(), (10, -1))
        self.assertEqual(runs().get().results[str(self.stretcher.pk)]["amount"], -1)
        self.assertLedger()

    def test_29_checking_out_and_in_leaves_a_fixed_amount_as_it_is(self):
        self.stretcher.fixed_amount = True
        self.stretcher.min_amount = 10
        self.stretcher.save(update_fields=["fixed_amount", "min_amount"])
        checkout = self.drive_out()
        self.assertEqual(self.shelf(), (9, 4))
        self.assertEqual(self.out(self.stretcher), 1)
        self.check_in(checkout)
        self.assertEqual(self.shelf(), (10, 4))
        self.assertEqual(self.out(self.stretcher), 0)
        result = runs().get().results[str(self.stretcher.pk)]
        self.assertEqual((result["amount"], result["finding"]), (None, None))
        self.assertLedger()

    def test_30_a_fixed_amount_is_greyed_out_on_the_edit_page(self):
        self.stretcher.fixed_amount = True
        self.stretcher.save(update_fields=["fixed_amount"])
        page = self.client.get(reverse("depot:equipment_edit", args=[self.stretcher.pk]))
        self.assertTrue(page.context["form"]["amount"].field.disabled)
        self.save_edit(self.stretcher, self.edit_page(self.stretcher), amount=9)
        self.assertEqual(self.shelf(), (10, 4))
        self.assertLedger()

    def test_31_a_fixed_piece_that_did_not_come_back_writes_nothing_off(self):
        self.stretcher.fixed_amount = True
        self.stretcher.save(update_fields=["fixed_amount"])
        run = self.start_check_in(self.drive_out())
        self.tick(run, self.bag)
        self.report(run, self.stretcher)
        self.complete(run)
        self.assertEqual(self.shelf(), (10, 4))
        self.assertEqual(self.out(self.stretcher), 0)
        self.assertFalse(self.stretcher.history.exists())
        self.assertLedger()

    def test_32_a_fixed_piece_may_be_checked_out_any_number_of_times(self):
        self.stretcher.fixed_amount = True
        self.stretcher.save(update_fields=["fixed_amount"])
        for purpose in ("Kurs", "Øvelse", "Vakt", "Tur", "Leir"):
            self.by_hand(self.stretcher, purpose=purpose)
        self.assertEqual(self.out(self.stretcher), 5)
        self.assertEqual(self.shelf(), (10, 4))
        self.assertEqual(Deviation.objects.count(), 0)

    def test_33_an_amount_typed_when_inventory_tracking_is_disabled_is_kept(self):
        self.save_edit(self.stretcher, self.edit_page(self.stretcher), amount=9, fixed_amount="on")
        self.assertEqual(self.shelf(), (10, 9))
        self.assertTrue(self.stretcher.fixed_amount)
