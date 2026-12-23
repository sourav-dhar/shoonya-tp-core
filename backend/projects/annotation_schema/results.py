"""The check of one annotation result against its form (design spec B.7, card P3-1a).

``check_result(schema, result, field_texts, submitting)`` takes the list Label Studio posts, and returns the list to
store: only the answers the form asks for, only the keys a form answer has, without the answers of hidden questions
(Label Studio 1.4.0 keeps them). It raises ``ResultRefused`` with ``<question title>: <reason>`` otherwise; a message
never holds anything the client sent. The input is not changed.

``submitting`` adds what a draft or an auto-save may still lack: required questions and the minimum and maximum
number of choices. ``is_submission`` says which requests hand work in.

``field_texts`` is the task data of the record (``task_data.task_data_for``): ``f_<name>`` to the displayed value.

What Label Studio 1.4.0 sends, seen in the real build, and handled here:

* a cleared choice, star rating or text box sends nothing; an emptied number box sends 0, which is no answer
  when the range does not hold 0;
* the pre-filled text box is in a submitted result even when nobody touched it, and an update after a reload appends
  the pre-fill once more: ``["the answer", "the pre-fill"]``;
* span offsets are code points of the shown text, a CRLF counting as two;
* the text of a new span has its whitespace collapsed and a literal backslash-n for a line break; after a reload it
  has no line break. In a field with word granularity it is the selection as it was before being widened to whole
  words. So whitespace is not compared, a word field needs the sent text somewhere in the span, and what is stored
  is the slice of the shown text;
* rows the screens stored before card P3-2 hold a list as the text of a span: the first character (their update kept
  ``value.text[0]``), or the whole text. It is taken when the shown text at the offsets starts with it, and what is
  stored is the slice again;
* a stored span whose label the form no longer has comes back without ``labels`` and is dropped, which is why
  ``evolution`` keeps a label that marks use in the form.

One thing it sends is wrong and is refused, not repaired: for a span that follows emoji or other characters outside
the Basic Multilingual Plane (Chakma among them) **on an earlier line, or before an earlier mark**, the offsets count
those characters twice. The screen has to send code points (``findGlobalOffset`` in the vendored bundle).

Pure Python, no Django.
"""

import math
import re
from decimal import Decimal

from .generator import has_nothing_to_show
from .spec import NUMBER_ABS_MAX, NUMBER_DECIMALS, Schema

#: the most items one result may have (design spec B.7), unless the form's own limits allow more
MAX_ITEMS = 500
#: how much longer than its pre-fill the answer of a pre-filled box may be, where that is more than ``max_chars``
PREFILL_MARGIN = 500

# the three rewrites of ``RichText/model.js`` ``setRemoteValue``. "." of JavaScript stops at every line terminator and
# its "\b" is ASCII; none of the three crosses a line
_TERMINATORS = re.compile("([\n\r\u2028\u2029])")
_HEAD = re.compile(r"(<head.*?>)(.*?)(</head>)")
_SCRIPT = re.compile(r"<script\b.*?</script>", re.ASCII)
_IFRAME = re.compile(r"<iframe\b.*?(?:/>|</iframe>)", re.ASCII)
_STUB = "<ls-stub></ls-stub>"

_LINE_BREAK = re.compile("[\r\n]")
#: what Postgres JSON and UTF-8 cannot hold
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")
_ID = re.compile(r"[!-~]{1,128}")
_ORIGINS = ("manual", "prediction", "prediction-changed")

#: the statuses of handed-in work: of an annotator, of a reviewer and of a super checker. Sending work back
#: (``to_be_revised``, ``rejected``) hands in nothing
SUBMITTED_STATUSES = (
    "labeled",
    "accepted",
    "accepted_with_minor_changes",
    "accepted_with_major_changes",
    "validated",
    "validated_with_changes",
)
_STATUS_KEYS = ("annotation_status", "review_status", "supercheck_status")


