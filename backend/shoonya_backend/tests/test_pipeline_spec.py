"""P1-1: the schema document (design spec B.2) is validated into immutable objects or a complete list of problems.

Pure tests (no database). Every refusal is asserted by JSON path and machine-readable code, never by message text.
"""

import copy
import dataclasses
import json
import random
import time

from django.test import SimpleTestCase

from projects.annotation_schema import spec
from projects.annotation_schema.errors import MAX_PROBLEMS, Problem, SchemaError
from projects.annotation_schema.spec import (
    canonical_dict,
    canonical_json,
    parse_schema,
    schema_sha256,
)

from .pipeline_payloads import SPEC_EXAMPLE

ALLOWED_HOTKEYS = list(
    "abcdefghijklmnopqrstvwxyz0123456789"
)  # a-z without u, and the ten digits


def example():
    return copy.deepcopy(SPEC_EXAMPLE)


def minimal():
    return {
        "format": 1,
        "title": "T",
        "fields": [{"name": "text", "title": "Doc", "type": "text"}],
        "questions": [
            {
                "name": "ok",
                "title": "OK?",
                "type": "single_choice",
                "options": [
                    {"code": "yes", "label": "Yes"},
                    {"code": "no", "label": "No"},
                ],
            }
        ],
    }


def choice(name, codes, qtype="single_choice", **extra):
    question = {
        "name": name,
        "title": name.upper(),
        "type": qtype,
        "options": [{"code": code, "label": code.title()} for code in codes],
    }
    question.update(extra)
    return question


def problems_of(data, **kwargs):
    try:
        parse_schema(data, **kwargs)
    except SchemaError as error:
        return list(error.problems)
    return []


class SchemaTestCase(SimpleTestCase):
    def assertRefused(self, data, path, code=None, msg=None, **kwargs):
        problems = problems_of(data, **kwargs)
        found = [(p.path, p.code) for p in problems]
        if code is None:
            self.assertIn(path, [p.path for p in problems], msg=f"{msg}: {found}")
        else:
            self.assertIn((path, code), found, msg=f"{msg}: {found}")

    def assertValid(self, data, msg=None, **kwargs):
        problems = problems_of(data, **kwargs)
        self.assertEqual(problems, [], msg=msg)

    def assertOnly(self, data, path, code, msg=None, **kwargs):
        problems = problems_of(data, **kwargs)
        self.assertEqual([(p.path, p.code) for p in problems], [(path, code)], msg=msg)


class ExampleTests(SchemaTestCase):
    def test_spec_example_parses(self):
        schema = parse_schema(example())
        self.assertEqual(schema.format, 1)
        self.assertEqual(schema.title, "Keep or drop (web text quality)")
        self.assertEqual(
            [f.name for f in schema.fields], ["text", "url", "language_score"]
        )
        self.assertEqual(
            [q.name for q in schema.questions],
            ["decision", "drop_reasons", "quality", "note"],
        )
        text = schema.fields[0]
        self.assertTrue(text.primary)
        self.assertFalse(schema.fields[1].primary)
        self.assertEqual(text.max_display_chars, 20000)
        self.assertEqual(text.span_granularity, "symbol")
        decision, reasons, quality, note = schema.questions
        self.assertEqual([o.code for o in decision.options], ["keep", "drop"])
        self.assertEqual(decision.options[0].hotkey, "k")
        self.assertEqual(decision.options[0].colour, "green")
        self.assertEqual(decision.layout, "inline")
        self.assertTrue(decision.required)
        self.assertEqual(reasons.visible_when.question, "decision")
        self.assertEqual(reasons.visible_when.any_of, ("drop",))
        self.assertEqual(reasons.min_selected, 1)
        self.assertEqual(
            quality.scale_labels,
            ((1, "Very poor"), (3, "Acceptable"), (5, "Excellent")),
        )
        self.assertEqual(note.rows, 2)
        self.assertEqual(note.max_chars, 1000)
        self.assertFalse(note.publishable)
        # defaults
        self.assertEqual({q.target for q in schema.questions}, {"text"})
        self.assertTrue(decision.publishable)
        self.assertIsNone(decision.visible_when)
        self.assertFalse(decision.retired)

    def test_the_objects_are_immutable_all_the_way_down(self):
        schema = parse_schema(example())
        with self.assertRaises(dataclasses.FrozenInstanceError):
            schema.title = "x"
        with self.assertRaises(dataclasses.FrozenInstanceError):
            schema.questions[0].options[0].label = "x"
        with self.assertRaises(dataclasses.FrozenInstanceError):
            schema.fields[0].name = "x"
        with self.assertRaises(dataclasses.FrozenInstanceError):
            schema.questions[1].visible_when.question = "x"
        self.assertIsInstance(schema.fields, tuple)
        self.assertIsInstance(schema.questions, tuple)
        self.assertIsInstance(schema.questions[0].options, tuple)
        self.assertIsInstance(schema.questions[2].scale_labels, tuple)
        hash(schema)  # frozen dataclasses of tuples are hashable

    def test_parsing_does_not_change_its_input_and_shares_nothing_with_it(self):
        data = example()
        before = copy.deepcopy(data)
        schema = parse_schema(data)
        self.assertEqual(data, before)
        data["questions"][0]["options"][0]["label"] = "Changed"
        self.assertEqual(schema.questions[0].options[0].label, "Keep")

    def test_the_input_must_be_a_json_object(self):
        for value in (None, [], "x", 5, 1.5, True, (), set(), [example()]):
            self.assertOnly(value, "", "wrong_type", msg=repr(value))

    def test_format(self):
        for value in (2, 0, "1", 1.0, True, None):
            data = example()
            data["format"] = value
            self.assertRefused(data, "format", msg=repr(value))
        data = example()
        del data["format"]
        self.assertRefused(data, "format", "missing")


class UnknownKeyTests(SchemaTestCase):
    def test_unknown_keys_refused_at_every_level(self):
        data = example()
        data["style"] = "x"
        data["fields"][0]["html"] = "x"
        data["questions"][0]["xml"] = "x"
        data["questions"][0]["options"][0]["style"] = "x"
        data["questions"][1]["visible_when"]["evil"] = "x"
        data["questions"][2]["scale_labels"]["x"] = "x"
        found = {(p.path, p.code) for p in problems_of(data)}
        self.assertEqual(
            found,
            {
                ("style", "unknown_key"),
                ("fields[0].html", "unknown_key"),
                ("questions[0].xml", "unknown_key"),
                ("questions[0].options[0].style", "unknown_key"),
                ("questions[1].visible_when.evil", "unknown_key"),
                ('questions[2].scale_labels["x"]', "unknown_key"),
            },
        )

    def test_unknown_keys_in_span_label_options(self):
        data = minimal()
        data["questions"].append(
            {
                "name": "ents",
                "title": "E",
                "type": "span_labels",
                "labels": [{"code": "a", "label": "A", "onclick": "x"}],
            }
        )
        self.assertOnly(data, "questions[1].labels[0].onclick", "unknown_key")

    def test_the_keys_that_smuggle_markup_are_all_refused(self):
        for key in (
            "style",
            "html",
            "xml",
            "label_config",
            "script",
            "onclick",
            "class",
            "id",
            "href",
            "src",
            "value",
        ):
            for where, path in (
                (lambda d: d, key),
                (lambda d: d["fields"][0], f"fields[0].{key}"),
                (lambda d: d["questions"][0], f"questions[0].{key}"),
                (
                    lambda d: d["questions"][0]["options"][0],
                    f"questions[0].options[0].{key}",
                ),
            ):
                data = minimal()
                where(data)[key] = "x"
                self.assertOnly(data, path, "unknown_key", msg=path)

    def test_a_hostile_key_never_reaches_a_path_or_a_message(self):
        data = minimal()
        data["<script>alert(1)</script>"] = 1
        data["a\x00b"] = 1
        data[5] = 1
        data["x" * 5000] = 1
        with self.assertRaises(SchemaError) as caught:
            parse_schema(data)
        text = str(caught.exception) + "".join(
            p.path + p.message for p in caught.exception.problems
        )
        self.assertNotIn("<", text)
        self.assertNotIn("\x00", text)
        self.assertLess(len(text), 2000)
        self.assertEqual(len(caught.exception.problems), 4)

    def test_server_managed_keys_are_refused_from_an_owner(self):
        data = minimal()
        data["questions"][0]["retired"] = True
        data["questions"][0]["options"][0]["deprecated"] = True
        found = {(p.path, p.code) for p in problems_of(data)}
        self.assertEqual(
            found,
            {
                ("questions[0].retired", "server_managed"),
                ("questions[0].options[0].deprecated", "server_managed"),
            },
        )
        for value in (
            False,
            None,
            0,
        ):  # even a harmless looking value: the key is not the owner's to send
            data = minimal()
            data["questions"][0]["retired"] = value
            self.assertRefused(
                data, "questions[0].retired", "server_managed", msg=repr(value)
            )

    def test_the_server_may_read_back_its_own_keys(self):
        data = example()
        data["questions"][0]["options"][0]["deprecated"] = True
        data["questions"][3]["retired"] = True
        schema = parse_schema(data, server_managed=True)
        self.assertTrue(schema.questions[0].options[0].deprecated)
        self.assertFalse(schema.questions[0].options[1].deprecated)
        self.assertTrue(schema.questions[3].retired)
        again = canonical_dict(schema)
        self.assertTrue(again["questions"][0]["options"][0]["deprecated"])
        self.assertTrue(again["questions"][3]["retired"])
        # and nothing else about the schema is relaxed
        data["questions"][0]["bogus"] = 1
        self.assertRefused(
            data, "questions[0].bogus", "unknown_key", server_managed=True
        )
        data = example()
        data["questions"][0]["retired"] = "yes"
        self.assertRefused(
            data, "questions[0].retired", "wrong_type", server_managed=True
        )


