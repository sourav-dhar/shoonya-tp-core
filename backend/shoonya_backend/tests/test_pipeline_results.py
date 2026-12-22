"""P3-1a: the check of one annotation result against its form (design spec B.7).

The result shapes here are what the vendored Label Studio 1.4.0 sends (P0-1, the P1-2 preset run, and a probe of the
same build for this card: cleared controls, the pre-filled box after a reload, spans over several lines).
"""

import copy
import json
import time

from django.test import SimpleTestCase

from projects.annotation_schema.presets import preset_ids, preset_schema
from projects.annotation_schema.results import (
    MAX_ITEMS,
    PREFILL_MARGIN,
    ResultRefused,
    check_result,
    is_submission,
    same_as_prefill,
    text_as_shown,
    visible_questions,
)
from projects.annotation_schema.spec import canonical_dict, parse_schema
from projects.annotation_schema.task_data import task_data_for


def options(*codes):
    return [{"code": code, "label": code.replace("_", " ").title()} for code in codes]


FORM = {
    "format": 1,
    "title": "Every question type",
    "fields": [
        {"name": "text", "title": "Document", "type": "long_text", "primary": True},
        {"name": "translation", "title": "Translation", "type": "text"},
        {"name": "url", "title": "Address", "type": "metadata"},
    ],
    "questions": [
        {
            "name": "decision",
            "title": "Keep it?",
            "type": "single_choice",
            "required": True,
            "options": options("keep", "drop"),
        },
        {
            "name": "reasons",
            "title": "Why drop it?",
            "type": "multi_choice",
            "required": True,
            "min_selected": 2,
            "max_selected": 3,
            "visible_when": {"question": "decision", "any_of": ["drop"]},
            "options": options("spam", "garbled", "adult", "other"),
        },
        {"name": "quality", "title": "Quality", "type": "rating", "min": 1, "max": 5},
        {
            "name": "fluency",
            "title": "Fluency",
            "type": "rating",
            "widget": "stars",
            "min": 1,
            "max": 5,
        },
        {"name": "count", "title": "Errors", "type": "number", "min": 0, "max": 100},
        {
            "name": "whole",
            "title": "Speakers",
            "type": "number",
            "min": 1,
            "max": 9,
            "integer": True,
        },
        {"name": "note", "title": "Comment", "type": "text", "max_chars": 20},
        {
            "name": "corrected",
            "title": "Corrected text",
            "type": "text",
            "required": True,
            "max_chars": 40,
            "target": "translation",
            "prefill_field": "translation",
            "visible_when": {"question": "decision", "any_of": ["keep"]},
        },
        {
            "name": "marks",
            "title": "Names in the text",
            "type": "span_labels",
            "max_spans": 3,
            "labels": options("person", "place"),
        },
        {
            "name": "errors",
            "title": "Errors in the translation",
            "type": "span_labels",
            "required": True,
            "multiple_labels_per_span": True,
            "target": "translation",
            "labels": options("grammar", "spelling"),
            "visible_when": {"question": "decision", "any_of": ["keep"]},
        },
    ],
}

TEXT = "Karim went to Dhaka."
TRANSLATION = "বাজার কোথায়?"


def schema(change=None, **options_for_parse):
    data = copy.deepcopy(FORM)
    if change is not None:
        change({q["name"]: q for q in data["questions"]})
    return parse_schema(data, **options_for_parse)


def texts(text=TEXT, translation=TRANSLATION, form=None):
    fields = {"text": text, "translation": translation, "url": "https://x.invalid/"}
    return task_data_for(form or schema(), fields, "Bengali", 1)


def item(question, kind, value, target="text", **extra):
    result = {
        "id": "id_" + question,
        "from_name": "q_" + question,
        "to_name": "f_" + target,
        "type": kind,
        "value": value,
        "origin": "manual",
    }
    result.update(extra)
    return result


def choices(question, *codes, **kwargs):
    return item(question, "choices", {"choices": list(codes)}, **kwargs)


def textarea(question, *lines, **kwargs):
    return item(question, "textarea", {"text": list(lines)}, **kwargs)


def span(question, start, end, text, *labels, **kwargs):
    value = {"start": start, "end": end, "text": text, "labels": list(labels)}
    return item(question, "labels", value, **kwargs)


def corrected(*lines):
    return textarea("corrected", *(lines or [TRANSLATION]), target="translation")


def error_span():
    return span("errors", 0, 5, TRANSLATION[0:5], "grammar", target="translation")


def kept(*extra):
    """A complete "keep" answer: everything the form requires on submission."""
    return [choices("decision", "keep"), corrected(), error_span()] + list(extra)