def is_submission(request_data, partial):
    """Whether a request hands work in, so that the answers have to be complete. Only an update (``partial``) can be
    an auto-save: a create that says ``auto_save`` stores its status all the same."""
    if partial and "auto_save" in request_data:
        return False
    # "in" of a tuple compares, so that a list or object sent as a status is no error
    return any(request_data.get(key) in SUBMITTED_STATUSES for key in _STATUS_KEYS)


class ResultRefused(ValueError):
    """The result is not acceptable. ``message`` is ``<question title>: <reason>`` (the reason alone when no
    question is concerned), ``code`` names the rule and ``question`` the schema name, or None.
    """

    def __init__(self, code, reason, question=None):
        self.code = code
        self.question = None if question is None else question.name
        self.message = reason if question is None else f"{question.title}: {reason}"
        super().__init__(self.message)


# ---- the text as shown ----


def _rewrite(pattern, replacement, closers, text):
    """``pattern.sub`` line by line, never looking past a line's last closing tag: no match can end there, and a long
    line of opening tags would otherwise take quadratic time."""
    parts = _TERMINATORS.split(text)
    for index in range(0, len(parts), 2):
        line = parts[index]
        ends = [line.rfind(c) + len(c) for c in closers if c in line]
        if ends:
            cut = max(ends)
            parts[index] = pattern.sub(replacement, line[:cut]) + line[cut:]
    return "".join(parts)


def _stub_head_scripts(text):
    """The first ``<head ...> ... </head>`` on one line has its scripts turned into comments. Only the first opening
    tag of a line is tried: where it fails, every later one does."""
    parts = _TERMINATORS.split(text)
    for index in range(0, len(parts), 2):
        line = parts[index]
        start, last = line.find("<head"), line.rfind("</head>")
        if start < 0 or last < 0:
            continue
        match = _HEAD.match(line[: last + len("</head>")], start)
        if match:
            body = _rewrite(
                _SCRIPT, "<!--ls-stub></ls-stub-->", ["</script>"], match.group(2)
            )
            head = match.group(1) + body + match.group(3)
            parts[index] = line[:start] + head + line[match.end() :]
            break
    return "".join(parts)


def text_as_shown(display_text):
    """What Label Studio shows, and counts span offsets in, for the text of a ``Text`` tag: ``display_text`` is
    ``task_data.display_value`` of the stored value. Not for a pre-filled text box, which gets the value unchanged.
    """
    text = _stub_head_scripts(display_text)
    text = _rewrite(_SCRIPT, _STUB, ["</script>"], text)
    return _rewrite(_IFRAME, _STUB, ["/>", "</iframe>"], text)


def _lf(text):
    return text.replace("\r\n", "\n")


def same_as_prefill(text, prefill):
    """Whether a text answer is the untouched pre-fill (``field_texts`` of the ``prefill_field``). A text box turns
    CRLF into LF once it is edited, so the kind of line break does not count; everything else does.
    """
    return _lf(text) == _lf(prefill)


# ---- which questions are shown ----


def _chosen_codes(result):
    """``q_<name>`` to the set of codes chosen for it, ignoring anything that is not shaped like a choice answer."""
    chosen = {}
    for item in result if isinstance(result, list) else ():
        if not isinstance(item, dict) or item.get("type") != "choices":
            continue
        name, value = item.get("from_name"), item.get("value")
        if not isinstance(name, str) or not isinstance(value, dict):
            continue
        codes = value.get("choices")
        if isinstance(codes, list):
            chosen.setdefault(name, set()).update(c for c in codes if type(c) is str)
    return chosen


def _condition_holds(question, chosen):
    condition = question.visible_when
    if condition is None:
        return True
    return not chosen.get("q_" + condition.question, set()).isdisjoint(condition.any_of)


