from dynamic_preferences.exceptions import NotFoundInRegistry
from dynamic_preferences.registries import global_preferences_registry
from dynamic_preferences.types import StringPreference

from ephios.core.dynamic_preferences_registry import internal_section
from ephios_depot.integrations import get_deviation_type_model


class _DeviationTypePreference(StringPreference):
    section = internal_section
    default = ""
    required = False

    @classmethod
    def _lookup_keys(cls):
        return (f"internal__{cls.name}",)

    @classmethod
    def get_value(cls):
        DeviationType = get_deviation_type_model()
        if DeviationType is None:
            return None
        preferences = global_preferences_registry.manager()
        for key in cls._lookup_keys():
            try:
                pk = preferences.get(key, no_cache=True)
            except (KeyError, NotFoundInRegistry):
                continue
            if pk and str(pk).isdigit():
                found = DeviationType.objects.filter(pk=pk).first()
                if found is not None:
                    return found
        return None


@global_preferences_registry.register
class DepotDeviationType(_DeviationTypePreference):
    name = "depot_deviation_type"


@global_preferences_registry.register
class VehicleDeviationType(_DeviationTypePreference):
    name = "depot_vehicle_deviation_type"

    @classmethod
    def _lookup_keys(cls):
        # Prefer the setting owned by ephios-vehicles when configured, falling back to legacy depot pref.
        return ("internal__vehicles_deviation_type", f"internal__{cls.name}")
