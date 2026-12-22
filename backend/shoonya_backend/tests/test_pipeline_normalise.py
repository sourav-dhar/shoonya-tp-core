"""P3-3a: the normalised form of one final answer (design spec B.7).

The result shapes are those of ``test_pipeline_results`` (what the vendored Label Studio 1.4.0 sends). The normaliser
reads stored answers, which may be older than the save check or than the current form, so it never refuses: what is
not an answer to the form is left out.
"""

import copy
import os
import subprocess
import sys

from django.test import SimpleTestCase

from projects.annotation_schema.normalise import (
    normalise_result,
    record_fields,
    shown_fields,
)
from projects.annotation_schema.results import check_result, text_as_shown
from projects.annotation_schema.spec import canonical_dict, parse_schema
from projects.annotation_schema.task_data import TRUNCATION_MARKER, task_data_for

from .test_pipeline_results import (
    FORM,
    TEXT,
    TRANSLATION,
    choices,
    corrected,
    error_span,
    item,
    schema,
    span,
    textarea,
    texts,
)

QUESTIONS = [question["name"] for question in FORM["questions"]]


def normalise(result, form=None, field_texts=None):
    form = form or schema()
    return normalise_result(form, result, field_texts or texts(form=form))


def answered(answers):
    return {name: value for name, value in answers.items() if value is not None}


def evolved(change):
    """The form after publishing: retired questions and deprecated options are the server's marks."""
    data = canonical_dict(schema())
    change({question["name"]: question for question in data["questions"]})
    return parse_schema(data, server_managed=True)


class EachTypeTests(SimpleTestCase):
    def test_a_dropped_document(self):
        answers = normalise(
            [
                choices("decision", "drop"),
                choices("reasons", "adult", "spam"),
                choices("quality", "2"),
                item("fluency", "rating", {"rating": 4}),
                item("count", "number", {"number": 2.5}),
                item("whole", "number", {"number": 3.0}),
                textarea("note", "first", "second"),
                span("marks", 14, 19, "Dhaka", "place"),
                span("marks", 0, 5, "Karim", "person"),
            ]
        )
        self.assertEqual(list(answers), QUESTIONS, "every question, in schema order")
        self.assertEqual(
            answers,
            {
                "decision": "drop",
                "reasons": ["spam", "adult"],  # option order, not click order
                "quality": 2,
                "fluency": 4,
                "count": 2.5,
                "whole": 3,
                "note": "first\nsecond",
                "corrected": None,
                "marks": [
                    {"start": 0, "end": 5, "text": "Karim", "labels": ["person"]},
                    {"start": 14, "end": 19, "text": "Dhaka", "labels": ["place"]},
                ],
                "errors": None,
            },
        )
        self.assertIs(type(answers["whole"]), int)
        self.assertIs(type(answers["quality"]), int)

    def test_a_kept_document(self):
        answers = normalise(
            [
                choices("decision", "keep"),
                corrected("বাজারটা কোথায়? 🙂"),
                span(
                    "errors",
                    0,
                    5,
                    TRANSLATION[:5],
                    "spelling",
                    "grammar",
                    target="translation",
                ),
            ]
        )
        self.assertEqual(answers["corrected"], "বাজারটা কোথায়? 🙂")
        self.assertEqual(
            answers["errors"],
            [
                {
                    "start": 0,
                    "end": 5,
                    "text": TRANSLATION[:5],
                    "labels": ["grammar", "spelling"],
                }
            ],
        )

    def test_what_the_save_check_stores_is_read_back(self):
        result = [
            choices("decision", "keep"),
            choices("quality", "4"),
            corrected("changed"),
            span("marks", 0, 5, "Karim", "person"),
            error_span(),
        ]
        stored = check_result(schema(), result, texts(), True)
        self.assertEqual(
            sorted(answered(normalise(stored))),
            ["corrected", "decision", "errors", "marks", "quality"],
        )

    def test_a_rating_is_read_whichever_widget_saved_it(self):
        # the owner may change scale and stars after answers exist
        answers = normalise(
            [item("quality", "rating", {"rating": 5}), choices("fluency", "3")]
        )
        self.assertEqual((answers["quality"], answers["fluency"]), (5, 3))

    def test_the_input_is_not_changed(self):
        result = [choices("decision", "keep"), corrected("x", TRANSLATION)]
        sent = copy.deepcopy(result)
        normalise(result)
        self.assertEqual(result, sent)


