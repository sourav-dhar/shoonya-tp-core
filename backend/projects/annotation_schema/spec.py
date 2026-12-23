"""The annotation schema document, format 1 (design spec B.2).

``parse_schema(data)`` turns what an owner sent (already decoded JSON) into frozen dataclasses, or raises
``SchemaError`` listing every problem with its JSON path. It never raises anything else, never recurses into the
input (a deeply nested value is refused where it stands, not walked), and never puts an owner's text into a message.

``canonical_dict`` / ``canonical_json`` / ``schema_sha256`` give the stored form: defaults filled in, a fixed key
order, text in NFC, so the same schema always has the same hash.

Pure Python 3.7. No Django.
"""

import json
import math
import re
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from typing import Optional, Tuple

from .errors import ProblemCollector
from . import size
from .strings import check_owner_string

FORMAT = 1

# ---- limits (design spec B.2, B.13) ----
MAX_FIELDS = 20
MAX_QUESTIONS = 25
MAX_CHOICE_OPTIONS = 50
MAX_SPAN_LABELS = 30
MAX_OPTIONS_TOTAL = 300
MAX_ANY_OF = 10
MAX_CANONICAL_BYTES = 64 * 1024
#: no legal object has more keys than this; a bigger one is refused without being read key by key
MAX_KEYS_PER_OBJECT = 64
MAX_SCALE_LABELS = 11

TITLE_MAX = 120
INSTRUCTIONS_MAX = 4000
FIELD_DESCRIPTION_MAX = 500
QUESTION_TITLE_MAX = 200
QUESTION_DESCRIPTION_MAX = 500
OPTION_LABEL_MAX = 100
OPTION_DESCRIPTION_MAX = 300
SCALE_LABEL_MAX = 100
PLACEHOLDER_MAX = 100

NAME_MAX = 40
SOURCE_MAX = 64
MAX_DISPLAY_CHARS_MAX = 100000
#: what the fields of one schema may show in all (their ``max_display_chars`` added up): it bounds the size of a
#: task, and 20 fields with the default length fit. Asked of an owner's schema, not of a stored one.
MAX_DISPLAY_CHARS_TOTAL = 400000
DEFAULT_MAX_DISPLAY_CHARS = 20000
TEXT_ROWS_MAX = 20
DEFAULT_TEXT_ROWS = 3
TEXT_MAX_CHARS_MAX = 20000
DEFAULT_TEXT_MAX_CHARS = 2000
SPANS_MAX = 500
DEFAULT_MAX_SPANS = 100
NUMBER_ABS_MAX = 1e9
NUMBER_DECIMALS = 3

# ---- vocabularies ----
FIELD_TYPES = ("text", "long_text", "metadata")
TEXT_FIELD_TYPES = ("text", "long_text")
RESERVED_FIELD_TYPES = ("image_url", "audio_url")
QUESTION_TYPES = (
    "single_choice",
    "multi_choice",
    "rating",
    "number",
    "text",
    "span_labels",
)
CHOICE_TYPES = ("single_choice", "multi_choice")
SPAN_GRANULARITIES = ("symbol", "word")
LAYOUTS = ("radio", "inline", "dropdown")
WIDGETS = ("scale", "stars")
#: names of the colours an owner may pick; the generator (P1-2) maps each to a fixed accessible hex value
PALETTE = ("green", "red", "amber", "blue", "purple", "teal", "grey")
#: single unmodified keys; ``u`` is Label Studio's "unselect region" key and is never offered
HOTKEYS = frozenset("abcdefghijklmnopqrstvwxyz0123456789")
RESERVED_HOTKEY = "u"

_NAME = re.compile(r"[a-z][a-z0-9_]{0,%d}" % (NAME_MAX - 1))
_SOURCE = re.compile(r"[a-z][a-z0-9_]{0,%d}" % (SOURCE_MAX - 1))
_LEVEL = re.compile(r"0|[1-9][0-9]{0,2}")
_SAFE_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,39}")

_COMMON_QUESTION_KEYS = (
    "name",
    "title",
    "description",
    "type",
    "required",
    "target",
    "visible_when",
    "publishable",
)
#: the fields a suggested answer and its score are read from (card P8-1, ``suggestions``)
_SUGGESTION_KEYS = ("suggestion_field", "suggestion_score_field")
_TYPE_KEYS = {
    "single_choice": ("options", "layout") + _SUGGESTION_KEYS,
    "multi_choice": ("options", "min_selected", "max_selected") + _SUGGESTION_KEYS,
    "rating": ("min", "max", "widget", "scale_labels") + _SUGGESTION_KEYS,
    "number": ("min", "max", "step", "integer"),
    "text": ("rows", "max_chars", "prefill_field", "placeholder"),
    "span_labels": ("labels", "multiple_labels_per_span", "max_spans"),
}
_ALL_TYPE_KEYS = frozenset(key for keys in _TYPE_KEYS.values() for key in keys)
_TOP_KEYS = ("format", "title", "instructions", "fields", "questions")
_FIELD_KEYS = (
    "name",
    "title",
    "type",
    "source",
    "primary",
    "max_display_chars",
    "description",
)
_OPTION_KEYS = ("code", "label", "description", "hotkey", "colour")
_CONDITION_KEYS = ("question", "any_of")
#: set by the server when a schema evolves (spec B.5); an owner may not send them
_SERVER_QUESTION_KEYS = ("retired",)
_SERVER_OPTION_KEYS = ("deprecated",)


