import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, time, timedelta
from threading import Barrier

import pytest
from django.contrib.auth.models import Group
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connections
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone, translation
from dynamic_preferences.registries import global_preferences_registry
from guardian.shortcuts import assign_perm, remove_perm

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "ephios.settings")
os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("DEBUG", "True")
os.environ.setdefault("LANGUAGE_CODE", "en")
os.environ.setdefault("ALLOWED_HOSTS", "localhost,127.0.0.1,testserver")
os.environ.setdefault("SITE_URL", "http://localhost:8000")
os.environ.setdefault("ADMINS", "Admin <admin@example.com>")
os.environ.setdefault("EMAIL_URL", "consolemail://")
os.environ.setdefault("DEFAULT_FROM_EMAIL", "noreply@example.com")
os.environ.setdefault("SERVER_EMAIL", "server@example.com")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from django.apps import apps as django_apps
from django.conf import settings as django_settings
from django.contrib.contenttypes.models import ContentType

from ephios.core.models import Event, EventType, Shift, UserProfile
from ephios.core.plugins import get_all_plugins
from ephios_depo.models import (
    DepoItem,
    DepoRecord,
    Equipment,
    EquipmentList,
    EquipmentListItem,
    EquipmentLocation,
    MaintenancePlan,
    WorkOrder,
)
from ephios_depo.signals import open_work_order

try:
    from ephios_deviations.models import DeviationType
except ImportError:
    DeviationType = None

try:
    from ephios_vehicles.models import Booking, BookingType, DriveType, Vehicle, VehicleBooking
    from ephios_vehicles.views.drive import DriveEndView
except ImportError:
    Booking = BookingType = DriveType = Vehicle = VehicleBooking = DriveEndView = None

LOCAL_PLUGINS = (
    "ephios_depo",
    "ephios_deviations",
    "ephios_vehicles",
)

PERMISSIONS = {
    "manage_equipment": "depo.manage_equipment",
    "view_equipment": "depo.view_equipment",
    "change_equipment": "depo.change_equipment",
    "view_equipment_list": "depo.view_equipment_list",
    "add_vehicle_log": "vehicles.add_vehicle_log",
}

MAINTENANCE = {
    "maintenance_title": "Service equipment",
    "maintenance_description": "Check the condition and test operation.",
    "start_date": "2026-10-01",
    "start_time": "08:00",
    "end_date": "2026-10-01",
    "end_time": "09:00",
    "maintenance_repeats": "RRULE:FREQ=WEEKLY",
}

DRIVING_GRANTS = (
    "vehicles.view_vehicle",
    "vehicles.add_vehicle_log",
    "depo.view_equipment",
    "depo.change_equipment",
    "depo.view_equipment_list",
    "vehicles.add_booking",
    "vehicles.view_booking",
    "depo.manage_equipment",
)


@contextmanager
def only(*modules):
    preferences = global_preferences_registry.manager()
    before = preferences["general__enabled_plugins"]
    preferences["general__enabled_plugins"] = list(modules)
    cache.clear()
    try:
        yield
    finally:
        preferences["general__enabled_plugins"] = before
        cache.clear()


def enable_plugins(test=None):
    preferences = global_preferences_registry.manager()
    before = preferences["general__enabled_plugins"]
    if test is not None:
        test.addCleanup(preferences.__setitem__, "general__enabled_plugins", before)
        test.addCleanup(cache.clear)
    preferences["general__enabled_plugins"] = [
        plugin.module for plugin in get_all_plugins() if getattr(plugin, "visible", True)
    ]
    cache.clear()
    return before


