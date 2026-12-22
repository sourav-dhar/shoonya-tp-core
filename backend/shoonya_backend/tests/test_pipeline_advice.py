"""P8-3: advice on a handed-in answer of a custom project: copied source, wrong script, very short or long.

``projects.annotation_schema.advice.advise(schema, result, task_data, project_language)`` reads the cleaned result
(what ``check_result`` returns) and returns ``[{question, code, message}]``. It only ever says something about a
publishable text answer (text of the dataset, not a comment), and it stays silent where it cannot know.
"""

import unicodedata
from unittest import mock

from django.test import SimpleTestCase

from projects.annotation_schema.advice import advise
from projects.annotation_schema.presets import preset_schema
from projects.annotation_schema.results import check_result
from projects.annotation_schema.spec import parse_schema
from projects.annotation_schema.task_data import task_data_for

#: sentences of ordinary length, one a script
ENGLISH = "The children walked to the school near the river."
BENGALI = "শিশুরা নদীর পাশের স্কুলে হেঁটে গিয়েছিল।"
SYLHETI = "পুয়াইনতে গাঙর কান্দার ইস্কুলো আটিয়া গেছলা।"
ROMAN = "Cherai rok twima kisil ni school o himui thangkha."
CHAKMA = "𑄌𑄨𑄇𑄮𑄚𑄮 𑄉𑄌𑄴 𑄃𑄳𑄆𑄬𑄌𑄴"
SYLOTI = "ꠡꠤꠟꠐꠤ ꠚꠥꠀꠃꠘ"


def answer(question, text, target):
    return {
        "from_name": "q_" + question,
        "to_name": "f_" + target,
        "type": "textarea",
        "value": {"text": [text]},
    }


def chosen(question, code, target):
    return {
        "from_name": "q_" + question,
        "to_name": "f_" + target,
        "type": "choices",
        "value": {"choices": [code]},
    }


class Case(SimpleTestCase):
    def codes(self, schema, items, fields, record_language="Bengali", project=None):
        data = task_data_for(schema, fields, record_language, 1)
        cleaned = check_result(schema, items, data, submitting=False)
        found = advise(schema, cleaned, data, project)
        for entry in found:
            self.assertEqual(set(entry), {"question", "code", "message"})
        return [entry["code"] for entry in found]


class WritingCase(Case):
    """``dialect_writing``: a source sentence, the dialect to write it in (``target_dialect``), a publishable box."""

    schema = preset_schema("dialect_writing")

    def written(self, text, dialect="Sylheti", source=BENGALI, script=None, **kwargs):
        items = [
            chosen("can_write", "written", "source"),
            answer("dialect_text", text, "source"),
        ]
        if script:
            items.append(chosen("script", script, "source"))
        fields = {"source": source, "target_dialect": dialect}
        return self.codes(self.schema, items, fields, **kwargs)


class SameAsSourceTests(WritingCase):
    def test_the_source_copied_into_the_answer(self):
        self.assertEqual(self.written(BENGALI), ["same_as_source"])

    def test_spaces_line_breaks_and_composition_do_not_make_it_different(self):
        spaced = "  " + BENGALI.replace(" ", " \n ") + " "
        self.assertEqual(self.written(spaced), ["same_as_source"])
        # one letter composed, and the same letter as two code points
        self.assertEqual(
            self.written(
                "cafe\u0301 by the old river", "Mizo", "caf\u00e9 by the old river"
            ),
            ["same_as_source"],
        )

    def test_a_copied_source_of_another_script_is_said_once(self):
        self.assertEqual(self.written(ENGLISH, "Sylheti", ENGLISH), ["same_as_source"])

    def test_without_letters_a_copy_is_expected(self):
        self.assertEqual(self.written("২০২৪ - ১২", source="২০২৪ - ১২"), [])

    def test_a_different_answer(self):
        self.assertEqual(self.written(SYLHETI), [])


