from collections import defaultdict

from django.conf import settings
from django.contrib import messages
from django.contrib.contenttypes.models import ContentType
from django.db.models import BooleanField, Case, Exists, OuterRef, Prefetch, Q, Value, When
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _
from django.views.generic import DetailView, FormView, ListView, TemplateView, UpdateView

from ephios.extra.csp import csp_allow_unsafe_eval
from ephios.extra.mixins import CustomPermissionRequiredMixin
from ephios_depot.forms import (
    CheckoutForm,
    ControlHistoryFilterForm,
    MaintenanceAddForm,
    MaintenanceSettingsForm,
    ScheduleFilterForm,
)
from ephios_depot.integrations import (
    get_deviation_model,
    get_vehicle_model,
    has_vehicles,
    vehicle_content_type,
)
from ephios_depot.models import (
    CHECKOUT_SESSION_KEY,
    DepotDeviationLink,
    DepotOrder,
    DepotRecord,
    Equipment,
    MaintenancePlan,
    WorkOrder,
    change_schedule,
    hydrate_vehicle_refs,
    hydrate_workorder_vehicles,
    open_deviations_for,
    plans_by_shelf,
    reports_deviations,
    tone,
    vehicle_plans_q,
)
from ephios_depot.notifications import VEHICLE_MAINTENANCE_PERMISSIONS
from ephios_depot.views.equipmentlist import posted_ids


class HistoryListView(CustomPermissionRequiredMixin, ListView):
    permission_required = "depot.manage_equipment"
    context_object_name = "records"
    paginate_by = settings.DEFAULT_LISTVIEW_PAGINATION

    @cached_property
    def filter_form(self):
        return ControlHistoryFilterForm(self.request.GET or None)

    def get_queryset(self):
        user = self.request.user
        records = (
            DepotRecord.objects
            .filter(Q(flow=DepotRecord.Flow.CHECK_OUT) | Q(completed_at__isnull=False))
            .annotate(
                when=Case(
                    When(flow=DepotRecord.Flow.CHECK_OUT, then="started_at"),
                    default="completed_at",
                )
            )
            .with_people()
            .with_counts()
            .prefetch_related(
                "items__equipment__location",
                "items__returns__record",
                "deviation_links",
                "work_orders",
            )
            .order_by("-when", "-pk")
        )
        return self.filter_form.filter_records(records).viewable_by(user)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(filter_form=self.filter_form, **kwargs)
        records = list(context["records"])
        context["records"] = records
        returned_records = [
            item.returns.record
            for rec in records
            for item in rec.items.all()
            if item.returns_id and item.returns.record is not None
        ]
        hydrate_vehicle_refs([*records, *returned_records])
        show_deviations = reports_deviations()
        for record in records:
            links = list(record.deviation_links.all()) if show_deviations else []
            reported = {link.equipment_id for link in links if link.equipment_id}
            ordered = {str(row["id"]) for row in record.order_items}
            record.work_order_rows = [
                (
                    order,
                    bool(links) if order.vehicle_id else order.equipment_id in reported,
                    str(order.equipment_id) in ordered,
                )
                for order in record.work_orders.all()
            ]
        return context


def record_results(record, user):
    links = list(record.deviation_links.all()) if reports_deviations() else []
    dev_by_id = {}
    if links and (linked := record.linked_deviations()) is not None:
        dev_by_id = {deviation.pk: deviation for deviation in linked.viewable_by(user)}
    deviations_by_piece = defaultdict(list)
    for link in links:
        deviation = dev_by_id.get(link.deviation_id)
        if deviation is None:
            continue
        if record.on_vehicle:
            bucket = deviations_by_piece[str(record.vehicle_id)]
        elif link.equipment_id:
            bucket = deviations_by_piece[str(link.equipment_id)]
        else:
            continue
        if deviation not in bucket:
            bucket.append(deviation)
    orders = list(record.orders.viewable_by(user))
    ordered_ids = {str(item["id"]) for item in record.order_items}
    checked = []
    vehicle_icon = record.vehicle.icon if (record.on_vehicle and record.vehicle) else "box"
    for result in record.results.values():
        piece_id = str(result["id"])
        lines = [
            {**line, "expiry_date": parse_date(line.get("expiry_date") or "")}
            for line in result["contents"]
        ]
        ordered = piece_id in ordered_ids
        reported = deviations_by_piece.get(piece_id, [])
        note = record.notes.get(piece_id)
        checked.append({
            **result,
            "pk": piece_id,
            "icon": vehicle_icon,
            "contents": [] if result.get("maintenance") else lines,
            "note": note,
            "tone": tone(result.get("ok"), ordered, reported, result.get("finding")),
            "deviations": reported,
            "orders": [
                order
                for order in orders
                if any(piece_id == str(line["equipment"]) for line in order.lines)
            ],
        })
    return checked, orders


def work_order_result(order, user):
    if not (order.record and order.record.completed_at):
        return None
    checked, __ = record_results(order.record, user)
    return next((row for row in checked if row["pk"] == str(order.subject_id)), None)


