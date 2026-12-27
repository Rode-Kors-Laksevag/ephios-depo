from django.contrib.auth.mixins import LoginRequiredMixin
from django.urls import reverse, reverse_lazy
from django.utils.translation import gettext_lazy as _
from django.views.generic import RedirectView, TemplateView

from ephios.core.plugins import is_receiver_path_enabled
from ephios.extra.mixins import CustomPermissionRequiredMixin

DEPO_PERMISSIONS = (
    "depo.manage_equipment",
    "depo.approve_equipment_order",
    "depo.receive_equipment_order",
)


def depot_action_buttons(user):
    """Return the depot landing page action buttons available to ``user``."""
    buttons = []
    if any(user.has_perm(permission) for permission in DEPO_PERMISSIONS):
        buttons.append({
            "label": _("Depo control"),
            "icon": "fa-warehouse",
            "url": reverse_lazy("depo:index"),
        })
    if is_receiver_path_enabled("ephios_resourcekits"):
        if user.has_perm("resourcekits.view_equipment"):
            buttons.append({
                "label": _("Equipment"),
                "icon": "fa-boxes",
                "url": reverse_lazy("resourcekits:equipment_list"),
            })
        if user.has_perm("resourcekits.view_equipment_list"):
            buttons.append({
                "label": _("Packing list"),
                "icon": "fa-clipboard-list",
                "url": reverse_lazy("resourcekits:equipmentlist_list"),
            })
    return buttons


class LandingView(LoginRequiredMixin, TemplateView):
    template_name = "depo/landing.html"

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            action_buttons=depot_action_buttons(self.request.user),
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