class NamePatternTests(SchemaTestCase):
    GOOD_NAMES = [
        "decision",
        "a",
        "a1",
        "a_b",
        "a" * 40,
        "q_x",
        "x1_2_3",
        "true",
        "false",
    ]
    BAD_NAMES = [
        "Decision",
        "1st",
        "_a",
        "a-b",
        "a b",
        "a" * 41,
        "নাম",
        "",
        "keep\n",
        "keep ",
        " keep",
        "k\u0435ep",  # a Cyrillic e
        "\uff4beep",  # a fullwidth k
        "a\u0663",  # an Arabic-Indic digit
        "a\u200d",
        "a.b",
        "a$b",
        "a<b",
        None,
        5,
        True,
        ["a"],
    ]

    def test_name_and_code_patterns(self):
        slots = {
            "field name": (
                lambda d, v: d["fields"][0].__setitem__("name", v),
                "fields[0].name",
            ),
            "question name": (
                lambda d, v: d["questions"][0].__setitem__("name", v),
                "questions[0].name",
            ),
            "option code": (
                lambda d, v: d["questions"][0]["options"][0].__setitem__("code", v),
                "questions[0].options[0].code",
            ),
        }
        for slot, (setter, path) in slots.items():
            for name in self.BAD_NAMES:
                data = minimal()
                setter(data, name)
                problems = [p for p in problems_of(data) if p.path == path]
                self.assertEqual(len(problems), 1, msg=f"{slot} <- {name!r}")
            for name in self.GOOD_NAMES:
                if slot == "option code" and name in ("true", "false"):
                    continue
                data = minimal()
                setter(data, name)
                if slot == "field name":
                    # the field name is also the default source; keep the question target in step
                    data["questions"][0].pop("target", None)
                self.assertEqual(
                    [p for p in problems_of(data) if p.path == path],
                    [],
                    msg=f"{slot} <- {name!r}",
                )

    def test_true_and_false_as_codes_are_refused(self):
        for word in ("true", "false"):
            data = minimal()
            data["questions"][0]["options"][0]["code"] = word
            self.assertOnly(data, "questions[0].options[0].code", "reserved", msg=word)
            data = minimal()
            data["questions"].append(
                {
                    "name": "e",
                    "title": "E",
                    "type": "span_labels",
                    "labels": [{"code": word, "label": "A"}],
                }
            )
            self.assertOnly(data, "questions[1].labels[0].code", "reserved", msg=word)

    def test_a_name_that_starts_with_q_is_accepted_as_written(self):
        # the generator adds the q_ prefix, so an owner's q_x becomes q_q_x; nothing collides
        data = minimal()
        data["questions"][0]["name"] = "q_x"
        data["fields"][0]["name"] = "f_text"
        self.assertValid(data)
        schema = parse_schema(data)
        self.assertEqual(schema.questions[0].name, "q_x")

    def test_source_pattern_allows_64_characters(self):
        for source, ok in (
            ("a" * 64, True),
            ("a" * 65, False),
            ("A", False),
            ("a-b", False),
            ("", False),
            ("a\n", False),
        ):
            data = minimal()
            data["fields"][0]["source"] = source
            problems = [p for p in problems_of(data) if p.path == "fields[0].source"]
            self.assertEqual(len(problems) == 0, ok, msg=repr(source))

    def test_names_are_unique(self):
        data = minimal()
        data["fields"].append({"name": "text", "title": "Again", "type": "text"})
        self.assertOnly(data, "fields[1].name", "duplicate")
        data = minimal()
        data["questions"].append(choice("ok", ["a", "b"]))
        self.assertOnly(data, "questions[1].name", "duplicate")
        # a field and a question may share a name: the generator prefixes them differently (f_ and q_)
        data = minimal()
        data["questions"].append(choice("text", ["a", "b"]))
        self.assertValid(data)

    def test_codes_are_unique_in_a_question_but_may_repeat_across_questions(self):
        data = minimal()
        data["questions"][0]["options"][1]["code"] = "yes"
        self.assertOnly(data, "questions[0].options[1].code", "duplicate")
        data = minimal()
        data["questions"].append(choice("second", ["yes", "no"]))
        self.assertValid(data)

    def test_the_same_source_may_be_shown_twice(self):
        data = minimal()
        data["fields"].append(
            {"name": "again", "title": "Again", "type": "metadata", "source": "text"}
        )
        self.assertValid(data)

    def test_source_defaults_to_the_name(self):
        data = minimal()
        data["fields"][0]["name"] = "body"
        self.assertEqual(parse_schema(data).fields[0].source, "body")


