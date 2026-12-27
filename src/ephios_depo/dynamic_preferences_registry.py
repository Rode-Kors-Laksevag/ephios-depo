from django import forms
from django.utils.translation import gettext_lazy as _
from dynamic_preferences.preferences import Section
from dynamic_preferences.registries import global_preferences_registry
from dynamic_preferences.types import IntegerPreference, StringPreference

from ephios.core.dynamic_preferences_registry import internal_section
from ephios_depo.integrations import get_deviation_type_model

depo_global_section = Section("depo", verbose_name=_("Depot"))


def _validate_coordinate(value, minimum, maximum):
    text = (value or "").strip()
    if not text:
        return
    try:
        coord = float(text)
    except ValueError:
        raise forms.ValidationError(_("Enter a valid number.")) from None
    if not (minimum <= coord <= maximum):
        raise forms.ValidationError(
            _("Ensure this value is between %(min)s and %(max)s.")
            % {"min": minimum, "max": maximum}
        )


@global_preferences_registry.register
class GeozoneLatitude(StringPreference):
    name = "geozone_latitude"
    verbose_name = _("Depot geozone latitude")
    help_text = _(
        "Home base latitude in decimal degrees (for example 60.387) used for automatic "
        "vehicle geozone and low-fuel deviation reporting. Leave empty to disable."
    )
    section = depo_global_section
    default = ""
    required = False

    def validate(self, value):
        _validate_coordinate(value, -90.0, 90.0)


@global_preferences_registry.register
class GeozoneLongitude(StringPreference):
    name = "geozone_longitude"
    verbose_name = _("Depot geozone longitude")
    help_text = _(
        "Home base longitude in decimal degrees (for example 5.298) used for automatic "
        "vehicle geozone and low-fuel deviation reporting. Leave empty to disable."
    )
    section = depo_global_section
    default = ""
    required = False

    def validate(self, value):
        _validate_coordinate(value, -180.0, 180.0)


@global_preferences_registry.register
class GeozoneRadiusMeters(IntegerPreference):
    name = "geozone_radius_meters"
    verbose_name = _("Depot geozone radius (meters)")
    help_text = _(
        "Half-width in meters of the home base geozone box around the configured coordinates."
    )
    section = depo_global_section
    default = 300
    field_kwargs = {"min_value": 1}


class _DeviationTypePreference(StringPreference):
    section = internal_section
    default = ""
    required = False

    @classmethod
    def get_value(cls):
        DeviationType = get_deviation_type_model()
        if DeviationType is None:
            return None
        pk = global_preferences_registry.manager().get(f"internal__{cls.name}", no_cache=True)
        return DeviationType.objects.filter(pk=pk).first() if pk and str(pk).isdigit() else None


@global_preferences_registry.register
class DepotDeviationType(_DeviationTypePreference):
    name = "depo_depot_deviation_type"


@global_preferences_registry.register
class VehicleDeviationType(_DeviationTypePreference):
    name = "depo_vehicle_deviation_type"