class WrongScriptTests(WritingCase):
    def test_bengali_script_dialects(self):
        for dialect in (
            "Sylheti",
            "Khas Bangla",
            "Noakhali",
            "Chittagonian",
            "Cumilla",
        ):
            self.assertEqual(self.written(ENGLISH, dialect), ["wrong_script"], dialect)
            self.assertEqual(self.written(SYLHETI, dialect), [], dialect)

    def test_sylheti_nagri_is_sylheti(self):
        self.assertEqual(self.written(SYLOTI, "Sylheti", "ꠀꠢꠣ"), [])

    def test_kokborok_is_written_in_roman_script(self):
        self.assertEqual(self.written(ROMAN, "Kokborok"), [])
        self.assertEqual(self.written(BENGALI + " আরও", "Kokborok"), ["wrong_script"])

    def test_chakma(self):
        self.assertEqual(self.written(CHAKMA, "Chakma"), [])
        self.assertEqual(self.written(SYLHETI, "Chakma"), ["wrong_script"])

    def test_the_message_names_the_question_and_the_language_and_nothing_sent(self):
        data = task_data_for(
            self.schema,
            {"source": BENGALI, "target_dialect": " sylheti "},
            "Bengali",
            1,
        )
        items = [
            chosen("can_write", "written", "source"),
            answer("dialect_text", ENGLISH, "source"),
        ]
        (found,) = advise(
            self.schema, check_result(self.schema, items, data, False), data, None
        )
        self.assertEqual(found["question"], "dialect_text")
        self.assertEqual(
            found["message"],
            "Write the sentence in the dialect: most of the text is not in the script usual for Sylheti.",
        )

    def test_a_few_words_of_another_script_are_fine(self):
        self.assertEqual(self.written(SYLHETI + " school bus"), [])

    def test_vowel_signs_count_with_their_letters(self):
        """As many Bengali characters as English ones: signs are part of the script, not less than letters."""
        self.assertEqual(self.written("আমি office যাই"), [])

    def test_an_accent_belongs_to_no_script(self):
        # letters that no single code point writes, so the accents stay marks after composition
        self.assertEqual(self.written("q\u0301\u0302 q\u0301\u0302 " * 4, "Mizo"), [])

    def test_an_annotator_who_says_roman_or_mixed_is_believed(self):
        for script in ("romanised", "mixed"):
            self.assertEqual(self.written(ROMAN, script=script), [], script)
        self.assertEqual(self.written(ROMAN, script="bengali_script"), ["wrong_script"])

    def test_digits_and_signs_are_in_no_script(self):
        self.assertEqual(self.written("12345 !!! 67890 ??? 12345 ///"), [])

    def test_the_record_declaration_counts_before_the_project(self):
        self.assertEqual(self.written(ROMAN, "Kokborok", project="Bengali"), [])

    def test_the_project_language_when_the_record_declares_none(self):
        self.assertEqual(self.written(ENGLISH, "", project="Sylheti"), ["wrong_script"])
        self.assertEqual(self.written(SYLHETI, "", project="Sylheti"), [])

    def test_unknown_languages_are_silent(self):
        for dialect, project in (
            ("", None),
            ("syl", "Sylheti"),  # declared, but not a name we know: no guessing
            ("Telugu", None),
            ("", "Telugu"),
        ):
            self.assertEqual(
                self.written(ENGLISH, dialect, project=project), [], (dialect, project)
            )

    def test_the_language_of_the_record_is_not_that_of_a_newly_written_text(self):
        """A record's language describes its source; a text written from it may be a translation."""
        self.assertEqual(self.written(ENGLISH, "", record_language="Bengali"), [])


