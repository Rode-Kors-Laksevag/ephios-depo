from django.urls import reverse
from django.views.generic import DetailView, TemplateView

from ephios.extra.mixins import CustomPermissionRequiredMixin
from ephios_depot.forms import CheckoutFilterForm
from ephios_depot.integrations import has_vehicles
from ephios_depot.models import (
    DepotDeviationLink,
    DepotItem,
    DepotRecord,
    Equipment,
    by_shelf,
    hydrate_vehicle_refs,
    reports_deviations,
    tone,
)

EQUIPMENT_IN_USE_LIMIT = 200


def checkouts():
    return DepotRecord.objects.filter(flow=DepotRecord.Flow.CHECK_OUT).active()


def back_url(user, flow=None):
    """Where a Depot page leads back to: Maintenance, Depot Control, the vehicles, or the start page."""
    if flow == DepotRecord.Flow.MAINTENANCE:
        return reverse("depot:schedule")
    if user.has_perm("depot.manage_equipment"):
        return reverse("depot:overview")
    if has_vehicles() and user.has_perm("vehicles.view_vehicle"):
        return reverse("vehicles:vehicle_list")
    return reverse("core:home")


class OverviewView(CustomPermissionRequiredMixin, TemplateView):
    permission_required = "depot.manage_equipment"
    template_name = "depot/overview.html"

    def get_context_data(self, **kwargs):
        records = checkouts()
        filter_form = CheckoutFilterForm(self.request.GET or None, checkouts=records)
        in_use = list(
            filter_form
            .filter_checkouts(records)
            .with_people()
            .with_counts()
            .prefetch_related("items__equipment__location", "deviation_links")[
                :EQUIPMENT_IN_USE_LIMIT
            ]
        )
        hydrate_vehicle_refs(in_use)
        return super().get_context_data(
            equipment_in_use=in_use,
            filter_form=filter_form,
            **kwargs,
        )


class CheckoutDetailView(CustomPermissionRequiredMixin, DetailView):
    permission_required = "depot.manage_equipment"
    accept_object_perms = False
    template_name = "depot/checkout_detail.html"
    context_object_name = "checkout"
    queryset = DepotRecord.objects.filter(flow=DepotRecord.Flow.CHECK_OUT).with_people()

    def get_context_data(self, **kwargs):
        items = self.object.items if self.object.completed_at else self.object.items.out()
        listed = dict(items.values_list("equipment", "contents"))
        pieces = Equipment.objects.filter(pk__in=listed).with_related()
        check_ins = {
            item.equipment_id: item.record
            for item in DepotItem.objects.filter(returns__record=self.object).select_related(
                "record"
            )
        }
        reported = set(
            DepotDeviationLink.objects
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
