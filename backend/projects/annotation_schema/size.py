"""An upper bound for the length of the label config the generator writes for a schema (design spec B.3, B.14).

The XML is longer than the schema: ``&`` is written as 5 characters, ``"`` as 6, a line break as 5, a tab as 4, and
an option's label and description are written twice (in the choice and in the legend line under the control). The
wave 5 policy (``projects/label_config_policy.py``) refuses a config over ``MAX_LENGTH`` characters, so a schema under
the 64 KiB limit of the validator could still make the generator fail. ``parse_schema`` therefore refuses a schema
whose bound is over the cap (code ``form_too_large``), which makes "the validator accepts it" imply "the generator
produces it".

The bound is the sum of the escaped owner strings, each counted as often as the generator writes it, plus a fixed
overhead per element that is larger than the longest element the generator can write (names are at most 42
characters, a condition lists at most ten codes). It is deliberately a little loose (about 1.5 times the real length
for the presets) and a test checks, for the presets, for random schemas and for texts made of the worst characters,
that it is never below the real length. It reads the schema through its attributes only and imports nothing from
``spec``, which calls it.

Pure Python, no Django.
"""

from projects.label_config_policy import MAX_LENGTH

#: the cap: the policy's, read at call time (a test lifts it to measure what would have been generated)
MAX_XML_CHARS = MAX_LENGTH

ROOT = 400  # the root View, Style, the block of fields and the closing tags
HEADER = 48  # <Header value="" size="4"/> with its indent and line break
FIELD_TEXT = 200  # the Text tag of a field, with two names of at most 42 characters
QUESTION = 650  # the View with its condition (the codes are added), two Headers, the control and its attributes
OPTION = (
    60  # a Choice with its alias, hotkey, indent and line break (the code is added)
)
LABEL = 150  # a Label with colour, hotkey and hint (the code is added)
LEVEL = 70  # a rating level
REQUIRED = len("Please answer: ")
NAME = 42

_BIGGER = (("&", 4), ('"', 5), ("<", 3), (">", 3), ("\n", 4), ("\t", 3), ("\r", 4))


def escaped_length(text):
    """The length of ``text`` as an attribute value: ``&`` becomes ``&amp;`` and so on (an upper bound)."""
    return len(text) + sum(text.count(char) * extra for char, extra in _BIGGER)


def estimated_xml_length(schema):
    """An upper bound of ``len(generate_label_config(schema))``."""
    total = ROOT
    for field in schema.fields:
        total += HEADER + escaped_length(field.title) + NAME + 6
        if field.description:
            total += HEADER + escaped_length(field.description)
        if field.type != "metadata":
            total += FIELD_TEXT
    for question in schema.questions:
        total += QUESTION + escaped_length(question.title)
        if question.required:
            total += REQUIRED + escaped_length(question.title)
        if question.description:
            total += escaped_length(question.description)
        if question.visible_when is not None:
            total += sum(len(code) + 1 for code in question.visible_when.any_of)
        if question.type in ("single_choice", "multi_choice"):
            for option in question.options:
                total += OPTION + len(option.code) + escaped_length(option.label)
                if option.description:
                    total += HEADER + escaped_length(option.label)
                    total += 3 + escaped_length(option.description)
        elif question.type == "rating":
            if question.widget != "stars":
                total += (int(question.max) - int(question.min) + 1) * LEVEL
                for _, text in question.scale_labels:
                    total += 3 + escaped_length(text)
        elif question.type == "text":
            total += escaped_length(question.placeholder or "")
        elif question.type == "span_labels":
            for label in question.labels:
                total += LABEL + len(label.code) + escaped_length(label.label)
                total += escaped_length(label.description)
    return total
