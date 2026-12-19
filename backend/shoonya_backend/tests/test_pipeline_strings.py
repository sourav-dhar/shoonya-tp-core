"""P1-1: the string rules for every owner-written text of an annotation schema (design spec B.3).

Pure tests (no database): the validator must not need Django. Style follows test_wave5_label_config.py: a table of
payloads, one assertion per payload with ``msg=name``.
"""

import random
import unicodedata

from django.test import SimpleTestCase
from lxml import etree

from projects.annotation_schema.errors import ProblemCollector, SchemaError
from projects.annotation_schema.spec import parse_schema
from projects.annotation_schema.strings import (
    POLICY_PATTERN,
    check_owner_string,
)
from projects.label_config_policy import _DANGEROUS_VALUE, check_label_config

from .pipeline_payloads import ALLOWED, HOSTILE, MULTILINE_ONLY

# The code every hostile payload must be refused with. Entries with two codes: (single-line slot, multi-line slot).
EXPECTED_CODE = {
    "script_after_quote": "markup",
    "bold_tag": "markup",
    "closing_angle_only": "markup",
    "cdata_end": "markup",
    "xml_comment": "markup",
    "dollar_variable": "dollar",
    "dollar_field": "dollar",
    "dollar_in_sentence": "dollar",
    "dollar_alone": "dollar",
    "boolean_true": "boolean_word",
    "boolean_false": "boolean_word",
    "bidi_override": "bidi_control",
    "bidi_isolate": "bidi_control",
    "bidi_pop_isolate": "bidi_control",
    "left_to_right_mark": "bidi_control",
    "right_to_left_mark": "bidi_control",
    "arabic_letter_mark": "bidi_control",
    "nul": "control_character",
    "bell": "control_character",
    "escape": "control_character",
    "delete": "control_character",
    "c1_control": "control_character",
    "carriage_return": "control_character",
    "lone_surrogate": "surrogate",
    "low_surrogate": "surrogate",
    "private_use": "private_use",
    "supplementary_private_use": "private_use",
    "unassigned": "unassigned",
    "noncharacter": "unassigned",
    "zero_width_space": "format_character",
    "word_joiner": "format_character",
    "byte_order_mark": "format_character",
    "soft_hyphen": "format_character",
    "tag_character": "format_character",
    "line_separator": "line_separator",
    "paragraph_separator": "line_separator",
    "no_break_space": "unusual_space",
    "ideographic_space": "unusual_space",
    "combining_flood": "combining_flood",
    "javascript_url": "policy",
    "javascript_mixed_case_space": "policy",
    "vbscript_url": "policy",
    "css_url": "policy",
    "css_import": "policy",
    "css_expression": "policy",
    "data_html": "policy",
    "javascript_split_by_newline": ("line_break", "policy"),
    "javascript_split_by_tab": ("line_break", "policy"),
    "javascript_split_by_zwj": "policy",
    "javascript_split_by_zwnj": "policy",
    "css_url_split_by_newline": ("line_break", "policy"),
    "leading_space": "edge_space",
    "trailing_space": "edge_space",
    "only_spaces": "edge_space",
    "too_long": "too_long",
}

# (JSON path, keys to reach it, max length, line breaks allowed, minimum length)
SLOTS = [
    ("title", ("title",), 120, False, 1),
    ("instructions", ("instructions",), 4000, True, 0),
    ("fields[0].title", ("fields", 0, "title"), 120, False, 1),
    ("fields[0].description", ("fields", 0, "description"), 500, True, 0),
    ("fields[1].title", ("fields", 1, "title"), 120, False, 1),
    ("questions[0].title", ("questions", 0, "title"), 200, False, 1),
    ("questions[0].description", ("questions", 0, "description"), 500, True, 0),
    (
        "questions[0].options[1].label",
        ("questions", 0, "options", 1, "label"),
        100,
        False,
        1,
    ),
    (
        "questions[0].options[1].description",
        ("questions", 0, "options", 1, "description"),
        300,
        True,
        0,
    ),
    (
        'questions[1].scale_labels["5"]',
        ("questions", 1, "scale_labels", "5"),
        100,
        False,
        0,
    ),
    ("questions[2].placeholder", ("questions", 2, "placeholder"), 100, False, 0),
    (
        "questions[3].labels[0].label",
        ("questions", 3, "labels", 0, "label"),
        100,
        False,
        1,
    ),
    (
        "questions[3].labels[0].description",
        ("questions", 3, "labels", 0, "description"),
        300,
        True,
        0,
    ),
]


