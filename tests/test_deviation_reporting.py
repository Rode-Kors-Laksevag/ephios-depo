from unittest import mock

from django.contrib.contenttypes.models import ContentType
from django.template.loader import render_to_string
from django.urls import reverse

from ephios.core.models import Notification
from ephios.core.services.notifications.types import (
    enabled_notification_types,
    notification_type_from_slug,
)
from ephios.core.signals import settings_sections
from ephios.modellogging.models import LogEntry
from ephios_depot.dynamic_preferences_registry import VehicleDeviationType
from ephios_depot.models import DepotRecord, Equipment
from ephios_depot.notifications import EquipmentShortfallNotification
from ephios_deviations.models import Deviation, DeviationType
from ephios_deviations.notifications import NewDeviationNotification
from tests.conftest import LOCAL_PLUGINS, only
from tests.conftest import CheckoutTestCase, EquipmentOrderTestCase, missing, url_pk

WITHOUT_DEVIATIONS = [module for module in LOCAL_PLUGINS if module != "ephios_deviations"]
ROUTES = {
    DepotRecord.Flow.CONTROL: "depot:control",
    DepotRecord.Flow.CHECK_IN: "depot:checkin_control",
    DepotRecord.Flow.MAINTENANCE: "depot:maintenance_control",
}


def history(deviation, action):
    entry = LogEntry.objects.get(
        content_type=ContentType.objects.get_for_model(Deviation),
        content_object_id=deviation.pk,
        action_type=action,
    )
    return " ".join(render_to_string("modellogging/logentry.html", {"log": entry}).split())


class RunDeviationTests(EquipmentOrderTestCase):
    def setUp(self):
        super().setUp()
        self.category = DeviationType.objects.get(title="Equipment and materials")

    def report(self, run, title="Torn strap"):
        return self.client.post(
            reverse(f"{ROUTES[run.flow]}_deviation", args=[url_pk(run), self.equipment.pk]),
            {
                "title": title,
                "description": "The shoulder strap is torn.",
                "type": self.category.pk,
                "priority": Deviation.Priorities.HIGH,
            },
        )

    def complete(self, run):
        page = reverse(ROUTES[run.flow], args=[url_pk(run)])
        self.client.post(page, {"ok": [self.equipment.pk]})
        return self.client.post(reverse(f"{ROUTES[run.flow]}_summary", args=[url_pk(run)]), {})

    def test_the_history_of_a_reported_deviation_names_its_run_once(self):
        run = DepotRecord.objects.start_run(self.user, DepotRecord.Flow.CONTROL, [self.equipment])
        self.report(run)
        deviation = run.linked_deviations().get()
        created = history(deviation, "create")
        self.assertEqual(created.count(f"Depot record: {run.reference}"), 1)
        self.report(run, title="Both straps torn")
        self.assertNotIn("Depot record", history(deviation, "change"))

    def test_the_history_of_a_deleted_deviation_names_its_run_wherever_it_is_deleted(self):
        run = DepotRecord.objects.start_run(self.user, DepotRecord.Flow.CONTROL, [self.equipment])
        self.report(run)
        discarded = run.linked_deviations().get()
        self.client.post(
            reverse("depot:control_deviation", args=[url_pk(run), self.equipment.pk]),
            {"remove": "1"},
        )
        self.assertIn(f"Depot record: {run.reference}", history(discarded, "delete"))
        self.report(run)
        self.complete(run)
        published = run.linked_deviations().get()
        self.client.post(
            reverse("deviations:deviation_bulk_delete"), {"deviation": published.pk, "confirm": "1"}
        )
        self.assertFalse(Deviation.objects.filter(pk=published.pk).exists())
        self.assertEqual(history(published, "delete").count(f"Depot record: {run.reference}"), 1)

    def test_a_deviation_reported_without_a_run_names_none(self):
        deviation = Deviation.report(self.user, "Short", "One short", subject=self.equipment)
        Deviation.objects.get(pk=deviation.pk).delete()
        for action in ("create", "delete"):
            self.assertNotIn("Depot record", history(deviation, action))

    def test_without_deviations_a_run_offers_none_and_still_completes(self):
        with only(*WITHOUT_DEVIATIONS):
            for flow, route in ROUTES.items():
                with self.subTest(flow=flow):
                    run = DepotRecord.objects.start_run(self.user, flow, [self.equipment])
                    page = self.client.get(reverse(route, args=[url_pk(run)]))
                    self.assertContains(page, "Reorder items")
                    self.assertNotContains(page, "Report deviation")
                    deviation = reverse(f"{route}_deviation", args=[url_pk(run), self.equipment.pk])
                    self.assertEqual(self.client.get(deviation).status_code, missing(flow))
                    self.assertEqual(self.report(run).status_code, missing(flow))
                    self.client.post(
                        reverse(route, args=[url_pk(run)]), {"ok": [self.equipment.pk]}
                    )
                    summary = reverse(f"{route}_summary", args=[url_pk(run)])
                    self.assertEqual(self.client.get(summary).status_code, 200)
                    self.assertEqual(self.client.post(summary, {}).status_code, 302)
                    run.refresh_from_db()
                    self.assertIsNotNone(run.completed_at)
        self.assertFalse(Deviation.objects.exists())

    def test_without_deviations_a_draft_from_before_is_neither_an_answer_nor_published(self):
        run = DepotRecord.objects.start_run(self.user, DepotRecord.Flow.CONTROL, [self.equipment])
        self.report(run)
        page = reverse("depot:control", args=[url_pk(run)])
        summary = reverse("depot:control_summary", args=[url_pk(run)])
        with (
            only(*WITHOUT_DEVIATIONS),
            mock.patch.object(NewDeviationNotification, "send") as notify,
        ):
            self.assertRedirects(self.client.get(summary), page)
            self.assertNotContains(self.client.get(page), "Report deviation")
            self.assertEqual(self.complete(run).status_code, 302)
            notify.assert_not_called()
        run.refresh_from_db()
        self.assertIsNotNone(run.completed_at)
        self.assertEqual(run.linked_deviations().get().status, Deviation.Statuses.DRAFT)

    def test_without_deviations_the_summary_and_the_history_list_no_deviation(self):
        run = DepotRecord.objects.start_run(self.user, DepotRecord.Flow.CONTROL, [self.equipment])
        self.report(run)
        summary = reverse("depot:control_summary", args=[url_pk(run)])
        self.client.post(reverse("depot:control", args=[url_pk(run)]), {"ok": [self.equipment.pk]})
        self.assertContains(self.client.get(summary), "mannequin-danger")
        with only(*WITHOUT_DEVIATIONS):
            self.assertNotContains(self.client.get(summary), "mannequin-danger")
        self.client.post(summary, {})
        detail = reverse("depot:history_detail", args=[url_pk(run)])
        self.assertContains(self.client.get(detail), "mannequin-danger")
        with only(*WITHOUT_DEVIATIONS):
            page = self.client.get(detail)
            self.assertEqual(page.status_code, 200)
            self.assertNotContains(page, "Torn strap")
            self.assertNotContains(page, "Deviations")
            for url in (
                reverse("depot:overview"),
                reverse("depot:schedule"),
                reverse("depot:history"),
                reverse("depot:equipment_maintenance", args=[self.equipment.pk]),
            ):
                self.assertEqual(self.client.get(url).status_code, 200)


