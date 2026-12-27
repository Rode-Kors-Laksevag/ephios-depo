from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.shortcuts import redirect
from django.utils.functional import cached_property
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from django.views.generic import DetailView, ListView

from ephios.extra.mixins import CustomPermissionRequiredMixin
from ephios_depot.forms import EquipmentOrderFilterForm
from ephios_depot.models import DepotOrder
from ephios_depot.views.control import posted_date
from ephios_depot.views.landing import DEPOT_PERMISSIONS


class EquipmentOrderListView(CustomPermissionRequiredMixin, ListView):
    permission_required = DEPOT_PERMISSIONS
    any_perm = True
    context_object_name = "equipment_orders"
    paginate_by = settings.DEFAULT_LISTVIEW_PAGINATION

    @cached_property
    def filter_form(self):
        return EquipmentOrderFilterForm(self.request.GET or None)

    def get_queryset(self):
        return self.filter_form.filter_orders(
            DepotOrder.objects.viewable_by(self.request.user).with_people()
        )

    def get_context_data(self, **kwargs):
        return super().get_context_data(filter_form=self.filter_form, **kwargs)


class EquipmentOrderDetailView(CustomPermissionRequiredMixin, DetailView):
    permission_required = DEPOT_PERMISSIONS
    any_perm = True
    accept_object_perms = False
    context_object_name = "order"

    def get_queryset(self):
        return DepotOrder.objects.viewable_by(self.request.user).with_people()

    def get_context_data(self, **kwargs):
        moving = self.request.user.has_perm("depot.approve_equipment_order")
        deciding = self.object.status == "requested" and moving
        receiving = self.object.status == "approved" and self.request.user.has_perm(
            "depot.receive_equipment_order"
        )
        lines = []
        for position, line in enumerate(self.object.lines):
            status = DepotOrder.Status(self.object.line_status(line))
            waiting = status in (DepotOrder.Status.REQUESTED, DepotOrder.Status.APPROVED)
            lines.append({
                **line,
                "pk": position,
                "status": status,
                "get_status_display": status.label,
                "check": "line" if deciding or receiving else "",
                "pickable": (deciding and status == DepotOrder.Status.REQUESTED)
                or (receiving and status == DepotOrder.Status.APPROVED),
                "date": self.object.line_date(line),
                "tooltip": format_html(
                    "<div>{}</div>", _("Expected delivery") if waiting else status.label
                ),
                "missing": int(waiting),
                "movable": waiting and moving,
                "closed": status.label,
            })
        return super().get_context_data(
            lines=lines, receiving=receiving, deciding=deciding, **kwargs
        )

    def post(self, request, *args, **kwargs):
        equipment_order = self.get_object()
        positions = request.POST.getlist("line")
        try:
            if "expected_line" in request.POST:
                equipment_order.set_expected(
                    request.user,
                    request.POST["expected_line"],
                    posted_date(request.POST.get("expected")),
                )
            elif "approved" in request.POST:
                if request.POST["approved"] not in ("true", "false"):
                    raise ValidationError(_("Unable to complete this action."))
                approved = request.POST["approved"] == "true"
                equipment_order.decide(
                    request.user,
                    approved,
                    positions=positions,
                    expected=posted_date(request.POST.get("expected")),
                )
            else:
                equipment_order.receive(request.user, positions)
        except ValidationError as error:
            messages.error(request, error.messages[0])
        return redirect("depot:equipment_order_detail", equipment_order.pk)
