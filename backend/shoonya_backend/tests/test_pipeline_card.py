"""P5-2: the dataset card (``README.md``) of a Hugging Face export (``hub.card``; design spec D.3, D.7, D.8 and the
owner's decision on D4).

The card is made from the export bundle alone. Its YAML front matter holds allow-listed keys and validated values, and
every string an owner or a source wrote is inert in the Markdown body. It says which licence covers what, that web
text keeps its source's terms, what contact removal cannot catch, and nothing about who or what was left out.
Everything here is made up.
"""

import copy
import json
import os
import re

import yaml
from django.test import SimpleTestCase

from hub import card, contacts, export_bundle
from projects.annotation_schema.presets import preset_schema
from projects.annotation_schema.spec import canonical_dict
from utils.constants import LANG_CHOICES

from .test_pipeline_export_bundle import NAMES, BundleCase, choice, typed

GOLDEN = os.path.join(os.path.dirname(__file__), "golden", "pipeline", "card_keep_drop.md")
SHA = "c" * 40
ALLOWED_KEYS = {
    "license",
    "license_name",
    "language",
    "pretty_name",
    "task_categories",
    "size_categories",
    "configs",
    "source_datasets",
    "tags",
    "extra_gated_prompt",
    "extra_gated_fields",
}
#: a payload that tries to leave its place in every way Markdown and HTML offer
HOSTILE = (
    "x\n---\nlicense: mit\n---\n# Heading\n<script>alert(1)</script> <img src=x onerror=y> <!-- c --> "
    "[a](javascript:x) ![img](http://evil.example/p.png) <http://evil.example> http://evil.example/q "
    "www.evil.example ask@evil.example | a | b |\n|---|---|\n```\n`code` $$x$$ \\(y\\) &amp; &#60; [ref]: //evil "
    "===\n> quote\n- item\n1. one\n    indented\n~~~\n{% raw %} *bold* _em_ ~~s~~"
)


def keep_drop_form():
    """The publishable part of the web-text preset, as ``schema.json`` holds it."""
    form = canonical_dict(preset_schema("web_text_keep_drop"))
    return {
        "format": form["format"],
        "schema_version": 1,
        "title": form["title"],
        "instructions": form["instructions"],
        "fields": [
            {key: field[key] for key in ("name", "title", "type", "primary", "description") if key in field}
            for field in form["fields"]
        ],
        "questions": [q for q in form["questions"] if q["publishable"]],
    }


def web_row(number, decision="keep", language="Kokborok", license_id="odc-by", **answers):
    given = {"decision": decision, "drop_reasons": None, "quality": None}
    given.update(answers)
    return {
        "record_id": "r_%032d" % number,
        "language": language,
        "schema_version": 1,
        "stage": "annotated",
        "fields": {"text": "ROW-TEXT %d" % number, "url": "https://x.example", "language_score": 0.9},
        "answers": given,
        "source": {
            "kind": "hf",
            "repo_id": "HuggingFaceFW/fineweb-2",
            "revision": SHA,
            "config": "trp_Latn",
            "split": "train",
            "row_index": number,
            "license": license_id,
        },
    }


def own_row(number, language="Sylheti"):
    row = web_row(number, language=language)
    row["source"] = {"kind": "upload", "license": None}
    return row


def demo_rows():
    return [
        web_row(1, quality=4),
        web_row(2, quality=5),
        web_row(3, "drop", drop_reasons=["spam_ads", "boilerplate"], quality=1),
        web_row(4, "drop", language="Bengali", drop_reasons=["wrong_language"]),
    ]


