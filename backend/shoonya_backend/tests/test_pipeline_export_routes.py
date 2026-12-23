"""P3-3b: the answers of a custom project leave the server (design spec B.7, B.10).

No new route. The two existing ones of a project get a branch for ``CustomAnnotation``:

  * ``GET|POST /projects/<id>/download/``        ``export_type`` JSONL (default; ``JSON`` means the same) or CSV;
  * ``GET|POST /projects/<id>/project_export/``  writes ``DocumentRecord.answers_json["p<id>"]``, sets ``exported``.

Who may use them is unchanged: the owner and the Admin of the project's organisation, and a superuser. The project
manager, annotators, reviewers, super checkers, another organisation and nobody are refused.
"""

import csv
import io
import json
import os
from types import SimpleNamespace
from unittest import mock

from django.utils import timezone
from django_celery_results.models import TaskResult

from django.core import mail

from dataset.models import DatasetInstance, DocumentRecord, TranslationPair
from functions.tasks import schedule_mail_to_download_all_projects
from hub import ingest
from projects import custom_export
from projects.annotation_schema import presets
from projects.models import (
    ANNOTATION_STAGE,
    REVIEW_STAGE,
    SUPERCHECK_STAGE,
    Project,
)
from projects.registry_helper import ProjectRegistry
from projects.tasks import export_project_in_place
from projects.views import get_project_export_status
from tasks.models import Annotation, Task

from .helpers import TenantTestCase
from .test_pipeline_custom_project import CUSTOM, CustomProjectCase

FILE_NAME = "a.person@somewhere.test-upload.csv"
AWKWARD = "ক্ষ র‍্যাব বাংলা 🙂 👨‍👩‍👧 \U00011107\U00011127 Kókborok"


def item(name, kind, value):
    return {
        "from_name": "q_" + name,
        "to_name": "f_text",
        "type": kind,
        "value": value,
    }


def keep(quality="4", note=None):
    result = [
        item("decision", "choices", {"choices": ["keep"]}),
        item("quality", "choices", {"choices": [quality]}),
    ]
    if note is not None:
        result.append(item("note", "textarea", {"text": [note]}))
    return result


def drop(*reasons, note=None):
    result = [
        item("decision", "choices", {"choices": ["drop"]}),
        item("drop_reasons", "choices", {"choices": list(reasons)}),
    ]
    if note is not None:
        result.append(item("note", "textarea", {"text": [note]}))
    return result


class ExportCase(CustomProjectCase):
    """A custom project with one task per record (preset ``web_text_keep_drop``)."""

    def setUp(self):
        super().setUp()
        for person, name in (
            (self.annotator, "Zelenka"),
            (self.reviewer, "Ysolde"),
            (self.checker, "Xanthe"),
        ):
            person.username = name
            person.first_name = name
            person.save()
        for record in self.records:
            record.source_json = {
                "kind": "upload",
                "file_name": FILE_NAME,
                "uploaded_at": "2026-12-01T00:00:00Z",
            }
            record.save()
        self.project = self.made()
        self.tasks = list(
            Task.objects.filter(project_id=self.project).order_by("input_data_id")
        )
        self.assertEqual(len(self.tasks), 3)

    # ---- building finished work ----

    def stage(self, stage):
        self.project.project_stage = stage
        self.project.save()

    def answer(self, task, result, user=None, level=1, parent=None, status="labeled"):
        return Annotation.objects.create(
            task=task,
            result=result,
            completed_by=user or self.annotator,
            annotation_type=level,
            parent_annotation=parent,
            annotation_status=status,
        )

    def finish(self, task, status, correct):
        task.task_status = status
        task.correct_annotation = correct
        task.save()

    def annotated(self, task, result=None):
        annotation = self.answer(task, keep() if result is None else result)
        self.finish(task, "annotated", annotation)
        return annotation

    def chain(self, task, levels=3):
        """Annotator, then reviewer, then super checker: the last one is the correct annotation."""
        first = self.answer(task, keep("1"))
        last, status = first, "annotated"
        if levels >= 2:
            last = self.answer(task, keep("2"), self.reviewer, 2, first, "accepted")
            status = "reviewed"
        if levels >= 3:
            last = self.answer(task, keep("3"), self.checker, 3, last, "validated")
            status = "super_checked"
        self.finish(task, status, last)
        return last

    # ---- requests ----

    def _client(self, user):
        """The owner when ``user`` is left out, nobody when it is ``False``."""
        if user is None:
            user = self.owner
        return self.client_for(user or None)

    def download(self, user=None, query="", method="get", project=None):
        client = self._client(user)
        url = "/projects/%d/download/%s" % ((project or self.project).pk, query)
        if method == "post":
            return client.post(url, {}, format="json")
        return client.get(url)

    def body_of(self, response):
        if response.streaming:
            return b"".join(response.streaming_content)
        return response.content

    def rows(self, query="", **kwargs):
        response = self.download(query=query, **kwargs)
        body = self.body_of(response)  # a streamed body can be read once
        self.assertEqual(response.status_code, 200, body[:600])
        text = body.decode("utf-8")
        return [json.loads(line) for line in text.split("\n") if line]

    def csv_rows(self, query="?export_type=CSV"):
        response = self.download(query=query)
        self.assertEqual(response.status_code, 200)
        text = self.body_of(response).decode("utf-8-sig")
        return list(csv.DictReader(io.StringIO(text, newline="")))

    def export(self, user=None, run=True):
        client = self._client(user)

        def inline(**kwargs):
            self.task_message = export_project_in_place(**kwargs)

        with mock.patch(
            "projects.views.export_project_in_place.delay",
            side_effect=inline if run else None,
        ) as delay:
            response = client.post("/projects/%d/project_export/" % self.project.pk)
        self.export_delay = delay
        return response

    def stored(self, task):
        return DocumentRecord.objects.get(pk=task.input_data_id).answers_json

    def snapshot(self):
        return (
            list(
                Task.objects.filter(project_id=self.project)
                .order_by("pk")
                .values_list("task_status", "output_data", "correct_annotation")
            ),
            list(
                DocumentRecord.objects.filter(instance_id=self.ds)
                .order_by("pk")
                .values_list("answers_json", flat=True)
            ),
        )


