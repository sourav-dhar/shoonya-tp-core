"""The label-config generator (design spec B.3, B.4, B.14): a parsed ``Schema`` in, Label Studio 1.4.0 XML out.

Everything an owner writes becomes an XML **attribute value**, never an element name, an attribute name or a text
node, and the XML is built with ``lxml`` element builders only: no ``str.format``, no ``%``, no template and no string
concatenation of markup, so escaping is lxml's job by construction. Names and codes come from the validator's
patterns (``f_<name>``, ``q_<name>``, codes), hotkeys from ``[a-z0-9]``, colours from ``palette``, numbers are
formatted here. The only text node is the one ``Style`` rule the label-config policy allows.

The generator takes the object ``spec.parse_schema`` returns, never JSON from an owner. It checks that again (the
object must be what the validator would produce from its own canonical form) and runs the wave 5 policy
(``projects.label_config_policy``) on its output before returning it, so a hand-built object with hostile text raises
``ValueError`` here instead of reaching a project.

The shapes are the ones the P0-1 spike rendered in the real annotation screens (vendored Label Studio 1.4.0):

* one ``View`` per question, a question's control a direct child of its view (Label Studio skips ``required`` by
  looking at its grandparent's visibility), a conditional question wrapped in ``visibleWhen="choice-selected"``;
* answers are option codes (``alias``), never labels;
* option descriptions are ``Header`` lines under the control (a ``Choice`` has no hint in 1.4.0) or ``hint`` on span
  labels; they never go through a ``Text`` tag;
* the validator checks each owner string alone, and the wave 5 policy looks at a whole attribute value, so wherever the
  generator puts its own text next to an owner string it uses `` - `` (never a colon or a bracket after owner text:
  ``javascript:`` and ``url(`` are what the policy looks for); the joins are listed in ``test_pipeline_joins``;
* what Label Studio cannot check (a maximum length, a minimum or maximum number of choices, a required span
  question, answers of hidden questions) is the server's job (spec B.7, card P3-1).

Pure Python, no Django.
"""

from decimal import Decimal

from lxml import etree

from projects.label_config_policy import LabelConfigRefused, check_label_config

from .errors import Problem, SchemaError
from .palette import COLOURS
from .spec import CHOICE_TYPES, Schema, canonical_dict, parse_schema

#: the only tags the generator may emit (spec B.4); never HyperText, Paragraphs, Table, Image, Audio, List, Ranker,
#: Filter, Collapse or Dialog
ALLOWED_TAGS = frozenset(
    [
        "View",
        "Header",
        "Text",
        "Choices",
        "Choice",
        "Rating",
        "Number",
        "TextArea",
        "Labels",
        "Label",
        "Style",
    ]
)

#: the only attributes each tag may carry
ALLOWED_ATTRIBUTES = {
    "View": frozenset(["visibleWhen", "whenTagName", "whenChoiceValue"]),
    "Header": frozenset(["value", "size"]),
    "Text": frozenset(["name", "value", "granularity"]),
    "Choices": frozenset(
        [
            "name",
            "toName",
            "choice",
            "showInline",
            "layout",
            "required",
            "requiredMessage",
        ]
    ),
    "Choice": frozenset(["value", "alias", "hotkey"]),
    "Rating": frozenset(
        ["name", "toName", "maxRating", "icon", "size", "required", "requiredMessage"]
    ),
    "Number": frozenset(
        ["name", "toName", "min", "max", "step", "required", "requiredMessage"]
    ),
    "TextArea": frozenset(
        [
            "name",
            "toName",
            "value",
            "rows",
            "placeholder",
            "transcription",
            "showSubmitButton",
            "maxSubmissions",
            "editable",
            "required",
            "requiredMessage",
        ]
    ),
    "Labels": frozenset(["name", "toName", "choice"]),
    "Label": frozenset(["value", "alias", "background", "hotkey", "hint"]),
    "Style": frozenset(),
}

#: the one CSS rule the label-config policy allows in a ``Style`` tag (font size of the text boxes)
STYLE_RULE = ".ant-input { font-size: large; }"

#: the prefix of the message Label Studio shows when a required control is empty
REQUIRED_PREFIX = "Please answer: "

#: the keys handed out to what the owner gave none, in the order Label Studio 1.4.0 hands out its own (it leaves
#: out ``u``, ``r`` and ``h``, which the screen uses itself)
KEY_ORDER = "1234567890qwetasdfgzxcvbyiopjklnm"

_TITLE_SIZE = "4"  # headings of fields and questions
_NOTE_SIZE = "6"  # descriptions, option legends and metadata lines


def _add(parent, tag, **attributes):
    """A child element. Tag and attribute names are checked against the whitelist before anything is created, and
    every value must be text; lxml escapes the values when the tree is written."""
    if tag not in ALLOWED_TAGS:
        raise ValueError(f"the generator may not emit <{tag}>")
    for key, value in attributes.items():
        if key not in ALLOWED_ATTRIBUTES[tag]:
            raise ValueError(f"the generator may not set {key} on <{tag}>")
        if type(value) is not str:
            raise TypeError(f"{tag} {key} must be text")
    node = etree.SubElement(parent, tag)
    for key, value in attributes.items():
        node.set(key, value)
    return node


