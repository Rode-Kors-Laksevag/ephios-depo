"""Optional companion plugin lookups for ephios-depo."""

from django.apps import apps as django_apps


def deviations_installed():
    """Whether the optional ephios_deviations app is installed in Django."""
    return django_apps.apps_ready and django_apps.is_installed("ephios_deviations")


def get_deviation_model():
    """Return the Deviation model if ephios_deviations is installed, else None."""
    if not deviations_installed():
        return None
    try:
        return django_apps.get_model("deviations", "Deviation")
    except LookupError:
        return None


def get_deviation_type_model():
    """Return the DeviationType model if ephios_deviations is installed, else None."""
    if not deviations_installed():
        return None
    try:
        return django_apps.get_model("deviations", "DeviationType")
    except LookupError:
        return None
