from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from django.core.exceptions import PermissionDenied
from django.db import connections
from django.test import Client, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import reverse
from dynamic_preferences.registries import global_preferences_registry
from guardian.shortcuts import assign_perm, remove_perm

from ephios.core.models import UserProfile
from ephios_depot.models import DepotItem, DepotOrder, DepotRecord
from ephios_deviations.models import Deviation
from ephios_depot.models import (
    Equipment,
    EquipmentList,
    EquipmentListItem,
    EquipmentLocation,
)
from ephios_vehicles.models import DriveType, Vehicle, VehicleBooking
from tests.conftest import (
    CheckoutTestCase,
    checkouts,
    runs,
    scheduled,
    set_schedule,
)


def start_sar(driver, vehicle):
    return VehicleBooking.objects.start(
        driver, vehicle, drive_type=DriveType.objects.sar_drive_type()
    )


PROFILES = {
    "driver": (
        "vehicles.view_vehicle",
        "vehicles.add_vehicle_log",
        "depot.manage_equipment",
        "depot.view_equipment",
        "depot.change_equipment",
        "depot.view_equipment_list",
    ),
    "depot": (
        "depot.manage_equipment",
        "depot.view_equipment",
        "depot.change_equipment",
        "depot.view_equipment_list",
    ),
    "crew": (
        "vehicles.view_vehicle",
        "vehicles.add_vehicle_log",
        "depot.manage_equipment",
        "depot.view_equipment",
        "depot.view_equipment_list",
    ),
    "counter": (
        "depot.manage_equipment",
        "depot.view_equipment",
    ),
    "viewer": ("depot.view_equipment", "depot.view_equipment_list"),
    "receiver": ("depot.receive_equipment_order",),
}


def profile(name, email=None):
    """A member holding one role's permissions."""
    person = UserProfile.objects.create(email=email or f"{name}@example.test", display_name=name)
    for permission in PROFILES[name]:
        assign_perm(permission, person)
    return person


def check_in_as(client, checkout):
    client.post(
        reverse("depot:checkin"),
        {
            "checkout": [checkout.pk],
            "confirm": "true",
            "pieces": list(checkout.items.out().values_list("equipment", flat=True)),
        },
    )
    run = DepotRecord.objects.get(
        flow="check_in", completed_at=None, user_id=client.session["_auth_user_id"]
    )
    client.post(
        reverse("depot:checkin_control", args=[run.pk]),
        {"ok": [piece.pk for piece in run.equipment.all()]},
    )
    return client.post(reverse("depot:checkin_control_summary", args=[run.pk]))


def assert_ledger(test, piece, initial):
    piece.refresh_from_db()
    stock = piece.history.all()
    test.assertEqual(piece.amount, initial + sum(stock.values_list("quantity_delta", flat=True)))
    if stock.exists():
        test.assertEqual(stock.first().quantity_after, piece.amount)