class LengthTests(WritingCase):
    def test_very_short(self):
        self.assertEqual(self.written("পুয়াইন"), ["very_short"])

    def test_very_long(self):
        self.assertEqual(self.written((SYLHETI + " ") * 4), ["very_long"])

    def test_up_to_three_times_shorter_or_longer_is_ordinary(self):
        source = "ক" * 30
        for length, expected in (
            (9, ["very_short"]),
            (10, []),
            (90, []),
            (91, ["very_long"]),
        ):
            self.assertEqual(
                self.written("খ" * length, source=source), expected, length
            )

    def test_a_short_source_says_little_about_a_short_answer(self):
        self.assertEqual(self.written("অয়", source="হ্যাঁ।"), [])
        self.assertEqual(self.written("খ" * 61, source="হ্যাঁ।"), ["very_long"])
        self.assertEqual(self.written("খ" * 60, source="হ্যাঁ।"), [])

    def test_the_length_is_said_with_the_wrong_script(self):
        self.assertEqual(self.written("ok"), ["wrong_script", "very_short"])

    def test_a_source_that_was_cut_has_no_length_to_compare_with(self):
        schema = preset_schema("dialect_writing")
        data = task_data_for(
            schema, {"source": "ক" * 30000, "target_dialect": "Sylheti"}, "Bengali", 1
        )
        items = [
            chosen("can_write", "written", "source"),
            answer("dialect_text", SYLHETI, "source"),
        ]
        self.assertEqual(advise(schema, items, data, None), [])


class CorrectionTests(Case):
    """Pre-filled boxes: ``corrected`` of ``translation_correctness`` (asked for only when something is wrong) and of
    ``dialect_validation`` (always there, optional)."""

    def translation(
        self, text, is_correct="has_errors", target_language="Bengali", **kwargs
    ):
        schema = preset_schema("translation_correctness")
        items = [
            chosen("is_correct", is_correct, "translation"),
            answer("corrected", text, "translation"),
        ]
        fields = {
            "source": ENGLISH,
            "translation": BENGALI,
            "target_language": target_language,
        }
        return self.codes(schema, items, fields, "English", **kwargs)

    def test_a_correction_that_was_asked_for_and_not_made(self):
        self.assertEqual(self.translation(BENGALI), ["same_as_source"])

    def test_a_correction_of_only_spaces_or_capitals_is_a_correction(self):
        schema = preset_schema("translation_correctness")
        for prefill, corrected, language in (
            (
                "agartala is the capital of tripura.",
                "Agartala is the capital of Tripura.",
                "English",
            ),
            (
                "They play foot ball near the river.",
                "They play football near the river.",
                "English",
            ),
            ("শিশুরা নদীরপাশের স্কুলে হেঁটে গিয়েছিল।", BENGALI, "Bengali"),
        ):
            items = [
                chosen("is_correct", "has_errors", "translation"),
                answer("corrected", corrected, "translation"),
            ]
            fields = {
                "source": "আগরতলা",
                "translation": prefill,
                "target_language": language,
            }
            self.assertEqual(self.codes(schema, items, fields), [], corrected)

    def test_more_space_around_an_unchanged_text_is_no_correction(self):
        spaced = "  " + BENGALI.replace(" ", "  ") + "\n"
        self.assertEqual(self.translation(spaced), ["same_as_source"])

    def test_the_project_language_does_not_judge_the_proof_reading_of_another(self):
        schema = parse_schema(
            {
                "format": 1,
                "title": "Proof-read",
                "fields": [
                    {
                        "name": "text",
                        "title": "Sentence",
                        "type": "text",
                        "primary": True,
                    }
                ],
                "questions": [
                    {
                        "name": "proofread",
                        "title": "Proof-read it",
                        "type": "text",
                        "prefill_field": "text",
                    }
                ],
            }
        )
        items = [answer("proofread", ENGLISH.replace("river", "stream"), "text")]
        fields = {"text": ENGLISH}
        for record_language in ("English", "Telugu"):
            found = self.codes(schema, items, fields, record_language, "Bengali")
            self.assertEqual(found, [], record_language)

    def test_the_source_copied_into_a_correction(self):
        self.assertEqual(self.translation(ENGLISH), ["same_as_source"])

    def test_a_correction_in_the_wrong_script(self):
        roman = "Shishura nodir pasher school-e hete giyechilo."
        self.assertEqual(self.translation(roman), ["wrong_script"])

    def test_the_record_language_is_used_only_when_it_is_that_of_the_pre_fill(self):
        roman = "Shishura nodir pasher school-e hete giyechilo."
        # the record is English (its source), the box holds Bengali: no word on the script
        self.assertEqual(self.translation(roman, target_language=""), [])

    def validation(self, text, record_language="Bengali"):
        schema = preset_schema("dialect_validation")
        items = [answer("corrected", text, "dialect_text")]
        fields = {
            "standard_bengali": BENGALI,
            "dialect_text": SYLHETI,
            "claimed_dialect": "Sylheti",
        }
        return self.codes(schema, items, fields, record_language)

    def test_an_optional_box_left_as_it_was_says_nothing(self):
        self.assertEqual(self.validation(SYLHETI), [])

    def test_the_record_language_of_a_corrected_text(self):
        self.assertEqual(self.validation(ENGLISH), ["wrong_script"])
        self.assertEqual(self.validation(ENGLISH, "Telugu"), [])

    def test_a_required_box_filled_with_the_source_itself_and_left(self):
        schema = parse_schema(
            {
                "format": 1,
                "title": "Rewrite",
                "fields": [
                    {
                        "name": "text",
                        "title": "Sentence",
                        "type": "text",
                        "primary": True,
                    }
                ],
                "questions": [
                    {
                        "name": "rewrite",
                        "title": "Rewrite it",
                        "type": "text",
                        "required": True,
                        "prefill_field": "text",
                    }
                ],
            }
        )
        items = [answer("rewrite", BENGALI, "text")]
        self.assertEqual(
            self.codes(schema, items, {"text": BENGALI}), ["same_as_source"]
        )


