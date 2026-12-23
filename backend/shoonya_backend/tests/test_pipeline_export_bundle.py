"""P5-1a: the files of a Hugging Face export of a custom project (``hub.export_bundle``; design spec D.1, D.5,
D.8 and the owner's decisions on D3 and D5).

The public bundle holds no annotator identity unless asked, and then only codes drawn anew for every export; no
e-mail address, name or account id; only publishable fields and questions; nothing of a withdrawn record or of a
person on the exclusion list. The private copy says who wrote what and goes to the organisation's owner only.
Everything here is made up.
"""

import hashlib
import io
import json
import os
import re
import tempfile
from unittest import mock

from django.contrib import admin
from django.db import IntegrityError, transaction
from django.test import RequestFactory
from django.utils import timezone

from dataset.models import DocumentRecord
from hub import card, export_bundle
from hub.models import ContributionExclusion, HubImportJob
from projects import custom_export
from projects.models import ANNOTATION_STAGE, REVIEW_STAGE, SUPERCHECK_STAGE, Project
from tasks.models import Annotation, Task

from .test_pipeline_custom_project import CustomProjectCase

FILES = ("export_manifest.json", "rows.jsonl", "schema.json")
SHA = "c" * 40

FORM = {
    "format": 1,
    "title": "Keep or drop",
    "instructions": "Ask Meena (meena@guides.example, 98765 43210) when unsure.",
    "fields": [
        {"name": "text", "title": "Document", "type": "long_text", "source": "text", "primary": True},
        {"name": "heading", "title": "Heading", "type": "text", "source": "heading"},
        {"name": "contact", "title": "Contact", "type": "metadata", "source": "contact"},
        {"name": "doc", "title": "Source id", "type": "metadata", "source": "id"},
    ],
    "questions": [
        {
            "name": "decision",
            "title": "Keep?",
            "type": "single_choice",
            "required": True,
            "options": [{"code": "keep", "label": "Keep"}, {"code": "drop", "label": "Drop"}],
        },
        {
            "name": "places",
            "title": "Places",
            "type": "span_labels",
            "labels": [{"code": "place", "label": "Place"}],
        },
        {"name": "fixed", "title": "Fixed heading", "type": "text", "prefill_field": "heading"},
        {"name": "comment", "title": "Secret comment box", "type": "text"},
        {
            "name": "mood",
            "title": "Internal mood",
            "type": "single_choice",
            "publishable": False,
            "options": [{"code": "glum", "label": "Glum"}, {"code": "merry", "label": "Merry"}],
        },
        {
            "name": "why",
            "title": "Why so?",
            "type": "single_choice",
            "visible_when": {"question": "mood", "any_of": ["merry"]},
            "options": [{"code": "sun", "label": "Sun"}, {"code": "tea", "label": "Tea"}],
        },
    ],
}

NAMES = (
    ("annotator", "Zelenka", "Zorkul", "zz_one"),
    ("reviewer", "Ysolde", "Yarrowby", "yy_two"),
    ("checker", "Xanthe", "Xylander", "xx_three"),
)


def choice(name, code):
    return {"from_name": "q_" + name, "to_name": "f_text", "type": "choices", "value": {"choices": [code]}}


def typed(name, text, field="text"):
    return {"from_name": "q_" + name, "to_name": "f_" + field, "type": "textarea", "value": {"text": [text]}}


def mark(text, piece):
    start = text.index(piece)
    return {
        "from_name": "q_places",
        "to_name": "f_text",
        "type": "labels",
        "value": {"start": start, "end": start + len(piece), "text": piece, "labels": ["place"]},
    }


class BundleCase(CustomProjectCase):
    TEXTS = (
        "Write to someone@private.example or ৯৮৭৬৫৪৩২১০, then go to Agartala.",
        "Udaipur is near the lake.",
        "Third document about Kumarghat.",
    )

    def setUp(self):
        super().setUp()
        for person, first, last, username in NAMES:
            user = getattr(self, person)
            user.first_name, user.last_name, user.username = first, last, username
            user.save()
        self.job = self.imported()
        for number, record in enumerate(self.records):
            record.language = "Kokborok"
            record.external_id = "urn:uuid:doc-%d" % number
            record.fields_json = {
                "text": self.TEXTS[number],
                "heading": "Heading %d" % number,
                "contact": "+880 1712-345678" if number == 0 else "none",
                "secret_note": "UNUSED-COLUMN",
                "id": "urn:uuid:doc-%d" % number,
            }
            record.source_json = {
                "kind": "hf",
                "repo_id": "HuggingFaceFW/fineweb-2",
                "revision_sha": SHA,
                "config": "trp_Latn",
                "split": "train",
                "row_index": number,
                "license": "odc-by",
                "job_id": self.job.pk,
            }
            record.save()
        self.project = self.made(self.create(self.manager, self.body(schema=FORM)))
        self.tasks = list(Task.objects.filter(project_id=self.project).order_by("input_data_id"))
        self.stage(ANNOTATION_STAGE)

    def imported(self, private=False, gated=False, repo="HuggingFaceFW/fineweb-2", org=None):
        """A finished check and import of ``repo``; returns the import job."""
        org = org or self.org
        common = dict(organization=org, repo_id=repo, revision_sha=SHA, state=HubImportJob.DONE, gated=gated)
        HubImportJob.objects.create(
            kind=HubImportJob.INSPECT, inspect_json={"private": private, "gated": gated}, **common
        )
        return HubImportJob.objects.create(kind=HubImportJob.IMPORT, **common)

    # ---- finished work ----

    def stage(self, stage):
        self.project.project_stage = stage
        self.project.save()

    def answer(self, number, result=None, user=None, level=1, parent=None, status="labeled"):
        if result is None:
            result = [choice("decision", "keep")]
        return Annotation.objects.create(
            task=self.tasks[number],
            result=result,
            completed_by=user or self.annotator,
            annotation_type=level,
            parent_annotation=parent,
            annotation_status=status,
        )

    def finish(self, number, correct, status="annotated"):
        task = self.tasks[number]
        task.task_status = status
        task.correct_annotation = correct
        task.save()
        return correct

    def done(self, number, result=None, user=None):
        return self.finish(number, self.answer(number, result, user))

    def chain(self, number, annotator=None, reviewer=None, checker=None):
        first = self.answer(number, user=annotator)
        second = self.answer(number, None, reviewer or self.reviewer, 2, first, "accepted")
        third = self.answer(number, None, checker or self.checker, 3, second, "validated")
        self.stage(SUPERCHECK_STAGE)
        return self.finish(number, third, "super_checked")

    def exclude(self, user):
        return ContributionExclusion.objects.create(
            organization=self.org, user=user, reason="said no", created_by=self.owner
        )

    # ---- building ----

    def build(self, user=None, private=False, **options):
        folder = tempfile.mkdtemp()
        copy = io.StringIO() if private else None
        options.setdefault("consent_confirmed", True)
        report = export_bundle.build(
            self.project, folder, user or self.owner, private_copy=copy, **options
        )
        files = {}
        for name in os.listdir(folder):
            with open(os.path.join(folder, name), "rb") as handle:
                files[name] = handle.read()
        self.report = report
        self.private = None if copy is None else [json.loads(line) for line in copy.getvalue().splitlines()]
        return files

    def rows(self, files):
        return [json.loads(line) for line in files["rows.jsonl"].decode("utf-8").split("\n") if line]

    def manifest(self, files):
        return json.loads(files["export_manifest.json"].decode("utf-8"))

    def refused(self, message, **options):
        folder = options.pop("folder", None) or tempfile.mkdtemp()
        before = sorted(os.listdir(folder))
        options.setdefault("consent_confirmed", True)
        user = options.pop("user", self.owner)
        with self.assertRaisesRegex(export_bundle.ExportRefused, message):
            export_bundle.build(self.project, folder, user, **options)
        self.assertEqual(sorted(os.listdir(folder)), before)

    def everything(self, files):
        return b"\n".join(files[name] for name in sorted(files)).decode("utf-8")


