from django.test import override_settings
from guardian.shortcuts import assign_perm

from ephios.core.models import UserProfile
from ephios_depo.models import DepoRecord
from ephios_resourcekits.models import Equipment
from ephios_vehicles.models import DriveType, Vehicle, VehicleBooking
from tests.conftest import SharedResourceTestCase


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
class BookingPackingTests(SharedResourceTestCase):
    def test_sar_reselection_removes_equipment_from_deselected_plans(self):
        drive = VehicleBooking.objects.start(
            self.user,
            Vehicle.objects.create(name="SAR vehicle"),
            drive_type=DriveType.objects.sar_drive_type(),
        )
        drive.set_plans([self.packing.pk])
        drive.set_plans([])
        self.assertEqual(DepoRecord.objects.packed_ids(drive), set())
        self.assertIsNotNone(drive.vehicle)

    def test_sar_ignores_malformed_plan_and_equipment_ids(self):
        self.client.force_login(self.user)
        drive = VehicleBooking.objects.start(
            self.user,
            Vehicle.objects.create(name="SAR vehicle"),
            drive_type=DriveType.objects.sar_drive_type(),
        )
        self.assertEqual(
            self.client.post(
                "/packing-lists/",
                {
                    "plans": ["invalid", "\u00b2", self.packing.pk],
                },
            ).status_code,
            302,
        )
        self.assertEqual(drive.plan_ids(), [self.packing.pk])
        self.assertEqual(
            self.client.post(
                "/packing-lists/booking/",
                {
                    "packed": ["invalid", "\u00b2", self.equipment.pk],
                },
            ).status_code,
            302,
        )
        self.assertEqual(DepoRecord.objects.packed_ids(drive), {self.equipment.pk})

    def test_a_driver_without_the_right_to_check_out_packs_nothing(self):
        torch = Equipment.objects.create(title="Torch", amount=2, location=self.equipment.location)
        crew = UserProfile.objects.create(email="sar-crew@example.test")
        for permission in (
            "vehicles.add_vehicle_log",
            "resourcekits.view_equipment",
            "resourcekits.view_equipment_list",
        ):
            assign_perm(permission, crew)
        drive = VehicleBooking.objects.start(
            crew,
            Vehicle.objects.create(name="SAR vehicle"),
            drive_type=DriveType.objects.sar_drive_type(),
        )
        drive.set_plans([self.packing.pk])
        self.client.force_login(crew)
        self.assertEqual(self.client.get("/packing-lists/booking/").status_code, 403)
        self.client.post("/packing-lists/booking/", {"packed": [self.equipment.pk, torch.pk]})
        self.assertEqual(DepoRecord.objects.packed_ids(drive), set())
        self.assertEqual(
            [Equipment.objects.get(pk=piece.pk).amount for piece in (self.equipment, torch)],
            [3, 2],
        )

    def test_crew_who_may_check_out_see_and_take_the_other_equipment_they_may_view(self):
        torch = Equipment.objects.create(title="Torch", amount=2, location=self.equipment.location)
        crew = UserProfile.objects.create(email="sar-other@example.test")
        for permission in (
            "vehicles.add_vehicle_log",
            "depo.manage_equipment",
            "resourcekits.view_equipment",
            "resourcekits.view_equipment_list",
        ):
            assign_perm(permission, crew)
        drive = VehicleBooking.objects.start(
            crew,
            Vehicle.objects.create(name="SAR vehicle"),
            drive_type=DriveType.objects.sar_drive_type(),
        )
        drive.set_plans([self.packing.pk])
        self.client.force_login(crew)
        page = self.client.get("/packing-lists/booking/")
        others = page.context["plans"][-1]["sections"][0]["items"]
        self.assertIn(torch, [item.equipment for item in others])
        self.client.post("/packing-lists/booking/", {"packed": [torch.pk]})
        self.assertEqual(DepoRecord.objects.packed_ids(drive), {torch.pk})
        self.assertEqual(Equipment.objects.get(pk=torch.pk).amount, 1)

    def test_viewing_equipment_alone_offers_and_takes_no_other_equipment(self):
        torch = Equipment.objects.create(title="Torch", amount=2, location=self.equipment.location)
        viewer = UserProfile.objects.create(email="sar-viewer@example.test")
        assign_perm("resourcekits.view_equipment", viewer)
        self.client.force_login(viewer)
        self.assertEqual(self.client.get("/packing-lists/booking/").status_code, 403)
        self.client.post("/packing-lists/booking/", {"packed": [torch.pk]})
        self.assertEqual(Equipment.objects.get(pk=torch.pk).amount, 2)

    def test_packing_takes_out_nothing_from_a_list_the_packer_may_not_see(self):
        member = UserProfile.objects.create(email="sar-plan-scope@example.test")
        for permission in ("vehicles.add_vehicle_log", "depo.manage_equipment"):
            assign_perm(permission, member)
        drive = VehicleBooking.objects.start(
            member,
            Vehicle.objects.create(name="SAR vehicle"),
            drive_type=DriveType.objects.sar_drive_type(),
        )
        drive.set_plans([self.packing.pk])
        self.client.force_login(member)
        self.assertEqual(
            self.client.post(
                "/packing-lists/booking/",
                {
                    "packed": [self.equipment.pk],
                },
            ).status_code,
            302,
        )
        self.assertEqual(DepoRecord.objects.packed_ids(drive), set())

    def test_an_empty_piece_is_flagged_unless_its_amount_is_fixed(self):
        self.client.force_login(self.user)
        drive = VehicleBooking.objects.start(
            self.user,
            Vehicle.objects.create(name="SAR vehicle"),
            drive_type=DriveType.objects.sar_drive_type(),
        )
        drive.set_plans([self.packing.pk])
        Equipment.objects.filter(pk=self.equipment.pk).update(amount=0)
        self.assertContains(self.client.get("/packing-lists/booking/"), "Empty / in use")
        Equipment.objects.filter(pk=self.equipment.pk).update(fixed_amount=True)
        self.assertNotContains(self.client.get("/packing-lists/booking/"), "Empty / in use")
