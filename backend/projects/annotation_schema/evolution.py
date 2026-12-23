"""What may change in the form of a running project (design spec B.5, card P1-5a).

``diff(previous, proposed, has_annotations, labels_in_use)`` lists what differs and whether each change is allowed;
``apply`` gives the schema to store, or raises ``EvolutionRefused`` with the refused changes. ``previous`` is the
stored schema of the active version, ``proposed`` the owner's (``parse_schema`` without the server's marks: what is
retired or deprecated is left out of it, and stays so). ``has_annotations`` means that any annotation exists for the
project's tasks. Before the first one every change is allowed and ``proposed`` is stored as it is.

The promise kept afterwards: **the latest version can normalise every earlier result**
(``normalise.normalise_result``). So nothing that an answer refers to is deleted:

====================================================  ================================================================
remove a question                                     ``retired``: kept in the schema, not in the form
remove an option                                      ``deprecated``: kept in its place, not in the form, no hotkey
put either back (same name or code)                   refused: see "Nothing comes back" below
add a question or an option                           allowed
a field: add, remove, ``source``, ``type``            refused (task data holds the fields' texts)
a question's ``type``, ``target``, ``prefill_field``  refused (another name is another question)
its ``suggestion_field``, ``suggestion_score_field``  refused: the download says for every answer whether it is the
                                                      suggestion, so it must be the one that was shown
on a question with a ``suggestion_field``: add or     refused, for the same reason: they decide how the column is read
remove an option, a rating's ``min`` or ``max``,      (retire the question and add a new one)
``min_selected``, ``max_selected``
another code under the label of a removed option      refused: a code is what the answers hold
a rating's ``widget`` (scale or stars)                refused: the result type changes, old answers could not be saved
rating and number bounds, ``integer``,                wider only
``multiple_labels_per_span``
``visible_when``                                      wider only: more codes, or no condition
a span label that stored marks have                   cannot be removed
everything else                                       allowed, with a warning where the meaning or an old answer is touched
====================================================  ================================================================

**Nothing comes back.** A screen that was open while a question or option was retired does not have its answers, and
a save carries no version of the form it was made from. Were the thing put back, the save would be taken to have
deleted those answers (``carry``). So it takes a new name or code. Before the first annotation there is nothing to lose.

**Conditions.** Narrowing would export the old answers of the question as missing, so an option that the condition of
a live question names cannot be removed: the owner removes the whole condition or retires the question in the same
change. A retired question keeps its condition as it was, also when it names deprecated codes or a retired question.

**Span labels.** A label that marks use stays in the form: the screen could no longer show those marks.
``labels_in_use`` is the set of ``(question name, label code)`` of every mark of every stored annotation of the
project, drafts included; ``None`` (not known) refuses every removal of a span label.

The screen cannot show the answers of a retired question or a deprecated option. Keeping them when an old annotation
is saved again is the write path's business (``carry``).

A ``Change`` names parts by the schema's names and codes only, never by a text the owner wrote. ``apply`` and ``diff``
raise ``SchemaError`` when the schema to store breaks a limit of the validator (what is kept counts towards them). Its
paths point into ``proposed``, not into the merged document.

Pure Python, no Django.
"""

import re
from dataclasses import dataclass

from .errors import Problem, SchemaError
from .spec import Schema, canonical_dict, parse_schema

_RESAVE = (
    "Answers given before are kept, also when an old annotation is saved again. The question is no longer shown, so "
    "they cannot be changed, and it cannot be put back."
)
_RESAVE_OPTION = (
    "Answers given before keep it, also when an annotation is saved again. It is no longer shown, so it cannot be "
    "chosen or taken out, and it cannot be put back."
)
_RESTORE = (
    "cannot be put back once there are annotations: a screen that was open while it was removed does not have its "
    "answers, and saving from it would delete them."
)
_RESTORE_QUESTION = (
    f"A removed question {_RESTORE} Add a new question with another name."
)
_RESTORE_OPTION = (
    f"A removed option {_RESTORE} Add a new option with another code and label."
)
_MEANING = "Answers given before were given to the old wording."
_STRICTER = (
    "An answer given before may have to be changed when it is opened and saved again."
)

