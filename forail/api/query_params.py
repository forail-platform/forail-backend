"""Parsing for the query parameters Forail's own views read.

The generic field-lookup filter validates parameters that name a model
field. Parameters a view reads itself -- ``?since=``, ``?date_from=`` --
were handed to the ORM as raw strings, and Django's ValidationError for a
bad date is not something DRF translates: a 500 for ``?since=yesterday``.
"""

from django.utils.dateparse import parse_date, parse_datetime
from rest_framework.exceptions import ValidationError


def date_param(params, name):
    """An ISO 8601 date or date-time from ``params[name]``, or None if absent."""
    raw = params.get(name)
    if not raw:
        return None
    try:
        value = parse_datetime(raw) or parse_date(raw)
    except ValueError:  # well-formed but impossible, like 2026-02-30
        value = None
    if value is None:
        raise ValidationError({name: 'Expected an ISO 8601 date or date-time.'})
    return value


def id_param(params, name):
    """A primary key from ``params[name]``. Anything but digits is a 400.

    ``qs.filter(host_id='abc')`` raises ValueError while the query is being
    built -- inside get_queryset, before any validation -- so every Forail
    list view answered ``?host=abc`` with a 500.
    """
    raw = str(params.get(name, '')).strip()
    if not raw.isdecimal():
        raise ValidationError({name: 'Expected a numeric id.'})
    return int(raw)
