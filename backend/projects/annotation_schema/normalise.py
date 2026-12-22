"""The normalised form of one final answer (design spec B.7, card P3-3a): what downloads and exports hold.

``normalise_result(schema, result, field_texts)`` returns every question of the form, in schema order, retired ones
included, each with its answer or ``None``:

=================  ======================================================================
``single_choice``  the option code
``multi_choice``   the codes in option order
``rating``         an integer
``number``         a number (an integer for a whole-number question)
``text``           the lines joined; ``None`` for a pre-filled box nobody changed
``span_labels``    ``[{start, end, text, labels}]`` by position, labels in option order
=================  ======================================================================

``schema`` is the project's **latest** version: ``evolution`` keeps it able to read every earlier result. ``result``
is the stored ``Annotation.result``. ``field_texts`` is the task data (``Task.data``), not the record: span offsets are
code points of the shown text (cut at ``max_display_chars`` as it was when the task was built, then stubbed by
``results.text_as_shown``), and a pre-filled box starts with the cut text. Offsets are not converted.

It never refuses. A stored answer may be older than the save check or than the form, so whatever is not an answer to
the form is left out: hidden and unknown items, unknown codes, two choices where one is allowed, and a span that does
not match the text at its offsets.

``record_fields`` gives the full values the export shows next to the answers, and ``shown_fields`` the shown text of a
field whose span offsets do not index that value.

Pure Python, no Django.
"""

from .results import (
    _chosen_codes,
    _condition_holds,
    _Shown,
    matches_mark,
    same_as_prefill,
)
from .spec import NUMBER_ABS_MAX, Schema

# each reader takes (question, item, shown) and returns the answer, or None when the item holds none


def _codes(value, key, options):
    """The codes of ``value[key]`` that the question has (deprecated ones too), in option order."""
    sent = value.get(key)
    if not isinstance(sent, list):
        return []
    chosen = {code for code in sent if type(code) is str}
    return [option.code for option in options if option.code in chosen]


def _single_choice(question, item, _):
    if item.get("type") != "choices":
        return None
    codes = _codes(item["value"], "choices", question.options)
    return codes[0] if len(codes) == 1 else None


def _multi_choice(question, item, _):
    if item.get("type") != "choices":
        return None
    return _codes(item["value"], "choices", question.options) or None


def _rating(question, item, _):
    # either widget: the form may have been changed before the annotations of the project were deleted, and a
    # stored answer is never refused here
    levels = range(question.min, question.max + 1)
    value = item["value"]
    if item.get("type") == "choices":
        sent = value.get("choices")
        chosen = {str(level): level for level in levels}
        if isinstance(sent, list) and len(sent) == 1 and type(sent[0]) is str:
            return chosen.get(sent[0])
        return None
    rating = value.get("rating")
    if item.get("type") != "rating" or type(rating) not in (int, float):
        return None
    # 0 is a cleared star rating
    return int(rating) if rating and rating in levels else None


def _number(question, item, _):
    number = item["value"].get("number")
    if item.get("type") != "number" or type(number) not in (int, float):
        return None
    # false for NaN, an infinity and an integer too large for a float
    if not abs(number) <= NUMBER_ABS_MAX:
        return None
    # an emptied number box sends 0
    if number == 0 and (
        (question.min is not None and question.min > 0)
        or (question.max is not None and question.max < 0)
    ):
        return None
    if question.integer and number == int(number):
        return int(number)
    return number


def _text(question, item, shown):
    lines = item["value"].get("text")
    lines = [lines] if type(lines) is str else lines
    if item.get("type") != "textarea" or not isinstance(lines, list):
        return None
    if not all(type(line) is str for line in lines):
        return None
    prefill = None
    if question.prefill_field is not None:
        prefill = shown.raw(question.prefill_field)
        # the pre-fill Label Studio appends to a stored answer on update
        lines = list(lines)
        while len(lines) > 1 and same_as_prefill(lines[-1], prefill):
            lines.pop()
    text = "\n".join(lines)
    if not text.strip():
        return None
    if prefill is not None and same_as_prefill(text, prefill):
        return None  # no correction
    return text


def _span(question, item, shown):
    value = item["value"]
    if item.get("type") != "labels":
        return None
    labels = _codes(value, "labels", question.labels)
    start, end, sent = value.get("start"), value.get("end"), value.get("text")
    if not labels or type(start) is not int or type(end) is not int:
        return None
    document = shown.text(question.target)
    if not 0 <= start < end <= len(document):
        return None
    piece = document[start:end]
    if not matches_mark(sent, piece, question.target in shown.word_fields):
        return None
    return {"start": start, "end": end, "text": piece, "labels": labels}


_READERS = {
    "single_choice": _single_choice,
    "multi_choice": _multi_choice,
    "rating": _rating,
    "number": _number,
    "text": _text,
    "span_labels": _span,
}


def _answer(question, items, shown):
    read = _READERS[question.type]
    found = (read(question, item, shown) for item in items)
    found = (answer for answer in found if answer is not None)
    if question.type != "span_labels":
        return next(found, None)
    return sorted(found, key=lambda s: (s["start"], s["end"], s["labels"])) or None


def normalise_result(schema, result, field_texts):
    """Question name to answer or ``None``. See the module docstring."""
    if not isinstance(schema, Schema):
        raise TypeError("normalise_result takes a parsed Schema, not raw owner JSON")
    result = result if isinstance(result, list) else []
    items = {}
    for item in result:
        if not isinstance(item, dict) or not isinstance(item.get("value"), dict):
            continue
        name = item.get("from_name")
        if isinstance(name, str):
            items.setdefault(name, []).append(item)
    chosen = _chosen_codes(result)
    shown = _Shown(schema.fields, field_texts or {})
    answers = {}
    for question in schema.questions:
        own = []
        if _condition_holds(question, chosen):
            target = "f_" + question.target
            own = [
                item
                for item in items.get("q_" + question.name, ())
                if item.get("to_name") == target
            ]
        answers[question.name] = _answer(question, own, shown)
    return answers


def record_fields(schema, fields_json):
    """Field name to the full stored value of the record (``None`` when it has none), for the form's fields only."""
    values = fields_json if isinstance(fields_json, dict) else {}
    return {field.name: values.get(field.source) for field in schema.fields}


def shown_fields(schema, answers, fields, field_texts):
    """Field name to shown text, for every field whose span offsets do not index the value in ``fields``: a script or
    iframe before a mark was stubbed, a mark reaches the truncation marker, the value is not text, or the record
    changed after its task was built. Empty for an ordinary record.

    ``answers`` is from ``normalise_result``, ``fields`` from ``record_fields``."""
    ends = {}
    for question in schema.questions:
        if question.type == "span_labels" and answers.get(question.name):
            end = max(mark["end"] for mark in answers[question.name])
            ends[question.target] = max(end, ends.get(question.target, 0))
    shown = _Shown(schema.fields, field_texts or {})
    different = {}
    for field in schema.fields:
        if field.name not in ends:
            continue
        value, text, end = (
            fields.get(field.name),
            shown.text(field.name),
            ends[field.name],
        )
        if not isinstance(value, str) or value[:end] != text[:end]:
            different[field.name] = text
    return different