_FIELD_SET = "A field cannot be added or removed once there are annotations: the tasks hold the fields' text."
_FIELD_DATA = (
    "This cannot change once there are annotations: the tasks hold the field's text."
)
_IDENTITY = "This cannot change once there are annotations. Add a new question instead."
_WIDEN = "Once there are annotations this can only get wider."
_CONDITION = "Once there are annotations a condition can only get wider: name more options, or remove it."
_CONDITION_OPTION = (
    "An option that a condition names cannot be removed while the condition stays: remove the whole condition "
    "(the question is then always shown), or remove the question itself in the same change."
)
_RESULT_TYPE = (
    "A rating cannot change between a scale and stars once there are annotations: the screen sends the two as "
    "different kinds of answer, so the old ones could not be saved again."
)
_NOW_REQUIRED = "It is required and now applies where it did not: an answer given before may not have it."
_LABEL_IN_USE = (
    "There may be marks with this label, and the annotation screen could not show them any more. Rename the label "
    "instead."
)
_LABEL_TAKEN = "An option that has been removed has this label, and old answers hold its code. Use another label."
_SUGGESTED = (
    "This cannot change on a question with suggested answers once there are annotations: earlier answers would be "
    "compared with a suggestion that was never shown. Retire the question and add a new one with another name."
)
#: besides the options, what decides how a column of suggestions is read (``suggestions``)
_READ_BY = ("min", "max", "min_selected", "max_selected")


@dataclass(frozen=True)
class Change:
    kind: str  # stable identifier such as ``option_deprecated``
    path: str  # ``questions.<name>.options.<code>.label``: names and codes only
    allowed: bool = True
    reason: str = ""  # why it is refused
    warning: str = ""  # what an allowed change does to the project


class EvolutionRefused(ValueError):
    """The proposal cannot be published. ``changes`` holds the refused ones."""

    def __init__(self, changes):
        self.changes = tuple(changes)
        super().__init__("\n".join(f"{c.path}: {c.reason}" for c in self.changes))


class _Changes:
    def __init__(self, annotated):
        self.annotated = annotated
        self.found = []

    def add(self, kind, path, refuse="", warn=""):
        """``refuse`` and ``warn`` only count once there are annotations."""
        if not self.annotated:
            refuse = warn = ""
        self.found.append(
            Change(kind, path, not refuse, refuse, "" if refuse else warn)
        )


def _live(items, mark):
    return [item for item in items if not item.get(mark)]


def _order_changed(previous, proposed, key):
    """Whether what both have is in another order."""
    old = [item[key] for item in previous]
    new = [item[key] for item in proposed]
    return [k for k in old if k in new] != [k for k in new if k in old]


def _put_back(items, previous, key, kept):
    """Add to ``items`` what only ``previous`` has, as ``kept(item)``, each after the nearest item that was before it:
    a retired question or a deprecated option keeps its place (and a label its colour).
    """
    keys = [item[key] for item in items]
    for index, item in enumerate(previous):
        if item[key] in keys:
            continue
        before = [p[key] for p in previous[:index] if p[key] in keys]
        position = keys.index(before[-1]) + 1 if before else 0
        keys.insert(position, item[key])
        items.insert(position, kept(item))


def _without_hotkey(option):
    """A deprecated option as it is kept: its key is free for another one."""
    return dict(option, deprecated=True, hotkey=None)


def _retired(question):
    kept = dict(question, retired=True)
    for key in ("options", "labels"):
        if key in kept:
            kept[key] = [dict(option, hotkey=None) for option in kept[key]]
    return kept


def _different(previous, proposed, skip):
    """The keys, in the order of the canonical form, whose values differ."""
    keys = list(proposed) + [key for key in previous if key not in proposed]
    return [
        key
        for key in keys
        if key not in skip and previous.get(key) != proposed.get(key)
    ]


# ---- fields ----


def _fields(previous, proposed, changes):
    old = {field["name"]: field for field in previous}
    new = {field["name"]: field for field in proposed}
    for name in old:
        if name not in new:
            changes.add("field_removed", f"fields.{name}", refuse=_FIELD_SET)
    for name, field in new.items():
        if name not in old:
            changes.add("field_added", f"fields.{name}", refuse=_FIELD_SET)
            continue
        for key in _different(old[name], field, ("name",)):
            refuse = warn = ""
            if key in ("source", "type"):
                refuse = _FIELD_DATA
            elif key == "max_display_chars":
                warn = "This applies only to tasks created from now on."
            changes.add("field_changed", f"fields.{name}.{key}", refuse, warn)
    if _order_changed(previous, proposed, "name"):
        changes.add("fields_reordered", "fields")


# ---- questions ----


def _narrower(key, old, new):
    """For a bound: whether ``new`` shuts out something ``old`` let in (``None`` is no bound)."""
    if new is None:
        return False
    if old is None:
        return True
    return new > old if key.startswith("min") else new < old