class RoleTests(ExportCase):
    def setUp(self):
        super().setUp()
        # members of the project, so that they are refused for their role and not only for not seeing it
        self.project.annotators.add(self.annotator, self.reviewer, self.checker)
        self.project.annotation_reviewers.add(self.reviewer, self.checker)
        self.project.review_supercheckers.add(self.checker)

    def refused(self):
        """403: sees the project, may not take its data out. 404: does not see it at all."""
        return (
            (self.manager, 403),
            (self.annotator, 403),
            (self.reviewer, 403),
            (self.checker, 403),
            (self.other_manager, 404),
            (self.outsider, 404),
            (self.other_owner, 404),
            (self.manager_b, 404),
            (self.annotator_b, 404),
            (False, 401),
        )

    def allowed(self):
        return (self.owner, self.admin_a, self.superuser)

    def test_download_roles(self):
        self.annotated(self.tasks[0])
        for user in self.allowed():
            for query in ("", "?export_type=CSV"):
                response = self.download(user=user, query=query)
                self.assertEqual(response.status_code, 200, user)
                self.assertIn(b"keep", self.body_of(response))
        for user, expected in self.refused():
            for query in ("", "?export_type=CSV"):
                for method in ("get", "post"):
                    response = self.download(user=user, query=query, method=method)
                    self.assertEqual(response.status_code, expected, (user, method))
                    self.assertNotIn(b"keep", self.body_of(response))
                    self.assertNotIn(b"document number", self.body_of(response))

    def test_export_roles(self):
        self.annotated(self.tasks[0])
        before = self.snapshot()
        for user, expected in self.refused():
            response = self.export(user=user)
            self.assertEqual(response.status_code, expected, user)
            self.export_delay.assert_not_called()
        self.assertEqual(self.snapshot(), before)
        for user in self.allowed():
            response = self.export(user=user)
            self.assertEqual(response.status_code, 200, (user, response.content[:300]))
            self.assertEqual(self.export_delay.call_count, 1)

    def test_an_archived_project_can_be_downloaded_but_not_exported(self):
        self.annotated(self.tasks[0])
        self.project.is_archived = True
        self.project.save()
        self.assertEqual(self.download().status_code, 200)
        before = self.snapshot()
        self.assertEqual(self.export().status_code, 403)
        self.assertEqual(self.snapshot(), before)


