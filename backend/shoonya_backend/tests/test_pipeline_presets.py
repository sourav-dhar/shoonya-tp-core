"""P1-2 and P2-6: the presets (the five of design spec B.12 and the two of card P2-6), their generated configs and the palette.

The golden files in ``tests/golden/pipeline/<preset>.xml`` are the generator's output for each preset, reviewed by eye
in the pull request. To rewrite them after a deliberate change to the generator or a preset::

    UPDATE_GOLDEN=1 python manage.py test shoonya_backend.tests.test_pipeline_presets

and read the diff. A golden file that changes without a reason is a bug in the generator.
"""

import io
import json
import os
import re
from pathlib import Path

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase

from label_studio.core.label_config import validate_label_config
from label_studio_tools.core.label_config import parse_config
from projects.annotation_schema import presets
from projects.annotation_schema.generator import generate_label_config
from projects.annotation_schema.palette import COLOURS, contrast_with_white
from projects.annotation_schema.spec import (
    PALETTE,
    canonical_dict,
    canonical_json,
    parse_schema,
)
from projects.label_config_policy import check_label_config
from utils.constants import LANG_CHOICES

from . import pipeline_xml_checks as checks

GOLDEN_DIR = Path(__file__).resolve().parent / "golden" / "pipeline"
SPEC_PRESET_IDS = [
    "web_text_keep_drop",
    "translation_correctness",
    "dialect_validation",
    "toxicity",
    "entity_spans",
    "compare_two_texts",
    "dialect_writing",
]
PRESETS_DIR = Path(presets.__file__).resolve().parent / "presets"


def golden_update_requested():
    """``UPDATE_GOLDEN=1`` rewrites the golden files; never on CI, where a rewrite would hide a change."""
    requested = os.environ.get("UPDATE_GOLDEN") == "1"
    if requested and os.environ.get("CI"):
        raise AssertionError(
            "UPDATE_GOLDEN is set on CI: golden files are never rewritten there"
        )
    return requested


class GoldenGuardTests(SimpleTestCase):
    def test_the_golden_files_are_never_rewritten_on_ci(self):
        from unittest import mock

        with mock.patch.dict(os.environ, {"UPDATE_GOLDEN": "1", "CI": "true"}):
            with self.assertRaises(AssertionError):
                golden_update_requested()
        with mock.patch.dict(os.environ, {"UPDATE_GOLDEN": "1"}):
            os.environ.pop("CI", None)
            self.assertTrue(golden_update_requested())
        with mock.patch.dict(os.environ, {"CI": "true"}):
            os.environ.pop("UPDATE_GOLDEN", None)
            self.assertFalse(golden_update_requested())


