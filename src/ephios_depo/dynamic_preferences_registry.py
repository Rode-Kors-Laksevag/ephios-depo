from dynamic_preferences.registries import global_preferences_registry
from dynamic_preferences.types import StringPreference

from ephios.core.dynamic_preferences_registry import internal_section
from ephios_depo.integrations import get_deviation_type_model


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
