"""P1-2: the task data of a custom project (design spec B.6): ``{record_id, language, f_<name>: text}``.

Every field of the schema gets a key (an absent key would show as "undefined" in a Header), only the schema's fields
reach the browser, and every value is text, cut at the field's ``max_display_chars`` with a visible marker.
"""

import copy
import json

from django.test import SimpleTestCase

from projects.annotation_schema.spec import parse_schema
from projects.annotation_schema.task_data import (
    TRUNCATION_MARKER,
    display_value,
    task_data_for,
)

from .pipeline_payloads import ALLOWED, SPEC_EXAMPLE


def schema(**limits):
    data = copy.deepcopy(SPEC_EXAMPLE)
    for name, value in limits.items():
        for field in data["fields"]:
            if field["name"] == name:
                field["max_display_chars"] = value
    return parse_schema(data)


class DisplayValueTests(SimpleTestCase):
    def test_text_stays_exactly_as_it_is(self):
        for name, text in ALLOWED.items():
            self.assertEqual(display_value(text, 100000), text, name)
        self.assertEqual(
            display_value("line one\nline two\ttab", 100), "line one\nline two\ttab"
        )

    def test_missing_and_null_are_the_empty_string(self):
        self.assertEqual(display_value(None, 10), "")

    def test_numbers_and_booleans_are_text(self):
        self.assertEqual(display_value(5, 10), "5")
        self.assertEqual(display_value(-3, 10), "-3")
        self.assertEqual(display_value(0.5, 10), "0.5")
        self.assertEqual(display_value(0, 10), "0")
        self.assertEqual(display_value(True, 10), "true")
        self.assertEqual(display_value(False, 10), "false")
        self.assertEqual(display_value(1e21, 30), json.dumps(1e21))

    def test_lists_and_objects_are_compact_json_text(self):
        self.assertEqual(display_value([1, "a", None], 100), '[1,"a",null]')
        self.assertEqual(
            display_value({"b": 1, "a": [True]}, 100), '{"a":[true],"b":1}'
        )
        self.assertEqual(display_value({"t": "বাংলা"}, 100), '{"t":"বাংলা"}')
        self.assertEqual(display_value([], 10), "[]")
        self.assertEqual(display_value({}, 10), "{}")

    def test_a_long_value_is_cut_and_marked(self):
        self.assertEqual(TRUNCATION_MARKER, " [truncated]")
        self.assertEqual(display_value("abcdef", 6), "abcdef")
        self.assertEqual(display_value("abcdefg", 6), "abcdef [truncated]")
        self.assertEqual(display_value("abcdefg", 1), "a [truncated]")
        text = display_value("x" * 50000, 20000)
        self.assertEqual(text, "x" * 20000 + " [truncated]")

    def test_the_cut_counts_code_points_not_utf16_units(self):
        text = "\U0001f600" * 10
        self.assertEqual(display_value(text, 4), "\U0001f600" * 4 + " [truncated]")
        bengali = "আমি" * 10
        self.assertEqual(display_value(bengali, 5), bengali[:5] + " [truncated]")

    def test_a_json_text_is_cut_too(self):
        value = list(range(100))
        cut = display_value(value, 10)
        self.assertEqual(
            cut, json.dumps(value, separators=(",", ":"))[:10] + " [truncated]"
        )

    def test_a_nul_character_and_a_lone_surrogate_become_the_replacement_character(
        self,
    ):
        self.assertEqual(display_value("a\x00b", 10), "a�b")
        self.assertEqual(display_value("a\ud800b", 10), "a�b")
        # inside JSON text a NUL is already written as the six characters \u0000, which is safe to store
        self.assertEqual(display_value({"k": "a\x00"}, 20), '{"k":"a\\u0000"}')
        self.assertEqual(display_value({"k": "a\ud800"}, 20), '{"k":"a\ufffd"}')
        display_value("a\ud800b", 10).encode("utf-8")  # must be encodable

    def test_line_endings_are_left_as_they_are(self):
        # Probed in the real Label Studio 1.4.0 (P1-2 review round): with the text "first line\r\nsecond ... target"
        # a span over "target" is reported with start 31, which counts the CR and the LF as two code points; the
        # slice of the LF-normalised text at 31:37 is "arget ". Offsets count the text as stored.
        self.assertEqual(display_value("a\r\nb\rc\nd", 100), "a\r\nb\rc\nd")
        self.assertEqual(display_value("a\r\nb", 3), "a\r\n [truncated]")
        text = "first line\r\nsecond line with a target word"
        start = display_value(text, 100).index("target")
        self.assertEqual(start, 31)  # what Label Studio reported in the browser probe
        self.assertEqual(display_value({"k": "a\r\n"}, 100), '{"k":"a\\r\\n"}')

    def test_the_label_studio_stub_rewrite_is_not_done_here(self):
        # P3-1 applies it to the displayed text (the docstring says so); display_value leaves a script tag alone
        self.assertEqual(display_value("<script>x</script>", 100), "<script>x</script>")

    def test_markup_and_dollar_signs_are_data_not_templates(self):
        hostile = "<script>x</script> $f_url {{idx}} %s"
        self.assertEqual(display_value(hostile, 1000), hostile)

    def test_the_value_is_never_a_non_string(self):
        for value in (None, True, 3, 2.5, "s", [1], {"a": 1}):
            self.assertIs(type(display_value(value, 50)), str)

    def test_a_cyclic_or_unserialisable_value_does_not_raise(self):
        self.assertEqual(display_value(float("nan"), 20), json.dumps(float("nan")))
        self.assertIs(type(display_value(object(), 20)), str)


