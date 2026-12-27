from django.contrib.auth.mixins import LoginRequiredMixin
from django.urls import reverse, reverse_lazy
from django.utils.translation import gettext_lazy as _
from django.views.generic import RedirectView, TemplateView

from ephios.extra.mixins import CustomPermissionRequiredMixin
from ephios_depo._compat import buttons_for

DEPO_PERMISSIONS = (
    "depo.manage_equipment",
    "depo.approve_equipment_order",
    "depo.receive_equipment_order",
)


DEPO_BUTTONS = [
    {
        "label": _("Depo control"),
        "icon": "fa-warehouse",
        "url": reverse_lazy("depo:index"),
        "sort": 10,
        "any_permissions": DEPO_PERMISSIONS,
    },
]

# Stock-ephios fallback when core does not expose page_buttons (so /depo/ stays complete).
RESOURCEKITS_FALLBACK_BUTTONS = [
    {
        "label": _("Equipment"),
        "icon": "fa-boxes",
        "url": reverse_lazy("resourcekits:equipment_list"),
        "sort": 20,
        "plugin": "ephios_resourcekits",
        "permission": "resourcekits.view_equipment",
    },
    {
        "label": _("Packing list"),
        "icon": "fa-clipboard-list",
        "url": reverse_lazy("resourcekits:equipmentlist_list"),
        "sort": 30,
        "plugin": "ephios_resourcekits",
        "permission": "resourcekits.view_equipment_list",
    },
]


class LandingView(LoginRequiredMixin, TemplateView):
    template_name = "depo/landing.html"

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            action_buttons=buttons_for(
                self.request, "depo", DEPO_BUTTONS, fallback=RESOURCEKITS_FALLBACK_BUTTONS
            ),
            **kwargs,
        )


class IndexView(CustomPermissionRequiredMixin, RedirectView):
    permission_required = DEPO_PERMISSIONS
    any_perm = True
    http_method_names = ["get"]

    def get_redirect_url(self, *args, **kwargs):
        if self.request.user.has_perm("depo.manage_equipment"):
            return reverse("depo:overview")
        return reverse("depo:equipment_order_list")
