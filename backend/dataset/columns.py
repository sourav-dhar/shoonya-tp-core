"""What the columns of ``DocumentRecord`` rows hold, for the question builder (card P1-4b).

``summarise_columns(rows)`` takes the ``fields_json`` of some records and returns one entry per key, in key order:
``{"key", "kinds", "samples", "present_in"}``. ``kinds`` lists the kinds of value seen (``str``, ``num``, ``bool``,
``json``), ``samples`` up to three different values as text, each at most ``SAMPLE_CHARS`` characters, and
``present_in`` how many of the rows have a value (not ``null``) under the key.

Pure Python, no Django.
"""

from projects.annotation_schema.task_data import display_value

#: how many records are looked at, how many samples are kept and how long one may be
SAMPLE_RECORDS = 200
SAMPLES = 3
SAMPLE_CHARS = 200

_KINDS = ("str", "num", "bool", "json")


def _kind(value):
    # bool first: a Python bool is an int
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "num"
    if isinstance(value, str):
        return "str"
    return "json"


def summarise_columns(rows):
    columns = {}
    for fields in rows:
        if not isinstance(fields, dict):
            continue
        for key, value in fields.items():
            column = columns.setdefault(
                key, {"kinds": set(), "samples": [], "present_in": 0}
            )
            if value is None:
                continue
            column["present_in"] += 1
            column["kinds"].add(_kind(value))
            if len(column["samples"]) < SAMPLES:
                sample = display_value(value, SAMPLE_CHARS)[:SAMPLE_CHARS]
                if sample and sample not in column["samples"]:
                    column["samples"].append(sample)
    return [
        {
            "key": key,
            "kinds": [kind for kind in _KINDS if kind in columns[key]["kinds"]],
            "samples": columns[key]["samples"],
            "present_in": columns[key]["present_in"],
        }
        for key in sorted(columns)
    ]
