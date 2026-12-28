from django.urls import path

from ephios_depot.models import DepotRecord
from ephios_depot.pdf import EquipmentListDetailPDFView
from ephios_depot.views.control import (
    ControlDeviationView,
    ControlOrderView,
    ControlStartView,
    ControlSummaryView,
    ControlView,
    work_order_page,
)
from ephios_depot.views.equipment import (
    EquipmentCreateView,
    EquipmentDeleteView,
    EquipmentDetailView,
    EquipmentListView,
    EquipmentUpdateView,
)
from ephios_depot.views.equipmentlist import (
    EquipmentListCreateView,
    EquipmentListDeleteView,
    EquipmentListDetailView,
    EquipmentListUpdateView,
)
from ephios_depot.views.equipmentlocation import (
    EquipmentLocationDeleteView,
    EquipmentLocationSetUpdateView,
)
from ephios_depot.views.equipmentorder import (
    EquipmentOrderDetailView,
    EquipmentOrderListView,
)
from ephios_depot.views.landing import IndexView, LandingView
from ephios_depot.views.maintenance import (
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
from ephios_depot.views.overview import CheckoutDetailView, OverviewView
from ephios_depot.views.packing import BookingPackingView, PackingListView, packing_lists
from ephios_depot.views.deviation_settings import DepotDeviationCategoryView


def control_pages(root, name, run="", wrap=lambda view: view, **flow):
    """The pages of one run. A check in and a maintenance each have their own, apart from a Depot Control."""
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


app_name = "depot"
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
    path("depot/", LandingView.as_view(), name="landing"),
    path(
        "depot/settings/deviation-category/",
        DepotDeviationCategoryView.as_view(),
        name="set_deviation_category",
    ),
    path("depot/control/", IndexView.as_view(), name="index"),
    path("depot/control/overview/", OverviewView.as_view(), name="overview"),
    path("depot/control/maintenance/", ScheduleView.as_view(), name="schedule"),
    path(
        "depot/control/maintenance/add/",
        MaintenanceAddView.as_view(),
        name="maintenance_add",
    ),
    path(
        "depot/control/maintenance/<int:pk>/edit/",
        MaintenanceSettingsView.as_view(),
        name="maintenance_settings",
    ),
    path(
        "depot/control/maintenance/<int:pk>/remove/",
        MaintenanceRemoveView.as_view(),
        name="maintenance_remove",
    ),
    path("depot/control/start/", ControlStartView.as_view(), name="control_start"),
    path(
        "depot/control/checkin/",
        ControlStartView.as_view(flow=DepotRecord.Flow.CHECK_IN),
        name="checkin",
    ),
    path(
        "depot/control/maintenance/select/",
        ControlStartView.as_view(flow=DepotRecord.Flow.MAINTENANCE),
        name="maintenance_select",
    ),
    path("depot/control/maintenance/wo/<int:pk>/", WorkOrderDetailView.as_view(), name="work_order"),
    path("depot/control/maintenance/done/", MaintenanceDoneView.as_view(), name="maintenance_done"),
    *control_pages("depot/control/", "control"),
    *control_pages("depot/control/checkin/", "checkin_control", flow=DepotRecord.Flow.CHECK_IN),
    *control_pages(
        "depot/control/maintenance/wo/",
        "maintenance_control",
        "control/",
        work_order_page,
        flow=DepotRecord.Flow.MAINTENANCE,
    ),
    path("depot/control/checkout/", CheckoutStartView.as_view(), name="checkout_start"),
    path(
        "depot/control/checkouts/<int:pk>/",
        CheckoutDetailView.as_view(),
        name="checkout_detail",
    ),
    path("depot/control/orders/", EquipmentOrderListView.as_view(), name="equipment_order_list"),
    path(
        "depot/control/orders/<int:pk>/",
        EquipmentOrderDetailView.as_view(),
        name="equipment_order_detail",
    ),
    path("depot/control/history/", HistoryListView.as_view(), name="history"),
    path("depot/control/history/<int:pk>/", HistoryDetailView.as_view(), name="history_detail"),
]