class PublicBundleTests(BundleCase):
    def test_the_three_files_and_a_row(self):
        text = self.TEXTS[1]
        self.done(1, [choice("decision", "drop"), mark(text, "Udaipur"), typed("fixed", "A better heading")])
        files = self.build()
        self.assertEqual(sorted(files), list(FILES))
        (row,) = self.rows(files)
        self.assertEqual(
            row,
            {
                "record_id": "urn:uuid:doc-1",
                "language": "Kokborok",
                "schema_version": 1,
                "stage": "annotated",
                "fields": {"text": text, "heading": "Heading 1", "contact": "none", "doc": "urn:uuid:doc-1"},
                "answers": {
                    "decision": "drop",
                    "places": [{"start": 0, "end": 7, "text": "Udaipur", "labels": ["place"]}],
                    "fixed": "A better heading",
                },
                "source": {
                    "kind": "hf",
                    "repo_id": "HuggingFaceFW/fineweb-2",
                    "revision": SHA,
                    "config": "trp_Latn",
                    "split": "train",
                    "row_index": 1,
                    "license": "odc-by",
                },
            },
        )

    def test_no_annotator_identity_and_no_personal_data_by_default(self):
        self.chain(0)
        self.done(1, user=self.reviewer)
        files = self.build()
        everything = self.everything(files)
        for person, first, last, username in NAMES:
            for secret in (first, last, username, getattr(self, person).email):
                self.assertNotIn(secret, everything)
        for user in (self.owner, self.manager, self.admin_a):
            self.assertNotIn(user.email, everything)
        self.assertNotRegex(everything, r"annotator_\d|annotated_by|reviewed_by|super_checked_by")
        self.assertNotRegex(everything, r"task_id|project_id|completed_by|job_id")
        for unused in ("UNUSED-COLUMN", "secret_note", "private-name.csv"):
            self.assertNotIn(unused, everything)

    def test_non_publishable_questions_are_left_out_of_rows_and_form(self):
        self.done(
            1,
            [choice("decision", "keep"), typed("comment", "COMMENT-TEXT"), choice("mood", "merry"), choice("why", "tea")],
        )
        files = self.build()
        everything = self.everything(files)
        for hidden in ("COMMENT-TEXT", "Secret comment box", "Internal mood", "glum", "merry"):
            self.assertNotIn(hidden, everything)
        (row,) = self.rows(files)
        # asked only after an answer that is not published, so having an answer would tell it
        self.assertNotIn("why", row["answers"])
        self.assertNotIn("Why so?", everything)
        self.assertTrue(any("why" in warning for warning in self.report["warnings"]))
        form = json.loads(files["schema.json"])
        self.assertEqual([q["name"] for q in form["questions"]], ["decision", "places", "fixed"])
        self.assertEqual([f["name"] for f in form["fields"]], ["text", "heading", "contact", "doc"])
        self.assertEqual(form["schema_version"], 1)
        self.assertNotIn("source", form["fields"][0])

    def test_the_owner_can_leave_a_field_out_with_the_answers_that_quote_it(self):
        text = self.TEXTS[1]
        self.done(1, [choice("decision", "keep"), mark(text, "Udaipur"), typed("fixed", "A better heading")])
        files = self.build(leave_out_fields=["text", "heading"])
        (row,) = self.rows(files)
        self.assertEqual(sorted(row["fields"]), ["contact", "doc"])
        self.assertEqual(sorted(row["answers"]), ["decision"])
        everything = self.everything(files)
        for gone in ("Udaipur", "A better heading", "Heading 1"):
            self.assertNotIn(gone, everything)
        self.assertEqual([q["name"] for q in json.loads(files["schema.json"])["questions"]], ["decision"])
        self.refused("no field", leave_out_fields=["secret_note"])

    def test_contacts_are_removed_and_marks_stay_on_their_words(self):
        text = self.TEXTS[0]
        self.done(
            0,
            [
                choice("decision", "keep"),
                mark(text, "Agartala"),
                mark(text, "someone"),
                typed("fixed", "Ring ০৩৮১-২৩২৪৪৫৫ today"),
            ],
        )
        files = self.build()
        everything = self.everything(files)
        for secret in (
            "someone@private.example",
            "৯৮৭৬৫৪৩২১০",
            "1712-345678",
            "০৩৮১",
            "meena@guides.example",
            "98765 43210",
        ):
            self.assertNotIn(secret, everything)
        (row,) = self.rows(files)
        shown = row["fields"]["text"]
        self.assertEqual(shown, "Write to <EMAIL> or <PHONE>, then go to Agartala.")
        self.assertEqual(row["fields"]["contact"], "<PHONE>")
        self.assertEqual(row["answers"]["fixed"], "Ring <PHONE> today")
        marks = row["answers"]["places"]
        self.assertEqual([m["text"] for m in marks], ["<EMAIL>", "Agartala"])
        for one in marks:
            self.assertEqual(shown[one["start"] : one["end"]], one["text"])
        counts = self.manifest(files)["contact_removal"]
        # the text, the metadata field, the answer, and two in the instructions
        self.assertEqual((counts["on"], counts["emails"], counts["phones"]), (True, 2, 4))
        self.assertTrue(counts["cannot_catch"])
        self.assertEqual(self.report["contacts"], {"email": 2, "phone": 4})

    def test_contact_removal_can_be_switched_off_and_says_so(self):
        self.done(0)
        files = self.build(remove_contacts=False)
        self.assertIn("someone@private.example", self.everything(files))
        self.assertEqual(self.manifest(files)["contact_removal"]["on"], False)

    def test_a_number_field_that_is_a_phone_number(self):
        record = self.records[1]
        record.fields_json["contact"] = 9876543210
        record.save()
        self.done(1)
        (row,) = self.rows(self.build())
        self.assertEqual(row["fields"]["contact"], "<PHONE>")

    def test_a_contact_cut_by_the_display_limit_does_not_leak(self):
        form = json.loads(json.dumps(FORM))
        form["fields"][0]["max_display_chars"] = 20
        # the cut falls inside the address: the shown text ends in "...longname@priv [truncated]"
        text = "Hill: longname@private.example tail"
        record = self.records[1]
        record.fields_json["text"] = text
        record.save()
        self.project = self.made(
            self.create(self.manager, self.body(schema=form, title="cut", sampling_parameters_json={}))
        )
        self.project.project_stage = ANNOTATION_STAGE
        self.project.save()
        self.tasks = list(Task.objects.filter(project_id=self.project).order_by("input_data_id"))
        shown = self.tasks[1].data["f_text"]
        self.assertEqual(shown, "Hill: longname@priva [truncated]")
        # a mark on the marker: offsets then index the shown text, which is written next to the full one
        self.done(1, [choice("decision", "keep"), mark(shown, "Hill"), mark(shown, "[truncated]")])
        files = self.build()
        self.assertNotIn("longname", self.everything(files))
        (row,) = self.rows(files)
        self.assertEqual(row["shown_fields"]["text"], "Hill: <EMAIL> [truncated]")
        self.assertEqual([m["text"] for m in row["answers"]["places"]], ["Hill", "[truncated]"])
        for one in row["answers"]["places"]:
            self.assertEqual(row["shown_fields"]["text"][one["start"] : one["end"]], one["text"])

    def test_marks_on_a_text_that_changed_since_the_task_was_made_are_dropped(self):
        text = self.TEXTS[1]
        self.done(1, [choice("decision", "keep"), mark(text, "lake")])
        record = DocumentRecord.objects.get(pk=self.records[1].pk)
        record.fields_json["text"] = "The place was taken out."
        record.save()
        files = self.build()
        (row,) = self.rows(files)
        self.assertEqual(row["answers"]["places"], None)
        self.assertNotIn("shown_fields", row)
        self.assertNotIn("Udaipur", self.everything(files))
        self.assertEqual(self.report["marks_dropped"], 1)

    def test_a_correction_of_a_text_that_changed_since_is_dropped(self):
        record = self.records[1]
        self.done(1, [choice("decision", "keep"), typed("fixed", "Heading 1 by Meena Debbarma")])
        record.fields_json["heading"] = "[removed]"
        record.save()
        files = self.build()
        (row,) = self.rows(files)
        self.assertEqual(row["answers"]["fixed"], None)
        self.assertNotIn("Debbarma", self.everything(files))
        self.assertEqual(self.report["corrections_dropped"], 1)
        self.assertTrue(self.report["warnings"])

    def test_a_correction_of_a_text_cut_inside_a_contact_is_dropped(self):
        form = json.loads(json.dumps(FORM))
        form["fields"][1]["max_display_chars"] = 30
        record = self.records[1]
        record.fields_json["heading"] = "teh road is bad, phone 98765 43210 today"
        record.save()
        self.project = self.made(self.create(self.manager, self.body(schema=form, title="cut")))
        self.stage(ANNOTATION_STAGE)
        self.tasks = list(Task.objects.filter(project_id=self.project).order_by("input_data_id"))
        shown = self.tasks[1].data["f_heading"]
        self.assertEqual(shown, "teh road is bad, phone 98765 4 [truncated]")
        self.done(1, [choice("decision", "keep"), typed("fixed", shown.replace("teh", "the"))])
        files = self.build()
        self.assertNotIn("98765", self.everything(files))
        (row,) = self.rows(files)
        self.assertEqual(row["answers"]["fixed"], None)
        self.assertEqual(row["fields"]["heading"], "teh road is bad, phone <PHONE> today")

    def test_a_field_left_out_cannot_come_back_through_the_id_or_another_field(self):
        form = json.loads(json.dumps(FORM))
        form["fields"].append({"name": "again", "title": "Again", "type": "metadata", "source": "contact"})
        record = self.records[1]
        record.fields_json["contact"] = "meena-debbarma"
        record.external_id = "https://blog.example/meena-debbarma/post"
        record.save()
        self.project = self.made(self.create(self.manager, self.body(schema=form, title="two")))
        self.stage(ANNOTATION_STAGE)
        self.tasks = list(Task.objects.filter(project_id=self.project).order_by("input_data_id"))
        self.done(1)
        files = self.build(leave_out_fields=["contact"])
        self.assertNotIn("meena-debbarma", self.everything(files))
        (row,) = self.rows(files)
        self.assertEqual(sorted(row["fields"]), ["doc", "heading", "text"])
        self.assertEqual(self.report["left_out_fields"], ["again", "contact"])

    def test_an_id_of_an_upload_is_not_published_and_ids_are_unique(self):
        upload = self.records[0]
        upload.external_id = "ramdas-row-7"
        upload.source_json = {"kind": "upload", "file_name": "ramdas.csv", "uploaded_at": "2026-12-01T00:00:00Z"}
        upload.save()
        for record in self.records[1:]:
            record.external_id = "same-id"
            record.fields_json["id"] = "same-id"
            record.save()
        for number in range(3):
            self.done(number)
        rows = self.rows(self.build(id_secret=b"k" * 32))
        ids = [row["record_id"] for row in rows]
        self.assertRegex(ids[0], r"^r_[0-9a-f]{32}$")
        self.assertEqual(ids[1], "same-id")
        self.assertRegex(ids[2], r"^r_[0-9a-f]{32}$")
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual(rows[0]["source"], {"kind": "upload", "license": None})
        again = [row["record_id"] for row in self.rows(self.build(id_secret=b"k" * 32))]
        self.assertEqual(again, ids)
        other = [row["record_id"] for row in self.rows(self.build())]
        self.assertNotEqual(other[0], ids[0])

    def test_an_id_from_a_column_the_form_does_not_show_is_not_published(self):
        record = self.records[1]
        record.external_id = "meena-debbarma-17"
        record.save()
        self.done(1)
        files = self.build()
        (row,) = self.rows(files)
        self.assertRegex(row["record_id"], r"^r_[0-9a-f]{32}$")
        self.assertNotIn("meena-debbarma", self.everything(files))

    def test_the_file_of_a_row_travels(self):
        record = self.records[1]
        record.source_json.pop("config")
        record.source_json.pop("split")
        record.source_json["file"] = "data/train.jsonl"
        record.save()
        self.done(1)
        keys = custom_export._SOURCE_KEYS + (("file", "file"),)
        with mock.patch.object(custom_export, "_SOURCE_KEYS", keys):
            (row,) = self.rows(self.build())
        self.assertEqual(row["source"]["file"], "data/train.jsonl")

    def test_rows_of_private_gated_or_unknown_sources_are_refused(self):
        other = self.imported(org=self.other_org)
        cases = {
            "private": self.imported(private=True, repo="someone/private-set").pk,
            "gated": self.imported(gated=True, repo="someone/gated-set").pk,
            "a job of another organisation": other.pk,
            "no such job": 987654,
            "no job at all": None,
        }
        repos = {"private": "someone/private-set", "gated": "someone/gated-set"}
        for number in range(2):
            self.done(number)
        record = self.records[0]
        for case, job_id in cases.items():
            with self.subTest(case=case):
                source = dict(record.source_json, job_id=job_id, repo_id=repos.get(case, "HuggingFaceFW/fineweb-2"))
                DocumentRecord.objects.filter(pk=record.pk).update(source_json=source)
                files = self.build(private=True)
                self.assertEqual([row["record_id"] for row in self.rows(files)], ["urn:uuid:doc-1"])
                self.assertEqual(len(self.private), 1)
                self.assertNotIn("someone/", self.everything(files))
                self.assertEqual(self.report["left_out"]["restricted_source"], 1)
                self.assertTrue(any("private or gated" in warning for warning in self.report["warnings"]))
                self.assertNotIn("restricted_source", self.everything(files))

    def test_nothing_but_restricted_sources_writes_nothing(self):
        DocumentRecord.objects.filter(pk=self.records[0].pk).update(
            source_json=dict(self.records[0].source_json, job_id=987654)
        )
        self.done(0)
        self.refused("private or gated")

    def test_the_words_of_the_form_are_listed_for_the_owner_to_read(self):
        self.done(1)
        self.build()
        listed = {entry["where"]: entry["text"] for entry in self.report["form_text"]}
        self.assertEqual(listed["instructions"], "Ask Meena (<EMAIL>, <PHONE>) when unsure.")
        self.assertEqual(listed["title"], "Keep or drop")
        self.assertEqual(listed["fields.doc.title"], "Source id")
        self.assertEqual(listed["questions.decision.options.drop.label"], "Drop")
        self.assertEqual(listed["questions.places.labels.place.label"], "Place")
        self.assertNotIn("Secret comment box", listed.values())

    def test_the_owner_can_leave_the_guidance_of_the_form_out(self):
        form = json.loads(json.dumps(FORM))
        form["fields"][0]["description"] = "GUIDE-FIELD"
        form["questions"][0]["description"] = "GUIDE-QUESTION"
        form["questions"][0]["options"][0]["description"] = "GUIDE-OPTION"
        form["questions"][1]["labels"][0]["description"] = "GUIDE-LABEL"
        form["questions"][2]["placeholder"] = "GUIDE-PLACEHOLDER"
        self.project = self.made(self.create(self.manager, self.body(schema=form, title="guided")))
        self.stage(ANNOTATION_STAGE)
        self.tasks = list(Task.objects.filter(project_id=self.project).order_by("input_data_id"))
        self.done(1)
        self.assertIn("GUIDE-OPTION", self.everything(self.build()))
        self.assertIs(self.manifest(self.build())["options"]["guidance_left_out"], False)
        files = self.build(leave_out_guidance=True)
        everything = self.everything(files)
        for gone in ("GUIDE-", "Ask Meena"):
            self.assertNotIn(gone, everything)
        self.assertIs(self.manifest(files)["options"]["guidance_left_out"], True)
        self.assertEqual(json.loads(files["schema.json"])["questions"][0]["title"], "Keep?")

    def test_licences_and_sources_travel(self):
        record = self.records[2]
        record.source_json = {"kind": "copy", "from_instance": 3, "from_item": 9}
        record.save()
        for number in range(3):
            self.done(number)
        files = self.build()
        rows = self.rows(files)
        self.assertEqual([row["source"]["license"] for row in rows], ["odc-by", "odc-by", None])
        self.assertEqual(rows[2]["source"], {"kind": "copy", "license": None})
        manifest = self.manifest(files)
        self.assertEqual(manifest["licenses"], {"odc-by": 2, "unknown": 1})
        self.assertEqual(
            manifest["sources"],
            [
                {
                    "repo_id": "HuggingFaceFW/fineweb-2",
                    "revision": SHA,
                    "config": "trp_Latn",
                    "split": "train",
                    "license": "odc-by",
                    "rows": 2,
                }
            ],
        )

    def test_manifest_hashes_match_files(self):
        self.done(0)
        files = self.build()
        manifest = self.manifest(files)
        self.assertEqual(sorted(manifest["files"]), ["rows.jsonl", "schema.json"])
        for name, entry in manifest["files"].items():
            self.assertEqual(entry["sha256"], hashlib.sha256(files[name]).hexdigest())
            self.assertEqual(entry["bytes"], len(files[name]))
        self.assertEqual(manifest["rows"], 1)
        self.assertEqual(manifest["schema_version"], 1)