def seed_default_types():
    """Seed standard booking, driving, and deviation types when optional plugins are installed."""
    preferences = global_preferences_registry.manager()
    depot_type = vehicle_type = None
    if BookingType is not None and DriveType is not None and django_apps.is_installed("ephios_vehicles"):
        booking_type, _ = BookingType.objects.get_or_create(
            name="Booking",
            driving=False,
            defaults={"color": "#014065"},
        )
        BookingType.objects.get_or_create(
            name="Unavailable",
            driving=False,
            defaults={"color": "#990226", "makes_unavailable": True},
        )
        maintenance_type, _ = BookingType.objects.get_or_create(
            name="Maintenance",
            driving=False,
            defaults={"color": "#dbb006", "in_maintenance": True, "makes_unavailable": True},
        )
        DriveType.objects.get_or_create(
            name="Course",
            driving=True,
            defaults={"icon": "graduation-cap"},
        )
        DriveType.objects.get_or_create(
            name="First aid duty",
            driving=True,
            defaults={"icon": "shield-alt"},
        )
        sar_type, _ = DriveType.objects.get_or_create(
            name="SAR MISSION",
            driving=True,
            defaults={"icon": "satellite-dish"},
        )
        preferences["internal__vehicles_shift_booking_type"] = str(booking_type.pk)
        preferences["internal__vehicles_inspection_booking_type"] = str(maintenance_type.pk)
        preferences["internal__vehicles_sar_drive_type"] = str(sar_type.pk)
    if DeviationType is not None and django_apps.is_installed("ephios_deviations"):
        depot_type, _ = DeviationType.objects.get_or_create(
            title="Equipment and materials",
            defaults={
                "equipment_field": DeviationType.FieldMode.OPTIONAL,
                "packing_plan_field": DeviationType.FieldMode.OPTIONAL,
                "vehicle_field": DeviationType.FieldMode.HIDDEN,
            },
        )
        vehicle_type, _ = DeviationType.objects.get_or_create(
            title="Vehicle (car, ATV, trailers)",
            defaults={
                "equipment_field": DeviationType.FieldMode.HIDDEN,
                "packing_plan_field": DeviationType.FieldMode.HIDDEN,
                "vehicle_field": DeviationType.FieldMode.OPTIONAL,
            },
        )
        DeviationType.objects.get_or_create(title="Building")
        preferences["internal__depo_depot_deviation_type"] = str(depot_type.pk)
        preferences["internal__depo_vehicle_deviation_type"] = str(vehicle_type.pk)
    cache.clear()
    return depot_type, vehicle_type


@pytest.fixture(autouse=True)
def _test_settings(settings):
    settings.COMPRESS_ENABLED = False
    settings.COMPRESS_PRECOMPILERS = ()
    settings.LANGUAGE_CODE = "en"
    settings.LANGUAGES = [("en", "English")]
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
    settings.SECURE_SSL_REDIRECT = False
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    if "testserver" not in settings.ALLOWED_HOSTS:
        settings.ALLOWED_HOSTS = [*settings.ALLOWED_HOSTS, "testserver"]
    with translation.override("en"):
        yield


@pytest.fixture(autouse=True)
def _enable_all_plugins_and_seed(request):
    uses_db = (
        "db" in request.fixturenames
        or "transactional_db" in request.fixturenames
        or "django_db_setup" in request.fixturenames
        or (
            getattr(request.node, "cls", None) is not None
            and issubclass(request.node.cls, (TestCase, TransactionTestCase))
        )
    )
    if uses_db:
        enable_plugins()
        seed_default_types()
    yield
    cache.clear()


def grant(group, *permissions):
    for permission in permissions:
        assign_perm(permission, group)


def set_schedule(equipment, **values):
    """Give a piece the maintenance plan a test starts from, without the save signals."""
    plan = scheduled(equipment)
    if plan.pk:
        MaintenancePlan.objects.filter(pk=plan.pk).update(**values)
    else:
        MaintenancePlan.objects.bulk_create([MaintenancePlan(equipment=equipment, **values)])
    # Like the site, an enabled plan has its open work order.
    open_work_order(MaintenancePlan, scheduled(equipment))
    return equipment