def manifest_for(rows, **changes):
    manifest = {
        "format": 1,
        "created_at": "2026-01-02T03:04:05Z",
        "schema_version": 1,
        "rows": len(rows),
        "files": {},
        "options": {"annotator_codes": False, "left_out_fields": [], "guidance_left_out": False},
        "left_out": {"without_final_answer": 0, "withdrawn": 0, "without_record": 0},
        "marks_dropped": 0,
        "corrections_dropped": 0,
        "contact_removal": {
            "on": True,
            "emails": 2,
            "phones": 1,
            "cannot_catch": list(contacts.CANNOT_CATCH),
        },
        "sources": [],
        "licenses": {},
        "consent": {
            "confirmed": True,
            "statement_version": export_bundle.CONSENT_VERSION,
            "statement": export_bundle.CONSENT_STATEMENT,
            "confirmed_on": "2026-01-02",
        },
        "credits": [],
    }
    manifest.update(changes)
    return manifest


def render(rows=None, form=None, manifest=None, **options):
    rows = demo_rows() if rows is None else rows
    options.setdefault("license", "cc-by-4.0")
    return card.render_card(manifest or manifest_for(rows), form or keep_drop_form(), rows, **options)


def split_card(text):
    """``(front matter as the Hub reads it, body)``."""
    found = re.match(r"^---\n(.*?)\n---\n(.*)$", text, re.DOTALL)
    return yaml.safe_load(found.group(1)), found.group(2)


def community(rows=None, **options):
    rows = [own_row(1), own_row(2)] if rows is None else rows
    return render(rows, license="cc-by-nc-4.0", community_texts=True, **options)


def links(body):
    """Every target of a Markdown link in the body that is not escaped."""
    return re.findall(r"(?<!\\)\]\(([^)]*)\)", body)


class GoldenCardTests(SimpleTestCase):
    maxDiff = None

    def test_golden_card(self):
        with open(GOLDEN, encoding="utf-8") as handle:
            self.assertEqual(render(), handle.read())


class FrontMatterTests(SimpleTestCase):
    def test_web_text(self):
        front, _ = split_card(render())
        self.assertLessEqual(set(front), ALLOWED_KEYS)
        self.assertEqual(front["license"], ["cc-by-4.0", "odc-by"])
        self.assertEqual(front["language"], ["ben", "trp"])
        self.assertEqual(front["pretty_name"], "Keep or drop (web text quality)")
        self.assertEqual(front["task_categories"], ["text-classification"])
        self.assertEqual(front["size_categories"], ["n<1K"])
        self.assertEqual(front["source_datasets"], ["HuggingFaceFW/fineweb-2"])
        self.assertEqual(
            front["configs"],
            [{"config_name": "default", "data_files": [{"split": "train", "path": "data/train-*.parquet"}]}],
        )
        self.assertNotIn("extra_gated_prompt", front)
        self.assertNotIn("extra_gated_fields", front)

    def test_community_texts_are_gated_and_non_commercial(self):
        front, body = split_card(community())
        self.assertLessEqual(set(front), ALLOWED_KEYS)
        self.assertEqual(front["license"], "cc-by-nc-4.0")
        self.assertEqual(front["source_datasets"], ["original"])
        self.assertEqual(front["language"], ["syl"])
        self.assertIn("non-commercial", front["extra_gated_prompt"])
        self.assertEqual(set(front["extra_gated_fields"].values()), {"checkbox"})
        self.assertIn("CC BY-NC 4.0", body)
        self.assertIn("by request", body)
        self.assertNotRegex(body, r"licence of [0-9,]+ records?' text is not known")

    def test_community_texts_cannot_go_out_under_an_open_licence(self):
        with self.assertRaisesRegex(card.CardError, "non-commercial"):
            render([own_row(1)], license="cc-by-4.0", community_texts=True)

    def test_community_texts_go_out_under_cc_by_nc_only(self):
        # the terms of the gate name this licence, so no other one can stand beside them
        for license_id in ("cc-by-nc-sa-4.0", "cc-by-sa-4.0", "cc0-1.0", "odc-by"):
            with self.assertRaisesRegex(card.CardError, "CC BY-NC 4.0"):
                render([own_row(1)], license=license_id, community_texts=True)

    def test_a_licence_the_card_does_not_know_is_refused(self):
        for license_id in ("mit", "cc-by-nd-4.0", "cc-by-4.0\ntags: x", ""):
            with self.assertRaisesRegex(card.CardError, "licence"):
                render(license=license_id)

    def test_no_licence_is_granted_on_an_export_that_stays_private(self):
        rows = [web_row(1, license_id="cc-by-sa-4.0"), web_row(2, license_id=""), own_row(3)]
        front, body = split_card(render(rows, license=None))
        self.assertEqual((front["license"], front["license_name"]), ("other", "see-the-dataset-card"))
        self.assertIn("No licence is granted", body)
        self.assertIn("must stay private", body)
        # not one of ours: the only licences named are those of the sources
        self.assertNotIn("creativecommons.org/licenses", body)
        self.assertNotIn("**Labels and written answers** added in Shoonya: [", body)
        with self.assertRaisesRegex(card.CardError, "CC BY-NC"):
            render(rows, license=None, community_texts=True)

    def test_size_categories(self):
        for number, expected in (
            (1, "n<1K"),
            (999, "n<1K"),
            (1000, "1K<n<10K"),
            (10000, "10K<n<100K"),
            (100000, "100K<n<1M"),
            (1000000, "1M<n<10M"),
        ):
            self.assertEqual(card.size_category(number), expected)

    def test_task_categories_follow_the_questions(self):
        form = keep_drop_form()
        form["questions"] = [
            {"name": "s", "title": "S", "type": "span_labels", "labels": [{"code": "a", "label": "A"}]},
            {"name": "t", "title": "T", "type": "text"},
        ]
        rows = [web_row(1)]
        rows[0]["answers"] = {"s": None, "t": "written"}
        front, _ = split_card(render(rows, form))
        self.assertEqual(front["task_categories"], ["token-classification", "text-generation"])
        form["questions"] = [{"name": "n", "title": "N", "type": "number"}]
        rows[0]["answers"] = {"n": 3}
        front, _ = split_card(render(rows, form))
        self.assertEqual(front["task_categories"], ["other"])

    def test_split_and_data_path_are_checked(self):
        front, _ = split_card(render(split="validation", data_path="data/validation-00000-of-00001.parquet"))
        self.assertEqual(
            front["configs"][0]["data_files"],
            [{"split": "validation", "path": "data/validation-00000-of-00001.parquet"}],
        )
        for options in ({"split": "a b"}, {"split": "x\ny"}, {"data_path": "../x"}, {"data_path": "/etc/passwd"}):
            with self.assertRaises(card.CardError):
                render(**options)


