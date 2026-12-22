"""P2-6: the made-up demo rows of ``compare_two_texts`` and ``dialect_writing``.

The rows of these two presets must not be mistaken for data: every text an annotator reads says that it is an example,
and nothing in them is presented as dialect text (the writing preset gives a standard Bengali or English sentence and
the name of the dialect to write it in; the dialect text itself is what a person who speaks it writes).
"""

from django.test import SimpleTestCase

from projects.annotation_schema import presets
from projects.annotation_schema.demo_rows import BENGALI, ENGLISH, HOSTILE, demo_rows
from utils.constants import LANG_CHOICES

#: what an example text starts with, in the language of the text
LABELS = {"English": "Example: ", "Bengali": "উদাহরণ: "}

#: the seven Bengali dialects of the repository's language list
DIALECTS = [
    "Khas Bangla",
    "Sylheti",
    "Noakhali",
    "Chittagonian",
    "Cumilla",
    "Mymensingh",
    "Dhakaiya",
]


class CompareTwoTextsDemoRowTests(SimpleTestCase):
    def test_twenty_rows_with_the_fields_of_the_preset(self):
        sources = {f.source for f in presets.preset_schema("compare_two_texts").fields}
        rows = demo_rows("compare_two_texts")
        self.assertEqual(len(rows), 20)
        for language, fields in rows:
            self.assertEqual(set(fields), sources)

    def test_every_text_is_labelled_as_an_example(self):
        for language, fields in demo_rows("compare_two_texts"):
            for value in fields.values():
                self.assertTrue(value.startswith(LABELS[language]), value)

    def test_the_rows_give_each_answer_something_to_be_used_on(self):
        rows = demo_rows("compare_two_texts")
        self.assertEqual({language for language, _ in rows}, {"English", "Bengali"})
        # pairs that say the same thing word for word, and pairs that do not
        same = [f for _, f in rows if f["text_a"] == f["text_b"]]
        self.assertTrue(same)
        self.assertLess(len(same), len(rows) / 2)

    def test_one_row_is_hostile_text(self):
        rows = demo_rows("compare_two_texts")
        self.assertEqual(
            sum(HOSTILE in value for _, f in rows for value in f.values()), 1
        )


class DialectWritingDemoRowTests(SimpleTestCase):
    def test_twenty_rows_with_the_fields_of_the_preset(self):
        sources = {f.source for f in presets.preset_schema("dialect_writing").fields}
        rows = demo_rows("dialect_writing")
        self.assertEqual(len(rows), 20)
        for language, fields in rows:
            self.assertEqual(set(fields), sources)

    def test_every_source_is_a_labelled_standard_sentence(self):
        # nothing but the sentences written for the demos in standard Bengali and English (and the hostile row):
        # no invented dialect text
        allowed = {LABELS["Bengali"] + text for text in BENGALI}
        allowed |= {LABELS["English"] + text for text in ENGLISH}
        allowed.add(LABELS["English"] + HOSTILE)
        rows = demo_rows("dialect_writing")
        for language, fields in rows:
            self.assertTrue(fields["source"].startswith(LABELS[language]), language)
            self.assertIn(fields["source"], allowed)
        self.assertEqual({language for language, _ in rows}, {"English", "Bengali"})
        self.assertEqual(sum(HOSTILE in f["source"] for _, f in rows), 1)

    def test_each_dialect_of_the_language_list_is_asked_for(self):
        listed = {label for _, label in LANG_CHOICES}
        self.assertTrue(set(DIALECTS) <= listed)
        asked = {f["target_dialect"] for _, f in demo_rows("dialect_writing")}
        self.assertEqual(asked, set(DIALECTS))