def names(result):
    return [entry["from_name"] for entry in result]


class Base(SimpleTestCase):
    def check(self, result, submitting=False, form=None, field_texts=None):
        return check_result(
            form or schema(), result, field_texts or texts(), submitting
        )

    def refused(self, result, code, title=None, **kwargs):
        with self.assertRaises(ResultRefused) as caught:
            self.check(result, **kwargs)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        if title is not None:
            self.assertTrue(
                str(caught.exception).startswith(title + ": "), str(caught.exception)
            )
        return caught.exception


class EveryTypeTests(Base):
    def test_a_full_answer_of_every_type_is_kept_as_it_is(self):
        result = [
            choices("decision", "keep"),
            choices("quality", "4"),
            item("fluency", "rating", {"rating": 4}),
            item("count", "number", {"number": 2.5}),
            item("whole", "number", {"number": 3}),
            textarea("note", "two\nlines"),
            corrected("changed"),
            span("marks", 0, 5, "Karim", "person"),
            span("marks", 14, 19, "Dhaka", "place"),
            error_span(),
        ]
        sent = copy.deepcopy(result)
        self.assertEqual(self.check(result, submitting=True), sent)
        self.assertEqual(result, sent, "the input must not change")

    def test_an_empty_result_is_a_valid_draft(self):
        self.assertEqual(self.check([]), [])

    def test_the_dropped_document_answer(self):
        result = [choices("decision", "drop"), choices("reasons", "spam", "adult")]
        self.assertEqual(self.check(result, submitting=True), result)


class StructureTests(Base):
    def test_the_result_must_be_a_list_of_at_most_500_objects(self):
        for bad in (None, {}, "[]", 5, True):
            with self.assertRaises(ResultRefused) as caught:
                check_result(schema(), bad, texts(), False)
            self.assertEqual(caught.exception.code, "not_a_list")
        self.assertEqual(MAX_ITEMS, 500)
        self.refused([choices("decision", "keep")] * 501, "too_many_items")
        self.refused(["q_decision"], "bad_item")
        self.refused([None], "bad_item")

    def test_unknown_question_names_are_refused(self):
        for name in (
            "q_nothing",
            "decision",
            "f_text",
            "",
            None,
            5,
            ["q_decision"],
        ):
            entry = choices("decision", "keep")
            entry["from_name"] = name
            error = self.refused([entry], "unknown_question")
            self.assertNotIn("nothing", str(error))

    def test_relations_between_marks_are_refused(self):
        relation = {
            "type": "relation",
            "from_id": "a",
            "to_id": "b",
            "direction": "right",
        }
        self.refused([relation], "relation")

    def test_wrong_target_and_wrong_type(self):
        self.refused(
            [choices("decision", "keep", target="translation")],
            "wrong_target",
            "Keep it?",
        )
        self.refused(
            [textarea("decision", "keep")],
            "wrong_type",
            "Keep it?",
        )
        self.refused([item("quality", "rating", {"rating": 4})], "wrong_type")
        self.refused([choices("fluency", "4")], "wrong_type")

    def test_a_value_of_the_wrong_shape(self):
        for value in (None, [], "keep", {}, {"choices": "keep"}, {"choices": [1]}):
            self.refused([item("decision", "choices", value)], "bad_value")
        self.refused([item("note", "textarea", {"text": [None]})], "bad_value")
        self.refused([item("note", "textarea", {"text": 5})], "bad_value")

    def test_a_question_is_answered_once(self):
        self.refused(
            [choices("decision", "keep"), choices("decision", "drop")],
            "answered_twice",
            "Keep it?",
        )

    def test_only_known_keys_are_stored(self):
        entry = choices("decision", "keep", parentID="x", meta={"text": ["x" * 99]})
        entry["value"]["html"] = "<b>"
        entry["score"] = 1
        self.assertEqual(self.check([entry]), [choices("decision", "keep")])

    def test_an_odd_id_or_origin_is_left_out(self):
        entry = choices("decision", "keep")
        entry["id"] = "a\x00b"
        entry["origin"] = {"a": 1}
        (cleaned,) = self.check([entry])
        self.assertNotIn("id", cleaned)
        self.assertNotIn("origin", cleaned)
        entry = choices("decision", "keep")
        entry["id"] = "x#1-_."
        entry["origin"] = "prediction-changed"
        self.assertEqual(self.check([entry]), [entry])