class WhatIsLeftOutTests(BundleCase):
    def test_only_final_answers_are_exported(self):
        self.done(0)
        draft = self.answer(1, status="draft")
        self.assertIsNotNone(draft)
        self.tasks[1].task_status = "incomplete"
        self.tasks[1].save()
        self.answer(2, status="skipped")
        self.assertEqual(len(self.rows(self.build())), 1)

    def test_on_a_review_project_an_annotation_alone_is_not_final(self):
        self.done(0)
        first = self.answer(1)
        self.finish(1, self.answer(1, [choice("decision", "drop")], self.reviewer, 2, first, "accepted"), "reviewed")
        self.stage(REVIEW_STAGE)
        (row,) = self.rows(self.build())
        self.assertEqual((row["stage"], row["answers"]["decision"]), ("reviewed", "drop"))

    def test_withdrawn_records_are_left_out(self):
        self.done(0)
        self.done(1)
        DocumentRecord.objects.filter(pk=self.records[0].pk).update(withdrawn_at=timezone.now())
        files = self.build()
        self.assertEqual([row["record_id"] for row in self.rows(files)], ["urn:uuid:doc-1"])
        self.assertNotIn("Agartala", self.everything(files))
        self.assertEqual(self.report["left_out"]["withdrawn"], 1)

    def test_an_excluded_person_takes_the_whole_task_with_them(self):
        for person in ("annotator", "reviewer", "checker"):
            with self.subTest(person=person):
                ContributionExclusion.objects.all().delete()
                Task.objects.filter(project_id=self.project).update(correct_annotation=None, task_status="incomplete")
                Annotation.objects.filter(task__project_id=self.project, annotation_type=3).delete()
                Annotation.objects.filter(task__project_id=self.project, annotation_type=2).delete()
                Annotation.objects.filter(task__project_id=self.project).delete()
                others = {
                    "annotator": self.make_user("o1%s@a.test" % person, self.annotator.role),
                    "reviewer": self.make_user("o2%s@a.test" % person, self.reviewer.role),
                    "checker": self.make_user("o3%s@a.test" % person, self.checker.role),
                }
                self.chain(0)
                self.chain(1, **others)
                self.exclude(getattr(self, person))
                files = self.build()
                self.assertEqual([row["record_id"] for row in self.rows(files)], ["urn:uuid:doc-1"])
                # how many said no is for the owner, not for the readers of the dataset
                self.assertEqual(self.report["left_out"]["excluded"], 1)
                self.assertNotIn("excluded", self.everything(files))
                self.assertNotIn("Agartala", self.everything(files))

    def test_an_annotation_outside_the_final_chain_excludes_too(self):
        second = self.make_user("second@a.test", self.annotator.role)
        self.done(0)
        self.done(1)
        self.answer(0, [choice("decision", "drop")], second)
        self.exclude(second)
        self.assertEqual(len(self.rows(self.build())), 1)

    def test_the_list_of_another_organisation_does_not_count(self):
        self.done(0)
        ContributionExclusion.objects.create(organization=self.other_org, user=self.annotator)
        self.assertEqual(len(self.rows(self.build())), 1)

    def test_one_entry_per_person_and_organisation(self):
        self.exclude(self.annotator)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.exclude(self.annotator)
        self.assertIn(ContributionExclusion, admin.site._registry)


