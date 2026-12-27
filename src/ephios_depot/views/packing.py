from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import Http404
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.dateparse import parse_datetime
from django.utils.decorators import method_decorator
from django.utils.translation import gettext_lazy as _
from django.views.generic import TemplateView

from ephios.core.plugins import is_receiver_path_enabled
from ephios.extra.mixins import CustomPermissionRequiredMixin
from ephios_depot.integrations import (
    get_vehicle_booking_model,
    get_vehicle_model,
    has_vehicles,
)
from ephios_depot.models import (
    CHECKOUT_SESSION_KEY,
    DepotRecord,
    Equipment,
    EquipmentList,
    EquipmentListItem,
)
from ephios_depot.views.equipmentlist import (
    EquipmentListListView,
    packing_sections,
    posted_ids,
)


def packing_target(request, checkout):
    """The drive being packed, or the check out waiting in the session."""
    if not checkout:
        if not has_vehicles() or (VehicleBooking := get_vehicle_booking_model()) is None:
            return None
        return VehicleBooking.objects.drive_of(request.user, lock=request.method == "POST")
    pending = request.session.get(CHECKOUT_SESSION_KEY)
    if pending is None:
        raise Http404
    return pending


class PackingListView(CustomPermissionRequiredMixin, EquipmentListListView):
    """The packing lists, to pick from for a drive or a check out."""

    permission_required = "depot.manage_equipment"
    checkout = False
    http_method_names = ["get", "post"]

    def get_context_data(self, **kwargs):
        target = packing_target(self.request, self.checkout)
        context = super().get_context_data(picking=target, **kwargs)
        if not self.checkout:
            return {**context, "drive_plans": target.plan_ids() if target else []}
        back_url = reverse("depot:checkout_start")
        return {**context, "drive_plans": target.get("plans", []), "back_url": back_url}

    @method_decorator(transaction.atomic)
    def post(self, request, *args, **kwargs):
        target = packing_target(request, self.checkout)
        if not target:
            raise PermissionDenied
        plans = (
            EquipmentList.objects
            .viewable_by(request.user)
            .filter(pk__in=posted_ids(request.POST, "plans"))
            .values_list("pk", flat=True)
        )
        if self.checkout:
            request.session[CHECKOUT_SESSION_KEY] = {**target, "plans": list(plans)}
            return redirect("depot:checkout_booking_packing")
        target.set_plans(plans)
        return redirect("depot:booking_packing")


_PACKING_LIST = PackingListView.as_view()
_EQUIPMENT_LIST = EquipmentListListView.as_view()


def packing_lists(request, *args, **kwargs):
    """Packing list page: lets depot managers pick lists for an active drive, else lists them."""
    if (
        is_receiver_path_enabled("ephios_depot")
        and request.user.is_authenticated
        and request.user.has_perm("depot.manage_equipment")
    ):
        return _PACKING_LIST(request, *args, **kwargs)
    return _EQUIPMENT_LIST(request, *args, **kwargs)


@method_decorator(transaction.atomic, name="dispatch")
class BookingPackingView(CustomPermissionRequiredMixin, TemplateView):
    permission_required = "depot.manage_equipment"
    checkout = False
    template_name = "depot/booking_packing.html"

    def get_target(self):
        target = packing_target(self.request, self.checkout)
        if not target:
            raise PermissionDenied
        return target

    def get_plans(self, target):
        plans = EquipmentList.objects.viewable_by(self.request.user)
        if self.checkout:
            return plans.filter(pk__in=target.get("plans", []))
        return plans.filter(pk__in=target.plan_ids())

    def get_equipment(self):
        return Equipment.objects.viewable_by(self.request.user).with_related()

    def get_context_data(self, **kwargs):
        target = self.get_target()
        plans = self.get_plans(target).prefetch_related("items__equipment__location")
        chosen = [
            {
                "name": plan.name,
                "description": plan.description,
                "sections": packing_sections([
                    item for item in plan.items.all() if item.equipment_id
                ]),
            }
            for plan in plans
        ]
        others = [
            EquipmentListItem(equipment=item, contents=list(item.contents.all()))
            for item in self.get_equipment().exclude(list_items__equipment_list__in=plans)
        ]
        packed = set() if self.checkout else DepotRecord.objects.packed_ids(target)
        plans = [*chosen, {"name": _("Other equipment"), "sections": [{"items": others}]}]
        for section in (section for plan in plans for section in plan["sections"]):
            for item in section["items"]:
                piece = item.equipment
                item.picked = piece.pk in packed
                item.empty = not item.picked and not piece.fixed_amount and piece.amount <= 0
        kwargs.update({
            "plans": plans,
            "show_packing_plans_header": True,
            "back_url": reverse(
                "depot:checkout_packing_list" if self.checkout else "depot:equipmentlist_list"
            ),
        })
        return super().get_context_data(**kwargs)

    def post(self, request, *args, **kwargs):
        target = self.get_target()
        plans = self.get_plans(target)
        packed = (
            self
            .get_equipment()
            .filter(pk__in=posted_ids(request.POST, "packed"))
            .values_list("pk", flat=True)
        )
        if self.checkout:
            return self.take_out_by_hand(target, plans, list(packed))
        DepotRecord.objects.set_packed(target, packed)
        if has_vehicles() and (Vehicle := get_vehicle_model()) is not None:
            if (
                target.vehicle_id
                and target.vehicle.type == Vehicle.BOAT
                and request.user.has_perm("vehicles.add_vehicle_log")
            ):
                return redirect("vehicles:boat", target.vehicle_id)
            return redirect("vehicles:vehicle_list")
        return redirect("depot:equipmentlist_list")

    def take_out_by_hand(self, pending, plans, equipment_ids):
        request = self.request
        user = request.user
        if not equipment_ids:
            messages.error(request, _("Check the form and try again."))
            return redirect(request.path)
        get_user_model().objects.select_for_update().get(pk=user.pk)
        started = parse_datetime(pending["started"])
        if not DepotRecord.objects.filter(
            flow=DepotRecord.Flow.CHECK_OUT, user=user, started_at__gte=started, drive_id=None
        ).exists():
            try:
                self.take(pending, plans, equipment_ids)
            except ValidationError as error:
                messages.error(request, error.messages[0])
                return redirect(request.path)
            except PermissionDenied:
                messages.error(request, _("You don’t have permission to do this."))
                return redirect(request.path)
        request.session.pop(CHECKOUT_SESSION_KEY, None)
        return redirect("depot:index")

    @transaction.atomic
    def take(self, pending, plans, equipment_ids):
        user = self.request.user
        checkout = DepotRecord.objects.create(
            flow=DepotRecord.Flow.CHECK_OUT,
            user=user,
            purpose=pending["purpose"],
            vehicle_id=pending["vehicle"],
        )
        checkout.take(
            user,
            equipment_ids,
            plans,
        )
