from datetime import date, timedelta
from types import SimpleNamespace

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from guardian.shortcuts import assign_perm

from ephios.core.models import UserProfile
from ephios.core.signals import nav_link
from ephios_depo.models import DepoItem, DepoRecord
from ephios_resourcekits.models import Equipment, EquipmentContent, EquipmentLocation
from tests.conftest import only
from tests.conftest import scheduled, set_schedule, weekly


class DepoControlTests(TestCase):
    def setUp(self):
        self.user = UserProfile.objects.create(
            email="depo@example.test", display_name="Depo", is_superuser=True
        )
        self.client.force_login(self.user)
        self.location = EquipmentLocation.objects.create(name="B1")
        self.equipment = Equipment.objects.create(
            title="Database-only stock", location=self.location, amount=10
        )

    def test_the_landing_page_offers_the_depot_actions(self):
        with only("ephios_depo", "ephios_resourcekits"):
            response = self.client.get("/depo/")
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "depo/landing.html")
        for url in (
            reverse("resourcekits:equipment_list"),
            reverse("resourcekits:equipmentlist_list"),
        ):
            self.assertContains(response, f'href="{url}"')

    def test_the_landing_page_needs_a_login(self):
        self.client.logout()
        self.assertEqual(self.client.get("/depo/").status_code, 302)

    def test_navigation_requires_an_available_permitted_action(self):
        member = UserProfile.objects.create(email="member@example.test")
        request = SimpleNamespace(user=member, resolver_match=None)
        depo, resourcekits = "ephios_depo", "ephios_resourcekits"
        for modules, permitted, expected in (
            ((depo, resourcekits), False, False),
            ((depo, resourcekits), True, True),
            ((depo,), True, False),
            ((resourcekits,), True, False),
        ):
            if permitted:
                assign_perm("resourcekits.view_equipment_list", member)
                request.user = UserProfile.objects.get(pk=member.pk)
            with only(*modules):
                links = [
                    link for _, links in nav_link.send(None, request=request) for link in links
                ]
                self.assertEqual(any(str(link["label"]) == "Depo" for link in links), expected)

    def test_depo_control_opens_on_its_buttons_and_on_a_running_control(self):
        self.assertEqual(self.client.get("/depo/equipment/inspections/").status_code, 404)
        self.assertRedirects(self.client.get(reverse("depo:index")), reverse("depo:overview"))
        overview = self.client.get(reverse("depo:overview"))
        for label, url in (
            ("Depo Control", reverse("depo:control_start")),
            ("Maintenance", reverse("depo:schedule")),
            ("Order requests", reverse("depo:equipment_order_list")),
            ("Control history", reverse("depo:history")),
        ):
            self.assertContains(overview, f'href="{url}"')
            self.assertContains(overview, label)
        self.assertNotContains(overview, "Add equipment")
        self.assertNotContains(overview, "Next inspection")
        schedule = self.client.get(reverse("depo:schedule"))
        self.assertContains(schedule, "No maintenance is scheduled.")
        self.assertContains(
            self.client.get(reverse("depo:maintenance_select")), "No maintenance is scheduled."
        )
        self.assertContains(schedule, f'href="{reverse("depo:maintenance_add")}"')
        page = schedule.content.decode()
        self.assertLess(
            page.index(f'href="{reverse("depo:maintenance_add")}"'),
            page.index('<ul class="list-group'),
        )
        self.assertNotIn(f'href="{reverse("depo:overview")}">Back', page)
        control = DepoRecord.objects.create(user=self.user)
        DepoItem.objects.create(record=control, equipment=self.equipment)
        self.assertRedirects(self.client.get(reverse("depo:index")), reverse("depo:overview"))
        self.assertContains(
            self.client.get(reverse("depo:overview")), f'href="{reverse("depo:control_start")}"'
        )
        self.equipment.refresh_from_db()
        self.assertEqual(self.equipment.amount, 10)

    def test_the_schedule_sends_only_the_pieces_marked_ok_to_the_start_control_page(self):
        today = timezone.localdate()
        other = Equipment.objects.create(title="Bandage", location=self.location, amount=5)
        set_schedule(
            self.equipment,
            enabled=True,
            next_due=today - timedelta(days=3),
            **weekly(today - timedelta(days=3)),
        )
        page = self.client.get(reverse("depo:schedule"))
        self.assertContains(page, "3 days overdue")
        self.assertContains(
            page,
            f'<h5 class="mb-0 text-break">{self.equipment.location} {self.equipment.title}</h5>',
            html=True,
        )
        self.assertContains(
            page,
            f'<form id="select" method="post" action="{reverse("depo:maintenance_select")}"><input type="hidden" name="csrfmiddlewaretoken"',
        )
        self.assertContains(page, f'name="plan" value="{scheduled(self.equipment).pk}"')
        self.assertContains(page, f'aria-label="Select {self.equipment.title}"')
        self.assertNotContains(page, ">OK</label>")
        order = scheduled(self.equipment).work_orders.get()
        self.assertContains(page, reverse("depo:work_order", args=[order.pk]))
        settings = reverse("depo:maintenance_settings", args=[scheduled(self.equipment).pk])
        pick = self.client.get(settings)
        self.assertEqual(pick.context["scheduled"], [scheduled(self.equipment)])
        self.assertContains(pick, f'<option value="{settings}" selected>')
        self.assertNotContains(pick, reverse("depo:maintenance_settings", args=[other.pk]))
        self.assertContains(page, '<button type="submit" class="btn btn-secondary m-1 ms-0">')
        start = self.client.post(reverse("depo:maintenance_select"), {"piece": self.equipment.pk})
        self.assertEqual(start.context["equipment"], [self.equipment])
        self.assertContains(
            start, f'<input type="hidden" name="piece" value="{self.equipment.pk}">'
        )
        self.client.post(
            reverse("depo:maintenance_select"),
            {"piece": [self.equipment.pk], "confirm": "true", "pieces": [self.equipment.pk]},
        )
        control = DepoRecord.objects.get()
        self.assertEqual(list(control.equipment), [self.equipment])
        self.assertNotIn(other, control.equipment)
        self.client.post(
            reverse("depo:maintenance_control", args=[order.pk]), {"ok": [self.equipment.pk]}
        )
        self.client.post(reverse("depo:maintenance_control_summary", args=[order.pk]))
        self.equipment.refresh_from_db()
        self.assertEqual(scheduled(self.equipment).next_due, today + timedelta(days=4))

    def test_the_schedule_is_grouped_by_shelf_and_says_what_is_due(self):
        today = timezone.localdate()
        shelf = EquipmentLocation.objects.create(name="A-2")
        set_schedule(self.equipment, enabled=True, next_due=today)
        set_schedule(
            Equipment.objects.create(title="Late", location=shelf),
            enabled=True,
            next_due=today - timedelta(days=1),
        )
        set_schedule(
            Equipment.objects.create(title="Soon", location=shelf),
            enabled=True,
            next_due=today + timedelta(days=3),
        )
        schedule = self.client.get(reverse("depo:schedule"))
        self.assertEqual(
            [plan.equipment.title for plan in schedule.context["scheduled"]],
            ["Late", "Soon", "Database-only stock"],
        )
        self.assertContains(schedule, "A-2 Late")
        self.assertContains(schedule, "A-2 Soon")
        self.assertContains(schedule, "overdue")
        self.assertContains(schedule, "Due today")
        self.assertContains(schedule, date_format(today + timedelta(days=3), "SHORT_DATE_FORMAT"))

    def test_control_reads_configured_contents_and_expiry_without_changing_them(self):
        content = EquipmentContent.objects.create(
            piece=self.equipment, item="Bandages", amount=3, expiry_date=date(2027, 4, 2)
        )
        EquipmentContent.objects.create(piece=self.equipment, item="Blanket", amount=1)
        control = DepoRecord.objects.create(user=self.user)
        DepoItem.objects.create(record=control, equipment=self.equipment)
        page = self.client.get(reverse("depo:control", args=[control.pk]))
        self.assertContains(page, "Bandages × 3")
        self.assertContains(page, "Blanket × 1")
        self.assertContains(page, date_format(date(2027, 4, 2), "SHORT_DATE_FORMAT"))
        content.refresh_from_db()
        self.assertEqual((content.amount, content.expiry_date), (3, date(2027, 4, 2)))