class LanguageTests(SimpleTestCase):
    #: in LANG_CHOICES, but with no single ISO 639-3 code that is certainly theirs (the owner decides)
    NO_CODE = {"Halam", "Kuki", "Orang"}

    def test_every_language_of_the_platform_is_mapped_or_known_to_have_no_code(self):
        names = {name for name, _ in LANG_CHOICES}
        self.assertEqual(names - set(card.LANGUAGE_CODES), self.NO_CODE)
        self.assertLessEqual(set(card.LANGUAGE_CODES), names)
        for code in card.LANGUAGE_CODES.values():
            self.assertRegex(code, r"^[a-z]{3}$")

    def test_the_tripura_languages(self):
        expected = {
            "Bengali": "ben",
            "Kokborok": "trp",
            "Chakma": "ccp",
            "Mog": "rmz",
            "Mizo": "lus",
            "Garo": "grt",
            "Bishnupriya": "bpy",
            "Darlong": "dln",
            "Reang": "ria",
            "Uchai": "usi",
            "Jamatia": "trp",
            "Noatia": "trp",
            "Sylheti": "syl",
            "Noakhali": "oak",
            "Chittagonian": "ctg",
            "Khas Bangla": "ben",
            "Cumilla": "ben",
            "Mymensingh": "ben",
            "Dhakaiya": "ben",
        }
        for name, code in expected.items():
            self.assertEqual(card.LANGUAGE_CODES[name], code, name)

    def test_dialects_without_a_code_are_named(self):
        front, body = split_card(render([web_row(1, language="Cumilla"), web_row(2, language="Khas Bangla")]))
        self.assertEqual(front["language"], ["ben"])
        self.assertIn("| Cumilla | `ben` | 1 |", body)
        self.assertIn("| Khas Bangla | `ben` | 1 |", body)

    def test_kokborok_varieties_without_a_code_are_tagged_trp_and_named(self):
        front, body = split_card(render([web_row(1, language="Jamatia"), web_row(2, language="Noatia")]))
        self.assertEqual(front["language"], ["trp"])
        self.assertIn("| Jamatia | `trp` | 1 |", body)
        self.assertIn("| Noatia | `trp` | 1 |", body)
        self.assertIn("are tagged `trp`", body)

    def test_retired_languages_still_export(self):
        front, body = split_card(render([web_row(1, language="Mymensingh"), web_row(2, language="Dhakaiya")]))
        self.assertEqual(front["language"], ["ben"])
        self.assertIn("| Mymensingh | `ben` | 1 |", body)
        self.assertIn("| Dhakaiya | `ben` | 1 |", body)

    def test_an_unmapped_language_fails_with_a_clear_message(self):
        for name in ("Halam", "Klingon", "<script>"):
            with self.assertRaisesRegex(card.CardError, "no language code"):
                render([web_row(1, language=name)])