class AdminTests(BundleCase):
    """The exclusion list in Django's admin shows and takes only the organisation of the person signed in."""

    def request(self, user):
        request = RequestFactory().get("/admin/")
        request.user = user
        return request

    def test_scoped_to_the_organisation(self):
        ours = self.exclude(self.annotator)
        theirs = ContributionExclusion.objects.create(organization=self.other_org, user=self.annotator_b)
        model_admin = admin.site._registry[ContributionExclusion]
        field = ContributionExclusion._meta.get_field
        staff = self.request(self.owner)
        self.assertEqual(list(model_admin.get_queryset(staff)), [ours])
        organisations = model_admin.formfield_for_foreignkey(field("organization"), staff).queryset
        self.assertEqual(list(organisations), [self.org])
        people = model_admin.formfield_for_foreignkey(field("user"), staff).queryset
        self.assertIn(self.annotator, people)
        self.assertNotIn(self.annotator_b, people)
        everyone = self.request(self.superuser)
        self.assertEqual(set(model_admin.get_queryset(everyone)), {ours, theirs})
        self.assertIn(
            self.annotator_b, model_admin.formfield_for_foreignkey(field("user"), everyone).queryset
        )


class AnnotatorCodeTests(BundleCase):
    def people_of(self, rows):
        return [(row.get("annotated_by"), row.get("reviewed_by"), row.get("super_checked_by")) for row in rows]

    def test_codes_only_when_asked_and_one_per_person(self):
        self.chain(0)
        self.chain(1, annotator=self.reviewer, reviewer=self.checker, checker=self.annotator)
        rows = self.rows(self.build(annotator_codes=True))
        first, second = self.people_of(rows)
        self.assertEqual(sorted(first), ["annotator_01", "annotator_02", "annotator_03"])
        self.assertEqual(second, (first[1], first[2], first[0]))

    def test_codes_are_drawn_anew_for_every_export(self):
        self.chain(0)
        orders = []
        for shuffle in (lambda people: people.sort(), lambda people: people.sort(reverse=True)):
            with mock.patch.object(export_bundle._RANDOM, "shuffle", side_effect=shuffle):
                orders.append(self.people_of(self.rows(self.build(annotator_codes=True)))[0])
        self.assertEqual(orders[0], tuple(reversed(orders[1])))

    def test_a_role_nobody_played_is_null(self):
        self.done(0)
        (row,) = self.rows(self.build(annotator_codes=True))
        self.assertEqual(
            (row["annotated_by"], row["reviewed_by"], row["super_checked_by"]),
            ("annotator_01", None, None),
        )

    def test_codes_never_carry_a_name_address_or_id(self):
        self.chain(0)
        everything = self.everything(self.build(annotator_codes=True))
        for person, first, last, username in NAMES:
            for secret in (first, last, username, getattr(self, person).email):
                self.assertNotIn(secret, everything)


