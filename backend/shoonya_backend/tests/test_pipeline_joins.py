"""P1-2 review round: the generator joins owner strings with its own text, and the policy looks at the joined value.

The validator checks every string alone, so a schema can hold ``data`` (a label) and ``text/html page`` (its
description) and still make ``label + ": " + description`` read ``data: text/html page``, which the wave 5 policy
refuses. Every place where the generator puts an owner string next to other text is listed in ``JOINS`` below; the
tests put each policy keyword into each of them, and the last test lists the joins in the source so a new one cannot
be added without a line here.
"""

import itertools
import re

from django.test import SimpleTestCase

from projects.annotation_schema import generator
from projects.annotation_schema.errors import SchemaError
from projects.annotation_schema.generator import generate_label_config
from projects.annotation_schema.spec import parse_schema
from projects.label_config_policy import (
    LabelConfigRefused,
    _DANGEROUS_VALUE,
    check_label_config,
)

from . import pipeline_xml_checks as checks
from .test_pipeline_generator import doc, two

#: words the policy's patterns start with or end with: each is accepted alone by the validator
KEYWORDS = [
    "javascript",
    "JavaScript",
    "vbscript",
    "VBScript",
    "data",
    "Data",
    "url",
    "expression",
    "import",
]
#: what may follow a keyword to complete a pattern
TAILS = ["x", "text/html", "text/html page", "A programming language", "(x)", "(link)"]

#: every join: (name, where the owner text sits in the joined value)
JOINS = [
    "metadata header: field title, then the reference to the value",
    "option legend: option label, then its description",
    "required message: fixed prefix, then the question title",
    "scale choice: level number, then the scale label",
    "condition: option codes joined with commas",
    "names: fixed prefix, then a name",
]


def build(
    title="Pick",
    label="Yes",
    description="",
    scale=None,
    field_title="Source",
    code="yes",
):
    option = {"code": code, "label": label}
    if description:
        option["description"] = description
    questions = [
        two(
            title=title, required=True, options=[option, {"code": "no", "label": "No"}]
        ),
        {
            "name": "r",
            "title": title,
            "type": "rating",
            "required": True,
            "scale_labels": {"1": scale or "Low", "5": scale or "High"},
        },
    ]
    return doc(
        questions,
        fields=[
            {"name": "text", "title": field_title, "type": "long_text"},
            {
                "name": "meta",
                "title": field_title,
                "type": "metadata",
                "description": description or "d",
            },
        ],
    )


