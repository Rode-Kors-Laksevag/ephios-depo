from django import forms
from django.contrib import messages
from django.http import Http404
from django.shortcuts import redirect
from django.utils.translation import gettext_lazy as _
from django.views import View
from dynamic_preferences.registries import global_preferences_registry

from ephios.extra.mixins import CustomPermissionRequiredMixin
from ephios_depot.dynamic_preferences_registry import DepotDeviationType
from ephios_depot.integrations import get_deviation_type_model
from ephios_depot.models import reports_deviations


class DepotDeviationCategoryForm(forms.Form):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        DeviationType = get_deviation_type_model()
        if DeviationType is not None:
            self.fields["depot_deviation_type"] = forms.ModelChoiceField(
                queryset=DeviationType.objects.all(),
                required=False,
                label=_("Default depot deviation category"),
                help_text=_(
                    "Assigned automatically to depot controls, check-ins, maintenance runs, "
                    "and stock shortfalls."
                ),
                initial=DepotDeviationType.get_value(),
            )

    def save(self):
        if "depot_deviation_type" not in self.fields:
            return
        chosen = self.cleaned_data.get("depot_deviation_type")
        global_preferences_registry.manager()["internal__depot_deviation_type"] = (
            str(chosen.pk) if chosen is not None else ""
        )


class DepotDeviationCategoryView(CustomPermissionRequiredMixin, View):
    permission_required = "deviations.change_deviationtype"
    accept_object_perms = False
    http_method_names = ["post"]

    def post(self, request, *args, **kwargs):
        if not reports_deviations():
            raise Http404
        form = DepotDeviationCategoryForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, _("Default depot deviation category saved."))
        return redirect("deviations:deviationtype_list")