class ChoiceTests(Base):
    def test_unknown_codes_are_refused_and_never_echoed(self):
        for codes in (["maybe"], ["Keep"], ["keep "], ["<script>"]):
            error = self.refused(
                [choices("decision", *codes)], "unknown_code", "Keep it?"
            )
            self.assertNotIn(codes[0], str(error).split(": ", 1)[1])
        self.refused([choices("quality", "6")], "unknown_code", "Quality")
        self.refused([choices("quality", "05")], "unknown_code")
        self.refused(
            [choices("decision", "drop"), choices("reasons", "spam", "nope")],
            "unknown_code",
            "Why drop it?",
        )

    def test_one_answer_for_a_single_choice_and_no_code_twice(self):
        self.refused([choices("decision", "keep", "drop")], "too_many_choices")
        self.refused([choices("quality", "1", "2")], "too_many_choices")
        self.refused(
            [choices("decision", "drop"), choices("reasons", "spam", "spam")],
            "repeated_code",
        )

    def test_an_empty_choice_list_is_no_answer(self):
        self.assertEqual(self.check([choices("decision")]), [])
        self.refused([choices("decision")], "required", "Keep it?", submitting=True)

    def test_a_deprecated_code_is_still_accepted(self):
        data = canonical_dict(schema())
        data["questions"][0]["options"].append(
            {"code": "unsure", "label": "Unsure", "deprecated": True}
        )
        form = parse_schema(data, server_managed=True)
        result = [choices("decision", "unsure")]
        self.assertEqual(self.check(result, submitting=True, form=form), result)


class NumberAndRatingTests(Base):
    def test_numbers_inside_the_range(self):
        for number in (0, 100, 0.001, 99.999):
            result = [item("count", "number", {"number": number})]
            self.assertEqual(self.check(result), result)

    def test_numbers_outside_the_range_or_of_the_wrong_kind(self):
        for number, code in (
            (-1, "out_of_range"),
            (101, "out_of_range"),
            (10**400, "out_of_range"),
            (1.0001, "too_precise"),
            (float("nan"), "bad_value"),
            (float("inf"), "bad_value"),
            (True, "bad_value"),
            ("3", "bad_value"),
            (None, "bad_value"),
        ):
            self.refused([item("count", "number", {"number": number})], code, "Errors")
        self.refused([item("whole", "number", {"number": 2.5})], "not_integer")

    def test_the_zero_of_an_emptied_box_is_no_answer_when_zero_is_outside_the_range(
        self,
    ):
        for zero in (0, 0.0):
            self.assertEqual(
                self.check([item("whole", "number", {"number": zero})]), []
            )

        def needed(questions):
            questions["whole"]["required"] = True

        self.refused(
            kept(item("whole", "number", {"number": 0})),
            "required",
            "Speakers",
            submitting=True,
            form=schema(needed),
        )
        # 0 is an answer where the range holds it
        result = [item("count", "number", {"number": 0})]
        self.assertEqual(self.check(result), result)

    def test_a_whole_number_sent_as_a_float_is_stored_as_an_integer(self):
        (cleaned,) = self.check([item("whole", "number", {"number": 3.0})])
        self.assertIs(type(cleaned["value"]["number"]), int)

    def test_stars(self):
        for rating in (1, 5):
            result = [item("fluency", "rating", {"rating": rating})]
            self.assertEqual(self.check(result), result)
        for rating, code in (
            (6, "out_of_range"),
            (-1, "out_of_range"),
            (2.5, "bad_value"),
            (True, "bad_value"),
            ("4", "bad_value"),
        ):
            self.refused([item("fluency", "rating", {"rating": rating})], code)
        self.assertEqual(self.check([item("fluency", "rating", {"rating": 0})]), [])


class TextTests(Base):
    def test_the_length_limit_counts_code_points_of_the_joined_lines(self):
        ok = [textarea("note", "😀" * 20)]
        self.assertEqual(self.check(ok), ok)
        self.refused([textarea("note", "😀" * 21)], "too_long", "Comment")
        self.refused([textarea("note", "a" * 10, "b" * 10)], "too_long")
        # CRLF is one line break
        self.assertTrue(self.check([textarea("note", "a" * 9 + "\r\n" + "b" * 10)]))

    def test_a_text_as_a_plain_string_is_accepted(self):
        result = [item("note", "textarea", {"text": "hello"})]
        self.assertEqual(self.check(result), [textarea("note", "hello")])

    def test_a_blank_text_is_no_answer(self):
        for lines in ((), ("",), ("  \n\t ",), ("", "")):
            self.assertEqual(self.check([textarea("note", *lines)]), [])
        self.refused(
            [choices("decision", "keep"), corrected("   "), error_span()],
            "required",
            "Corrected text",
            submitting=True,
        )

    def test_a_text_the_database_cannot_hold_is_refused(self):
        for bad in ("a\x00b", "a\ud800b"):
            self.refused([textarea("note", bad)], "unstorable", "Comment")