class LicenceTextTests(SimpleTestCase):
    def test_own_labels_and_source_text_are_told_apart(self):
        _, body = split_card(render())
        self.assertIn("**Labels and written answers** added in Shoonya: [CC BY 4.0]", body)
        self.assertIn("**Source text** is not relicensed", body)
        self.assertIn("keeps the terms of its source", body)

    def test_odc_by_attribution_paragraph(self):
        _, body = split_card(render())
        self.assertIn("Open Data Commons Attribution", body)
        self.assertIn("https://opendatacommons.org/licenses/by/1-0/", body)
        self.assertIn("keep the attribution", body)
        self.assertIn("https://huggingface.co/datasets/HuggingFaceFW/fineweb-2/tree/" + SHA, body)

    def test_a_source_with_several_licences_has_each_of_them(self):
        # the import joins the list of a source's card with a comma
        front, body = split_card(render([web_row(1, license_id="cc-by-4.0, ODC-BY")]))
        self.assertEqual(front["license"], ["cc-by-4.0", "odc-by"])
        self.assertNotIn("license_name", front)
        self.assertIn("Open Data Commons Attribution", body)
        self.assertIn("keep the attribution", body)
        self.assertIn("cc\\-by\\-4\\.0, odc\\-by, 1 record", body)
        with self.assertRaisesRegex(card.CardError, "non-commercial"):
            render([web_row(1, license_id="odc-by, cc-by-nc-4.0")])
        front, body = split_card(render([web_row(1, license_id="odc-by, other")]))
        self.assertEqual(front["license"], ["cc-by-4.0", "odc-by", "other"])
        self.assertIn("The licence of 1 record's text is not known", body)

    def test_a_source_of_imported_files_has_no_subset_or_split(self):
        rows = [web_row(1)]
        source = rows[0]["source"]
        del source["config"], source["split"]
        source["file"] = "data/notes.txt"
        _, body = split_card(render(rows))
        self.assertIn("| commit [cccccccccccc](", body)

    def test_a_sources_own_card_may_set_further_terms(self):
        commoncrawl = "(https://commoncrawl.org/terms-of-use)"
        for text in (render(), community([own_row(1), web_row(2)])):
            _, body = split_card(text)
            self.assertIn("own dataset card can set further terms", body)
            self.assertIn(commoncrawl, body)
        rows = [web_row(1)]
        rows[0]["source"]["repo_id"] = "someone/else"
        _, body = split_card(render(rows))
        self.assertIn("own dataset card can set further terms", body)
        self.assertNotIn(commoncrawl, body)
        _, body = split_card(community())
        self.assertNotIn("further terms", body)

    def test_nc_source_forces_nc_text(self):
        rows = [web_row(1, license_id="cc-by-nc-4.0")]
        with self.assertRaisesRegex(card.CardError, "non-commercial"):
            render(rows)
        front, body = split_card(render(rows, license="cc-by-nc-4.0"))
        self.assertEqual(front["license"], "cc-by-nc-4.0")
        self.assertIn("non-commercial", body)

    def test_a_source_of_unknown_licence_says_to_keep_private(self):
        front, body = split_card(render([web_row(1, license_id=None)]))
        self.assertIn("The licence of 1 record's text is not known", body)
        self.assertIn("must stay private", body)
        self.assertEqual(front["license"], ["cc-by-4.0", "other"])
        self.assertEqual(front["license_name"], "see-the-dataset-card")
        # uploaded text that nobody declared to be the community's is just as unknown
        _, body = split_card(render([own_row(1), web_row(2)]))
        self.assertIn("The licence of 1 record's text is not known", body)

    def test_a_licence_the_hub_does_not_list_is_other(self):
        front, body = split_card(render([web_row(1, license_id="some-terms")]))
        self.assertEqual(front["license"], ["cc-by-4.0", "other"])
        self.assertIn("some\\-terms", body)


