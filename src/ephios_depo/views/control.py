from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.views import RedirectURLMixin  # ty: ignore[unresolved-import]
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Min, Q, Value
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.decorators import method_decorator
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _
from django.views.generic import FormView, TemplateView, UpdateView

from ephios.extra.mixins import CustomPermissionRequiredMixin, PluginFormMixin
from ephios_depo.integrations import get_deviation_model
from ephios_depo.dynamic_preferences_registry import (
    DepotDeviationType,
    VehicleDeviationType,
)
from ephios_depo.forms import ControlOrderForm, ControlStartForm
from ephios_depo.models import (
    DepoItem,
    DepoRecord,
    WorkOrder,
    by_shelf,
    log_run,
    next_maintenance,
    reports_deviations,
    run_plans,
    vehicle_content_type,
    vehicle_plans_q,
)
from ephios_depo.views.overview import back_url
from ephios_resourcekits.models import Equipment, MaintenancePlan
from ephios_resourcekits.views.equipmentlist import posted_ids
from ephios_vehicles.models import Vehicle

COMPLETE_LABELS = {
    DepoRecord.Flow.CONTROL: _("Complete control"),
    DepoRecord.Flow.CHECK_IN: _("Complete check in"),
    DepoRecord.Flow.MAINTENANCE: _("Complete maintenance"),
}


def needs_summary(run, pieces):
    """Findings and deviations are reviewed on a summary page before the run completes."""
    return (reports_deviations() and run.deviation_links.exists()) or any(
        p.finding for p in pieces
    )


def complete_run(request, flow, pk):
    """Complete the run and go on, or back to it with the reason it could not be completed."""
    try:
        with transaction.atomic():
            open_run(request, flow, pk, lock=True).complete(request.user)
    except ValidationError as error:
        messages.error(request, error.messages[0])
    except PermissionDenied:
        messages.error(request, _("You don’t have permission to do this."))
    else:
        ticked = request.session.get("maintenance_set") or []
        if flow != DepoRecord.Flow.MAINTENANCE or pk not in ticked:
            return redirect(back_url(request.user, flow))
        following = (
            WorkOrder.objects.open().filter(pk__in=ticked, record__user=request.user).first()
        )
        if following:
            return redirect(f"{flow.route}control", following.pk)
        return redirect("depo:maintenance_done")
    return redirect(f"{flow.route}control", pk)


def posted_date(value):
    """The date a date input sent, or None when it sent none or no valid one."""
    try:
        return parse_date(value or "")
    except ValueError:
        return None


def open_run(request, flow, pk, *, lock=False):
    """The user's own open run of this flow with this id, locked for a change."""
    runs = DepoRecord.objects.open_for(request.user, flow)
    if lock:
        runs = runs.select_for_update(of=("self",))
    if flow == DepoRecord.Flow.MAINTENANCE:
        return get_object_or_404(runs, work_orders=pk)
    return get_object_or_404(runs, pk=pk)


def work_order_page(view):
    """A maintenance page the user's open run does not hold opens its work order instead."""

    def page(request, pk, **kwargs):
        try:
            return view(request, pk=pk, **kwargs)
        except Http404:
            return redirect("depo:work_order", pk)

    return page