def weekly(day):
    """A weekly maintenance from 08:00 to 09:00 starting on the day."""
    start = timezone.make_aware(datetime.combine(day, time(8)))
    return {
        "maintenance_starts_at": start,
        "maintenance_ends_at": start + timedelta(hours=1),
        "maintenance_repeats": "RRULE:FREQ=WEEKLY",
    }


def weekly_until(moment):
    """A weekly schedule whose last occurrence is at or before moment."""
    return "RRULE:FREQ=WEEKLY;UNTIL=" + moment.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def scheduled(equipment):
    """The maintenance plan a piece has now, or a blank one."""
    plans = MaintenancePlan.objects.filter(equipment=equipment)
    plans = plans.order_by("-enabled", "pk")
    return plans.first() or MaintenancePlan(equipment=equipment)


def missing(flow):
    """What a run page answers for a run that is not the user's open one: a maintenance shows its WO."""
    return 302 if flow == DepoRecord.Flow.MAINTENANCE else 404


def url_pk(run):
    """The number in a run's urls; a maintenance run's pages are those of its work order."""
    if run.flow != DepoRecord.Flow.MAINTENANCE or run.completed_at:
        return run.pk
    WorkOrder.objects.filter(equipment__in=run.equipment.all(), record=None).update(record=run)
    order = run.work_orders.first()
    return (order or WorkOrder.objects.create(equipment=run.equipment.first(), record=run)).pk


def checkouts():
    return DepoRecord.objects.filter(flow="check_out")


def runs():
    return DepoRecord.objects.exclude(flow="check_out")


def checkouts_of(run):
    return DepoRecord.objects.filter(items__returned_by__record=run).distinct()


def derived(entry):
    """The label -> [old, new] changes a derived-fields recorder put on a log entry."""
    return next(
        record["data"]["changes"]
        for record in entry.data.values()
        if isinstance(record, dict) and record.get("slug") == "derived-fields"
    )


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
class CheckoutTestCase(TestCase):
    def setUp(self):
        enable_plugins(self)
        seed_default_types()
        self.user = UserProfile.objects.create(
            email="sar@example.test", display_name="SAR Driver", is_superuser=True
        )
        self.client.force_login(self.user)
        self.location = EquipmentLocation.objects.create(name="B1")
        self.bag = Equipment.objects.create(title="Akuttsekk", location=self.location, amount=10)
        self.stretcher = Equipment.objects.create(title="Baare", location=self.location, amount=4)
        self.vehicle = Vehicle.objects.create(name="SAR vehicle")

    def drive_out(self, end=True):
        drive = VehicleBooking.objects.start(
            self.user, self.vehicle, drive_type=DriveType.objects.sar_drive_type()
        )
        DepoRecord.objects.set_packed(drive, [self.bag.pk, self.stretcher.pk])
        if end:
            drive.end()
        return DepoRecord.objects.get(drive_id=drive.pk)

    def by_hand(self, *pieces, purpose="Kurs", drive=None, plans=()):
        chosen = (
            {"purpose": f"drive-{drive.pk}"}
            if drive
            else {"purpose": "other", "other_purpose": purpose}
        )
        self.client.post(reverse("depo:checkout_start"), chosen)
        self.client.post(
            reverse("depo:checkout_packing_list"), {"plans": [plan.pk for plan in plans]}
        )
        return self.client.post(
            reverse("depo:checkout_booking_packing"),
            {"packed": [piece.pk for piece in pieces]},
        )

    def rows(self):
        return list(self.client.get(reverse("depo:overview")).context["equipment_in_use"])

    def shelf(self):
        self.bag.refresh_from_db()
        self.stretcher.refresh_from_db()
        return self.bag.amount, self.stretcher.amount

    def detail(self, checkout):
        return reverse("depo:checkout_detail", args=[checkout.pk])

    def check_in(self, checkout, pieces=None):
        pieces = pieces or [item.equipment for item in checkout.items.out()]
        self.client.post(
            reverse("depo:checkin"),
            {
                "checkout": [checkout.pk],
                "confirm": "true",
                "pieces": [piece.pk for piece in pieces],
            },
        )
        control = runs().get(completed_at=None)
        self.client.post(
            reverse("depo:checkin_control", args=[control.pk]),
            {"ok": [piece.pk for piece in control.equipment.all()]},
        )
        return self.client.post(reverse("depo:checkin_control_summary", args=[control.pk]))

    def member(self, *permissions):
        person = UserProfile.objects.create(email="crew@example.test", display_name="Crew")
        for permission in permissions:
            assign_perm(PERMISSIONS[permission], person)
        return person