class WhatTheCardSaysTests(SimpleTestCase):
    def test_counts(self):
        _, body = split_card(render())
        self.assertIn("| `keep` | Keep | 2 |", body)
        self.assertIn("| `drop` | Drop | 2 |", body)
        self.assertIn("| `spam_ads` | Spam or advertising | 1 |", body)
        self.assertIn("| `adult` | Adult content | 0 |", body)
        self.assertIn("| 1 | Very poor | 1 |", body)
        self.assertIn("| 5 | Excellent | 1 |", body)
        self.assertIn("Answered in 3 of 4 records.", body)

    def test_fields_are_the_values_at_export_not_what_was_labelled(self):
        _, body = split_card(render())
        self.assertNotIn("the record that was labelled", body)
        self.assertIn("`fields` holds the values of the record at the time of the export", body)
        self.assertIn("may differ from what the labeller saw", body)

    def test_no_row_is_quoted(self):
        text = render()
        for piece in ("ROW-TEXT", "r_0000", "x.example"):
            self.assertNotIn(piece, text)

    def test_contact_removal_limits_are_stated(self):
        _, body = split_card(render())
        self.assertIn("2 e-mail addresses and 1 phone number were replaced", body)
        for limit in contacts.CANNOT_CATCH:
            self.assertIn(card.escape_markdown(limit), body)
        rows = demo_rows()
        off = {"on": False, "emails": 0, "phones": 0, "cannot_catch": list(contacts.CANNOT_CATCH)}
        _, body = split_card(render(rows, manifest=manifest_for(rows, contact_removal=off)))
        self.assertIn("No contact removal was applied", body)
        self.assertNotIn("were replaced", body)
        self.assertNotIn("Contact removal is a filter", body)
        self.assertNotIn("Apart from that", body)
        _, body = split_card(render())
        self.assertIn("Contact removal is a filter", body)

    def test_nothing_that_was_left_out_is_announced(self):
        rows = demo_rows()
        plain = render(rows)
        changed = manifest_for(
            rows,
            left_out={"without_final_answer": 7, "withdrawn": 8, "without_record": 9, "excluded": 11},
            marks_dropped=12,
            corrections_dropped=13,
            options={"annotator_codes": False, "left_out_fields": ["secret_field"], "guidance_left_out": True},
        )
        self.assertEqual(render(rows, manifest=changed), plain)
        self.assertNotRegex(plain.lower(), r"exclu|said no|left out of this|were removed from this")

    def test_withdrawal_and_consent(self):
        _, body = split_card(render())
        self.assertIn("open a discussion on this repository", body)
        self.assertIn("history", body)
        self.assertIn("confirmed on 2026\\-01\\-02", body)
        self.assertIn("statement version 1", body)

    def test_no_annotator_identity(self):
        _, body = split_card(render())
        self.assertNotRegex(body, r"annotator_\d|annotated_by|## Credits")
        rows = demo_rows()
        for row in rows:
            row["annotated_by"] = "annotator_07"
        options = {"annotator_codes": True, "left_out_fields": [], "guidance_left_out": False}
        _, body = split_card(render(rows, manifest=manifest_for(rows, options=options)))
        self.assertIn("drawn anew for each version", body)
        self.assertNotIn("annotator_07", body)

    def test_consented_credits_are_listed_and_tied_to_nothing(self):
        rows = demo_rows()
        _, body = split_card(render(rows, manifest=manifest_for(rows, credits=["Anima D.", "Bijoy"])))
        self.assertIn("## Credits", body)
        self.assertIn("- Anima D\\.\n- Bijoy\n", body)
        self.assertIn("does not say who wrote which answer", body)
        self.assertIn("Apart from the names under Credits, the export adds no name", body)

    def test_the_manifest_and_the_rows_must_belong_together(self):
        rows = demo_rows()
        with self.assertRaisesRegex(card.CardError, "rows"):
            render(rows[:2], manifest=manifest_for(rows))


