"""Whitelist for user-supplied lookups (``filter_string``, ``search_keys``, ``search_<key>``, download filters).

Review 4 (I1): these helpers used to turn request keys straight into ORM keyword arguments, so a caller could
write ``instance_id__organisation_id__user__password__startswith=...`` and learn password hashes one character
at a time. A key is now accepted only in one of these shapes, checked against the model that is being filtered:

    <field>                      a concrete, non-relational field of that model
    <field>__<operator>          operator from ALLOWED_OPERATORS
    <json field>__<key>[__<key>...][__<operator>]     keys of a JSON column of that same model (at most 3 levels)

Anything else is refused: relation traversal (``instance_id__...``, ``__user__``), foreign keys and reverse
relations, unknown fields, operators outside the list (``regex``, ``search``, ``in``, ``range``, ...), too many
keys, over-long keys or values. Refusal raises ``LookupRefused`` (a ``ValueError``) instead of silently running
a different query.
"""
import re
from urllib.parse import parse_qsl

ALLOWED_OPERATORS = frozenset(
    {
        "exact",
        "iexact",
        "contains",
        "icontains",
        "startswith",
        "istartswith",
        "endswith",
        "iendswith",
        "gt",
        "gte",
        "lt",
        "lte",
        "isnull",
    }
)
MAX_KEYS = 10
MAX_KEY_LENGTH = 100
MAX_VALUE_LENGTH = 500
MAX_FILTER_STRING_LENGTH = 4000
MAX_JSON_DEPTH = 3
_JSON_KEY = re.compile(r"^[A-Za-z0-9_\- ]{1,50}$")
_FIELD_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")


def _reserved_json_lookups():
    """Names Django would run as a LOOKUP when they come last in a JSON key path (``regex``, ``in``, ``has_key``,
    ``contained_by``, ...). The operators of ALLOWED_OPERATORS are handled before this check."""
    from django.db.models import JSONField
    from django.db.models.fields.json import KeyTransform

    names = set(JSONField.get_lookups()) | set(KeyTransform.get_lookups())
    names |= {"in", "range", "regex", "iregex", "has_key", "has_keys", "has_any_keys", "search"}
    return frozenset(names - ALLOWED_OPERATORS)


class LookupRefused(ValueError):
    """A lookup key or value that is not on the whitelist."""


def filterable_fields(model):
    """name -> field for the concrete, non-relational fields of ``model`` (no foreign keys, no reverse
    relations, no many-to-many)."""
    return {
        field.name: field
        for field in model._meta.get_fields()
        if getattr(field, "concrete", False) and not field.is_relation
    }


def all_dataset_fields():
    """Union of the filterable field names of every dataset item model (for checks made before the
    dataset type is known)."""
    from django.apps import apps

    from dataset.models import DatasetBase

    names = {}
    for model in apps.get_app_config("dataset").get_models():
        if issubclass(model, DatasetBase):
            names.update(filterable_fields(model))
    return names


def clean_lookup_key(key, fields):
    """Return ``key`` unchanged when it is an allowed lookup over ``fields`` (name -> field), else raise."""
    if not isinstance(key, str) or not key or len(key) > MAX_KEY_LENGTH:
        raise LookupRefused("Invalid filter key.")
    parts = key.split("__")
    name = parts[0]
    if not _FIELD_NAME.match(name) or name not in fields:
        raise LookupRefused("Unknown filter field: %s" % name[:40])
    rest = parts[1:]
    if rest and rest[-1] in ALLOWED_OPERATORS:
        rest = rest[:-1]
    if not rest:
        return key
    # whatever is left must be keys inside a JSON column of this very model
    is_json = fields[name].get_internal_type() == "JSONField"
    if not is_json or len(rest) > MAX_JSON_DEPTH:
        raise LookupRefused("Filter key not allowed: %s" % key[:60])
    for part in rest:
        if not _JSON_KEY.match(part):
            raise LookupRefused("Filter key not allowed: %s" % key[:60])
    # a trailing ``regex`` / ``in`` / ``range`` / ``has_key`` would not be read as a key but run as a lookup
    if rest[-1] in _reserved_json_lookups():
        raise LookupRefused("Filter key not allowed: %s" % key[:60])
    return key


def clean_lookup_value(value):
    if isinstance(value, str) and len(value) > MAX_VALUE_LENGTH:
        raise LookupRefused("Filter value too long.")
    return value


def clean_lookups(params, model=None):
    """The same mapping, after every key and value passed the whitelist (``model=None`` checks the key
    syntax against the union of all dataset models)."""
    if not isinstance(params, dict):
        raise LookupRefused("Filter must be a mapping.")
    if len(params) > MAX_KEYS:
        raise LookupRefused("Too many filter keys.")
    fields = filterable_fields(model) if model is not None else all_dataset_fields()
    return {
        clean_lookup_key(key, fields): clean_lookup_value(value)
        for key, value in params.items()
    }


def parse_filter_string(filter_string, model=None, keep_blank_values=False):
    """``a=b&c__icontains=d`` as a checked dict; empty / missing means no filter."""
    if not filter_string:
        return {}
    if not isinstance(filter_string, str) or len(filter_string) > MAX_FILTER_STRING_LENGTH:
        raise LookupRefused("Invalid filter string.")
    pairs = parse_qsl(filter_string, keep_blank_values=keep_blank_values)
    if len(pairs) > MAX_KEYS:
        raise LookupRefused("Too many filter keys.")
    return clean_lookups(dict(pairs), model)
