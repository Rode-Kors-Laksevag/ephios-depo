from django.utils.translation import gettext_lazy as _

from ephios.core.plugins import PluginConfig


class PluginApp(PluginConfig):
    name = "ephios_depo"
    label = "depo"

    class EphiosPluginMeta:
        name = _("Depo Control")
        author = "Laksevåg Røde Kors"
        description = _(
            "This plugin adds inventory control, equipment check-out/check-in, "
            "orders, and maintenance scheduling, and integrates with the deviations "
            "plugin when both are activated."
        )

    def ready(self):
        from . import signals  # noqa: F401