def visible_questions(schema, result):
    """The questions the form shows for the answers in ``result``, in schema order: not retired, with something to
    choose from, and with its condition met by a question that is itself shown."""
    if not isinstance(schema, Schema):
        raise TypeError("visible_questions takes a parsed Schema")
    chosen = _chosen_codes(result)
    shown, names = [], set()
    for question in schema.questions:
        if question.retired or has_nothing_to_show(question):
            continue
        condition = question.visible_when
        if condition is not None and condition.question not in names:
            continue
        if _condition_holds(question, chosen):
            shown.append(question)
            names.add(question.name)
    return tuple(shown)


# ---- the value of one item: the value to store, or None when it says nothing ----


def _strings(value, question):
    if type(value) is not list or not all(type(entry) is str for entry in value):
        raise ResultRefused("bad_value", "The answer has the wrong shape.", question)
    return value


def _known_codes(codes, known, question):
    if not known.issuperset(codes):
        raise ResultRefused(
            "unknown_code", "The answer is not one of the options.", question
        )
    if len(set(codes)) != len(codes):
        raise ResultRefused("repeated_code", "An option is chosen twice.", question)


def _choice_value(question, value, _):
    codes = _strings(value.get("choices"), question)
    if not codes:
        return None
    if question.type != "multi_choice" and len(codes) > 1:
        raise ResultRefused("too_many_choices", "Choose only one.", question)
    if question.type == "rating":
        known = {str(level) for level in range(question.min, question.max + 1)}
    else:
        # deprecated options too: an older answer keeps its code
        known = {option.code for option in question.options}
    _known_codes(codes, known, question)
    return {"choices": list(codes)}


def _out_of_range(question):
    return ResultRefused(
        "out_of_range",
        (
            f"The number must be from {question.min} to {question.max}."
            if question.min is not None and question.max is not None
            else "The number is outside the allowed range."
        ),
        question,
    )


def _stars_value(question, value, _):
    rating = value.get("rating")
    if type(rating) is float and rating.is_integer():
        rating = int(rating)
    if type(rating) is not int:
        raise ResultRefused("bad_value", "The answer has the wrong shape.", question)
    if rating == 0:
        return None
    if not question.min <= rating <= question.max:
        raise _out_of_range(question)
    return {"rating": rating}


def _number_value(question, value, _):
    number = value.get("number")
    if type(number) is not int and not (
        type(number) is float and math.isfinite(number)
    ):
        raise ResultRefused("bad_value", "This must be a number.", question)
    outside_zero = (question.min is not None and question.min > 0) or (
        question.max is not None and question.max < 0
    )
    if number == 0 and outside_zero:
        return None
    if (
        abs(number) > NUMBER_ABS_MAX
        or (question.min is not None and number < question.min)
        or (question.max is not None and number > question.max)
    ):
        raise _out_of_range(question)
    if type(number) is float:
        if Decimal(repr(number)).as_tuple().exponent < -NUMBER_DECIMALS:
            raise ResultRefused(
                "too_precise",
                f"Use at most {NUMBER_DECIMALS} decimal places.",
                question,
            )
        if question.integer:
            if not number.is_integer():
                raise ResultRefused(
                    "not_integer", "This must be a whole number.", question
                )
            number = int(number)
    return {"number": number}


def _text_value(question, value, shown):
    lines = value.get("text")
    lines = [lines] if type(lines) is str else list(_strings(lines, question))
    prefill = None
    if question.prefill_field is not None:
        prefill = shown.raw(question.prefill_field)
        # the pre-fill Label Studio appends to a stored answer on update
        while len(lines) > 1 and same_as_prefill(lines[-1], prefill):
            lines.pop()
    text = "\n".join(lines)
    if not text.strip():
        return None
    if _UNSTORABLE.search(text):
        raise ResultRefused(
            "unstorable", "The text holds a character that cannot be saved.", question
        )
    limit = question.max_chars
    if prefill is not None:
        # a long record must stay correctable
        limit = max(limit, len(_lf(prefill)) + PREFILL_MARGIN)
    if len(_lf(text)) > limit:
        raise ResultRefused(
            "too_long", f"The text is longer than {limit} characters.", question
        )
    return {"text": lines}