#: more combining marks on one letter than any script writes
FLOOD = "a" + "\u0301" * 40


class CostTests(Case):
    """A record or an answer may be built to be slow to normalise (a flood of combining marks), and a form may ask
    many questions about the same texts."""

    schema = parse_schema(
        {
            "format": 1,
            "title": "Three boxes",
            "fields": [
                {"name": "text", "title": "Sentence", "type": "text", "primary": True},
                {"name": "other", "title": "Other", "type": "text"},
            ],
            "questions": [
                {
                    "name": "box_%d" % number,
                    "title": "Box %d" % number,
                    "type": "text",
                    "publishable": True,
                }
                for number in range(3)
            ],
        }
    )

    def normalised(self, fields, answer_text):
        """The codes, and every text that was handed to ``unicodedata.normalize``."""
        items = [answer("box_%d" % number, answer_text, "text") for number in range(3)]
        real = unicodedata.normalize
        with mock.patch(
            "projects.annotation_schema.advice.unicodedata.normalize", side_effect=real
        ) as normalize:
            codes = self.codes(self.schema, items, fields, project="Sylheti")
        return codes, [call[0][1] for call in normalize.call_args_list]

    def test_each_field_is_normalised_once(self):
        codes, seen = self.normalised({"text": BENGALI, "other": ENGLISH}, SYLHETI)
        self.assertEqual(codes, [])
        self.assertEqual(seen.count(BENGALI), 1)
        self.assertEqual(seen.count(ENGLISH), 1)

    def test_no_advice_on_an_answer_flooded_with_combining_marks(self):
        codes, seen = self.normalised({"text": BENGALI, "other": ""}, ENGLISH + FLOOD)
        self.assertEqual(codes, [])
        self.assertFalse([text for text in seen if FLOOD in text])

    def test_a_flooded_field_is_left_out_of_the_comparisons(self):
        fields = {"text": BENGALI + FLOOD, "other": ENGLISH}
        codes, seen = self.normalised(fields, ENGLISH)
        self.assertEqual(codes, ["same_as_source"] * 3)
        self.assertFalse([text for text in seen if FLOOD in text])


class CommentTests(Case):
    def test_a_box_that_is_not_part_of_the_dataset_gets_no_advice(self):
        schema = preset_schema("compare_two_texts")
        items = [answer("why", ENGLISH, "text_a")]
        fields = {"text_a": ENGLISH, "text_b": BENGALI}
        self.assertEqual(self.codes(schema, items, fields, project="Sylheti"), [])

    def test_nothing_about_no_answer(self):
        schema = preset_schema("dialect_writing")
        data = task_data_for(schema, {"source": BENGALI}, "Bengali", 1)
        for result in ([], None, "x", [None], [{"from_name": "q_dialect_text"}]):
            self.assertEqual(advise(schema, result, data, "Sylheti"), [], result)
