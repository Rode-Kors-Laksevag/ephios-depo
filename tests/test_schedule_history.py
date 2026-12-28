from datetime import date, datetime

from django.contrib.contenttypes.models import ContentType
from django.template.loader import render_to_string
from django.test import TestCase, override_settings
from django.test.html import parse_html
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import localize

from ephios.core.models import UserProfile
from ephios.modellogging.models import LogEntry
from ephios_depot.models import Equipment, EquipmentLocation
from tests.conftest import MAINTENANCE, scheduled

EMPTY_CONTENTS = {"contents-TOTAL_FORMS": 0, "contents-INITIAL_FORMS": 0}


def unordered_statements(html):
    # PostgreSQL JSON object keys have no guaranteed order; the entries and statements still matter.
    root = parse_html(html)
    root.children[-1].children.sort(key=str)
    return root


def entry(title, action, *statements, kind="Equipment", url=None):
    """The text of a history entry that lists these statements."""
    items = " ".join(f"<li> {statement} </li>" for statement in statements)
    label = f'<a class="log-absolute-url" href="{url}">{title}</a>' if url else title
    return unordered_statements(f"{kind} {label} was {action}. <ul> {items} </ul>")


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
class ScheduleHistoryTests(TestCase):
    def setUp(self):
        self.user = UserProfile.objects.create(
            email="schedule-history@example.test", display_name="Schedule", is_superuser=True
        )
        self.client.force_login(self.user)
        self.shelf = EquipmentLocation.objects.create(name="A-1")
        self.client.post(
            reverse("depot:equipment_add"),
            {**EMPTY_CONTENTS, "title": "Radio", "location": self.shelf.pk, "amount": 1},
        )
        self.radio = Equipment.objects.get(title="Radio")

    def history(self, equipment):
        """The entries the history shows for the equipment, as their text reads."""
        entries = LogEntry.objects.filter(
            attached_to_object_type=ContentType.objects.get_for_model(Equipment),
            attached_to_object_id=equipment.pk,
        ).order_by("pk")
        self.assertEqual({entry.user for entry in entries}, {self.user})
        return [
            unordered_statements(render_to_string("modellogging/logentry.html", {"log": entry}))
            for entry in entries
        ]

    def test_each_change_of_the_schedule_reads_as_a_change_of_the_equipment(self):
        for url, data in (
            (
                reverse("depot:maintenance_add"),
                {"equipment": self.radio.pk, **MAINTENANCE},
            ),
            (
                "settings",
                {
                    **MAINTENANCE,
                    "start_date": "2026-11-15",
                    "end_date": "2026-11-15",
                    "maintenance_repeats": "RRULE:FREQ=MONTHLY",
                },
            ),
            (
                reverse("depot:equipment_edit", args=[self.radio.pk]),
                {
                    **EMPTY_CONTENTS,
                    "title": "Radio",
                    "location": self.shelf.pk,
                    "amount": 1,
                    "next_due": "2026-10-03",
                },
            ),
            ("remove", {}),
        ):
            if url in ("settings", "remove"):
                url = reverse(f"depot:maintenance_{url}", args=[scheduled(self.radio).pk])
            with self.subTest(url=url):
                self.assertEqual(self.client.post(url, data).status_code, 302)
        d_oct = localize(date(2026, 10, 1))
        d_nov = localize(date(2026, 11, 15))
        dt_oct_start = localize(timezone.make_aware(datetime(2026, 10, 1, 8, 0)))
        dt_oct_end = localize(timezone.make_aware(datetime(2026, 10, 1, 9, 0)))
        dt_nov_start = localize(timezone.make_aware(datetime(2026, 11, 15, 8, 0)))
        dt_nov_end = localize(timezone.make_aware(datetime(2026, 11, 15, 9, 0)))
        entries = self.history(self.radio)
        self.assertEqual(len(entries), 4)
        self.assertIn("Title: Radio", str(entries[0]))
        self.assertEqual(
            entries[1:],
            [
                entry(
                    "Service equipment",
                    "created",
                    f"Next maintenance: {d_oct}",
                    "Scheduled maintenance: yes",
                    "Title: Service equipment",
                    "Description: Check the condition and test operation.",
                    f"Start: {dt_oct_start}",
                    f"End: {dt_oct_end}",
                    "Repeats: Every week",
                    kind="Maintenance",
                ),
                entry(
                    "Service equipment",
                    "changed",
                    f"Next maintenance: {d_oct} → {d_nov}",
                    f"Start: {dt_oct_start} → {dt_nov_start}",
                    f"End: {dt_oct_end} → {dt_nov_end}",
                    "Repeats: Every week → Every month",
                    kind="Maintenance",
                ),
                entry(
                    "Service equipment",
                    "changed",
                    f"Next maintenance: {d_nov} → <em>None</em>",
                    "Scheduled maintenance: yes → no",
                    kind="Maintenance",
                ),
            ],
        )
        history = self.client.get(
            reverse("core:log"), {"object_type": "equipment", "object_id": self.radio.pk}
        )
        self.assertContains(history, "Scheduled maintenance:", count=2)

    def test_equipment_changes_keep_one_history_entry_and_ignore_stale_dates(self):
        form = {**EMPTY_CONTENTS, "location": self.shelf.pk, "amount": 1}
        added = self.client.post(
            reverse("depot:equipment_add"),
            {**form, "title": "Bag", "next_due": "2026-12-24"},
        )
        self.assertEqual(added.status_code, 302)
        bag = Equipment.objects.get(title="Bag")
        self.assertFalse(bag.maintenance_plans.exists())
        edit = reverse("depot:equipment_edit", args=[bag.pk])
        for title, next_due in (
            ("First aid bag", "2027-01-10"),
            ("Bag", "2027-01-10"),
            ("Bag", ""),
        ):
            with self.subTest(title=title, next_due=next_due):
                response = self.client.post(edit, {**form, "title": title, "next_due": next_due})
                self.assertEqual(response.status_code, 302)
                bag.refresh_from_db()
                self.assertFalse(bag.maintenance_plans.exists())
        bag_entries = self.history(bag)
        self.assertEqual(len(bag_entries), 3)
        self.assertIn("Title: Bag", str(bag_entries[0]))
        self.assertEqual(
            bag_entries[1:],
            [
                entry(
                    "A-1 Bag",
                    "changed",
                    "Title: Bag → First aid bag",
                    url=bag.get_absolute_url(),
                ),
                entry(
                    "A-1 Bag",
                    "changed",
                    "Title: First aid bag → Bag",
                    url=bag.get_absolute_url(),
                ),
            ],
        )
