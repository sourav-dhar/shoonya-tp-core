"""Suggestions beside choice and rating questions (card P8-1; owner decision N3: shown, never pre-selected).

A question may name the field of the form that holds a suggested answer (``suggestion_field``) and, with it, the field
that holds how sure the source was (``suggestion_score_field``). Both are read from the task's data, ``f_<field>``:
the text the annotator's browser already has. The generated form is the same with and without them, and nothing here
writes anything.

A column is read with the question's options or bounds, so once there are annotations the evolution rules refuse to
change either key, or, on a question that has a suggestion, its options (none added or removed), a rating's ``min`` and
``max``, and ``min_selected`` and ``max_selected``: an earlier answer is never compared with a suggestion that was
read otherwise when it was given.

What a column may hold:

* one choice: the option's code;
* several choices: a list of codes (JSON), or codes joined with ``;``, as the CSV download writes them;
* a rating: a whole number of the scale (``4`` or ``4.0``; nothing is rounded).

Anything else is left out and counted (``Suggestion.ignored``): a label, another spelling, a value cut by the field's
``max_display_chars``. A list of several choices with fewer than ``min_selected`` or more than ``max_selected`` of the
question's codes could not be the answer: none of it is used and all of it is counted. A score that is not a finite
number is left out too.

Pure Python 3.7, no Django.
"""

import json
import math
import re
from dataclasses import dataclass
from typing import Optional

_NUMBER = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?")


@dataclass(frozen=True)
class Suggestion:
    #: a code, a list of codes in option order, or a rating's level; None when the column holds nothing usable
    value: object
    score: Optional[float]
    #: how many values of the column are not an answer of the question
    ignored: int


def _number(text):
    """The finite number ``text`` spells, or None."""
    if not _NUMBER.fullmatch(text):
        return None
    number = float(text)
    return number if math.isfinite(number) else None


def _text(task_data, field):
    value = task_data.get("f_" + field) if isinstance(task_data, dict) else None
    return value.strip() if isinstance(value, str) else ""


def _codes(question, offered_only):
    return [o.code for o in question.options if not (offered_only and o.deprecated)]


def _entries(text):
    """The values a column of several choices lists."""
    if text.startswith("["):
        try:
            found = json.loads(text)
        except (ValueError, RecursionError):
            return [text]
        return [v.strip() if isinstance(v, str) else None for v in found]
    return [part.strip() for part in text.split(";") if part.strip()]


def _value(question, text, offered_only):
    """``(suggested value, how many values were ignored)``."""
    if not text:
        return None, 0
    if question.type == "rating":
        number = _number(text)
        if number is None or number != int(number):
            return None, 1
        level = int(number)
        return (level, 0) if question.min <= level <= question.max else (None, 1)
    known = _codes(question, offered_only)
    if question.type == "single_choice":
        return (text, 0) if text in known else (None, 1)
    # sets: a bad column can list thousands of values, and the statistics read it in every task
    entries = _entries(text)
    listed, accepted = set(entries), set(known)
    chosen = [code for code in known if code in listed]
    ignored = sum(1 for entry in entries if entry not in accepted)
    most = question.max_selected
    if chosen and (
        len(chosen) < question.min_selected or (most is not None and len(chosen) > most)
    ):
        return None, ignored + len(chosen)
    return chosen or None, ignored


def suggestion_of(question, task_data, offered_only=False):
    """The ``Suggestion`` for ``question`` in a task, or None when the question takes none.

    ``offered_only``: for a screen, which cannot choose a deprecated option. Without it a deprecated code counts, as
    it does in the answers."""
    if question.suggestion_field is None:
        return None
    text = _text(task_data, question.suggestion_field)
    value, ignored = _value(question, text, offered_only)
    score = None
    if value is not None and question.suggestion_score_field is not None:
        score = _number(_text(task_data, question.suggestion_score_field))
    return Suggestion(value, score, ignored)


def _labels(question, value):
    """What a screen calls the suggested ``value``: the labels of its options, or of the rating's level."""
    if question.type == "rating":
        return [dict(question.scale_labels).get(value) or str(value)]
    names = {option.code: option.label for option in question.options}
    return [names[code] for code in (value if isinstance(value, list) else [value])]


def suggestions_for_screen(schema, task_data):
    """``({question name: entry}, ignored)`` for what an annotator is shown with a task: the questions in the form
    that have a usable suggestion, and how many values were left out. An entry is ``{"value", "labels", "score",
    "field", "column"}``: ``field`` is the form's field the value is in, ``column`` the record column it reads.
    """
    columns = {field.name: field.source for field in schema.fields}
    found, ignored = {}, 0
    for question in schema.questions:
        if question.retired:
            continue
        suggestion = suggestion_of(question, task_data, offered_only=True)
        if suggestion is None:
            continue
        ignored += suggestion.ignored
        if suggestion.value is not None:
            found[question.name] = {
                "value": suggestion.value,
                "labels": _labels(question, suggestion.value),
                "score": suggestion.score,
                "field": question.suggestion_field,
                "column": columns[question.suggestion_field],
            }
    return found, ignored


def matches_answer(question, answer, value):
    """Whether the normalised ``answer`` is the suggested ``value``; None when either is missing. Several choices
    match as sets."""
    if answer is None or value is None:
        return None
    if question.type == "multi_choice":
        return set(answer) == set(value)
    return answer == value