class ShortfallTests(CheckoutTestCase):
    def test_the_shortfall_notification_belongs_to_depot_and_keeps_its_place_and_slug(self):
        self.assertEqual(
            EquipmentShortfallNotification.__module__, "ephios_depot.notifications"
        )
        slugs = [handler.slug for handler in enabled_notification_types()]
        new_idx = slugs.index("deviations_new")
        self.assertEqual(
            slugs[new_idx : new_idx + 6],
            [
                "deviations_new",
                "deviations_equipment_shortfall",
                "deviations_assigned",
                "deviations_notify",
                "deviations_updated",
                "deviations_overdue",
            ],
        )
        restock_idx = slugs.index("equipment_restock")
        self.assertEqual(
            slugs[restock_idx : restock_idx + 2],
            ["equipment_restock", "maintenance_due"],
        )
        self.assertIn("vehicles_inspection", slugs)
        with only(*WITHOUT_DEVIATIONS):
            self.assertNotIn(
                "deviations_equipment_shortfall",
                [handler.slug for handler in enabled_notification_types()],
            )
            self.assertIs(
                notification_type_from_slug("deviations_equipment_shortfall"),
                EquipmentShortfallNotification,
            )

    def test_a_short_checkout_reports_a_deviation_and_tells_whoever_manages_them(self):
        Equipment.objects.filter(pk=self.bag.pk).update(amount=0)
        self.by_hand(self.bag)
        deviation = Deviation.objects.get()
        notification = Notification.objects.get(slug="deviations_equipment_shortfall")
        self.assertEqual(notification.user, self.user)
        self.assertEqual(notification.data["deviation"], deviation.pk)
        self.assertEqual(
            EquipmentShortfallNotification.get_subject(notification),
            f"Equipment missing: {deviation.title}",
        )

    def test_without_deviations_a_short_checkout_reports_nothing(self):
        Equipment.objects.filter(pk__in=[self.bag.pk, self.stretcher.pk]).update(amount=0)
        with only(*WITHOUT_DEVIATIONS):
            self.by_hand(self.bag, self.stretcher)
        self.assertEqual(self.shelf(), (-1, -1))
        self.assertEqual(DepotRecord.objects.get().items.count(), 2)
        self.assertFalse(Deviation.objects.exists())
        self.assertFalse(Notification.objects.filter(slug__startswith="deviations").exists())

    def test_automatic_deviations_follow_renamed_or_deleted_categories(self):
        depot_type = DeviationType.objects.get(title="Equipment and materials")
        vehicle_type = DeviationType.objects.get(title="Vehicle (car, ATV, trailers)")
        DeviationType.objects.filter(pk=depot_type.pk).update(title="Utstyr og materiell")
        DeviationType.objects.filter(pk=vehicle_type.pk).update(title="Kjøretøy (Bil, ATV)")

        Equipment.objects.filter(pk=self.bag.pk).update(amount=0)
        self.by_hand(self.bag)
        self.assertEqual(Deviation.objects.get().type_id, depot_type.pk)
        self.assertEqual(VehicleDeviationType.get_value().pk, vehicle_type.pk)

        # Deleting the vehicle category resolves to None instead of misfiling into Equipment.
        vehicle_type.delete()
        self.assertIsNone(VehicleDeviationType.get_value())

    def test_depot_registers_no_settings_section(self):
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        response = self.client.get(reverse("core:settings_instance"))
        self.assertEqual(response.status_code, 200)
        sections = [
            item
            for __, items in settings_sections.send(None, request=response.wsgi_request)
            for item in items
        ]
        self.assertFalse(any(item["url"].startswith("/depot/") for item in sections))
