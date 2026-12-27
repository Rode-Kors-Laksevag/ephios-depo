from django.contrib.contenttypes.models import ContentType
from django.contrib.messages import get_messages
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from guardian.shortcuts import assign_perm

from ephios.core.models import Notification
from ephios.core.services.notifications.types import enabled_notification_types
from ephios.modellogging.models import LogEntry
from ephios_depot.models import DepotRecord
from ephios_depot.notifications import EquipmentShortfallNotification
from ephios_deviations.models import Deviation
from ephios_depot.models import (
    Equipment,
    EquipmentContent,
    EquipmentList,
    EquipmentListItem,
    EquipmentLog,
)
from ephios_vehicles.models import DriveItem, DriveType, Vehicle, VehicleBooking
from tests.conftest import DrivingTestCase, derived
from tests.conftest import CheckoutTestCase, checkouts


class CheckoutByHandTests(CheckoutTestCase):
    def test_a_checkout_by_hand_has_no_drive_and_makes_no_drive_or_drive_item(self):
        response = self.by_hand(self.bag, self.stretcher)
        checkout = checkouts().get()
        self.assertRedirects(response, reverse("depot:index"), fetch_redirect_response=False)
        self.assertEqual(
            (checkout.purpose, checkout.drive, checkout.user), ("Kurs", None, self.user)
        )
        self.assertEqual(
            set(checkout.items.values_list("equipment_id", flat=True)),
            {self.bag.pk, self.stretcher.pk},
        )
        self.assertFalse(VehicleBooking.objects.exists())
        self.assertFalse(DriveItem.objects.exists())

    def test_the_history_names_what_a_checkout_took(self):
        self.by_hand(self.bag, self.stretcher)
        entry = LogEntry.objects.get(
            content_type=ContentType.objects.get_for_model(DepotRecord),
            content_object_id=checkouts().get().pk,
        )
        self.assertEqual(derived(entry), {"Checked out": [[], ["B1 Akuttsekk", "B1 Baare"]]})

    def test_a_checkout_takes_one_off_the_stock_of_each_piece_and_says_what_for(self):
        self.by_hand(self.bag, self.stretcher)
        self.assertEqual(self.shelf(), (9, 3))
        self.assertEqual(
            EquipmentLog.objects.get(equipment=self.bag).notes,
            "Equipment checked out to Kurs (SAR Driver)",
        )

    def test_a_checkout_that_takes_more_than_the_shelf_holds_reports_one_deviation_and_shows_no_message(
        self,
    ):
        Equipment.objects.filter(pk__in=[self.bag.pk, self.stretcher.pk]).update(amount=0)
        response = self.by_hand(self.bag, self.stretcher)
        self.assertEqual(list(get_messages(response.wsgi_request)), [])
        deviation = Deviation.objects.get()
        self.assertEqual(deviation.title, "Stock short after checkout – Kurs")
        checkout = checkouts().get()
        self.assertEqual(
            set(checkout.deviation_links.filter(deviation_id=deviation.pk).values_list("equipment_id", flat=True)),
            {self.bag.pk, self.stretcher.pk},
        )
        self.assertIn("Akuttsekk: 1 short", deviation.description)
        self.assertIn("Baare: 1 short", deviation.description)
        self.assertEqual(self.shelf(), (-1, -1))
        self.assertIn(
            "deviations_equipment_shortfall",
            set(Notification.objects.values_list("slug", flat=True)),
        )

    def test_a_drive_packed_meanwhile_does_not_swallow_a_checkout_by_hand(self):
        self.client.post(
            reverse("depot:checkout_start"), {"purpose": "other", "other_purpose": "Kurs"}
        )
        drive = VehicleBooking.objects.start(
            self.user, self.vehicle, drive_type=DriveType.objects.sar_drive_type()
        )
        DepotRecord.objects.set_packed(drive, [self.stretcher.pk])
        self.client.post(reverse("depot:checkout_booking_packing"), {"packed": [self.bag.pk]})
        self.assertEqual(checkouts().get(drive_id=None).items.get().equipment, self.bag)

    def test_a_checkout_the_shelf_covers_reports_no_deviation(self):
        self.by_hand(self.bag)
        self.assertFalse(Deviation.objects.exists())

    def test_a_posted_id_longer_than_any_real_id_is_ignored(self):
        self.client.post(
            reverse("depot:checkout_start"), {"purpose": "other", "other_purpose": "Kurs"}
        )
        for digits in (11, 30, 5000):
            with self.subTest(digits=digits):
                response = self.client.post(
                    reverse("depot:checkout_packing_list"), {"plans": ["9" * digits]}
                )
                self.assertEqual(response.status_code, 302)
        ids = ["9" * 5000, "9" * 30, str(self.stretcher.pk).zfill(11), str(self.bag.pk).zfill(10)]
        response = self.client.post(reverse("depot:checkout_booking_packing"), {"packed": ids})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(checkouts().get().items.get().equipment, self.bag)

    def test_the_purpose_offers_the_running_drives_and_takes_a_typed_reason(self):
        running = VehicleBooking.objects.start(self.user, self.vehicle, purpose="Sanitetsvakt")
        ended = VehicleBooking.objects.create(
            vehicle=Vehicle.objects.create(name="Old"),
            current_driver=self.user,
            purpose="Kurs",
            closed_at=timezone.now(),
        )
        form = self.client.get(reverse("depot:checkout_start")).context["form"]
        self.assertEqual(
            list(form.fields["purpose"].widget.choices),
            [
                ("", "---------"),
                (f"drive-{running.pk}", "SAR vehicle - Sanitetsvakt"),
                ("other", "Other"),
            ],
        )
        self.by_hand(self.bag, drive=running)
        self.by_hand(self.stretcher, purpose="Hentet av Trond")
        picked, typed = checkouts().order_by("pk")
        self.assertEqual(
            (picked.purpose, picked.vehicle, picked.drive), ("Sanitetsvakt", self.vehicle, None)
        )
        self.assertEqual(
            (typed.purpose, typed.vehicle, typed.drive), ("Hentet av Trond", None, None)
        )
        self.assertFalse(VehicleBooking.objects.exclude(pk__in=[running.pk, ended.pk]).exists())

    def test_a_private_car_drive_is_offered_and_taken_by_what_it_drives_for(self):
        drive = VehicleBooking.objects.create(current_driver=self.user, location="23")
        form = self.client.get(reverse("depot:checkout_start")).context["form"]
        self.assertIn((f"drive-{drive.pk}", "Private car - 23"), form.fields["purpose"].choices)
        self.by_hand(self.bag, drive=drive)
        self.assertEqual(checkouts().get().purpose, "23")

    def test_a_vehicle_picked_for_a_checkout_stays_on_it_when_the_drive_ends(self):
        running = VehicleBooking.objects.start(self.user, self.vehicle, purpose="Sanitetsvakt")
        self.by_hand(self.bag, drive=running)
        checkout = checkouts().get()
        running.end()
        self.assertEqual(self.rows(), [checkout])
        board = (
            self.client
            .get(reverse("depot:overview"))
            .content.decode()
            .split('<form id="check-in"')[1]
        )
        self.assertIn("SAR vehicle", board)
        self.assertEqual(self.shelf(), (9, 4))

    def test_the_comment_field_is_shown_by_a_script_file_the_security_policy_allows(self):
        html = self.client.get(reverse("depot:checkout_start")).content.decode()
        self.assertIn('src="/static/depot/checkout_start.js"', html)
        self.assertNotRegex(html, r"<script(?![^>]*src)[^>]*>(?!\s*</script>)")
        self.assertIn('id="div_id_other_purpose"', html)
        self.assertRegex(html, r'(?s)id="div_id_other_purpose".*?asteriskField')
        self.assertNotRegex(html, r'<input[^>]*id="id_other_purpose"[^>]*required')

    def test_a_checkout_needs_a_reason_and_ticked_equipment(self):
        for posted in (
            {"purpose": ""},
            {"purpose": "other", "other_purpose": ""},
            {"purpose": "typed text"},
        ):
            self.assertEqual(
                self.client.post(reverse("depot:checkout_start"), posted).status_code, 200
            )
        self.assertFalse(checkouts().exists())
        self.client.post(
            reverse("depot:checkout_start"), {"purpose": "other", "other_purpose": "Kurs"}
        )
        self.client.post(reverse("depot:checkout_packing_list"), {})
        response = self.client.post(
            reverse("depot:checkout_booking_packing"), {"packed": []}, follow=True
        )
        self.assertRedirects(response, reverse("depot:checkout_booking_packing"))
        self.assertContains(response, "Check the form and try again.")
        self.assertFalse(checkouts().exists())
        self.assertEqual(self.shelf(), (10, 4))

    def test_a_checkout_by_hand_takes_only_the_pieces_its_packer_may_see(self):
        plan = EquipmentList.objects.create(name="Aksjon Barmark", kind=EquipmentList.PACKING)
        EquipmentListItem.objects.create(equipment_list=plan, equipment=self.stretcher)
        self.client.force_login(self.member("manage_equipment", "view_equipment_list"))
        self.client.post(
            reverse("depot:checkout_start"), {"purpose": "other", "other_purpose": "Kurs"}
        )
        self.client.post(reverse("depot:checkout_packing_list"), {"plans": [plan.pk]})
        self.client.post(
            reverse("depot:checkout_booking_packing"),
            {"packed": [self.stretcher.pk, self.bag.pk]},
        )
        self.assertEqual(self.shelf(), (10, 4))
        self.assertFalse(checkouts().exists())

    def test_a_checkout_by_hand_offers_and_takes_the_other_equipment_a_sar_mission_does(self):
        plan = EquipmentList.objects.create(name="Aksjon Barmark", kind=EquipmentList.PACKING)
        EquipmentListItem.objects.create(equipment_list=plan, equipment=self.stretcher)
        self.client.force_login(
            self.member("manage_equipment", "view_equipment", "view_equipment_list")
        )
        self.client.post(
            reverse("depot:checkout_start"), {"purpose": "other", "other_purpose": "Kurs"}
        )
        self.client.post(reverse("depot:checkout_packing_list"), {"plans": [plan.pk]})
        page = self.client.get(reverse("depot:checkout_booking_packing"))
        others = page.context["plans"][-1]["sections"][0]["items"]
        self.assertEqual([item.equipment for item in others], [self.bag])
        self.client.post(
            reverse("depot:checkout_booking_packing"),
            {"packed": [self.stretcher.pk, self.bag.pk]},
        )
        self.assertEqual(self.shelf(), (9, 3))

    def test_a_checkout_by_hand_uses_the_same_packing_pages_as_a_sar_mission(self):
        plan = EquipmentList.objects.create(name="Aksjon Barmark", kind=EquipmentList.PACKING)
        EquipmentListItem.objects.create(equipment_list=plan, equipment=self.bag)
        self.client.post(
            reverse("depot:checkout_start"), {"purpose": "other", "other_purpose": "Kurs"}
        )
        lists = self.client.get(reverse("depot:checkout_packing_list"))
        self.assertTemplateUsed(lists, "depot/equipmentlist_list.html")
        self.assertContains(lists, 'name="plans"')
        self.assertContains(lists, f'href="{reverse("depot:checkout_start")}">Back</a>')
        self.client.post(reverse("depot:checkout_packing_list"), {"plans": [plan.pk]})
        page = self.client.get(reverse("depot:checkout_booking_packing"))
        self.assertTemplateUsed(page, "depot/booking_packing.html")
        self.assertContains(page, "Aksjon Barmark")
        self.assertContains(page, 'name="packed"')
        self.client.post(reverse("depot:checkout_booking_packing"), {"packed": [self.bag.pk]})
        self.assertIn("Aksjon Barmark", EquipmentLog.objects.get(equipment=self.bag).notes)
        self.assertEqual(checkouts().get().purpose, "Kurs")

    def test_the_packing_pages_of_a_checkout_need_a_checkout_in_progress_and_the_right(self):
        self.assertEqual(self.client.get(reverse("depot:checkout_packing_list")).status_code, 404)
        self.assertEqual(self.client.get(reverse("depot:checkout_booking_packing")).status_code, 404)
        self.client.post(
            reverse("depot:checkout_start"), {"purpose": "other", "other_purpose": "Kurs"}
        )
        self.client.force_login(self.member("view_equipment_list"))
        self.assertEqual(self.client.get(reverse("depot:checkout_packing_list")).status_code, 403)

    def test_nobody_without_the_right_to_check_out_sees_or_starts_a_checkout(self):
        checkout = self.drive_out()
        self.client.force_login(self.member())
        for page in (
            reverse("depot:overview"),
            reverse("depot:checkout_start"),
            self.detail(checkout),
            reverse("depot:checkin"),
        ):
            self.assertEqual(self.client.get(page).status_code, 403)
        self.by_hand(self.bag)
        self.assertEqual(checkouts().count(), 1)


