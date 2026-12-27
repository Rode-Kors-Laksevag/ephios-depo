from datetime import date, datetime, timedelta

from django.db import transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from guardian.shortcuts import assign_perm

from ephios.core.models import UserProfile
from ephios_depo.models import DepoRecord
from ephios_resourcekits.models import Equipment, EquipmentLocation, MaintenancePlan
from tests.conftest import LOCAL_PLUGINS, only
from tests.conftest import set_schedule, url_pk, weekly, weekly_until


class MaintenanceDisplayTests(TestCase):
    def setUp(self):
        self.user = UserProfile.objects.create(email="maintenance-reader@example.test")
        for permission in ("depo.manage_equipment", "resourcekits.view_equipment"):
            assign_perm(permission, self.user)
        self.client.force_login(self.user)
        dates = weekly(date(2026, 10, 1))
        dates["maintenance_ends_at"] += timedelta(days=1)
        self.equipment = Equipment.objects.create(
            title="Radio", location=EquipmentLocation.objects.create(name="B-24")
        )
        self.plan = MaintenancePlan.objects.create(
            equipment=self.equipment,
            enabled=True,
            next_due=date(2026, 10, 8),
            maintenance_title="Replace the battery",
            maintenance_description="Check the seal.\n<script>unsafe()</script>",
            **dates
            | {
                "maintenance_repeats": weekly_until(
                    timezone.make_aware(datetime(2027, 1, 31, 23, 59))
                )
            },
        )
        self.detail = reverse("resourcekits:equipment_detail", args=[self.equipment.pk])

    def start_maintenance(self):
        return DepoRecord.objects.start_run(
            self.user, DepoRecord.Flow.MAINTENANCE, [self.equipment]
        )

    def assert_task(self, page):
        self.assertContains(page, "Replace the battery", count=1)
        self.assertContains(page, "Check the seal.")
        self.assertContains(page, "&lt;script&gt;unsafe()&lt;/script&gt;")
        self.assertNotContains(page, "<script>unsafe()</script>")
        self.assertContains(page, "Every week,")
        self.assertContains(page, f"until {date_format(date(2027, 1, 31), 'SHORT_DATE_FORMAT')}")
        self.assertNotContains(page, "<fieldset disabled")
        self.assertNotContains(page, f'name="{self.equipment.pk}-maintenance_title"')

    def test_task_is_readable_without_permission_to_edit_on_detail_and_execution(self):
        self.assertFalse(self.user.has_perm("resourcekits.change_equipment"))
        work_order = self.equipment.work_orders.get(record=None)
        page = self.client.get(reverse("depo:work_order", args=[work_order.pk]))
        self.assertContains(page, "Replace the battery")
        self.assertContains(page, "&lt;script&gt;unsafe()&lt;/script&gt;")
        self.assertContains(page, "Every week,")
        run = self.start_maintenance()
        self.assert_task(self.client.get(reverse("depo:maintenance_control", args=[url_pk(run)])))
        self.assertContains(self.client.get(reverse("depo:schedule")), "Replace the battery")

    def test_schedule_rows_show_the_task_as_the_equipment_subtitle(self):
        page = self.client.get(reverse("depo:schedule"))
        self.assertContains(
            page,
            '<span class="w-100 text-body-secondary text-break">Replace the battery</span>',
            html=True,
        )
        reference = self.equipment.work_orders.get(record=None).reference
        self.assertContains(
            page, f'<span class="me-1 badge text-bg-secondary">{reference}</span>', html=True
        )
        self.assertContains(
            page,
            '<div class="grid-action d-none d-lg-flex flex-column justify-content-center"></div>',
            html=True,
        )
        DepoRecord.objects.create(flow=DepoRecord.Flow.CHECK_OUT, purpose="Kurs", user=self.user)
        self.assertContains(self.client.get(reverse("depo:overview")), "grid-action", count=1)

    def test_ordinary_control_does_not_display_the_maintenance_task(self):
        run = DepoRecord.objects.start_run(self.user, DepoRecord.Flow.CONTROL, [self.equipment])
        page = self.client.get(reverse("depo:control", args=[url_pk(run)]))
        self.assertNotContains(page, "Replace the battery")
        self.assertNotContains(page, "Check the seal.")

    def test_completed_task_renders_its_snapshot_not_the_current_plan(self):
        run = self.start_maintenance()
        run.results = {str(self.equipment.pk): "1"}
        with transaction.atomic():
            run.complete(self.user)
        set_schedule(
            self.equipment, maintenance_title="New task", maintenance_description="New instructions"
        )
        page = self.client.get(reverse("depo:history_detail", args=[url_pk(run)]))
        self.assert_task(page)
        self.assertNotContains(page, "New instructions")

    def test_equipment_detail_hides_maintenance_when_plugin_is_disabled_or_plan_removed(self):
        with only(*[plugin for plugin in LOCAL_PLUGINS if plugin != "ephios_depo"]):
            self.assertNotContains(self.client.get(self.detail), "Replace the battery")
        set_schedule(self.equipment, enabled=False)
        self.assertNotContains(self.client.get(self.detail), "Replace the battery")

    def test_equipment_view_alone_does_not_expose_depo_instructions(self):
        viewer = UserProfile.objects.create(email="equipment-only@example.test")
        assign_perm("resourcekits.view_equipment", viewer)
        self.client.force_login(viewer)
        self.assertNotContains(self.client.get(self.detail), "Replace the battery")