# ---- the immutable objects ----


@dataclass(frozen=True)
class Option:
    code: str
    label: str
    description: str = ""
    hotkey: Optional[str] = None
    colour: Optional[str] = None
    deprecated: bool = False


@dataclass(frozen=True)
class Condition:
    question: str
    any_of: Tuple[str, ...]


@dataclass(frozen=True)
class Field:
    name: str
    title: str
    type: str
    source: str
    primary: bool
    max_display_chars: int
    span_granularity: Optional[str]  # None for metadata fields
    description: str


@dataclass(frozen=True)
class Question:
    name: str
    title: str
    description: str
    type: str
    required: bool
    target: str
    visible_when: Optional[Condition]
    publishable: bool
    retired: bool = False
    # single_choice, multi_choice
    options: Tuple[Option, ...] = ()
    layout: Optional[str] = None
    min_selected: Optional[int] = None
    max_selected: Optional[int] = None
    # rating, number (``min`` and ``max`` belong to both)
    min: Optional[float] = None
    max: Optional[float] = None
    widget: Optional[str] = None
    scale_labels: Tuple[Tuple[int, str], ...] = ()
    step: Optional[float] = None
    integer: Optional[bool] = None
    # text
    rows: Optional[int] = None
    max_chars: Optional[int] = None
    prefill_field: Optional[str] = None
    placeholder: Optional[str] = None
    # span_labels
    labels: Tuple[Option, ...] = ()
    multiple_labels_per_span: Optional[bool] = None
    max_spans: Optional[int] = None
    # single_choice, multi_choice, rating: names of fields
    suggestion_field: Optional[str] = None
    suggestion_score_field: Optional[str] = None


@dataclass(frozen=True)
class Schema:
    format: int
    title: str
    instructions: str
    fields: Tuple[Field, ...]
    questions: Tuple[Question, ...]


# ---- parsing ----


def _join(path, key):
    return f"{path}.{key}" if path else key


def _safe_key(key):
    """A key as it may appear in a path: never the owner's raw text."""
    if type(key) is str and _SAFE_KEY.fullmatch(key):
        return key
    text = key if type(key) is str else "?"
    return "".join(
        c if c.isascii() and (c.isalnum() or c in "_-") else "?" for c in text[:40]
    )


def _key_path(path, key):
    if type(key) is str and _SAFE_KEY.fullmatch(key):
        return _join(path, key)
    return f'{path}["{_safe_key(key)}"]'