class ControlStartView(CustomPermissionRequiredMixin, FormView):
    """A check in and a maintenance run on pages of their own, apart from a Depo Control; the urls pass the flow."""

    flow = DepoRecord.Flow.CONTROL
    permission_required = "depo.manage_equipment"
    form_class = ControlStartForm
    template_name = "depo/control_start.html"

    @cached_property
    def checkout_ids(self):
        """A running drive still holds its equipment, so only a checkout with no drive or an ended one comes back."""
        sent = (
            DepoRecord.objects
            .active()
            .returnable()
            .filter(pk__in=posted_ids(self.request.POST or self.request.GET, "checkout"))
        )
        return list(sent.values_list("pk", flat=True))

    @cached_property
    def piece_ids(self):
        return posted_ids(self.request.POST, "piece")

    @cached_property
    def plan_ids(self):
        return posted_ids(self.request.POST, "plan")

    @cached_property
    def selection(self):
        """(equipment_ids, vehicle_ids) sent by the board or maintenance page; both empty opens all."""
        returning = DepoItem.objects.out().filter(record__in=self.checkout_ids)
        planned = list(
            MaintenancePlan.objects.filter(pk__in=self.plan_ids).values_list(
                "equipment_id", "target_content_type_id", "target_object_id"
            )
        )
        vct_id = vehicle_content_type().pk
        return (
            {
                *returning.values_list("equipment_id", flat=True),
                *self.piece_ids,
                *(eq for eq, __, __ in planned if eq),
            },
            {obj_id for __, ct_id, obj_id in planned if ct_id == vct_id and obj_id},
        )

    @cached_property
    def equipment(self):
        pieces = Equipment.objects.viewable_by(self.request.user).with_related()
        if self.flow == DepoRecord.Flow.MAINTENANCE:
            # A piece is due when one of its plans is; the page shows the earliest date.
            pieces = pieces.filter(maintenance_plans__enabled=True).annotate(
                next_due=Min("maintenance_plans__next_due"),
                enabled=Value(True),
            )
        return by_shelf(pieces.filter(pk__in=self.selection[0]) if any(self.selection) else pieces)

    @cached_property
    def vehicles(self):
        """The vehicles with scheduled maintenance: those of the ticked plans, or all."""
        if self.flow != DepoRecord.Flow.MAINTENANCE:
            return []
        due_by_vehicle = dict(
            MaintenancePlan.objects
            .filter(vehicle_plans_q(), enabled=True)
            .values("target_object_id")
            .annotate(next_due=Min("next_due"))
            .values_list("target_object_id", "next_due")
        )
        qs = Vehicle.objects.permitted(self.request.user, "vehicles.view_vehicle").filter(
            pk__in=due_by_vehicle
        )
        if any(self.selection):
            qs = qs.filter(pk__in=self.selection[1])
        vehicles = list(qs)
        for vehicle in vehicles:
            vehicle.next_due = due_by_vehicle[vehicle.pk]
            vehicle.enabled = True
        return vehicles

    def get(self, request, *args, **kwargs):
        running = self.flow != DepoRecord.Flow.MAINTENANCE and DepoRecord.active_for(
            request.user, self.flow
        )
        if running and not DepoRecord.objects.emptied().filter(pk=running.pk).exists():
            return redirect(f"{self.flow.route}control", running.pk)
        if self.flow == DepoRecord.Flow.CHECK_IN and not self.selection[0]:
            return redirect(back_url(request.user))
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if not request.POST.get("confirm") or (
            self.flow == DepoRecord.Flow.CHECK_IN and not self.selection[0]
        ):
            return self.get(request, *args, **kwargs)
        return super().post(request, *args, **kwargs)

    def get_initial(self):
        if self.flow != DepoRecord.Flow.MAINTENANCE and not self.request.POST.get("all"):
            return {}
        today = timezone.localdate()
        return {
            name: [
                str(piece.pk)
                for piece in pieces
                if any(self.selection)
                or self.request.POST.get("all")
                or (piece.next_due is not None and piece.next_due <= today)
            ]
            for name, pieces in (("pieces", self.equipment), ("vehicles", self.vehicles))
        }

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        if not self.request.POST.get("confirm"):
            kwargs.pop("data", None)
            kwargs.pop("files", None)
        else:
            # Ticked pieces the page no longer offers, e.g. checked in meanwhile, are left out.
            posted, kwargs["data"] = kwargs["data"], {}
            for name, offered in (("pieces", self.equipment), ("vehicles", self.vehicles)):
                known = {str(piece.pk) for piece in offered}
                kwargs["data"][name] = [pk for pk in posted.getlist(name) if pk in known]
        pieces = Equipment.objects.filter(pk__in=[piece.pk for piece in self.equipment])
        vehicles = Vehicle.objects.filter(pk__in=[vehicle.pk for vehicle in self.vehicles])
        return {**kwargs, "pieces": pieces, "vehicles": vehicles}

    def get_context_data(self, **kwargs):
        context = super().get_context_data(
            equipment=[*self.equipment, *self.vehicles],
            checkout_ids=self.checkout_ids,
            piece_ids=self.piece_ids,
            plan_ids=self.plan_ids,
            return_url=back_url(self.request.user, self.flow),
            **kwargs,
        )
        for name, pieces in (("pieces", self.equipment), ("vehicles", self.vehicles)):
            chosen = {str(pk) for pk in context["form"][name].value() or ()}
            for piece in pieces:
                piece.picked = str(piece.pk) in chosen
                if name == "vehicles":
                    piece.pick = name
                if self.flow == DepoRecord.Flow.MAINTENANCE:
                    piece.status_template = "depo/fragments/due.html"
        return context

    def form_valid(self, form):
        if self.flow == DepoRecord.Flow.MAINTENANCE:
            pieces, vehicles = form.cleaned_data["pieces"], form.cleaned_data["vehicles"]
            match = Q(equipment__in=pieces)
            if vehicles:
                match |= vehicle_plans_q(vehicles)
            ticked = MaintenancePlan.objects.filter(
                match,
                pk__in=self.plan_ids,
                enabled=True,
            )
            plans = {*ticked, *run_plans(pieces, self.plan_ids, vehicles).values()}
            orders = WorkOrder.objects.open().filter(plan__in=plans)
            with transaction.atomic():
                waiting = orders.filter(record__user=None).select_for_update(of=("self",))
                for order in waiting.select_related("equipment", "vehicle"):
                    DepoRecord.objects.start_run(
                        self.request.user,
                        self.flow,
                        [order.equipment] if order.equipment_id else [],
                        plans=[order.plan_id],
                        vehicle=order.vehicle,
                    )
            # Several of yours are worked one after another; the first one opens.
            mine = [
                order.pk for order in orders.filter(record__user=self.request.user).order_by("pk")
            ]
            self.request.session["maintenance_set"] = mine if len(mine) > 1 else []
            if mine:
                return redirect(f"{self.flow.route}control", mine[0])
            # None of them is yours: the first ticked one shows who holds it.
            if first := orders.first():
                return redirect("depo:work_order", first.pk)
            return redirect(back_url(self.request.user, self.flow))
        try:
            run = DepoRecord.objects.start_run(
                self.request.user,
                self.flow,
                form.cleaned_data["pieces"],
                self.checkout_ids,
                self.plan_ids,
            )
        except IntegrityError:
            messages.error(self.request, _("Unable to complete this action."))
            return redirect("depo:index")
        return redirect(f"{self.flow.route}control", run.pk)


