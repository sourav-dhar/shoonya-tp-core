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
    "hangul_filler": "format_character",
    "hangul_filler_in_a_word": "format_character",
    "hangul_choseong_filler": "format_character",
    "hangul_jungseong_filler": "format_character",
    "halfwidth_hangul_filler": "format_character",
    "combining_grapheme_joiner": "format_character",
    "braille_blank": "format_character",
    "khmer_inherent_vowel_aq": "format_character",
    "khmer_inherent_vowel_aa": "format_character",
    "mongolian_selector_one": "format_character",
    "mongolian_selector_two": "format_character",
    "mongolian_selector_three": "format_character",
    "variation_selector_one": "format_character",
    "variation_selector_fourteen": "format_character",
    "variation_selector_supplement_first": "format_character",
    "variation_selector_supplement_last": "format_character",
    "lone_zwj": "no_visible_text",
    "lone_zwnj": "no_visible_text",
    "only_joiners": "no_visible_text",
    "lone_emoji_selector": "no_visible_text",
    "lone_text_selector": "no_visible_text",
    "only_combining_marks": "no_visible_text",
    "fullwidth_dollar": "dollar",
    "small_dollar": "dollar",
    "fullwidth_less_than": "markup",
    "small_less_than": "markup",
    "fullwidth_greater_than": "markup",
    "small_greater_than": "markup",
    "fullwidth_javascript": "policy",
    "fullwidth_url": "policy",
    "combining_flood_with_joiners": "combining_flood",
    "leading_newline": "edge_space",
    "trailing_newline": "edge_space",
    "leading_tab": "edge_space",
    "trailing_tab": "edge_space",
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


def _ranges(*pairs):
    return [code for first, last in pairs for code in range(first, last + 1)]


#: Default_Ignorable_Code_Point of the Unicode character database (DerivedCoreProperties.txt, Unicode 17),
#: written out here, not derived from the code under test, plus the blank-looking Braille pattern
DEFAULT_IGNORABLE = _ranges(
    (0x00AD, 0x00AD),
    (0x034F, 0x034F),
    (0x061C, 0x061C),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x206F),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0),
    (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)
BLANK_LOOKING = [0x2800]
#: the four default-ignorable code points that stay allowed: the joiners and the two emoji/text selectors
STAY_ALLOWED = {0x200C, 0x200D, 0xFE0E, 0xFE0F}


class EveryCodePointTests(SimpleTestCase):
    def test_no_invisible_or_unassigned_character_is_accepted(self):
        """Walk the whole code space and look at what the rules let through (by Unicode category)."""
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
        # a space, a tab, a line feed, the two joiners that Bengali and similar scripts need, and Chakma
        # letter VAA (assigned in Unicode 13, which this server's Python 3.7 does not know)
        self.assertEqual(
            accepted_invisible, [0x09, 0x0A, 0x20, 0x200C, 0x200D, 0x11147]
        )
        self.assertEqual(accepted_forbidden, [])

    def test_every_default_ignorable_code_point_is_refused_except_four(self):
        """Independent of the categories the code looks at: an explicit list from the Unicode data."""
        accepted = []
        for code in DEFAULT_IGNORABLE + BLANK_LOOKING:
            if code in STAY_ALLOWED:
                continue
            try:
                check_owner_string("a" + chr(code) + "b", "x", 100, allow_newlines=True)
            except SchemaError:
                continue
            accepted.append(hex(code))
        self.assertEqual(accepted, [])
        for code in STAY_ALLOWED:
            text = "a" + chr(code) + "b"
            self.assertEqual(check_owner_string(text, "x", 100), text, msg=hex(code))

    def test_text_needs_something_to_see(self):
        for text in (
            "\u200d",
            "\u0301",
            "\u0301\u0302",
            "\ufe0f",
            "\u200c\u200d\u0301",
        ):
            with self.assertRaises(SchemaError, msg=repr(text)) as caught:
                check_owner_string(text, "x", 100)
            self.assertEqual(caught.exception.problems[0].code, "no_visible_text")
        for text in (
            "a",
            "5",
            "!",
            "\u00a9",
            "\u0995",
            "\U00011147",
            "\U0001f600",
            "\u2764\ufe0f",
        ):
            self.assertEqual(check_owner_string(text, "x", 100), text, msg=repr(text))
        self.assertEqual(
            check_owner_string("", "x", 100), ""
        )  # empty is the caller's min_len business