class DriveCheckoutTests(CheckoutTestCase):
    def test_a_drive_checkout_points_at_the_real_drive_and_takes_the_stock(self):
        checkout = self.drive_out(end=False)
        drive = VehicleBooking.objects.get()
        self.assertEqual(
            (checkout.drive, checkout.purpose, checkout.responsible),
            (drive, "SAR MISSION", self.user),
        )
        self.assertEqual(checkout.items.count(), 2)
        self.assertEqual(self.shelf(), (9, 3))
        self.assertFalse(
            DriveItem.objects.filter(booking=drive, packing_plan_id__isnull=True).exists()
        )

    def test_ending_a_drive_frees_the_driver_and_the_vehicle_and_leaves_the_equipment_in_use(self):
        drive = VehicleBooking.objects.start(
            self.user, self.vehicle, drive_type=DriveType.objects.sar_drive_type()
        )
        DepotRecord.objects.set_packed(drive, [self.bag.pk])
        drive.end()
        checkout = DepotRecord.objects.active().filter(drive_id=drive.pk).first()
        self.assertEqual(checkout.drive, drive)
        self.assertIsNone(VehicleBooking.objects.drive_of(self.user))
        self.assertFalse(VehicleBooking.objects.unfinished().filter(vehicle=self.vehicle).exists())
        self.assertEqual(self.rows(), [checkout])
        self.assertIsNotNone(
            VehicleBooking.objects.start(
                self.user, self.vehicle, drive_type=DriveType.objects.sar_drive_type()
            )
        )

    def test_a_drive_with_nothing_out_ends_without_a_checkout(self):
        drive = VehicleBooking.objects.start(
            self.user, self.vehicle, drive_type=DriveType.objects.sar_drive_type()
        )
        drive.end()
        self.assertIsNone(DepotRecord.objects.active().filter(drive_id=drive.pk).first())
        self.assertFalse(checkouts().exists())

    def test_the_equipment_of_a_running_drive_cannot_be_checked_in_yet(self):
        checkout = self.drive_out(end=False)
        self.assertNotIn(
            f'name="checkout" value="{checkout.pk}"',
            self.client.get(reverse("depot:overview")).content.decode(),
        )
        self.client.post(
            reverse("depot:checkin"),
            {"checkout": checkout.pk, "confirm": "true", "pieces": [self.bag.pk]},
        )
        self.assertEqual(self.shelf(), (9, 3))
        self.assertEqual(self.rows(), [checkout])
        checkout.drive.end()
        self.assertContains(
            self.client.get(reverse("depot:overview")),
            f'name="checkout" value="{checkout.pk}"',
        )


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
class DrivePackingTests(DrivingTestCase):
    def test_packing_ignores_a_posted_quantity_and_keeps_contents_unchanged(self):
        content = EquipmentContent.objects.create(piece=self.equipment, item="Battery", amount=7)
        self.start(vehicle=self.vehicle.pk, purpose=DriveType.objects.sar_drive_type().pk)
        response = self.client.post(
            reverse("depot:booking_packing"),
            {
                "packed": [self.equipment.pk],
                f"quantity-{self.equipment.pk}": "99",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            self.checkout_of(VehicleBooking.objects.drive_of(self.user)).items.out().count(), 1
        )
        self.equipment.refresh_from_db()
        content.refresh_from_db()
        self.assertEqual((self.equipment.amount, content.amount), (4, 7))

    def test_too_little_on_the_shelf_is_taken_out_and_reported(self):
        Equipment.objects.filter(pk=self.equipment.pk).update(amount=0)
        self.start(vehicle=self.vehicle.pk, purpose=DriveType.objects.sar_drive_type().pk)
        response = self.check_out()
        self.assertEqual(
            [str(message) for message in get_messages(response.wsgi_request)],
            [],
        )
        self.equipment.refresh_from_db()
        # The checkout is recorded rather than refused, so the amount goes below zero.
        self.assertEqual(self.equipment.amount, -1)
        deviation = Deviation.objects.for_subject(self.equipment).get()
        self.assertIn(self.plan.name, deviation.description)
        checkout = self.checkout_of(VehicleBooking.objects.drive_of(self.user))
        self.assertEqual(list(checkout.linked_deviations()), [deviation])

    def test_a_shortfall_is_its_own_notification_to_switch_off(self):
        assign_perm("deviations.change_deviation", self.user)
        Equipment.objects.filter(pk=self.equipment.pk).update(amount=0)
        self.start(vehicle=self.vehicle.pk, purpose=DriveType.objects.sar_drive_type().pk)
        self.check_out()
        self.assertIn(EquipmentShortfallNotification, list(enabled_notification_types()))
        self.assertTrue(EquipmentShortfallNotification.unsubscribe_allowed)
        slugs = set(Notification.objects.values_list("slug", flat=True))
        self.assertIn("deviations_equipment_shortfall", slugs)
        self.assertNotIn("deviations_new", slugs)
