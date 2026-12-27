import re
from html import unescape
from types import SimpleNamespace

from django.template.loader import render_to_string
from django.test import SimpleTestCase
from django.utils import timezone

from ephios_depot.models import DepotOrder
from ephios_depot.templatetags.depot_extras import contents_tooltip, order_tooltip


class ContentsTooltipTests(SimpleTestCase):
    def test_all_contents_are_sorted_by_displayed_length_with_zero_and_missing_amounts(self):
        contents = [
            SimpleNamespace(item="Long equipment name", amount=2),
            SimpleNamespace(item="Pledd", amount=None),
            SimpleNamespace(item="Tau", amount=0),
        ]
        self.assertEqual(
            contents_tooltip(contents),
            "<div>Pledd</div><div>Tau × 0</div><div>Long equipment name × 2</div>",
        )

    def test_the_order_date_says_what_it_is_and_how_the_lines_stand(self):
        item = '<img src=x onerror="alert(1)"> & blanket'
        order = DepotOrder(
            started_at=timezone.now(),
            status="requested",
            lines=[
                {"reason": item, "title": "Box", "status": "requested"},
                {"reason": item, "title": "Bag", "status": "rejected"},
            ],
        )
        html = render_to_string(
            "depot/fragments/order_date.html",
            {"tooltip": order_tooltip(order), "count_date": order.delivery},
        )
        tooltip = unescape(re.search(r'title="([^"]*)"', html).group(1))
        self.assertEqual(tooltip, "Expected delivery")
        self.assertNotIn("img", html)
        self.assertIn(order.default_delivery.strftime("%d/%m"), html)
