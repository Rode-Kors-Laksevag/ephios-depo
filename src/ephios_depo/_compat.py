"""Standalone compatibility helpers for pure stock ephios (>=0.27)."""

import sys

from django.apps import apps as django_apps
from django.conf import settings
from django.db import models

from ephios.core import signals as core_signals
from ephios.core.plugins import get_enabled_plugins

HTML_TYPE_FORM = sys.intern("type_form")
page_buttons = getattr(core_signals, "page_buttons", None)
next_page = getattr(core_signals, "next_page", None)


def foreign_key(to, on_delete, related_name=None, verbose_name=None, **options):
    """A nullable foreign key; its index is declared and named in Meta.indexes."""
    options = {"null": True, "blank": True, "db_index": False} | options
    return models.ForeignKey(
        to, on_delete, related_name=related_name, verbose_name=verbose_name, **options
    )


def indexes(prefix, *fields):
    """A named index on each of these foreign keys."""
    return [models.Index(fields=[field], name=f"{prefix}_{field}_idx") for field in fields]


def next_page_url(request, after, default=None, **context):
    """Delegate to core's next_page hook if installed, otherwise return default."""
    core_fn = getattr(core_signals, "next_page_url", None)
    if callable(core_fn):
        return core_fn(request, after, default=default, **context)
    if next_page is not None:
        for __, url in next_page.send(sender=None, request=request, after=after, **context):
            if url:
                return url
    return default


def buttons_for(request, page, own=(), fallback=()):
    """Return permitted action buttons for ``page`` on both custom and pure stock ephios."""
    core_fn = getattr(core_signals, "buttons_for", None)
    if callable(core_fn):
        return core_fn(request, page, own)
    enabled = {plugin.module for plugin in get_enabled_plugins()}
    if page_buttons is not None:
        offered = [
            button
            for __, buttons in page_buttons.send(sender=None, request=request, page=page)
            for button in buttons or ()
        ]
    else:
        offered = list(fallback)
    user = request.user
    return [
        button
        for button in sorted([*own, *offered], key=lambda button: button.get("sort", 0))
        if (not button.get("plugin") or button["plugin"] in enabled)
        and (not button.get("permission") or user.has_perm(button["permission"]))
        and (
            not button.get("any_permissions")
            or any(user.has_perm(permission) for permission in button["any_permissions"])
        )
    ]


def geozone_position():
    """Return configured (latitude, longitude) for the home geozone, or None if unconfigured."""
    position = getattr(settings, "DEPO_GEOZONE_POSITION", None)
    if position is None:
        org = getattr(settings, "ORGANIZATION", None)
        if isinstance(org, dict):
            position = org.get("position")
    if position and len(position) == 2:
        return float(position[0]), float(position[1])
    return None


def deviations_installed():
    """Whether the optional ephios_deviations app is installed in Django."""
    return django_apps.apps_ready and django_apps.is_installed("ephios_deviations")


def get_deviation_model():
    """Return the Deviation model if ephios_deviations is installed, else None."""
    if not deviations_installed():
        return None
    try:
        return django_apps.get_model("deviations", "Deviation")
    except LookupError:
        return None


def get_deviation_type_model():
    """Return the DeviationType model if ephios_deviations is installed, else None."""
    if not deviations_installed():
        return None
    try:
        return django_apps.get_model("deviations", "DeviationType")
    except LookupError:
        return None
