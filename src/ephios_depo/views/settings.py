from django.contrib.messages.views import SuccessMessageMixin
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views.generic import FormView
from dynamic_preferences.forms import global_preference_form_builder

from ephios.extra.mixins import StaffRequiredMixin


class DepoSettingsView(StaffRequiredMixin, SuccessMessageMixin, FormView):
    template_name = "depo/settings.html"
    success_message = _("Settings saved successfully.")

    def get_form_class(self):
        return global_preference_form_builder(section="depo")

    def form_valid(self, form):
        form.update_preferences()
        return super().form_valid(form)

    def get_success_url(self):
        return reverse("depo:settings")