def _squash(text):
    return "".join(text.split())


def _spellings(sent, piece):
    """``(sent, slice)`` pairs to compare, without whitespace, each built only when the one before did not do."""
    squashed = _squash(piece)
    yield _squash(sent), squashed
    # the literal backslash-n of a new mark over several lines
    yield _squash(sent.replace("\\n", "")), squashed
    # the same, in a text that holds a backslash-n of its own
    yield _squash(sent), _squash(_LINE_BREAK.sub(r"\\n", piece))


def _is_text_of(sent, piece, widened):
    """Whether ``sent`` is what Label Studio sends for a mark on ``piece``. ``widened``: a word field, where the
    mark was widened after the text was read."""
    if sent == piece:
        return True
    if widened:
        return any(part and part in whole for part, whole in _spellings(sent, piece))
    return any(part == whole for part, whole in _spellings(sent, piece))


def _is_old_screen_text(sent):
    """Whether ``sent`` has the shape the screens before card P3-2 stored for the text of a span."""
    return type(sent) is list and len(sent) == 1 and type(sent[0]) is str


def matches_mark(sent, piece, widened):
    """Whether the ``text`` of a span, sent or stored, belongs to ``piece``, the shown text at its offsets."""
    if type(sent) is str:
        return _is_text_of(sent, piece, widened)
    if not _is_old_screen_text(sent):
        return False
    # what is left of it is the start of the text; in a word field, of a selection inside the widened mark
    return any(
        whole.startswith(part) or (widened and part in whole)
        for part, whole in _spellings(sent[0], piece)
    )


def _span_value(question, value, shown):
    if value.get("labels") is None:
        # the mark of a removed label: refusing it would block every later save
        return None
    labels = _strings(value["labels"], question)
    if not labels:
        return None
    _known_codes(labels, {label.code for label in question.labels}, question)
    if len(labels) > 1 and not question.multiple_labels_per_span:
        raise ResultRefused("too_many_labels", "A mark takes one label.", question)
    document = shown.text(question.target)
    start, end = value.get("start"), value.get("end")
    if (
        type(start) is not int
        or type(end) is not int
        or not 0 <= start < end <= len(document)
    ):
        raise ResultRefused("span_outside", "A mark is outside the text.", question)
    sent = value.get("text")
    if type(sent) is not str and not _is_old_screen_text(sent):
        raise ResultRefused("bad_value", "The answer has the wrong shape.", question)
    piece = document[start:end]
    if not matches_mark(sent, piece, question.target in shown.word_fields):
        raise ResultRefused(
            "span_mismatch",
            "A mark does not match the text. Remove it and mark the words again.",
            question,
        )
    return {"start": start, "end": end, "text": piece, "labels": list(labels)}


class _Shown:
    """The fields of one record, each rewritten at most once."""

    def __init__(self, fields, field_texts):
        self.field_texts = field_texts
        self.word_fields = {f.name for f in fields if f.span_granularity == "word"}
        self.cache = {}

    def raw(self, field):
        return self.field_texts.get("f_" + field) or ""

    def text(self, field):
        if field not in self.cache:
            self.cache[field] = text_as_shown(self.raw(field))
        return self.cache[field]


def _kind(question):
    """The result type and the value check of a question (design spec B.4)."""
    if question.type == "number":
        return "number", _number_value
    if question.type == "text":
        return "textarea", _text_value
    if question.type == "span_labels":
        return "labels", _span_value
    if question.type == "rating" and question.widget == "stars":
        return "rating", _stars_value
    return "choices", _choice_value


def _stored(item, value):
    """The item with the keys a form answer has and nothing else."""
    stored = {key: item[key] for key in ("from_name", "to_name", "type")}
    stored["value"] = value
    ident = item.get("id")
    if type(ident) is str and _ID.fullmatch(ident):
        stored["id"] = ident
    if item.get("origin") in _ORIGINS:
        stored["origin"] = item["origin"]
    return stored


