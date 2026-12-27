import re
from datetime import date

from django.urls import reverse
from django.utils.formats import date_format

from ephios_depot.models import DepotRecord
from ephios_depot.templatetags.depot_extras import checkout_tooltip
from ephios_depot.models import (
    Equipment,
    EquipmentContent,
    EquipmentList,
    EquipmentListItem,
)
from ephios_vehicles.models import DriveType, VehicleBooking
from tests.conftest import CheckoutTestCase, checkouts, runs


class EquipmentInUseTests(CheckoutTestCase):
    def test_equipment_in_use_is_one_row_per_checkout_for_drives_and_hand_checkouts_alike(self):
        by_drive = self.drive_out()
        self.by_hand(self.bag)
        by_hand = checkouts().get(drive_id=None)
        self.assertEqual(self.rows(), [by_hand, by_drive])

    def test_the_equipment_board_reads_purpose_responsible_assigned_to_and_action_with_a_check_in_button(
        self,
    ):
        running = self.drive_out(end=False)
        self.by_hand(self.bag, purpose="Kurs")
        by_hand = checkouts().get(drive_id=None)
        ended = DepotRecord.objects.create(flow="check_out", purpose="Aksjon", user=self.user)
        page = self.client.get(reverse("depot:overview"))
        listed = page.content.decode().split("<main")[1]
        self.assertTrue(
            listed.index("Depot Control</h1>")
            < listed.index("<span>Check out equipment</span></a>")
            < listed.index("<span>Check in equipment</span></button>")
            < listed.index(f'id="piece-{running.pk}"')
        )
        self.assertIn('<button type="submit" class="btn btn-secondary ', listed)
        self.assertNotIn("Akuttsekk", re.sub(r'title="[^"]*"', "", listed))
        for checkout, purpose in ((running, "SAR MISSION"), (by_hand, "Kurs")):
            self.assertIn(f'href="{self.detail(checkout)}"', listed)
            self.assertIn(f'<h5 class="mb-0 text-break">{purpose}</h5>', listed)
        self.assertIn("SAR vehicle", listed)
        self.assertIn('aria-label="Checked out"', listed)
        self.assertNotIn(">Status<", listed)
        self.assertNotIn("Drive running", listed)
        self.assertEqual(listed.count('name="checkout"'), 2)
        for checkout in (by_hand, ended):
            self.assertIn(
                f'<input name="checkout" value="{checkout.pk}" type="checkbox" class="cb-element"',
                listed,
            )
        self.assertNotIn(f'name="checkout" value="{running.pk}"', listed)
        self.assertNotRegex(listed, r">(Kurs|SAR MISSION) \d+<")
        self.assertEqual(ended.items.count(), 0)

    def test_the_checkout_page_lists_its_equipment_without_redundant_actions(self):
        checkout = self.drive_out()
        page = self.client.get(self.detail(checkout))
        self.assertTemplateUsed(page, "depot/checkout_detail.html")
        html = page.content.decode()
        cards = re.findall(r'<div id="piece-\d+" class="card h-100">', html)
        self.assertEqual(len(cards), 2)
        self.assertIn("Akuttsekk", html)
        self.assertIn("Baare", html)
        self.assertContains(page, 'class="btn btn-secondary action-navigate-back')
        content = html.split("<main")[1].split("</main>")[0]
        self.assertNotIn(f'action="{reverse("depot:checkin")}"', html)
        self.assertNotIn("Check in", content)
        self.assertNotIn("Add equipment", content)

    def test_overview_tooltip_lists_every_counted_piece_without_queries_per_row(self):
        checkout = self.drive_out()
        checkout.items.filter(equipment=self.bag).get().bring_back(self.user)
        row = self.rows()[0]
        self.assertEqual((row.returned, row.total), (1, 2))
        with self.assertNumQueries(0):
            self.assertEqual(checkout_tooltip(row), "<div>B1 Baare</div><div>B1 Akuttsekk</div>")

    def test_check_in_on_the_board_only_picks_the_row_and_start_control_starts_the_check_in(self):
        checkout = self.drive_out()
        board = self.client.get(reverse("depot:overview")).content.decode()
        self.assertIn(
            f'<form id="check-in" method="post" action="{reverse("depot:checkin")}"><input type="hidden" name="csrfmiddlewaretoken"',
            board,
        )
        start = self.client.post(reverse("depot:checkin"), {"checkout": checkout.pk})
        self.assertContains(start, f'<input type="hidden" name="checkout" value="{checkout.pk}">')
        self.assertEqual(start.context["form"].initial, {})
        self.assertEqual(start.context["equipment"], [self.bag, self.stretcher])
        self.assertContains(
            start,
            '<button type="submit" name="confirm" value="true" class="btn btn-primary float-end">Next</button>',
            html=True,
        )
        self.assertEqual(self.shelf(), (9, 3))
        self.check_in(checkout)
        self.assertEqual(self.shelf(), (10, 4))
        self.assertEqual(self.rows(), [])

    def test_an_ordinary_control_does_not_replace_maintenance_permission(self):
        crew = self.member()
        self.client.force_login(crew)
        self.assertEqual(self.client.get(reverse("depot:index")).status_code, 403)
        control = DepotRecord.objects.create(user=crew)
        self.assertEqual(self.client.get(reverse("depot:index")).status_code, 403)
        self.assertEqual(
            self.client.get(reverse("depot:control", args=[control.pk])).status_code, 403
        )

    def packing_plan(self):
        """Samband takes the bag with 2 of the register's 6 radios and the torch with nothing in it."""
        radio = EquipmentContent.objects.create(piece=self.bag, item="Radio", amount=6)
        EquipmentContent.objects.create(piece=self.stretcher, item="Pledd", amount=None)
        self.torch = Equipment.objects.create(title="Lykt", location=self.location, amount=5)
        EquipmentContent.objects.create(piece=self.torch, item="Batteri", amount=4)
        plan = EquipmentList.objects.create(name="Samband", kind=EquipmentList.PACKING)
        EquipmentListItem.objects.create(
            equipment_list=plan,
            equipment=self.bag,
            contents=[{"id": radio.pk, "item": "Radio", "amount": "2"}],
        )
        EquipmentListItem.objects.create(equipment_list=plan, equipment=self.torch)
        return plan

    def contents_shown(self, checkout):
        html = self.client.get(self.detail(checkout)).content.decode()
        return html.split("<main")[1]

    def assert_shows_the_plan(self, checkout):
        table = self.contents_shown(checkout)
        self.assertIn("Radio × 2", table)
        self.assertNotIn("Radio × 6", table)
        self.assertNotIn("Batteri", table)
        self.assertIn(">Pledd</span>", table)

    def test_a_drive_checkout_shows_the_contents_its_packing_plan_chose(self):
        plan = self.packing_plan()
        drive = VehicleBooking.objects.start(
            self.user, self.vehicle, drive_type=DriveType.objects.sar_drive_type()
        )
        drive.set_plans([plan.pk])
        DepotRecord.objects.set_packed(drive, [self.bag.pk, self.stretcher.pk, self.torch.pk])
        self.assert_shows_the_plan(checkouts().get(drive_id=drive.pk))

    def test_a_hand_checkout_shows_the_contents_its_packing_plan_chose(self):
        plan = self.packing_plan()
        self.by_hand(self.bag, self.stretcher, self.torch, plans=[plan])
        self.assert_shows_the_plan(checkouts().get(drive_id=None))

    def test_a_piece_checked_out_on_its_own_shows_its_own_contents_not_a_plans(self):
        self.packing_plan()
        self.by_hand(self.bag, self.torch)
        table = self.contents_shown(checkouts().get(drive_id=None))
        self.assertIn("Radio × 6", table)
        self.assertIn("Batteri × 4", table)
        self.assertNotIn("Radio × 2", table)

    def test_a_checkout_keeps_the_content_names_it_went_out_with(self):
        plan = self.packing_plan()
        EquipmentContent.objects.filter(item="Radio").update(item="Håndradio")
        self.by_hand(self.bag, self.stretcher, self.torch, plans=[plan])
        EquipmentContent.objects.filter(item="Håndradio").update(item="Nødradio")
        table = self.contents_shown(checkouts().get())
        self.assertIn("Håndradio × 2", table)
        self.assertNotIn("Nødradio", table)

    def test_the_checkout_keeps_what_was_packed_when_the_plan_changes_later(self):
        plan = self.packing_plan()
        drive = VehicleBooking.objects.start(
            self.user, self.vehicle, drive_type=DriveType.objects.sar_drive_type()
        )
        drive.set_plans([plan.pk])
        DepotRecord.objects.set_packed(drive, [self.bag.pk, self.stretcher.pk, self.torch.pk])
        plan.items.filter(equipment=self.bag).update(contents=[])
        drive.set_plans([])
        self.assert_shows_the_plan(checkouts().get(drive_id=drive.pk))

    def test_the_check_in_shows_what_went_out_beside_the_registers_expiry(self):
        plan = self.packing_plan()
        EquipmentContent.objects.filter(item="Radio").update(expiry_date=date(2027, 4, 2))
        self.by_hand(self.bag, self.stretcher, self.torch, plans=[plan])
        self.client.post(
            reverse("depot:checkin"),
            {
                "checkout": [checkouts().get().pk],
                "confirm": "true",
                "pieces": [self.bag.pk, self.stretcher.pk, self.torch.pk],
            },
        )
        page = self.client.get(reverse("depot:checkin_control", args=[runs().get().pk]))
        self.assertContains(page, "Radio × 2")
        self.assertContains(page, date_format(date(2027, 4, 2), "SHORT_DATE_FORMAT"))
        self.assertNotContains(page, "Radio × 6")
        self.assertNotContains(page, "Batteri")
        self.assertContains(page, ">Pledd</span>")

    def test_a_completed_check_in_shows_what_went_out_in_the_history(self):
        plan = self.packing_plan()
        self.by_hand(self.bag, self.stretcher, self.torch, plans=[plan])
        self.check_in(checkouts().get())
        page = self.client.get(reverse("depot:history_detail", args=[runs().get().pk]))
        self.assertContains(page, "Radio × 2")
        self.assertNotContains(page, "Radio × 6")
        self.assertNotContains(page, "Batteri")
        self.assertContains(page, ">Pledd</span>")

    def test_a_piece_also_back_from_a_check_out_on_its_own_shows_its_own_contents(self):
        plan = self.packing_plan()
        self.by_hand(self.bag, plans=[plan])
        self.by_hand(self.bag, purpose="Øvelse")
        self.client.post(
            reverse("depot:checkin"),
            {
                "checkout": [checkout.pk for checkout in checkouts()],
                "confirm": "true",
                "pieces": [self.bag.pk],
            },
        )
        run = runs().get()
        page = self.client.get(reverse("depot:checkin_control", args=[run.pk]))
        self.assertContains(page, "Radio × 6")
        self.assertNotContains(page, "Radio × 2")
        self.client.post(reverse("depot:checkin_control", args=[run.pk]), {"ok": [self.bag.pk]})
        self.client.post(reverse("depot:checkin_control_summary", args=[run.pk]))
        history = self.client.get(reverse("depot:history_detail", args=[run.pk]))
        self.assertContains(history, "Radio × 6")
        self.assertNotContains(history, "Radio × 2")

    def test_a_piece_back_from_two_check_outs_on_one_plan_lists_each_line_once(self):
        plan = self.packing_plan()
        self.by_hand(self.bag, plans=[plan])
        self.by_hand(self.bag, purpose="Øvelse", plans=[plan])
        self.client.post(
            reverse("depot:checkin"),
            {
                "checkout": [checkout.pk for checkout in checkouts()],
                "confirm": "true",
                "pieces": [self.bag.pk],
            },
        )
        page = self.client.get(reverse("depot:checkin_control", args=[runs().get().pk]))
        self.assertContains(page, "Radio × 2", 1)