def _require_parsed(schema):
    """The object must be a ``Schema`` that the validator would accept from its own canonical form, so the
    generator only ever sees validated text (a hand-built object is checked like an owner's JSON).
    """
    if not isinstance(schema, Schema):
        raise TypeError(
            "generate_label_config takes a parsed Schema, not raw owner JSON"
        )
    try:
        again = parse_schema(canonical_dict(schema), server_managed=True)
    except SchemaError:
        raise ValueError("The schema is not one the validator accepts.") from None
    except (TypeError, ValueError, AttributeError, RecursionError):
        raise ValueError("The schema is not a schema object.") from None
    if again != schema:
        raise ValueError("The schema is not in the validator's canonical form.")


def _number(value):
    """A number as the attribute text Label Studio reads: plain digits, no exponent."""
    if type(value) is int:
        return str(value)
    return format(Decimal(repr(value)), "f")


def _field(view, field):
    name = "f_" + field.name
    if field.type == "metadata":
        # shown as a line of text: the title, then the value Label Studio substitutes for the generated reference
        _add(view, "Header", value=field.title + " - $" + name, size=_NOTE_SIZE)
        if field.description:
            _add(view, "Header", value=field.description, size=_NOTE_SIZE)
        return
    _add(view, "Header", value=field.title, size=_TITLE_SIZE)
    if field.description:
        _add(view, "Header", value=field.description, size=_NOTE_SIZE)
    attributes = {"name": name, "value": "$" + name}
    if field.span_granularity == "word":
        attributes["granularity"] = "word"
    _add(view, "Text", **attributes)


def _current(options):
    """The options that still appear in the form (an evolved schema may keep a deprecated option for old answers)."""
    return [option for option in options if not option.deprecated]


def _required(question):
    if not question.required:
        return {}
    return {
        "required": "true",
        "requiredMessage": REQUIRED_PREFIX + question.title,
    }


def _choices(view, question, options, **extra):
    attributes = {"name": "q_" + question.name, "toName": "f_" + question.target}
    attributes.update(extra)
    attributes.update(_required(question))
    block = _add(view, "Choices", **attributes)
    for option in options:
        _add_choice(block, option)
    # descriptions are a legend under the control: Label Studio 1.4.0 has no hint on a Choice
    for option in options:
        if option.description:
            _add(
                view,
                "Header",
                value=option.label + " - " + option.description,
                size=_NOTE_SIZE,
            )


def _add_choice(block, option):
    attributes = {"value": option.label, "alias": option.code}
    if option.hotkey is not None:
        attributes["hotkey"] = option.hotkey
    _add(block, "Choice", **attributes)


def _choice_question(view, question):
    options = _current(question.options)
    if question.type == "multi_choice":
        _choices(view, question, options, choice="multiple")
    elif question.layout == "inline":
        _choices(view, question, options, choice="single-radio", showInline="true")
    elif question.layout == "dropdown":
        _choices(view, question, options, choice="single-radio", layout="select")
    else:
        _choices(view, question, options, choice="single-radio")


def _rating_question(view, question):
    name, target = "q_" + question.name, "f_" + question.target
    if question.widget == "stars":
        _add(
            view,
            "Rating",
            name=name,
            toName=target,
            maxRating=str(question.max),
            icon="star",
            size="medium",
            **_required(question),
        )
        return
    attributes = {"name": name, "toName": target}
    attributes.update(choice="single-radio", showInline="true")
    attributes.update(_required(question))
    block = _add(view, "Choices", **attributes)
    texts = dict(question.scale_labels)
    for level in range(question.min, question.max + 1):
        label = str(level)
        if level in texts:
            label = label + " - " + texts[level]
        _add(block, "Choice", value=label, alias=str(level))


def _number_question(view, question):
    attributes = {"name": "q_" + question.name, "toName": "f_" + question.target}
    for key in ("min", "max", "step"):
        value = getattr(question, key)
        if value is not None:
            attributes[key] = _number(value)
    attributes.update(_required(question))
    _add(view, "Number", **attributes)


def _text_question(view, question):
    attributes = {"name": "q_" + question.name, "toName": "f_" + question.target}
    if question.prefill_field is not None:
        # the pattern of the translation-editing template: a box that starts with the record's own text
        attributes.update(
            value="$f_" + question.prefill_field,
            rows=str(question.rows),
            transcription="true",
            showSubmitButton="true",
            maxSubmissions="1",
            editable="false",
        )
    else:
        # Label Studio 1.4.0 ignores a maximum length: the server checks ``max_chars`` (spec B.7)
        attributes.update(
            rows=str(question.rows),
            maxSubmissions="1",
            editable="true",
            transcription="true",
        )
    if question.placeholder:
        # shown when the box is empty (an emptied pre-filled box too)
        attributes["placeholder"] = question.placeholder
    attributes.update(_required(question))
    _add(view, "TextArea", **attributes)