class PrefilledTextTests(Base):
    def test_an_untouched_prefill_satisfies_a_required_box(self):
        result = kept()
        self.assertEqual(self.check(result, submitting=True), result)

    def test_a_long_prefill_can_still_be_corrected(self):
        # max_chars is 40; the box starts with 100 characters
        long = "x" * 100
        shown = texts(translation=long)
        for answer in (long, long + "!", "y" * (100 + PREFILL_MARGIN)):
            result = [choices("decision", "keep"), corrected(answer)]
            self.assertEqual(self.check(result, field_texts=shown), result)
        self.refused(
            [choices("decision", "keep"), corrected("y" * (101 + PREFILL_MARGIN))],
            "too_long",
            "Corrected text",
            field_texts=shown,
        )

    def test_max_chars_still_counts_where_it_is_the_larger_limit(self):
        def roomy(questions):
            questions["corrected"]["max_chars"] = 5000

        result = [choices("decision", "keep"), corrected("y" * 5000)]
        self.assertEqual(self.check(result, form=schema(roomy)), result)
        self.refused(
            [choices("decision", "keep"), corrected("y" * 5001)],
            "too_long",
            form=schema(roomy),
        )

    def test_an_emptied_box_is_absent_and_refused_on_submission(self):
        self.refused(
            [choices("decision", "keep"), error_span()],
            "required",
            "Corrected text",
            submitting=True,
        )

    def test_the_prefill_label_studio_appends_after_a_reload_is_dropped(self):
        # seen in the probe: update after a reload sends [the stored answer, the pre-fill again]
        source = "pre one\r\npre two"
        for sent, stored in (
            (["corrected", source], "corrected"),
            ([source, source], source),
            (["corrected", source, "pre one\npre two"], "corrected"),
        ):
            cleaned = self.check(
                [choices("decision", "keep"), corrected(*sent)],
                field_texts=texts(translation=source),
            )
            self.assertEqual(cleaned[1]["value"]["text"], [stored])

    def test_same_as_prefill_ignores_only_the_kind_of_line_break(self):
        self.assertTrue(same_as_prefill("a\nb", "a\r\nb"))
        self.assertTrue(same_as_prefill("a\r\nb", "a\nb"))
        self.assertFalse(same_as_prefill("a\nb ", "a\nb"))
        self.assertFalse(same_as_prefill("", "a"))


class HiddenAnswerTests(Base):
    def test_hidden_answers_are_removed(self):
        result = [
            choices("decision", "keep"),
            choices("reasons", "spam", "adult"),
            corrected("x"),
        ]
        self.assertEqual(names(self.check(result)), ["q_decision", "q_corrected"])

    def test_the_hidden_prefilled_box_and_hidden_spans_are_removed(self):
        result = [
            choices("decision", "drop"),
            choices("reasons", "spam", "adult"),
            corrected(),
            error_span(),
        ]
        self.assertEqual(
            names(self.check(result, submitting=True)), ["q_decision", "q_reasons"]
        )

    def test_a_hidden_answer_is_not_judged_before_it_is_removed(self):
        # LS fires hotkeys of hidden views and keeps a hidden pre-fill of any length: none of it may refuse the save
        result = [
            choices("decision", "drop"),
            corrected("y" * 500),
            span("errors", 90, 99, "no", "nope", target="translation"),
        ]
        self.assertEqual(names(self.check(result)), ["q_decision"])

    def test_without_the_source_answer_the_dependants_are_hidden(self):
        result = [choices("reasons", "spam"), corrected()]
        self.assertEqual(self.check(result), [])

    def test_visible_questions(self):
        def shown(result, form=None):
            return [q.name for q in visible_questions(form or schema(), result)]

        always = ["decision", "quality", "fluency", "count", "whole", "note"]
        self.assertEqual(shown([]), always + ["marks"])
        self.assertEqual(
            shown([choices("decision", "drop")]),
            ["decision", "reasons"] + always[1:] + ["marks"],
        )
        self.assertEqual(
            shown([choices("decision", "keep")]),
            always + ["corrected", "marks", "errors"],
        )
        # junk in a result never breaks the helper
        self.assertEqual(
            shown([None, 5, {"from_name": "q_decision"}]), always + ["marks"]
        )
        self.assertEqual(shown("nonsense"), always + ["marks"])

    def test_retired_and_empty_questions_are_not_asked_but_keep_their_answers(self):
        data = canonical_dict(schema())
        by_name = {q["name"]: q for q in data["questions"]}
        by_name["corrected"]["retired"] = True
        for label in by_name["errors"]["labels"]:
            label["deprecated"] = True
        form = parse_schema(data, server_managed=True)
        asked = [q.name for q in visible_questions(form, kept())]
        self.assertNotIn("corrected", asked)
        self.assertNotIn("errors", asked)
        # not required any more
        self.check([choices("decision", "keep")], submitting=True, form=form)
        # old answers survive a reviewer's save
        self.assertEqual(self.check(kept(), submitting=True, form=form), kept())
        # but not once their condition no longer holds
        dropped = [choices("decision", "drop"), corrected()]
        self.assertEqual(names(self.check(dropped, form=form)), ["q_decision"])