class RunViewMixin(CustomPermissionRequiredMixin):
    flow = DepoRecord.Flow.CONTROL
    permission_required = ("depo.manage_equipment", "resourcekits.view_equipment")
    confirm_param = "remove"
    confirm_template = None

    @cached_property
    def run(self):
        return open_run(self.request, self.flow, self.kwargs["pk"])

    def get_template_names(self):
        if self.confirm_template and self.request.GET.get(self.confirm_param):
            return [self.confirm_template]
        return super().get_template_names()

    def run_url(self, suffix="", *extra):
        return reverse(f"{self.flow.route}control{suffix}", args=[self.kwargs["pk"], *extra])

    @property
    def success_url(self):
        return self.run_url()


class RunPieceMixin(RunViewMixin):
    @cached_property
    def piece(self):
        pieces = self.run.equipment.viewable_by(self.request.user)
        return get_object_or_404(pieces.select_related("location"), pk=self.kwargs["equipment"])


class ControlView(RedirectURLMixin, RunViewMixin, TemplateView):
    template_name = "depo/control.html"
    confirm_param = "next"
    confirm_template = "depo/control_confirm_exit.html"

    def get_context_data(self, **kwargs):
        pieces = self.run.pieces()
        summary_needed = needs_summary(self.run, pieces)
        for piece in pieces:
            if piece.maintenance:
                piece.next_date = self.run.next_date_of(piece.plan)
                piece.card_body = "depo/fragments/next_date.html"
                piece.next_min = timezone.localdate() + timedelta(days=1)
        return super().get_context_data(
            reports_deviations=reports_deviations(),
            return_url=back_url(self.request.user, self.flow),
            pieces=pieces,
            submit_label=_("Summary") if summary_needed else COMPLETE_LABELS[self.flow],
            **kwargs,
        )

    @method_decorator(transaction.atomic)
    def post(self, request, *args, **kwargs):
        run = open_run(request, self.flow, self.kwargs["pk"], lock=True)
        if "remove" in request.POST:
            if (linked := run.linked_deviations(only_when_enabled=False)) is not None:
                for deviation in linked:
                    deviation.delete()
            run.delete()
            return HttpResponseRedirect(
                self.get_redirect_url() or back_url(request.user, self.flow)
            )
        ok = set(posted_ids(request.POST, "ok"))
        run.results = {str(pk): "" for pk in ok}
        pieces = run.answered() if run.on_vehicle else run.answered(list(run.equipment.all()))
        run.results = {str(piece.pk): str(piece.expected) for piece in pieces if piece.pk in ok}
        if self.flow == DepoRecord.Flow.MAINTENANCE:
            run.next_dates = {
                str(piece.pk): str(chosen)
                for piece in pieces
                if piece.plan
                and (chosen := posted_date(request.POST.get(f"next-{piece.pk}")))
                and chosen > timezone.localdate()
                and chosen != next_maintenance(piece.plan)
            }
            run.notes = {
                str(piece.pk): note[:1000]
                for piece in pieces
                if (note := request.POST.get(f"note-{piece.pk}", "").strip())
            }
        run.save(update_fields=["results", "next_dates", "notes"])
        for page in ("order", "deviation"):
            if chosen := posted_ids(request.POST, page):
                return redirect(self.run_url(f"_{page}", chosen[0]))
        if request.POST.get("next") == "complete":
            if needs_summary(run, pieces):
                return redirect(self.run_url("_summary"))
            return complete_run(request, self.flow, self.kwargs["pk"])
        return redirect(self.run_url())