class TaskDataTests(SimpleTestCase):
    def test_every_key_is_present_and_nothing_else(self):
        data = task_data_for(schema(), {"text": "hello"}, "Bengali", 812)
        self.assertEqual(
            data,
            {
                "record_id": 812,
                "language": "Bengali",
                "f_text": "hello",
                "f_url": "",
                "f_language_score": "",
            },
        )
        self.assertEqual(
            list(data), ["record_id", "language", "f_text", "f_url", "f_language_score"]
        )

    def test_columns_the_schema_does_not_use_never_reach_the_browser(self):
        data = task_data_for(
            schema(),
            {
                "text": "t",
                "url": "u",
                "language_score": 0.93,
                "secret_column": "x",
                "id": "<urn:uuid:1>",
            },
            "English",
            1,
        )
        self.assertNotIn("secret_column", json.dumps(data))
        self.assertEqual(
            sorted(data),
            ["f_language_score", "f_text", "f_url", "language", "record_id"],
        )
        self.assertEqual(data["f_language_score"], "0.93")

    def test_the_source_key_is_read_not_the_field_name(self):
        parsed = parse_schema(
            {
                "format": 1,
                "title": "T",
                "fields": [
                    {"name": "text", "title": "T", "type": "text", "source": "content"},
                    {
                        "name": "shown",
                        "title": "S",
                        "type": "metadata",
                        "source": "text",
                    },
                ],
                "questions": [
                    {
                        "name": "q",
                        "title": "Q",
                        "type": "single_choice",
                        "options": [
                            {"code": "a", "label": "A"},
                            {"code": "b", "label": "B"},
                        ],
                    }
                ],
            }
        )
        data = task_data_for(
            parsed, {"content": "body", "text": "the other column"}, "Bengali", 2
        )
        self.assertEqual(
            (data["f_text"], data["f_shown"]), ("body", "the other column")
        )

    def test_the_same_source_may_fill_two_fields(self):
        parsed = parse_schema(
            {
                "format": 1,
                "title": "T",
                "fields": [
                    {"name": "a", "title": "A", "type": "text", "source": "col"},
                    {"name": "b", "title": "B", "type": "metadata", "source": "col"},
                ],
                "questions": [
                    {
                        "name": "q",
                        "title": "Q",
                        "type": "single_choice",
                        "options": [
                            {"code": "x", "label": "X"},
                            {"code": "y", "label": "Y"},
                        ],
                    }
                ],
            }
        )
        data = task_data_for(parsed, {"col": "v"}, "Bengali", 3)
        self.assertEqual((data["f_a"], data["f_b"]), ("v", "v"))

    def test_values_are_text_and_cut_per_field(self):
        data = task_data_for(
            schema(text=10, url=5),
            {
                "text": "0123456789abc",
                "url": "https://example.invalid/x",
                "language_score": 0.5,
            },
            "Bengali",
            9,
        )
        self.assertEqual(data["f_text"], "0123456789 [truncated]")
        self.assertEqual(data["f_url"], "https [truncated]")
        self.assertEqual(data["f_language_score"], "0.5")

    def test_lists_become_json_text(self):
        data = task_data_for(
            schema(), {"text": ["a", "b"], "url": {"k": 1}}, "Bengali", 9
        )
        self.assertEqual((data["f_text"], data["f_url"]), ('["a","b"]', '{"k":1}'))

    def test_missing_and_null_are_empty_strings_and_zero_is_not(self):
        data = task_data_for(
            schema(), {"text": None, "language_score": 0}, "Bengali", 9
        )
        self.assertEqual(
            (data["f_text"], data["f_url"], data["f_language_score"]), ("", "", "0")
        )

    def test_fields_json_may_be_empty_or_none(self):
        for empty in ({}, None):
            data = task_data_for(schema(), empty, "Bengali", 9)
            self.assertEqual(data["f_text"], "")
        with self.assertRaises(TypeError):
            task_data_for(schema(), "not an object", "Bengali", 9)
        with self.assertRaises(TypeError):
            task_data_for(schema(), [1, 2], "Bengali", 9)

    def test_only_a_parsed_schema_is_accepted(self):
        with self.assertRaises(TypeError):
            task_data_for(copy.deepcopy(SPEC_EXAMPLE), {}, "Bengali", 1)

    def test_the_result_does_not_share_state_with_the_input(self):
        fields = {"text": ["a"]}
        data = task_data_for(schema(), fields, "Bengali", 9)
        data["f_text"] = "changed"
        self.assertEqual(fields, {"text": ["a"]})

    def test_hostile_text_is_carried_unchanged(self):
        hostile = (
            '"><HyperText name="x" value="<img src=x onerror=1>"/> $f_url ‮ {{idx}}'
        )
        data = task_data_for(schema(), {"text": hostile}, "Bengali", 9)
        self.assertEqual(data["f_text"], hostile)

    def test_the_language_and_record_id_are_passed_through(self):
        data = task_data_for(schema(), {}, "Kokborok", 7)
        self.assertEqual((data["record_id"], data["language"]), (7, "Kokborok"))
        self.assertEqual(task_data_for(schema(), {}, "", 7)["language"], "")
        self.assertEqual(task_data_for(schema(), {}, None, 7)["language"], "")

    def test_a_json_round_trip_keeps_the_data(self):
        data = task_data_for(
            schema(), {"text": "বাংলা \U0001f600 ‍", "url": "u"}, "Bengali", 9
        )
        self.assertEqual(json.loads(json.dumps(data)), data)