class PresetFileTests(SimpleTestCase):
    def test_presets_load_validate_and_have_unique_ids(self):
        ids = presets.preset_ids()
        self.assertEqual(sorted(ids), sorted(SPEC_PRESET_IDS))
        self.assertEqual(len(ids), len(set(ids)))
        for preset_id in ids:
            schema = presets.preset_schema(preset_id)
            self.assertEqual(schema.format, 1)
            self.assertEqual(len(schema.fields) >= 1, True)

    def test_every_file_in_the_folder_is_a_preset_and_the_other_way_round(self):
        on_disk = sorted(p.stem for p in PRESETS_DIR.glob("*.json"))
        self.assertEqual(on_disk, sorted(presets.preset_ids()))
        self.assertEqual(
            sorted(p.name for p in PRESETS_DIR.iterdir()),
            [f"{i}.json" for i in on_disk],
        )

    def test_the_module_is_not_shadowed_by_the_folder(self):
        self.assertTrue(presets.__file__.endswith("presets.py"))

    def test_a_preset_file_is_the_canonical_schema_document(self):
        # what the owner would send: the file parses, and re-writing it canonically parses to the same schema
        for preset_id in presets.preset_ids():
            raw = json.loads(
                (PRESETS_DIR / f"{preset_id}.json").read_text(encoding="utf-8")
            )
            schema = parse_schema(raw)
            self.assertEqual(parse_schema(canonical_dict(schema)), schema)
            self.assertEqual(presets.preset_schema(preset_id), schema)
            self.assertEqual(presets.preset_json(preset_id), raw)

    def test_a_preset_is_returned_as_a_copy(self):
        first = presets.preset_json("web_text_keep_drop")
        first["title"] = "changed"
        first["questions"].clear()
        self.assertNotEqual(
            presets.preset_json("web_text_keep_drop")["title"], "changed"
        )
        self.assertTrue(presets.preset_json("web_text_keep_drop")["questions"])

    def test_an_unknown_preset_is_refused(self):
        for bad in (
            "nope",
            "",
            "../web_text_keep_drop",
            "web_text_keep_drop.json",
            None,
            3,
        ):
            with self.assertRaises(KeyError):
                presets.preset_schema(bad)
            with self.assertRaises(KeyError):
                presets.preset_json(bad)

    def test_the_preset_summaries(self):
        summaries = presets.preset_summaries()
        self.assertEqual([s["id"] for s in summaries], sorted(SPEC_PRESET_IDS))
        for summary in summaries:
            schema = presets.preset_schema(summary["id"])
            self.assertEqual(summary["title"], schema.title)
            self.assertEqual(summary["question_count"], len(schema.questions))
            self.assertEqual(summary["field_names"], [f.name for f in schema.fields])

    def test_no_preset_carries_an_address_host_or_key(self):
        # written in pieces so that this very file passes the same search
        pieces = [
            "://",
            "@",
            r"\b\d{1,3}(\.\d{1,3}){3}\b",
            "/ho" + "me/",
            "/Us" + "ers/",
        ]
        pattern = re.compile("|".join(p if "\\" in p else re.escape(p) for p in pieces))
        for path in PRESETS_DIR.glob("*.json"):
            self.assertIsNone(
                pattern.search(path.read_text(encoding="utf-8")), path.name
            )