class TypeTests(SchemaTestCase):
    VALID = {
        "single_choice": lambda: choice("q", ["a", "b"]),
        "multi_choice": lambda: choice("q", ["a", "b"], "multi_choice"),
        "rating": lambda: {"name": "q", "title": "Q", "type": "rating"},
        "number": lambda: {"name": "q", "title": "Q", "type": "number"},
        "text": lambda: {"name": "q", "title": "Q", "type": "text"},
        "span_labels": lambda: {
            "name": "q",
            "title": "Q",
            "type": "span_labels",
            "labels": [{"code": "a", "label": "A"}],
        },
    }
    KEYS_OF = {
        "single_choice": {"options", "layout"},
        "multi_choice": {"options", "min_selected", "max_selected"},
        "rating": {"min", "max", "widget", "scale_labels"},
        "number": {"min", "max", "step", "integer"},
        "text": {"rows", "max_chars", "prefill_field", "placeholder"},
        "span_labels": {"labels", "multiple_labels_per_span", "max_spans"},
    }
    SAMPLE = {
        "options": [{"code": "a", "label": "A"}, {"code": "b", "label": "B"}],
        "layout": "radio",
        "min_selected": 1,
        "max_selected": 2,
        "min": 1,
        "max": 5,
        "widget": "scale",
        "scale_labels": {"1": "x"},
        "step": 1,
        "integer": True,
        "rows": 3,
        "max_chars": 100,
        "prefill_field": "text",
        "placeholder": "p",
        "labels": [{"code": "a", "label": "A"}],
        "multiple_labels_per_span": False,
        "max_spans": 10,
    }

    def schema_with(self, question):
        data = minimal()
        data["questions"] = [question]
        return data

    def test_every_type_parses_with_nothing_but_its_required_keys(self):
        for qtype, make in self.VALID.items():
            self.assertValid(self.schema_with(make()), msg=qtype)

    def test_types_and_type_specific_keys(self):
        for qtype, make in self.VALID.items():
            for other, keys in self.KEYS_OF.items():
                if other == qtype:
                    continue
                for key in keys:
                    if key in self.KEYS_OF[qtype]:
                        continue  # min and max belong to rating and to number
                    question = make()
                    question[key] = copy.deepcopy(self.SAMPLE[key])
                    self.assertOnly(
                        self.schema_with(question),
                        f"questions[0].{key}",
                        "wrong_type_key",
                        msg=f"{qtype} + {key}",
                    )

    def test_options_on_a_rating_is_refused(self):
        question = self.VALID["rating"]()
        question["options"] = [{"code": "a", "label": "A"}, {"code": "b", "label": "B"}]
        self.assertOnly(
            self.schema_with(question), "questions[0].options", "wrong_type_key"
        )

    def test_a_choice_question_needs_its_options(self):
        for qtype, key in (
            ("single_choice", "options"),
            ("multi_choice", "options"),
            ("span_labels", "labels"),
        ):
            question = self.VALID[qtype]()
            del question[key]
            self.assertOnly(
                self.schema_with(question), f"questions[0].{key}", "missing", msg=qtype
            )
            question[key] = []
            self.assertOnly(
                self.schema_with(question), f"questions[0].{key}", "too_few", msg=qtype
            )
            question[key] = "a,b"
            self.assertOnly(
                self.schema_with(question),
                f"questions[0].{key}",
                "wrong_type",
                msg=qtype,
            )

    def test_option_counts(self):
        one = choice("q", ["a"])
        self.assertOnly(self.schema_with(one), "questions[0].options", "too_few")
        self.assertValid(
            self.schema_with(choice("q", ["a"], "multi_choice"))
        )  # a lone option is allowed in a multi choice
        two = choice("q", ["a", "b"])
        self.assertValid(self.schema_with(two))

    def test_unknown_and_reserved_types(self):
        for value in (
            "ranking",
            "Text",
            "date",
            "",
            None,
            5,
            True,
            ["text"],
            "image_url",
            "audio_url",
            "text ",
        ):
            question = {"name": "q", "title": "Q", "type": value}
            self.assertOnly(
                self.schema_with(question),
                "questions[0].type",
                "not_allowed" if isinstance(value, str) else "wrong_type",
                msg=repr(value),
            )
        for value in ("image_url", "audio_url", "html", "Text", "", None, 5):
            data = minimal()
            data["fields"][0]["type"] = value
            self.assertRefused(data, "fields[0].type", msg=repr(value))

    def test_the_type_key_is_required(self):
        question = {"name": "q", "title": "Q"}
        self.assertRefused(self.schema_with(question), "questions[0].type", "missing")

    def test_enumerated_values(self):
        for qtype, key, bad in (
            ("single_choice", "layout", ["grid", "", "Radio", None, 5]),
            ("rating", "widget", ["slider", "", "Scale", None]),
        ):
            for value in bad:
                question = self.VALID[qtype]()
                question[key] = value
                self.assertRefused(
                    self.schema_with(question),
                    f"questions[0].{key}",
                    msg=f"{key}={value!r}",
                )
        for value in ("radio", "inline", "dropdown"):
            question = self.VALID["single_choice"]()
            question["layout"] = value
            self.assertValid(self.schema_with(question), msg=value)
        for value in ("symbol", "word"):
            data = minimal()
            data["fields"][0]["span_granularity"] = value
            self.assertValid(data, msg=value)
        for value in ("char", "", None, "Word"):
            data = minimal()
            data["fields"][0]["span_granularity"] = value
            self.assertRefused(data, "fields[0].span_granularity", msg=repr(value))

    def test_the_span_granularity_of_a_metadata_field_is_refused(self):
        data = example()
        data["fields"][1]["span_granularity"] = "word"
        self.assertRefused(data, "fields[1].span_granularity", "wrong_type_key")

    def test_strict_booleans(self):
        for key in ("required", "publishable"):
            for value in ("true", 1, 0, None, "yes", [], 1.0):
                data = minimal()
                data["questions"][0][key] = value
                self.assertOnly(
                    data, f"questions[0].{key}", "wrong_type", msg=f"{key}={value!r}"
                )
        for value in ("true", 1, None):
            data = minimal()
            data["fields"][0]["primary"] = value
            self.assertOnly(data, "fields[0].primary", "wrong_type", msg=repr(value))
        question = self.VALID["span_labels"]()
        question["multiple_labels_per_span"] = 1
        self.assertOnly(
            self.schema_with(question),
            "questions[0].multiple_labels_per_span",
            "wrong_type",
        )

    def test_option_colours(self):
        for colour in ("green", "red", "amber", "blue", "purple", "teal", "grey"):
            data = minimal()
            data["questions"][0]["options"][0]["colour"] = colour
            self.assertValid(data, msg=colour)
        for colour in (
            "#ff0000",
            "Green",
            "gray",
            "red; background:url(x)",
            "",
            5,
            "javascript:x",
        ):
            data = minimal()
            data["questions"][0]["options"][0]["colour"] = colour
            self.assertRefused(data, "questions[0].options[0].colour", msg=repr(colour))
        self.assertEqual(
            set(spec.PALETTE),
            {"green", "red", "amber", "blue", "purple", "teal", "grey"},
        )

    def test_defaults_per_type(self):
        data = minimal()
        data["questions"] = [self.VALID[t]() for t in self.VALID]
        for i, question in enumerate(data["questions"]):
            question["name"] = f"q{i}"
        canonical = canonical_dict(parse_schema(data))["questions"]
        by_type = {q["type"]: q for q in canonical}
        self.assertEqual(by_type["single_choice"]["layout"], "radio")
        self.assertEqual(
            (
                by_type["multi_choice"]["min_selected"],
                by_type["multi_choice"]["max_selected"],
            ),
            (0, None),
        )
        rating = by_type["rating"]
        self.assertEqual(
            (rating["min"], rating["max"], rating["widget"], rating["scale_labels"]),
            (1, 5, "scale", {}),
        )
        number = by_type["number"]
        self.assertEqual(
            (number["min"], number["max"], number["step"], number["integer"]),
            (None, None, None, False),
        )
        text = by_type["text"]
        self.assertEqual(
            (
                text["rows"],
                text["max_chars"],
                text["prefill_field"],
                text["placeholder"],
            ),
            (3, 2000, None, ""),
        )
        self.assertFalse(text["publishable"])  # a free comment can hold personal data
        span = by_type["span_labels"]
        self.assertEqual(
            (span["multiple_labels_per_span"], span["max_spans"]), (False, 100)
        )
        self.assertTrue(by_type["single_choice"]["publishable"])
        self.assertTrue(span["publishable"])

    def test_multi_choice_selection_limits(self):
        for kwargs, ok in (
            ({"min_selected": 0}, True),
            ({"min_selected": 2, "max_selected": 2}, True),
            ({"min_selected": 3}, True),  # all three
            ({"min_selected": 4}, False),  # more than the three options
            ({"max_selected": 3}, True),
            ({"max_selected": 4}, False),
            ({"max_selected": 0}, False),
            ({"min_selected": 2, "max_selected": 1}, False),
            ({"min_selected": -1}, False),
            ({"min_selected": True}, False),
            ({"min_selected": 1.0}, False),
            ({"max_selected": None}, True),
        ):
            question = choice("q", ["a", "b", "c"], "multi_choice", **kwargs)
            self.assertEqual(
                problems_of(self.schema_with(question)) == [], ok, msg=str(kwargs)
            )