class _Parser:
    def __init__(self, server_managed):
        self.problems = ProblemCollector()
        self.server_managed = server_managed
        self.hotkeys = set()
        self.option_total = 0
        self.fields_known = False  # every field parsed with a valid name and type, so references can be checked
        self.primary_name = None
        self.field_types = {}
        self.has_condition = (
            {}
        )  # question index -> whether it has a visible_when (depth 1 rule)

    # -- reporting --
    def add(self, path, code, message):
        self.problems.add(path, code, message)

    # -- primitives: each returns the value, or None after recording a problem --
    def object(self, value, path, what):
        if type(value) is not dict:
            self.add(path, "wrong_type", f"{what} must be an object.")
            return None
        if len(value) > MAX_KEYS_PER_OBJECT:
            self.add(path, "too_many", f"{what} has too many keys.")
            return None
        return value

    def check_keys(
        self, node, path, allowed, other_type_keys=(), type_name=None, server_keys=()
    ):
        for key in node:
            if type(key) is str and key in allowed:
                continue
            where = _key_path(path, key)
            if type(key) is str and key in server_keys:
                self.add(
                    where,
                    "server_managed",
                    "This key is set by the server and cannot be sent.",
                )
            elif type(key) is str and key in other_type_keys:
                self.add(
                    where,
                    "wrong_type_key",
                    f"This key does not apply to {type_name} questions.",
                )
            else:
                self.add(
                    where, "unknown_key", "This key is not part of the schema format."
                )

    def string(
        self,
        node,
        key,
        path,
        max_len,
        required=False,
        default="",
        multiline=False,
        min_len=None,
    ):
        where = _join(path, key)
        if key not in node:
            if required:
                self.add(where, "missing", "This is required.")
                return None
            return default
        if min_len is None:
            min_len = 1 if required else 0
        return check_owner_string(
            node[key],
            where,
            max_len,
            allow_newlines=multiline,
            min_len=min_len,
            problems=self.problems,
        )

    def name(self, node, key, path, pattern, limit, required=True, default=None):
        where = _join(path, key)
        if key not in node:
            if required:
                self.add(where, "missing", "This is required.")
            return default
        value = node[key]
        if type(value) is not str:
            self.add(where, "wrong_type", "This must be text.")
            return None
        if not pattern.fullmatch(value):
            self.add(
                where,
                "pattern",
                f"Use 1 to {limit} lower-case letters, digits or underscores, starting with a letter.",
            )
            return None
        return value

    def boolean(self, node, key, path, default):
        if key not in node:
            return default
        if type(node[key]) is not bool:
            self.add(_join(path, key), "wrong_type", "This must be true or false.")
            return default
        return node[key]

    def integer(self, node, key, path, low, high, default):
        if key not in node:
            return default
        value = node[key]
        if type(value) is not int:
            self.add(_join(path, key), "wrong_type", "This must be a whole number.")
            return default
        if not low <= value <= high:
            self.add(
                _join(path, key),
                "out_of_range",
                f"This must be between {low} and {high}.",
            )
            return default
        return value

    def enum(self, node, key, path, allowed, default=None, required=False):
        where = _join(path, key)
        if key not in node:
            if required:
                self.add(where, "missing", "This is required.")
            return default
        value = node[key]
        if type(value) is not str:
            self.add(where, "wrong_type", "This must be text.")
            return default
        if value not in allowed:
            self.add(
                where, "not_allowed", "This must be one of: " + ", ".join(allowed) + "."
            )
            return default
        return value

    def number(self, node, key, path):
        """None for absent or null; else an int or float, normalised (an integral float becomes an int)."""
        if node.get(key) is None:
            return None
        where = _join(path, key)
        value = node[key]
        if type(value) not in (int, float):
            self.add(where, "wrong_type", "This must be a number.")
            return None
        if type(value) is float and not math.isfinite(value):
            self.add(where, "not_finite", "This must be a finite number.")
            return None
        if abs(value) > NUMBER_ABS_MAX:
            self.add(
                where,
                "out_of_range",
                "This must be between -1000000000 and 1000000000.",
            )
            return None
        if type(value) is float:
            if Decimal(str(value)).as_tuple().exponent < -NUMBER_DECIMALS:
                self.add(
                    where,
                    "too_precise",
                    f"Use at most {NUMBER_DECIMALS} decimal places.",
                )
                return None
            if value == int(value):
                return int(value)
        return value

    def array(self, node, key, path, low, high):
        """The list under ``key`` when it is a list of an acceptable size, else None."""
        where = _join(path, key)
        if key not in node:
            self.add(where, "missing", "This is required.")
            return None
        value = node[key]
        if type(value) is not list:
            self.add(where, "wrong_type", "This must be a list.")
            return None
        if len(value) > high:
            self.add(where, "too_many", f"At most {high} items are allowed.")
            return None
        if len(value) < low:
            self.add(
                where,
                "too_few",
                f"At least {low} {'item is' if low == 1 else 'items are'} needed.",
            )
            return None
        return value

    # -- the document --
    def parse(self, data):
        top = self.object(data, "", "The schema")
        if top is None:
            return None
        self.check_keys(top, "", _TOP_KEYS)
        if "format" not in top:
            self.add("format", "missing", "This is required.")
        elif type(top["format"]) is not int:
            self.add("format", "wrong_type", "This must be the number 1.")
        elif top["format"] != FORMAT:
            self.add("format", "not_allowed", "Only format 1 is supported.")
        title = self.string(top, "title", "", TITLE_MAX, required=True)
        instructions = self.string(
            top, "instructions", "", INSTRUCTIONS_MAX, multiline=True
        )
        fields = self.parse_fields(top)
        questions = self.parse_questions(top, fields)
        if self.option_total > MAX_OPTIONS_TOTAL:
            self.add(
                "questions",
                "too_many",
                f"At most {MAX_OPTIONS_TOTAL} options are allowed in all questions.",
            )
        if self.problems.total:
            return None
        schema = Schema(FORMAT, title, instructions, fields, questions)
        if len(canonical_json(schema).encode("utf-8")) > MAX_CANONICAL_BYTES:
            self.add(
                "",
                "too_large",
                "The schema is too large: at most 64 KiB once written out in full.",
            )
            return None
        if size.estimated_xml_length(schema) > size.MAX_XML_CHARS:
            self.add(
                "",
                "form_too_large",
                "The form built from this schema would be too large: use shorter texts, "
                "fewer options or fewer questions.",
            )
            return None
        return schema

    # -- fields --
    def parse_fields(self, top):
        raw = self.array(top, "fields", "", 1, MAX_FIELDS)
        if raw is None:
            return ()
        drafts = []
        seen = set()
        for index, node in enumerate(raw):
            draft = self.parse_field(node, f"fields[{index}]", seen)
            drafts.append(draft)
        typed = all(d is not None and d["type"] is not None for d in drafts)
        self.fields_known = typed and all(d["name"] is not None for d in drafts)
        # the primary field: exactly one text field; the first text field when none is marked
        marked = [i for i, d in enumerate(drafts) if d is not None and d["primary"]]
        for i in marked:
            if drafts[i]["type"] == "metadata":
                self.add(
                    f"fields[{i}].primary",
                    "primary_not_text",
                    "The primary field must be a text field.",
                )
        text_fields = [
            i
            for i, d in enumerate(drafts)
            if d is not None and d["type"] in TEXT_FIELD_TYPES
        ]
        valid_marked = [i for i in marked if drafts[i]["type"] in TEXT_FIELD_TYPES]
        for i in valid_marked[1:]:
            self.add(
                f"fields[{i}].primary",
                "multiple_primary",
                "Only one field can be the primary field.",
            )
        if not text_fields:
            if typed:
                self.add(
                    "fields",
                    "no_text_field",
                    "At least one field must be a text or long text field.",
                )
            primary_index = None
        else:
            primary_index = valid_marked[0] if valid_marked else text_fields[0]
        shown = sum(d["max_display_chars"] or 0 for d in drafts if d is not None)
        if shown > MAX_DISPLAY_CHARS_TOTAL and not self.server_managed:
            self.add(
                "fields",
                "display_total_too_large",
                "The fields may show at most %d characters in all (max_display_chars added up)."
                % MAX_DISPLAY_CHARS_TOTAL,
            )
        result = []
        for index, draft in enumerate(drafts):
            if draft is None:
                continue
            draft["primary"] = index == primary_index
            if draft["primary"]:
                self.primary_name = draft["name"]
            if draft["name"] is not None:
                self.field_types[draft["name"]] = draft["type"]
            result.append(draft)
        return tuple(
            Field(
                d["name"],
                d["title"],
                d["type"],
                d["source"],
                d["primary"],
                d["max_display_chars"],
                d["span_granularity"],
                d["description"],
            )
            for d in result
        )

    def parse_field(self, node, path, seen):
        node = self.object(node, path, "Each field")
        if node is None:
            return None
        ftype = self.enum_field_type(node, path)
        allowed = _FIELD_KEYS + (("span_granularity",) if ftype != "metadata" else ())
        for key in node:
            if type(key) is str and key in allowed:
                continue
            where = _key_path(path, key)
            if key == "span_granularity":
                self.add(
                    where,
                    "wrong_type_key",
                    "Only text fields can have a span granularity.",
                )
            else:
                self.add(
                    where, "unknown_key", "This key is not part of the schema format."
                )
        name = self.name(node, "name", path, _NAME, NAME_MAX)
        if name is not None:
            if name in seen:
                self.add(
                    _join(path, "name"),
                    "duplicate",
                    "Another field already has this name.",
                )
            seen.add(name)
        title = self.string(node, "title", path, TITLE_MAX, required=True)
        source = self.name(
            node, "source", path, _SOURCE, SOURCE_MAX, required=False, default=name
        )
        primary = self.boolean(node, "primary", path, False)
        max_display = self.integer(
            node,
            "max_display_chars",
            path,
            1,
            MAX_DISPLAY_CHARS_MAX,
            DEFAULT_MAX_DISPLAY_CHARS,
        )
        granularity = None
        if ftype != "metadata":
            granularity = self.enum(
                node, "span_granularity", path, SPAN_GRANULARITIES, default="symbol"
            )
        description = self.string(
            node, "description", path, FIELD_DESCRIPTION_MAX, multiline=True
        )
        return {
            "name": name,
            "title": title,
            "type": ftype,
            "source": source,
            "primary": primary,
            "max_display_chars": max_display,
            "span_granularity": granularity,
            "description": description,
        }

    def enum_field_type(self, node, path):
        where = _join(path, "type")
        if "type" not in node:
            self.add(where, "missing", "This is required.")
            return None
        value = node["type"]
        if type(value) is not str:
            self.add(where, "wrong_type", "This must be text.")
            return None
        if value in RESERVED_FIELD_TYPES:
            self.add(
                where, "not_allowed", "Image and audio fields are not supported yet."
            )
            return None
        if value not in FIELD_TYPES:
            self.add(
                where,
                "not_allowed",
                "This must be one of: " + ", ".join(FIELD_TYPES) + ".",
            )
            return None
        return value

    # -- questions --
    def parse_questions(self, top, fields):
        raw = self.array(top, "questions", "", 1, MAX_QUESTIONS)
        if raw is None:
            return ()
        parsed = []
        names = {}
        for index, node in enumerate(raw):
            question = self.parse_question(node, f"questions[{index}]", names, index)
            parsed.append(question)
        self.check_conditions(parsed)
        return tuple(question for question in parsed if question is not None)

    def parse_question(self, node, path, names, index):
        node = self.object(node, path, "Each question")
        if node is None:
            return None
        qtype = self.enum(node, "type", path, QUESTION_TYPES, required=True)
        if qtype is None:
            allowed = _COMMON_QUESTION_KEYS + tuple(_ALL_TYPE_KEYS)
            other = ()
        else:
            allowed = _COMMON_QUESTION_KEYS + _TYPE_KEYS[qtype]
            other = _ALL_TYPE_KEYS - set(_TYPE_KEYS[qtype])
        if self.server_managed:
            allowed = allowed + _SERVER_QUESTION_KEYS
        self.check_keys(node, path, allowed, other, qtype, _SERVER_QUESTION_KEYS)
        name = self.name(node, "name", path, _NAME, NAME_MAX)
        if name is not None:
            if name in names:
                self.add(
                    _join(path, "name"),
                    "duplicate",
                    "Another question already has this name.",
                )
            else:
                names[name] = index
        title = self.string(node, "title", path, QUESTION_TITLE_MAX, required=True)
        description = self.string(
            node, "description", path, QUESTION_DESCRIPTION_MAX, multiline=True
        )
        required = self.boolean(node, "required", path, False)
        retired = False
        if self.server_managed:
            retired = self.boolean(node, "retired", path, False)
        target = self.parse_target(node, path)
        condition = self.parse_condition(node, path)
        values = {}
        if qtype in CHOICE_TYPES:
            values = self.parse_choice(node, path, qtype)
        elif qtype == "rating":
            values = self.parse_rating(node, path)
        elif qtype == "number":
            values = self.parse_number(node, path)
        elif qtype == "text":
            values = self.parse_text(node, path)
        elif qtype == "span_labels":
            values = self.parse_span_labels(node, path)
        if qtype in CHOICE_TYPES or qtype == "rating":
            values.update(self.parse_suggestion(node, path))
        default_publishable = True
        if qtype == "text":
            default_publishable = values.get("prefill_field") is not None
        publishable = self.boolean(node, "publishable", path, default_publishable)
        question = Question(
            name=name,
            title=title,
            description=description,
            type=qtype,
            required=required,
            target=target,
            visible_when=condition,
            publishable=publishable,
            retired=retired,
            **values,
        )
        self.has_condition[index] = node.get("visible_when") is not None
        return question

    def parse_target(self, node, path):
        where = _join(path, "target")
        if "target" not in node:
            return self.primary_name
        value = node["target"]
        if type(value) is not str:
            self.add(where, "wrong_type", "This must be text.")
            return None
        return self.resolve_text_field(
            value, where, "A question can only point at a text or long text field."
        )

    def resolve_text_field(self, value, where, bad_message):
        if not self.fields_known:
            return value
        if value not in self.field_types:
            self.add(where, "unknown_reference", "There is no field with this name.")
            return None
        if self.field_types[value] not in TEXT_FIELD_TYPES:
            self.add(where, "bad_reference", bad_message)
            return None
        return value

    def parse_condition(self, node, path):
        if node.get("visible_when") is None:
            return None
        where = _join(path, "visible_when")
        raw = self.object(node["visible_when"], where, "A condition")
        if raw is None:
            return None
        self.check_keys(raw, where, _CONDITION_KEYS)
        question = None
        if "question" not in raw:
            self.add(_join(where, "question"), "missing", "This is required.")
        elif type(raw["question"]) is not str:
            self.add(_join(where, "question"), "wrong_type", "This must be text.")
        else:
            question = raw["question"]
        codes = []
        values = self.array(raw, "any_of", where, 1, MAX_ANY_OF)
        if values is not None:
            seen = set()
            for position, code in enumerate(values):
                if type(code) is not str:
                    self.add(
                        f"{where}.any_of[{position}]",
                        "wrong_type",
                        "This must be text.",
                    )
                elif code in seen:
                    self.add(
                        f"{where}.any_of[{position}]",
                        "duplicate",
                        "This code is listed twice.",
                    )
                else:
                    seen.add(code)
                    codes.append(code)
        if question is None or values is None:
            return None
        return Condition(question, tuple(codes))

    def parse_suggestion(self, node, path):
        """Each names a field of any type; a score needs a suggestion to be the score of."""
        found = {}
        for key in _SUGGESTION_KEYS:
            value = node.get(key)
            if value is None:
                continue
            where = _join(path, key)
            if type(value) is not str:
                self.add(where, "wrong_type", "This must be text.")
            elif self.fields_known and value not in self.field_types:
                self.add(
                    where, "unknown_reference", "There is no field with this name."
                )
            else:
                found[key] = value
        if (
            node.get("suggestion_score_field") is not None
            and node.get("suggestion_field") is None
        ):
            self.add(
                _join(path, "suggestion_score_field"),
                "bad_reference",
                "A score needs a suggestion field.",
            )
        return found

    # -- question types --
    def parse_options(self, node, key, path, low, high):
        """``(options, active)``: the valid options, and how many of the listed ones are not deprecated (None
        when the list itself was refused)."""
        raw = self.array(node, key, path, low, high)
        if raw is None:
            return (), None
        codes = set()
        drafts = [
            self.parse_option(item, f"{path}.{key}[{index}]", codes)
            for index, item in enumerate(raw)
        ]
        self.option_total += len(raw)
        # a label may not be mistaken for another option's code (Label Studio matches conditions against the
        # displayed label as well as the alias) and may not repeat another label (case aside)
        labels_seen = set()
        for index, draft in enumerate(drafts):
            if draft is None or draft["label"] is None:
                continue
            label = draft["label"]
            where = f"{path}.{key}[{index}].label"
            if label in codes and draft["code"] != label:
                self.add(
                    where,
                    "ambiguous_label",
                    "This label is the code of another option; change one of them.",
                )
            elif label.casefold() in labels_seen:
                self.add(where, "duplicate", "Another option already has this label.")
            labels_seen.add(label.casefold())
        options = tuple(
            Option(
                d["code"],
                d["label"],
                d["description"],
                d["hotkey"],
                d["colour"],
                d["deprecated"],
            )
            for d in drafts
            if d is not None and d["code"] is not None and d["label"] is not None
        )
        active = sum(1 for d in drafts if d is None or not d["deprecated"])
        return options, active

    def parse_option(self, node, path, codes):
        node = self.object(node, path, "Each option")
        if node is None:
            return None
        allowed = _OPTION_KEYS + (_SERVER_OPTION_KEYS if self.server_managed else ())
        self.check_keys(node, path, allowed, server_keys=_SERVER_OPTION_KEYS)
        code = self.name(node, "code", path, _NAME, NAME_MAX)
        if code in ("true", "false"):
            self.add(
                _join(path, "code"),
                "reserved",
                "This code cannot be used (Label Studio reads it as a switch).",
            )
            code = None
        elif code is not None:
            if code in codes:
                self.add(
                    _join(path, "code"),
                    "duplicate",
                    "Another option of this question has this code.",
                )
            codes.add(code)
        label = self.string(node, "label", path, OPTION_LABEL_MAX, required=True)
        description = self.string(
            node, "description", path, OPTION_DESCRIPTION_MAX, multiline=True
        )
        hotkey = self.parse_hotkey(node, path)
        colour = None
        if node.get("colour") is not None:
            colour = self.enum(node, "colour", path, PALETTE)
        deprecated = False
        if self.server_managed:
            deprecated = self.boolean(node, "deprecated", path, False)
        return {
            "code": code,
            "label": label,
            "description": description,
            "hotkey": hotkey,
            "colour": colour,
            "deprecated": deprecated,
        }

    def parse_hotkey(self, node, path):
        value = node.get("hotkey")
        if value is None:
            return None
        where = _join(path, "hotkey")
        if type(value) is not str:
            self.add(where, "wrong_type", "This must be a single letter or digit.")
            return None
        if value == RESERVED_HOTKEY:
            self.add(
                where,
                "reserved",
                "The key u is used by the annotation screen; choose another.",
            )
            return None
        if value not in HOTKEYS:
            self.add(
                where, "pattern", "Use one lower-case letter (not u) or one digit."
            )
            return None
        if value in self.hotkeys:
            self.add(where, "duplicate", "This key is already used by another option.")
            return None
        self.hotkeys.add(value)
        return value

    def parse_choice(self, node, path, qtype):
        options, active = self.parse_options(
            node,
            "options",
            path,
            2 if qtype == "single_choice" else 1,
            MAX_CHOICE_OPTIONS,
        )
        if qtype == "single_choice":
            return {
                "options": options,
                "layout": self.enum(node, "layout", path, LAYOUTS, default="radio"),
            }
        if (
            active is None
        ):  # the list was refused; do not report limits against a count we do not have
            active = MAX_CHOICE_OPTIONS
        minimum = self.integer(node, "min_selected", path, 0, active, 0)
        maximum = None
        if node.get("max_selected") is not None:
            maximum = self.integer(node, "max_selected", path, 1, max(active, 1), None)
        if maximum is not None and maximum < minimum:
            self.add(
                _join(path, "max_selected"),
                "out_of_range",
                "This cannot be less than the minimum.",
            )
            maximum = None
        return {"options": options, "min_selected": minimum, "max_selected": maximum}

    def parse_rating(self, node, path):
        low = 1
        if "min" in node:
            value = node["min"]
            if type(value) is not int:
                self.add(_join(path, "min"), "wrong_type", "This must be 0 or 1.")
            elif value not in (0, 1):
                self.add(_join(path, "min"), "not_allowed", "This must be 0 or 1.")
            else:
                low = value
        high = self.integer(node, "max", path, 2, 10, 5)
        widget = self.enum(node, "widget", path, WIDGETS, default="scale")
        if widget == "stars" and low == 0:
            self.add(
                _join(path, "widget"),
                "not_allowed",
                "Stars need a scale that starts at 1.",
            )
            widget = "scale"
        labels = self.parse_scale_labels(node, path, low, high, widget)
        return {"min": low, "max": high, "widget": widget, "scale_labels": labels}

    def parse_scale_labels(self, node, path, low, high, widget):
        where = _join(path, "scale_labels")
        if "scale_labels" not in node:
            return ()
        raw = self.object(node["scale_labels"], where, "The scale labels")
        if raw is None:
            return ()
        if len(raw) > MAX_SCALE_LABELS:
            self.add(
                where,
                "too_many",
                f"At most {MAX_SCALE_LABELS} scale labels are allowed.",
            )
            return ()
        if raw and widget == "stars":
            self.add(
                where, "not_allowed", "Stars cannot have labels; use the scale widget."
            )
            return ()
        labels = []
        for key, value in raw.items():
            key_path = f'{where}["{_safe_key(key)}"]'
            if type(key) is not str or not _LEVEL.fullmatch(key):
                self.add(
                    key_path, "unknown_key", "A scale label key must be a level number."
                )
                continue
            level = int(key)
            if not low <= level <= high:
                self.add(
                    key_path,
                    "out_of_range",
                    f"This level is outside the scale ({low} to {high}).",
                )
                continue
            text = check_owner_string(
                value, key_path, SCALE_LABEL_MAX, problems=self.problems
            )
            if text is not None:
                labels.append((level, text))
        return tuple(sorted(labels))

    def parse_number(self, node, path):
        low = self.number(node, "min", path)
        high = self.number(node, "max", path)
        step = self.number(node, "step", path)
        integer = self.boolean(node, "integer", path, False)
        if low is not None and high is not None and low > high:
            self.add(
                _join(path, "max"),
                "out_of_range",
                "The maximum cannot be less than the minimum.",
            )
        if step is not None and step <= 0:
            self.add(
                _join(path, "step"),
                "out_of_range",
                "The step must be greater than zero.",
            )
        if integer is True:
            for key, value in (("min", low), ("max", high), ("step", step)):
                if value is not None and type(value) is not int:
                    self.add(
                        _join(path, key),
                        "not_integer",
                        "This must be a whole number when answers are whole numbers.",
                    )
        return {"min": low, "max": high, "step": step, "integer": integer}

    def parse_text(self, node, path):
        rows = self.integer(node, "rows", path, 1, TEXT_ROWS_MAX, DEFAULT_TEXT_ROWS)
        max_chars = self.integer(
            node, "max_chars", path, 1, TEXT_MAX_CHARS_MAX, DEFAULT_TEXT_MAX_CHARS
        )
        prefill = None
        if node.get("prefill_field") is not None:
            where = _join(path, "prefill_field")
            if type(node["prefill_field"]) is not str:
                self.add(where, "wrong_type", "This must be text.")
            else:
                prefill = self.resolve_text_field(
                    node["prefill_field"],
                    where,
                    "A text box can only be pre-filled from a text or long text field.",
                )
        placeholder = self.string(node, "placeholder", path, PLACEHOLDER_MAX)
        return {
            "rows": rows,
            "max_chars": max_chars,
            "prefill_field": prefill,
            "placeholder": placeholder,
        }

    def parse_span_labels(self, node, path):
        labels, _ = self.parse_options(node, "labels", path, 1, MAX_SPAN_LABELS)
        return {
            "labels": labels,
            "multiple_labels_per_span": self.boolean(
                node, "multiple_labels_per_span", path, False
            ),
            "max_spans": self.integer(
                node, "max_spans", path, 1, SPANS_MAX, DEFAULT_MAX_SPANS
            ),
        }

    # -- conditions need every question --
    def check_conditions(self, parsed):
        by_name = {}
        for index, question in enumerate(parsed):
            if (
                question is not None
                and question.name is not None
                and question.name not in by_name
            ):
                by_name[question.name] = index
        for index, question in enumerate(parsed):
            if question is None or question.visible_when is None:
                continue
            where = f"questions[{index}].visible_when"
            condition = question.visible_when
            source_index = by_name.get(condition.question)
            if source_index is None:
                self.add(
                    f"{where}.question",
                    "unknown_reference",
                    "There is no question with this name.",
                )
                continue
            source = parsed[source_index]
            # stored only (the server's mark). A retired question is in no form; its condition says which old
            # answers count, so it keeps codes and a source that have since been taken out or moved
            kept = question.retired
            if source_index >= index and not kept:
                self.add(
                    f"{where}.question",
                    "bad_reference",
                    "A question can only depend on an earlier question.",
                )
            elif source.type not in CHOICE_TYPES:
                self.add(
                    f"{where}.question",
                    "bad_reference",
                    "A question can only depend on a choice question.",
                )
            elif self.has_condition.get(source_index) and not kept:
                self.add(
                    f"{where}.question",
                    "bad_reference",
                    "A question cannot depend on a question that is itself conditional.",
                )
            elif source.retired and not kept:
                self.add(
                    f"{where}.question",
                    "bad_reference",
                    "A question cannot depend on a retired question.",
                )
            else:
                codes = {
                    option.code
                    for option in source.options
                    if kept or not option.deprecated
                }
                for position, code in enumerate(condition.any_of):
                    if code not in codes:
                        self.add(
                            f"{where}.any_of[{position}]",
                            "unknown_reference",
                            "The source question has no current option with this code.",
                        )