class PresetContentTests(SimpleTestCase):
    """The questions of design spec B.12, one preset at a time."""

    def names(self, preset_id):
        schema = presets.preset_schema(preset_id)
        return [q.name for q in schema.questions], {q.name: q for q in schema.questions}

    def test_web_text_keep_drop(self):
        schema = presets.preset_schema("web_text_keep_drop")
        self.assertEqual(
            [f.name for f in schema.fields], ["text", "url", "language_score"]
        )
        self.assertEqual(schema.fields[0].primary, True)
        order, by = self.names("web_text_keep_drop")
        self.assertEqual(order, ["decision", "drop_reasons", "quality", "note"])
        self.assertEqual(
            [(o.code, o.hotkey) for o in by["decision"].options],
            [("keep", "k"), ("drop", "d")],
        )
        self.assertTrue(by["decision"].required)
        self.assertEqual(by["drop_reasons"].visible_when.any_of, ("drop",))
        self.assertEqual(by["drop_reasons"].type, "multi_choice")
        self.assertEqual(
            (by["quality"].min, by["quality"].max, by["quality"].widget),
            (1, 5, "scale"),
        )
        # every level of the scale has a name on its button
        self.assertEqual(
            by["quality"].scale_labels,
            (
                (1, "Very poor"),
                (2, "Poor"),
                (3, "Acceptable"),
                (4, "Good"),
                (5, "Excellent"),
            ),
        )
        self.assertEqual(by["note"].type, "text")
        self.assertFalse(by["note"].publishable)

    def test_translation_correctness(self):
        schema = presets.preset_schema("translation_correctness")
        self.assertEqual(
            [f.name for f in schema.fields],
            ["source", "translation", "target_language"],
        )
        self.assertTrue(schema.fields[0].primary)
        order, by = self.names("translation_correctness")
        self.assertEqual(
            order, ["is_correct", "adequacy", "fluency", "corrected", "error_types"]
        )
        self.assertEqual(
            [(o.code, o.hotkey) for o in by["is_correct"].options],
            [("correct", "c"), ("has_errors", "e"), ("wrong", "w")],
        )
        self.assertEqual((by["adequacy"].min, by["adequacy"].max), (1, 5))
        self.assertFalse(by["fluency"].required)
        self.assertEqual(by["corrected"].prefill_field, "translation")
        self.assertEqual(by["corrected"].target, "translation")
        self.assertEqual(by["corrected"].visible_when.any_of, ("has_errors", "wrong"))
        self.assertEqual(by["error_types"].visible_when.any_of, ("has_errors", "wrong"))
        self.assertEqual(
            {o.code for o in by["error_types"].options},
            {
                "mistranslation",
                "omission",
                "addition",
                "grammar",
                "spelling",
                "terminology",
                "untranslated",
                "wrong_script",
            },
        )
        for q in schema.questions:
            self.assertEqual(q.target, "translation")

    def test_dialect_validation(self):
        schema = presets.preset_schema("dialect_validation")
        self.assertEqual(
            [f.name for f in schema.fields],
            ["standard_bengali", "dialect_text", "claimed_dialect"],
        )
        self.assertEqual([f.primary for f in schema.fields], [False, True, False])
        order, by = self.names("dialect_validation")
        self.assertEqual(
            order, ["is_claimed", "which_dialect", "naturalness", "script", "corrected"]
        )
        self.assertEqual(
            [o.code for o in by["is_claimed"].options],
            ["yes", "standard_bengali", "another_dialect", "unsure"],
        )
        self.assertEqual(by["which_dialect"].visible_when.any_of, ("another_dialect",))
        # the seven Bengali dialects of LANG_CHOICES, then "other"
        dialects = [
            label
            for _, label in LANG_CHOICES
            if label
            in {
                "Khas Bangla",
                "Sylheti",
                "Noakhali",
                "Chittagonian",
                "Cumilla",
                "Mymensingh",
                "Dhakaiya",
            }
        ]
        self.assertEqual(len(dialects), 7)
        labels = [o.label for o in by["which_dialect"].options]
        self.assertEqual(sorted(labels[:-1]), sorted(dialects))
        self.assertEqual(labels[-1], "Another dialect")
        self.assertEqual(
            [o.code for o in by["script"].options],
            ["bengali_script", "romanised", "mixed"],
        )
        self.assertEqual(by["corrected"].prefill_field, "dialect_text")
        self.assertEqual((by["naturalness"].min, by["naturalness"].max), (1, 5))

    def test_toxicity(self):
        schema = presets.preset_schema("toxicity")
        self.assertEqual([f.name for f in schema.fields], ["text"])
        order, by = self.names("toxicity")
        self.assertEqual(order, ["toxic", "categories", "severity", "spans"])
        self.assertEqual(
            [o.code for o in by["toxic"].options], ["not_toxic", "toxic", "unsure"]
        )
        self.assertEqual(by["categories"].visible_when.any_of, ("toxic",))
        self.assertEqual(
            {o.code for o in by["categories"].options},
            {
                "insult",
                "identity_hate",
                "threat",
                "sexual",
                "profanity",
                "self_harm",
                "harassment",
            },
        )
        self.assertEqual((by["severity"].min, by["severity"].max), (1, 3))
        self.assertEqual(by["spans"].type, "span_labels")
        self.assertFalse(by["spans"].required)

    def test_entity_spans(self):
        schema = presets.preset_schema("entity_spans")
        order, by = self.names("entity_spans")
        self.assertEqual(order, ["entities"])
        self.assertEqual(
            [o.code for o in by["entities"].labels],
            ["person", "place", "organisation", "date", "other"],
        )

    def test_compare_two_texts(self):
        schema = presets.preset_schema("compare_two_texts")
        self.assertEqual([f.name for f in schema.fields], ["text_a", "text_b"])
        self.assertEqual([f.type for f in schema.fields], ["text", "text"])
        self.assertEqual([f.primary for f in schema.fields], [True, False])
        order, by = self.names("compare_two_texts")
        self.assertEqual(order, ["better", "why"])
        self.assertEqual(by["better"].type, "single_choice")
        self.assertTrue(by["better"].required)
        self.assertEqual(
            [(o.code, o.label, o.hotkey) for o in by["better"].options],
            [
                ("a_better", "A is better", "a"),
                ("b_better", "B is better", "b"),
                ("same", "Same", "s"),
            ],
        )
        # the reason is asked for every answer, "same" too, and is free text: not published by default
        self.assertEqual(by["why"].type, "text")
        self.assertIsNone(by["why"].visible_when)
        self.assertIsNone(by["why"].prefill_field)
        self.assertFalse(by["why"].required)
        self.assertFalse(by["why"].publishable)

    def test_dialect_writing(self):
        schema = presets.preset_schema("dialect_writing")
        self.assertEqual([f.name for f in schema.fields], ["source", "target_dialect"])
        self.assertEqual([f.type for f in schema.fields], ["text", "metadata"])
        self.assertTrue(schema.fields[0].primary)
        order, by = self.names("dialect_writing")
        self.assertEqual(order, ["can_write", "dialect_text", "script"])

        self.assertEqual(by["can_write"].type, "single_choice")
        self.assertTrue(by["can_write"].required)
        self.assertEqual(
            [(o.code, o.label) for o in by["can_write"].options],
            [
                ("written", "I can write it"),
                ("cannot_translate", "Cannot be translated"),
            ],
        )

        # asked, and required, only when the sentence can be written: "cannot be translated" needs no text
        written = by["dialect_text"]
        self.assertEqual(written.type, "text")
        self.assertTrue(written.required)
        self.assertTrue(written.publishable)
        self.assertIsNone(written.prefill_field)
        self.assertEqual(
            (written.visible_when.question, written.visible_when.any_of),
            ("can_write", ("written",)),
        )

        self.assertTrue(by["script"].required)
        self.assertEqual(by["script"].visible_when.any_of, ("written",))
        # the same codes as the dialect validation preset, so exports of the two can be joined
        validation = {
            q.name: q for q in presets.preset_schema("dialect_validation").questions
        }
        self.assertEqual(
            [o.code for o in by["script"].options],
            [o.code for o in validation["script"].options],
        )
        self.assertIn("Roman", [o.label for o in by["script"].options][1])