class LimitTests(SchemaTestCase):
    def test_limits(self):
        # fields
        data = minimal()
        data["fields"] = [
            {"name": f"f{i}", "title": "F", "type": "text"} for i in range(20)
        ]
        self.assertValid(data, msg="20 fields")
        data["fields"].append({"name": "f20", "title": "F", "type": "text"})
        self.assertRefused(data, "fields", "too_many", msg="21 fields")
        data["fields"] = []
        self.assertRefused(data, "fields", "too_few", msg="no fields")
        # questions
        data = minimal()
        data["questions"] = [choice(f"q{i}", ["a", "b"]) for i in range(25)]
        self.assertValid(data, msg="25 questions")
        data["questions"].append(choice("q25", ["a", "b"]))
        self.assertRefused(data, "questions", "too_many", msg="26 questions")
        data["questions"] = []
        self.assertRefused(data, "questions", "too_few", msg="no questions")
        # options per question
        data = minimal()
        data["questions"] = [choice("q", [f"c{i}" for i in range(50)])]
        self.assertValid(data, msg="50 options")
        data["questions"] = [choice("q", [f"c{i}" for i in range(51)])]
        self.assertRefused(data, "questions[0].options", "too_many", msg="51 options")
        data["questions"] = [choice("q", [f"c{i}" for i in range(51)], "multi_choice")]
        self.assertRefused(
            data, "questions[0].options", "too_many", msg="51 options, multi"
        )
        data["questions"] = [
            {
                "name": "q",
                "title": "Q",
                "type": "span_labels",
                "labels": [{"code": f"c{i}", "label": f"L{i}"} for i in range(30)],
            }
        ]
        self.assertValid(data, msg="30 span labels")
        data["questions"][0]["labels"].append({"code": "c30", "label": "L30"})
        self.assertRefused(
            data, "questions[0].labels", "too_many", msg="31 span labels"
        )
        # options in total (choice options and span labels together)
        data = minimal()
        data["questions"] = [
            choice(f"q{i}", [f"c{j}" for j in range(50)]) for i in range(6)
        ]
        self.assertValid(data, msg="300 options in total")
        data["questions"].append(choice("q6", ["c0"], "multi_choice"))
        self.assertRefused(data, "questions", "too_many", msg="301 options in total")
        data["questions"][6] = {
            "name": "q6",
            "title": "Q",
            "type": "span_labels",
            "labels": [{"code": "a", "label": "A"}],
        }
        self.assertRefused(
            data, "questions", "too_many", msg="301 options, the last one a span label"
        )

    def test_37_hotkeys_are_refused_and_35_distinct_ones_accepted(self):
        # there are only 35 usable keys (a-z without u, and 0-9), so the "36 hotkeys" of the spec cannot be
        # reached: a 36th hotkey is always a duplicate. The count is therefore enforced by uniqueness.
        self.assertEqual(len(ALLOWED_HOTKEYS), 35)
        data = minimal()
        data["questions"] = []
        for i in range(5):
            options = [
                {
                    "code": f"c{j}",
                    "label": f"L{j}",
                    "hotkey": ALLOWED_HOTKEYS[i * 7 + j],
                }
                for j in range(7)
            ]
            data["questions"].append(
                {
                    "name": f"q{i}",
                    "title": "Q",
                    "type": "single_choice",
                    "options": options,
                }
            )
        self.assertValid(data, msg="35 distinct hotkeys")
        data["questions"].append(
            {
                "name": "extra",
                "title": "Q",
                "type": "single_choice",
                "options": [
                    {"code": "a", "label": "A", "hotkey": "a"},
                    {"code": "b", "label": "B", "hotkey": "b"},
                ],
            }
        )
        problems = problems_of(data)
        self.assertEqual(
            sorted(p.path for p in problems),
            ["questions[5].options[0].hotkey", "questions[5].options[1].hotkey"],
        )
        self.assertEqual({p.code for p in problems}, {"duplicate"})
        # exactly 37 hotkeys: the last two repeat the first two
        keys = (ALLOWED_HOTKEYS * 2)[:37]
        data["questions"] = [
            {
                "name": f"q{i}",
                "title": "Q",
                "type": "single_choice",
                "options": [
                    {"code": f"c{j}", "label": f"L{j}", "hotkey": key}
                    for j, key in enumerate(keys[i * 7 : i * 7 + 7])
                ],
            }
            for i in range(6)
        ]
        self.assertEqual(sum(len(q["options"]) for q in data["questions"]), 37)
        problems = problems_of(data)
        self.assertEqual(
            [(p.path, p.code) for p in problems],
            [
                ("questions[5].options[0].hotkey", "duplicate"),
                ("questions[5].options[1].hotkey", "duplicate"),
            ],
        )

    def test_scalar_limits(self):
        def with_question(question):
            data = minimal()
            data["questions"] = [question]
            return data

        text = {"name": "q", "title": "Q", "type": "text"}
        for key, good, bad in (
            ("max_chars", 20000, 20001),
            ("rows", 20, 21),
        ):
            self.assertValid(
                with_question(dict(text, **{key: good})), msg=f"{key}={good}"
            )
            self.assertRefused(
                with_question(dict(text, **{key: bad})),
                f"questions[0].{key}",
                "out_of_range",
                msg=key,
            )
        for key in ("max_chars", "rows"):
            for bad in (0, -1):
                self.assertRefused(
                    with_question(dict(text, **{key: bad})),
                    f"questions[0].{key}",
                    "out_of_range",
                )
        spans = {
            "name": "q",
            "title": "Q",
            "type": "span_labels",
            "labels": [{"code": "a", "label": "A"}],
        }
        self.assertValid(with_question(dict(spans, max_spans=500)))
        self.assertRefused(
            with_question(dict(spans, max_spans=501)),
            "questions[0].max_spans",
            "out_of_range",
        )
        self.assertRefused(
            with_question(dict(spans, max_spans=0)),
            "questions[0].max_spans",
            "out_of_range",
        )
        data = minimal()
        data["fields"][0]["max_display_chars"] = 100000
        self.assertValid(data)
        for bad in (100001, 0, -5):
            data["fields"][0]["max_display_chars"] = bad
            self.assertRefused(
                data, "fields[0].max_display_chars", "out_of_range", msg=str(bad)
            )
        rating = {"name": "q", "title": "Q", "type": "rating"}
        self.assertValid(with_question(dict(rating, max=10)))
        self.assertRefused(
            with_question(dict(rating, max=11)), "questions[0].max", "out_of_range"
        )
        number = {"name": "q", "title": "Q", "type": "number"}
        self.assertValid(with_question(dict(number, min=-1e9, max=1e9)))
        self.assertRefused(
            with_question(dict(number, min=1e10, max=2e10)),
            "questions[0].min",
            "out_of_range",
        )
        self.assertRefused(
            with_question(dict(number, max=1e10)), "questions[0].max", "out_of_range"
        )

    def test_any_of_limits(self):
        data = example()
        data["questions"][0]["options"] = [
            {"code": f"c{i}", "label": f"L{i}"} for i in range(12)
        ]
        data["questions"][1]["visible_when"]["any_of"] = [f"c{i}" for i in range(10)]
        self.assertValid(data)
        data["questions"][1]["visible_when"]["any_of"] = [f"c{i}" for i in range(11)]
        self.assertRefused(data, "questions[1].visible_when.any_of", "too_many")
        data["questions"][1]["visible_when"]["any_of"] = []
        self.assertRefused(data, "questions[1].visible_when.any_of", "too_few")

    def test_the_canonical_json_is_at_most_64_kib(self):
        def build(description_length):
            data = minimal()
            data["instructions"] = "i" * 4000
            data["questions"] = []
            for i in range(6):
                data["questions"].append(
                    {
                        "name": f"q{i}",
                        "title": "Q",
                        "type": "single_choice",
                        "options": [
                            {
                                "code": f"c{j}",
                                "label": ("l%d" % j) * 10,
                                "description": ("d" * description_length),
                            }
                            for j in range(50)
                        ],
                    }
                )
            return data

        # ... too big: 300 options with descriptions of 300 characters is about 130 KB
        problems = problems_of(build(300))
        self.assertEqual([(p.path, p.code) for p in problems], [("", "too_large")])
        # ... and a schema just under the limit is valid
        low, high = 0, 300
        while high - low > 1:
            middle = (low + high) // 2
            if problems_of(build(middle)) == []:
                low = middle
            else:
                high = middle
        size = len(canonical_json(parse_schema(build(low))).encode("utf-8"))
        self.assertLessEqual(size, 65536)
        self.assertGreater(size, 65000)
        # one more character per description crosses the line
        self.assertEqual([p.code for p in problems_of(build(low + 1))], ["too_large"])

    def test_exactly_64_kib_is_accepted_and_one_byte_more_is_refused(self):
        def build(instructions_length):
            data = minimal()
            data["instructions"] = "i" * instructions_length
            data["questions"] = [
                {
                    "name": f"q{i}",
                    "title": "Q",
                    "type": "single_choice",
                    "options": [
                        {
                            "code": f"c{j}",
                            "label": f"l{j}" * 10,
                            "description": "d" * 110,
                        }
                        for j in range(50)
                    ],
                }
                for i in range(6)
            ]
            return data

        # one character of instructions is one byte: binary search to the exact byte
        low, high = 0, 4000
        self.assertEqual(problems_of(build(low)), [])
        self.assertNotEqual(problems_of(build(high)), [])
        while high - low > 1:
            middle = (low + high) // 2
            if problems_of(build(middle)) == []:
                low = middle
            else:
                high = middle
        exact = low
        self.assertEqual(
            len(canonical_json(parse_schema(build(exact))).encode("utf-8")), 65536
        )
        self.assertEqual([p.code for p in problems_of(build(exact + 1))], ["too_large"])

    def test_an_object_with_absurdly_many_keys_is_refused_unread(self):
        data = minimal()
        data.update({f"k{i}": 1 for i in range(100000)})
        started = time.perf_counter()
        problems = problems_of(data)
        self.assertLess(time.perf_counter() - started, 1.0)
        self.assertEqual([(p.path, p.code) for p in problems], [("", "too_many")])
        # a legal object is far below the cap
        data = minimal()
        data["questions"][0].update({f"k{i}": 1 for i in range(60)})  # 4 keys + 60 = 64
        with self.assertRaises(SchemaError) as caught:
            parse_schema(data)
        self.assertEqual({p.code for p in caught.exception.problems}, {"unknown_key"})
        self.assertEqual(caught.exception.total, 60)
        data["questions"][0]["one_more"] = 1
        self.assertEqual(
            [(p.path, p.code) for p in problems_of(data)],
            [("questions[0]", "too_many")],
        )

    def test_the_limit_counts_bytes_not_characters(self):
        # Bengali letters are three bytes each in UTF-8: 21,000 of them are over 64 KiB although they are few characters
        data = minimal()
        data["instructions"] = "ক" * 4000
        data["fields"] = [
            {
                "name": f"f{i}",
                "title": "ক" * 120,
                "type": "text",
                "description": "ক" * 500,
            }
            for i in range(20)
        ]
        data["questions"] = [
            {
                "name": f"q{i}",
                "title": "ক" * 200,
                "type": "text",
                "description": "ক" * 500,
            }
            for i in range(25)
        ]
        # 4000 + 20 * 620 + 25 * 700 characters = 33,900 characters = 101,700 bytes
        self.assertEqual([p.code for p in problems_of(data)], ["too_large"])

    def test_a_huge_input_is_refused_before_it_is_walked(self):
        data = minimal()
        data["fields"] = [{"name": "f", "title": "F", "type": "text"}] * 500000
        started = time.perf_counter()
        problems = problems_of(data)
        self.assertLess(time.perf_counter() - started, 1.0)
        self.assertIn(("fields", "too_many"), [(p.path, p.code) for p in problems])
        data = minimal()
        data["questions"][0]["options"] = [{"code": "a", "label": "A"}] * 500000
        started = time.perf_counter()
        problems = problems_of(data)
        self.assertLess(time.perf_counter() - started, 1.0)
        self.assertIn(
            ("questions[0].options", "too_many"), [(p.path, p.code) for p in problems]
        )