class HistoryDetailView(CustomPermissionRequiredMixin, DetailView):
    permission_required = "depot.manage_equipment"
    accept_object_perms = False
    context_object_name = "record"

    def get_queryset(self):
        return (
            DepotRecord.objects
            .exclude(flow=DepotRecord.Flow.CHECK_OUT)
            .filter(completed_at__isnull=False)
            .viewable_by(self.request.user)
        )

    def get_context_data(self, **kwargs):
        checked, orders = record_results(self.object, self.request.user)
        return super().get_context_data(checked=checked, orders=orders, **kwargs)


def ordered_equipment():
    waiting = DepotOrder.objects.filter(
        status__in=[DepotOrder.Status.REQUESTED, DepotOrder.Status.APPROVED]
    )
    return {line.get("equipment") for order in waiting for line in order.open_lines}


def scheduled_plans(user, *, change=False):
    equipment = (
        Equipment.objects.changeable_by(user) if change else Equipment.objects.viewable_by(user)
    )
    match = Q(equipment__in=equipment)
    if has_vehicles() and (Vehicle := get_vehicle_model()) is not None:
        vehicle_perm = "vehicles.change_vehicle" if change else "vehicles.view_vehicle"
        vehicles = Vehicle.objects.permitted(user, vehicle_perm)
        match |= vehicle_plans_q(vehicles)
    return (
        MaintenancePlan.objects
        .filter(match, enabled=True)
        .select_related("equipment__location")
        .prefetch_related("target")
    )


class ScheduleView(CustomPermissionRequiredMixin, TemplateView):
    permission_required = "depot.manage_equipment"
    template_name = "depot/schedule.html"

    def get_context_data(self, **kwargs):
        filter_form = ScheduleFilterForm(self.request.GET or None)
        plans = scheduled_plans(self.request.user).prefetch_related(
            "equipment__contents",
            Prefetch("work_orders", WorkOrder.objects.open(), to_attr="open_work_orders"),
        )
        if reports_deviations() and (Deviation := get_deviation_model()) is not None:
            visible_open = Deviation.objects.viewable_by(self.request.user).open()
            eq_ct = ContentType.objects.get_for_model(Equipment)
            veh_ct = vehicle_content_type()
            direct = visible_open.filter(
                Q(subject_content_type=eq_ct, subject_object_id=OuterRef("equipment_id"))
                | Q(
                    subject_content_type_id=OuterRef("target_content_type_id"),
                    subject_object_id=OuterRef("target_object_id"),
                )
            )
            via_eq = DepotDeviationLink.objects.filter(
                equipment_id=OuterRef("equipment_id"),
                deviation_id__in=visible_open.values("pk"),
            )
            has_dev = Exists(direct) | Exists(via_eq)
            if veh_ct is not None:
                via_veh = DepotDeviationLink.objects.filter(
                    vehicle_id=OuterRef("target_object_id"),
                    deviation_id__in=visible_open.values("pk"),
                )
                has_dev |= Q(target_content_type=veh_ct) & Exists(via_veh)
            plans = plans.annotate(has_deviation=has_dev)
        else:
            plans = plans.annotate(has_deviation=Value(False, output_field=BooleanField()))
        plans = filter_form.filter_equipment(plans)
        scheduled = plans_by_shelf(plans)
        ordered = ordered_equipment()
        for plan in scheduled:
            plan.has_order = plan.equipment_id is not None and plan.equipment_id in ordered
        return super().get_context_data(
            scheduled=scheduled,
            filter_form=filter_form,
            **kwargs,
        )


class WorkOrderDetailView(CustomPermissionRequiredMixin, DetailView):
    flow = DepotRecord.Flow.MAINTENANCE
    permission_required = ("depot.manage_equipment", "depot.view_equipment")
    accept_object_perms = False
    queryset = WorkOrder.objects.select_related("equipment__location", "record", "plan")
    context_object_name = "work_order"

    def get_context_data(self, **kwargs):
        hydrate_workorder_vehicles([self.object])
        changeable = self.request.user.has_perm(
            "vehicles.change_vehicle" if self.object.vehicle_id else "depot.change_equipment"
        )
        closed_by = self.object.record
        done = closed_by and closed_by.completed_at
        startable = not done and (
            not closed_by or closed_by.user_id in (None, self.request.user.pk)
        )
        piece = self.object.subject
        if self.object.plan and piece is not None:
            piece.maintenance = MaintenanceSettingsForm(instance=self.object.plan).snapshot
        return super().get_context_data(
            changeable=changeable,
            result=work_order_result(self.object, self.request.user),
            piece=piece,
            startable=startable,
            **kwargs,
        )