class ConsentAndCreditTests(BundleCase):
    def test_nothing_is_built_without_the_owners_confirmation(self):
        self.done(0)
        for value in (False, None, "true", 1):
            with self.subTest(value=value):
                self.refused("[Cc]onfirm", consent_confirmed=value)

    def test_the_confirmation_is_recorded_without_naming_anyone(self):
        self.done(0)
        consent = self.manifest(self.build())["consent"]
        self.assertEqual(consent["confirmed"], True)
        # the words the owner confirmed speak of the exclusion list: they stay on the server
        self.assertEqual(sorted(consent), ["confirmed", "confirmed_on", "statement_version"])
        self.assertEqual(consent["statement_version"], export_bundle.CONSENT_VERSION)
        self.assertRegex(consent["confirmed_on"], r"^\d{4}-\d\d-\d\d$")

    def test_only_the_organisations_owner_builds(self):
        self.done(0)
        for user in (self.admin_a, self.manager, self.annotator, self.reviewer, self.checker, self.other_owner):
            with self.subTest(user=user.email):
                self.refused("owner", user=user)
        self.assertEqual(len(self.rows(self.build(user=self.superuser))), 1)

    def test_credits_are_the_names_the_owner_gives_sorted_and_tied_to_no_answer(self):
        self.done(0)
        files = self.build(credit_names=["  Zelenka Zorkul ", "A. Debbarma", "Zelenka Zorkul"])
        self.assertEqual(self.manifest(files)["credits"], ["A. Debbarma", "Zelenka Zorkul"])
        self.assertNotIn("Zelenka", files["rows.jsonl"].decode("utf-8"))
        self.assertNotIn("Zelenka", files["schema.json"].decode("utf-8"))

    def test_no_credit_for_nobody_named_by_default(self):
        self.done(0)
        self.assertEqual(self.manifest(self.build())["credits"], [])

    def test_a_credit_that_is_a_contact_or_an_excluded_person_is_refused(self):
        self.done(0)
        self.refused("e-mail", credit_names=["someone@private.example"])
        self.refused("e-mail", credit_names=["Ram 9876543210"])
        self.refused("name", credit_names=["   "])
        self.exclude(self.reviewer)
        for name in ("Ysolde Yarrowby", "ysolde  yarrowby", "yy_two", "Ysolde"):
            with self.subTest(name=name):
                self.refused("exclusion list", credit_names=[name])

    def test_an_excluded_name_written_another_way_is_still_refused(self):
        self.done(0)
        self.reviewer.first_name, self.reviewer.last_name = "সুন\u09df", "Yarrowby"
        self.reviewer.save()
        self.exclude(self.reviewer)
        for name in (
            "সুন\u09af\u09bc Yarrowby",
            "Yarrowby সুন\u09df",
            "Dr. সুন\u09df Yarrowby",
            "সুন\u200d\u09df Yarrowby",
        ):
            with self.subTest(name=name):
                self.refused("exclusion list", credit_names=[name])

    def test_punctuation_does_not_hide_an_excluded_name(self):
        self.done(0)
        self.exclude(self.reviewer)
        for name in ("Yarrowby, Ysolde", "Ysolde Yarrowby.", "Ysolde-Yarrowby", "(Ysolde) Yarrowby", "Ysolde.", "yy-two"):
            with self.subTest(name=name):
                self.refused("exclusion list", credit_names=[name])

    def test_codes_and_credits_together_are_warned_about(self):
        self.chain(0)
        self.build(credit_names=["A. Debbarma"], annotator_codes=True)
        self.assertTrue(any("codes and credits" in warning.lower() for warning in self.report["warnings"]))
        for options in ({"annotator_codes": True}, {"credit_names": ["A. Debbarma"]}):
            self.build(**options)
            self.assertFalse(any("codes and credits" in warning.lower() for warning in self.report["warnings"]))

    def test_rows_that_the_exclusion_list_removes_are_warned_about(self):
        self.done(0)
        self.done(1, user=self.reviewer)
        self.build()
        self.assertFalse(any("exclusion list" in warning for warning in self.report["warnings"]))
        self.exclude(self.reviewer)
        self.build()
        (warning,) = [w for w in self.report["warnings"] if "exclusion list" in w]
        self.assertIn("earlier", warning)

    def test_a_credit_with_a_single_contributor_is_warned_about(self):
        self.done(0)
        self.build(credit_names=["Zelenka Zorkul"])
        self.assertTrue(any("one person" in warning for warning in self.report["warnings"]))