class HotkeyTests(SchemaTestCase):
    def with_hotkeys(self, *keys):
        data = minimal()
        data["questions"][0]["options"] = [
            {"code": f"c{i}", "label": f"L{i}", "hotkey": key}
            for i, key in enumerate(keys)
        ]
        return data

    def test_hotkeys(self):
        self.assertValid(self.with_hotkeys("k", "d"))
        self.assertValid(self.with_hotkeys("1", "0"))
        self.assertValid(self.with_hotkeys(None, None))
        self.assertRefused(
            self.with_hotkeys("u", "d"), "questions[0].options[0].hotkey", "reserved"
        )
        self.assertRefused(
            self.with_hotkeys("k", "K"), "questions[0].options[1].hotkey", "pattern"
        )
        self.assertRefused(
            self.with_hotkeys("kk", "d"), "questions[0].options[0].hotkey", "pattern"
        )
        self.assertRefused(
            self.with_hotkeys("", "d"), "questions[0].options[0].hotkey", "pattern"
        )
        self.assertRefused(
            self.with_hotkeys("k\n", "d"), "questions[0].options[0].hotkey", "pattern"
        )
        self.assertRefused(
            self.with_hotkeys("\xdf", "d"), "questions[0].options[0].hotkey", "pattern"
        )
        self.assertRefused(
            self.with_hotkeys("\u0663", "d"),
            "questions[0].options[0].hotkey",
            "pattern",
        )
        self.assertRefused(
            self.with_hotkeys("-", "d"), "questions[0].options[0].hotkey", "pattern"
        )
        self.assertRefused(
            self.with_hotkeys(" ", "d"), "questions[0].options[0].hotkey", "pattern"
        )
        self.assertRefused(
            self.with_hotkeys(5, "d"), "questions[0].options[0].hotkey", "wrong_type"
        )
        self.assertRefused(
            self.with_hotkeys(True, "d"), "questions[0].options[0].hotkey", "wrong_type"
        )
        for chord in ("ctrl+enter", "enter", "escape", "backspace", "ctrl+z"):
            self.assertRefused(
                self.with_hotkeys(chord, "d"),
                "questions[0].options[0].hotkey",
                "pattern",
                msg=chord,
            )

    def test_duplicate_hotkeys_across_questions_are_refused(self):
        data = minimal()
        data["questions"][0]["options"][0]["hotkey"] = "k"
        data["questions"].append(choice("second", ["a", "b"]))
        data["questions"][1]["options"][1]["hotkey"] = "k"
        self.assertOnly(data, "questions[1].options[1].hotkey", "duplicate")

    def test_span_labels_share_the_hotkey_namespace(self):
        data = minimal()
        data["questions"][0]["options"][0]["hotkey"] = "p"
        data["questions"].append(
            {
                "name": "ents",
                "title": "E",
                "type": "span_labels",
                "labels": [{"code": "a", "label": "A", "hotkey": "p"}],
            }
        )
        self.assertOnly(data, "questions[1].labels[0].hotkey", "duplicate")


class PrimaryFieldTests(SchemaTestCase):
    def test_primary_field(self):
        # none given: the first text field (not the first field)
        data = minimal()
        data["fields"] = [
            {"name": "url", "title": "U", "type": "metadata"},
            {"name": "body", "title": "B", "type": "long_text"},
            {"name": "other", "title": "O", "type": "text"},
        ]
        schema = parse_schema(data)
        self.assertEqual([f.primary for f in schema.fields], [False, True, False])
        self.assertEqual(schema.questions[0].target, "body")
        # explicit primary
        data["fields"][2]["primary"] = True
        schema = parse_schema(data)
        self.assertEqual([f.primary for f in schema.fields], [False, False, True])
        self.assertEqual(schema.questions[0].target, "other")
        # two primaries
        data["fields"][1]["primary"] = True
        self.assertRefused(data, "fields[2].primary", "multiple_primary")
        # a metadata primary
        data = minimal()
        data["fields"] = [
            {"name": "url", "title": "U", "type": "metadata", "primary": True},
            {"name": "body", "title": "B", "type": "text"},
        ]
        self.assertRefused(data, "fields[0].primary", "primary_not_text")
        # no text field at all
        data = minimal()
        data["fields"] = [{"name": "url", "title": "U", "type": "metadata"}]
        self.assertRefused(data, "fields", "no_text_field")
        # an explicit primary: false on the first text field does not stop the default from choosing it
        data = minimal()
        data["fields"][0]["primary"] = False
        self.assertEqual(parse_schema(data).fields[0].primary, True)


class TargetAndPrefillTests(SchemaTestCase):
    def two_fields(self):
        data = minimal()
        data["fields"] = [
            {"name": "text", "title": "T", "type": "text"},
            {"name": "url", "title": "U", "type": "metadata"},
            {"name": "translation", "title": "Tr", "type": "long_text"},
        ]
        return data

    def test_target_and_prefill(self):
        data = self.two_fields()
        data["questions"][0]["target"] = "translation"
        self.assertEqual(parse_schema(data).questions[0].target, "translation")
        data["questions"][0]["target"] = "nope"
        self.assertRefused(data, "questions[0].target", "unknown_reference")
        # a metadata field is shown in a Header, which a question cannot point at
        data["questions"][0]["target"] = "url"
        self.assertRefused(data, "questions[0].target", "bad_reference")
        data["questions"][0]["target"] = 5
        self.assertRefused(data, "questions[0].target", "wrong_type")

    def test_span_labels_on_a_metadata_field_is_refused(self):
        data = self.two_fields()
        data["questions"] = [
            {
                "name": "ents",
                "title": "E",
                "type": "span_labels",
                "target": "url",
                "labels": [{"code": "a", "label": "A"}],
            }
        ]
        self.assertOnly(data, "questions[0].target", "bad_reference")
        data["questions"][0]["target"] = "translation"
        self.assertValid(data)

    def test_prefill_from_a_metadata_field_is_refused(self):
        data = self.two_fields()
        data["questions"] = [
            {"name": "fix", "title": "F", "type": "text", "prefill_field": "url"},
        ]
        self.assertOnly(data, "questions[0].prefill_field", "bad_reference")
        data["questions"][0]["prefill_field"] = "nope"
        self.assertOnly(data, "questions[0].prefill_field", "unknown_reference")
        data["questions"][0]["prefill_field"] = "translation"
        schema = parse_schema(data)
        self.assertEqual(schema.questions[0].prefill_field, "translation")
        self.assertTrue(
            schema.questions[0].publishable
        )  # edited text of a record is publishable by default
        data["questions"][0]["prefill_field"] = 7
        self.assertOnly(data, "questions[0].prefill_field", "wrong_type")
        data["questions"][0]["prefill_field"] = None
        self.assertValid(data)