# ---- the whole result ----


def _questions_of(schema, result):
    """``(question, item)`` for every item, refusing what is not an answer to a question of this form."""
    if type(result) is not list:
        raise ResultRefused("not_a_list", "The answer must be a list.")
    # one answer a question, and every mark a span question allows
    allowed = len(schema.questions) + sum(q.max_spans or 0 for q in schema.questions)
    if len(result) > max(MAX_ITEMS, allowed):
        raise ResultRefused("too_many_items", "The answer has too many parts.")
    questions = {"q_" + question.name: question for question in schema.questions}
    pairs = []
    for item in result:
        if not isinstance(item, dict):
            raise ResultRefused("bad_item", "The answer has a part that is not valid.")
        if item.get("type") == "relation":
            raise ResultRefused(
                "relation",
                "This form has no relations between marks. Delete them and save again.",
            )
        name = item.get("from_name")
        question = questions.get(name) if isinstance(name, str) else None
        if question is None:
            raise ResultRefused(
                "unknown_question",
                "The answer has a part that this form does not ask for.",
            )
        pairs.append((question, item))
    return pairs


def _current(question, codes):
    """How many of ``codes`` the form still offers. A largest number counts these only: a row keeps the deprecated
    ones it was given (``carry``), and the screen shows neither them nor how many they are.
    """
    gone = {o.code for o in question.options + question.labels if o.deprecated}
    return len(set(codes) - gone)


def check_result(schema, result, field_texts, submitting):
    """The result to store, or ``ResultRefused``. See the module docstring."""
    if not isinstance(schema, Schema):
        raise TypeError("check_result takes a parsed Schema, not raw owner JSON")
    pairs = _questions_of(schema, result)
    chosen = _chosen_codes(result)
    shown = _Shown(schema.fields, field_texts)
    cleaned = []
    answered = {}  # question name to the number of codes, or of marks
    for question, item in pairs:
        # a hidden answer is dropped before it is judged (hidden hotkeys fire, hidden pre-fills stay)
        if not _condition_holds(question, chosen):
            continue
        kind, check = _kind(question)
        if item.get("to_name") != "f_" + question.target:
            raise ResultRefused(
                "wrong_target", "The answer is for another field.", question
            )
        if item.get("type") != kind or not isinstance(item.get("value"), dict):
            code = "wrong_type" if item.get("type") != kind else "bad_value"
            raise ResultRefused(code, "The answer has the wrong shape.", question)
        value = check(question, item["value"], shown)
        if value is None:
            continue
        if question.type == "span_labels":
            answered[question.name] = answered.get(question.name, 0) + bool(
                _current(question, value["labels"])
            )
            if answered[question.name] > question.max_spans:
                raise ResultRefused(
                    "too_many_spans",
                    f"Mark at most {question.max_spans} places.",
                    question,
                )
        elif question.name in answered:
            raise ResultRefused(
                "answered_twice", "There are two answers to this question.", question
            )
        else:
            answered[question.name] = len(value.get("choices", ())) or 1
        cleaned.append(_stored(item, value))
    if submitting:
        _check_complete(
            visible_questions(schema, cleaned), answered, _chosen_codes(cleaned)
        )
    return cleaned


def _check_complete(questions, answered, chosen):
    for question in questions:
        count = answered.get(question.name)
        if count is None:
            if question.required:
                raise ResultRefused(
                    "required", "Please answer this question.", question
                )
        elif question.type == "multi_choice":
            if count < question.min_selected:
                raise ResultRefused(
                    "too_few", f"Choose at least {question.min_selected}.", question
                )
            if question.max_selected is not None and (
                _current(question, chosen["q_" + question.name]) > question.max_selected
            ):
                raise ResultRefused(
                    "too_many_choices",
                    f"Choose at most {question.max_selected}.",
                    question,
                )
