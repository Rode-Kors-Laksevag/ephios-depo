from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.urls import reverse_lazy
from django.utils.functional import cached_property
from django.views.generic import FormView

from ephios.extra.mixins import CustomPermissionRequiredMixin
from ephios_depot.forms import EquipmentLocationFormset
from ephios_depot.models import EquipmentLocation
from ephios_depot.views.equipment import EquipmentDeleteView


class EquipmentLocationSetUpdateView(CustomPermissionRequiredMixin, FormView):
    permission_required = (
        "depot.add_equipment_location",
        "depot.change_equipment_location",
        "depot.delete_equipment_location",
    )
    any_perm = True
    form_class = EquipmentLocationFormset
    template_name = "depot/equipmentlocations_form.html"
    success_url = reverse_lazy("depot:equipment_list")

    @cached_property
    def can_change(self):
        return self.request.user.has_perm("depot.change_equipment_location")

    @cached_property
    def can_delete(self):
        return self.request.user.has_perm("depot.delete_equipment_location")

    def get_form_kwargs(self):
        locations = EquipmentLocation.objects.viewable_by(self.request.user)
        return {
            "queryset": locations if self.can_change or self.can_delete else locations.none(),
            **super().get_form_kwargs(),
        }

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        for entry in form.forms:
            location = entry.instance
            if location.pk and not self.can_change:
                for field in entry.fields.values():
                    field.disabled = True
            if location.pk and not self.can_delete:
                entry.deletable = False
        return form

    def form_valid(self, form):
        deleted = form.deleted_forms
        pk_name = form.model._meta.pk.name
        for entry in form.forms:
            location = getattr(entry, "cleaned_data", {}).get(pk_name)
            if entry in deleted:
                continue
            if location is not None:
                allowed = not entry.has_changed() or self.can_change
            elif entry.has_changed():
                allowed = self.request.user.has_perm("depot.add_equipment_location")
            else:
                continue
            if not allowed:
                raise PermissionDenied
        with transaction.atomic():
            form.save()
        return super().form_valid(form)


class EquipmentLocationDeleteView(EquipmentDeleteView):
    permission_required = "depot.delete_equipment_location"
    accept_object_perms = False
    http_method_names = ["get", "post", "head", "options"]
    model = EquipmentLocation
    template_name = "depot/equipmentlocation_confirm_delete.html"
    success_url = reverse_lazy("depot:equipment_locations")
    protected_message = None

    def get_context_data(self, **kwargs):
        return {**super().get_context_data(**kwargs), "in_use": self.object.equipment_set.exists()}
