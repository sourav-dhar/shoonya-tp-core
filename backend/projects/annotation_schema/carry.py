"""Keeping the answers the annotation screen cannot show (design spec B.5, card P1-5b).

After a new version of the form, a retired question and a deprecated option are no longer in the form. Label Studio
1.4.0 leaves a retired question's answer out when it loads an annotation, takes a deprecated label off a mark, and
drops a deprecated choice as soon as the question is touched: saving an old annotation again would write it without
them.

The rule: **what the screen cannot show, a save does not remove; what it shows, the save decides.** ``for_screen`` is
what a screen is given of a stored result, ``carry_over`` puts back into a checked result what a stored one holds and
the screen was not given.

====================================  ==================================================================================
retired question                      its items are kept as stored, unless the save itself answers the question (a tab
                                      that was open before the change)
deprecated option, multi choice       added to the codes the save has
deprecated option, single choice      kept when the save has no answer to the question; another answer replaces it
deprecated label, mark with no other  kept, unless the save holds the same mark
deprecated label, mark with others    added back to the same mark; deleting the mark deletes it
a question with one label a mark      a save that holds the same mark decides its label
a question the saved answers hide     nothing is kept, except of a retired one: hidden answers are never stored
====================================  ==================================================================================

The consequence: an annotator cannot take out a deprecated code or label any more. And what is hidden is decided by
the current version alone, which is why ``evolution`` never brings a removed thing back once there are annotations: a
save from a screen that was open while it was gone would be read as deleting its answers.

Pure Python, no Django.
"""

from .results import _chosen_codes, _condition_holds
from .spec import Schema


def _questions(schema):
    if not isinstance(schema, Schema):
        raise TypeError("This takes a parsed Schema, not raw owner JSON")
    return {"q_" + question.name: question for question in schema.questions}


def _deprecated(question):
    return {o.code for o in question.options + question.labels if o.deprecated}


def _key(question):
    """The key of the codes in the value of an item of this question, or None for a question without codes."""
    if question.type == "span_labels":
        return "labels"
    if question.type in ("single_choice", "multi_choice"):
        return "choices"
    return None


def _parts(questions, result):
    """``(item, question, value, codes, hidden codes)`` for every item of ``result``: the question is None for what
    is no answer to this form, the two lists are empty for a question without codes."""
    for item in result:
        name = item.get("from_name") if isinstance(item, dict) else None
        question = questions.get(name) if isinstance(name, str) else None
        value = item.get("value") if question is not None else None
        key = None if question is None else _key(question)
        codes = value.get(key) if key and isinstance(value, dict) else None
        codes = [c for c in codes if type(c) is str] if isinstance(codes, list) else []
        gone = _deprecated(question) if codes else set()
        yield item, question, value, codes, [c for c in codes if c in gone]


def _with_codes(item, question, codes):
    return dict(item, value=dict(item["value"], **{_key(question): codes}))


def for_screen(schema, result):
    """``result`` as the screen may get it: without the answers of retired questions and without deprecated codes
    (an item that has nothing else is left out). Anything that is no list is given as it is; the input is not
    changed."""
    questions = _questions(schema)
    if not isinstance(result, list):
        return result
    shown = []
    for item, question, _, codes, hidden in _parts(questions, result):
        if question is not None and question.retired:
            continue
        if not hidden:
            shown.append(item)
        elif len(hidden) < len(codes):
            kept = [c for c in codes if c not in hidden]
            shown.append(_with_codes(item, question, kept))
    return shown


def _same_mark(one, other):
    """The same words of the same question, and not two ids: the screen keeps both when it loads and saves a mark."""
    if not isinstance(other, dict) or one.get("from_name") != other.get("from_name"):
        return False
    a, b = one.get("value"), other.get("value")
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    if (a.get("start"), a.get("end")) != (b.get("start"), b.get("end")):
        return False
    return not one.get("id") or not other.get("id") or one["id"] == other["id"]


def carry_over(schema, stored, cleaned):
    """``cleaned`` (a result ``check_result`` returned) plus what ``stored`` holds and the screen was not given.
    Added items go to the end: the annotator's screen recognises a row by its first item. Neither input is changed,
    and doing it again with what it returned adds nothing."""
    questions = _questions(schema)
    merged = list(cleaned)
    if not isinstance(stored, list):
        return merged
    answered = {item.get("from_name") for item in merged if isinstance(item, dict)}
    chosen = _chosen_codes(cleaned)
    for item, question, value, codes, hidden in _parts(questions, stored):
        if question is None:
            continue
        if question.retired:
            if item["from_name"] not in answered:
                merged.append(item)
            continue
        if not hidden or not _condition_holds(question, chosen):
            continue
        if question.type == "span_labels":
            twin = next(
                (i for i, other in enumerate(merged) if _same_mark(item, other)), None
            )
        else:
            twin = next(
                (
                    i
                    for i, other in enumerate(merged)
                    if isinstance(other, dict)
                    and other.get("from_name") == item["from_name"]
                ),
                None,
            )
        if twin is None:
            # a choice answer keeps the hidden codes only: the others were unchosen on the screen
            if question.type == "span_labels":
                if len(hidden) == len(codes):
                    merged.append(item)
            else:
                merged.append(_with_codes(item, question, hidden))
            continue
        if question.type == "single_choice" or (
            question.type == "span_labels" and not question.multiple_labels_per_span
        ):
            continue  # one answer only: the save's stands
        have = merged[twin]["value"][_key(question)]
        missing = [c for c in hidden if c not in have]
        if not missing:
            continue
        joined = list(have) + missing
        if question.type == "span_labels":
            order = [label.code for label in question.labels]
            joined.sort(key=order.index)
        merged[twin] = _with_codes(merged[twin], question, joined)
    return merged