class FormatTests(ExportCase):
    def test_jsonl_is_the_default_and_json_means_the_same(self):
        self.annotated(self.tasks[0])
        for query in ("", "?export_type=JSONL", "?export_type=JSON"):
            response = self.download(query=query)
            self.assertEqual(response.status_code, 200, query)
            self.assertEqual(response["Content-Type"], "application/x-ndjson", query)
            disposition = response["Content-Disposition"]
            self.assertRegex(
                disposition,
                r'^attachment; filename="project-%d-answers-[0-9-]+\.jsonl"$'
                % self.project.pk,
            )
            self.assertIn(response["filename"], disposition)
            body = self.body_of(response)
            self.assertTrue(body.endswith(b"\n"))
            self.assertEqual(len(body.split(b"\n")), 2, "one line and the end of it")

    def test_csv(self):
        self.annotated(self.tasks[0])
        response = self.download(query="?export_type=CSV")
        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")
        self.assertIn('.csv"', response["Content-Disposition"])
        body = self.body_of(response)
        self.assertTrue(body.startswith(b"\xef\xbb\xbfrecord_id,"), body[:40])
        self.assertEqual(body.count(b"\xef\xbb\xbf"), 1)

    def test_the_rows_are_read_while_the_file_is_sent(self):
        """The live server's /tmp is memory (512 MB, shared): the file is not put there first."""
        for task in self.tasks:
            self.annotated(task)
        for query in ("", "?export_type=CSV"):
            with mock.patch.object(
                custom_export,
                "normalise_result",
                wraps=custom_export.normalise_result,
            ) as read, mock.patch.object(
                custom_export, "BATCH", 1
            ), mock.patch.object(
                custom_export, "PIECE", 1, create=True
            ), mock.patch(
                "tempfile.TemporaryFile", side_effect=AssertionError("no file")
            ):
                response = self.download(query=query)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.streaming)
                self.assertFalse(response.has_header("Content-Length"))
                self.assertEqual(response["X-Export-Rows"], "3")
                self.assertEqual(read.call_count, 0, "nothing is read yet")
                pieces = iter(response.streaming_content)
                next(pieces)
                self.assertLess(read.call_count, 3)
                self.assertTrue(b"".join(pieces))
                self.assertEqual(read.call_count, 3)

    def test_a_failure_on_the_way_is_not_a_complete_file(self):
        for task in self.tasks:
            self.annotated(task)
        real = custom_export.normalise_result

        def fail_on_the_last(*args):
            if fail_on_the_last.calls == 2:
                raise RuntimeError("lost the database")
            fail_on_the_last.calls += 1
            return real(*args)

        fail_on_the_last.calls = 0
        with mock.patch.object(custom_export, "normalise_result", fail_on_the_last):
            response = self.download()
            with self.assertRaises(RuntimeError):
                b"".join(response.streaming_content)

    def test_the_request_the_web_app_sends_today(self):
        self.annotated(self.tasks[0])
        statuses = "incomplete,annotated,reviewed,super_checked,exported"
        for export_type in ("JSON", "CSV"):
            response = self.download(
                query="?export_type=%s&task_status=%s&delivery=download"
                % (export_type, statuses),
                method="post",
            )
            self.assertEqual(response.status_code, 200, export_type)
            self.assertIn(b"keep", self.body_of(response))

    def test_other_formats_answer_a_clear_400(self):
        self.annotated(self.tasks[0])
        for name in ("TSV", "XLSX", "jsonl", "csv", "", "CONLL2003"):
            response = self.download(query="?export_type=" + name)
            self.assertEqual(response.status_code, 400, name)
            message = response.json()["message"]
            self.assertIn("JSONL", message)
            self.assertIn("CSV", message)