class MaintenanceDoneView(CustomPermissionRequiredMixin, TemplateView):
    flow = DepotRecord.Flow.MAINTENANCE
    permission_required = ("depot.manage_equipment", "depot.view_equipment")
    template_name = "depot/maintenance_done.html"

    def get_context_data(self, **kwargs):
        orders = WorkOrder.objects.filter(
            pk__in=self.request.session.get("maintenance_set") or [],
            record__user=self.request.user,
            record__completed_at__isnull=False,
        ).select_related("record")
        results = [
            row
            for order in orders.order_by("pk")
            if (row := work_order_result(order, self.request.user))
        ]
        return super().get_context_data(results=results, **kwargs)


class EquipmentMaintenanceView(CustomPermissionRequiredMixin, DetailView):
    permission_required = ("depot.view_equipment", "depot.manage_equipment")
    accept_object_perms = False
    queryset = Equipment.objects.with_related()
    template_name = "depot/equipment_maintenance.html"

    def get_context_data(self, **kwargs):
        user = self.request.user
        work_orders = list(WorkOrder.objects.open_for(user, equipment=self.object))
        deviations_ctx = {}
        reports = open_deviations_for(user, equipment=self.object)
        if reports is not None:
            from ephios_deviations.views import list_context

            deviations_ctx = list_context(reports, user)
        return super().get_context_data(
            work_orders=work_orders,
            has_order=bool(work_orders) and self.object.pk in ordered_equipment(),
            done_orders=WorkOrder.objects.done_for(equipment=self.object),
            reports_deviations=reports is not None,
            **deviations_ctx,
            **kwargs,
        )


class CheckoutStartView(CustomPermissionRequiredMixin, FormView):
    permission_required = "depot.manage_equipment"
    form_class = CheckoutForm
    template_name = "depot/checkout_form.html"

    def form_valid(self, form):
        vehicle = form.cleaned_data["vehicle"]
        self.request.session[CHECKOUT_SESSION_KEY] = {
            "purpose": form.cleaned_data["purpose"],
            "vehicle": vehicle.pk if vehicle else None,
            "started": timezone.now().isoformat(),
        }
        return redirect("depot:checkout_packing_list")


@csp_allow_unsafe_eval
class MaintenanceAddView(CustomPermissionRequiredMixin, FormView):
    permission_required = ("depot.manage_equipment", "depot.change_equipment")
    template_name = "depot/maintenance_form.html"

    @cached_property
    def vehicle(self):
        if "vehicle" not in self.request.GET or not has_vehicles():
            return None
        Vehicle = get_vehicle_model()
        if Vehicle is None:
            return None
        return get_object_or_404(Vehicle, pk__in=posted_ids(self.request.GET, "vehicle")[:1])

    def get_required_permissions(self, request=None):
        req = request or self.request
        if "vehicle" in req.GET and has_vehicles():
            return VEHICLE_MAINTENANCE_PERMISSIONS
        return super().get_required_permissions(request)

    def get_form_class(self):
        return MaintenanceSettingsForm if self.vehicle else MaintenanceAddForm

    def get_initial(self):
        return {"equipment": self.request.GET.get("equipment")}

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        if not self.vehicle:
            kwargs["equipment"] = Equipment.objects.changeable_by(self.request.user).select_related(
                "location"
            )
        return kwargs

    def get_success_url(self):
        return self.vehicle.get_absolute_url() if self.vehicle else reverse("depot:schedule")

    def form_valid(self, form):
        if self.vehicle:
            MaintenancePlan.objects.create(
                target_content_type=vehicle_content_type(),
                target_object_id=self.vehicle.pk,
                enabled=True,
                **form.schedule,
            )
        else:
            MaintenancePlan.objects.create(
                equipment=form.cleaned_data.get("equipment"),
                enabled=True,
                **form.schedule,
            )
        return super().form_valid(form)


@csp_allow_unsafe_eval
class MaintenanceSettingsView(CustomPermissionRequiredMixin, UpdateView):
    permission_required = "depot.manage_equipment"
    accept_object_perms = False
    form_class = MaintenanceSettingsForm
    template_name = "depot/maintenance_form.html"
    success_url = reverse_lazy("depot:schedule")
    context_object_name = "equipment"

    def get_queryset(self):
        return scheduled_plans(self.request.user, change=True)

    def get_context_data(self, **kwargs):
        return super().get_context_data(scheduled=plans_by_shelf(self.get_queryset()), **kwargs)

    def form_valid(self, form):
        change_schedule(self.object, **form.schedule)
        return redirect(self.success_url)


class MaintenanceRemoveView(CustomPermissionRequiredMixin, DetailView):
    permission_required = "depot.manage_equipment"
    accept_object_perms = False
    template_name = "depot/maintenance_confirm_remove.html"
    success_url = reverse_lazy("depot:schedule")
    context_object_name = "equipment"
    get_queryset = MaintenanceSettingsView.get_queryset

    def post(self, request, *args, **kwargs):
        plan = self.get_object()
        if plan.work_orders.open().exclude(record=None).exists():
            messages.error(request, _("Unable to complete this action."))
        else:
            change_schedule(plan, enabled=False, next_due=None)
        return redirect(self.success_url)