class VisibleWhenTests(SchemaTestCase):
    def schema(self):
        data = minimal()
        data["questions"] = [
            choice("first", ["a", "b", "c"]),
            choice("second", ["x", "y"], "multi_choice"),
            {"name": "third", "title": "T", "type": "text"},
        ]
        return data

    def test_visible_when(self):
        data = self.schema()
        data["questions"][2]["visible_when"] = {
            "question": "first",
            "any_of": ["a", "c"],
        }
        self.assertValid(data)
        data["questions"][2]["visible_when"] = {"question": "second", "any_of": ["x"]}
        self.assertValid(data)
        data["questions"][2]["visible_when"] = None
        self.assertValid(data)

    def test_a_later_or_same_question_as_source_is_refused(self):
        data = self.schema()
        data["questions"][0]["visible_when"] = {"question": "second", "any_of": ["x"]}
        self.assertOnly(data, "questions[0].visible_when.question", "bad_reference")
        data = self.schema()
        data["questions"][1]["visible_when"] = {"question": "second", "any_of": ["x"]}
        self.assertOnly(data, "questions[1].visible_when.question", "bad_reference")

    def test_the_source_must_be_a_choice_question(self):
        data = self.schema()
        data["questions"].insert(0, {"name": "free", "title": "F", "type": "text"})
        data["questions"][3]["visible_when"] = {"question": "free", "any_of": ["a"]}
        self.assertOnly(data, "questions[3].visible_when.question", "bad_reference")
        for qtype, extra in (
            ("rating", {}),
            ("number", {}),
            ("span_labels", {"labels": [{"code": "a", "label": "A"}]}),
        ):
            data = self.schema()
            data["questions"].insert(
                0, dict({"name": "src", "title": "S", "type": qtype}, **extra)
            )
            data["questions"][3]["visible_when"] = {"question": "src", "any_of": ["a"]}
            self.assertOnly(
                data, "questions[3].visible_when.question", "bad_reference", msg=qtype
            )

    def test_a_conditional_source_is_refused_depth_is_one(self):
        data = self.schema()
        data["questions"][1]["visible_when"] = {"question": "first", "any_of": ["a"]}
        data["questions"][2]["visible_when"] = {"question": "second", "any_of": ["x"]}
        self.assertOnly(data, "questions[2].visible_when.question", "bad_reference")

    def test_unknown_question_and_code(self):
        data = self.schema()
        data["questions"][2]["visible_when"] = {"question": "nope", "any_of": ["a"]}
        self.assertOnly(data, "questions[2].visible_when.question", "unknown_reference")
        data["questions"][2]["visible_when"] = {
            "question": "first",
            "any_of": ["a", "zzz"],
        }
        self.assertOnly(
            data, "questions[2].visible_when.any_of[1]", "unknown_reference"
        )
        # a code of ANOTHER question
        data["questions"][2]["visible_when"] = {"question": "first", "any_of": ["x"]}
        self.assertOnly(
            data, "questions[2].visible_when.any_of[0]", "unknown_reference"
        )
        # a label is not a code
        data["questions"][2]["visible_when"] = {"question": "first", "any_of": ["A"]}
        self.assertOnly(
            data, "questions[2].visible_when.any_of[0]", "unknown_reference"
        )

    def test_any_of_must_be_a_list_of_distinct_codes(self):
        data = self.schema()
        for value, code in (
            ([], "too_few"),
            (["a", "a"], "duplicate"),
            ("a", "wrong_type"),
            (None, "wrong_type"),
            ([["a"]], "wrong_type"),
            ([5], "wrong_type"),
            ([None], "wrong_type"),
            ([{"a": 1}], "wrong_type"),
        ):
            data["questions"][2]["visible_when"] = {
                "question": "first",
                "any_of": value,
            }
            problems = problems_of(data)
            self.assertIn(code, [p.code for p in problems], msg=repr(value))
            self.assertTrue(
                all(
                    p.path.startswith("questions[2].visible_when.any_of")
                    for p in problems
                ),
                msg=repr(value),
            )

    def test_the_condition_object(self):
        data = self.schema()
        for value in ("first", ["first"], 5, True):
            data["questions"][2]["visible_when"] = value
            self.assertOnly(
                data, "questions[2].visible_when", "wrong_type", msg=repr(value)
            )
        data["questions"][2]["visible_when"] = {"question": "first"}
        self.assertOnly(data, "questions[2].visible_when.any_of", "missing")
        data["questions"][2]["visible_when"] = {"any_of": ["a"]}
        self.assertOnly(data, "questions[2].visible_when.question", "missing")
        data["questions"][2]["visible_when"] = {"question": 5, "any_of": ["a"]}
        self.assertRefused(data, "questions[2].visible_when.question", "wrong_type")

    def test_a_deprecated_code_cannot_drive_a_condition(self):
        data = self.schema()
        data["questions"][0]["options"][1]["deprecated"] = True
        data["questions"][2]["visible_when"] = {
            "question": "first",
            "any_of": ["a", "b"],
        }
        self.assertOnly(
            data,
            "questions[2].visible_when.any_of[1]",
            "unknown_reference",
            server_managed=True,
        )
        data["questions"][2]["visible_when"] = {"question": "first", "any_of": ["a"]}
        self.assertValid(data, server_managed=True)

    def test_a_retired_question_cannot_drive_a_condition(self):
        data = self.schema()
        data["questions"][0]["retired"] = True
        data["questions"][2]["visible_when"] = {"question": "first", "any_of": ["a"]}
        self.assertOnly(
            data,
            "questions[2].visible_when.question",
            "bad_reference",
            server_managed=True,
        )

    def test_a_retired_questions_condition_keeps_what_has_been_taken_out(self):
        # a stored schema only: the condition says which old answers count (P1-5a)
        data = self.schema()
        data["questions"][0]["retired"] = True
        data["questions"][0]["options"][1]["deprecated"] = True
        data["questions"][2]["retired"] = True
        data["questions"][2]["visible_when"] = {
            "question": "first",
            "any_of": ["a", "b"],
        }
        self.assertValid(data, server_managed=True)
        # also when the source has since been moved behind it
        data["questions"].append(data["questions"].pop(0))
        self.assertValid(data, server_managed=True)
        # but never a code the source has not got
        data["questions"][1]["visible_when"]["any_of"] = ["zzz"]
        self.assertOnly(
            data,
            "questions[1].visible_when.any_of[0]",
            "unknown_reference",
            server_managed=True,
        )

    def test_a_label_equal_to_another_options_code_is_refused(self):
        # Label Studio matches `whenChoiceValue` against the displayed label as well as the alias (P0-1)
        data = self.schema()
        data["questions"][0]["options"][1][
            "label"
        ] = "a"  # option b is labelled with the code of option a
        self.assertOnly(data, "questions[0].options[1].label", "ambiguous_label")
        # a label equal to its own code is fine
        data = self.schema()
        data["questions"][0]["options"][0]["label"] = "a"
        self.assertValid(data)
        # the same rule for span labels and multi choices
        data = self.schema()
        data["questions"][1]["options"][1]["label"] = "x"
        self.assertOnly(data, "questions[1].options[1].label", "ambiguous_label")
        data = self.schema()
        data["questions"].append(
            {
                "name": "ents",
                "title": "E",
                "type": "span_labels",
                "labels": [{"code": "p", "label": "P"}, {"code": "q", "label": "p"}],
            }
        )
        self.assertOnly(data, "questions[3].labels[1].label", "ambiguous_label")
        # another question's code is no problem: the match is only inside one Choices tag
        data = self.schema()
        data["questions"][0]["options"][1]["label"] = "x"
        self.assertValid(data)

    def test_duplicate_labels_are_refused_also_when_they_differ_only_in_case(self):
        data = self.schema()
        data["questions"][0]["options"][1]["label"] = "A"
        self.assertOnly(data, "questions[0].options[1].label", "duplicate")
        data["questions"][0]["options"][1][
            "label"
        ] = "a "  # trailing space: the string rules refuse it first
        self.assertOnly(data, "questions[0].options[1].label", "edge_space")
        data = self.schema()
        data["questions"][0]["options"][0]["label"] = "Same"
        data["questions"][0]["options"][1]["label"] = "Same"
        self.assertOnly(data, "questions[0].options[1].label", "duplicate")
        data["questions"][0]["options"][1]["label"] = "SAME"
        self.assertOnly(data, "questions[0].options[1].label", "duplicate")
        # the same label in two different questions is normal
        data = self.schema()
        data["questions"][0]["options"][0]["label"] = "Yes"
        data["questions"][1]["options"][0]["label"] = "Yes"
        self.assertValid(data)


class RatingRuleTests(SchemaTestCase):
    def rating(self, **kwargs):
        data = minimal()
        data["questions"] = [
            dict({"name": "r", "title": "R", "type": "rating"}, **kwargs)
        ]
        return data

    def test_rating_rules(self):
        self.assertValid(self.rating())
        self.assertValid(self.rating(min=0, max=10))
        self.assertValid(self.rating(min=1, max=2))
        self.assertValid(self.rating(min=1, max=5, widget="stars"))
        for kwargs, path, code in (
            ({"min": 2}, "questions[0].min", "not_allowed"),
            ({"min": -1}, "questions[0].min", "not_allowed"),
            ({"min": True}, "questions[0].min", "wrong_type"),
            ({"min": 1.0}, "questions[0].min", "wrong_type"),
            ({"min": "1"}, "questions[0].min", "wrong_type"),
            ({"max": 1}, "questions[0].max", "out_of_range"),
            ({"max": 11}, "questions[0].max", "out_of_range"),
            ({"max": 5.5}, "questions[0].max", "wrong_type"),
            ({"max": True}, "questions[0].max", "wrong_type"),
            ({"min": 0, "max": 1}, "questions[0].max", "out_of_range"),
            ({"min": 0, "widget": "stars"}, "questions[0].widget", "not_allowed"),
            (
                {"widget": "stars", "scale_labels": {"1": "x"}},
                "questions[0].scale_labels",
                "not_allowed",
            ),
        ):
            self.assertRefused(self.rating(**kwargs), path, code, msg=str(kwargs))

    def test_more_scale_labels_than_levels_are_refused_unread(self):
        labels = {str(level): "x" for level in range(12)}
        self.assertOnly(
            self.rating(min=0, max=10, scale_labels=labels),
            "questions[0].scale_labels",
            "too_many",
        )
        labels = {str(level): "x" for level in range(11)}
        self.assertValid(self.rating(min=0, max=10, scale_labels=labels))

    def test_scale_labels(self):
        self.assertValid(self.rating(scale_labels={"1": "a", "5": "b"}))
        self.assertValid(self.rating(min=0, max=3, scale_labels={"0": "none"}))
        self.assertValid(self.rating(scale_labels={}))
        self.assertValid(self.rating(scale_labels={"3": ""}))
        for key, code in (
            ("0", "out_of_range"),
            ("6", "out_of_range"),
            ("-1", "unknown_key"),
            ("01", "unknown_key"),
            ("1.0", "unknown_key"),
            ("x", "unknown_key"),
            ("", "unknown_key"),
            (" 1", "unknown_key"),
            ("1\n", "unknown_key"),
            ("\u0663", "unknown_key"),
            ("10", "out_of_range"),
        ):
            data = self.rating(scale_labels={key: "x"})
            problems = problems_of(data)
            self.assertEqual(len(problems), 1, msg=repr(key))
            self.assertEqual(problems[0].code, code, msg=repr(key))
            self.assertTrue(
                problems[0].path.startswith("questions[0].scale_labels"), msg=repr(key)
            )
        for value in ("x", ["a"], 5, True):
            self.assertRefused(
                self.rating(scale_labels=value),
                "questions[0].scale_labels",
                "wrong_type",
            )
        for value in (None, 5, ["a"], {"a": "b"}, True):
            self.assertRefused(
                self.rating(scale_labels={"1": value}),
                'questions[0].scale_labels["1"]',
                "wrong_type",
                msg=repr(value),
            )