class ControlOrderView(RunPieceMixin, FormView):
    form_class = ControlOrderForm
    template_name = "depo/control_order.html"
    confirm_template = "depo/control_order_confirm_delete.html"

    def get_initial(self):
        row = next(
            (row for row in self.run.order_items if row["id"] == str(self.piece.pk)),
            {},
        )
        return {"reason": row.get("reason", "")}

    @method_decorator(transaction.atomic)
    def post(self, request, *args, **kwargs):
        run = open_run(request, self.flow, self.kwargs["pk"], lock=True)
        run.order_items = [row for row in run.order_items if row["id"] != str(self.piece.pk)]
        if "remove" not in request.POST:
            form = self.get_form()
            if not form.is_valid():
                return self.form_invalid(form)
            run.order_items.append({
                "id": str(self.piece.pk),
                "title": self.piece.title,
                "location": str(self.piece.location),
                "reason": form.cleaned_data["reason"],
            })
        run.save(update_fields=["order_items"])
        return redirect(self.success_url)


class ControlDeviationView(RunPieceMixin, PluginFormMixin, UpdateView):
    accept_object_perms = False
    template_name = "depo/deviation_form.html"
    confirm_template = "depo/deviation_confirm_delete.html"

    def get_form_class(self):
        from ephios_deviations.forms import DeviationForm

        return DeviationForm

    def get_plugin_forms(self):
        from ephios_deviations.forms import comment_attachments

        return comment_attachments(self)

    def save_plugin_forms(self):
        from ephios_deviations.forms import save_comment_attachments

        return save_comment_attachments(self)

    @cached_property
    def about(self):
        """What the deviation is on: the vehicle of a vehicle's maintenance, else the piece."""
        if self.run.on_vehicle:
            vehicles = Vehicle.objects.filter(pk=self.run.vehicle_id)
            return {"vehicle": get_object_or_404(vehicles, pk=self.kwargs["equipment"])}
        return {"equipment": self.piece}

    @property
    def subject(self):
        return self.about.get("vehicle") or self.about.get("equipment")

    def dispatch(self, request, *args, **kwargs):
        if not reports_deviations():
            raise Http404
        return super().dispatch(request, *args, **kwargs)

    def get_object(self, queryset=None):
        Deviation = get_deviation_model()
        dev_ids = self.run.deviation_links.filter(**self.about).values_list(
            "deviation_id", flat=True
        )
        existing = Deviation.objects.filter(
            pk__in=dev_ids, status=Deviation.Statuses.DRAFT
        ).first()
        if existing is not None:
            return existing
        kind = VehicleDeviationType if self.run.on_vehicle else DepotDeviationType
        deviation = Deviation(type=kind.get_value())
        deviation.subject = self.subject
        return deviation

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        if self.run.on_vehicle:
            # The deviation is on the vehicle, so it names no piece and no packing list.
            for name in ("equipment", "packing_plan"):
                form.fields.pop(name, None)
                form._companion_fields.pop(name, None)
            if "vehicle" in form.fields:
                form.fields["vehicle"].queryset = Vehicle.objects.filter(pk=self.run.vehicle_id)
                form.fields["vehicle"].disabled = True
        else:
            form.fields.pop("vehicle", None)
            form._companion_fields.pop("vehicle", None)
            if "equipment" in form.fields:
                form.fields["equipment"].disabled = True
        return form

    @method_decorator(transaction.atomic)
    def post(self, request, *args, **kwargs):
        self.run = open_run(request, self.flow, self.kwargs["pk"], lock=True)
        if "remove" in request.POST:
            Deviation = get_deviation_model()
            dev_ids = list(
                self.run.deviation_links.filter(**self.about).values_list(
                    "deviation_id", flat=True
                )
            )
            for deviation in Deviation.objects.filter(pk__in=dev_ids):
                deviation.delete()
            return redirect(self.success_url)
        return super().post(request, *args, **kwargs)

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "user": self.request.user}

    def form_valid(self, form):
        if not self.is_valid(form):
            return self.form_invalid(form)
        Deviation = get_deviation_model()
        log_run(form.instance, self.run)
        form.instance.status = Deviation.Statuses.DRAFT
        form.instance.subject = self.subject
        response = super().form_valid(form)
        self.run.link_deviation(self.object, **self.about)
        return response


class ControlSummaryView(RunViewMixin, TemplateView):
    template_name = "depo/deporecord_form.html"

    @cached_property
    def pieces(self):
        return self.run.pieces()

    def get(self, request, *args, **kwargs):
        if not all(piece.answered for piece in self.pieces):
            messages.error(request, _("Check the form and try again."))
            return redirect(self.run_url())
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            reports_deviations=reports_deviations(),
            submit_label=COMPLETE_LABELS[self.flow],
            checked=sorted(self.pieces, key=lambda piece: not (piece.finding or piece.reported)),
            **kwargs,
        )

    def post(self, request, *args, **kwargs):
        return complete_run(request, self.flow, self.kwargs["pk"])