class EquipmentOrderTestCase(TestCase):
    def setUp(self):
        enable_plugins(self)
        seed_default_types()
        self.user = UserProfile.objects.create(
            email="orders@example.test", display_name="Orders", is_superuser=True
        )
        self.client.force_login(self.user)
        self.equipment = Equipment.objects.create(
            title="Akuttsekk", location=EquipmentLocation.objects.create(name="B-13"), amount=2
        )

    def depo_run(self, order_items):
        run = DepoRecord.objects.create(user=self.user, order_items=order_items)
        DepoItem.objects.create(record=run, equipment=self.equipment)
        return run


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
class DrivingTestCase(TestCase):
    def setUp(self):
        enable_plugins(self)
        seed_default_types()
        self.now = timezone.now()
        self.user = self.driver("driver@example.test")
        self.vehicle = Vehicle.objects.create(name="Rescue 1", mileage=1000)
        self.equipment = Equipment.objects.create(
            title="Radio", amount=5, location=EquipmentLocation.objects.create(name="Store")
        )
        self.plan = EquipmentList.objects.create(name="Aksjon Barmark", kind=EquipmentList.PACKING)
        EquipmentListItem.objects.create(equipment_list=self.plan, equipment=self.equipment)
        self.client.force_login(self.user)

    def driver(self, email):
        user = UserProfile.objects.create(email=email, display_name=email)
        for permission in DRIVING_GRANTS:
            assign_perm(permission, user)
        return user

    def booking_for(self, vehicle, user):
        return Booking.objects.create(
            title="Transport to the exercise",
            starts_at=self.now - timedelta(hours=1),
            ends_at=self.now + timedelta(hours=3),
            booked_by=user,
            vehicle=vehicle,
        )

    def sar_mode(self):
        self.client.get(f"{reverse('vehicles:vehicle_list')}?sar=1")

    def start(self, **payload):
        sar = DriveType.objects.sar_drive_type()
        if payload.get("vehicle"):
            payload.setdefault("purpose", str(DriveType.objects.get(name="Course").pk))
        if sar and str(payload.get("purpose", "")) == str(sar.pk):
            self.sar_mode()
        return self.client.post(reverse("vehicles:drive_start"), payload)

    def check_out(self, plan=True):
        if plan:
            self.client.post(reverse("depo:equipmentlist_list"), {"plans": [self.plan.pk]})
        return self.client.post(reverse("depo:booking_packing"), {"packed": [self.equipment.pk]})

    def end(self, **payload):
        return self.client.post(reverse("vehicles:drive_end"), payload)

    def check_in(self, checkout):
        pieces = checkout.items.out().values_list("equipment", flat=True)
        self.client.post(
            reverse("depo:checkin"),
            {"checkout": [checkout.pk], "confirm": "true", "pieces": sorted(pieces)},
        )
        control = DepoRecord.objects.get(flow=DepoRecord.Flow.CHECK_IN, completed_at=None)
        self.client.post(
            reverse("depo:checkin_control", args=[control.pk]),
            {"ok": [piece.pk for piece in control.equipment.all()]},
        )
        return self.client.post(reverse("depo:checkin_control_summary", args=[control.pk]))

    def checkout_of(self, drive):
        return DepoRecord.objects.get(drive_id=drive.pk)


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
class CapabilityTestCase(TestCase):
    def setUp(self):
        enable_plugins(self)
        seed_default_types()
        self.user = UserProfile.objects.create(
            email="member@example.test", display_name="Member", is_active=True
        )
        self.group = Group.objects.create(name="Crew")
        self.user.groups.add(self.group)
        self.other = UserProfile.objects.create(
            email="other@example.test", display_name="Other", is_active=True
        )
        self.client.force_login(self.user)

        self.location = EquipmentLocation.objects.create(name="Shelf A")
        self.equipment = Equipment.objects.create(title="Radio", amount=4, location=self.location)
        self.plan = EquipmentList.objects.create(name="Aksjon", kind=EquipmentList.PACKING)
        self.item = EquipmentListItem.objects.create(
            equipment_list=self.plan, equipment=self.equipment
        )
        self.vehicle = Vehicle.objects.create(name="Testbil 1", type=Vehicle.CAR, mileage=1000)
        self.sar = DriveType.objects.sar_drive_type()
        self.now = timezone.now()

    def grant(self, *permissions, obj=None):
        for permission in permissions:
            assign_perm(permission, self.group, obj)

    def revoke(self, *permissions, obj=None):
        for permission in permissions:
            remove_perm(permission, self.group, obj)

    def assertAllowed(self, response):
        self.assertIn(response.status_code, (200, 302), response.status_code)

    def assertRefused(self, response):
        self.assertEqual(response.status_code, 403, response.status_code)

    def assertHidden(self, response):
        self.assertEqual(response.status_code, 404, response.status_code)


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
class SharedResourceTestCase(TestCase):
    def setUp(self):
        enable_plugins(self)
        seed_default_types()
        self.user = UserProfile.objects.create(
            email="planner@example.test",
            display_name="Planner",
            is_superuser=True,
            preferred_language="en",
        )
        self.event = Event.all_objects.create(
            title="Exercise", active=True, type=EventType.objects.create(title="Training")
        )
        self.now = timezone.now()
        self.equipment = Equipment.objects.create(
            title="Radio", amount=3, location=EquipmentLocation.objects.create(name="Store")
        )
        self.packing = EquipmentList.objects.create(name="Packing", kind=EquipmentList.PACKING)
        EquipmentListItem.objects.create(equipment_list=self.packing, equipment=self.equipment)

    def shift(self, start, end):
        return Shift.objects.create(
            event=self.event,
            meeting_time=self.now + timedelta(hours=start),
            start_time=self.now + timedelta(hours=start),
            end_time=self.now + timedelta(hours=end),
        )


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
class VehicleTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        enable_plugins()
        seed_default_types()
        cls.booker = UserProfile.objects.create(email="booker@example.test", display_name="Booker")
        group = Group.objects.create(name="Bookers")
        grant(
            group,
            "vehicles.view_vehicle",
            "vehicles.view_position_vehicle",
            "vehicles.change_vehicle",
            "vehicles.view_booking",
            "vehicles.add_booking",
            "vehicles.add_vehicle_log",
            "vehicles.change_vehicle_booking",
        )
        cls.booker.groups.add(group)
        cls.viewer = UserProfile.objects.create(email="viewer@example.test", display_name="Viewer")
        cls.car = Vehicle.objects.create(
            name="Vehicle 51",
            type=Vehicle.CAR,
            model="Station Wagon",
            sender="000000000000000",
        )
        cls.car2 = Vehicle.objects.create(
            name="Vehicle 52",
            type=Vehicle.CAR,
            model="Transport Van",
        )
        cls.boat = Vehicle.objects.create(
            name="Boat 66",
            type=Vehicle.BOAT,
            sender="257790190",
        )