def _judge(key, old, new):
    """``(refusal, warning)`` for one changed key of a question."""
    if key in ("target", "prefill_field", "suggestion_field", "suggestion_score_field"):
        return _IDENTITY, ""
    # the one setting that changes the type of the result item (``results._kind``)
    if key == "widget":
        return _RESULT_TYPE, ""
    if (
        (key in ("min", "max") and _narrower(key, old, new))
        or (key == "integer" and new)
        or (key == "multiple_labels_per_span" and not new)
    ):
        return _WIDEN, ""
    if key in ("title", "description", "scale_labels"):
        return "", _MEANING
    if key == "required" and new:
        return "", "Answers given before may not have it."
    if key == "publishable" and new:
        return "", "Answers given before will be published too."
    if key in ("min_selected", "max_selected", "max_spans", "max_chars"):
        if _narrower(key, old, new):
            return "", _STRICTER
    return "", ""


def _condition(previous, proposed, options_removed, changes):
    old, new = previous["visible_when"], proposed["visible_when"]
    if old == new:
        return
    refuse = ""
    if new is not None:
        if old is None or old["question"] != new["question"]:
            refuse = _CONDITION
        else:
            lost = set(old["any_of"]) - set(new["any_of"])
            if lost:
                gone = options_removed.get(old["question"], set())
                refuse = _CONDITION_OPTION if lost & gone else _CONDITION
    # allowed, it is wider
    warn = _NOW_REQUIRED if proposed["required"] else ""
    changes.add(
        "question_changed", f"questions.{proposed['name']}.visible_when", refuse, warn
    )


def _options(previous, proposed, key, changes, labels_in_use):
    """Compare the options (or span labels) of a question and put the removed ones back into ``proposed``."""
    name = proposed["name"]
    path = f"questions.{name}.{key}"
    fixed = _SUGGESTED if previous.get("suggestion_field") is not None else ""
    old = {option["code"]: option for option in previous[key]}
    new = {option["code"]: option for option in proposed[key]}
    for code, option in old.items():
        if code in new or option.get("deprecated"):
            continue
        refuse = fixed
        if key == "labels" and (labels_in_use is None or (name, code) in labels_in_use):
            refuse = _LABEL_IN_USE
        kind = "option_deprecated" if changes.annotated else "option_removed"
        changes.add(kind, f"{path}.{code}", refuse, _RESAVE_OPTION)
    taken = {
        option["label"].casefold() for code, option in old.items() if code not in new
    }
    for code, option in new.items():
        before = old.get(code)
        if before is None:
            changes.add("option_added", f"{path}.{code}", refuse=fixed)
        else:
            if before.get("deprecated"):
                changes.add("option_restored", f"{path}.{code}", refuse=_RESTORE_OPTION)
            for attribute in _different(before, option, ("code", "deprecated")):
                wording = attribute in ("label", "description")
                changes.add(
                    "option_changed",
                    f"{path}.{code}.{attribute}",
                    warn=_MEANING if wording else "",
                )
        if changes.annotated and option["label"].casefold() in taken:
            changes.add("option_label_taken", f"{path}.{code}.label", _LABEL_TAKEN)
    if _order_changed(_live(previous[key], "deprecated"), proposed[key], "code"):
        changes.add("options_reordered", path)
    _put_back(proposed[key], previous[key], "code", _without_hotkey)


def _codes_removed(previous, proposed):
    """Question name to the codes of the options (deprecated ones too) that the proposal does not have."""
    new = {question["name"]: question for question in proposed}
    removed = {}
    for question in previous:
        after = new.get(question["name"])
        if after is None or "options" not in question or "options" not in after:
            continue
        kept = {option["code"] for option in after["options"]}
        removed[question["name"]] = {
            option["code"] for option in question["options"]
        } - kept
    return removed


def _questions(previous, proposed, changes, labels_in_use):
    old = {question["name"]: question for question in previous}
    new = {question["name"]: question for question in proposed}
    # asked before the removed options are put back into ``proposed``
    options_removed = _codes_removed(previous, proposed)
    reordered = _order_changed(_live(previous, "retired"), proposed, "name")
    for name, question in old.items():
        if name not in new and not question.get("retired"):
            if changes.annotated:
                changes.add("question_retired", f"questions.{name}", warn=_RESAVE)
            else:
                changes.add("question_removed", f"questions.{name}")
    for name, question in new.items():
        before = old.get(name)
        path = f"questions.{name}"
        if before is None:
            warn = ""
            if question["required"]:
                warn = "It is required, and answers given before do not have it."
            changes.add("question_added", path, warn=warn)
            continue
        if before.get("retired"):
            changes.add("question_restored", path, refuse=_RESTORE_QUESTION)
        if before["type"] != question["type"]:
            changes.add("question_changed", f"{path}.type", refuse=_IDENTITY)
            continue
        skip = ("name", "retired", "options", "labels", "visible_when")
        suggested = before.get("suggestion_field") is not None
        for key in _different(before, question, skip):
            refuse, warn = _judge(key, before.get(key), question.get(key))
            if suggested and key in _READ_BY:
                refuse, warn = _SUGGESTED, ""
            changes.add("question_changed", f"{path}.{key}", refuse, warn)
        _condition(before, question, options_removed, changes)
        for key in ("options", "labels"):
            if key in question:
                _options(before, question, key, changes, labels_in_use)
    if reordered:
        changes.add("questions_reordered", "questions")
    _put_back(proposed, previous, "name", _retired)