class PresetGenerationTests(SimpleTestCase):
    def test_every_preset_passes_ls_validation_and_the_policy(self):
        for preset_id in presets.preset_ids():
            schema = presets.preset_schema(preset_id)
            xml = generate_label_config(schema)
            self.assertEqual(check_label_config(xml), xml, preset_id)
            validate_label_config(xml)
            root = checks.check_structure(self, schema, xml)
            checks.check_choice_values(self, schema, root)
            checks.check_texts(self, schema, root)
            checks.check_codes(self, schema, root)

    def test_parse_config_gives_question_and_field_names(self):
        types = {
            "single_choice": "Choices",
            "multi_choice": "Choices",
            "rating": None,
            "number": "Number",
            "text": "TextArea",
            "span_labels": "Labels",
        }
        for preset_id in presets.preset_ids():
            schema = presets.preset_schema(preset_id)
            parsed = parse_config(generate_label_config(schema))
            self.assertEqual(
                set(parsed), {"q_" + q.name for q in schema.questions}, preset_id
            )
            for q in schema.questions:
                info = parsed["q_" + q.name]
                expected = types[q.type] or (
                    "Rating" if q.widget == "stars" else "Choices"
                )
                self.assertEqual(info["type"], expected, f"{preset_id} {q.name}")
                self.assertEqual(info["to_name"], ["f_" + q.target])
                self.assertEqual(info["inputs"][0]["value"], "f_" + q.target)
                if q.type in ("single_choice", "multi_choice"):
                    self.assertEqual(info["labels"], [o.code for o in q.options])

    def test_golden_xml_per_preset(self):
        update = golden_update_requested()
        for preset_id in presets.preset_ids():
            xml = generate_label_config(presets.preset_schema(preset_id))
            path = GOLDEN_DIR / f"{preset_id}.xml"
            if update:
                GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
                path.write_text(xml, encoding="utf-8")
            self.assertTrue(
                path.exists(), f"{path.name} is missing: run with UPDATE_GOLDEN=1"
            )
            self.assertEqual(path.read_text(encoding="utf-8"), xml, preset_id)

    def test_no_golden_file_without_a_preset(self):
        self.assertEqual(
            sorted(p.stem for p in GOLDEN_DIR.glob("*.xml")),
            sorted(presets.preset_ids()),
        )

    def test_every_preset_conditional_is_a_view_around_its_question(self):
        for preset_id in presets.preset_ids():
            schema = presets.preset_schema(preset_id)
            xml = generate_label_config(schema)
            root = checks.parse(xml)
            conditional = [q for q in schema.questions if q.visible_when]
            views = [v for v in root.iter("View") if "visibleWhen" in v.attrib]
            self.assertEqual(len(views), len(conditional), preset_id)
            for view, q in zip(views, conditional):
                self.assertEqual(
                    view.attrib["whenTagName"], "q_" + q.visible_when.question
                )
                self.assertEqual(
                    view.attrib["whenChoiceValue"], ",".join(q.visible_when.any_of)
                )
                self.assertEqual(view[-1].attrib["name"], "q_" + q.name)

    def test_the_hotkeys_in_every_preset_are_unique(self):
        for preset_id in presets.preset_ids():
            xml = generate_label_config(presets.preset_schema(preset_id))
            keys = [
                n.attrib["hotkey"]
                for n in checks.parse(xml).iter()
                if "hotkey" in n.attrib
            ]
            self.assertEqual(len(keys), len(set(keys)), preset_id)
            self.assertNotIn("u", keys)