class RowTests(ExportCase):
    def test_a_row_holds_the_normalised_answer_and_its_origin(self):
        task = self.tasks[0]
        self.annotated(task, drop("adult", "spam_ads", note="বাজে 🙂"))
        (row,) = self.rows()
        record = DocumentRecord.objects.get(pk=task.input_data_id)
        self.assertEqual(
            row,
            {
                "record_id": record.pk,
                "external_id": "doc-0",
                "project_id": self.project.pk,
                "schema_version": 1,
                "task_id": task.pk,
                "stage": "annotated",
                "language": "Bengali",
                "fields": {
                    "text": "document number 0",
                    "url": "https://example.test/0",
                    "language_score": 0.97,
                },
                "answers": {
                    "decision": "drop",
                    "drop_reasons": ["spam_ads", "adult"],
                    "quality": None,
                    "note": "বাজে 🙂",
                },
                "source": {"kind": "upload", "uploaded_at": "2026-12-01T00:00:00Z"},
                "annotated_by": self.annotator.pk,
                "reviewed_by": None,
                "super_checked_by": None,
            },
        )

    def test_no_email_name_file_name_or_unused_column_in_any_byte(self):
        self.stage(SUPERCHECK_STAGE)
        for task in self.tasks:
            self.chain(task)
        Annotation.objects.filter(task__project_id=self.project).update(
            annotation_notes="note of Zelenka", review_notes="x@y.test"
        )
        for query in ("", "?export_type=CSV"):
            body = self.body_of(self.download(query=query))
            self.assertIn(b"keep", body)
            for secret in (
                b"@",
                b"Zelenka",
                b"Ysolde",
                b"Xanthe",
                b"somewhere",
                b"file_name",
                b"secret_note",
                b"never shown",
            ):
                self.assertNotIn(secret, body, (query, secret))
        response = self.export()
        self.assertNotIn(b"@", response.content)
        self.assertNotIn("@", json.dumps(self.snapshot()[1]))

    def test_iter_rows_without_internal_ids(self):
        self.annotated(self.tasks[0])
        (row,) = list(custom_export.iter_rows(self.project, internal=False))
        for key in ("annotated_by", "reviewed_by", "super_checked_by"):
            self.assertNotIn(key, row)

    def test_the_source_of_each_kind_of_record_keeps_its_known_keys_only(self):
        task = self.tasks[0]
        self.annotated(task)
        copy = {"kind": "copy", "from_instance": 3, "from_item": 9}
        for source in (copy, {"kind": "demo", "preset": "toxicity"}):
            DocumentRecord.objects.filter(pk=task.input_data_id).update(
                source_json=dict(source, someone="who@where.test")
            )
            self.assertEqual(self.rows()[0]["source"], source)
        DocumentRecord.objects.filter(pk=task.input_data_id).update(
            source_json=["not", "an object"]
        )
        self.assertEqual(self.rows()[0]["source"], {})

    def test_the_source_of_an_imported_record(self):
        """As the import writes it (``hub.ingest``): the commit it read is ``revision`` outside."""
        task = self.tasks[0]
        self.annotated(task)
        job = SimpleNamespace(
            pk=41,
            repo_id="a/b",
            revision_sha="0123abc",
            config="ben",
            split="train",
            source_license="odc-by",
            mapping_json={"columns": {"body": "text"}, "language": "Bengali"},
            options_json={},
        )
        imported, _, _ = ingest._record(
            job, self.ds, {"row_index": 7, "cells": {"body": "a\x00b"}}
        )
        self.assertEqual(imported.source_json["revision_sha"], "0123abc")
        DocumentRecord.objects.filter(pk=task.input_data_id).update(
            source_json=imported.source_json
        )
        self.assertEqual(
            self.rows()[0]["source"],
            {
                "kind": "hf",
                "repo_id": "a/b",
                "revision": "0123abc",
                "config": "ben",
                "split": "train",
                "row_index": 7,
                "license": "odc-by",
                "cleaned": {"text": ["nul"]},
            },
        )

    def test_cleaned_names_only_the_columns_the_form_reads(self):
        """``cleaned`` is keyed by the columns of the uploaded file, those the form does not use included."""
        task = self.tasks[0]
        self.annotated(task)
        records = DocumentRecord.objects.filter(pk=task.input_data_id)
        records.update(
            source_json={
                "kind": "upload",
                "cleaned": {"text": ["nul"], "phone_of_a_person": ["truncated"]},
            }
        )
        self.assertEqual(
            self.rows()[0]["source"], {"kind": "upload", "cleaned": {"text": ["nul"]}}
        )
        for cleaned in ({"phone_of_a_person": ["nul"]}, ["phone_of_a_person"], "x"):
            records.update(source_json={"kind": "upload", "cleaned": cleaned})
            self.assertEqual(self.rows()[0]["source"], {"kind": "upload"}, cleaned)

    def test_span_offsets_index_the_shown_text_of_the_task(self):
        project = self.made(
            self.create(self.manager, self.body(preset="entity_spans", title="spans"))
        )
        task = Task.objects.filter(project_id=project).order_by("input_data_id")[0]
        task.data["f_text"] = "🙂 Dhaka"
        task.save()
        question = presets.preset_schema("entity_spans").questions[0]
        mark = {
            "from_name": "q_" + question.name,
            "to_name": "f_" + question.target,
            "type": "labels",
            "value": {
                "start": 2,
                "end": 7,
                "text": "Dhaka",
                "labels": [question.labels[0].code],
            },
        }
        self.finish(task, "annotated", self.answer(task, [mark]))
        (row,) = self.rows(project=project)
        self.assertEqual(
            row["answers"][question.name],
            [
                {
                    "start": 2,
                    "end": 7,
                    "text": "Dhaka",
                    "labels": [question.labels[0].code],
                }
            ],
        )
        # the record says something else than the task showed: the shown text comes with the row
        self.assertEqual(row["shown_fields"], {question.target: "🙂 Dhaka"})

    def test_csv_columns_formula_escaping_and_scripts_round_trip(self):
        DocumentRecord.objects.filter(pk=self.tasks[1].input_data_id).update(
            fields_json={"text": "=1+1 " + AWKWARD, "url": None}
        )
        self.annotated(self.tasks[0], keep("5", note='=HYPERLINK("http://x","y")'))
        self.annotated(self.tasks[1], drop("adult", "spam_ads", note=AWKWARD))
        first, second = self.csv_rows()
        self.assertEqual(
            list(first),
            [
                "record_id",
                "external_id",
                "project_id",
                "schema_version",
                "task_id",
                "stage",
                "language",
                "fields.text",
                "fields.url",
                "fields.language_score",
                "answers.decision",
                "answers.drop_reasons",
                "answers.quality",
                "answers.note",
                "annotated_by",
                "reviewed_by",
                "super_checked_by",
                "source",
            ],
        )
        self.assertEqual(first["answers.note"], '\'=HYPERLINK("http://x","y")')
        self.assertEqual(first["answers.quality"], "5")
        self.assertEqual(first["annotated_by"], str(self.annotator.pk))
        self.assertEqual(second["fields.text"], "'=1+1 " + AWKWARD)
        self.assertEqual(second["answers.note"], AWKWARD)
        self.assertEqual(second["answers.drop_reasons"], "spam_ads;adult")

    def test_rows_come_in_task_order_across_batches(self):
        for task in self.tasks:
            self.annotated(task)
        with mock.patch.object(custom_export, "BATCH", 2):
            rows = self.rows()
        self.assertEqual(
            [row["task_id"] for row in rows], sorted(task.pk for task in self.tasks)
        )