class PrivateCopyTests(BundleCase):
    def test_who_wrote_what_without_addresses_or_account_ids(self):
        first = self.answer(0, [choice("decision", "keep"), typed("comment", "COMMENT-TEXT")])
        second = self.answer(0, [choice("decision", "drop")], self.reviewer, 2, first, "accepted_with_major_changes")
        self.finish(0, second, "reviewed")
        self.stage(REVIEW_STAGE)
        files = self.build(private=True, annotator_codes=True)
        (row,) = self.rows(files)
        (line,) = self.private
        self.assertEqual(line["record_id"], row["record_id"])
        self.assertEqual(line["annotated_by"], "Zelenka Zorkul")
        self.assertEqual(line["reviewed_by"], "Ysolde Yarrowby")
        self.assertEqual(line["super_checked_by"], None)
        written = [(v["role"], v["name"], v["code"], v["final"], v["answers"]["decision"]) for v in line["versions"]]
        self.assertEqual(
            written,
            [
                ("annotator", "Zelenka Zorkul", row["annotated_by"], False, "keep"),
                ("reviewer", "Ysolde Yarrowby", row["reviewed_by"], True, "drop"),
            ],
        )
        # the owner's own record: what is not published is there, and nothing is removed from it
        self.assertEqual(line["versions"][0]["answers"]["comment"], "COMMENT-TEXT")
        everything = json.dumps(self.private)
        for user in (self.annotator, self.reviewer, self.owner):
            self.assertNotIn(user.email, everything)
        self.assertNotRegex(everything, r"user_id|completed_by|zz_one|yy_two")
        self.assertNotIn("private_copy", "".join(files))
        self.assertEqual(sorted(files), list(FILES))

    def test_a_name_that_is_an_address_is_not_used(self):
        self.annotator.first_name = self.annotator.last_name = ""
        self.annotator.username = "zed@private.example"
        self.annotator.save()
        self.done(0)
        self.build(private=True)
        (line,) = self.private
        self.assertEqual(line["annotated_by"], "person without a name 1")
        self.assertNotIn("zed@private.example", json.dumps(self.private))

    def test_two_people_of_one_name_stay_two(self):
        twin = self.make_user("twin@a.test", self.reviewer.role, first_name="Zelenka", last_name="Zorkul")
        first = self.answer(0)
        self.finish(0, self.answer(0, None, twin, 2, first, "accepted"), "reviewed")
        self.stage(REVIEW_STAGE)
        self.build(private=True)
        (line,) = self.private
        self.assertEqual({line["annotated_by"], line["reviewed_by"]}, {"Zelenka Zorkul", "Zelenka Zorkul (2)"})

    def test_it_holds_the_rows_of_the_bundle_and_no_others(self):
        self.done(0)
        self.done(1, user=self.reviewer)
        self.exclude(self.reviewer)
        files = self.build(private=True)
        self.assertEqual(
            [line["record_id"] for line in self.private], [row["record_id"] for row in self.rows(files)]
        )

    def test_it_cannot_be_written_into_the_folder_of_the_bundle(self):
        self.done(0)
        folder = tempfile.mkdtemp()
        with open(os.path.join(folder, "mine.jsonl"), "w") as inside:
            self.refused("private copy", folder=folder, private_copy=inside)