class NumberRuleTests(SchemaTestCase):
    def number(self, **kwargs):
        data = minimal()
        data["questions"] = [
            dict({"name": "n", "title": "N", "type": "number"}, **kwargs)
        ]
        return data

    def test_number_rules(self):
        self.assertValid(self.number())
        self.assertValid(self.number(min=0, max=100, step=0.5))
        self.assertValid(self.number(min=-1e9, max=1e9))
        self.assertValid(self.number(min=0.001, max=0.002, step=0.001))
        self.assertValid(self.number(min=0, max=10, integer=True, step=1))
        for kwargs, path, code in (
            ({"min": True}, "questions[0].min", "wrong_type"),
            ({"max": False}, "questions[0].max", "wrong_type"),
            ({"step": True}, "questions[0].step", "wrong_type"),
            ({"min": "1"}, "questions[0].min", "wrong_type"),
            ({"min": [1]}, "questions[0].min", "wrong_type"),
            ({"min": float("nan")}, "questions[0].min", "not_finite"),
            ({"max": float("inf")}, "questions[0].max", "not_finite"),
            ({"min": float("-inf")}, "questions[0].min", "not_finite"),
            ({"step": float("nan")}, "questions[0].step", "not_finite"),
            ({"min": 5, "max": 1}, "questions[0].max", "out_of_range"),
            ({"min": 1e10}, "questions[0].min", "out_of_range"),
            ({"max": -1e10}, "questions[0].max", "out_of_range"),
            ({"min": 10**400}, "questions[0].min", "out_of_range"),
            ({"max": -(10**400)}, "questions[0].max", "out_of_range"),
            ({"min": 0.0001}, "questions[0].min", "too_precise"),
            ({"max": 1.23456}, "questions[0].max", "too_precise"),
            ({"step": 0}, "questions[0].step", "out_of_range"),
            ({"step": -1}, "questions[0].step", "out_of_range"),
            ({"step": 1e10}, "questions[0].step", "out_of_range"),
            ({"integer": 1}, "questions[0].integer", "wrong_type"),
            ({"integer": True, "min": 0.5}, "questions[0].min", "not_integer"),
            ({"integer": True, "step": 0.5}, "questions[0].step", "not_integer"),
        ):
            self.assertRefused(self.number(**kwargs), path, code, msg=str(kwargs))

    def test_an_integral_float_is_an_integer_in_the_canonical_form(self):
        canonical = canonical_dict(
            parse_schema(self.number(min=1.0, max=10.0, step=1.0))
        )["questions"][0]
        self.assertEqual(
            (canonical["min"], canonical["max"], canonical["step"]), (1, 10, 1)
        )
        self.assertIs(type(canonical["min"]), int)
        self.assertEqual(
            canonical_json(parse_schema(self.number(min=1.0, max=2.5))),
            canonical_json(parse_schema(self.number(min=1, max=2.5))),
        )

    def test_a_huge_integer_never_overflows(self):
        for value in (10**400, -(10**400), 10**10000):
            problems = problems_of(self.number(min=value))
            self.assertEqual(
                [(p.path, p.code) for p in problems],
                [("questions[0].min", "out_of_range")],
            )


class CollectionTests(SchemaTestCase):
    def test_all_problems_collected_with_paths(self):
        data = example()
        data["title"] = "x" * 121  # 1
        data["fields"][1]["name"] = "Url"  # 2
        data["questions"][0]["options"][0]["hotkey"] = "u"  # 3
        data["questions"][2]["type"] = "ranking"  # 4
        data["questions"][3]["rows"] = 99  # 5
        problems = problems_of(data)
        self.assertEqual(
            sorted((p.path, p.code) for p in problems),
            sorted(
                [
                    ("title", "too_long"),
                    ("fields[1].name", "pattern"),
                    ("questions[0].options[0].hotkey", "reserved"),
                    ("questions[2].type", "not_allowed"),
                    ("questions[3].rows", "out_of_range"),
                ]
            ),
        )
        for problem in problems:
            self.assertIsInstance(problem, Problem)
            self.assertTrue(problem.message)

    def test_a_problem_in_every_option_is_reported_for_every_option(self):
        data = minimal()
        data["questions"][0]["options"] = [
            {"code": f"c{i}", "label": "<b>"} for i in range(5)
        ]
        paths = [p.path for p in problems_of(data)]
        self.assertEqual(paths, [f"questions[0].options[{i}].label" for i in range(5)])

    def test_the_list_is_capped_and_counts_the_rest(self):
        data = minimal()
        data["questions"][0]["options"] = [
            {"code": f"c{i}", "label": "<b>"} for i in range(50)
        ]
        data["fields"] = [
            {"name": f"F{i}", "title": "F", "type": "text"} for i in range(20)
        ]
        with self.assertRaises(SchemaError) as caught:
            parse_schema(data)
        error = caught.exception
        self.assertEqual(MAX_PROBLEMS, 50)
        self.assertEqual(len(error.problems), 50)
        self.assertEqual(error.more, 20)
        self.assertIn("and 20 more", str(error))
        self.assertEqual(error.total, 70)
        # the first ones come first, in document order
        self.assertEqual(error.problems[0].path, "fields[0].name")

    def test_a_schema_error_is_a_value_error_with_a_readable_text(self):
        with self.assertRaises(ValueError) as caught:
            parse_schema({"format": 1})
        text = str(caught.exception)
        self.assertIn("title", text)
        self.assertIn("fields", text)

    def test_wrong_json_types_never_raise_type_errors(self):
        junk = [
            None,
            True,
            False,
            0,
            1,
            -1,
            1.5,
            float("nan"),
            float("inf"),
            10**400,
            "",
            "x",
            [],
            [[]],
            [None],
            ["x"],
            {},
            {"a": {}},
            {"a": [1, 2]},
        ]
        deep = {}
        for _ in range(50):
            deep = {"a": deep}
        junk.append(deep)
        junk.append([deep])

        def locations(node, path=()):
            yield path
            if isinstance(node, dict):
                for key, child in node.items():
                    yield from locations(child, path + (key,))
            elif isinstance(node, list):
                for index, child in enumerate(node):
                    yield from locations(child, path + (index,))

        def set_at(root, path, value):
            node = root
            for key in path[:-1]:
                node = node[key]
            node[path[-1]] = value

        def delete_at(root, path):
            node = root
            for key in path[:-1]:
                node = node[key]
            del node[path[-1]]

        checked = 0
        for path in locations(SPEC_EXAMPLE):
            for value in junk:
                data = example()
                if path:
                    set_at(data, path, copy.deepcopy(value))
                else:
                    data = copy.deepcopy(value)
                try:
                    parse_schema(data)
                except SchemaError as error:
                    self.assertTrue(error.problems, msg=f"{path} <- {value!r}")
                checked += 1
            if path and isinstance(path[-1], str):
                data = example()
                delete_at(data, path)
                try:
                    parse_schema(data)
                except SchemaError:
                    pass
                checked += 1
        self.assertGreater(checked, 1500)

    def test_absurdly_deep_input_is_refused_without_recursion(self):
        for depth in (50, 100000):
            deep = {}
            for _ in range(depth):
                deep = {"a": deep}
            for where in ("title", "scale_label", "option_description", "top", "list"):
                data = example()
                if where == "title":
                    data["title"] = deep
                elif where == "scale_label":
                    data["questions"][2]["scale_labels"]["1"] = deep
                elif where == "option_description":
                    data["questions"][0]["options"][0]["description"] = [deep]
                elif where == "top":
                    data["extra"] = deep
                else:
                    data["fields"] = [deep]
                try:
                    parse_schema(data)
                except SchemaError:
                    pass
                else:
                    self.fail(f"{where} at depth {depth} was accepted")
            del deep


