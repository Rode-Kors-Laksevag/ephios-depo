from unittest import mock

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from ephios_depot.models import DepotItem, DepotRecord, DepotRecordQuerySet
from ephios_depot.models import Equipment, EquipmentLocation
from ephios_vehicles.models import DriveType, VehicleBooking
from tests.conftest import DrivingTestCase
from tests.conftest import CheckoutTestCase, checkouts, checkouts_of, runs


class CheckInTests(CheckoutTestCase):
    def test_checking_in_everything_puts_the_stock_back_and_ends_the_checkout(self):
        checkout = self.drive_out()
        self.assertEqual(self.shelf(), (9, 3))
        response = self.check_in(checkout)
        self.assertRedirects(response, reverse("depot:overview"), fetch_redirect_response=False)
        self.assertEqual(self.shelf(), (10, 4))
        checkout.refresh_from_db()
        self.assertIsNotNone(checkout.completed_at)
        self.assertFalse(checkout.items.out().exists())
        self.assertEqual(self.rows(), [])
        self.assertEqual(checkout.items.count(), 2)

    def test_only_the_equipment_the_control_counted_comes_back_and_the_rest_stays_out(self):
        checkout = self.drive_out()
        self.check_in(checkout, [self.stretcher])
        self.assertEqual(self.shelf(), (9, 4))
        self.assertEqual(self.rows(), [checkout])
        page = self.client.get(self.detail(checkout))
        self.assertContains(page, "Akuttsekk")
        self.assertNotContains(page, "Baare")
        self.check_in(checkout)
        self.assertEqual(self.shelf(), (10, 4))
        self.assertEqual(self.rows(), [])

    def test_a_second_control_over_a_checkout_that_is_back_raises_the_stock_no_more(self):
        checkout = self.drive_out()
        self.check_in(checkout)
        self.client.post(
            reverse("depot:checkin"),
            {"checkout": checkout.pk, "confirm": "true", "pieces": [self.bag.pk]},
        )
        self.assertFalse(runs().filter(completed_at=None).exists())
        self.assertEqual(self.shelf(), (10, 4))

    def test_the_control_expects_the_equipment_coming_back_on_the_shelf(self):
        checkout = self.drive_out()
        self.client.post(
            reverse("depot:checkin"),
            {
                "checkout": [checkout.pk],
                "confirm": "true",
                "pieces": [self.bag.pk, self.stretcher.pk],
            },
        )
        control = runs().get()
        self.assertEqual(list(checkouts_of(control)), [checkout])
        pieces = control.answered(list(control.equipment.order_by("pk")))
        self.assertEqual([(piece.amount, piece.expected) for piece in pieces], [(9, 10), (3, 4)])

    def test_only_the_equipment_sent_from_the_board_is_on_the_start_control_page(self):
        other_shelf = EquipmentLocation.objects.create(name="B2")
        Equipment.objects.filter(pk=self.stretcher.pk).update(location=other_shelf)
        bystander = Equipment.objects.create(title="Bandage", location=self.location, amount=5)
        checkout = self.drive_out()
        start = self.client.post(reverse("depot:checkin"), {"checkout": checkout.pk})
        self.assertEqual(start.context["equipment"], [self.bag, self.stretcher])
        self.assertNotIn(bystander, start.context["equipment"])
        self.assertContains(start, "Select all")
        self.assertEqual(start.context["form"].initial, {})
        self.assertContains(self.client.get(reverse("depot:control_start")), "Select all")
        everything = self.client.post(
            reverse("depot:checkin"), {"checkout": checkout.pk, "all": "1"}
        )
        self.assertEqual(everything.context["equipment"], [self.bag, self.stretcher])
        self.assertEqual(everything.context["checkout_ids"], [checkout.pk])
        selected = everything.context["form"]["pieces"].value()
        self.assertCountEqual(selected, [str(self.bag.pk), str(self.stretcher.pk)])
        self.assertFalse(runs().exists())
        self.assertEqual(self.shelf(), (9, 3))
        self.client.post(
            reverse("depot:checkin"),
            {"checkout": [checkout.pk], "confirm": "true", "pieces": selected},
        )
        control = runs().get()
        self.assertCountEqual(control.equipment.all(), [self.bag, self.stretcher])
        self.assertEqual(list(checkouts_of(control)), [checkout])
        self.assertIn(
            bystander, self.client.get(reverse("depot:control_start")).context["equipment"]
        )

    def test_check_in_with_nothing_to_check_in_never_opens_the_whole_depot(self):
        checkout = self.drive_out()
        self.check_in(checkout)
        for params in ({}, {"checkout": checkout.pk}, {"checkout": "abc"}):
            self.assertRedirects(
                self.client.post(reverse("depot:checkin"), params),
                reverse("depot:overview"),
                fetch_redirect_response=False,
            )

    def test_check_in_and_check_out_have_their_own_pages(self):
        self.assertEqual(reverse("depot:checkin"), "/depot/control/checkin/")
        self.assertEqual(reverse("depot:checkout_start"), "/depot/control/checkout/")

    def test_a_check_out_and_a_check_in_leave_no_popup_behind(self):
        self.by_hand(self.bag)
        self.assertNotContains(self.client.get(reverse("depot:overview")), 'id="messages"><div')
        self.check_in(checkouts().get())
        self.assertEqual(list(self.client.get(reverse("depot:overview")).context["messages"]), [])

    def test_a_garbled_or_unknown_checkout_picked_for_a_control_is_left_out(self):
        checkout = self.drive_out()
        start = reverse("depot:checkin")
        page = self.client.post(start, {"checkout": ["abc", "-1", str(checkout.pk)]})
        self.assertEqual(page.context["checkout_ids"], [checkout.pk])
        self.client.post(
            start,
            {"checkout": ["9999999", "abc"], "confirm": "true", "pieces": [self.bag.pk]},
        )
        self.assertFalse(runs().exists())
        self.assertEqual(self.shelf(), (9, 3))

    def test_a_checkout_whose_drive_is_still_running_is_not_offered_for_a_check_in_until_the_drive_ends(
        self,
    ):
        checkout = self.drive_out(end=False)
        start = reverse("depot:checkin")
        self.assertRedirects(
            self.client.post(start, {"checkout": checkout.pk}),
            reverse("depot:overview"),
            fetch_redirect_response=False,
        )
        checkout.drive.end()
        self.assertEqual(
            self.client.post(start, {"checkout": checkout.pk}).context["checkout_ids"],
            [checkout.pk],
        )

    def test_a_crafted_check_in_of_a_running_drives_checkout_leaves_the_checkout_off_the_run(self):
        checkout = self.drive_out(end=False)
        self.client.post(
            reverse("depot:checkin"),
            {"checkout": [checkout.pk], "confirm": "true", "pieces": [self.bag.pk]},
        )
        self.assertFalse(runs().exists())

    def test_an_id_longer_than_any_real_id_sent_to_a_control_is_left_out(self):
        checkout = self.drive_out()
        for url in ("depot:checkin", "depot:control_start"):
            for digits in (11, 30, 4400):
                with self.subTest(url=url, digits=digits):
                    sent = {"checkout": ["9" * digits, str(checkout.pk)], "piece": "9" * digits}
                    page = self.client.post(reverse(url), sent)
                    self.assertEqual(page.status_code, 200)
                    self.assertEqual(page.context["checkout_ids"], [checkout.pk])
                    self.assertEqual(page.context["piece_ids"], [])
        response = self.client.post(
            reverse("depot:checkin"),
            {
                "checkout": ["9" * 4400, str(checkout.pk)],
                "confirm": "true",
                "pieces": [self.bag.pk, self.stretcher.pk],
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(list(checkouts_of(runs().get())), [checkout])

    def test_a_control_by_someone_who_may_not_see_the_equipment_checks_nothing_in(self):
        checkout = self.drive_out()
        crew = self.member("manage_equipment")
        self.client.force_login(crew)
        self.assertEqual(self.client.get(self.detail(checkout)).status_code, 200)
        response = self.client.post(
            reverse("depot:checkin"),
            {"checkout": [checkout.pk], "confirm": "true", "pieces": [self.bag.pk]},
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(runs().exists())
        self.assertEqual(self.shelf(), (9, 3))
        self.assertEqual(self.rows(), [checkout])

    def test_a_hand_checkout_is_checked_in_like_any_other(self):
        self.by_hand(self.bag, self.stretcher)
        checkout = checkouts().get()
        self.check_in(checkout)
        self.assertEqual(self.shelf(), (10, 4))
        self.assertEqual(self.rows(), [])

    def test_a_ticked_piece_checked_in_meanwhile_is_left_out_of_the_check_in(self):
        checkout = self.drive_out()
        self.check_in(checkout, [self.bag])
        response = self.client.post(
            reverse("depot:checkin"),
            {
                "checkout": [checkout.pk],
                "confirm": "true",
                "pieces": [self.bag.pk, self.stretcher.pk],
            },
        )
        run = runs().get(completed_at=None)
        self.assertRedirects(
            response,
            reverse("depot:checkin_control", args=[run.pk]),
            fetch_redirect_response=False,
        )
        self.assertEqual(list(run.equipment), [self.stretcher])

    def test_a_check_in_left_with_nothing_by_one_completed_meanwhile_takes_no_name(self):
        self.by_hand(self.bag)
        checkout = checkouts().get()
        crew = self.member("manage_equipment", "view_equipment")
        first, second = (
            DepotRecord.objects.start_run(user, DepotRecord.Flow.CHECK_IN, [self.bag], [checkout.pk])
            for user in (self.user, crew)
        )
        for run in (first, second):
            run.results = {str(self.bag.pk): "1"}
            run.save(update_fields=["results"])
        returnable = DepotRecordQuerySet.returnable
        meanwhile = [first]

        def complete_meanwhile(records):
            # The first run completes while the second waits for the check out's row lock.
            while meanwhile:
                meanwhile.pop().complete(self.user)
            return returnable(records)

        with mock.patch.object(
            DepotRecordQuerySet, "returnable", autospec=True, side_effect=complete_meanwhile
        ):
            second.complete(crew)
        self.assertEqual(
            [DepotRecord.objects.get(pk=run.pk).purpose for run in (first, second)], ["Kurs", ""]
        )

    def test_a_driver_without_the_right_to_check_in_may_not_open_their_own_checkout(self):
        driver = self.member("add_vehicle_log")
        drive = VehicleBooking.objects.create(
            vehicle=self.vehicle, current_driver=driver, purpose="AKSJON", closed_at=timezone.now()
        )
        checkout = DepotRecord.objects.create(
            flow="check_out", drive=drive, purpose="AKSJON", user=driver
        )
        DepotItem.objects.create(record=checkout, equipment=self.bag, checked_out_at=timezone.now())
        self.client.force_login(driver)
        self.assertEqual(self.client.get(self.detail(checkout)).status_code, 403)
        self.assertEqual(self.client.get(reverse("depot:overview")).status_code, 403)


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
class DriveCheckInTests(DrivingTestCase):
    def test_a_private_car_with_equipment_ends_and_leaves_the_equipment_to_depot_control(self):
        self.start(vehicle="", comment="Own Volvo")
        drive = VehicleBooking.objects.drive_of(self.user)
        self.check_out()
        checkout = self.checkout_of(drive)
        self.assertEqual(self.end().status_code, 302)
        self.assertIsNone(VehicleBooking.objects.drive_of(self.user))
        self.assertEqual(self.check_in(checkout).status_code, 302)
        self.assertFalse(checkout.items.out().exists())

    def test_the_overview_lists_what_is_out_until_it_is_checked_in(self):
        other = self.driver("second@example.test")
        self.start(vehicle=self.vehicle.pk, purpose=DriveType.objects.sar_drive_type().pk)
        self.check_out()
        mine = self.checkout_of(VehicleBooking.objects.drive_of(self.user))
        self.client.force_login(other)
        self.start(vehicle="", comment="Own Saab")
        self.check_out(plan=False)
        theirs = self.checkout_of(VehicleBooking.objects.drive_of(other))

        rows = self.client.get(reverse("depot:overview")).context["equipment_in_use"]
        self.assertEqual(set(rows), {mine, theirs})

        # Ending the driving leaves the equipment in use until Depot Control checks it in.
        self.end()
        rows = self.client.get(reverse("depot:overview")).context["equipment_in_use"]
        self.assertEqual(set(rows), {mine, theirs})
        self.client.force_login(self.user)
        self.check_in(theirs)
        self.assertFalse(theirs.items.out().exists())
        # What came back is no longer out, so it leaves the table.
        rows = self.client.get(reverse("depot:overview")).context["equipment_in_use"]
        self.assertEqual(set(rows), {mine})

    def test_a_check_in_can_be_completed_by_someone_other_than_the_driver(self):
        other = self.driver("second@example.test")
        self.start(vehicle=self.vehicle.pk, purpose=DriveType.objects.sar_drive_type().pk)
        self.check_out()
        checkout = self.checkout_of(VehicleBooking.objects.drive_of(self.user))
        self.end(mileage=1050, fuel=70)

        self.client.force_login(other)
        detail = self.client.get(reverse("depot:checkout_detail", args=[checkout.pk]))
        self.assertContains(detail, self.equipment.title)
        response = self.check_in(checkout)
        self.assertEqual(response["Location"], reverse("depot:overview"))
        checkout.refresh_from_db()
        self.assertFalse(checkout.items.out().exists())
        self.assertIsNotNone(checkout.completed_at)
