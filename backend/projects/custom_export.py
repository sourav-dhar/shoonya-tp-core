"""JSONL and CSV of the normalised rows of a custom project (design spec B.10, card P3-3a).

A row is a dict:

* ``record_id``, ``external_id``, ``project_id``, ``schema_version``, ``task_id``, ``stage``, ``language``;
* ``fields``: ``normalise.record_fields``; ``answers``: ``normalise.normalise_result``;
* ``shown_fields``: ``normalise.shown_fields`` (may be left out when empty);
* ``annotated_by``, ``reviewed_by``, ``super_checked_by``: user ids, never e-mails (internal downloads only);
* ``source``: the record's ``source_json``.

JSONL writes the row as it is, so what may not leave the server must not be in it. CSV writes only the columns of
``csv_columns``: one per field and per question, named as the JSONL paths are.

No Django here.
"""

import csv
import json

from utils.csv_safe import escape_row

_HEAD = (
    "record_id",
    "external_id",
    "project_id",
    "schema_version",
    "task_id",
    "stage",
    "language",
)
_TAIL = ("annotated_by", "reviewed_by", "super_checked_by", "source")

#: JSON allows these inside a string, but some line readers (``str.splitlines`` among them) break a line at them
_LINE_ENDS = {code: "\\u%04x" % code for code in (0x85, 0x2028, 0x2029)}


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def write_jsonl(rows, fp):
    """One line per row into the text file ``fp`` (UTF-8). Returns the number of rows."""
    count = 0
    for row in rows:
        fp.write(_json(row).translate(_LINE_ENDS) + "\n")
        count += 1
    return count


def _span_targets(schema):
    targets = {q.target for q in schema.questions if q.type == "span_labels"}
    return [field.name for field in schema.fields if field.name in targets]


def csv_columns(schema):
    """The header: field and question names never clash with the row's own keys, being under a prefix."""
    return (
        list(_HEAD)
        + ["fields." + field.name for field in schema.fields]
        + ["shown_fields." + name for name in _span_targets(schema)]
        + ["answers." + question.name for question in schema.questions]
        + list(_TAIL)
    )


def _cell(value):
    """A value as CSV holds it: text and numbers as they are, nothing for ``None``, anything else as JSON."""
    if value is None:
        return ""
    if isinstance(value, str) or type(value) in (int, float):
        return value
    return _json(value)


def _csv_row(row, schema, shown_names):
    fields, answers = row["fields"], row["answers"]
    shown = row.get("shown_fields") or {}
    values = [row.get(key) for key in _HEAD]
    values += [fields.get(field.name) for field in schema.fields]
    values += [shown.get(name) for name in shown_names]
    for question in schema.questions:
        answer = answers.get(question.name)
        if question.type == "multi_choice" and answer is not None:
            answer = ";".join(answer)
        values.append(answer)
    values += [row.get(key) for key in _TAIL]
    return escape_row([_cell(value) for value in values])


def write_csv(rows, fp, schema):
    """A header and one line per row into ``fp``, a text file opened with ``newline=""``. Text that a spreadsheet
    would run as a formula is escaped (``utils.csv_safe``). Returns the number of rows.
    """
    writer = csv.writer(fp)
    writer.writerow(escape_row(csv_columns(schema)))
    shown_names = _span_targets(schema)
    count = 0
    for row in rows:
        writer.writerow(_csv_row(row, schema, shown_names))
        count += 1
    return count