class ProfileTests(CheckoutTestCase):
    """Each role does only what it may, and the shelf stays right whoever does it."""

    def as_(self, person):
        client = Client()
        client.force_login(person)
        return client

    def test_a_driver_takes_equipment_out_and_checks_their_own_equipment_back_in(self):
        driver = profile("driver")
        client = self.as_(driver)
        start_sar(driver, self.vehicle)
        client.post(reverse("depot:booking_packing"), {"packed": [self.bag.pk]})
        drive = VehicleBooking.objects.drive_of(driver)
        drive.end()
        checkout = DepotRecord.objects.active().filter(drive_id=drive.pk).first()
        self.assertEqual(self.shelf(), (9, 4))
        self.assertEqual(client.get(reverse("depot:overview")).status_code, 200)
        self.assertEqual(client.get(self.detail(checkout)).status_code, 200)
        self.assertEqual(self.shelf(), (9, 4))
        check_in_as(client, checkout)
        self.assertEqual(self.shelf(), (10, 4))
        self.assertEqual(self.bag.history.first().actor, driver)

    def test_a_crew_member_takes_listed_and_other_visible_pieces_without_the_right_to_change(
        self,
    ):
        crew = profile("crew")
        plan = EquipmentList.objects.create(name="Aksjon", kind=EquipmentList.PACKING)
        EquipmentListItem.objects.create(equipment_list=plan, equipment=self.bag)
        drive = start_sar(crew, self.vehicle)
        drive.set_plans([plan.pk])
        DepotRecord.objects.set_packed(drive, [self.bag.pk, self.stretcher.pk])
        self.assertEqual(self.shelf(), (9, 3))
        self.assertEqual(self.bag.history.first().actor, crew)

    def test_a_driver_who_may_no_longer_check_out_takes_nothing_even_off_the_lists(self):
        crew = profile("crew")
        plan = EquipmentList.objects.create(name="Aksjon", kind=EquipmentList.PACKING)
        EquipmentListItem.objects.create(equipment_list=plan, equipment=self.bag)
        drive = start_sar(crew, self.vehicle)
        drive.set_plans([plan.pk])
        remove_perm("depot.manage_equipment", crew)
        drive = VehicleBooking.objects.get(pk=drive.pk)
        with self.assertRaises(PermissionDenied):
            DepotRecord.objects.set_packed(drive, [self.bag.pk])
        self.assertEqual(self.shelf(), (10, 4))

    def test_a_crew_member_packing_the_last_piece_twice_takes_it_once_and_it_is_reported_short(
        self,
    ):
        crew = profile("crew")
        plan = EquipmentList.objects.create(name="Aksjon", kind=EquipmentList.PACKING)
        EquipmentListItem.objects.create(equipment_list=plan, equipment=self.stretcher)
        Equipment.objects.filter(pk=self.stretcher.pk).update(amount=0)
        drive = start_sar(crew, self.vehicle)
        drive.set_plans([plan.pk])
        for __ in range(2):
            DepotRecord.objects.set_packed(drive, [self.stretcher.pk])
        self.assertEqual(self.shelf(), (10, -1))
        self.assertEqual(Deviation.objects.count(), 1)

    def test_someone_who_may_only_look_moves_nothing(self):
        client = self.as_(profile("viewer"))
        self.assertEqual(
            client.post(
                reverse("depot:checkout_start"), {"purpose": "other", "other_purpose": "x"}
            ).status_code,
            403,
        )
        self.assertEqual(
            client.post(reverse("depot:booking_packing"), {"packed": [self.bag.pk]}).status_code,
            403,
        )
        self.assertEqual(self.shelf(), (10, 4))

    def test_a_counter_who_may_not_change_stock_checks_someone_elses_equipment_in(self):
        checkout = self.drive_out()
        client = self.as_(profile("counter"))
        response = check_in_as(client, checkout)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.shelf(), (10, 4))
        self.assertFalse(checkout.items.out().exists())

    def test_a_counter_writes_off_a_piece_that_did_not_come_back(self):
        checkout = self.drive_out()
        counter = profile("counter")
        checkout.items.filter(equipment=self.bag).get().bring_back(counter, lost=True)
        self.assertEqual(self.shelf(), (9, 3))
        self.assertFalse(checkout.items.out().filter(equipment=self.bag).exists())
        self.assertEqual(self.bag.history.first().actor, counter)

    def test_a_check_in_never_moves_the_next_due(self):
        set_schedule(self.bag, enabled=True)
        checkout = self.drive_out()
        check_in_as(self.as_(profile("counter")), checkout)
        self.bag.refresh_from_db()
        self.assertIsNone(scheduled(self.bag).next_due)

    def sar_checkout(self, driver):
        plan, __ = EquipmentList.objects.get_or_create(name="Aksjon", kind=EquipmentList.PACKING)
        EquipmentListItem.objects.get_or_create(equipment_list=plan, equipment=self.bag)
        drive = start_sar(driver, self.vehicle)
        drive.set_plans([plan.pk])
        DepotRecord.objects.set_packed(drive, [self.bag.pk])
        drive.end()
        return DepotRecord.objects.active().filter(drive_id=drive.pk).first()

    def beaten_to_it(self, driver):
        """The driver starts checking their SAR equipment in, and a counter checks it in first."""
        checkout = self.sar_checkout(driver)
        client = self.as_(driver)
        client.post(
            reverse("depot:checkin"),
            {"checkout": [checkout.pk], "confirm": "true", "pieces": [self.bag.pk]},
        )
        mine = DepotRecord.objects.get(flow="check_in", user=driver, completed_at=None)
        check_in_as(self.as_(profile("counter")), checkout)
        return client, mine

    def test_an_owners_check_in_emptied_by_someone_else_never_blocks_their_next_check_in(self):
        driver = profile("crew")
        client, mine = self.beaten_to_it(driver)
        self.assertEqual(self.shelf(), (10, 4))
        self.assertFalse(mine.items.exists())
        page = reverse("depot:checkin_control", args=[mine.pk])
        self.assertEqual(client.get(page).status_code, 200)
        second = self.sar_checkout(driver)
        hand_off = client.get(reverse("depot:checkin"), {"checkout": second.pk})
        self.assertEqual(hand_off.status_code, 200)
        check_in_as(client, second)
        self.assertFalse(DepotRecord.objects.filter(pk=mine.pk).exists())
        self.assertEqual(self.shelf(), (10, 4))

    def test_an_owner_completes_their_emptied_check_in(self):
        client, mine = self.beaten_to_it(profile("crew"))
        summary = reverse("depot:checkin_control_summary", args=[mine.pk])
        self.assertEqual(client.post(summary).status_code, 302)
        mine.refresh_from_db()
        self.assertIsNotNone(mine.completed_at)
        self.assertEqual(self.shelf(), (10, 4))

    def test_an_emptied_check_in_holding_a_deviation_waits_for_its_owner(self):
        driver = profile("crew")
        client, mine = self.beaten_to_it(driver)
        deviation = Deviation.objects.create(
            title="Torn bag",
            description="Seen",
            submitter_email=driver.email,
            subject=self.bag,
            status=Deviation.Statuses.DRAFT,
        )
        mine.link_deviation(deviation, equipment=self.bag)
        second = self.sar_checkout(driver)
        page = reverse("depot:checkin_control", args=[mine.pk])
        self.assertRedirects(client.get(reverse("depot:checkin"), {"checkout": second.pk}), page)
        client.post(reverse("depot:checkin_control_summary", args=[mine.pk]))
        deviation.refresh_from_db()
        self.assertEqual(deviation.status, Deviation.Statuses.REPORTED)
        check_in_as(client, second)
        self.assertEqual(self.shelf(), (10, 4))

    def test_starting_a_check_in_leaves_someone_elses_empty_one_alone(self):
        theirs = DepotRecord.objects.create(user=profile("crew"), flow=DepotRecord.Flow.CHECK_IN)
        check_in_as(self.as_(profile("counter")), self.drive_out())
        self.assertTrue(DepotRecord.objects.filter(pk=theirs.pk).exists())

    def test_someone_who_is_neither_owner_nor_counter_cannot_check_equipment_in(self):
        checkout = self.drive_out()
        with self.assertRaises(PermissionDenied):
            checkout.items.filter(equipment=self.bag).get().bring_back(profile("viewer"))
        self.assertEqual(self.shelf(), (9, 3))

    def test_a_receiver_records_the_delivery_and_nothing_else(self):
        run = DepotRecord.objects.create(
            user=self.user,
            order_items=[{"id": str(self.bag.pk), "title": "Akuttsekk", "reason": "2"}],
        )
        DepotItem.objects.create(record=run, equipment=self.bag)
        order = run.create_equipment_order(self.user)
        order.decide(self.user, approved=True, positions=range(len(order.lines)))
        client = self.as_(profile("receiver"))
        self.assertEqual(client.post(reverse("depot:checkin"), {}).status_code, 403)
        before = self.shelf()
        client.post(reverse("depot:equipment_order_detail", args=[order.pk]), {"line": ["0"]})
        order.refresh_from_db()
        self.assertEqual(order.status, DepotOrder.Status.RECEIVED)
        self.assertEqual(self.shelf(), before)
        assert_ledger(self, self.bag, 10)


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
@skipUnlessDBFeature("has_select_for_update")
class SimultaneousTests(TransactionTestCase):
    """Two people press the button at the same moment; the shelf must still add up."""

    def setUp(self):
        self.location = EquipmentLocation.objects.create(name="B1")
        self.bag = Equipment.objects.create(title="Akuttsekk", location=self.location, amount=10)
        self.stretcher = Equipment.objects.create(title="Baare", location=self.location, amount=1)
        sar = DriveType.objects.create(name="AKSJON", driving=True)
        global_preferences_registry.manager()["internal__vehicles_sar_drive_type"] = str(sar.pk)

    def at_once(self, *actions):
        barrier = Barrier(len(actions))

        def run(action):
            try:
                barrier.wait(timeout=10)
                return action()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(actions)) as executor:
            return [
                future.result(timeout=30) for future in [executor.submit(run, a) for a in actions]
            ]

    def client_for(self, person):
        client = Client()
        client.force_login(person)
        return client

    def shelf(self):
        self.bag.refresh_from_db()
        self.stretcher.refresh_from_db()
        return self.bag.amount, self.stretcher.amount

    def drive_out(self, driver, vehicle_name, *pieces):
        drive = start_sar(driver, Vehicle.objects.create(name=vehicle_name))
        DepotRecord.objects.set_packed(drive, [piece.pk for piece in pieces])
        drive.end()
        return DepotRecord.objects.active().filter(drive_id=drive.pk).first()

    def test_a_driver_double_tapping_save_takes_the_equipment_once(self):
        driver = profile("driver")
        start_sar(driver, Vehicle.objects.create(name="R1"))
        clients = [self.client_for(driver) for __ in range(2)]
        self.at_once(
            *(
                lambda c=c: c.post(reverse("depot:booking_packing"), {"packed": [self.bag.pk]})
                for c in clients
            )
        )
        self.assertEqual(self.shelf(), (9, 1))
        self.assertEqual(DepotItem.objects.out().count(), 1)
        assert_ledger(self, self.bag, 10)

    def test_a_depot_member_double_tapping_a_hand_checkout_takes_it_once(self):
        depot = profile("depot")
        first = self.client_for(depot)
        first.post(reverse("depot:checkout_start"), {"purpose": "other", "other_purpose": "Kurs"})
        second = Client()
        second.cookies.load({name: morsel.value for name, morsel in first.cookies.items()})
        url = reverse("depot:checkout_booking_packing")
        self.at_once(*(lambda c=c: c.post(url, {"packed": [self.bag.pk]}) for c in (first, second)))
        self.assertEqual(checkouts().count(), 1)
        self.assertEqual(self.shelf(), (9, 1))
        assert_ledger(self, self.bag, 10)

    def test_two_drivers_taking_the_last_stretcher_are_both_recorded(self):
        drivers = [profile("driver", f"driver{n}@example.test") for n in range(2)]
        for n, driver in enumerate(drivers):
            start_sar(driver, Vehicle.objects.create(name=f"R{n}"))
        clients = [self.client_for(driver) for driver in drivers]
        self.at_once(
            *(
                lambda c=c: c.post(reverse("depot:booking_packing"), {"packed": [self.stretcher.pk]})
                for c in clients
            )
        )
        self.assertEqual(self.shelf(), (10, -1))
        self.assertEqual(DepotItem.objects.out().filter(equipment=self.stretcher).count(), 2)
        self.assertEqual(Deviation.objects.filter(title__startswith="Stock short").count(), 1)
        assert_ledger(self, self.stretcher, 1)

    def test_two_depot_members_checking_in_one_checkout_return_it_once(self):
        checkout = self.drive_out(profile("driver"), "R1", self.bag, self.stretcher)
        members = [profile("depot", f"depot{n}@example.test") for n in range(2)]
        clients = [self.client_for(member) for member in members]
        for client in clients:
            client.post(
                reverse("depot:checkin"),
                {
                    "checkout": [checkout.pk],
                    "confirm": "true",
                    "pieces": [self.bag.pk, self.stretcher.pk],
                },
            )
        started = list(runs().filter(completed_at=None).order_by("user_id"))
        self.assertEqual(len(started), 2)
        for client, run in zip(clients, started):
            client.post(
                reverse("depot:checkin_control", args=[run.pk]),
                {"ok": [self.bag.pk, self.stretcher.pk]},
            )
        self.at_once(
            *(
                lambda c=c, r=r: c.post(reverse("depot:checkin_control_summary", args=[r.pk]))
                for c, r in zip(clients, started)
            )
        )
        self.assertEqual(self.shelf(), (10, 1))
        self.assertFalse(DepotItem.objects.out().exists())
        self.assertEqual(runs().filter(completed_at__isnull=False).count(), 2)
        assert_ledger(self, self.bag, 10)
        assert_ledger(self, self.stretcher, 1)

    def test_an_amount_edit_and_a_checkout_at_the_same_time_both_count(self):
        admin = UserProfile.objects.create(
            email="admin@example.test", display_name="Admin", is_superuser=True
        )
        driver = profile("driver")
        start_sar(driver, Vehicle.objects.create(name="R1"))
        editor, packer = self.client_for(admin), self.client_for(driver)
        edit = reverse("depot:equipment_edit", args=[self.bag.pk])
        form = {
            "title": "Akuttsekk",
            "location": self.location.pk,
            "amount": 15,
            "initial-amount": 10,
            "min_amount": "",
            "next_due": "",
            "contents-TOTAL_FORMS": 0,
            "contents-INITIAL_FORMS": 0,
        }
        edited, __ = self.at_once(
            lambda: editor.post(edit, form),
            lambda: packer.post(reverse("depot:booking_packing"), {"packed": [self.bag.pk]}),
        )
        self.bag.refresh_from_db()
        self.assertIn(self.bag.amount, {14, 9}, "the edit either counted from 10 or was refused")
        if edited.status_code == 200:
            self.assertTrue(edited.context["form"].errors["amount"])
        assert_ledger(self, self.bag, 10)

    def test_a_delivery_and_a_check_in_at_the_same_time_both_count(self):
        checkout = self.drive_out(profile("driver"), "R1", self.bag)
        run = DepotRecord.objects.create(
            user=profile("depot", "orderer@example.test"),
            order_items=[{"id": str(self.bag.pk), "title": "Akuttsekk", "reason": "3"}],
        )
        DepotItem.objects.create(record=run, equipment=self.bag)
        order = run.create_equipment_order(run.user)
        admin = UserProfile.objects.create(
            email="admin@example.test", display_name="Admin", is_superuser=True
        )
        order.decide(admin, approved=True, positions=range(len(order.lines)))
        depot = self.client_for(profile("depot"))
        depot.post(
            reverse("depot:checkin"),
            {"checkout": [checkout.pk], "confirm": "true", "pieces": [self.bag.pk]},
        )
        check = runs().get(flow="check_in", completed_at=None)
        depot.post(reverse("depot:checkin_control", args=[check.pk]), {"ok": [self.bag.pk]})
        receiver = self.client_for(profile("receiver"))
        self.at_once(
            lambda: depot.post(reverse("depot:checkin_control_summary", args=[check.pk])),
            lambda: receiver.post(
                reverse("depot:equipment_order_detail", args=[order.pk]),
                {"line": ["0"]},
            ),
        )
        check.refresh_from_db()
        self.bag.refresh_from_db()
        # A delivery moves no stock, so only the check in changes the shelf.
        self.assertEqual(self.bag.amount, 10 if check.completed_at else 9)
        assert_ledger(self, self.bag, 10)

    def test_a_hand_checkout_and_a_drive_taking_the_same_piece_are_both_recorded(self):
        depot, driver = profile("depot"), profile("driver")
        start_sar(driver, Vehicle.objects.create(name="R1"))
        hand = self.client_for(depot)
        hand.post(reverse("depot:checkout_start"), {"purpose": "other", "other_purpose": "Kurs"})
        packer = self.client_for(driver)
        self.at_once(
            lambda: hand.post(
                reverse("depot:checkout_booking_packing"), {"packed": [self.stretcher.pk]}
            ),
            lambda: packer.post(reverse("depot:booking_packing"), {"packed": [self.stretcher.pk]}),
        )
        self.assertEqual(self.shelf(), (10, -1))
        self.assertEqual(checkouts().count(), 2)
        assert_ledger(self, self.stretcher, 1)
