from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError
from django.test import TestCase
from django.utils import timezone
from guardian.shortcuts import assign_perm

from ephios.core.models import UserProfile
from ephios_depot.models import DepotItem, DepotRecord
from ephios_depot.models import Equipment, EquipmentList, EquipmentLocation
from ephios_vehicles.models import Vehicle, VehicleBooking


class DepotCheckoutTests(TestCase):
    def setUp(self):
        self.user = UserProfile.objects.create(email="depot@example.test", display_name="Depot")
        for permission in ("depot.view_equipment", "depot.manage_equipment"):
            assign_perm(permission, self.user)
        shelf = EquipmentLocation.objects.create(name="Store")
        self.radio = Equipment.objects.create(title="Radio", amount=5, location=shelf)
        self.bag = Equipment.objects.create(title="Bag", amount=2, location=shelf)
        self.checkout = DepotRecord.objects.create(
            flow=DepotRecord.Flow.CHECK_OUT, purpose="Kurs", user=self.user
        )

    def take(self, *pieces, checkout=None):
        return (checkout or self.checkout).take(
            self.user, [piece.pk for piece in pieces], EquipmentList.objects.none()
        )

    def amounts(self):
        return {
            piece.title: piece.amount
            for piece in Equipment.objects.filter(pk__in=[self.radio.pk, self.bag.pk])
        }

    def test_taking_puts_one_item_per_piece_on_the_checkout_and_lowers_each_stock_by_one(self):
        self.assertEqual(self.take(self.radio, self.bag), {})
        self.assertEqual(self.amounts(), {"Radio": 4, "Bag": 1})
        self.assertEqual(
            set(self.checkout.items.values_list("equipment_id", "checked_in_at")),
            {(self.radio.pk, None), (self.bag.pk, None)},
        )
        self.assertFalse(self.checkout.items.filter(checked_out_at__isnull=True).exists())
        entry = self.radio.history.get()
        self.assertEqual(
            (entry.actor, entry.quantity_delta, entry.quantity_after, entry.notes),
            (self.user, -1, 4, "Equipment checked out to Kurs (Depot)"),
        )

    def test_a_piece_already_out_on_the_checkout_is_not_taken_twice(self):
        self.take(self.radio)
        self.take(self.radio, self.bag)
        self.assertEqual(self.amounts(), {"Radio": 4, "Bag": 1})
        self.assertEqual(self.checkout.items.count(), 2)

    def bring_back_all(self, checkout):
        for item in list(checkout.items.out()):
            item.bring_back(self.user)

    def test_too_little_on_the_shelf_goes_below_zero_and_reports_the_shortfall(self):
        Equipment.objects.filter(pk=self.radio.pk).update(amount=0)
        self.assertEqual(self.take(self.radio, self.bag), {self.radio.pk: 1})
        self.assertEqual(self.amounts(), {"Radio": -1, "Bag": 1})
        self.assertEqual(
            list(self.checkout.linked_deviations().values_list("title", flat=True)),
            ["Stock short after checkout – Kurs"],
        )

    def test_a_checkout_with_everything_back_takes_nothing_more(self):
        self.take(self.radio)
        self.bring_back_all(self.checkout)
        with self.assertRaises(ValidationError):
            self.take(self.bag)
        self.assertEqual(self.amounts()["Bag"], 2)

    def test_a_user_who_may_not_change_stock_takes_nothing_and_brings_nothing_back(self):
        stranger = UserProfile.objects.create(
            email="stranger@example.test", display_name="Stranger"
        )
        with self.assertRaises(PermissionDenied):
            self.checkout.take(stranger, [self.radio.pk], EquipmentList.objects.none())
        self.assertFalse(self.checkout.items.exists())
        self.assertEqual(self.amounts()["Radio"], 5)
        self.take(self.radio)
        with self.assertRaises(PermissionDenied):
            self.checkout.items.get().bring_back(stranger)
        self.assertEqual((self.checkout.items.out().count(), self.amounts()["Radio"]), (1, 4))

    def test_checking_in_an_item_raises_the_stock_by_one_and_the_checkout_ends_with_its_last_item(
        self,
    ):
        self.take(self.radio, self.bag)
        radio_item, bag_item = (
            self.checkout.items.filter(equipment=piece).get() for piece in (self.radio, self.bag)
        )
        radio_item.bring_back(self.user)
        self.assertEqual(self.amounts(), {"Radio": 5, "Bag": 1})
        self.checkout.refresh_from_db()
        self.assertIsNone(self.checkout.completed_at)
        self.assertEqual(self.checkout.items.filter(checked_in_at__isnull=True).get(), bag_item)
        bag_item.bring_back(self.user)
        self.checkout.refresh_from_db()
        self.assertIsNotNone(self.checkout.completed_at)
        self.assertEqual(self.amounts(), {"Radio": 5, "Bag": 2})

    def test_checking_in_the_same_item_twice_raises_the_stock_once(self):
        self.take(self.radio)
        item = self.checkout.items.get()
        item.bring_back(self.user)
        item.bring_back(self.user)
        self.assertEqual(self.amounts()["Radio"], 5)
        self.assertEqual(self.radio.history.filter(quantity_delta=1).count(), 1)

    def test_checking_in_all_brings_back_every_item_still_out(self):
        self.take(self.radio, self.bag)
        self.checkout.items.filter(equipment=self.radio).get().bring_back(self.user)
        self.bring_back_all(self.checkout)
        self.assertEqual(self.amounts(), {"Radio": 5, "Bag": 2})
        self.assertFalse(self.checkout.items.out().exists())

    def test_a_piece_can_be_taken_again_after_it_came_back(self):
        self.take(self.radio)
        self.bring_back_all(self.checkout)
        other = DepotRecord.objects.create(
            flow=DepotRecord.Flow.CHECK_OUT, purpose="Again", user=self.user
        )
        self.take(self.radio, checkout=other)
        self.assertEqual(self.amounts()["Radio"], 4)

    def test_a_drives_equipment_is_checked_in_once_the_drive_has_ended(self):
        vehicle = Vehicle.objects.create(name="Rescue 1", mileage=1000)
        drive = VehicleBooking.objects.create(
            vehicle=vehicle, current_driver=self.user, purpose="AKSJON"
        )
        checkout = DepotRecord.objects.open_for_drive(self.user, drive)
        self.assertEqual(
            (checkout.purpose, checkout.drive, checkout.responsible), ("AKSJON", drive, self.user)
        )
        self.assertEqual(DepotRecord.objects.open_for_drive(self.user, drive), checkout)
        self.take(self.radio, checkout=checkout)
        with self.assertRaisesMessage(
            ValidationError, "Check the equipment in once the drive has ended."
        ):
            self.bring_back_all(checkout)
        self.assertEqual(self.amounts()["Radio"], 4)
        VehicleBooking.objects.filter(pk=drive.pk).update(closed_at=timezone.now())
        self.bring_back_all(checkout)
        self.assertEqual(self.amounts()["Radio"], 5)

    def test_a_private_car_drive_names_its_check_out_after_what_it_drives_for(self):
        drive = VehicleBooking.objects.create(current_driver=self.user, location="2" * 150)
        checkout = DepotRecord.objects.open_for_drive(self.user, drive)
        self.assertEqual(checkout.purpose, "2" * 100)

    def test_a_control_covers_each_piece_with_one_plain_item(self):
        run = DepotRecord.objects.start_run(
            self.user, DepotRecord.Flow.CONTROL, [self.radio, self.bag]
        )
        self.assertEqual((run.flow, run.user, run.completed_at), ("control", self.user, None))
        self.assertEqual(
            set(run.items.values_list("equipment_id", "returns")),
            {(self.radio.pk, None), (self.bag.pk, None)},
        )
        self.assertEqual(self.amounts(), {"Radio": 5, "Bag": 2})

    def test_a_user_has_one_open_run_per_flow_but_several_maintenances(self):
        DepotRecord.objects.start_run(self.user, DepotRecord.Flow.MAINTENANCE, [self.radio])
        DepotRecord.objects.start_run(self.user, DepotRecord.Flow.CONTROL, [self.radio])
        DepotRecord.objects.start_run(self.user, DepotRecord.Flow.MAINTENANCE, [self.bag])
        with self.assertRaises(IntegrityError):
            DepotRecord.objects.start_run(self.user, DepotRecord.Flow.CONTROL, [self.bag])
        self.assertEqual(DepotRecord.objects.filter(flow=DepotRecord.Flow.MAINTENANCE).count(), 2)
        self.assertEqual(DepotItem.objects.filter(record__flow=DepotRecord.Flow.CONTROL).count(), 1)

    def test_a_check_in_returns_each_item_still_out_on_its_checkouts_and_counts_the_other_pieces(
        self,
    ):
        lamp = Equipment.objects.create(title="Lamp", amount=1, location=self.radio.location)
        other = DepotRecord.objects.create(
            flow=DepotRecord.Flow.CHECK_OUT, purpose="Again", user=self.user
        )
        self.take(self.radio, self.bag)
        self.take(self.radio, checkout=other)
        radio_item, bag_item = (
            self.checkout.items.filter(equipment=piece).get() for piece in (self.radio, self.bag)
        )
        other_item = other.items.get()
        run = DepotRecord.objects.start_run(
            self.user,
            DepotRecord.Flow.CHECK_IN,
            Equipment.objects.all(),
            [self.checkout.pk, other.pk],
        )
        self.assertEqual(
            set(run.items.values_list("equipment_id", "returns")),
            {
                (self.radio.pk, radio_item.pk),
                (self.radio.pk, other_item.pk),
                (self.bag.pk, bag_item.pk),
                (lamp.pk, None),
            },
        )
        self.assertEqual(set(run.returning()), {radio_item, other_item, bag_item})
        for item in list(run.returning()):
            item.bring_back(self.user)
        self.assertFalse(run.returning().exists())
        self.assertEqual(self.amounts(), {"Radio": 5, "Bag": 2})

    def test_a_check_in_only_returns_the_checkouts_it_was_given(self):
        other = DepotRecord.objects.create(
            flow=DepotRecord.Flow.CHECK_OUT, purpose="Again", user=self.user
        )
        self.take(self.radio, self.bag)
        self.take(self.radio, checkout=other)
        run = DepotRecord.objects.start_run(
            self.user, DepotRecord.Flow.CHECK_IN, [self.radio, self.bag], [other.pk]
        )
        self.assertEqual(
            set(run.items.values_list("equipment_id", "returns")),
            {(self.radio.pk, other.items.get().pk), (self.bag.pk, None)},
        )
        self.assertEqual(list(run.returning()), [other.items.get()])
