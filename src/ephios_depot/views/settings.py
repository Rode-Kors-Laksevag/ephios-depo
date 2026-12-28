from django import forms
from django.contrib.messages.views import SuccessMessageMixin
from django.http import Http404
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views.generic import FormView
from dynamic_preferences.registries import global_preferences_registry

from ephios.extra.mixins import StaffRequiredMixin
from ephios_depot.dynamic_preferences_registry import DepotDeviationType
from ephios_depot.integrations import get_deviation_type_model
from ephios_depot.models import reports_deviations


class DepotSettingsForm(forms.Form):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        DeviationType = get_deviation_type_model()
        if DeviationType is not None:
            self.fields["depot_deviation_type"] = forms.ModelChoiceField(
                queryset=DeviationType.objects.all(),
                required=False,
                label=_("Default depot deviation category"),
                help_text=_(
                    "Category assigned automatically to deviations reported during depot controls, "
                    "check-ins, maintenance runs, and stock shortfalls."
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


class DepotSettingsView(StaffRequiredMixin, SuccessMessageMixin, FormView):
    template_name = "depot/settings.html"
    form_class = DepotSettingsForm
    success_message = _("Settings saved successfully.")

    def dispatch(self, request, *args, **kwargs):
        if not reports_deviations():
            raise Http404
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        form.save()
        return super().form_valid(form)

    def get_success_url(self):
        return reverse("depot:settings")
