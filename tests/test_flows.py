from django.test import override_settings
from django.urls import reverse
from dynamic_preferences.registries import global_preferences_registry

from ephios_depot.models import DepotRecord
from ephios_depot.models import Equipment
from ephios_vehicles.models import DriveType, VehicleBooking
from tests.conftest import LOCAL_PLUGINS, DrivingTestCase, only

WITHOUT_DEPOT = [module for module in LOCAL_PLUGINS if module != "ephios_depot"]


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
class PackingFlowTests(DrivingTestCase):
    def setUp(self):
        super().setUp()
        preferences = global_preferences_registry.manager()
        self.addCleanup(
            preferences.__setitem__,
            "general__enabled_plugins",
            preferences["general__enabled_plugins"],
        )

    def shelf(self):
        return Equipment.objects.get(pk=self.equipment.pk).amount

    def owned(self):
        return Equipment.objects.get(pk=self.equipment.pk).owned_amount

    def test_a_sar_drive_starts_packs_ends_and_comes_back_through_the_same_pages(self):
        self.assertEqual(
            self.start(
                vehicle=self.vehicle.pk, purpose=DriveType.objects.sar_drive_type().pk
            ).status_code,
            302,
        )
        picking = self.client.get("/packing-lists/")
        self.assertContains(picking, 'name="plans"')
        self.assertNotContains(picking, reverse("depot:equipmentlist_create"))
        self.assertRedirects(
            self.client.post("/packing-lists/", {"plans": [self.plan.pk]}),
            "/packing-lists/booking/",
            fetch_redirect_response=False,
        )
        drive = VehicleBooking.objects.drive_of(self.user)
        self.assertEqual(self.client.get("/packing-lists/").context["drive_plans"], [self.plan.pk])
        packing = self.client.get("/packing-lists/booking/")
        self.assertTemplateUsed(packing, "depot/booking_packing.html")
        self.assertNotContains(packing, "nav-item active")
        self.assertContains(packing, self.equipment.title)
        self.assertRedirects(
            self.client.post("/packing-lists/booking/", {"packed": [self.equipment.pk]}),
            reverse("vehicles:vehicle_list"),
            fetch_redirect_response=False,
        )
        checkout = DepotRecord.objects.get(drive_id=drive.pk)
        self.assertEqual(DepotRecord.objects.packed_ids(drive), {self.equipment.pk})
        self.assertEqual((self.shelf(), self.owned()), (4, 5))
        self.assertEqual(self.end(mileage=1050, fuel=70).status_code, 302)
        self.assertEqual(checkout.items.out().count(), 1)
        self.check_in(checkout)
        self.assertEqual(self.shelf(), 5)
        self.assertFalse(checkout.items.out().exists())

    def test_a_checkout_by_hand_picks_packs_and_is_checked_back_in(self):
        self.assertRedirects(
            self.client.post(
                reverse("depot:checkout_start"), {"purpose": "other", "other_purpose": "Kurs"}
            ),
            "/packing-lists/checkout/",
            fetch_redirect_response=False,
        )
        self.assertContains(self.client.get(reverse("depot:checkout_start")), "nav-item active")
        picking = self.client.get("/packing-lists/checkout/")
        self.assertContains(picking, 'name="plans"')
        self.assertNotContains(picking, "nav-item active")
        self.assertContains(picking, f'href="{reverse("depot:checkout_start")}">Back</a>')
        self.assertRedirects(
            self.client.post("/packing-lists/checkout/", {"plans": [self.plan.pk]}),
            "/packing-lists/checkout/booking/",
            fetch_redirect_response=False,
        )
        packing = self.client.get("/packing-lists/checkout/booking/")
        self.assertNotContains(packing, "nav-item active")
        self.assertContains(packing, f'href="{reverse("depot:checkout_packing_list")}">Back</a>')
        self.assertRedirects(
            self.client.post("/packing-lists/checkout/booking/", {"packed": [self.equipment.pk]}),
            reverse("depot:index"),
            fetch_redirect_response=False,
        )
        checkout = DepotRecord.objects.get(flow=DepotRecord.Flow.CHECK_OUT)
        self.assertEqual((checkout.purpose, checkout.drive), ("Kurs", None))
        self.assertEqual((self.shelf(), self.owned()), (4, 5))
        self.check_in(checkout)
        self.assertEqual(self.shelf(), 5)

    def test_without_depot_a_sar_drive_has_no_packing_step_and_writes_no_checkout(self):
        preferences = global_preferences_registry.manager()
        preferences["general__enabled_plugins"] = WITHOUT_DEPOT
        self.assertRedirects(
            self.start(vehicle=self.vehicle.pk, purpose=DriveType.objects.sar_drive_type().pk),
            reverse("vehicles:vehicle_list"),
            fetch_redirect_response=False,
        )
        page = self.client.get("/packing-lists/")
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'name="plans"')
        self.assertContains(page, self.plan.name)
        self.assertEqual(
            self.client.post("/packing-lists/", {"plans": [self.plan.pk]}).status_code, 405
        )
        self.assertEqual(VehicleBooking.objects.drive_of(self.user).plan_ids(), [])
        self.assertRedirects(
            self.end(), reverse("vehicles:vehicle_list"), fetch_redirect_response=False
        )
        self.assertFalse(DepotRecord.objects.exists())
        self.assertEqual(self.shelf(), 5)

    def test_without_depot_the_equipment_still_owns_the_pieces_out(self):
        self.start(vehicle=self.vehicle.pk, purpose=DriveType.objects.sar_drive_type().pk)
        self.check_out()
        self.assertEqual((self.shelf(), self.owned()), (4, 5))
        with only(*WITHOUT_DEPOT):
            self.assertEqual(self.owned(), 5)
            self.assertEqual(
                self.client.get(reverse("depot:equipment_list")).status_code, 200
            )