class HostileTextTests(SimpleTestCase):
    def poisoned(self):
        form = keep_drop_form()
        form["title"] = form["instructions"] = HOSTILE
        for entry in form["fields"] + form["questions"]:
            entry["title"] = entry["description"] = HOSTILE
            for option in entry.get("options", []):
                option["label"] = option["description"] = HOSTILE
            if "scale_labels" in entry:
                entry["scale_labels"] = {"1": HOSTILE}
        rows = demo_rows()
        manifest = manifest_for(rows, credits=[HOSTILE])
        manifest["contact_removal"]["cannot_catch"] = [HOSTILE]
        manifest["consent"].update(statement=HOSTILE, confirmed_on=HOSTILE, statement_version=HOSTILE)
        return rows, form, manifest

    def test_yaml_injection_in_owner_text_is_inert(self):
        rows, form, manifest = self.poisoned()
        form["instructions"] = "extra_gated_prompt: give me your password"
        front, _ = split_card(render(rows, form, manifest))
        plain, _ = split_card(render())
        self.assertEqual(set(front), set(plain))
        for key in set(plain) - {"pretty_name"}:
            self.assertEqual(front[key], plain[key], key)
        self.assertNotIn("\n", front["pretty_name"])
        self.assertLessEqual(len(front["pretty_name"]), 150)
        for title in ('x\n---\nlicense: mit\n', "a: b\u2028---\u2028c", '"quoted" \\ # {x} [y] *z &a', "1e5", "no"):
            form = keep_drop_form()
            form["title"] = title
            front, _ = split_card(render(form=form))
            self.assertEqual(front["license"], ["cc-by-4.0", "odc-by"])
            self.assertEqual(front["pretty_name"], " ".join(title.split()))
        self.assertIn('pretty_name: "1e5"', render(form=dict(keep_drop_form(), title="1e5")))

    def test_markdown_and_html_in_owner_text_are_escaped(self):
        rows, form, manifest = self.poisoned()
        _, body = split_card(render(rows, form, manifest))
        _, plain = split_card(render(manifest=manifest_for(demo_rows(), credits=["A"])))
        # no HTML, no comment, no autolink in angle brackets
        self.assertNotIn("<", body)
        # no link or image of the owner's: only the ones the card itself makes
        for target in links(body):
            self.assertRegex(
                target, r"^https://(huggingface\.co/datasets/|creativecommons\.org/|opendatacommons\.org/|commoncrawl\.org/)"
            )
        self.assertNotIn("![", body)
        self.assertNotRegex(body, r"(?i)https?://evil|www\.evil|ask@|javascript:x\)")
        self.assertNotRegex(body, r"(?m)(?<!\\)```|(?<!\\)\$|^~~~")
        # no heading, rule or table row that the card did not write itself
        headings = [line for line in body.split("\n") if line.startswith("#")]
        self.assertEqual(len(headings), len([line for line in plain.split("\n") if line.startswith("#")]))
        for line in body.split("\n"):
            self.assertNotRegex(line, r"^\s*(---|===|\[ref\]|1\. one)")
            self.assertFalse(line.startswith("    "), line)
            if line.startswith("|"):
                cells = len(re.findall(r"(?<!\\)\|", line))
                self.assertIn(cells, (3, 4), line)

    def test_invisible_and_direction_characters_are_dropped_and_joiners_stay(self):
        joined = "\u0995\u09cd\u200d\u09b7 \u09b0\u200c\u09cd\u09af"
        form = keep_drop_form()
        form["title"] = "a\u202eb\u2066c\U000e0041d\x00e\x1b[31m\ud800 " + joined
        text = render(form=form)
        text.encode("utf-8")
        for bad in ("\u202e", "\u2066", "\U000e0041", "\x00", "\x1b"):
            self.assertNotIn(bad, text)
        front, _ = split_card(text)
        self.assertEqual(front["pretty_name"], "abcd e [31m " + joined)

    def test_hostile_source_and_licence_strings(self):
        rows = [web_row(1)]
        rows[0]["source"].update(
            repo_id="evil/x](http://evil.example)",
            revision="`\n# boo",
            config="a|b\n\n<script>",
            split="](javascript:x)",
            license="odc-by\n---\nlicense: mit",
        )
        front, body = split_card(render(rows))
        self.assertEqual(front["source_datasets"], ["original"])
        self.assertEqual(front["license"], ["cc-by-4.0", "other"])
        self.assertNotIn("<", body)
        self.assertEqual([t for t in links(body) if "evil" in t or "javascript" in t], [])
        self.assertNotRegex(body, r"(?m)^# boo")

    def test_codes_that_are_not_codes_are_escaped(self):
        form = keep_drop_form()
        form["questions"][0]["name"] = "a` <b>"
        form["questions"][0]["options"][0]["code"] = "k`\n| x <i>"
        _, body = split_card(render(form=form))
        self.assertNotIn("<", body)


