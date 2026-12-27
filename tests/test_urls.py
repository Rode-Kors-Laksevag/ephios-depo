from django.test import SimpleTestCase
from django.urls import resolve, reverse

from ephios_depo.urls import urlpatterns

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
    "landing": ([], "/depo/"),
    "settings": ([], "/depo/settings/"),
    "index": ([], "/depo/control/"),
    "overview": ([], "/depo/control/overview/"),
    "schedule": ([], "/depo/control/maintenance/"),
    "maintenance_add": ([], "/depo/control/maintenance/add/"),
    "maintenance_settings": ([7], "/depo/control/maintenance/7/edit/"),
    "equipment_maintenance": ([7], "/equipment/7/maintenance/"),
    "maintenance_remove": ([7], "/depo/control/maintenance/7/remove/"),
    "control_start": ([], "/depo/control/start/"),
    "checkin": ([], "/depo/control/checkin/"),
    "maintenance_select": ([], "/depo/control/maintenance/select/"),
    "work_order": ([7], "/depo/control/maintenance/wo/7/"),
    "maintenance_done": ([], "/depo/control/maintenance/done/"),
    "control": ([7], "/depo/control/7/"),
    "control_summary": ([7], "/depo/control/7/summary/"),
    "control_order": ([7, 3], "/depo/control/7/3/order/"),
    "control_deviation": ([7, 3], "/depo/control/7/3/deviation/"),
    "checkin_control": ([7], "/depo/control/checkin/7/"),
    "checkin_control_summary": ([7], "/depo/control/checkin/7/summary/"),
    "checkin_control_order": ([7, 3], "/depo/control/checkin/7/3/order/"),
    "checkin_control_deviation": ([7, 3], "/depo/control/checkin/7/3/deviation/"),
    "maintenance_control": ([7], "/depo/control/maintenance/wo/7/control/"),
    "maintenance_control_summary": ([7], "/depo/control/maintenance/wo/7/control/summary/"),
    "maintenance_control_order": ([7, 3], "/depo/control/maintenance/wo/7/control/3/order/"),
    "maintenance_control_deviation": (
        [7, 3],
        "/depo/control/maintenance/wo/7/control/3/deviation/",
    ),
    "checkout_start": ([], "/depo/control/checkout/"),
    "checkout_detail": ([7], "/depo/control/checkouts/7/"),
    "equipment_order_list": ([], "/depo/control/orders/"),
    "equipment_order_detail": ([7], "/depo/control/orders/7/"),
    "history": ([], "/depo/control/history/"),
    "history_detail": ([7], "/depo/control/history/7/"),
    "booking_packing": ([], "/packing-lists/booking/"),
    "checkout_packing_list": ([], "/packing-lists/checkout/"),
    "checkout_booking_packing": ([], "/packing-lists/checkout/booking/"),
}


class DepoUrlTests(SimpleTestCase):
    def test_every_depo_page_keeps_its_path(self):
        for name, (args, path) in PATHS.items():
            with self.subTest(name=name):
                self.assertEqual(reverse(f"depo:{name}", args=args), path)
                self.assertEqual(resolve(path).view_name, f"depo:{name}")

    def test_a_new_depo_page_is_listed_here(self):
        self.assertEqual({pattern.name for pattern in urlpatterns}, set(PATHS))
