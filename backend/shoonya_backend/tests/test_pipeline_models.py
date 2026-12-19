"""The two new tables of the pipeline (design spec B.1, B.5): DocumentRecord and ProjectSchemaVersion, file upload
into DocumentRecord, and the job that copies an existing dataset into a DocumentRecord dataset.

Who may reach what (nothing here adds a route that skips the scoped-permission pattern):
  * upload, download, items, dataset types: the existing DatasetInstanceViewSet / DatasetItemsViewSet routes;
  * the copy route: a new action on DatasetInstanceViewSet (same mixin, same owner-only decorator as ``upload``);
  * ProjectSchemaVersion: no route in this card (only the read-only admin, for superusers).
"""

import ast
import csv
import hashlib
import io
import json
from unittest import mock

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
import pathlib

from django.db import IntegrityError, connection, transaction
from django.test import Client

from dataset import document_records as dr
from dataset.models import (
    DATASET_TYPE_CHOICES,
    ALLOWED_CELERY_TASKS,
    DatasetBase,
    DatasetInstance,
    DocumentRecord,
    SentenceText,
    TranslationPair,
)
from dataset.tasks import DatasetUploadError, upload_data_to_data_instance
from projects.annotation_schema.spec import canonical_dict, parse_schema, schema_sha256
from projects.models import Project, ProjectSchemaVersion
from users.models import User

from .helpers import TenantTestCase
from .pipeline_payloads import SPEC_EXAMPLE

OLD_TYPES = [
    "SentenceText",
    "TranslationPair",
    "QuestionAnswer",
    "Summarization",
    "TextAudit",
    "OCRDocument",
    "BlockText",
    "Conversation",
    "SpeechConversation",
]

BENGALI = "\u0986\u09ae\u09bf \u09ad\u09be\u09a4 \u0996\u09be\u0987"


def upload(ds, content, content_type="csv", **extra):
    """The Celery task, called in-process like a worker would."""
    return upload_data_to_data_instance(
        pk=ds.pk,
        dataset_type=ds.dataset_type,
        dataset_string=content,
        content_type=content_type,
        deduplicate=False,
        **extra,
    )


def upload_failure(ds, content, content_type="csv", **extra):
    try:
        upload(ds, content, content_type, **extra)
    except DatasetUploadError as error:
        return error
    raise AssertionError("the upload was expected to fail")