class RealBundleTests(BundleCase):
    """The card of a bundle that ``export_bundle.build`` wrote."""

    def card_of(self, files, **options):
        options.setdefault("license", "cc-by-4.0")
        return card.render_card(
            self.manifest(files), json.loads(files["schema.json"]), self.rows(files), **options
        )

    def test_the_card_of_a_real_bundle_holds_no_personal_data(self):
        self.chain(0)
        self.done(1, [choice("decision", "drop"), typed("fixed", "A better heading")])
        files = self.build(credit_names=["Anima Debbarma"], annotator_codes=True)
        text = self.card_of(files)
        for person, first, last, username in NAMES:
            for secret in (first, last, username, getattr(self, person).email):
                self.assertNotIn(secret, text)
        for secret in (
            "someone@private.example",
            "1712-345678",
            "meena@guides.example",
            "98765 43210",
            "A better heading",
            "Udaipur",
            "urn:uuid",
        ):
            self.assertNotIn(secret, text)
        self.assertIn("Anima Debbarma", text)
        front, _ = split_card(text)
        self.assertEqual(front["language"], ["trp"])
        self.assertEqual(front["license"], ["cc-by-4.0", "odc-by"])

    def test_an_exclusion_is_not_announced(self):
        self.done(1)
        self.done(2, user=self.reviewer)
        self.exclude(self.reviewer)
        files = self.build()
        self.assertEqual(self.report["left_out"]["excluded"], 1)
        text = self.card_of(files)
        self.assertNotRegex(text.lower(), r"exclu|said no")

    def test_the_form_of_a_real_bundle_shows_no_hidden_question(self):
        self.done(1)
        text = self.card_of(self.build())
        for hidden in ("Internal mood", "Why so?", "Glum"):
            self.assertNotIn(hidden, text)


class PureModuleTests(SimpleTestCase):
    def test_the_inputs_are_not_changed(self):
        rows, form = demo_rows(), keep_drop_form()
        manifest = manifest_for(rows)
        before = copy.deepcopy((rows, form, manifest))
        first = card.render_card(manifest, form, rows, license="cc-by-4.0")
        self.assertEqual(card.render_card(manifest, form, iter(rows), license="cc-by-4.0"), first)
        self.assertEqual((rows, form, manifest), before)
