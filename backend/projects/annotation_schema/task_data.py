"""The task data of a custom project (design spec B.6): what the annotator's browser receives for one record.

``task_data_for(schema, fields_json, language, record_id)`` returns ``{record_id, language, f_<name>: text}`` with a
key for every field of the schema (an absent key would show as "undefined" in a Header) and nothing else: columns the
schema does not use never reach the browser. Every value is text, cut at the field's ``max_display_chars`` with a
visible marker; exports always use the full value.

``display_value`` is the one function that turns a stored value into the text the annotator sees. Whoever checks a
span against the record (P3-1, P3-3) must call it on the stored value first, because span offsets count the displayed
text. Two further steps are NOT done here and belong to that check:

* Label Studio 1.4.0 replaces ``<script ...>...</script>`` and ``<iframe ...>`` in a ``Text`` value with the text
  ``<ls-stub></ls-stub>`` before it shows it (``RichText/model.js``, ``setRemoteValue``: the regular expressions
  ``/<script\\b.*?<\\/script>/g`` and ``/<iframe\\b.*?(?:\\/>|<\\/iframe>)/g``, which do not cross a line break). The
  check must apply the same rewrite to ``display_value``'s result before it compares ``text[start:end]`` with the span;
* offsets are code points, as Label Studio sends them (P0-1): no conversion from UTF-16.

What this function does do: line endings. Label Studio shows the text through an HTML parser, which turns a CRLF or a
lone CR into a line feed, so ``\\r\\n`` and ``\\r`` become ``\\n`` before the text is cut and before offsets are counted.

Pure Python, no Django.
"""

import json
import re

from .spec import Schema

#: shown after a cut value, so an annotator knows the document goes on
TRUNCATION_MARKER = " [truncated]"

#: what a NUL or a lone surrogate becomes (U+FFFD, the replacement character)
REPLACEMENT = chr(0xFFFD)

#: CRLF and a lone CR: the HTML parser behind Label Studio's text shows them as one line feed
_LINE_ENDINGS = re.compile("\r\n?")

#: a NUL cannot be stored in a Postgres JSON column and a lone surrogate cannot be written as UTF-8
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


def _as_text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        # booleans become ``true``/``false``, numbers their JSON form, lists and objects compact JSON text
        return json.dumps(
            value, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        )
    except (TypeError, ValueError, RecursionError):
        return ""


def display_value(value, max_display_chars):
    """The text shown for a stored ``value``: always a string, at most ``max_display_chars`` code points plus the
    truncation marker."""
    text = _UNSTORABLE.sub(REPLACEMENT, _as_text(value))
    text = _LINE_ENDINGS.sub("\n", text)
    if len(text) > max_display_chars:
        text = text[:max_display_chars] + TRUNCATION_MARKER
    return text


def task_data_for(schema, fields_json, language, record_id):
    """The task data for one record of a custom project."""
    if not isinstance(schema, Schema):
        raise TypeError("task_data_for takes a parsed Schema, not raw owner JSON")
    if fields_json is None:
        fields_json = {}
    if not isinstance(fields_json, dict):
        raise TypeError("fields_json must be a JSON object")
    data = {"record_id": record_id, "language": language or ""}
    for field in schema.fields:
        data["f_" + field.name] = display_value(
            fields_json.get(field.source), field.max_display_chars
        )
    return data