class CommandTests(SimpleTestCase):
    def run_command(self, *args):
        out = io.StringIO()
        call_command("pipeline_render_preset", *args, stdout=out)
        return out.getvalue()

    def test_it_prints_the_generated_xml(self):
        for preset_id in presets.preset_ids():
            self.assertEqual(
                self.run_command(preset_id),
                generate_label_config(presets.preset_schema(preset_id)),
            )

    def test_it_lists_the_presets(self):
        listing = self.run_command("--list")
        self.assertEqual(listing.split(), sorted(SPEC_PRESET_IDS))

    def test_it_can_print_the_canonical_json(self):
        text = self.run_command("entity_spans", "--json")
        self.assertEqual(
            text.strip(), canonical_json(presets.preset_schema("entity_spans"))
        )

    def test_an_unknown_preset_is_an_error(self):
        with self.assertRaises(CommandError):
            self.run_command("nope")
        with self.assertRaises(CommandError):
            self.run_command()


class PaletteTests(SimpleTestCase):
    def test_the_palette_names_are_the_validators(self):
        self.assertEqual(tuple(COLOURS), PALETTE)

    def test_palette_contrast(self):
        for name, value in COLOURS.items():
            self.assertRegex(value, r"^#[0-9a-f]{6}$", name)
            self.assertGreaterEqual(contrast_with_white(value), 4.5, f"{name} {value}")

    def test_the_contrast_formula_on_known_values(self):
        self.assertAlmostEqual(contrast_with_white("#ffffff"), 1.0, places=3)
        self.assertAlmostEqual(contrast_with_white("#000000"), 21.0, places=3)
        # WCAG's own example: #767676 on white is 4.54:1
        self.assertAlmostEqual(contrast_with_white("#767676"), 4.54, places=2)

    def test_the_colours_are_distinct(self):
        self.assertEqual(len(set(COLOURS.values())), len(COLOURS))