class CanonicalFormTests(SchemaTestCase):
    def test_canonical_form_is_stable(self):
        base = parse_schema(example())
        digest = schema_sha256(base)
        self.assertRegex(digest, r"^[0-9a-f]{64}$")

        def reorder(node, rng):
            if isinstance(node, dict):
                keys = list(node)
                rng.shuffle(keys)
                return {key: reorder(node[key], rng) for key in keys}
            if isinstance(node, list):
                return [reorder(item, rng) for item in node]
            return node

        import unicodedata

        def decompose(node):
            if isinstance(node, dict):
                return {key: decompose(value) for key, value in node.items()}
            if isinstance(node, list):
                return [decompose(item) for item in node]
            if isinstance(node, str):
                return unicodedata.normalize("NFD", node)
            return node

        rng = random.Random(7)
        for _ in range(5):
            data = decompose(reorder(example(), rng))
            self.assertEqual(schema_sha256(parse_schema(data)), digest)
        # the Bengali and accented parts really change under NFD, so the test is not vacuous
        data = example()
        data["title"] = "Caf\u00e9 \u09cb"
        data2 = example()
        data2["title"] = unicodedata.normalize("NFD", "Caf\u00e9 \u09cb")
        self.assertNotEqual(data2["title"], data["title"])
        self.assertEqual(
            schema_sha256(parse_schema(data)), schema_sha256(parse_schema(data2))
        )

    def test_spelling_out_the_defaults_gives_the_same_hash(self):
        short = minimal()
        spelled = canonical_dict(parse_schema(minimal()))
        self.assertEqual(
            schema_sha256(parse_schema(short)), schema_sha256(parse_schema(spelled))
        )

    def test_the_canonical_dict_parses_back_to_an_equal_schema(self):
        for data in (example(), minimal()):
            schema = parse_schema(data)
            again = parse_schema(canonical_dict(schema))
            self.assertEqual(again, schema)
            self.assertEqual(canonical_dict(again), canonical_dict(schema))

    def test_a_different_schema_has_a_different_hash(self):
        a = example()
        b = example()
        b["questions"][0]["options"][0]["label"] = "Keeps"
        self.assertNotEqual(
            schema_sha256(parse_schema(a)), schema_sha256(parse_schema(b))
        )
        c = example()
        c["questions"][0]["required"] = False
        self.assertNotEqual(
            schema_sha256(parse_schema(a)), schema_sha256(parse_schema(c))
        )

    def test_the_canonical_json_text(self):
        expected = (
            '{"format":1,"title":"T","instructions":"","fields":[{"name":"text","title":"Doc","type":"text",'
            '"source":"text","primary":true,"max_display_chars":20000,"span_granularity":"symbol","description":""}],'
            '"questions":[{"name":"ok","title":"OK?","description":"","type":"single_choice","required":false,'
            '"target":"text","visible_when":null,"publishable":true,"options":['
            '{"code":"yes","label":"Yes","description":"","hotkey":null,"colour":null},'
            '{"code":"no","label":"No","description":"","hotkey":null,"colour":null}],"layout":"radio"}]}'
        )
        self.assertEqual(canonical_json(parse_schema(minimal())), expected)
        self.assertEqual(
            list(json.loads(expected)),
            ["format", "title", "instructions", "fields", "questions"],
        )

    def test_non_ascii_text_is_not_escaped_in_the_canonical_json(self):
        data = minimal()
        data["title"] = "বাংলা 😀"
        text = canonical_json(parse_schema(data))
        self.assertIn("বাংলা 😀", text)
        self.assertNotIn("\\u", text)

    def test_the_hash_is_the_sha256_of_the_utf8_canonical_json(self):
        import hashlib

        schema = parse_schema(example())
        self.assertEqual(
            schema_sha256(schema),
            hashlib.sha256(canonical_json(schema).encode("utf-8")).hexdigest(),
        )

    def test_the_canonical_key_order_of_every_level(self):
        canonical = canonical_dict(parse_schema(example()))
        self.assertEqual(
            list(canonical), ["format", "title", "instructions", "fields", "questions"]
        )
        self.assertEqual(
            list(canonical["fields"][0]),
            [
                "name",
                "title",
                "type",
                "source",
                "primary",
                "max_display_chars",
                "span_granularity",
                "description",
            ],
        )
        self.assertEqual(
            list(canonical["fields"][1]),
            [
                "name",
                "title",
                "type",
                "source",
                "primary",
                "max_display_chars",
                "description",
            ],
        )
        common = [
            "name",
            "title",
            "description",
            "type",
            "required",
            "target",
            "visible_when",
            "publishable",
        ]
        questions = canonical["questions"]
        self.assertEqual(list(questions[0]), common + ["options", "layout"])
        self.assertEqual(
            list(questions[1]), common + ["options", "min_selected", "max_selected"]
        )
        self.assertEqual(
            list(questions[2]), common + ["min", "max", "widget", "scale_labels"]
        )
        self.assertEqual(
            list(questions[3]),
            common + ["rows", "max_chars", "prefill_field", "placeholder"],
        )
        self.assertEqual(
            list(questions[0]["options"][0]),
            ["code", "label", "description", "hotkey", "colour"],
        )
        self.assertEqual(list(questions[1]["visible_when"]), ["question", "any_of"])
        self.assertEqual(
            questions[2]["scale_labels"],
            {"1": "Very poor", "3": "Acceptable", "5": "Excellent"},
        )

    def test_number_and_span_question_key_order(self):
        data = minimal()
        data["questions"] = [
            {"name": "n", "title": "N", "type": "number"},
            {
                "name": "s",
                "title": "S",
                "type": "span_labels",
                "labels": [{"code": "a", "label": "A"}],
            },
        ]
        questions = canonical_dict(parse_schema(data))["questions"]
        common = [
            "name",
            "title",
            "description",
            "type",
            "required",
            "target",
            "visible_when",
            "publishable",
        ]
        self.assertEqual(list(questions[0]), common + ["min", "max", "step", "integer"])
        self.assertEqual(
            list(questions[1]),
            common + ["labels", "multiple_labels_per_span", "max_spans"],
        )

    def test_server_managed_flags_are_written_only_when_true(self):
        canonical = canonical_dict(parse_schema(example()))
        self.assertNotIn("retired", canonical["questions"][0])
        self.assertNotIn("deprecated", canonical["questions"][0]["options"][0])
        data = example()
        data["questions"][3]["retired"] = True
        data["questions"][0]["options"][0]["deprecated"] = True
        canonical = canonical_dict(parse_schema(data, server_managed=True))
        self.assertTrue(canonical["questions"][3]["retired"])
        self.assertTrue(canonical["questions"][0]["options"][0]["deprecated"])


class SpeedTests(SchemaTestCase):
    def big_schema(self, text):
        """A valid schema whose canonical JSON is within a few KB of the 64 KiB limit."""

        def build(description_length):
            data = minimal()
            data["questions"] = [
                {
                    "name": f"q{i}",
                    "title": text * 2,
                    "type": "single_choice",
                    "options": [
                        {
                            "code": f"c{j}",
                            "label": f"{text}{j}",
                            "description": (text * description_length)[
                                :description_length
                            ],
                        }
                        for j in range(50)
                    ],
                }
                for i in range(6)
            ]
            return data

        low, high = 0, 300
        while high - low > 1:
            middle = (low + high) // 2
            if problems_of(build(middle)) == []:
                low = middle
            else:
                high = middle
        return build(low)

    def test_a_64_kib_schema_validates_quickly(self):
        for label, text in (("ascii", "abcdefghij"), ("bengali", "বাংলাভাষা")):
            data = self.big_schema(text)
            size = len(canonical_json(parse_schema(data)).encode("utf-8"))
            self.assertGreater(size, 55000, msg=label)
            best = min(self.timed(data) for _ in range(5))
            # the target is 20 ms; CI machines are slow and noisy, so the assertion has a wide margin
            self.assertLess(best, 0.2, msg=f"{label}: {best * 1000:.1f} ms")

    @staticmethod
    def timed(data):
        started = time.perf_counter()
        schema = parse_schema(data)
        canonical_json(schema)
        schema_sha256(schema)
        return time.perf_counter() - started


class MessageTests(SchemaTestCase):
    def test_common_mistakes_have_plain_messages_that_name_the_place(self):
        cases = {
            "title too long": ({"title": "x" * 121}, "title"),
            "no questions": ({"questions": []}, "questions"),
            "uppercase question name": (
                {"questions": [dict(choice("Q", ["a", "b"]))]},
                "questions[0].name",
            ),
            "hotkey u": (
                {
                    "questions": [
                        dict(
                            choice("q", ["a", "b"]),
                            options=[
                                {"code": "a", "label": "A", "hotkey": "u"},
                                {"code": "b", "label": "B"},
                            ],
                        )
                    ]
                },
                "questions[0].options[0].hotkey",
            ),
            "dollar in a label": (
                {
                    "questions": [
                        dict(
                            choice("q", ["a", "b"]),
                            options=[
                                {"code": "a", "label": "Cost $5"},
                                {"code": "b", "label": "B"},
                            ],
                        )
                    ]
                },
                "questions[0].options[0].label",
            ),
        }
        for name, (changes, path) in cases.items():
            data = minimal()
            data.update(changes)
            problems = [p for p in problems_of(data) if p.path == path]
            self.assertEqual(len(problems), 1, msg=name)
            message = problems[0].message
            self.assertGreater(len(message), 15, msg=name)
            self.assertTrue(message[0].isupper(), msg=name)
            self.assertTrue(message.endswith("."), msg=name)
            self.assertNotIn("Traceback", message)
            self.assertNotIn("regex", message.lower())
            self.assertNotIn("^[", message)