class EvolvedFormTests(SimpleTestCase):
    def test_a_retired_question_keeps_its_answers(self):
        def retire(questions):
            questions["note"]["retired"] = True
            questions["reasons"]["retired"] = True

        answers = normalise(
            [
                choices("decision", "drop"),
                choices("reasons", "spam"),
                textarea("note", "old comment"),
            ],
            form=evolved(retire),
        )
        self.assertEqual(answers["note"], "old comment")
        self.assertEqual(answers["reasons"], ["spam"])

    def test_a_deprecated_code_and_label_are_kept(self):
        def deprecate(questions):
            questions["decision"]["options"].append(
                {"code": "unsure", "label": "Unsure", "deprecated": True}
            )
            questions["marks"]["labels"][1]["deprecated"] = True

        answers = normalise(
            [choices("decision", "unsure"), span("marks", 14, 19, "Dhaka", "place")],
            form=evolved(deprecate),
        )
        self.assertEqual(answers["decision"], "unsure")
        self.assertEqual(answers["marks"][0]["labels"], ["place"])

    def test_a_question_added_later_is_null_in_old_answers(self):
        def add(data):
            data["questions"].append(
                {"name": "added", "title": "Added", "type": "number"}
            )

        data = copy.deepcopy(FORM)
        add(data)
        answers = normalise([choices("decision", "keep")], form=parse_schema(data))
        self.assertIn("added", answers)
        self.assertIsNone(answers["added"])


class MissingAndHiddenTests(SimpleTestCase):
    def test_a_missing_answer_is_null(self):
        for result in (None, [], {}, "x"):
            self.assertEqual(normalise(result), dict.fromkeys(QUESTIONS))

    def test_what_says_nothing_is_null(self):
        result = [
            choices("decision"),
            item("fluency", "rating", {"rating": 0}),
            item("whole", "number", {"number": 0}),  # an emptied box, range 1-9
            textarea("note", "  \n "),
            span("marks", 0, 5, "Karim"),
            item("errors", "labels", {"start": 0, "end": 2, "text": "বা"}),
        ]
        self.assertEqual(normalise(result), dict.fromkeys(QUESTIONS))
        # 0 is an answer where the range holds it
        zero = [item("count", "number", {"number": 0})]
        self.assertEqual(normalise(zero)["count"], 0)

    def test_hidden_answers_are_ignored(self):
        result = [
            choices("decision", "drop"),
            corrected("changed"),
            error_span(),
        ]
        self.assertEqual(answered(normalise(result)), {"decision": "drop"})
        # without the source answer every dependant is hidden
        result = [choices("reasons", "spam"), corrected("changed")]
        self.assertEqual(answered(normalise(result)), {})

    def test_what_is_not_an_answer_to_the_form_is_ignored(self):
        junk = [
            None,
            "q_note",
            {},
            {"type": "relation", "from_id": "a", "to_id": "b"},
            item("nothing", "choices", {"choices": ["keep"]}),
            item("note", "choices", {"choices": ["keep"]}),  # wrong type
            textarea("note", "other field", target="translation"),
            item("note", "textarea", None),
            item("note", "textarea", {"text": [None]}),
            item("note", "textarea", {"text": 5}),
            choices("decision", "maybe"),
            choices("quality", "9"),
            item("quality", "rating", {"rating": True}),
            item("count", "number", {"number": float("nan")}),
            item("count", "number", {"number": "3"}),
            item("count", "number", {"number": float("inf")}),
            item("count", "number", {"number": 10**400}),  # jsonb can hold it
            span("marks", 0, 500, "Karim", "person"),
            span("marks", 0, 5, "Karim", "nope"),
            span("marks", 5, 0, "Karim", "person"),
            span("marks", 0, 5, "Other", "person"),  # not the text at those offsets
            item("marks", "labels", {"start": "0", "end": 5, "labels": ["person"]}),
        ]
        self.assertEqual(normalise(junk), dict.fromkeys(QUESTIONS))

    def test_two_choices_for_one_answer_are_no_answer(self):
        self.assertIsNone(normalise([choices("decision", "keep", "drop")])["decision"])


class PrefilledTextTests(SimpleTestCase):
    def corrected(self, *lines, **kwargs):
        result = [choices("decision", "keep"), corrected(*lines)]
        return normalise(result, **kwargs)["corrected"]

    def test_an_unchanged_prefill_is_null(self):
        self.assertIsNone(self.corrected(TRANSLATION))
        # Label Studio appends the pre-fill again after a reload
        self.assertIsNone(self.corrected(TRANSLATION, TRANSLATION))

    def test_only_the_kind_of_line_break_does_not_count(self):
        shown = texts(translation="one\r\ntwo")
        self.assertIsNone(self.corrected("one\ntwo", field_texts=shown))
        self.assertEqual(self.corrected("one\ntwo ", field_texts=shown), "one\ntwo ")

    def test_a_correction_is_kept_without_the_appended_prefill(self):
        self.assertEqual(self.corrected("changed", TRANSLATION), "changed")

    def test_the_prefill_of_a_long_value_is_its_shown_text(self):
        data = copy.deepcopy(FORM)
        data["fields"][1]["max_display_chars"] = 4
        form = parse_schema(data)
        shown = texts(form=form)
        self.assertEqual(shown["f_translation"], TRANSLATION[:4] + TRUNCATION_MARKER)
        self.assertIsNone(
            self.corrected(shown["f_translation"], form=form, field_texts=shown)
        )

    def test_a_box_without_prefill_keeps_text_equal_to_the_field(self):
        answers = normalise([textarea("note", TEXT[:10])])
        self.assertEqual(answers["note"], TEXT[:10])