class ConcurrencyTestCase(TransactionTestCase):
    def setUp(self):
        enable_plugins(self)
        seed_default_types()
        self.user = UserProfile.objects.create(
            email="concurrency@example.test", display_name="Planner", is_superuser=True
        )
        self.equipment = Equipment.objects.create(
            title="Radio", amount=2, location=EquipmentLocation.objects.create(name="Equipment")
        )
        self.start = timezone.now()

    def race(self, *actions):
        barrier = Barrier(len(actions))

        def run(action):
            try:
                barrier.wait(timeout=10)
                action()
                return "saved"
            except (PermissionDenied, ValidationError):
                return "rejected"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(actions)) as executor:
            outcomes = list(executor.map(run, actions))
        self.assertCountEqual(outcomes, ["saved", "rejected"])

    def driver(self, name):
        return UserProfile.objects.create(
            email=f"{name}@example.test", display_name=name, is_superuser=True
        )

    def request(self, user, name, *args, **data):
        request = RequestFactory().post(reverse(name, args=args), data)
        request.user = user
        request.session = {}
        request._messages = FallbackStorage(request)
        return request

    def end_drive(self, user):
        return DriveEndView.as_view()(
            self.request(user, "vehicles:drive_end", mileage="100", fuel="50")
        ).status_code


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
class ResourcekitsTestCase(TestCase):
    def setUp(self):
        super().setUp()
        enable_plugins(self)
        self.client.cookies[django_settings.LANGUAGE_COOKIE_NAME] = "en"