# ---- where a problem of the merged document is in the owner's ----

_IN_QUESTION = re.compile(
    r"questions\[(\d+)\](?:\.(options|labels)(?:\[(\d+)\])?)?(.*)"
)
_COUNTS = "What has been removed is kept for old answers and counts towards this limit."
#: the problems about the size of the whole document
_SIZES = ("too_many", "too_large", "form_too_large")


def _in_the_draft(problem, merged, draft):
    """``problem`` of the ``merged`` document with its path in ``draft``, the document the owner sent."""
    message = problem.message
    if problem.code in _SIZES:
        message = f"{message} {_COUNTS}"
    match = _IN_QUESTION.fullmatch(problem.path)
    if match is None:
        return Problem(problem.path, problem.code, message)
    index, key, position, rest = match.groups()
    question = merged["questions"][int(index)]
    names = [q["name"] for q in draft["questions"]]
    name = question["name"]
    if name not in names:
        message = (
            f"The removed question {name}, which is kept for old answers: {message}"
        )
        return Problem("questions", problem.code, message)
    path = f"questions[{names.index(name)}]"
    if key:
        path += f".{key}"
        if position is not None:
            code = question[key][int(position)]["code"]
            codes = [o["code"] for o in draft["questions"][names.index(name)][key]]
            if code in codes:
                path += f"[{codes.index(code)}]"
            else:
                message = f"The removed option {code}, which is kept for old answers: {message}"
                rest = ""
    return Problem(path + rest, problem.code, message)


def _checked(merged, proposed):
    """The ``Schema`` of the merged document, or ``SchemaError`` with its paths in ``proposed``."""
    try:
        return parse_schema(merged, server_managed=True)
    except SchemaError as error:
        draft = canonical_dict(proposed)
        problems = [_in_the_draft(p, merged, draft) for p in error.problems]
        raise SchemaError(problems, error.total) from None


# ---- the two functions ----


def _compare(previous, proposed, has_annotations, labels_in_use):
    """``(changes, the schema document to store once there are annotations)``."""
    if not isinstance(previous, Schema) or not isinstance(proposed, Schema):
        raise TypeError("Evolution compares two parsed Schemas, not raw owner JSON")
    if any(q.retired for q in proposed.questions) or any(
        o.deprecated for q in proposed.questions for o in q.options + q.labels
    ):
        raise ValueError("A proposal may not hold the server's marks.")
    old, new = canonical_dict(previous), canonical_dict(proposed)
    changes = _Changes(bool(has_annotations))
    for key in ("title", "instructions"):
        if old[key] != new[key]:
            changes.add(f"{key}_changed", key)
    _fields(old["fields"], new["fields"], changes)
    _questions(old["questions"], new["questions"], changes, labels_in_use)
    return tuple(changes.found), new


def diff(previous, proposed, has_annotations, labels_in_use=None):
    """The ``Change``s from ``previous`` to ``proposed``, in the order title, fields, questions.

    ``SchemaError`` when every change is allowed and the schema to store still breaks a limit.
    """
    changes, merged = _compare(previous, proposed, has_annotations, labels_in_use)
    if has_annotations and all(change.allowed for change in changes):
        _checked(merged, proposed)
    return changes


def apply(previous, proposed, has_annotations, labels_in_use=None):
    """The ``Schema`` to store as the next version: ``proposed``, plus, once there are annotations, what it left out
    as retired or deprecated. ``EvolutionRefused`` or ``SchemaError`` otherwise."""
    changes, merged = _compare(previous, proposed, has_annotations, labels_in_use)
    refused = [change for change in changes if not change.allowed]
    if refused:
        raise EvolutionRefused(refused)
    if not has_annotations:
        return proposed
    return _checked(merged, proposed)
