from django.urls import path

from ephios_depo.models import DepoRecord
from ephios_depo.pdf import EquipmentListDetailPDFView
from ephios_depo.views.control import (
    ControlDeviationView,
    ControlOrderView,
    ControlStartView,
    ControlSummaryView,
    ControlView,
    work_order_page,
)
from ephios_depo.views.equipment import (
    EquipmentCreateView,
    EquipmentDeleteView,
    EquipmentDetailView,
    EquipmentListView,
    EquipmentUpdateView,
)
from ephios_depo.views.equipmentlist import (
    EquipmentListCreateView,
    EquipmentListDeleteView,
    EquipmentListDetailView,
    EquipmentListUpdateView,
)
from ephios_depo.views.equipmentlocation import (
    EquipmentLocationDeleteView,
    EquipmentLocationSetUpdateView,
)
from ephios_depo.views.equipmentorder import (
    EquipmentOrderDetailView,
    EquipmentOrderListView,
)
from ephios_depo.views.landing import IndexView, LandingView
from ephios_depo.views.maintenance import (
    CheckoutStartView,
    EquipmentMaintenanceView,
    HistoryDetailView,
    HistoryListView,
    MaintenanceAddView,
    MaintenanceDoneView,
    MaintenanceRemoveView,
    MaintenanceSettingsView,
    ScheduleView,
    WorkOrderDetailView,
)
from ephios_depo.views.overview import CheckoutDetailView, OverviewView
from ephios_depo.views.packing import BookingPackingView, PackingListView, packing_lists
from ephios_depo.views.settings import DepoSettingsView


def control_pages(root, name, run="", wrap=lambda view: view, **flow):
    """The pages of one run. A check in and a maintenance each have their own, apart from a Depo Control."""
    return [
        path(
            f"{root}<int:pk>/{run}{page}",
            wrap(view.as_view(**flow)),
            name=f"{name}{suffix}",
        )
        for page, view, suffix in (
            ("", ControlView, ""),
            ("summary/", ControlSummaryView, "_summary"),
            ("<int:equipment>/order/", ControlOrderView, "_order"),
            ("<int:equipment>/deviation/", ControlDeviationView, "_deviation"),
        )
    ]


app_name = "depo"
urlpatterns = [
    # Equipment & storage locations
    path("equipment/", EquipmentListView.as_view(), name="equipment_list"),
    path("equipment/add/", EquipmentCreateView.as_view(), name="equipment_add"),
    path("equipment/edit/<int:pk>/", EquipmentUpdateView.as_view(), name="equipment_edit"),
    path("equipment/delete/<int:pk>/", EquipmentDeleteView.as_view(), name="equipment_delete"),
    path(
        "equipment/locations/",
        EquipmentLocationSetUpdateView.as_view(),
        name="equipment_locations",
    ),
    path(
        "equipment/locations/<int:pk>/delete/",
        EquipmentLocationDeleteView.as_view(),
        name="equipment_location_delete",
    ),
    path("equipment/<int:pk>/", EquipmentDetailView.as_view(), name="equipment_detail"),
    path(
        "equipment/<int:pk>/maintenance/",
        EquipmentMaintenanceView.as_view(),
        name="equipment_maintenance",
    ),
    # Packing lists & PDF export
    path("packing-lists/", packing_lists, name="equipmentlist_list"),
    path("packing-lists/new/", EquipmentListCreateView.as_view(), name="equipmentlist_create"),
    path(
        "packing-lists/<int:pk>/edit/", EquipmentListUpdateView.as_view(), name="equipmentlist_edit"
    ),
    path(
        "packing-lists/<int:pk>/delete/",
        EquipmentListDeleteView.as_view(),
        name="equipmentlist_delete",
    ),
    path("packing-lists/booking/", BookingPackingView.as_view(), name="booking_packing"),
    path(
        "packing-lists/checkout/",
        PackingListView.as_view(checkout=True),
        name="checkout_packing_list",
    ),
    path(
        "packing-lists/checkout/booking/",
        BookingPackingView.as_view(checkout=True),
        name="checkout_booking_packing",
    ),
    path("packing-lists/<int:pk>/", EquipmentListDetailView.as_view(), name="equipmentlist_detail"),
    path(
        "packing-lists/<int:pk>/pdf/",
        EquipmentListDetailPDFView.as_view(),
        name="equipmentlist_detail_pdf",
    ),
    # Depot control, maintenance, orders & history
    path("depo/", LandingView.as_view(), name="landing"),
    path("depo/settings/", DepoSettingsView.as_view(), name="settings"),
    path("depo/control/", IndexView.as_view(), name="index"),
    path("depo/control/overview/", OverviewView.as_view(), name="overview"),
    path("depo/control/maintenance/", ScheduleView.as_view(), name="schedule"),
    path(
        "depo/control/maintenance/add/",
        MaintenanceAddView.as_view(),
        name="maintenance_add",
    ),
    path(
        "depo/control/maintenance/<int:pk>/edit/",
        MaintenanceSettingsView.as_view(),
        name="maintenance_settings",
    ),
    path(
        "depo/control/maintenance/<int:pk>/remove/",
        MaintenanceRemoveView.as_view(),
        name="maintenance_remove",
    ),
    path("depo/control/start/", ControlStartView.as_view(), name="control_start"),
    path(
        "depo/control/checkin/",
        ControlStartView.as_view(flow=DepoRecord.Flow.CHECK_IN),
        name="checkin",
    ),
    path(
        "depo/control/maintenance/select/",
        ControlStartView.as_view(flow=DepoRecord.Flow.MAINTENANCE),
        name="maintenance_select",
    ),
    path("depo/control/maintenance/wo/<int:pk>/", WorkOrderDetailView.as_view(), name="work_order"),
    path("depo/control/maintenance/done/", MaintenanceDoneView.as_view(), name="maintenance_done"),
    *control_pages("depo/control/", "control"),
    *control_pages("depo/control/checkin/", "checkin_control", flow=DepoRecord.Flow.CHECK_IN),
    *control_pages(
        "depo/control/maintenance/wo/",
        "maintenance_control",
        "control/",
        work_order_page,
        flow=DepoRecord.Flow.MAINTENANCE,
    ),
    path("depo/control/checkout/", CheckoutStartView.as_view(), name="checkout_start"),
    path(
        "depo/control/checkouts/<int:pk>/",
        CheckoutDetailView.as_view(),
        name="checkout_detail",
    ),
    path("depo/control/orders/", EquipmentOrderListView.as_view(), name="equipment_order_list"),
    path(
        "depo/control/orders/<int:pk>/",
        EquipmentOrderDetailView.as_view(),
        name="equipment_order_detail",
    ),
    path("depo/control/history/", HistoryListView.as_view(), name="history"),
    path("depo/control/history/<int:pk>/", HistoryDetailView.as_view(), name="history_detail"),
]
