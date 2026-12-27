from datetime import date, datetime, timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from guardian.shortcuts import assign_perm

from ephios.core.models import UserProfile
from ephios_depo.forms import MaintenanceSettingsForm
from ephios_resourcekits.models import Equipment, EquipmentLocation
from tests.conftest import MAINTENANCE, scheduled, set_schedule


class MaintenanceSettingsTests(TestCase):
    def setUp(self):
        self.user = UserProfile.objects.create(
            email="settings@example.test", display_name="Settings", is_superuser=True
        )
        self.client.force_login(self.user)
        self.equipment = Equipment.objects.create(
            title="Hjertestarter", location=EquipmentLocation.objects.create(name="B-16"), amount=1
        )

    @property
    def url(self):
        return reverse("depo:maintenance_settings", args=[scheduled(self.equipment).pk])

    def test_settings_form_commit_false_does_not_write(self):
        form = MaintenanceSettingsForm(instance=scheduled(self.equipment), data=MAINTENANCE)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(str(form.save(commit=False).maintenance_repeats), "RRULE:FREQ=WEEKLY")
        self.equipment.refresh_from_db()
        self.assertFalse(scheduled(self.equipment).maintenance_repeats)

    def test_invalid_settings_form_cannot_be_saved(self):
        form = MaintenanceSettingsForm(
            instance=scheduled(self.equipment), data=MAINTENANCE | {"end_time": "07:00"}
        )
        with self.assertRaises(ValueError):
            form.save()
        self.equipment.refresh_from_db()
        self.assertFalse(scheduled(self.equipment).maintenance_repeats)

    def test_adding_or_editing_maintenance_requires_title_and_description(self):
        for editing in (False, True):
            set_schedule(
                self.equipment,
                enabled=editing,
                maintenance_title="Existing task" if editing else "",
                maintenance_description="Existing instructions" if editing else "",
            )
            plan = scheduled(self.equipment)
            original = (plan.maintenance_title, plan.maintenance_description, plan.next_due)
            url = self.url if editing else reverse("depo:maintenance_add")
            page = self.client.get(url)
            for name in ("maintenance_title", "maintenance_description"):
                self.assertIn("required", page.context["form"][name].as_widget())
                for value in (None, "", " \t\n "):
                    with self.subTest(editing=editing, field=name, value=value):
                        data = MAINTENANCE | {"equipment": self.equipment.pk}
                        if value is None:
                            del data[name]
                        else:
                            data[name] = value
                        response = self.client.post(url, data)
                        self.assertEqual(response.status_code, 200)
                        errors = response.context["form"].errors.as_data()
                        self.assertEqual(errors[name][0].code, "required")
                        plan = scheduled(self.equipment)
                        self.assertEqual(plan.enabled, editing)
                        self.assertEqual(
                            (
                                plan.maintenance_title,
                                plan.maintenance_description,
                                plan.next_due,
                            ),
                            original,
                        )

    def test_the_settings_page_reads_the_record_and_saves_native_dates(self):
        set_schedule(self.equipment, enabled=True)
        page = self.client.get(self.url)
        self.assertContains(page, "Edit maintenance")
        self.assertContains(page, "B-16 Hjertestarter")
        self.assertEqual(page.context["form"].initial["start_date"], timezone.localdate())
        response = self.client.post(
            self.url, MAINTENANCE | {"maintenance_title": "Batteribytte"}, follow=True
        )
        self.assertRedirects(response, reverse("depo:schedule"))
        piece = scheduled(self.equipment)
        self.assertEqual(
            (
                piece.maintenance_title,
                str(piece.maintenance_repeats),
                piece.next_due,
                piece.maintenance_starts_at,
            ),
            (
                "Batteribytte",
                "RRULE:FREQ=WEEKLY",
                date(2026, 10, 1),
                timezone.make_aware(datetime(2026, 10, 1, 8)),
            ),
        )
        self.assertTrue(piece.enabled)
        set_schedule(self.equipment, next_due=date(2026, 10, 8))
        initial = self.client.get(self.url).context["form"].initial
        self.assertEqual(
            (initial["start_date"], initial["start_time"].hour, initial["end_date"]),
            (date(2026, 10, 8), 8, date(2026, 10, 8)),
        )

    def test_a_shelf_is_on_the_schedule_only_once_somebody_puts_it_there(self):
        """A control reaches every shelf; the schedule is what comes up on its own."""
        self.assertFalse(scheduled(self.equipment).enabled)
        add = reverse("depo:maintenance_add")
        self.assertEqual(
            list(self.client.get(add).context["form"].fields["equipment"].queryset),
            [self.equipment],
        )
        self.assertContains(self.client.get(add), "New maintenance")
        response = self.client.post(
            add, {"equipment": self.equipment.pk, **MAINTENANCE}, follow=True
        )
        self.assertRedirects(response, reverse("depo:schedule"))
        self.equipment.refresh_from_db()
        self.assertTrue(scheduled(self.equipment).enabled)
        self.assertEqual(scheduled(self.equipment).next_due, date(2026, 10, 1))
        self.client.post(
            add,
            {
                "equipment": self.equipment.pk,
                **MAINTENANCE,
                "maintenance_repeats": "RRULE:FREQ=MONTHLY",
            },
        )
        plans = self.equipment.maintenance_plans.filter(enabled=True)
        self.assertEqual(
            sorted(str(plan.maintenance_repeats) for plan in plans),
            ["RRULE:FREQ=MONTHLY", "RRULE:FREQ=WEEKLY"],
        )

    def test_removing_equipment_from_the_schedule_keeps_the_equipment(self):
        set_schedule(self.equipment, enabled=True)
        remove = reverse("depo:maintenance_remove", args=[scheduled(self.equipment).pk])
        self.assertRegex(
            self.client.get(self.url).content.decode(),
            r'(?s)<a [^>]*>Back</a>\s*<a [^>]*btn-danger[^>]*>.*?Remove from maintenance</a>\s*<input type="submit" class="btn btn-primary float-end"',
        )
        remove_page = self.client.get(remove)
        self.assertContains(
            remove_page,
            "Are you sure you want to remove the equipment Hjertestarter from maintenance?",
        )
        self.assertRegex(
            remove_page.content.decode(),
            r'(?s)<a [^>]*>Back</a>\s*<button type="submit" class="btn btn-danger">Remove</button>',
        )
        response = self.client.post(remove, follow=True)
        self.assertRedirects(response, reverse("depo:schedule"))
        self.equipment.refresh_from_db()
        self.assertFalse(scheduled(self.equipment).enabled)

    def test_an_end_before_the_start_and_a_bad_date_are_refused(self):
        set_schedule(self.equipment, enabled=True)
        for changes, expected in (
            ({"end_time": "07:00"}, "The end must be after the start."),
            ({"end_date": "2026-09-30"}, "The end must be after the start."),
            ({"start_date": "2026-02-31"}, None),
            ({"start_date": ""}, None),
            ({"maintenance_repeats": "RRULE:FREQ=WEEKLY;UNTIL=20260929T220000Z"}, None),
        ):
            with self.subTest(changes=changes):
                response = self.client.post(self.url, MAINTENANCE | changes)
                self.assertEqual(response.status_code, 200)
                if expected:
                    self.assertContains(response, expected)
        self.assertFalse(scheduled(self.equipment).maintenance_repeats)
        self.assertIsNone(scheduled(self.equipment).next_due)

    def test_a_description_only_edit_keeps_the_repeat_day_and_the_due_day(self):
        anchor = timezone.make_aware(datetime(2026, 10, 5, 8))
        set_schedule(
            self.equipment,
            enabled=True,
            next_due=date(2026, 10, 14),
            maintenance_starts_at=anchor,
            maintenance_ends_at=anchor + timedelta(hours=1),
            maintenance_repeats="RRULE:FREQ=WEEKLY",
        )
        shown = {"start_date": "2026-10-14", "end_date": "2026-10-14"}
        edit = MAINTENANCE | shown | {"maintenance_description": "Check the seal."}
        self.assertEqual(self.client.post(self.url, edit).status_code, 302)
        piece = scheduled(self.equipment)
        self.assertEqual(
            (piece.maintenance_description, piece.maintenance_starts_at, piece.next_due),
            ("Check the seal.", anchor, date(2026, 10, 14)),
        )

    def test_a_piece_taken_off_maintenance_has_no_settings_to_save_or_remove(self):
        set_schedule(self.equipment, enabled=False)
        remove = reverse("depo:maintenance_remove", args=[scheduled(self.equipment).pk])
        for url in (self.url, remove):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)
                self.assertEqual(self.client.post(url, MAINTENANCE).status_code, 404)
        self.assertFalse(scheduled(self.equipment).maintenance_repeats)
        self.assertIsNone(scheduled(self.equipment).next_due)

    def test_settings_are_saved_only_on_equipment_the_technician_may_change(self):
        set_schedule(self.equipment, enabled=True)
        technician = UserProfile.objects.create(email="looker@example.test")
        assign_perm("depo.manage_equipment", technician)
        assign_perm("resourcekits.view_equipment", technician)
        self.client.force_login(technician)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(
            self.client.post(
                self.url,
                MAINTENANCE,
            ).status_code,
            404,
        )