class SpanOffsetTests(SimpleTestCase):
    def marks(self, text, start, end, sent=None):
        shown = texts(text=text)
        sent = shown["f_text"][start:end] if sent is None else sent
        result = [span("marks", start, end, sent, "person")]
        return normalise(result, field_texts=shown)["marks"]

    def test_offsets_are_code_points_and_are_not_converted(self):
        for text in (
            "😀😀 Karim",
            "\U00011107\U00011127 Karim",  # Chakma, outside the BMP
            "first line\r\nKarim",
            "করিম ঢাকায় গেল। Karim",
        ):
            start = text.index("Karim")
            self.assertEqual(
                self.marks(text, start, start + 5),
                [
                    {
                        "start": start,
                        "end": start + 5,
                        "text": "Karim",
                        "labels": ["person"],
                    }
                ],
            )

    def test_offsets_count_the_stubbed_text(self):
        # Label Studio shows <ls-stub></ls-stub> for the script, 19 characters
        text = "<script>x()</script> Karim"
        (mark,) = self.marks(text, 20, 25, sent="Karim")
        self.assertEqual((mark["start"], mark["end"], mark["text"]), (20, 25, "Karim"))

    def test_a_mark_stored_by_an_older_screen_is_exported(self):
        # its text is a list holding the first character, or the whole text
        for kept in (["K"], ["Karim"]):
            (mark,) = self.marks("Karim", 0, 5, sent=kept)
            self.assertEqual(mark["text"], "Karim")
        self.assertIsNone(self.marks("Karim", 0, 5, sent=["z"]))
        self.assertIsNone(self.marks("Karim", 0, 5, sent=["K", "a"]))

    def test_the_text_is_the_slice_of_the_shown_text(self):
        # a new mark over two lines is sent with a literal backslash-n
        (mark,) = self.marks("ab\ncd", 0, 5, sent="ab\\ncd")
        self.assertEqual(mark["text"], "ab\ncd")


class FieldTests(SimpleTestCase):
    def test_the_full_values_of_the_form_s_fields_only(self):
        long = "x" * 30000
        record = {"text": long, "url": "https://x.invalid/", "secret_column": "no"}
        self.assertEqual(
            record_fields(schema(), record),
            {"text": long, "translation": None, "url": "https://x.invalid/"},
        )
        self.assertEqual(
            record_fields(schema(), None),
            {"text": None, "translation": None, "url": None},
        )

    def test_a_field_is_read_from_its_source_column(self):
        data = copy.deepcopy(FORM)
        data["fields"][0]["source"] = "body"
        self.assertEqual(
            record_fields(parse_schema(data), {"body": "বাংলা"})["text"], "বাংলা"
        )


class ShownFieldTests(SimpleTestCase):
    """``shown_fields``: the text the offsets count, where the exported value is not it."""

    def run_marks(self, record, *marks, **kwargs):
        form = kwargs.get("form") or schema()
        shown = task_data_for(form, record, "Bengali", 1)
        text = text_as_shown(shown["f_text"])
        result = [
            span("marks", start, end, text[start:end], "person") for start, end in marks
        ]
        answers = normalise_result(form, result, shown)
        self.assertEqual(len(answers["marks"] or []), len(marks))
        return shown_fields(form, answers, record_fields(form, record), shown)

    def test_nothing_where_the_offsets_index_the_value_itself(self):
        self.assertEqual(self.run_marks({"text": TEXT}, (0, 5)), {})
        self.assertEqual(self.run_marks({"text": TEXT}), {})
        # a script after the last mark moves nothing that is marked
        after = {"text": "Karim <script>x()</script>"}
        self.assertEqual(self.run_marks(after, (0, 5)), {})

    def test_a_cut_value_matters_only_past_the_cut(self):
        data = copy.deepcopy(FORM)
        data["fields"][0]["max_display_chars"] = 5
        form = parse_schema(data)
        self.assertEqual(self.run_marks({"text": TEXT}, (0, 5), form=form), {})
        self.assertEqual(
            self.run_marks({"text": TEXT}, (6, 17), form=form),
            {"text": "Karim" + TRUNCATION_MARKER},
        )

    def test_a_script_before_a_mark(self):
        record = {"text": "<script>x()</script> Karim"}
        self.assertEqual(
            self.run_marks(record, (20, 25)), {"text": "<ls-stub></ls-stub> Karim"}
        )

    def test_a_value_that_is_not_text(self):
        self.assertEqual(self.run_marks({"text": 12345}, (0, 3)), {"text": "12345"})


class PurityTests(SimpleTestCase):
    def test_the_export_modules_run_with_django_made_unimportable(self):
        backend = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
        code = (
            "import sys\n"
            "for m in ('django', 'rest_framework', 'celery'):\n"
            "    sys.modules[m] = None\n"
            "from projects.annotation_schema import normalise, presets\n"
            "schema = presets.preset_schema('web_text_keep_drop')\n"
            "print('OK', len(normalise.normalise_result(schema, [], {})))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=backend,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr.decode()[-500:])
        self.assertIn(b"OK", result.stdout)