def maximal_schema():
    """A valid schema that has a value in every owner-text slot of SLOTS."""
    return {
        "format": 1,
        "title": "Title",
        "instructions": "Instructions",
        "fields": [
            {
                "name": "text",
                "title": "Document",
                "type": "long_text",
                "source": "text",
                "description": "About the document",
            },
            {"name": "url", "title": "Address", "type": "metadata", "source": "url"},
        ],
        "questions": [
            {
                "name": "decision",
                "title": "Keep?",
                "description": "Choose one",
                "type": "single_choice",
                "options": [
                    {
                        "code": "keep",
                        "label": "First choice",
                        "description": "Readable",
                    },
                    {
                        "code": "drop",
                        "label": "Second choice",
                        "description": "Not readable",
                    },
                ],
            },
            {
                "name": "quality",
                "title": "Quality",
                "type": "rating",
                "min": 1,
                "max": 5,
                "scale_labels": {"1": "Poor", "5": "Great"},
            },
            {
                "name": "note",
                "title": "Note",
                "type": "text",
                "placeholder": "Type here",
            },
            {
                "name": "entities",
                "title": "Entities",
                "type": "span_labels",
                "labels": [
                    {"code": "place", "label": "Place", "description": "A place"}
                ],
            },
        ],
    }


def put(data, keys, value):
    node = data
    for key in keys[:-1]:
        node = node[key]
    node[keys[-1]] = value


def problems_of(data, **kwargs):
    try:
        parse_schema(data, **kwargs)
    except SchemaError as error:
        return list(error.problems)
    return []


class SlotTableTests(SimpleTestCase):
    def test_the_maximal_schema_is_valid_and_the_slot_table_matches_it(self):
        self.assertEqual(problems_of(maximal_schema()), [])
        for path, keys, max_len, multiline, min_len in SLOTS:
            data = maximal_schema()
            node = data
            for key in keys[:-1]:
                node = node[key]
            self.assertIn(keys[-1], node, msg=path)


class HostileStringTests(SimpleTestCase):
    def test_hostile_strings_are_refused_in_every_slot(self):
        for path, keys, max_len, multiline, min_len in SLOTS:
            for name, payload in HOSTILE.items():
                expected = EXPECTED_CODE[name]
                if isinstance(expected, tuple):
                    expected = expected[1] if multiline else expected[0]
                data = maximal_schema()
                put(data, keys, payload)
                problems = problems_of(data)
                msg = f"{path} <- {name}"
                self.assertEqual([p.path for p in problems], [path], msg=msg)
                self.assertEqual(problems[0].code, expected, msg=msg)

    def test_every_hostile_payload_has_an_expected_code(self):
        self.assertEqual(set(HOSTILE), set(EXPECTED_CODE))

    def test_allowed_strings_are_accepted_in_every_slot(self):
        for path, keys, max_len, multiline, min_len in SLOTS:
            for name, payload in {**ALLOWED}.items():
                data = maximal_schema()
                put(data, keys, payload)
                self.assertEqual(problems_of(data), [], msg=f"{path} <- {name}")

    def test_line_breaks_only_in_instructions_and_descriptions(self):
        for path, keys, max_len, multiline, min_len in SLOTS:
            for name, payload in MULTILINE_ONLY.items():
                data = maximal_schema()
                put(data, keys, payload)
                problems = problems_of(data)
                msg = f"{path} <- {name}"
                if multiline:
                    self.assertEqual(problems, [], msg=msg)
                else:
                    self.assertEqual([p.path for p in problems], [path], msg=msg)
                    self.assertEqual(problems[0].code, "line_break", msg=msg)

    def test_length_limits_count_code_points_after_nfc(self):
        for path, keys, max_len, multiline, min_len in SLOTS:
            data = maximal_schema()
            put(data, keys, "a" * max_len)
            self.assertEqual(problems_of(data), [], msg=f"{path} at the limit")
            put(data, keys, "a" * (max_len + 1))
            problems = problems_of(data)
            self.assertEqual(
                [(p.path, p.code) for p in problems], [(path, "too_long")], msg=path
            )
            # code points, not UTF-16 units and not bytes: an emoji is one character
            put(data, keys, "😀" * max_len)
            self.assertEqual(problems_of(data), [], msg=f"{path} emoji at the limit")
            put(data, keys, "😀" * (max_len + 1))
            self.assertEqual(
                [p.code for p in problems_of(data)],
                ["too_long"],
                msg=f"{path} emoji over the limit",
            )
            # a decomposed string that is short after composition is within the limit
            put(data, keys, "e\u0301" * max_len)
            self.assertEqual(
                problems_of(data), [], msg=f"{path} decomposed at the limit"
            )

    def test_minimum_lengths(self):
        for path, keys, max_len, multiline, min_len in SLOTS:
            data = maximal_schema()
            put(data, keys, "")
            problems = problems_of(data)
            if min_len:
                self.assertEqual(
                    [(p.path, p.code) for p in problems],
                    [(path, "too_short")],
                    msg=path,
                )
            else:
                self.assertEqual(problems, [], msg=path)

    def test_non_text_values_are_refused_in_every_slot(self):
        for path, keys, max_len, multiline, min_len in SLOTS:
            for value in (None, 5, 1.5, True, ["x"], {"a": "b"}):
                data = maximal_schema()
                put(data, keys, value)
                problems = problems_of(data)
                self.assertEqual(
                    [(p.path, p.code) for p in problems],
                    [(path, "wrong_type")],
                    msg=f"{path} <- {value!r}",
                )

    def test_a_str_subclass_is_not_trusted(self):
        class Sneaky(str):
            def replace(
                self, *args
            ):  # a subclass that lies to a sanitiser built on str methods
                return "safe"

        data = maximal_schema()
        data["title"] = Sneaky("<b>")
        self.assertEqual([p.code for p in problems_of(data)], ["wrong_type"])


