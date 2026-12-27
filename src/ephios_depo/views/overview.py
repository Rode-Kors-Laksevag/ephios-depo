from django.urls import reverse
from django.views.generic import DetailView, TemplateView

from ephios.core.plugins import is_receiver_path_enabled
from ephios.extra.mixins import CustomPermissionRequiredMixin
from ephios_depo.forms import CheckoutFilterForm
from ephios_depo.models import (
    DepoDeviationLink,
    DepoItem,
    DepoRecord,
    by_shelf,
    reports_deviations,
    tone,
)
from ephios_resourcekits.models import Equipment

EQUIPMENT_IN_USE_LIMIT = 200


def checkouts():
    return DepoRecord.objects.filter(flow=DepoRecord.Flow.CHECK_OUT).active()


def back_url(user, flow=None):
    """Where a Depo page leads back to: Maintenance, Depo Control, the vehicles, or the start page."""
    if flow == DepoRecord.Flow.MAINTENANCE:
        return reverse("depo:schedule")
    if user.has_perm("depo.manage_equipment"):
        return reverse("depo:overview")
    if is_receiver_path_enabled("ephios_vehicles") and user.has_perm("vehicles.view_vehicle"):
        return reverse("vehicles:vehicle_list")
    return reverse("core:home")


class OverviewView(CustomPermissionRequiredMixin, TemplateView):
    permission_required = "depo.manage_equipment"
    template_name = "depo/overview.html"

    def get_context_data(self, **kwargs):
        records = checkouts()
        filter_form = CheckoutFilterForm(self.request.GET or None, checkouts=records)
        return super().get_context_data(
            equipment_in_use=list(
                filter_form
                .filter_checkouts(records)
                .with_people()
                .with_counts()
                .prefetch_related("items__equipment__location", "deviation_links")[
                    :EQUIPMENT_IN_USE_LIMIT
                ]
            ),
            filter_form=filter_form,
            **kwargs,
        )


class CheckoutDetailView(CustomPermissionRequiredMixin, DetailView):
    permission_required = "depo.manage_equipment"
    accept_object_perms = False
    template_name = "depo/checkout_detail.html"
    context_object_name = "checkout"
    queryset = DepoRecord.objects.filter(flow=DepoRecord.Flow.CHECK_OUT).with_people()

    def get_context_data(self, **kwargs):
        """The pieces still out, or every piece it took once it is checked in."""
        items = self.object.items if self.object.completed_at else self.object.items.out()
        listed = dict(items.values_list("equipment", "contents"))
        pieces = Equipment.objects.filter(pk__in=listed).with_related()
        check_ins = {
            item.equipment_id: item.record
            for item in DepoItem.objects.filter(returns__record=self.object).select_related(
                "record"
            )
        }
        reported = set(
            DepoDeviationLink.objects
            .filter(record__in=set(check_ins.values()), equipment__isnull=False)
            .values_list("record_id", "equipment_id")
            if reports_deviations()
            else ()
        )
        for piece in pieces:
            piece.listed = listed[piece.pk]
            if record := check_ins.get(piece.pk):
                piece_id = str(piece.pk)
                result = record.results.get(piece_id)
                piece.tone = tone(
                    result is not None,
                    any(str(row["id"]) == piece_id for row in record.order_items),
                    (record.pk, piece.pk) in reported,
                    isinstance(result, dict) and result.get("finding"),
                )
        return super().get_context_data(pieces=by_shelf(pieces), **kwargs)
