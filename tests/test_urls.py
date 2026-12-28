from django.test import SimpleTestCase
from django.urls import resolve, reverse

from ephios_depot.urls import urlpatterns

PATHS = {
    "equipment_list": ([], "/equipment/"),
    "equipment_add": ([], "/equipment/add/"),
    "equipment_edit": ([7], "/equipment/edit/7/"),
    "equipment_delete": ([7], "/equipment/delete/7/"),
    "equipment_locations": ([], "/equipment/locations/"),
    "equipment_location_delete": ([7], "/equipment/locations/7/delete/"),
    "equipment_detail": ([7], "/equipment/7/"),
    "equipmentlist_list": ([], "/packing-lists/"),
    "equipmentlist_create": ([], "/packing-lists/new/"),
    "equipmentlist_edit": ([7], "/packing-lists/7/edit/"),
    "equipmentlist_delete": ([7], "/packing-lists/7/delete/"),
    "equipmentlist_detail": ([7], "/packing-lists/7/"),
    "equipmentlist_detail_pdf": ([7], "/packing-lists/7/pdf/"),
    "landing": ([], "/depot/"),
    "settings": ([], "/depot/settings/"),
    "index": ([], "/depot/control/"),
    "overview": ([], "/depot/control/overview/"),
    "schedule": ([], "/depot/control/maintenance/"),
    "maintenance_add": ([], "/depot/control/maintenance/add/"),
    "maintenance_settings": ([7], "/depot/control/maintenance/7/edit/"),
    "equipment_maintenance": ([7], "/equipment/7/maintenance/"),
    "maintenance_remove": ([7], "/depot/control/maintenance/7/remove/"),
    "control_start": ([], "/depot/control/start/"),
    "checkin": ([], "/depot/control/checkin/"),
    "maintenance_select": ([], "/depot/control/maintenance/select/"),
    "work_order": ([7], "/depot/control/maintenance/wo/7/"),
    "maintenance_done": ([], "/depot/control/maintenance/done/"),
    "control": ([7], "/depot/control/7/"),
    "control_summary": ([7], "/depot/control/7/summary/"),
    "control_order": ([7, 3], "/depot/control/7/3/order/"),
    "control_deviation": ([7, 3], "/depot/control/7/3/deviation/"),
    "checkin_control": ([7], "/depot/control/checkin/7/"),
    "checkin_control_summary": ([7], "/depot/control/checkin/7/summary/"),
    "checkin_control_order": ([7, 3], "/depot/control/checkin/7/3/order/"),
    "checkin_control_deviation": ([7, 3], "/depot/control/checkin/7/3/deviation/"),
    "maintenance_control": ([7], "/depot/control/maintenance/wo/7/control/"),
    "maintenance_control_summary": ([7], "/depot/control/maintenance/wo/7/control/summary/"),
    "maintenance_control_order": ([7, 3], "/depot/control/maintenance/wo/7/control/3/order/"),
    "maintenance_control_deviation": (
        [7, 3],
        "/depot/control/maintenance/wo/7/control/3/deviation/",
    ),
    "checkout_start": ([], "/depot/control/checkout/"),
    "checkout_detail": ([7], "/depot/control/checkouts/7/"),
    "equipment_order_list": ([], "/depot/control/orders/"),
    "equipment_order_detail": ([7], "/depot/control/orders/7/"),
    "history": ([], "/depot/control/history/"),
    "history_detail": ([7], "/depot/control/history/7/"),
    "booking_packing": ([], "/packing-lists/booking/"),
    "checkout_packing_list": ([], "/packing-lists/checkout/"),
    "checkout_booking_packing": ([], "/packing-lists/checkout/booking/"),
}


class DepotUrlTests(SimpleTestCase):
    def test_every_depot_page_keeps_its_path(self):
        for name, (args, path) in PATHS.items():
            with self.subTest(name=name):
                self.assertEqual(reverse(f"depot:{name}", args=args), path)
                self.assertEqual(resolve(path).view_name, f"depot:{name}")

    def test_a_new_depot_page_is_listed_here(self):
        self.assertEqual({pattern.name for pattern in urlpatterns}, set(PATHS))