class FinalTaskTests(ExportCase):
    def found(self, **kwargs):
        response = self.download(**kwargs)
        if response.status_code == 404:
            return {}
        self.assertEqual(response.status_code, 200)
        lines = self.body_of(response).decode().split("\n")
        rows = [json.loads(line) for line in lines if line]
        return {row["task_id"]: row for row in rows}

    def test_annotation_stage(self):
        done, skipped, open_ = self.tasks
        self.annotated(done)
        self.finish(skipped, "incomplete", None)
        self.answer(skipped, [], status="skipped")
        self.answer(open_, keep(), status="draft")
        self.assertEqual(list(self.found()), [done.pk])
        self.finish(done, "exported", done.correct_annotation)
        self.assertEqual(self.found()[done.pk]["stage"], "annotated")
        self.finish(done, "freezed", done.correct_annotation)
        self.assertEqual(self.found(), {})

    def test_review_stage(self):
        self.stage(REVIEW_STAGE)
        reviewed, annotated_only, exported = self.tasks
        self.chain(reviewed, levels=2)
        self.annotated(annotated_only)
        self.chain(exported, levels=2)
        self.finish(exported, "exported", exported.correct_annotation)
        rows = self.found()
        self.assertEqual(sorted(rows), sorted([reviewed.pk, exported.pk]))
        row = rows[reviewed.pk]
        self.assertEqual(row["stage"], "reviewed")
        self.assertEqual(row["answers"]["quality"], 2)
        self.assertEqual(
            (row["annotated_by"], row["reviewed_by"], row["super_checked_by"]),
            (self.annotator.pk, self.reviewer.pk, None),
        )

    def test_supercheck_stage(self):
        self.stage(SUPERCHECK_STAGE)
        checked, reviewed_only, annotated_only = self.tasks
        self.chain(checked)
        self.chain(reviewed_only, levels=2)
        self.annotated(annotated_only)
        rows = self.found()
        self.assertEqual(list(rows), [checked.pk])
        row = rows[checked.pk]
        self.assertEqual(row["stage"], "super_checked")
        self.assertEqual(row["answers"]["quality"], 3)
        self.assertEqual(
            (row["annotated_by"], row["reviewed_by"], row["super_checked_by"]),
            (self.annotator.pk, self.reviewer.pk, self.checker.pk),
        )

    def test_an_exported_task_whose_answer_never_reached_the_stage_is_left_out(self):
        """A stage change can leave an ``exported`` task pointing at the answer of an earlier stage."""
        task = self.tasks[0]
        annotation = self.answer(task, keep())
        self.finish(task, "exported", annotation)
        for stage in (REVIEW_STAGE, SUPERCHECK_STAGE):
            self.stage(stage)
            response = self.download()
            self.assertEqual(response.status_code, 404, stage)
            self.assertEqual(response.json()["without_final_answer"], 1)

    def test_the_task_status_filter_only_narrows(self):
        first, second, third = self.tasks
        self.annotated(first)
        self.annotated(second)
        self.finish(second, "exported", second.correct_annotation)
        self.answer(third, keep(), status="draft")
        self.assertEqual(list(self.found(query="?task_status=exported")), [second.pk])
        self.assertEqual(list(self.found(query="?task_status=annotated")), [first.pk])
        self.assertEqual(self.found(query="?task_status=incomplete,reviewed"), {})