class RecordTestCase(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.ds = DatasetInstance.objects.create(
            instance_name="web text",
            organisation_id=self.org,
            dataset_type="DocumentRecord",
        )
        self.ds.users.add(self.owner, self.manager, self.annotator)

    def make(self, **fields):
        values = dict(
            instance_id=self.ds,
            language="Kokborok",
            fields_json={"text": "hello world"},
        )
        values.update(fields)
        return DocumentRecord.objects.create(**values)


class DocumentRecordModelTests(RecordTestCase):
    def test_document_record_round_trip(self):
        provenance = {
            "kind": "hf",
            "repo_id": "org/data",
            "revision": "abc",
            "config": "trp_Latn",
            "row_index": 4,
        }
        record = self.make(
            language="Bengali",
            fields_json={
                "text": BENGALI,
                "url": "https://example.test/a",
                "score": 0.97,
                "flag": True,
                "none": None,
            },
            external_id="<urn:uuid:1>",
            source_json=provenance,
        )
        loaded = DocumentRecord.objects.get(pk=record.pk)
        self.assertEqual(loaded.language, "Bengali")
        self.assertEqual(loaded.fields_json["text"], BENGALI)
        self.assertEqual(loaded.fields_json["score"], 0.97)
        self.assertIs(loaded.fields_json["flag"], True)
        self.assertIsNone(loaded.fields_json["none"])
        self.assertEqual(loaded.external_id, "<urn:uuid:1>")
        self.assertEqual(loaded.source_json, provenance)
        self.assertEqual(loaded.instance_id, self.ds)  # inherited from DatasetBase
        self.assertEqual(DatasetBase.objects.get(pk=record.pk).documentrecord, loaded)
        self.assertEqual(DatasetBase.objects.get(pk=record.pk).instance_id, self.ds)

    def test_defaults(self):
        record = DocumentRecord.objects.create(instance_id=self.ds, language="English")
        record.refresh_from_db()
        self.assertEqual(record.fields_json, {})
        self.assertEqual(record.source_json, {})
        self.assertIsNone(record.answers_json)
        self.assertIsNone(record.withdrawn_at)
        self.assertIsNone(record.source_key)
        self.assertEqual(record.external_id, "")

    def test_source_key_unique_and_nulls_allowed(self):
        self.make()
        self.make()  # two rows without a key are fine
        self.make(source_key="a" * 64)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make(source_key="a" * 64)
        other = DatasetInstance.objects.create(
            instance_name="other",
            organisation_id=self.org,
            dataset_type="DocumentRecord",
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            DocumentRecord.objects.create(
                instance_id=other,
                language="English",
                fields_json={},
                source_key="a" * 64,
            )

    def test_hashes_are_computed_on_save(self):
        text = "one two three " * 20
        record = self.make(fields_json={"text": text})
        self.assertEqual(record.content_hash, dr.content_hash({"text": text}))
        self.assertEqual(record.simhash, dr.simhash64(text))
        record.refresh_from_db()
        self.assertEqual(record.content_hash, dr.content_hash({"text": text}))
        self.assertEqual(record.simhash, dr.simhash64(text))

    def test_changing_the_text_changes_the_hashes(self):
        record = self.make(fields_json={"text": "first text " * 10})
        old = (record.content_hash, record.simhash)
        record.fields_json = {"text": "something else entirely " * 10}
        record.save()
        record.refresh_from_db()
        self.assertNotEqual((record.content_hash, record.simhash), old)
        self.assertEqual(record.content_hash, dr.content_hash(record.fields_json))

    def test_a_record_without_a_text_field_hashes_all_fields(self):
        record = self.make(fields_json={"input_text": "a", "output_text": "b"})
        self.assertEqual(
            record.content_hash,
            dr.content_hash({"input_text": "a", "output_text": "b"}),
        )
        self.assertIsNone(record.simhash)

    def test_saving_only_answers_does_not_rehash(self):
        record = self.make(fields_json={"text": "keep me " * 10})
        before = (record.content_hash, record.simhash)
        with mock.patch("dataset.document_records.simhash64") as simhash:
            record.answers_json = {"p1": {"schema_version": 1}}
            record.save(update_fields=["answers_json"])
        simhash.assert_not_called()
        record.refresh_from_db()
        self.assertEqual((record.content_hash, record.simhash), before)
        self.assertEqual(record.answers_json, {"p1": {"schema_version": 1}})

    def test_saving_fields_with_update_fields_stores_the_new_hashes(self):
        record = self.make(fields_json={"text": "old text " * 10})
        record.fields_json = {"text": "new text " * 10}
        record.save(update_fields=["fields_json"])
        record.refresh_from_db()
        self.assertEqual(record.content_hash, dr.content_hash(record.fields_json))
        self.assertEqual(record.simhash, dr.simhash64(record.fields_json["text"]))

    def test_the_fields_object_is_validated_on_full_clean_and_on_save(self):
        bad = {
            "not_an_object": ["a"],
            "a_string": "text",
            "bad key": {"Bad Key": "x"},
            "uppercase key": {"Text": "x"},
            "digit first": {"1a": "x"},
            "key too long": {"k" * 65: "x"},
            "nested": {"k": {"a": 1}},
            "list value": {"k": [1]},
            "nul": {"k": "a\x00b"},
            "lone surrogate": {"k": "a\ud800"},
            "long string": {"k": "a" * 100001},
            "too many keys": {"k%d" % i: "v" for i in range(65)},
            "too big": {"k%d" % i: "a" * 100000 for i in range(6)},
            "nan": {"k": float("nan")},
        }
        for label, value in bad.items():
            with self.subTest(label):
                record = DocumentRecord(
                    instance_id=self.ds, language="English", fields_json=value
                )
                with self.assertRaises(ValidationError):
                    record.full_clean()
                with self.assertRaises(ValidationError):
                    record.save()
        self.assertEqual(DocumentRecord.objects.count(), 0)

    def test_the_limits_themselves_are_allowed(self):
        ok = {"k%d" % i: "v" for i in range(64)}
        self.make(fields_json=ok)
        self.make(fields_json={"k": "a" * 100000})
        self.make(fields_json={"c%d" % i: "a" * 100000 for i in range(5)})
        self.make(fields_json={"k" * 64: 1})

    def test_duplicates_are_found_by_the_content_hash(self):
        """The owner's "remove duplicates" route takes column names: content_hash is one."""
        from dataset.tasks import deduplicate_dataset_instance_items

        first = self.make(fields_json={"text": "the same  text", "url": "a"})
        self.make(fields_json={"text": "the same text\n", "url": "b"})
        other = self.make(fields_json={"text": "another text", "url": "c"})
        self.assertEqual(
            first.content_hash,
            DocumentRecord.objects.exclude(pk=other.pk).last().content_hash,
        )
        result = deduplicate_dataset_instance_items(self.ds.pk, ["content_hash"])
        self.assertIn("Deleted 1 duplicate", result)
        self.assertEqual(DocumentRecord.objects.filter(instance_id=self.ds).count(), 2)

    def test_the_language_is_validated(self):
        record = DocumentRecord(instance_id=self.ds, language="Klingon", fields_json={})
        with self.assertRaises(ValidationError):
            record.full_clean()

    def test_dataset_types_route_lists_document_record(self):
        response = self.client_for(self.owner).get("/data/instances/dataset_types/")
        self.assertEqual(response.status_code, 200)
        types = list(response.json())
        for old in OLD_TYPES:
            self.assertIn(old, types)
        self.assertIn("DocumentRecord", types)
        self.assertEqual(len(types), 10)
        self.assertEqual([t for t, _ in DATASET_TYPE_CHOICES][-1], "DocumentRecord")

    def test_a_dataset_of_the_new_type_can_be_created_through_the_route(self):
        response = self.client_for(self.owner).post(
            "/data/instances/",
            {
                "instance_name": "created through the API",
                "organisation_id": self.org.pk,
                "dataset_type": "DocumentRecord",
                "users": [self.owner.pk],
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)

    def test_the_dataset_fields_route_describes_the_columns(self):
        response = self.client_for(self.owner).get(
            "/data/dataset_fields/DocumentRecord/"
        )
        self.assertEqual(response.status_code, 200)
        for column in (
            "language",
            "fields_json",
            "external_id",
            "source_key",
            "content_hash",
            "simhash",
            "source_json",
            "answers_json",
            "withdrawn_at",
        ):
            self.assertIn(column, response.json())

    def test_items_route_lists_records_for_the_owner_only(self):
        self.make(external_id="e1", fields_json={"text": "kokborok sentence"})
        self.make(external_id="e2", fields_json={"text": "other thing"})
        body = {"instance_ids": [self.ds.pk], "dataset_type": "DocumentRecord"}
        response = self.client_for(self.owner).post(
            "/data/dataitems/get_data_items/", body, format="json"
        )
        self.assertEqual(response.status_code, 200, response.content)
        results = response.json()["results"]
        self.assertEqual({row["external_id"] for row in results}, {"e1", "e2"})
        self.assertEqual(
            {row["fields_json"]["text"] for row in results},
            {"kokborok sentence", "other thing"},
        )
        for denied in (self.manager, self.annotator, self.other_owner):
            self.assertIn(
                self.client_for(denied)
                .post("/data/dataitems/get_data_items/", body, format="json")
                .status_code,
                (403, 404),
            )

    def test_items_route_can_search_the_json_column_and_filter_on_a_key(self):
        self.make(
            external_id="e1",
            fields_json={"text": "kokborok sentence", "lang": "trp_Latn"},
        )
        self.make(
            external_id="e2", fields_json={"text": "other thing", "lang": "ben_Beng"}
        )
        owner = self.client_for(self.owner)
        found = owner.post(
            "/data/dataitems/get_data_items/",
            {"instance_ids": [self.ds.pk], "search_keys": {"fields_json": "kokborok"}},
            format="json",
        ).json()["results"]
        self.assertEqual([row["external_id"] for row in found], ["e1"])
        high = owner.post(
            "/data/dataitems/get_data_items/",
            {
                "instance_ids": [self.ds.pk],
                "filter_string": "fields_json__lang__icontains=trp",
            },
            format="json",
        ).json()["results"]
        self.assertEqual([row["external_id"] for row in high], ["e1"])


class UploadTests(RecordTestCase):
    CSV = (
        "language,text,url,Lang Score,=cmd\n"
        'Bengali,"first \x00 text",https://example.test/a,0.97,=1+1\n'
        "English,second text,https://example.test/b,0.5,x\n"
    )

    def records(self):
        return list(DocumentRecord.objects.filter(instance_id=self.ds).order_by("pk"))

    def test_upload_csv_packs_columns_into_fields_json(self):
        result = upload(self.ds, self.CSV, filename="web.csv")
        self.assertEqual(result, "All 2 rows uploaded together.")
        first, second = self.records()
        self.assertEqual(first.language, "Bengali")
        self.assertEqual(second.language, "English")
        self.assertEqual(set(first.fields_json), {"text", "url", "lang_score", "cmd"})
        self.assertEqual(first.fields_json["text"], "first \ufffd text")  # the NUL
        self.assertEqual(first.fields_json["url"], "https://example.test/a")
        self.assertEqual(
            first.fields_json["lang_score"], "0.97"
        )  # a CSV cell stays text
        self.assertEqual(first.fields_json["cmd"], "=1+1")
        self.assertNotIn(
            "language", first.fields_json
        )  # a model column is not repeated
        self.assertEqual(first.content_hash, dr.content_hash(first.fields_json))
        self.assertEqual(first.simhash, dr.simhash64(first.fields_json["text"]))
        self.assertNotEqual(first.content_hash, second.content_hash)
        self.assertEqual(first.instance_id, self.ds)

    def test_provenance_records_the_file_and_what_was_cleaned(self):
        upload(self.ds, self.CSV, filename="web.csv")
        first = self.records()[0]
        self.assertEqual(first.source_json["kind"], "upload")
        self.assertEqual(first.source_json["file_name"], "web.csv")
        self.assertRegex(first.source_json["uploaded_at"], r"^\d{4}-\d\d-\d\dT")
        self.assertIsNone(first.source_key)

    def test_a_column_name_used_twice_is_refused_not_silently_merged(self):
        error = upload_failure(self.ds, "language,text,text\nEnglish,one,two\n")
        self.assertEqual(error.errors[0]["row"], 0)
        self.assertEqual(error.errors[0]["column"], "(header)")
        self.assertIn("text", error.errors[0]["message"])
        self.assertIn("more than once", error.errors[0]["message"])
        self.assertEqual(DocumentRecord.objects.count(), 0)

    def test_names_that_differ_only_after_slugging_are_still_kept_apart(self):
        upload(self.ds, "language,Text,text\nEnglish,one,two\n")
        self.assertEqual(
            self.records()[0].fields_json, {"text": "one", "text_2": "two"}
        )

    def test_bidi_controls_in_a_cell_are_noted_and_kept(self):
        text = "abc \u202e def \u200d joined \u2066x"
        upload(
            self.ds,
            json.dumps([{"language": "English", "text": text, "note": "a\u200db"}]),
            "json",
        )
        record = self.records()[0]
        self.assertEqual(record.fields_json["text"], text)
        self.assertEqual(
            record.fields_json["note"], "a\u200db"
        )  # a joiner stays, with no flag
        self.assertEqual(record.source_json["cleaned"], {"text": ["bidi_control"]})

    def test_the_cell_cap_is_explicit(self):
        import csv as csv_module

        previous = csv_module.field_size_limit(
            2**31 - 1
        )  # what the CSV export leaves behind in a worker
        try:
            big = "language,text\nEnglish," + "a" * 131072 + "\n"
            upload(self.ds, big)
            record = self.records()[0]
            self.assertEqual(len(record.fields_json["text"]), 100000)
            self.assertEqual(record.source_json["cleaned"], {"text": ["truncated"]})
            error = upload_failure(
                self.ds, "language,text\nEnglish," + "a" * 131073 + "\n"
            )
            message = error.errors[0]["message"]
            self.assertEqual(error.errors[0]["row"], 0)
            self.assertIn("100,000", message)
            self.assertIn("131,072", message)
            self.assertIn("truncated", message)
            self.assertEqual(
                csv_module.field_size_limit(), 2**31 - 1
            )  # put back as it was
        finally:
            csv_module.field_size_limit(previous)

    def test_a_cell_that_was_cut_or_cleaned_is_noted_in_the_provenance(self):
        body = json.dumps(
            [
                {
                    "language": "English",
                    "text": "a\u0000b",
                    "meta": {"k": 1},
                    "long": "x" * 100005,
                },
                {"language": "English", "text": "clean", "meta": "", "long": ""},
            ]
        )
        upload(self.ds, body, "json", filename="r.json")
        first, second = self.records()
        self.assertEqual(
            first.source_json["cleaned"],
            {"text": ["nul"], "meta": ["json"], "long": ["truncated"]},
        )
        self.assertNotIn("cleaned", second.source_json)
        self.assertEqual(first.fields_json["meta"], '{"k":1}')
        self.assertEqual(len(first.fields_json["long"]), 100000)

    def test_json_upload_keeps_numbers_and_booleans(self):
        body = json.dumps(
            [
                {
                    "language": "English",
                    "text": "x",
                    "score": 0.5,
                    "n": 3,
                    "ok": True,
                    "nothing": None,
                }
            ]
        )
        upload(self.ds, body, "json")
        record = self.records()[0]
        self.assertEqual(
            record.fields_json,
            {"text": "x", "score": 0.5, "n": 3, "ok": True, "nothing": None},
        )

    def test_a_file_cannot_set_the_server_managed_columns(self):
        header = "language,text,id,content_hash,simhash,source_key,source_json,answers_json,withdrawn_at,metadata_json,draft_data_json,parent_data,external_id\n"
        row = 'English,hello there friend,99999,forged,1,forgedkey,"{""kind"": ""hf""}","{""p1"": 1}",2020-01-01,"{""m"": 1}","{""d"": 1}",1,ext-1\n'
        upload(self.ds, header + row, filename="f.csv")
        record = self.records()[0]
        self.assertNotEqual(record.pk, 99999)
        self.assertEqual(record.content_hash, dr.content_hash(record.fields_json))
        self.assertNotEqual(record.content_hash, "forged")
        self.assertIsNone(record.source_key)
        self.assertIsNone(record.answers_json)
        self.assertIsNone(record.withdrawn_at)
        self.assertIsNone(record.metadata_json)
        self.assertIsNone(record.draft_data_json)
        self.assertIsNone(record.parent_data)
        self.assertEqual(record.source_json["kind"], "upload")
        self.assertEqual(
            record.external_id, "ext-1"
        )  # the one model column besides language
        for name in (
            "id",
            "content_hash",
            "simhash",
            "source_key",
            "source_json",
            "answers_json",
            "withdrawn_at",
            "metadata_json",
            "draft_data_json",
            "parent_data",
        ):
            self.assertIn(
                name, record.fields_json
            )  # they are plain columns of the file
        self.assertEqual(record.fields_json["content_hash"], "forged")

    def test_columns_that_slug_to_the_same_key_are_kept_apart(self):
        upload(self.ds, "language,text,Lang Score,lang-score\nEnglish,x,1,2\n")
        record = self.records()[0]
        self.assertEqual(record.fields_json["lang_score"], "1")
        self.assertEqual(record.fields_json["lang_score_2"], "2")

    def test_a_missing_language_column_is_reported(self):
        error = upload_failure(self.ds, "text\nhello\n")
        self.assertIn("language", str(error))
        self.assertEqual(DocumentRecord.objects.count(), 0)

    def test_a_bad_language_value_names_the_row(self):
        error = upload_failure(self.ds, "language,text\nEnglish,ok\nKlingon,bad\n")
        self.assertEqual([e["row"] for e in error.errors], [2])
        self.assertEqual(error.errors[0]["column"], "language")
        self.assertEqual(DocumentRecord.objects.count(), 0)  # all or nothing

    def test_a_row_with_too_many_columns_is_reported_not_saved(self):
        header = ",".join(["language"] + ["c%d" % i for i in range(65)])
        row = ",".join(["English"] + ["v"] * 65)
        error = upload_failure(self.ds, header + "\n" + row + "\n")
        self.assertEqual(error.errors[0]["row"], 1)
        self.assertIn("64", error.errors[0]["message"])
        self.assertEqual(DocumentRecord.objects.count(), 0)
        header = ",".join(["language"] + ["c%d" % i for i in range(64)])
        upload(
            self.ds, header + "\n" + ",".join(["English"] + ["v"] * 64) + "\n"
        )  # 64 is the limit, allowed
        self.assertEqual(DocumentRecord.objects.count(), 1)

    def test_a_row_that_is_too_big_is_reported_not_saved(self):
        cells = ",".join(['"%s"' % ("a" * 100000)] * 6)
        error = upload_failure(
            self.ds, "language,c1,c2,c3,c4,c5,c6\nEnglish,%s\n" % cells
        )
        self.assertEqual(error.errors[0]["row"], 1)
        self.assertEqual(DocumentRecord.objects.count(), 0)

    def test_the_upload_log_and_the_duplicate_guard_work_for_records(self):
        from dataset.models import DatasetUploadLog

        sha = hashlib.sha256(self.CSV.encode()).hexdigest()
        upload(self.ds, self.CSV, file_sha256=sha, filename="web.csv")
        self.assertEqual(
            DatasetUploadLog.objects.filter(instance=self.ds).get().rows_imported, 2
        )
        error = upload_failure(self.ds, self.CSV, file_sha256=sha, filename="web.csv")
        self.assertIn("already uploaded", str(error))
        self.assertEqual(len(self.records()), 2)

    def test_other_dataset_types_are_not_changed_by_the_nul_rule(self):
        other = DatasetInstance.objects.create(
            instance_name="s", organisation_id=self.org, dataset_type="SentenceText"
        )
        error = upload_failure(other, "language,text\nEnglish,a\x00b\n")
        self.assertEqual(
            error.errors[0]["row"], 0
        )  # still "the file could not be read"
        self.assertEqual(SentenceText.objects.count(), 0)

    # -- the route ----------------------------------------------------------------------------------------
    def post_file(self, user, ds=None, content=None):
        ds = ds or self.ds
        body = {
            "dataset": SimpleUploadedFile(
                "web.csv", (content or self.CSV).encode(), content_type="text/csv"
            )
        }

        def inline(**kwargs):
            try:
                upload_data_to_data_instance(**kwargs)
            except DatasetUploadError:
                pass

        with mock.patch(
            "dataset.views.upload_data_to_data_instance.delay", side_effect=inline
        ) as delay:
            response = self.client_for(user).post(
                "/data/instances/%d/upload/" % ds.pk, body, format="multipart"
            )
        return response, delay

    def test_upload_route_accepts_document_record_for_owner_only(self):
        response, _ = self.post_file(self.owner)
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(len(self.records()), 2)
        before = DocumentRecord.objects.count()
        for denied, status in (
            (self.manager, 403),
            (self.annotator, 403),
            (self.admin_a, 403),
            (self.other_owner, 404),
        ):
            response, delay = self.post_file(
                denied, content="language,text\nEnglish,zzz\n"
            )
            self.assertEqual(response.status_code, status, denied.email)
            delay.assert_not_called()
        self.assertEqual(DocumentRecord.objects.count(), before)

    # -- the download ---------------------------------------------------------------------------------------
    def test_download_csv_includes_fields_and_escapes_formulas(self):
        self.make(
            language="Bengali",
            external_id='=HYPERLINK("http://evil.invalid","x")',
            fields_json={"text": BENGALI, "cmd": "=1+1"},
        )
        response = self.client_for(self.owner).get(
            "/data/instances/%d/download/?export_type=csv" % self.ds.pk
        )
        self.assertEqual(response.status_code, 200)
        body = b"".join(c for c in response.streaming_content if c).decode("utf-8")
        self.assertIn(BENGALI, body)  # not written as \u escapes
        # the existing CSV generator ends every download with a stray "None" line (not part of this card)
        rows = [r for r in csv.DictReader(io.StringIO(body)) if r["id"] is not None]
        self.assertEqual(len(rows), 1, body)
        row = rows[0]
        for column in ("language", "fields_json", "external_id", "source_json"):
            self.assertIn(column, row)
        self.assertEqual(
            json.loads(row["fields_json"]), {"text": BENGALI, "cmd": "=1+1"}
        )
        self.assertTrue(row["external_id"].startswith("'=HYPERLINK"))
        self.assertEqual(row["language"], "Bengali")

    def test_download_is_owner_only(self):
        self.make()
        url = "/data/instances/%d/download/?export_type=csv" % self.ds.pk
        for denied in (self.manager, self.annotator):
            self.assertEqual(self.client_for(denied).get(url).status_code, 403)
        self.assertEqual(self.client_for(self.other_owner).get(url).status_code, 404)


class ProjectSchemaVersionTests(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.schema = parse_schema(SPEC_EXAMPLE)
        self.canonical = canonical_dict(self.schema)

    def version(self, number=1, project=None, **extra):
        values = dict(
            project=project or self.project_a,
            version=number,
            schema_json=self.canonical,
            schema_sha256=schema_sha256(self.schema),
            label_config="<View></View>",
            created_by=self.owner,
        )
        values.update(extra)
        return ProjectSchemaVersion.objects.create(**values)

    def test_a_version_round_trips(self):
        created = self.version(preset_id="web_text_keep_drop", changes_json=None)
        loaded = ProjectSchemaVersion.objects.get(pk=created.pk)
        self.assertEqual(loaded.project, self.project_a)
        self.assertEqual(loaded.version, 1)
        self.assertEqual(loaded.schema_json, self.canonical)
        self.assertEqual(loaded.schema_sha256, schema_sha256(self.schema))
        self.assertEqual(loaded.label_config, "<View></View>")
        self.assertEqual(loaded.preset_id, "web_text_keep_drop")
        self.assertIsNone(loaded.changes_json)
        self.assertEqual(loaded.created_by, self.owner)
        self.assertIsNotNone(loaded.created_at)
        self.assertEqual(loaded.parsed(), self.schema)

    def test_project_schema_version_is_immutable(self):
        created = self.version()
        created.label_config = "<View><Header value='x'/></View>"
        with self.assertRaises(ValueError):
            created.save()
        with self.assertRaises(ValueError):
            created.save(update_fields=["label_config"])
        with self.assertRaises(ValueError):
            ProjectSchemaVersion.objects.filter(pk=created.pk).update(label_config="x")
        with self.assertRaises(ValueError), transaction.atomic():
            ProjectSchemaVersion.objects.bulk_update([created], ["label_config"])
        with self.assertRaises(ValueError):
            created.delete()
        with self.assertRaises(ValueError):
            ProjectSchemaVersion.objects.filter(pk=created.pk).delete()
        self.assertEqual(
            ProjectSchemaVersion.objects.get(pk=created.pk).label_config,
            "<View></View>",
        )

    def test_version_is_unique_per_project(self):
        self.version(1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.version(1)
        self.version(
            1, project=self.project_b
        )  # another project may have its own version 1
        self.version(2)

    def test_version_numbers_start_at_one(self):
        with self.assertRaises(ValidationError):  # the clear message of save()
            self.version(0)
        # and the database itself refuses it, for a writer that goes around the model (raw SQL)
        with self.assertRaises(IntegrityError), transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO projects_projectschemaversion "
                    "(version, schema_json, schema_sha256, label_config, preset_id, created_at, project_id) "
                    "VALUES (0, %s, %s, %s, %s, now(), %s)",
                    [
                        json.dumps(self.canonical),
                        schema_sha256(self.schema),
                        "",
                        "",
                        self.project_a.pk,
                    ],
                )

    def test_bulk_create_is_refused_because_it_skips_the_checks_of_save(self):
        garbage = ProjectSchemaVersion(
            project=self.project_a,
            version=1,
            schema_json={"garbage": 1},
            schema_sha256="0" * 64,
            label_config="",
        )
        with self.assertRaises(ValueError), transaction.atomic():
            ProjectSchemaVersion.objects.bulk_create([garbage])
        self.assertEqual(ProjectSchemaVersion.objects.count(), 0)

    def test_the_active_version_is_the_highest(self):
        self.version(1)
        two = self.version(2)
        self.version(1, project=self.project_b)
        self.assertEqual(ProjectSchemaVersion.latest_for(self.project_a), two)
        self.assertEqual(
            list(self.project_a.schema_versions.values_list("version", flat=True)),
            [1, 2],
        )
        self.assertEqual(ProjectSchemaVersion.latest_for(self.project_b).version, 1)
        empty = Project.objects.create(title="No versions", organization_id=self.org)
        self.assertIsNone(ProjectSchemaVersion.latest_for(empty))

    def test_a_schema_that_the_validator_refuses_is_not_stored(self):
        broken = json.loads(json.dumps(self.canonical))
        broken["questions"][0]["options"][0]["code"] = "True Code!"
        with self.assertRaises(ValidationError):
            self.version(schema_json=broken)
        unknown = json.loads(json.dumps(self.canonical))
        unknown["style"] = "<script>"
        with self.assertRaises(ValidationError):
            self.version(schema_json=unknown)
        self.assertEqual(ProjectSchemaVersion.objects.count(), 0)

    def test_the_stored_form_must_be_the_canonical_form(self):
        loose = json.loads(json.dumps(SPEC_EXAMPLE))  # defaults missing
        with self.assertRaises(ValidationError):
            self.version(schema_json=loose)

    def test_the_hash_must_match_the_schema(self):
        with self.assertRaises(ValidationError):
            self.version(schema_sha256="0" * 64)
        with self.assertRaises(ValidationError):
            self.version(schema_sha256="")
        with self.assertRaises(ValidationError):
            self.version(schema_sha256=schema_sha256(self.schema).upper())

    def test_retired_and_deprecated_marks_are_accepted_when_the_server_stores_them(
        self,
    ):
        marked = json.loads(json.dumps(self.canonical))
        marked["questions"][3]["retired"] = True
        marked["questions"][1]["options"][9]["deprecated"] = True
        parsed = parse_schema(marked, server_managed=True)
        self.version(
            schema_json=canonical_dict(parsed), schema_sha256=schema_sha256(parsed)
        )
        loaded = ProjectSchemaVersion.latest_for(self.project_a).parsed()
        self.assertTrue(loaded.questions[3].retired)
        self.assertTrue(loaded.questions[1].options[9].deprecated)

    def test_from_schema_refuses_the_servers_own_marks_unless_told(self):
        from projects.annotation_schema.errors import SchemaError

        marked = json.loads(json.dumps(self.canonical))
        marked["questions"][3]["retired"] = True
        with self.assertRaises(SchemaError):
            ProjectSchemaVersion.from_schema(self.project_a, 2, marked, "<View></View>")
        built = ProjectSchemaVersion.from_schema(
            self.project_a, 2, marked, "<View></View>", server_managed=True
        )
        self.assertTrue(built.parsed().questions[3].retired)

    def test_from_schema_sets_the_canonical_form_and_the_hash(self):
        built = ProjectSchemaVersion.from_schema(
            self.project_a,
            1,
            SPEC_EXAMPLE,
            "<View></View>",
            created_by=self.owner,
            preset_id="p",
        )
        self.assertIsNone(built.pk)
        self.assertEqual(built.schema_json, self.canonical)
        self.assertEqual(built.schema_sha256, schema_sha256(self.schema))
        built.save()
        self.assertEqual(ProjectSchemaVersion.objects.count(), 1)

    def test_the_project_can_be_deleted_with_its_versions(self):
        self.version(1)
        self.version(2)
        self.project_a.delete()
        self.assertEqual(ProjectSchemaVersion.objects.count(), 0)

    def test_the_project_row_has_no_new_column(self):
        names = {f.name for f in Project._meta.get_fields()}
        self.assertNotIn("schema_json", names)
        self.assertNotIn("schema_version", names)


class AdminTests(RecordTestCase):
    def setUp(self):
        super().setUp()
        self.record = self.make()
        self.client = Client()

    def login(self, user):
        self.client.force_login(user)

    def test_a_superuser_can_look_at_both_tables_and_change_neither(self):
        self.login(self.superuser)
        self.assertEqual(
            self.client.get("/admin/dataset/documentrecord/").status_code, 200
        )
        self.assertEqual(
            self.client.get("/admin/projects/projectschemaversion/").status_code, 200
        )
        self.assertEqual(
            self.client.get("/admin/dataset/documentrecord/add/").status_code, 403
        )
        self.assertEqual(
            self.client.get("/admin/projects/projectschemaversion/add/").status_code,
            403,
        )
        change = self.client.post(
            "/admin/dataset/documentrecord/%d/change/" % self.record.pk,
            {"language": "English"},
        )
        self.assertEqual(change.status_code, 403)
        self.record.refresh_from_db()
        self.assertEqual(self.record.language, "Kokborok")

    def test_admin_delete_page_of_a_dataset_with_records_works(self):
        """The delete page of a dataset lists its records; a read-only record admin used to block it."""
        self.login(self.superuser)
        url = "/admin/dataset/datasetinstance/%d/delete/" % self.ds.pk
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'name="post"')
        self.assertNotContains(page, "have permission to delete")
        done = self.client.post(url, {"post": "yes"})
        self.assertEqual(done.status_code, 302)
        self.assertFalse(DatasetInstance.objects.filter(pk=self.ds.pk).exists())
        self.assertEqual(DocumentRecord.objects.count(), 0)

    def test_a_superuser_can_delete_a_record_from_the_admin_but_not_change_or_add_one(
        self,
    ):
        self.login(self.superuser)
        url = "/admin/dataset/documentrecord/%d/delete/" % self.record.pk
        self.assertEqual(self.client.post(url, {"post": "yes"}).status_code, 302)
        self.assertEqual(DocumentRecord.objects.count(), 0)
        self.assertEqual(
            self.client.get("/admin/dataset/documentrecord/add/").status_code, 403
        )

    def test_other_users_cannot_delete_records_in_the_admin(self):
        for user in (self.owner, self.manager):
            self.login(user)
            url = "/admin/dataset/documentrecord/%d/delete/" % self.record.pk
            self.assertIn(
                self.client.post(url, {"post": "yes"}).status_code, (302, 403)
            )
            self.assertEqual(DocumentRecord.objects.count(), 1, user.email)

    def test_a_staff_user_who_is_not_a_superuser_cannot_delete_records(self):
        staff = self.make_user("staff@a.test", User.ORGANIZATION_OWNER, is_staff=True)
        self.login(staff)
        url = "/admin/dataset/documentrecord/%d/delete/" % self.record.pk
        self.assertEqual(self.client.post(url, {"post": "yes"}).status_code, 403)
        self.assertEqual(DocumentRecord.objects.count(), 1)

    def test_admin_delete_page_of_a_project_with_versions_works_and_takes_them_along(
        self,
    ):
        schema = parse_schema(SPEC_EXAMPLE)
        project = Project.objects.create(
            title="With versions", organization_id=self.org
        )
        ProjectSchemaVersion.objects.create(
            project=project,
            version=1,
            schema_json=canonical_dict(schema),
            schema_sha256=schema_sha256(schema),
            label_config="<View/>",
        )
        self.login(self.superuser)
        url = "/admin/projects/project/%d/delete/" % project.pk
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'name="post"')
        self.assertNotContains(page, "have permission to delete")
        self.assertEqual(self.client.post(url, {"post": "yes"}).status_code, 302)
        self.assertFalse(Project.objects.filter(pk=project.pk).exists())
        self.assertEqual(ProjectSchemaVersion.objects.count(), 0)

    def test_a_schema_version_cannot_be_deleted_on_its_own_in_the_admin(self):
        schema = parse_schema(SPEC_EXAMPLE)
        project = Project.objects.create(title="Own", organization_id=self.org)
        version = ProjectSchemaVersion.objects.create(
            project=project,
            version=1,
            schema_json=canonical_dict(schema),
            schema_sha256=schema_sha256(schema),
            label_config="<View/>",
        )
        self.login(self.superuser)
        own = "/admin/projects/projectschemaversion/%d/delete/" % version.pk
        self.assertEqual(self.client.post(own, {"post": "yes"}).status_code, 403)
        self.assertEqual(self.client.get(own).status_code, 403)
        action = self.client.post(
            "/admin/projects/projectschemaversion/",
            {
                "action": "delete_selected",
                "_selected_action": [version.pk],
                "post": "yes",
            },
        )
        self.assertIn(action.status_code, (200, 302, 403))
        self.assertEqual(ProjectSchemaVersion.objects.count(), 1)

    def test_the_list_can_be_filtered_by_dataset_and_by_project(self):
        from django.contrib import admin

        from dataset.models import DocumentRecord as Model
        from projects.models import ProjectSchemaVersion as Version

        self.assertIn("instance_id", admin.site._registry[Model].list_filter)
        self.assertIn("project", admin.site._registry[Version].list_filter)

    def test_other_users_cannot_open_the_admin(self):
        for user in (self.owner, self.manager, self.annotator):
            self.login(user)
            response = self.client.get("/admin/dataset/documentrecord/")
            self.assertIn(response.status_code, (302, 403), user.email)


class CopyJobTests(RecordTestCase):
    def setUp(self):
        super().setUp()
        self.source = DatasetInstance.objects.create(
            instance_name="pairs",
            organisation_id=self.org,
            dataset_type="TranslationPair",
        )
        self.source.users.add(self.owner, self.manager, self.annotator)
        self.pairs = [
            TranslationPair.objects.create(
                instance_id=self.source,
                input_language="English",
                output_language="Bengali",
                input_text="hello %d" % i,
                output_text=BENGALI,
                machine_translation="mt %d" % i,
                metadata_json={"kept": "on the old row"},
            )
            for i in range(3)
        ]
        self.target = DatasetInstance.objects.create(
            instance_name="copy",
            organisation_id=self.org,
            dataset_type="DocumentRecord",
            parent_instance_id=self.source.pk,
        )

    def run_job(self, **kwargs):
        from dataset.tasks import copy_instance_to_document_records

        return copy_instance_to_document_records(
            pk=str(kwargs.pop("target", self.target).pk),
            source_pk=kwargs.pop("source", self.source).pk,
        )

    def records(self):
        return list(
            DocumentRecord.objects.filter(instance_id=self.target).order_by("pk")
        )

    def test_copy_job_copies_translation_pairs(self):
        result = self.run_job()
        self.assertIn("3", result)
        records = self.records()
        self.assertEqual(len(records), 3)
        first = records[0]
        self.assertEqual(
            first.language, "English"
        )  # the input language, TranslationPair has no `language`
        self.assertEqual(first.fields_json["input_text"], "hello 0")
        self.assertEqual(first.fields_json["output_text"], BENGALI)
        self.assertEqual(first.fields_json["machine_translation"], "mt 0")
        self.assertEqual(first.fields_json["input_language"], "English")
        self.assertEqual(first.fields_json["output_language"], "Bengali")
        self.assertEqual(
            first.source_json,
            {
                "kind": "copy",
                "from_instance": self.source.pk,
                "from_item": self.pairs[0].pk,
            },
        )
        self.assertEqual(first.instance_id.organisation_id, self.org)
        self.assertEqual(first.content_hash, dr.content_hash(first.fields_json))
        self.assertEqual(
            [r.source_json["from_item"] for r in records], [p.pk for p in self.pairs]
        )

    def test_the_old_dataset_is_left_alone_and_old_bookkeeping_is_not_copied(self):
        self.run_job()
        self.assertEqual(
            TranslationPair.objects.filter(instance_id=self.source).count(), 3
        )
        first = self.records()[0]
        self.assertNotIn("metadata_json", first.fields_json)
        self.assertNotIn("draft_data_json", first.fields_json)
        self.assertNotIn("id", first.fields_json)
        self.assertNotIn("instance_id", first.fields_json)
        self.assertNotIn("parent_data", first.fields_json)

    def test_a_language_column_moves_to_the_record_language(self):
        source = DatasetInstance.objects.create(
            instance_name="sentences",
            organisation_id=self.org,
            dataset_type="SentenceText",
        )
        SentenceText.objects.create(
            instance_id=source, language="Kokborok", text="a sentence", context="ctx"
        )
        self.run_job(source=source)
        record = self.records()[0]
        self.assertEqual(record.language, "Kokborok")
        self.assertEqual(record.fields_json["text"], "a sentence")
        self.assertEqual(record.fields_json["context"], "ctx")
        self.assertNotIn("language", record.fields_json)

    def test_json_columns_become_text_and_nulls_stay_null(self):
        source = DatasetInstance.objects.create(
            instance_name="blocks", organisation_id=self.org, dataset_type="BlockText"
        )
        from dataset.models import BlockText

        BlockText.objects.create(
            instance_id=source,
            language="English",
            text="t",
            splitted_text="s",
            splitted_text_prediction={"a": [1, 2]},
        )
        self.run_job(source=source)
        record = self.records()[0]
        self.assertEqual(record.fields_json["splitted_text_prediction"], '{"a":[1,2]}')
        self.assertEqual(
            record.source_json["cleaned"], {"splitted_text_prediction": ["json"]}
        )

    def test_running_the_job_twice_does_not_duplicate_records(self):
        self.run_job()
        self.run_job()
        self.assertEqual(len(self.records()), 3)

    def test_a_record_that_cannot_be_stored_is_skipped_and_reported(self):
        # 3 x 99,999 ASCII characters is about 300 KB: stored; the same in Bengali is about 900 KB: skipped
        TranslationPair.objects.create(
            instance_id=self.source,
            input_language="English",
            output_language="Bengali",
            input_text="a" * 99999,
            output_text="b" * 99999,
            machine_translation="c" * 99999,
            metadata_json=None,
        )
        TranslationPair.objects.create(
            instance_id=self.source,
            input_language="English",
            output_language="Bengali",
            input_text="\u0995" * 99999,
            output_text="\u0995" * 99999,
            machine_translation="\u0995" * 99999,
            metadata_json=None,
        )
        result = self.run_job()
        self.assertEqual(len(self.records()), 4)
        self.assertIn("Skipped 1", result)

    def test_the_job_refuses_wrong_datasets(self):
        other_org_ds = DatasetInstance.objects.create(
            instance_name="theirs",
            organisation_id=self.other_org,
            dataset_type="SentenceText",
        )
        with self.assertRaises(ValueError):
            self.run_job(source=other_org_ds)  # another organisation
        with self.assertRaises(ValueError):
            self.run_job(source=self.target)  # a DocumentRecord dataset
        with self.assertRaises(ValueError):
            self.run_job(
                target=self.source
            )  # the target is not a DocumentRecord dataset

    def test_the_task_name_is_allowed_and_found_by_the_history_route(self):
        from django_celery_results.models import TaskResult

        self.assertIn(
            "dataset.tasks.copy_instance_to_document_records", ALLOWED_CELERY_TASKS
        )
        TaskResult.objects.create(
            task_id="copy-1",
            task_name="dataset.tasks.copy_instance_to_document_records",
            task_kwargs=str({"pk": str(self.target.pk), "source_pk": self.source.pk}),
            status="SUCCESS",
            result=json.dumps("Copied 3 of 3 items."),
        )
        response = self.client_for(self.owner).get(
            "/data/instances/%d/get_async_task_results/?task_name=dataset.tasks.copy_instance_to_document_records"
            % self.target.pk
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(len(response.json()), 1)

    # -- the route --------------------------------------------------------------------------------------------
    def post(self, user, ds=None, body=None, run=False):
        ds = ds or self.source
        body = {"instance_name": "Copy for custom questions"} if body is None else body
        with mock.patch(
            "dataset.views.copy_instance_to_document_records.delay"
        ) as delay:
            if run:
                from dataset.tasks import copy_instance_to_document_records

                delay.side_effect = lambda **kw: copy_instance_to_document_records(**kw)
            response = self.client_for(user).post(
                "/data/instances/%d/copy_to_document_records/" % ds.pk,
                body,
                format="json",
            )
        return response, delay

    def test_copy_route_creates_the_target_and_queues_the_job(self):
        before = DatasetInstance.objects.count()
        response, delay = self.post(self.owner)
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(DatasetInstance.objects.count(), before + 1)
        created = DatasetInstance.objects.get(pk=response.json()["instance_id"])
        self.assertEqual(created.instance_name, "Copy for custom questions")
        self.assertEqual(created.dataset_type, "DocumentRecord")
        self.assertEqual(created.organisation_id, self.org)
        self.assertEqual(list(created.users.all()), [self.owner])
        self.assertEqual(created.parent_instance_id, self.source.pk)
        delay.assert_called_once_with(pk=str(created.pk), source_pk=self.source.pk)

    def test_copy_route_end_to_end(self):
        response, _ = self.post(self.owner, run=True)
        self.assertEqual(response.status_code, 201, response.content)
        created = DatasetInstance.objects.get(pk=response.json()["instance_id"])
        self.assertEqual(DocumentRecord.objects.filter(instance_id=created).count(), 3)

    def test_copy_route_permissions_and_scope(self):
        before = DatasetInstance.objects.count()
        for denied, status in (
            (self.manager, 403),  # on the source's user list, still not an owner
            (self.annotator, 403),
            (self.admin_a, 403),
            (
                self.other_owner,
                404,
            ),  # another organisation's owner: the source does not exist for them
            (self.manager_b, 404),
        ):
            response, delay = self.post(denied)
            self.assertEqual(response.status_code, status, denied.email)
            delay.assert_not_called()
        anonymous = self.client_for(None).post(
            "/data/instances/%d/copy_to_document_records/" % self.source.pk, {}
        )
        self.assertIn(anonymous.status_code, (401, 403))
        self.assertEqual(DatasetInstance.objects.count(), before)

    def test_a_superuser_of_another_organisation_is_not_added_to_the_users(self):
        theirs = DatasetInstance.objects.create(
            instance_name="B data",
            organisation_id=self.other_org,
            dataset_type="SentenceText",
        )
        SentenceText.objects.create(
            instance_id=theirs, language="English", text="b text"
        )
        response, _ = self.post(
            self.superuser, ds=theirs
        )  # the superuser belongs to organisation A
        self.assertEqual(response.status_code, 201, response.content)
        created = DatasetInstance.objects.get(pk=response.json()["instance_id"])
        self.assertEqual(created.organisation_id, self.other_org)
        self.assertEqual(list(created.users.all()), [])

    def test_copy_route_role_guard_matrix(self):
        """The role guard itself (``@is_organization_owner``): the sweeps test tenancy only, so removing the
        decorator is caught here. Everybody below can see the source dataset; only the roles in front may copy it.
        """
        self.source.users.add(self.reviewer, self.checker)
        for user, status in (
            (self.owner, 201),
            (self.superuser, 201),
            (self.manager, 403),  # role 4
            (self.annotator, 403),  # role 1
            (self.reviewer, 403),  # role 2
            (self.checker, 403),  # role 3
            (self.admin_a, 403),  # role 6
        ):
            response, delay = self.post(user)
            self.assertEqual(response.status_code, status, (user.email, user.role))
            self.assertEqual(delay.called, status == 201, user.email)

    def test_odd_id_forms_never_reach_the_copy(self):
        for form in ("%2B{id}", "%20{id}", "{id}.0", "0{id}x", "-{id}", "%EF%BC%95"):
            with mock.patch(
                "dataset.views.copy_instance_to_document_records.delay"
            ) as delay:
                response = self.client_for(self.owner).post(
                    "/data/instances/%s/copy_to_document_records/"
                    % form.format(id=self.source.pk),
                    {"instance_name": "x"},
                    format="json",
                )
            self.assertEqual(response.status_code, 404, form)
            delay.assert_not_called()

    def test_a_body_that_names_a_foreign_instance_creates_nothing(self):
        theirs = DatasetInstance.objects.create(
            instance_name="B data",
            organisation_id=self.other_org,
            dataset_type="SentenceText",
        )
        before = DatasetInstance.objects.count()
        body = {
            "instance_name": "x",
            "organisation_id": self.other_org.pk,
            "organization": self.other_org.pk,
            "instance_id": theirs.pk,
            "source": theirs.pk,
            "dataset_type": "SentenceText",
            "users": [self.other_owner.pk],
        }
        response, delay = self.post(self.owner, body=body)
        self.assertEqual(response.status_code, 201, response.content)
        created = DatasetInstance.objects.get(pk=response.json()["instance_id"])
        self.assertEqual(
            created.organisation_id, self.org
        )  # the source's, never the body's
        self.assertEqual(created.dataset_type, "DocumentRecord")
        self.assertEqual(list(created.users.all()), [self.owner])
        self.assertEqual(delay.call_args[1]["source_pk"], self.source.pk)
        self.assertEqual(DatasetInstance.objects.count(), before + 1)
        self.assertFalse(DocumentRecord.objects.filter(instance_id=theirs).exists())

    def test_copy_route_refuses_bad_names_and_bad_sources(self):
        empty = DatasetInstance.objects.create(
            instance_name="empty", organisation_id=self.org, dataset_type="SentenceText"
        )
        before = DatasetInstance.objects.count()
        for body in (
            {},
            {"instance_name": ""},
            {"instance_name": "   "},
            {"instance_name": 5},
            {"instance_name": ["a"]},
            {"instance_name": "a\x00b"},
            {"instance_name": "x" * 201},
        ):
            response, delay = self.post(self.owner, body=body)
            self.assertEqual(response.status_code, 400, body)
            delay.assert_not_called()
        response, delay = self.post(self.owner, ds=empty)
        self.assertEqual(response.status_code, 400)
        DocumentRecord.objects.create(
            instance_id=self.target, language="English", fields_json={"text": "x"}
        )
        response, delay = self.post(
            self.owner, ds=self.target
        )  # already a DocumentRecord dataset, and not empty: only the type is wrong
        self.assertEqual(response.status_code, 400)
        delay.assert_not_called()
        self.assertEqual(DatasetInstance.objects.count(), before)

    def test_the_copy_route_is_listed_in_the_url_table(self):
        from django.urls import reverse

        self.assertEqual(
            reverse("datasetinstance-copy-to-document-records", args=[5]),
            "/data/instances/5/copy_to_document_records/",
        )


class SerializerUseTests(TenantTestCase):
    """``DocumentRecordSerializer`` shows every column, including ``answers_json`` and the hashes: it is for the
    dataset owner's items table only and must never feed annotator-facing task data (P1-4a, P3).
    """

    ROOT = pathlib.Path(__file__).resolve().parents[2]

    def sources(self):
        for path in sorted(self.ROOT.rglob("*.py")):
            relative = path.relative_to(self.ROOT).as_posix()
            if "/tests/" in "/" + relative or "/migrations/" in relative:
                continue
            yield relative, path.read_text(encoding="utf-8", errors="replace")

    def test_the_serializer_is_named_only_where_it_is_defined(self):
        users = [r for r, text in self.sources() if "DocumentRecordSerializer" in text]
        self.assertEqual(users, ["dataset/serializers.py"])

    def test_the_serializer_map_is_used_only_by_the_owner_only_items_route(self):
        users = [r for r, text in self.sources() if "SERIALIZER_MAP" in text]
        self.assertEqual(sorted(users), ["dataset/serializers.py", "dataset/views.py"])
        tree = ast.parse((self.ROOT / "dataset/views.py").read_text(encoding="utf-8"))
        owners = []
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and any(
                isinstance(n, ast.Name) and n.id == "SERIALIZER_MAP"
                for n in ast.walk(node)
            ):
                owners.append(
                    (
                        node.name,
                        [
                            ast.dump(d)
                            for d in node.decorator_list
                            if "is_organization_owner" in ast.dump(d)
                        ],
                    )
                )
        self.assertEqual([name for name, _ in owners], ["get_data_items"])
        self.assertTrue(owners[0][1], "get_data_items lost its @is_organization_owner")