class RefusalTests(BundleCase):
    def test_nothing_finished_writes_nothing(self):
        self.refused("No finished task")

    def test_a_file_that_is_already_there_is_not_overwritten(self):
        self.done(0)
        folder = tempfile.mkdtemp()
        with open(os.path.join(folder, "rows.jsonl"), "w") as handle:
            handle.write("older")
        self.refused("already", folder=folder)
        with open(os.path.join(folder, "rows.jsonl")) as handle:
            self.assertEqual(handle.read(), "older")

    def test_the_folder_must_be_empty(self):
        self.done(0)
        folder = tempfile.mkdtemp()
        with open(os.path.join(folder, "notes.txt"), "w") as handle:
            handle.write("not for the Hub")
        self.refused("already", folder=folder)

    def test_a_link_is_not_followed(self):
        self.done(0)
        elsewhere = tempfile.mkdtemp()
        folder = tempfile.mkdtemp()
        os.symlink(os.path.join(elsewhere, "target"), os.path.join(folder, "schema.json"))
        self.refused("already", folder=folder)
        self.assertEqual(os.listdir(elsewhere), [])
        link = os.path.join(tempfile.mkdtemp(), "link")
        os.symlink(elsewhere, link)
        with self.assertRaises(export_bundle.ExportRefused):
            export_bundle.build(self.project, link, self.owner, consent_confirmed=True)
        self.assertEqual(os.listdir(elsewhere), [])

    def test_a_failure_half_way_leaves_no_files(self):
        self.done(0)
        folder = tempfile.mkdtemp()
        with mock.patch("hub.export_bundle._public_form", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                export_bundle.build(self.project, folder, self.owner, consent_confirmed=True)
        self.assertEqual(os.listdir(folder), [])

    def test_only_projects_with_custom_questions(self):
        self.project = Project.objects.exclude(pk=self.project.pk).filter(organization_id=self.org).first()
        self.refused("custom questions")


class LicensingTests(BundleCase):
    """P5-1b: the licence of the labels and how far the export may be published (``hub.licenses``)."""

    def licensing(self, **options):
        files = self.build(**options)
        self.assertEqual(self.manifest(files)["licensing"], self.report["licensing"])
        return self.report["licensing"]

    def uploaded(self, number):
        DocumentRecord.objects.filter(pk=self.records[number].pk).update(source_json={"kind": "upload"})

    def test_labels_on_web_text_are_cc_by_and_the_source_keeps_its_terms(self):
        self.done(1)
        licensing = self.licensing()
        self.assertEqual(licensing["license"], "cc-by-4.0")
        self.assertEqual(licensing["visibility"], ["private", "gated", "public"])
        self.assertFalse(licensing["community_written"])
        self.assertIn("keeps its own terms", licensing["covers"])

    def test_a_licence_that_the_rows_do_not_allow_writes_nothing(self):
        self.done(1)
        self.uploaded(1)
        self.refused("cc-by-4.0", license_id="cc-by-4.0")

    def test_uploaded_texts_stay_private_until_the_owner_says_whose_they_are(self):
        self.done(1)
        self.uploaded(1)
        licensing = self.licensing()
        self.assertEqual((licensing["license"], licensing["visibility"]), (None, ["private"]))
        licensing = self.licensing(community_texts=True)
        self.assertEqual((licensing["license"], licensing["visibility"]), ("cc-by-nc-4.0", ["private", "gated"]))

    def test_written_answers_make_the_export_community_written(self):
        self.done(1, [choice("decision", "keep"), typed("fixed", "A better heading")])
        licensing = self.licensing()
        self.assertTrue(licensing["community_written"])
        self.assertEqual(licensing["license"], "cc-by-nc-4.0")

    def test_a_written_answer_that_is_not_published_does_not_count(self):
        self.done(1, [choice("decision", "keep"), typed("comment", "written by a person")])
        self.assertFalse(self.licensing()["community_written"])

    def test_a_correction_left_as_it_was_is_not_writing(self):
        self.done(1, [choice("decision", "keep"), typed("fixed", "Heading 1")])
        (row,) = self.rows(self.build())
        self.assertIsNone(row["answers"]["fixed"])
        self.assertEqual(self.licensing()["license"], "cc-by-4.0")

    def card(self, **options):
        return self.licensing(**options)["card"]

    def test_what_the_dataset_card_is_told(self):
        """``hub.card.render_card`` (P5-2) takes a licence and whether the texts without a source are the community's."""
        self.done(1)
        web = {"license": "cc-by-4.0", "community_texts": False}
        self.assertEqual(self.card(), web)
        # the owner's word about texts the export does not hold changes nothing
        self.assertEqual(self.card(community_texts=True), web)
        self.uploaded(1)
        # private only: the card is given no licence to state
        self.assertEqual(self.card(), {"license": None, "community_texts": False})
        self.assertEqual(self.card(community_texts=True), {"license": "cc-by-nc-4.0", "community_texts": True})

    def test_written_answers_are_gated_on_the_card_too(self):
        self.done(1, [choice("decision", "keep"), typed("fixed", "A better heading")])
        self.assertEqual(self.card(), {"license": "cc-by-nc-4.0", "community_texts": True})
        # but texts nobody vouched for are not said to be the community's
        self.uploaded(1)
        self.assertEqual(self.card(), {"license": None, "community_texts": False})

    def test_an_export_that_may_only_stay_private_gives_the_card_no_licence(self):
        record = self.records[1]
        DocumentRecord.objects.filter(pk=record.pk).update(
            source_json=dict(record.source_json, license="cc-by-nc-nd-4.0")
        )
        self.done(1)
        licensing = self.licensing()
        self.assertEqual((licensing["license"], licensing["visibility"]), (None, ["private"]))
        self.assertEqual(licensing["card"], {"license": None, "community_texts": False})


class NothingLeftOutIsAnnouncedTests(BundleCase):
    """``export_manifest.json`` is uploaded with the data: a reader must not learn from it that somebody said no, that
    a record was withdrawn or that a field was taken out. The owner's report still says so."""

    def test_the_published_files(self):
        self.done(0)
        self.done(1, user=self.reviewer)
        self.done(2)
        self.exclude(self.reviewer)
        DocumentRecord.objects.filter(pk=self.records[2].pk).update(withdrawn_at=timezone.now())
        files = self.build(leave_out_fields=["contact"])
        manifest = self.manifest(files)
        self.assertNotIn("left_out", manifest)
        self.assertEqual(manifest["options"], {"annotator_codes": False, "guidance_left_out": False})
        published = self.everything(files).lower()
        for word in ('"left_out"', "left_out_fields", "withdrawn", "exclu", "said no"):
            self.assertNotIn(word, published)
        self.assertEqual((self.report["left_out"]["excluded"], self.report["left_out"]["withdrawn"]), (1, 1))
        self.assertEqual(self.report["left_out_fields"], ["contact"])


class CardOfTheBundleTests(BundleCase):
    """``hub.card`` takes what the manifest says about the licence, in every case an export can be in, private ones
    included."""

    def card_text(self, **options):
        files = self.build(**options)
        manifest = self.manifest(files)
        return card.render_card(
            manifest, json.loads(files["schema.json"]), self.rows(files), **manifest["licensing"]["card"]
        )

    def test_every_case(self):
        self.done(1, [choice("decision", "keep"), typed("fixed", "A better heading")])
        record = self.records[1]
        sources = {
            "web": (record.source_json, {}),
            "upload, not vouched for": ({"kind": "upload"}, {}),
            "upload, the community's": ({"kind": "upload"}, {"community_texts": True}),
            "no derivatives": (dict(record.source_json, license="cc-by-nc-nd-4.0"), {}),
            "share-alike": (dict(record.source_json, license="cc-by-sa-4.0"), {}),
            "unknown": (dict(record.source_json, license=""), {}),
        }
        for case, (source, options) in sources.items():
            with self.subTest(case=case):
                DocumentRecord.objects.filter(pk=record.pk).update(source_json=source)
                self.assertIn("## Licence and attribution", self.card_text(**options))