class CountTests(ExportCase):
    """B5: with two annotators per task the server keeps no final answer. Such tasks are counted and reported."""

    def two_annotators(self, task):
        self.answer(task, keep("1"))
        self.answer(task, keep("2"), self.reviewer)
        self.finish(task, "annotated", None)

    def test_the_real_server_leaves_no_final_answer_with_two_annotators(self):
        Project.objects.filter(pk=self.project.pk).update(
            required_annotators_per_task=2
        )
        self.project.annotators.add(self.annotator, self.reviewer)
        Project.objects.filter(pk=self.project.pk).update(is_published=True)
        task_id = None
        for user in (self.annotator, self.reviewer):
            client = self.client_for(user)
            pulled = client.post(
                "/projects/%d/assign_new_tasks/" % self.project.pk, {}, format="json"
            )
            self.assertEqual(pulled.status_code, 200, pulled.content[:300])
            opened = client.post(
                "/projects/%d/next/" % self.project.pk,
                {"mode": "annotation"},
                format="json",
            )
            self.assertEqual(opened.status_code, 200, opened.content[:300])
            self.assertEqual(task_id or opened.json()["id"], opened.json()["id"])
            task_id = opened.json()["id"]
            annotation = Annotation.objects.get(task_id=task_id, completed_by=user)
            saved = client.patch(
                "/annotation/%d/" % annotation.pk,
                {
                    "result": keep(),
                    "task_id": task_id,
                    "lead_time": 1.0,
                    "annotation_status": "labeled",
                },
                format="json",
            )
            self.assertEqual(saved.status_code, 200, saved.content[:300])
        task = Task.objects.get(pk=task_id)
        self.assertEqual(task.task_status, "annotated")
        self.assertIsNone(task.correct_annotation)
        response = self.download()
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["without_final_answer"], 1)

    def test_the_download_counts_them_in_its_headers(self):
        done, ambiguous, withdrawn = self.tasks
        self.annotated(done)
        self.two_annotators(ambiguous)
        self.annotated(withdrawn)
        DocumentRecord.objects.filter(pk=withdrawn.input_data_id).update(
            withdrawn_at=timezone.now()
        )
        for query in ("", "?export_type=CSV"):
            response = self.download(query=query)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["X-Export-Rows"], "1")
            self.assertEqual(response["X-Export-Without-Final-Answer"], "1")
            self.assertEqual(response["X-Export-Withdrawn"], "1")
            self.assertEqual(response["X-Export-Without-Record"], "0")
            exposed = response["Access-Control-Expose-Headers"]
            for name in (
                "Content-Disposition",
                "X-Export-Rows",
                "X-Export-Without-Final-Answer",
                "X-Export-Withdrawn",
                "X-Export-Without-Record",
            ):
                self.assertIn(name, exposed)
        self.assertEqual([row["task_id"] for row in self.rows()], [done.pk])

    def test_nothing_to_download_says_why(self):
        response = self.download()
        self.assertEqual(response.status_code, 404)
        self.assertIn("No finished task", response.json()["message"])
        self.two_annotators(self.tasks[0])
        response = self.download(query="?export_type=CSV")
        self.assertEqual(response.status_code, 404)
        data = response.json()
        self.assertEqual(data["without_final_answer"], 1)
        self.assertIn("1 finished task has no final answer", data["message"])

    def test_a_record_of_another_organisation_is_neither_read_nor_written(self):
        foreign_set = DatasetInstance.objects.create(
            instance_name="other org",
            organisation_id=self.other_org,
            dataset_type="DocumentRecord",
        )
        foreign = DocumentRecord.objects.create(
            instance_id=foreign_set,
            language="Bengali",
            fields_json={"text": "org B secret"},
        )
        task, other = self.tasks[0], self.tasks[1]
        self.annotated(task)
        self.annotated(other)
        Task.objects.filter(pk=task.pk).update(input_data=foreign)
        response = self.download()
        self.assertEqual(response["X-Export-Without-Record"], "1")
        self.assertNotIn(b"org B secret", self.body_of(response))
        self.assertEqual(self.export().status_code, 200)
        foreign.refresh_from_db()
        self.assertIsNone(foreign.answers_json)
        task.refresh_from_db()
        self.assertEqual(task.task_status, "annotated")

    def test_the_export_message_counts_them(self):
        done, ambiguous, _ = self.tasks
        self.annotated(done)
        self.two_annotators(ambiguous)
        response = self.export()
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["exported"], 1)
        self.assertEqual(data["without_final_answer"], 1)
        self.assertIn("1 finished task has no final answer", data["message"])
        ambiguous.refresh_from_db()
        self.assertEqual(ambiguous.task_status, "annotated")
        self.assertIsNone(self.stored(ambiguous))