class SubmissionTests(Base):
    def test_required_only_on_submission(self):
        self.assertEqual(self.check([]), [])
        self.refused([], "required", "Keep it?", submitting=True)
        self.refused(
            [choices("decision", "drop")], "required", "Why drop it?", submitting=True
        )

    def test_min_and_max_selected_only_on_submission(self):
        few = [choices("decision", "drop"), choices("reasons", "spam")]
        many = [
            choices("decision", "drop"),
            choices("reasons", "spam", "garbled", "adult", "other"),
        ]
        self.assertEqual(self.check(few), few)
        self.assertEqual(self.check(many), many)
        self.refused(few, "too_few", "Why drop it?", submitting=True)
        self.refused(many, "too_many_choices", "Why drop it?", submitting=True)

    def test_min_selected_of_an_optional_question_applies_once_it_is_answered(self):
        def optional(questions):
            questions["reasons"]["required"] = False

        form = schema(optional)
        self.check([choices("decision", "drop")], submitting=True, form=form)
        self.refused(
            [choices("decision", "drop"), choices("reasons", "spam")],
            "too_few",
            submitting=True,
            form=form,
        )

    def test_a_required_span_question_needs_a_mark(self):
        result = [choices("decision", "keep"), corrected()]
        self.assertEqual(self.check(result), result)
        self.refused(result, "required", "Errors in the translation", submitting=True)
        self.check(kept(), submitting=True)


