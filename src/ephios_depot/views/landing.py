from django.contrib.auth.mixins import LoginRequiredMixin
from django.urls import reverse, reverse_lazy
from django.utils.translation import gettext_lazy as _
from django.views.generic import RedirectView, TemplateView

from ephios.extra.mixins import CustomPermissionRequiredMixin

DEPOT_PERMISSIONS = (
    "depot.manage_equipment",
    "depot.approve_equipment_order",
    "depot.receive_equipment_order",
)


def depot_action_buttons(user):
    """Return the depot landing page action buttons available to ``user``."""
    buttons = []
    if any(user.has_perm(permission) for permission in DEPOT_PERMISSIONS):
        buttons.append({
            "label": _("Depot control"),
            "icon": "fa-warehouse",
            "url": reverse_lazy("depot:index"),
        })
    if user.has_perm("depot.view_equipment"):
        buttons.append({
            "label": _("Equipment"),
            "icon": "fa-boxes",
            "url": reverse_lazy("depot:equipment_list"),
        })
    if user.has_perm("depot.view_equipment_list"):
        buttons.append({
            "label": _("Packing list"),
            "icon": "fa-clipboard-list",
            "url": reverse_lazy("depot:equipmentlist_list"),
        })
    return buttons


class LandingView(LoginRequiredMixin, TemplateView):
    template_name = "depot/landing.html"

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            action_buttons=depot_action_buttons(self.request.user),
            **kwargs,
        )


class IndexView(CustomPermissionRequiredMixin, RedirectView):
    permission_required = DEPOT_PERMISSIONS
    any_perm = True
    http_method_names = ["get"]

    def get_redirect_url(self, *args, **kwargs):
        if self.request.user.has_perm("depot.manage_equipment"):
            return reverse("depot:overview")
        return reverse("depot:equipment_order_list")