def parse_schema(data, *, server_managed=False):
    """The ``Schema`` for ``data`` (decoded JSON), or ``SchemaError`` with every problem found.

    ``server_managed=True`` is for the server reading back what it stored: it also accepts ``retired`` on questions
    and ``deprecated`` on options. An owner's schema is always parsed without it."""
    parser = _Parser(server_managed)
    schema = parser.parse(data)
    parser.problems.raise_if_any()
    return schema


# ---- the canonical form ----


def _option_dict(option):
    result = {
        "code": option.code,
        "label": option.label,
        "description": option.description,
        "hotkey": option.hotkey,
        "colour": option.colour,
    }
    if option.deprecated:
        result["deprecated"] = True
    return result


def _field_dict(field):
    result = {
        "name": field.name,
        "title": field.title,
        "type": field.type,
        "source": field.source,
        "primary": field.primary,
        "max_display_chars": field.max_display_chars,
    }
    if field.span_granularity is not None:
        result["span_granularity"] = field.span_granularity
    result["description"] = field.description
    return result


def _question_dict(question):
    result = {
        "name": question.name,
        "title": question.title,
        "description": question.description,
        "type": question.type,
        "required": question.required,
        "target": question.target,
        "visible_when": (
            None
            if question.visible_when is None
            else {
                "question": question.visible_when.question,
                "any_of": list(question.visible_when.any_of),
            }
        ),
        "publishable": question.publishable,
    }
    qtype = question.type
    if qtype == "single_choice":
        result["options"] = [_option_dict(o) for o in question.options]
        result["layout"] = question.layout
    elif qtype == "multi_choice":
        result["options"] = [_option_dict(o) for o in question.options]
        result["min_selected"] = question.min_selected
        result["max_selected"] = question.max_selected
    elif qtype == "rating":
        result["min"] = question.min
        result["max"] = question.max
        result["widget"] = question.widget
        result["scale_labels"] = {
            str(level): label for level, label in question.scale_labels
        }
    elif qtype == "number":
        result["min"] = question.min
        result["max"] = question.max
        result["step"] = question.step
        result["integer"] = question.integer
    elif qtype == "text":
        result["rows"] = question.rows
        result["max_chars"] = question.max_chars
        result["prefill_field"] = question.prefill_field
        result["placeholder"] = question.placeholder
    elif qtype == "span_labels":
        result["labels"] = [_option_dict(o) for o in question.labels]
        result["multiple_labels_per_span"] = question.multiple_labels_per_span
        result["max_spans"] = question.max_spans
    # written only when used: a form without suggestions keeps its hash
    for key in _SUGGESTION_KEYS:
        if getattr(question, key) is not None:
            result[key] = getattr(question, key)
    if question.retired:
        result["retired"] = True
    return result


def canonical_dict(schema):
    """Defaults filled in, fixed key order. ``parse_schema(canonical_dict(s)) == s`` for every parsed ``s``."""
    return {
        "format": schema.format,
        "title": schema.title,
        "instructions": schema.instructions,
        "fields": [_field_dict(field) for field in schema.fields],
        "questions": [_question_dict(question) for question in schema.questions],
    }


def canonical_json(schema):
    return json.dumps(
        canonical_dict(schema),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=False,
    )


def schema_sha256(schema):
    return sha256(canonical_json(schema).encode("utf-8")).hexdigest()