class JoinedValueTests(SimpleTestCase):
    def accepted(self, data):
        """The schema the validator accepts, or None when it refuses it (then there is nothing to generate)."""
        try:
            return parse_schema(data)
        except SchemaError:
            return None

    def check(self, data):
        schema = self.accepted(data)
        if schema is None:
            return False
        xml = generate_label_config(schema)  # must not raise
        check_label_config(xml)
        root = checks.check_structure(self, schema, xml)
        checks.check_texts(self, schema, root)
        return True

    def test_the_reproduction_of_the_review(self):
        # each of these was accepted by parse_schema and then made generate_label_config raise LabelConfigRefused
        field = doc(
            [two()],
            fields=[
                {"name": "text", "title": "Doc", "type": "text"},
                {"name": "m", "title": "JavaScript", "type": "metadata"},
            ],
        )
        self.assertTrue(self.check(field))
        for title in ("javascript", "vbscript", "JavaScript"):
            field["fields"][1]["title"] = title
            self.assertTrue(self.check(field), title)
        data = doc(
            [
                two(
                    options=[
                        {
                            "code": "a",
                            "label": "JavaScript",
                            "description": "A programming language",
                        },
                        {"code": "b", "label": "B"},
                    ]
                )
            ]
        )
        self.assertTrue(self.check(data))
        data = doc(
            [
                two(
                    options=[
                        {"code": "a", "label": "data", "description": "text/html page"},
                        {"code": "b", "label": "B"},
                    ]
                )
            ]
        )
        self.assertTrue(self.check(data))

    def test_every_keyword_as_a_metadata_title(self):
        for keyword in KEYWORDS:
            data = doc(
                [two()],
                fields=[
                    {"name": "text", "title": "Doc", "type": "text"},
                    {"name": "m", "title": keyword, "type": "metadata"},
                ],
            )
            self.assertTrue(self.check(data), keyword)

    def test_every_keyword_and_tail_as_an_option_label_and_description(self):
        for keyword, tail in itertools.product(KEYWORDS, TAILS):
            data = doc(
                [
                    two(
                        options=[
                            {"code": "a", "label": keyword, "description": tail},
                            {"code": "b", "label": "B"},
                        ]
                    )
                ]
            )
            self.check(
                data
            )  # accepted or refused by the validator, never an exception from the generator
        # and the pairs the review named, which the validator does accept
        for keyword, tail in (
            ("data", "text/html"),
            ("data", "text/html page"),
            ("JavaScript", "x"),
            ("javascript", "x"),
        ):
            data = doc(
                [
                    two(
                        options=[
                            {"code": "a", "label": keyword, "description": tail},
                            {"code": "b", "label": "B"},
                        ]
                    )
                ]
            )
            self.assertTrue(self.check(data), (keyword, tail))

    def test_every_keyword_as_a_question_title_with_a_required_message(self):
        for keyword in KEYWORDS + ["text/html", "data text/html"]:
            self.check(build(title=keyword))

    def test_every_keyword_as_a_scale_label_and_a_field_title(self):
        for keyword in KEYWORDS + TAILS:
            self.check(build(scale=keyword))
            self.check(build(field_title=keyword))

    def test_every_keyword_as_a_code_or_a_condition(self):
        # codes are limited to [a-z0-9_], so only the lower-case words can be codes; the comma-joined list must pass
        data = doc(
            [
                two(
                    "gate",
                    options=[
                        {"code": "javascript", "label": "One"},
                        {"code": "vbscript", "label": "Two"},
                        {"code": "data", "label": "Three"},
                    ],
                ),
                two(
                    "later",
                    visible_when={
                        "question": "gate",
                        "any_of": ["javascript", "vbscript", "data"],
                    },
                ),
            ]
        )
        self.assertTrue(self.check(data))

    def test_no_pair_of_adjacent_slots_trips_the_policy(self):
        words = KEYWORDS + ["text/html", "page", "x"]
        for first, second in itertools.product(words, words):
            self.check(build(label=first, description=second))
            self.check(build(field_title=first, description=second))

    def test_the_fixed_text_of_every_join_cannot_complete_a_pattern(self):
        # a pattern that needs a colon or a parenthesis after a keyword: the fixed text that follows owner text must
        # not begin with whitespace and then one of them; the fixed text that precedes owner text must not end in one
        # of the policy's keywords
        for separator in (" - ", " - $f_x", ","):
            for keyword in KEYWORDS:
                self.assertIsNone(
                    _DANGEROUS_VALUE.search(keyword + separator + "text/html"),
                    (keyword, separator),
                )
                self.assertIsNone(
                    _DANGEROUS_VALUE.search(keyword + separator + "(x)"),
                    (keyword, separator),
                )
        for prefix in (generator.REQUIRED_PREFIX, "1 - ", "q_", "f_", "$f_"):
            for tail in TAILS + KEYWORDS:
                self.assertIsNone(
                    _DANGEROUS_VALUE.search(prefix + tail), (prefix, tail)
                )

    def test_the_joins_in_the_source_are_the_ones_listed_here(self):
        # every line of generator.py that adds fixed text to an owner string; a new one must get a line in JOINS and
        # keyword tests above, then be added here
        import inspect

        lines = []
        for line in inspect.getsource(generator).split("\n"):
            code = line.split("#")[0].strip()
            if " + " in code and re.search(
                r"\b(title|label|description|texts)\b", code
            ):
                lines.append(code)
        self.assertEqual(
            sorted(lines),
            sorted(
                [
                    '"requiredMessage": REQUIRED_PREFIX + question.title,',
                    'label = label + " - " + texts[level]',
                    '_add(view, "Header", value=field.title + " - $" + name, size=_NOTE_SIZE)',
                    'value=option.label + " - " + option.description,',
                ]
            ),
        )
        self.assertEqual(
            len(JOINS), 6
        )  # the four above, the comma-joined condition codes, the name prefixes


class WrapperTests(SimpleTestCase):
    def test_a_refusal_by_the_policy_is_a_schema_error(self):
        from unittest import mock

        schema = parse_schema(doc([two()]))
        with mock.patch.object(
            generator, "check_label_config", side_effect=LabelConfigRefused("x")
        ):
            with self.assertRaises(SchemaError) as caught:
                generate_label_config(schema)
        problem = caught.exception.problems[0]
        self.assertEqual(problem.code, "form_refused")
        self.assertEqual(problem.path, "")
        self.assertNotIn("Yes", str(caught.exception))  # no owner text in the message

    def test_it_is_still_a_value_error(self):
        from unittest import mock

        schema = parse_schema(doc([two()]))
        with mock.patch.object(
            generator, "check_label_config", side_effect=LabelConfigRefused("x")
        ):
            with self.assertRaises(ValueError):
                generate_label_config(schema)