class FloodAndNormalisationTests(SimpleTestCase):
    def test_the_combining_run_limit_is_exactly_eight(self):
        self.assertEqual(
            check_owner_string("x" + "\u0301" * 8, "t", 100), "x" + "\u0301" * 8
        )
        with self.assertRaises(SchemaError) as caught:
            check_owner_string("x" + "\u0301" * 9, "t", 100)
        self.assertEqual(caught.exception.problems[0].code, "combining_flood")
        # a run on each of several letters is fine
        self.assertEqual(
            check_owner_string(("x" + "\u0301" * 8) * 5, "t", 100),
            ("x" + "\u0301" * 8) * 5,
        )

    def test_joiners_do_not_end_a_run_of_marks(self):
        for count in (1500, 40):
            with self.assertRaises(SchemaError, msg=str(count)) as caught:
                check_owner_string("x" + "\u0301\u200d" * count, "t", 4000)
            self.assertEqual(caught.exception.problems[0].code, "combining_flood")

    def test_a_mark_flood_is_refused_before_normalisation(self):
        from unittest import mock

        # NFC is quadratic on a flood of marks; the raw text is looked at first (limit four times the exact one)
        with mock.patch(
            "projects.annotation_schema.strings.unicodedata.normalize"
        ) as normalize:
            with self.assertRaises(SchemaError) as caught:
                check_owner_string("x" + "\u0301" * 3000, "t", 4000)
        normalize.assert_not_called()
        self.assertEqual(caught.exception.problems[0].code, "combining_flood")
        # a legitimate decomposed text with a few marks per letter still reaches the normaliser
        text = "e\u0301" * 300
        self.assertEqual(check_owner_string(text, "t", 4000), "\u00e9" * 300)

    def test_compatibility_forms_of_forbidden_characters_are_refused(self):
        for text, code in (
            ("\uff04", "dollar"),
            ("\ufe69", "dollar"),
            ("\uff1c", "markup"),
            ("\uff1e", "markup"),
            ("\ufe64", "markup"),
            ("\ufe65", "markup"),
            ("javascript\uff1a", "policy"),
            ("\uff55\uff52\uff4c\uff08", "policy"),
            ("\uff20import", "policy"),  # fullwidth @
        ):
            with self.assertRaises(SchemaError, msg=repr(text)) as caught:
                check_owner_string(text, "t", 100)
            self.assertEqual(caught.exception.problems[0].code, code, msg=repr(text))
        # a scheme split by a line break AND written with a fullwidth colon
        with self.assertRaises(SchemaError) as caught:
            check_owner_string("java\nscript\uff1a", "t", 100, allow_newlines=True)
        self.assertEqual(caught.exception.problems[0].code, "policy")
        # letters that merely have a compatibility form are fine
        for text in ("\uff21\uff22\uff23", "\u2460", "\ufb01"):
            self.assertEqual(check_owner_string(text, "t", 100), text)

    def test_the_policy_message_names_what_matched(self):
        cases = {
            "javascript:alert(1)": "javascript:",
            "JaVaScRiPt :x": "javascript:",
            "vbscript:x": "vbscript:",
            "url(x)": "url(",
            "Short URL (link)": "url(",
            "@import": "@import",
            "expression(1)": "expression(",
            "data:text/html,x": "data:text/html",
            "java\nscript:x": "javascript:",
        }
        for text, token in cases.items():
            with self.assertRaises(SchemaError, msg=text) as caught:
                check_owner_string(text, "t", 100, allow_newlines=True)
            problem = caught.exception.problems[0]
            self.assertEqual(problem.code, "policy", msg=text)
            self.assertIn(f'"{token}"', problem.message, msg=text)
            self.assertNotIn("alert", problem.message)
            self.assertNotIn("Short", problem.message)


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

    def test_a_joiner_inside_a_word_survives_a_lone_joiner_does_not(self):
        for text in (
            "\u09b0\u200d\u09cd\u09af",  # Bengali RA + ZWJ + virama + YA
            "\u0995\u200c\u09b7",
            "\U0001110c\u200d\U00011133\U0001111f",  # Chakma
            "a\u200db",
        ):
            self.assertEqual(check_owner_string(text, "title", 50), text)
        for text in ("\u200d", "\u200c", "\u200d\u200c", "\u200d\u200d\u200d"):
            with self.assertRaises(SchemaError, msg=repr(text)) as caught:
                check_owner_string(text, "title", 50, min_len=1)
            self.assertEqual(caught.exception.problems[0].code, "no_visible_text")
            with self.assertRaises(SchemaError, msg=repr(text)):
                check_owner_string(
                    text, "title", 50
                )  # also where an empty text would be allowed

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
            # the policy message names the pattern that matched ("@import"), so a payload that IS the pattern is in it
            if (
                len(payload) >= 4
                and not name.startswith("boolean_")
                and name != "css_import"
            ):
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
        "\u200c\u200d\u200b\u202e\u2066\xa0\u0301্ষঅ\x00\x07\ud800\ue000\u0378\U0001f600"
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