class EveryCodePointTests(SimpleTestCase):
    def test_no_invisible_or_unassigned_character_is_accepted(self):
        """The one that matters: walk the whole code space and look at what the rules let through."""
        accepted_invisible = []
        accepted_forbidden = []
        for code in range(0x110000):
            character = chr(code)
            try:
                check_owner_string("a" + character + "b", "x", 100, allow_newlines=True)
            except SchemaError:
                continue
            if unicodedata.category(character) in (
                "Cc",
                "Cf",
                "Cn",
                "Co",
                "Cs",
                "Zl",
                "Zp",
                "Zs",
            ):
                accepted_invisible.append(code)
            if character in "$<>":
                accepted_forbidden.append(code)
        # a space, a tab, a line feed, and the two joiners that Bengali and similar scripts need: nothing else
        self.assertEqual(accepted_invisible, [0x09, 0x0A, 0x20, 0x200C, 0x200D])
        self.assertEqual(accepted_forbidden, [])


class AllowedStringTests(SimpleTestCase):
    def test_allowed_strings_pass_and_are_nfc(self):
        for name, payload in ALLOWED.items():
            self.assertEqual(
                unicodedata.normalize("NFC", payload), payload, msg=f"{name} is not NFC"
            )
            self.assertEqual(
                check_owner_string(payload, "title", 200), payload, msg=name
            )

    def test_a_decomposed_input_comes_back_composed(self):
        decomposed = {
            "latin": ("e\u0301", "é"),
            "bengali_o": ("ক\u09c7\u09be", "ক\u09cb"),
            "mizo": ("a\u0302 e\u0302 u\u0302", "â ê û"),
        }
        for name, (given, wanted) in decomposed.items():
            self.assertEqual(check_owner_string(given, "title", 50), wanted, msg=name)
        data = maximal_schema()
        data["title"] = "e\u0301cole"
        data["questions"][0]["options"][0]["label"] = "ক\u09c7\u09be"
        schema = parse_schema(data)
        self.assertEqual(schema.title, "école")
        self.assertEqual(schema.questions[0].options[0].label, "ক\u09cb")

    def test_zwj_and_zwnj_survive_untouched(self):
        for text in ("র\u200d্য", "ক\u200cষ", "\u200d"):
            self.assertEqual(check_owner_string(text, "title", 50), text)

    def test_newline_and_tab_inside_a_description(self):
        for name, payload in MULTILINE_ONLY.items():
            self.assertEqual(
                check_owner_string(payload, "x", 100, allow_newlines=True),
                payload,
                msg=name,
            )
            with self.assertRaises(SchemaError, msg=name):
                check_owner_string(payload, "x", 100)


class CheckOwnerStringApiTests(SimpleTestCase):
    def test_raises_a_schema_error_with_the_path_when_given_no_collector(self):
        with self.assertRaises(SchemaError) as caught:
            check_owner_string("<b>", "questions[0].options[1].label", 100)
        self.assertEqual(
            [(p.path, p.code) for p in caught.exception.problems],
            [("questions[0].options[1].label", "markup")],
        )

    def test_records_into_a_collector_and_returns_none(self):
        collector = ProblemCollector()
        self.assertIsNone(check_owner_string("<b>", "a", 100, problems=collector))
        self.assertIsNone(check_owner_string("$x", "b", 100, problems=collector))
        self.assertEqual(
            check_owner_string("fine", "c", 100, problems=collector), "fine"
        )
        self.assertEqual([p.path for p in collector.problems], ["a", "b"])

    def test_one_problem_per_value_even_when_several_rules_break(self):
        collector = ProblemCollector()
        check_owner_string('<b>$x"javascript:\u202e\x00', "t", 100, problems=collector)
        self.assertEqual(len(collector.problems), 1)

    def test_messages_never_echo_the_value(self):
        for name, payload in HOSTILE.items():
            with self.assertRaises(SchemaError, msg=name) as caught:
                check_owner_string(payload, "title", 100)
            text = str(caught.exception)
            self.assertLess(len(text), 400, msg=name)
            if len(payload) >= 4 and not name.startswith("boolean_"):
                self.assertNotIn(payload, text, msg=name)
            self.assertTrue(text.isprintable(), msg=name)

    def test_the_policy_pattern_is_the_one_of_the_label_config_policy(self):
        self.assertIs(POLICY_PATTERN, _DANGEROUS_VALUE)

    def test_a_giant_string_is_refused_without_being_normalised(self):
        with self.assertRaises(SchemaError) as caught:
            check_owner_string("a" * 5_000_000, "title", 120)
        self.assertEqual(caught.exception.problems[0].code, "too_long")

    def test_a_giant_string_is_never_handed_to_the_normaliser(self):
        from unittest import mock

        with mock.patch(
            "projects.annotation_schema.strings.unicodedata.normalize"
        ) as normalize:
            with self.assertRaises(SchemaError):
                check_owner_string("a" * 5_000_000, "title", 120)
        normalize.assert_not_called()

    def test_a_combining_run_of_a_normal_length_is_accepted(self):
        # Bengali conjuncts use several marks in a row; the cap is about floods, not scripts
        text = "ক" + "্ষ্মুঁ"
        self.assertEqual(check_owner_string(text, "t", 50), text)