class SpanTests(Base):
    def marks(self, text, start, end, chosen, **kwargs):
        return self.check(
            [span("marks", start, end, chosen, "person")],
            field_texts=texts(text),
            **kwargs
        )[0]["value"]

    def span_refused(self, text, start, end, chosen, code="span_mismatch"):
        self.refused(
            [span("marks", start, end, chosen, "person")],
            code,
            "Names in the text",
            field_texts=texts(text),
        )

    def test_offsets_count_code_points(self):
        text = "😀 👨‍👩‍👧 hello world again"
        self.assertEqual(self.marks(text, 14, 19, "world")["text"], "world")
        self.span_refused(text, 18, 23, "world")  # UTF-16 units

    def test_crlf_counts_as_two(self):
        text = "first line\r\nsecond line with a target word"
        self.marks(text, 31, 37, "target")
        self.span_refused(text, 30, 36, "target")

    def test_a_span_over_line_breaks_in_the_shapes_label_studio_sends(self):
        for text, start, end, fresh, reloaded in (
            ("hello one\ntwo world", 6, 13, "one\\ntwo", "onetwo"),
            ("hello one\r\ntwo world", 6, 14, "one\\n\\ntwo", "onetwo"),
            ("hello one\n\ntwo world", 6, 14, "one\\n\\ntwo", "onetwo"),
        ):
            for sent in (fresh, reloaded, text[start:end]):
                value = self.marks(text, start, end, sent)
                self.assertEqual(value["text"], text[start:end], sent)

    def test_whitespace_the_screen_collapses_does_not_count(self):
        # what 1.4.0 sends for a new mark, then after a reload
        for text, start, end, sent in (
            ("one  two   three", 0, 16, "one two three"),
            ("one\ttwo three", 0, 7, "one two"),
            ("one two   \n   three four", 4, 19, "two\\nthree"),
            ("one two   \n   three four", 4, 19, "two      three"),
            ("one \n \n two", 0, 11, "one\\n\\ntwo"),
            ("one \n \n two", 0, 11, "one   two"),
            ("one  \r\n  two", 0, 12, "one\\n\\ntwo"),
            ("one  \r\n  two", 0, 12, "one    two"),
            (TEXT, 0, 5, "Karim "),
            # a line break the selection picked up beyond the mark
            (TEXT, 0, 5, "Karim\\n"),
            # a backslash-n of the document's own next to a real line break
            ("a\\nb c\nd", 0, 8, "a\\nb c\\nd"),
        ):
            value = self.marks(text, start, end, sent)
            self.assertEqual(value["text"], text[start:end], repr(sent))
        self.span_refused("one  two   three", 0, 16, "one two")
        self.span_refused("one  two   three", 0, 16, "one too three")

    def word_marks(self, text, start, end, sent):
        data = copy.deepcopy(FORM)
        data["fields"][0]["span_granularity"] = "word"
        return self.check(
            [span("marks", start, end, sent, "person")],
            form=parse_schema(data),
            field_texts=texts(text),
        )

    def test_a_word_field_takes_the_selection_read_before_it_was_widened(self):
        for text, start, end, sent in (
            ("alpha beta gamma delta", 6, 16, "eta gam"),
            ("আমি বাংলায় গান গাই", 4, 11, "লা"),
            ("alpha beta\ngamma delta", 6, 16, "eta\\ngam"),
            ("alpha beta\ngamma delta", 6, 16, "betagamma"),
            ("alpha  beta   gamma", 0, 19, "pha beta gam"),
            ("one, two. three", 5, 8, "wo"),
        ):
            (mark,) = self.word_marks(text, start, end, sent)
            self.assertEqual(mark["value"]["text"], text[start:end], repr(sent))
        # a symbol field (the default) does not
        self.span_refused("alpha beta gamma delta", 6, 16, "eta gam")

    def test_a_word_field_still_refuses_other_words_and_shifted_offsets(self):
        for text, start, end, sent in (
            ("alpha beta gamma", 0, 5, "gamma"),
            ("alpha beta gamma", 0, 5, ""),
            ("alpha beta gamma", 0, 5, "  "),
            ("alpha beta gamma", 0, 5, "\\n"),
            ("😀😀😀 first\nsecond word here", 20, 24, "word"),
        ):
            with self.assertRaises(ResultRefused) as caught:
                self.word_marks(text, start, end, sent)
            self.assertEqual(caught.exception.code, "span_mismatch", repr(sent))

    def test_the_list_an_older_screen_stored_for_a_mark_s_text(self):
        # before P3-2 an update stored value.text[0] of a mark, wrapped: its first character, later the whole text
        for text, start, end, kept in (
            ("Karim went", 0, 5, ["K"]),
            ("Karim went", 0, 5, ["Karim"]),
            ("😀 Karim went", 2, 7, ["K"]),
            ("one  two", 0, 8, ["one two"]),
            ("one\ntwo", 0, 7, ["one\\ntwo"]),
            # a selection that began with the line break before the word: its first character is the backslash
            ("one\ntwo", 3, 7, ["\\"]),
        ):
            value = self.marks(text, start, end, kept)
            self.assertEqual(value["text"], text[start:end], repr(kept))
        self.span_refused("Karim went", 0, 5, ["w"])
        self.span_refused("Karim went", 1, 6, ["K"])  # shifted offsets
        for wrong in ([], ["K", "a"], [1], [None], [["K"]], None, {"0": "K"}):
            self.span_refused("Karim went", 0, 5, wrong, code="bad_value")

    def test_an_older_screen_s_mark_in_a_word_field(self):
        # the first character of the selection as it was before the mark was widened to whole words
        (mark,) = self.word_marks("alpha beta gamma", 6, 16, ["e"])
        self.assertEqual(mark["value"]["text"], "beta gamma")
        with self.assertRaises(ResultRefused):
            self.word_marks("alpha beta gamma", 6, 16, ["z"])

    def test_a_stored_mark_whose_label_was_removed_does_not_block_the_save(self):
        # the screen loads it without "labels" and sends it back that way every time
        stale = item(
            "errors",
            "labels",
            {"start": 0, "end": 5, "text": TRANSLATION[0:5]},
            target="translation",
        )
        self.assertEqual(
            names(self.check([choices("decision", "keep"), stale])), ["q_decision"]
        )
        self.check(kept(stale), submitting=True)
        self.refused(
            [choices("decision", "keep"), corrected(), stale],
            "required",
            "Errors in the translation",
            submitting=True,
        )

    def test_the_item_cap_leaves_room_for_every_mark_a_question_allows(self):
        def most(questions):
            questions["marks"]["max_spans"] = 500
            questions["errors"]["max_spans"] = 500

        form = schema(most)
        mark = span("marks", 0, 5, "Karim", "person")
        error = error_span()
        result = [choices("decision", "keep"), corrected()]
        result += [mark] * 500 + [error] * 500
        self.assertEqual(len(self.check(result, submitting=True, form=form)), 1002)
        self.refused([mark] * 501, "too_many_spans", form=form)
        self.refused([mark] * 1500, "too_many_items", form=form)

    def test_a_literal_backslash_n_in_the_document(self):
        text = "a\\nb and a\nb"
        self.assertEqual(self.marks(text, 0, 4, "a\\nb")["text"], "a\\nb")
        self.assertEqual(self.marks(text, 9, 12, "a\\nb")["text"], "a\nb")
        self.span_refused(text, 0, 4, "a\nb")

    def test_offsets_label_studio_gets_wrong_are_refused_not_stored(self):
        # 1.4.0 counts the text before the marked line in UTF-16 units: "word" is at 17..21, it sends 20..24.
        # The server does not guess: the screen has to send code points (frontend).
        self.span_refused("😀😀😀 first\nsecond word here", 20, 24, "word")

    def test_a_script_stub_is_what_the_offsets_count(self):
        text = "before <script>alert(1)</script> middle <iframe src=x></iframe> after target"
        self.marks(text, 60, 66, "target")
        # offsets counted in the stored text (before the rewrite) do not match
        raw = text + " and some more words after it"
        self.marks(raw, 60, 66, "target")
        at = raw.index("target")
        self.span_refused(raw, at, at + 6, "target")
        stub = "a <script>x</script> b"
        self.assertEqual(
            self.marks(stub, 2, 21, "<ls-stub></ls-stub>")["text"],
            "<ls-stub></ls-stub>",
        )
        self.span_refused(stub, 2, 10, "<script>")

    def test_text_as_shown_follows_the_regular_expressions_of_label_studio(self):
        stub = "<ls-stub></ls-stub>"
        for raw, shown in (
            ("plain", "plain"),
            (
                "a<script>1</script>b<script x>2</script>c",
                "a" + stub + "b" + stub + "c",
            ),
            ("<iframe/>x<iframe a></iframe>", stub + "x" + stub),
            ("<scripts></script>", "<scripts></script>"),
            ("<SCRIPT></SCRIPT>", "<SCRIPT></SCRIPT>"),
            # \b of JavaScript is ASCII: a Bengali letter ends the word
            ("<scriptব></script>", stub),
            # "." of JavaScript stops at every line terminator
            ("<script>\n</script>", "<script>\n</script>"),
            ("<script>\r</script>", "<script>\r</script>"),
            ("<script>\u2028</script>", "<script>\u2028</script>"),
            ("<script>\x0b\x0c\x85</script>", stub),
            (
                "<head><script>1</script></head><script>2</script>",
                "<head><!--ls-stub></ls-stub--></head>" + stub,
            ),
        ):
            self.assertEqual(text_as_shown(raw), shown, repr(raw))

    def test_a_hostile_line_of_tags_does_not_stall_the_rewrite(self):
        # imported web text: opening tags whose closing tag is missing, or comes only once
        began = time.monotonic()
        for opener, closer in (
            ("<head", "</head>"),
            ("<head>", "</head>"),
            ("<script ", "</script>"),
            ("<iframe ", "</iframe>"),
        ):
            many = opener * (100000 // len(opener))
            for text in (many, closer + many, many + closer):
                text_as_shown(text)
        self.assertLess(time.monotonic() - began, 3)

    def test_bounds(self):
        for start, end in (
            (-1, 4),
            (3, 3),
            (5, 2),
            (0, 999),
            (20, 21),
            (0.5, 5),
            (True, 5),
            ("0", 5),
            (None, 5),
        ):
            self.span_refused(TEXT, start, end, "Karim", code="span_outside")

    def test_the_text_must_match(self):
        self.span_refused(TEXT, 0, 5, "Dhaka")
        self.span_refused(TEXT, 0, 5, "Kar")
        # one string in a list is what the older screens stored: see the test of that shape
        for text in (None, ["K", "a"], 5):
            self.span_refused(TEXT, 0, 5, text, code="bad_value")

    def test_a_span_beyond_the_displayed_cut(self):
        def change(data):
            data["fields"][0]["max_display_chars"] = 5

        data = copy.deepcopy(FORM)
        change(data)
        form = parse_schema(data)
        shown = texts(TEXT, form=form)
        self.assertEqual(shown["f_text"], "Karim [truncated]")
        self.refused(
            [span("marks", 14, 19, "Dhaka", "person")],
            "span_outside",
            form=form,
            field_texts=shown,
        )

    def test_labels(self):
        self.refused(
            [span("marks", 0, 5, "Karim", "city")],
            "unknown_code",
            "Names in the text",
        )
        self.refused(
            [span("marks", 0, 5, "Karim", "person", "place")], "too_many_labels"
        )
        both = span(
            "errors",
            0,
            5,
            TRANSLATION[0:5],
            "grammar",
            "spelling",
            target="translation",
        )
        self.assertIn(both, self.check([choices("decision", "keep"), both]))
        for labels in (["grammar", "grammar"], [5], "grammar"):
            bad = copy.deepcopy(both)
            bad["value"]["labels"] = labels
            with self.assertRaises(ResultRefused):
                self.check([choices("decision", "keep"), bad])

    def test_a_mark_without_a_label_is_no_answer(self):
        self.assertEqual(self.check([span("marks", 0, 5, "Karim")]), [])

    def test_max_spans_also_on_a_draft(self):
        four = [span("marks", i, i + 1, TEXT[i], "person") for i in range(4)]
        self.assertEqual(len(self.check(four[:3])), 3)
        self.refused(four, "too_many_spans", "Names in the text")


class SubmissionStatusTests(SimpleTestCase):
    def test_which_requests_hand_in_work(self):
        for status in (
            "labeled",
            "accepted",
            "accepted_with_minor_changes",
            "accepted_with_major_changes",
            "validated",
            "validated_with_changes",
        ):
            for key in ("annotation_status", "review_status", "supercheck_status"):
                self.assertTrue(is_submission({key: status}, partial=False), status)
                self.assertTrue(is_submission({key: status}, partial=True), status)
        for status in (
            "unlabeled",
            "draft",
            "skipped",
            "unreviewed",
            "to_be_revised",
            "unvalidated",
            "rejected",
            None,
            ["labeled"],
            {"labeled": 1},
        ):
            data = {"annotation_status": status}
            self.assertFalse(is_submission(data, partial=False), status)
        self.assertFalse(is_submission({}, partial=False))

    def test_only_an_update_can_be_an_auto_save(self):
        data = {"annotation_status": "labeled", "auto_save": False}
        self.assertFalse(is_submission(data, partial=True))
        self.assertTrue(is_submission(data, partial=False))


class RecordedShapeTests(SimpleTestCase):
    """The bodies the real screen posted for the presets in the P1-2 browser run (ids and origin removed there)."""

    RECORDED = {
        "web_text_keep_drop": [
            ("decision", "choices", {"choices": ["drop"]}),
            ("drop_reasons", "choices", {"choices": ["spam_ads", "wrong_language"]}),
            ("quality", "choices", {"choices": ["4"]}),
            ("note", "textarea", {"text": ['এটি একটি মন্তব্য & "quotes"']}),
        ],
        "translation_correctness": [
            ("is_correct", "choices", {"choices": ["has_errors"]}),
            ("corrected", "textarea", {"text": ["বাজার কোথায় আছে?"]}),
            ("error_types", "choices", {"choices": ["omission", "grammar"]}),
            ("adequacy", "choices", {"choices": ["4"]}),
            ("fluency", "rating", {"rating": 4}),
        ],
    }

    def test_recorded_results_pass_unchanged(self):
        for preset, items in self.RECORDED.items():
            self.assertIn(preset, preset_ids())
            form = preset_schema(preset)
            targets = {q.name: q.target for q in form.questions}
            result = [
                {
                    "from_name": "q_" + name,
                    "to_name": "f_" + targets[name],
                    "type": kind,
                    "value": value,
                }
                for name, kind, value in items
            ]
            data = task_data_for(form, {}, "Bengali", 1)
            self.assertEqual(
                check_result(form, json.loads(json.dumps(result)), data, True), result
            )


class ContractTests(SimpleTestCase):
    def test_only_a_parsed_schema_is_taken(self):
        with self.assertRaises(TypeError):
            check_result(FORM, [], {}, False)
        with self.assertRaises(TypeError):
            visible_questions(FORM, [])

    def test_the_refusal_carries_the_message_the_code_and_the_question(self):
        with self.assertRaises(ResultRefused) as caught:
            check_result(schema(), [], texts(), True)
        error = caught.exception
        self.assertEqual(error.question, "decision")
        self.assertEqual(error.message, "Keep it?: Please answer this question.")
        self.assertEqual(str(error), error.message)
        self.assertNotIn("q_", error.message)
        self.assertIsInstance(error, ValueError)
