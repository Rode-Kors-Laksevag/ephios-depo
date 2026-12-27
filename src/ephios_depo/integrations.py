"""Optional runtime integrations for ephios-depo (vehicles, deviations, documents).

ephios-depo is fully standalone on pure stock ephios >= 0.27. When optional plugins
are also installed and enabled, these helpers detect them lazily without introducing
any hard package or database foreign-key dependencies.
"""

from django.apps import apps as django_apps
from django.contrib.contenttypes.models import ContentType

from ephios.core.plugins import is_receiver_path_enabled


def vehicles_installed():
    return django_apps.apps_ready and django_apps.is_installed("ephios_vehicles")


def has_vehicles():
    return vehicles_installed() and is_receiver_path_enabled("ephios_vehicles")


def deviations_installed():
    return django_apps.apps_ready and django_apps.is_installed("ephios_deviations")


def has_deviations():
    return deviations_installed() and is_receiver_path_enabled("ephios_deviations")


def documents_installed():
    return django_apps.apps_ready and "documents" in django_apps.app_configs


def get_vehicle_model():
    if not vehicles_installed():
        return None
    try:
        return django_apps.get_model("vehicles", "Vehicle")
    except LookupError:
        return None


def get_vehicle_booking_model():
    if not vehicles_installed():
        return None
    try:
        return django_apps.get_model("vehicles", "VehicleBooking")
    except LookupError:
        return None


def get_vehicle_tracker_model():
    if not vehicles_installed():
        return None
    try:
        return django_apps.get_model("vehicles", "VehicleTracker")
    except LookupError:
        return None


def get_deviation_model():
    if not deviations_installed():
        return None
    try:
        return django_apps.get_model("deviations", "Deviation")
    except LookupError:
        return None


def get_deviation_type_model():
    if not deviations_installed():
        return None
    try:
        return django_apps.get_model("deviations", "DeviationType")
    except LookupError:
        return None


def vehicle_content_type():
    Vehicle = get_vehicle_model()
    if Vehicle is None:
        return None
    return ContentType.objects.get_for_model(Vehicle)


def vehicle_content_type_id():
    ct = vehicle_content_type()
    return ct.pk if ct is not None else None


def is_vehicle_instance(obj):
    Vehicle = get_vehicle_model()
    return Vehicle is not None and isinstance(obj, Vehicle)
