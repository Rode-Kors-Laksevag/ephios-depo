from django.utils.translation import gettext_lazy as _

from ephios.core.plugins import PluginConfig


class PluginApp(PluginConfig):
    name = "ephios_depo"
    label = "depo"

    class EphiosPluginMeta:
        name = _("Depo Control")
        author = "Laksevåg Røde Kors"
        description = _(
            "Equipment inventory, storage locations, packing lists, depot control, "
            "check-out/check-in, order requests, maintenance scheduling, and work orders."
        )

    def ready(self):
        from . import signals  # noqa: F401