class InventoryTestCase(ResourcekitsTestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfile.objects.create(
            email="stock@example.test",
            display_name="Stock",
            is_superuser=True,
            preferred_language="en",
        )
        self.equipment = Equipment.objects.create(
            title="Batteries", amount=10, location=EquipmentLocation.objects.create(name="Store")
        )


class SharedResourceTestCase(ResourcekitsTestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfile.objects.create(
            email="planner@example.test",
            display_name="Planner",
            is_superuser=True,
            preferred_language="en",
        )
        self.event = Event.all_objects.create(
            title="Exercise", active=True, type=EventType.objects.create(title="Training")
        )
        self.now = timezone.now()
        self.equipment = Equipment.objects.create(
            title="Radio", amount=3, location=EquipmentLocation.objects.create(name="Store")
        )
        self.packing = EquipmentList.objects.create(name="Packing", kind=EquipmentList.PACKING)
        EquipmentListItem.objects.create(equipment_list=self.packing, equipment=self.equipment)

    def shift(self, start, end):
        return Shift.objects.create(
            event=self.event,
            meeting_time=self.now + timedelta(hours=start),
            start_time=self.now + timedelta(hours=start),
            end_time=self.now + timedelta(hours=end),
        )


class CapabilityTestCase(ResourcekitsTestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfile.objects.create(
            email="member@example.test",
            display_name="Member",
            is_active=True,
            preferred_language="en",
        )
        self.group = Group.objects.create(name="Crew")
        self.user.groups.add(self.group)
        self.other = UserProfile.objects.create(
            email="other@example.test",
            display_name="Other",
            is_active=True,
            preferred_language="en",
        )
        self.client.force_login(self.user)

        self.location = EquipmentLocation.objects.create(name="Shelf A")
        self.equipment = Equipment.objects.create(title="Radio", amount=4, location=self.location)
        self.plan = EquipmentList.objects.create(name="Aksjon", kind=EquipmentList.PACKING)
        self.item = EquipmentListItem.objects.create(
            equipment_list=self.plan, equipment=self.equipment
        )
        self.now = timezone.now()

    def grant(self, *permissions, obj=None):
        for permission in permissions:
            assign_perm(permission, self.group, obj)

    def revoke(self, *permissions, obj=None):
        for permission in permissions:
            remove_perm(permission, self.group, obj)

    def assertAllowed(self, response):
        self.assertIn(response.status_code, (200, 302), response.status_code)

    def assertRefused(self, response):
        self.assertEqual(response.status_code, 403, response.status_code)

    def assertHidden(self, response):
        self.assertEqual(response.status_code, 404, response.status_code)