def _span_question(view, question):
    attributes = {"name": "q_" + question.name, "toName": "f_" + question.target}
    if question.multiple_labels_per_span:
        attributes["choice"] = "multiple"
    block = _add(view, "Labels", **attributes)
    palette = list(COLOURS.values())
    for position, label in enumerate(question.labels):
        if label.deprecated:
            continue
        # an unset colour is picked by position in the whole list, so deprecating a label keeps the others' colours
        colour = (
            COLOURS[label.colour] if label.colour else palette[position % len(palette)]
        )
        attributes = {"value": label.label, "alias": label.code, "background": colour}
        if label.hotkey is not None:
            attributes["hotkey"] = label.hotkey
        if label.description:
            attributes["hint"] = label.description
        _add(block, "Label", **attributes)


_CONTROLS = {
    "single_choice": _choice_question,
    "multi_choice": _choice_question,
    "rating": _rating_question,
    "number": _number_question,
    "text": _text_question,
    "span_labels": _span_question,
}


def has_nothing_to_show(question):
    """A list question whose options are all deprecated has no control (the old answers stay in the data)."""
    if question.type in CHOICE_TYPES:
        return not _current(question.options)
    if question.type == "span_labels":
        return not _current(question.labels)
    return False


def _question(root, question):
    condition = {}
    if question.visible_when is not None:
        condition = {
            "visibleWhen": "choice-selected",
            "whenTagName": "q_" + question.visible_when.question,
            "whenChoiceValue": ",".join(question.visible_when.any_of),
        }
    view = _add(root, "View", **condition)
    _add(view, "Header", value=question.title, size=_TITLE_SIZE)
    if question.description:
        _add(view, "Header", value=question.description, size=_NOTE_SIZE)
    _CONTROLS[question.type](view, question)


def _give_keys(root, scales):
    """A key of its own for every choice and span label.

    Label Studio 1.4.0 numbers what has no key in the order of the form, the options of hidden questions included, so
    the rating "1" after a conditional question had the key 3 and the key 1 ticked an option nobody saw. In order:
    the owner's keys, then each level of the rating scales named in ``scales`` gets its own number (0 for 10) if that
    is free, then everything still without a key gets the next free one. There are only ``len(KEY_ORDER)`` keys:
    what comes after them has none."""
    nodes = list(root.iter("Choice", "Label"))
    taken = {node.get("hotkey") for node in nodes}
    for node in nodes:
        if node.getparent().get("name") not in scales:
            continue
        level = node.get("alias")
        key = "0" if level == "10" else level
        if key not in taken:
            node.set("hotkey", key)
            taken.add(key)
    free = (key for key in KEY_ORDER if key not in taken)
    for node in nodes:
        if node.get("hotkey") is None:
            key = next(free, None)
            if key is None:
                return
            node.set("hotkey", key)


def lacks_keys(xml):
    """Whether a generated form has a choice or span label without a key although a key is still free: a form stored
    before every one got its key."""
    nodes = etree.fromstring(xml).iter("Choice", "Label")
    keys = [node.get("hotkey") for node in nodes]
    return None in keys and not set(KEY_ORDER) <= set(keys)


def generate_label_config(schema):
    """The Label Studio 1.4.0 label config (XML text) for a parsed ``Schema``.

    Retired questions and deprecated options are left out. Raises ``TypeError`` for anything but a ``Schema`` and
    ``ValueError`` for a ``Schema`` the validator would not accept. For a schema ``parse_schema`` returned it raises
    nothing, except ``SchemaError`` (code ``form_refused``) if the wave 5 policy still refuses the finished text:
    the validator's string rules and ``size.estimated_xml_length`` are meant to make that impossible, and the fuzz
    tests with the policy's own keywords in every slot check it."""
    _require_parsed(schema)
    root = etree.Element("View")
    style = _add(root, "Style")
    style.text = STYLE_RULE
    fields = _add(root, "View")
    for field in schema.fields:
        _field(fields, field)
    for question in schema.questions:
        if question.retired or has_nothing_to_show(question):
            continue
        _question(root, question)
    _give_keys(
        root,
        {"q_" + q.name for q in schema.questions if q.type == "rating"},
    )
    xml = etree.tostring(root, encoding="unicode", pretty_print=True)
    try:
        check_label_config(xml)  # the wave 5 policy, as the second line
    except LabelConfigRefused:
        # the validator and the size bound (``size``) are meant to make this unreachable; if a combination still gets
        # here the caller gets what it already handles for a refused schema, never a different exception
        raise SchemaError(
            [
                Problem(
                    "",
                    "form_refused",
                    "The form built from this schema was refused by the safety check. "
                    "Change the texts that look like a script address, or shorten them.",
                )
            ]
        ) from None
    return xml
