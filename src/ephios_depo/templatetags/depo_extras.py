from django import template
from django.utils import timezone
from django.utils.html import format_html_join
from django.utils.translation import gettext, ngettext

from ephios_resourcekits.repeats import describe_text

register = template.Library()
register.filter(describe_text)


def _tooltip(lines):
    ordered = sorted(lines, key=lambda line: (len(line), line.casefold()))
    return format_html_join(
        "", "<div>{}</div>", ((line,) for line in ordered or [gettext("No items.")])
    )


def _content_line(item, amount):
    return str(item) if amount is None else f"{item} × {amount}"


@register.filter
def contents_tooltip(contents):
    return _tooltip(_content_line(content.item, content.amount) for content in contents)


@register.filter
def checkout_tooltip(record):
    return _tooltip(str(item.equipment) for item in record.items.all())


@register.filter
def order_tooltip(order):
    return gettext("Expected delivery") if order.open_lines else order.get_status_display()


@register.filter
def days_until_due(date):
    days = (date - timezone.localdate()).days
    if days > 0:
        return ngettext("In %(days)d day", "In %(days)d days", days) % {"days": days}
    return ngettext("%(days)d day overdue", "%(days)d days overdue", -days) % {"days": -days}