class ExportInPlaceTests(ExportCase):
    def key(self):
        return "p%d" % self.project.pk

    def test_writes_answers_json_and_sets_exported(self):
        done, open_, _ = self.tasks
        DocumentRecord.objects.filter(pk=done.input_data_id).update(
            answers_json={"p999999": {"kept": True}}
        )
        self.annotated(done, keep("5", note=AWKWARD))
        response = self.export()
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(response.json()["exported"], 1)
        stored = self.stored(done)
        self.assertEqual(stored["p999999"], {"kept": True})
        entry = stored[self.key()]
        self.assertEqual(
            sorted(entry), ["answers", "exported_at", "schema_version", "stage"]
        )
        self.assertEqual(entry["schema_version"], 1)
        self.assertEqual(entry["stage"], "annotated")
        self.assertEqual(
            entry["answers"],
            {"decision": "keep", "drop_reasons": None, "quality": 5, "note": AWKWARD},
        )
        self.assertRegex(entry["exported_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        done.refresh_from_db()
        self.assertEqual(done.task_status, "exported")
        self.assertEqual(done.output_data_id, done.input_data_id)
        open_.refresh_from_db()
        self.assertEqual(open_.task_status, "incomplete")
        self.assertIsNone(self.stored(open_))

    def test_a_failed_export_shows_as_failed(self):
        """The project's status is looked up by the text of the queued arguments: the id has to be text."""
        self.annotated(self.tasks[0])
        self.assertEqual(self.export(run=False).status_code, 200)
        queued = self.export_delay.call_args[1]
        self.assertEqual(
            queued,
            {
                "annotation_fields": [],
                "project_id": str(self.project.pk),
                "project_type": CUSTOM,
                "get_request_data": {},
            },
        )
        TaskResult.objects.create(
            task_id="export-that-failed",
            task_name="projects.tasks.export_project_in_place",
            task_kwargs=repr(queued),
            status="FAILURE",
        )
        self.assertEqual(get_project_export_status(self.project.pk)[0], "FAILURE")

    def test_a_second_export_changes_nothing(self):
        for task in self.tasks:
            self.annotated(task)
        later = timezone.now() + timezone.timedelta(days=1)
        self.assertEqual(self.export().status_code, 200)
        first = self.snapshot()
        with mock.patch.object(custom_export.timezone, "now", return_value=later):
            response = self.export()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.snapshot(), first)
        self.assertIn("0 changed", self.task_message)

    def test_a_changed_answer_is_written_again(self):
        task = self.tasks[0]
        annotation = self.annotated(task)
        self.export()
        annotation.result = keep("1")
        annotation.save()
        self.export()
        self.assertEqual(self.stored(task)[self.key()]["answers"]["quality"], 1)

    def test_nothing_to_export(self):
        response = self.export()
        self.assertEqual(response.status_code, 200)
        self.assertIn("No tasks to export!", response.json()["message"])
        self.export_delay.assert_not_called()

    def test_review_stage_exports_the_reviewed_answer(self):
        self.stage(REVIEW_STAGE)
        reviewed, annotated_only, _ = self.tasks
        self.chain(reviewed, levels=2)
        self.annotated(annotated_only)
        self.export()
        self.assertEqual(self.stored(reviewed)[self.key()]["stage"], "reviewed")
        self.assertEqual(self.stored(reviewed)[self.key()]["answers"]["quality"], 2)
        self.assertIsNone(self.stored(annotated_only))
        annotated_only.refresh_from_db()
        self.assertEqual(annotated_only.task_status, "annotated")

    def test_supercheck_stage_exports_the_checked_answer(self):
        self.stage(SUPERCHECK_STAGE)
        checked, reviewed_only, _ = self.tasks
        self.chain(checked)
        self.chain(reviewed_only, levels=2)
        self.export()
        self.assertEqual(self.stored(checked)[self.key()]["stage"], "super_checked")
        self.assertEqual(self.stored(checked)[self.key()]["answers"]["quality"], 3)
        self.assertIsNone(self.stored(reviewed_only))

    def test_across_batches_and_a_withdrawn_record(self):
        for task in self.tasks:
            self.annotated(task)
        DocumentRecord.objects.filter(pk=self.tasks[2].input_data_id).update(
            withdrawn_at=timezone.now()
        )
        with mock.patch.object(custom_export, "BATCH", 1):
            response = self.export()
        self.assertEqual(response.json()["exported"], 2)
        self.assertEqual(response.json()["withdrawn"], 1)
        self.assertIsNone(self.stored(self.tasks[2]))
        self.assertEqual(
            [
                Task.objects.get(pk=task.pk).task_status for task in self.tasks
            ],
            ["exported", "exported", "annotated"],
        )

    def test_a_task_sent_back_while_the_export_runs_is_not_marked_exported(self):
        annotation = self.annotated(self.tasks[0])
        chunks = custom_export._chunks

        def sent_back_after_the_ids_were_read(items):
            # sent back for revision: the answer stays where it is, only the status says it is not finished
            self.finish(self.tasks[0], "incomplete", annotation)
            return chunks(items)

        with mock.patch.object(
            custom_export, "_chunks", sent_back_after_the_ids_were_read
        ):
            report = custom_export.export_in_place(self.project)
        self.assertEqual(report["exported"], 0)
        self.assertEqual(
            Task.objects.get(pk=self.tasks[0].pk).task_status, "incomplete"
        )
        self.assertIsNone(self.stored(self.tasks[0]))

    def test_the_dataset_download_holds_the_answers(self):
        self.annotated(self.tasks[0], keep(note="visible in the dataset"))
        self.export()
        response = self.client_for(self.owner).get(
            "/data/instances/%d/download/" % self.ds.pk
        )
        self.assertEqual(response.status_code, 200)
        body = self.body_of(response).decode()
        self.assertIn("answers_json", body)
        self.assertIn("visible in the dataset", body)
        self.assertIn(self.key(), body)


class DownloadAllProjectsTests(ExportCase):
    """``functions.tasks`` downloads every project of a workspace through the same view, in the worker.

    That task is dormant: its call of ``get_proj_objs`` lacks an argument, so it stops before it reads a project.
    It mails the data of every project type and nobody has reviewed who may get what (FORK_NOTES.md, "Known
    issues"), so it stays that way until somebody has. Its handling of the download is tested past that call."""

    def test_the_task_stays_dormant(self):
        self.annotated(self.tasks[0])
        with mock.patch(
            "functions.tasks.upload_all_projects_to_blob_and_get_url"
        ) as upload, mock.patch("functions.tasks.Lock"):
            with self.assertRaisesRegex(TypeError, "get_proj_objs"):
                schedule_mail_to_download_all_projects.run(
                    True, False, self.ws_a.pk, None, self.owner.pk
                )
        upload.assert_not_called()
        self.assertEqual(mail.outbox, [])

    def test_custom_and_refused_downloads_are_handled(self):
        self.annotated(self.tasks[0])
        # no finished task: that download answers 404
        self.made(
            self.create(self.manager, self.body(title="nothing finished"))
        )
        files = {}

        def upload(directory):
            for name in os.listdir(directory):
                with open(os.path.join(directory, name), "rb") as one:
                    files[name] = one.read()
            return "https://example.test/all.zip"

        with mock.patch(
            "functions.tasks.upload_all_projects_to_blob_and_get_url", upload
        ), mock.patch("functions.tasks.Lock"), mock.patch(
            "functions.tasks.get_proj_objs",
            return_value=Project.objects.filter(workspace_id=self.ws_a),
        ):
            schedule_mail_to_download_all_projects.run(
                True, False, self.ws_a.pk, None, self.owner.pk
            )
        name = "%d - %s.csv" % (self.project.pk, self.project.title)
        self.assertEqual(sorted(files), [name])
        self.assertTrue(files[name].startswith(b"\xef\xbb\xbfrecord_id,"))
        self.assertIn(b"keep", files[name])
        self.assertNotIn(b"@", files[name])


class FixedTypeUnchangedTests(TenantTestCase):
    """A type that is not custom goes the way it went before: same download, same export."""

    def setUp(self):
        super().setUp()
        self.ds = DatasetInstance.objects.create(
            instance_name="pairs",
            organisation_id=self.org,
            dataset_type="TranslationPair",
        )
        self.pair = TranslationPair.objects.create(
            instance_id=self.ds,
            input_language="English",
            output_language="Bengali",
            input_text="hello",
            machine_translation="ওহে",
        )
        self.project = Project.objects.create(
            title="fixed",
            organization_id=self.org,
            workspace_id=self.ws_a,
            created_by=self.owner,
            project_type="TranslationEditing",
            project_mode="Annotation",
            label_config=ProjectRegistry.get_instance().get_label_studio_jsx_payload(
                "TranslationEditing"
            ),
        )
        self.project.dataset_id.add(self.ds)
        self.task = Task.objects.create(
            project_id=self.project,
            input_data=self.pair,
            data={
                "input_language": "English",
                "output_language": "Bengali",
                "input_text": "hello",
                "machine_translation": "ওহে",
            },
        )
        annotation = Annotation.objects.create(
            task=self.task,
            completed_by=self.annotator,
            annotation_status="labeled",
            result=[
                {
                    "id": "a",
                    "from_name": "output_text",
                    "to_name": "input_text",
                    "type": "textarea",
                    "value": {"text": ["হ্যালো"]},
                }
            ],
        )
        self.task.correct_annotation = annotation
        self.task.task_status = "annotated"
        self.task.save()
        os.makedirs(os.environ.get("EXPORT_DIR", "/usr"), exist_ok=True)

    def test_download_is_the_generic_one(self):
        with mock.patch.object(custom_export, "iter_rows", create=True) as rows:
            response = self.client_for(self.owner).get(
                "/projects/%d/download/?export_type=JSON" % self.project.pk
            )
        rows.assert_not_called()
        self.assertEqual(response.status_code, 200, response.content[:400])
        # the generic rows as before: task data, the raw annotations and the annotator's address
        (exported,) = json.loads(response.content)
        self.assertEqual(exported["data"]["annotator_email"], self.annotator.email)
        self.assertEqual(
            exported["annotations"][0]["result"][0]["value"], {"text": ["হ্যালো"]}
        )
        self.assertNotIn("X-Export-Rows", response)
        response = self.client_for(self.owner).get(
            "/projects/%d/download/" % self.project.pk
        )
        self.assertEqual(response["Content-Type"], "application/.csv")

    def test_export_is_the_generic_one(self):
        with mock.patch.object(
            custom_export, "export_in_place", create=True
        ) as custom:
            with mock.patch(
                "projects.views.export_project_in_place.delay",
                side_effect=lambda **kwargs: export_project_in_place(**kwargs),
            ):
                response = self.client_for(self.owner).post(
                    "/projects/%d/project_export/" % self.project.pk
                )
        custom.assert_not_called()
        self.assertEqual(response.json(), {"message": "Project Export Started."})
        self.pair.refresh_from_db()
        self.assertEqual(self.pair.output_text, "হ্যালো")
        self.task.refresh_from_db()
        self.assertEqual(self.task.task_status, "exported")
