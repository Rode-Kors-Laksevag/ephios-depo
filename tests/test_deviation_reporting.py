from datetime import timedelta
from unittest import mock

from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from dynamic_preferences.registries import global_preferences_registry

from ephios.core.models import Notification
from ephios.core.services.notifications.types import (
    enabled_notification_types,
    notification_type_from_slug,
)
from ephios.core.signals import settings_sections
from ephios.modellogging.models import LogEntry
from ephios_depo.models import DepoRecord
from ephios_depo.notifications import EquipmentShortfallNotification
from ephios_depo.signals import report_vehicles
from ephios_deviations.models import Deviation, DeviationType
from ephios_deviations.notifications import NewDeviationNotification
from ephios_resourcekits.models import Equipment
from ephios_vehicles.models import Vehicle, VehicleTracker
from tests.conftest import LOCAL_PLUGINS, only
from tests.conftest import CheckoutTestCase, EquipmentOrderTestCase, missing, url_pk

WITHOUT_DEVIATIONS = [module for module in LOCAL_PLUGINS if module != "ephios_deviations"]
ROUTES = {
    DepoRecord.Flow.CONTROL: "depo:control",
    DepoRecord.Flow.CHECK_IN: "depo:checkin_control",
    DepoRecord.Flow.MAINTENANCE: "depo:maintenance_control",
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
        run = DepoRecord.objects.start_run(self.user, DepoRecord.Flow.CONTROL, [self.equipment])
        self.report(run)
        deviation = run.linked_deviations().get()
        created = history(deviation, "create")
        self.assertEqual(created.count(f"Depo record: {run.reference}"), 1)
        self.report(run, title="Both straps torn")
        self.assertNotIn("Depo record", history(deviation, "change"))

    def test_the_history_of_a_deleted_deviation_names_its_run_wherever_it_is_deleted(self):
        run = DepoRecord.objects.start_run(self.user, DepoRecord.Flow.CONTROL, [self.equipment])
        self.report(run)
        discarded = run.linked_deviations().get()
        self.client.post(
            reverse("depo:control_deviation", args=[url_pk(run), self.equipment.pk]),
            {"remove": "1"},
        )
        self.assertIn(f"Depo record: {run.reference}", history(discarded, "delete"))
        self.report(run)
        self.complete(run)
        published = run.linked_deviations().get()
        self.client.post(
            reverse("deviations:deviation_bulk_delete"), {"deviation": published.pk, "confirm": "1"}
        )
        self.assertFalse(Deviation.objects.filter(pk=published.pk).exists())
        self.assertEqual(history(published, "delete").count(f"Depo record: {run.reference}"), 1)

    def test_a_deviation_reported_without_a_run_names_none(self):
        deviation = Deviation.report(self.user, "Short", "One short", subject=self.equipment)
        Deviation.objects.get(pk=deviation.pk).delete()
        for action in ("create", "delete"):
            self.assertNotIn("Depo record", history(deviation, action))

    def test_without_deviations_a_run_offers_none_and_still_completes(self):
        with only(*WITHOUT_DEVIATIONS):
            for flow, route in ROUTES.items():
                with self.subTest(flow=flow):
                    run = DepoRecord.objects.start_run(self.user, flow, [self.equipment])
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
        run = DepoRecord.objects.start_run(self.user, DepoRecord.Flow.CONTROL, [self.equipment])
        self.report(run)
        page = reverse("depo:control", args=[url_pk(run)])
        summary = reverse("depo:control_summary", args=[url_pk(run)])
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
        run = DepoRecord.objects.start_run(self.user, DepoRecord.Flow.CONTROL, [self.equipment])
        self.report(run)
        summary = reverse("depo:control_summary", args=[url_pk(run)])
        self.client.post(reverse("depo:control", args=[url_pk(run)]), {"ok": [self.equipment.pk]})
        self.assertContains(self.client.get(summary), "mannequin-danger")
        with only(*WITHOUT_DEVIATIONS):
            self.assertNotContains(self.client.get(summary), "mannequin-danger")
        self.client.post(summary, {})
        detail = reverse("depo:history_detail", args=[url_pk(run)])
        self.assertContains(self.client.get(detail), "mannequin-danger")
        with only(*WITHOUT_DEVIATIONS):
            page = self.client.get(detail)
            self.assertEqual(page.status_code, 200)
            self.assertNotContains(page, "Torn strap")
            self.assertNotContains(page, "Deviations")
            for url in (
                reverse("depo:overview"),
                reverse("depo:schedule"),
                reverse("depo:history"),
                reverse("depo:equipment_maintenance", args=[self.equipment.pk]),
            ):
                self.assertEqual(self.client.get(url).status_code, 200)


class ShortfallTests(CheckoutTestCase):
    def test_the_shortfall_notification_belongs_to_depo_and_keeps_its_place_and_slug(self):
        self.assertEqual(
            EquipmentShortfallNotification.__module__, "ephios_depo.notifications"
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
        self.assertEqual(DepoRecord.objects.get().items.count(), 2)
        self.assertFalse(Deviation.objects.exists())
        self.assertFalse(Notification.objects.filter(slug__startswith="deviations").exists())

    def test_automatic_deviations_follow_renamed_or_deleted_categories(self):
        preferences = global_preferences_registry.manager()
        preferences["depo__geozone_latitude"] = "60.387"
        preferences["depo__geozone_longitude"] = "5.298"
        self.addCleanup(preferences.__setitem__, "depo__geozone_latitude", "")
        self.addCleanup(preferences.__setitem__, "depo__geozone_longitude", "")
        self.addCleanup(cache.clear)
        depot_type = DeviationType.objects.get(title="Equipment and materials")
        vehicle_type = DeviationType.objects.get(title="Vehicle (car, ATV, trailers)")
        DeviationType.objects.filter(pk=depot_type.pk).update(title="Utstyr og materiell")
        DeviationType.objects.filter(pk=vehicle_type.pk).update(title="Kjøretøy (Bil, ATV)")

        Equipment.objects.filter(pk=self.bag.pk).update(amount=0)
        self.by_hand(self.bag)
        self.assertEqual(Deviation.objects.get().type_id, depot_type.pk)

        car = Vehicle.objects.create(name="L51", sender="123456789012345", fuel=10, fuel_limit=25)
        now = timezone.now()
        for dt, lat, lon in ((4, 60.387, 5.298), (3, 60.5, 5.5), (0, 60.387, 5.298)):
            VehicleTracker.objects.create(
                imei=car.sender, recorded_at=now - timedelta(hours=dt), latitude=lat, longitude=lon
            )
        report_vehicles(None)
        first = Deviation.objects.for_subject(car).get()
        self.assertEqual(first.type_id, vehicle_type.pk)

        # Deleting the vehicle category reports uncategorized instead of misfiling into Equipment.
        vehicle_type.delete()
        VehicleTracker.objects.create(
            imei=car.sender, recorded_at=now + timedelta(minutes=1), latitude=60.5, longitude=5.5
        )
        report_vehicles(None)
        self.assertIsNone(
            Deviation.objects.for_subject(car).exclude(pk=first.pk).get().type
        )

    def test_report_vehicles_is_a_noop_when_geozone_is_unconfigured(self):
        car = Vehicle.objects.create(name="L51", sender="123456789012345", fuel=10, fuel_limit=25)
        now = timezone.now()
        VehicleTracker.objects.create(imei=car.sender, recorded_at=now, latitude=60.5, longitude=5.5)
        report_vehicles(None)
        self.assertFalse(Deviation.objects.exists())

    def test_depo_settings_view_configures_geozone_preferences_for_staff(self):
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        preferences = global_preferences_registry.manager()
        self.addCleanup(preferences.__setitem__, "depo__geozone_latitude", "")
        self.addCleanup(preferences.__setitem__, "depo__geozone_longitude", "")
        self.addCleanup(preferences.__setitem__, "depo__geozone_radius_meters", 300)
        url = reverse("depo:settings")

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "depo/settings.html")
        sections = [
            item
            for __, items in settings_sections.send(None, request=response.wsgi_request)
            for item in items
        ]
        depo_section = next(item for item in sections if item["url"] == url)
        self.assertNotIn("sort", depo_section)
        self.assertTrue(depo_section["active"])

        invalid = self.client.post(
            url,
            {
                "depo__geozone_latitude": "999",
                "depo__geozone_longitude": "5.298",
                "depo__geozone_radius_meters": "300",
            },
        )
        self.assertEqual(invalid.status_code, 200)
        self.assertTrue(invalid.context["form"].errors)

        saved = self.client.post(
            url,
            {
                "depo__geozone_latitude": "60.387",
                "depo__geozone_longitude": "5.298",
                "depo__geozone_radius_meters": "500",
            },
        )
        self.assertRedirects(saved, url)
        self.assertEqual(preferences.get("depo__geozone_latitude", no_cache=True), "60.387")
        self.assertEqual(preferences.get("depo__geozone_longitude", no_cache=True), "5.298")
        self.assertEqual(preferences.get("depo__geozone_radius_meters", no_cache=True), 500)

        non_staff = self.member("manage_equipment")
        self.client.force_login(non_staff)
        self.assertEqual(self.client.get(url).status_code, 403)