class PolicyInvariantTests(SimpleTestCase):
    """No string the rules accept may produce a label config the wave 5 policy refuses (design spec B.3, last
    paragraph). The XML is built the way the generator builds it: element builders, owner text as attribute values.
    """

    ALPHABET = list(
        "<>&\"'$%{}[]()/\\:;,.@#!?*+=-_ \n\t\r"
        "abcdeijklnoprstuvxz0123456789"
        "\u200c\u200d\u200b\u202e\u2066\xa0্́ষঅ\x00\x07\ud800\ue000\u0378\U0001f600"
    ) + [
        "javascript:",
        "vbscript:",
        "data:text/html",
        "url(",
        "expression(",
        "@import",
        "java\nscript:",
        "ur\tl(",
        "true",
        "false",
        "<!--",
        "]]>",
        "$f_url",
    ]

    def build_config(self, text):
        view = etree.Element("View")
        etree.SubElement(view, "Header", value=text, size="4")
        return etree.tostring(view, encoding="unicode")

    def test_accepted_strings_always_pass_the_policy_in_the_generated_xml(self):
        rng = random.Random(20261219)
        accepted = 0
        for _ in range(4000):
            text = "".join(rng.choice(self.ALPHABET) for _ in range(rng.randint(0, 12)))
            for allow_newlines in (False, True):
                try:
                    clean = check_owner_string(
                        text, "t", 200, allow_newlines=allow_newlines
                    )
                except SchemaError:
                    continue
                accepted += 1
                config = self.build_config(clean)
                self.assertEqual(check_label_config(config), config, msg=repr(text))
        self.assertGreater(
            accepted, 500
        )  # the generator is not so hostile that nothing gets through

    def test_every_allowed_string_passes_the_policy_in_the_generated_xml(self):
        for name, payload in {**ALLOWED, **MULTILINE_ONLY}.items():
            config = self.build_config(payload)
            self.assertEqual(check_label_config(config), config, msg=name)


class NoDjangoTests(SimpleTestCase):
    def test_the_validator_modules_import_nothing_from_django(self):
        import ast
        import os
        import subprocess
        import sys

        import projects.annotation_schema as package

        folder = os.path.dirname(package.__file__)
        names = sorted(n for n in os.listdir(folder) if n.endswith(".py"))
        self.assertTrue(
            {"__init__.py", "errors.py", "strings.py", "spec.py"} <= set(names)
        )
        for name in names:
            with open(os.path.join(folder, name), encoding="utf-8") as handle:
                tree = ast.parse(handle.read())
            for node in ast.walk(tree):
                modules = []
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    modules = [node.module or ""]
                for module in modules:
                    top = module.split(".")[0]
                    self.assertNotIn(
                        top,
                        ("django", "rest_framework", "celery"),
                        msg=f"{name}: {module}",
                    )
        # and for real: import them with Django made unimportable
        backend = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
        code = (
            "import sys\n"
            "for m in ('django', 'rest_framework', 'celery'):\n"
            "    sys.modules[m] = None\n"
            "import projects.annotation_schema.errors, projects.annotation_schema.strings, "
            "projects.annotation_schema.spec as spec\n"
            "spec.parse_schema({'format': 1})\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=backend,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        # parse_schema({'format': 1}) raises SchemaError; anything else (an ImportError) is the failure
        self.assertIn(b"SchemaError", result.stderr, msg=result.stderr.decode()[-500:])
        self.assertNotIn(b"ImportError", result.stderr)
        self.assertNotIn(b"ModuleNotFoundError", result.stderr)
