"""P4-1b: hub-io's messages that load rows into a dataset, end jobs, and keep jobs and job folders from piling up.

The handlers are called directly; ``hub.broker.send`` is patched and no token exists anywhere. The job folders are a
temporary directory standing in for the volume shared with hub-io, which Django treats as possibly taken over
(hubio/README.md): whatever lies in it must not be followed, block or fill the memory.

A chunk line is ``{"row_index": n, "cells": {source column: value}}`` (hub-contract.json, ``chunk_row``), chunks are
numbered from 0.
"""

import datetime
import json
import os
import shutil
import subprocess
import tempfile
import tracemalloc
import uuid
from pathlib import Path
from unittest import mock

import redis
from celery.schedules import crontab
from django.conf import settings
from django.test import override_settings
from django.utils import timezone

from dataset.models import DatasetInstance, DocumentRecord
from hub import contract, ingest, jobfiles, limits, worker
from hub import tasks as answers
from hub import import_tasks as tasks
from hub.models import HubImportJob

from .test_pipeline_hub_import import REPO, SHA, HubCase, mapping


def counts(rows, fetched=None, filtered_out=0):
    return {
        "rows": rows,
        "fetched": rows if fetched is None else fetched,
        "filtered_out": filtered_out,
    }


def summary(chunks, requested=100, found=100):
    return {"requested": requested, "found": found, "chunks": chunks}


def row(index, text, **cells):
    cells.setdefault("url", "https://example.org/%d" % index)
    cells.setdefault("id", "doc-%d" % index)
    cells["text"] = text
    return {"row_index": index, "cells": cells}


def words(seed, count=60):
    """A text of its own: no near duplicate of the text of another seed."""
    return " ".join("w%d-%d" % (seed, number * 7919 % 997) for number in range(count))


class JobCase(HubCase):
    def setUp(self):
        super().setUp()
        self.jobs_root = Path(tempfile.mkdtemp(prefix="hubjobs-"))
        self.addCleanup(shutil.rmtree, str(self.jobs_root), True)
        setting = override_settings(HUB_JOBS_DIR=str(self.jobs_root))
        setting.enable()
        self.addCleanup(setting.disable)

    def import_job(self, state="queued", ds=None, options=None, **extra):
        values = dict(
            revision_sha=SHA,
            config="trp_Latn",
            split="train",
            source_license="odc-by",
            mapping_json=mapping(),
            options_json=dict(
                {
                    "row_cap": 100,
                    "mode": "head",
                    "seed": 7,
                    "block_size": 100,
                    "filters": [],
                    "dedupe": {"exact": True, "near": False, "near_distance": 3},
                    "license_acknowledged": True,
                },
                **(options or {})
            ),
        )
        values.update(extra)
        return self.make_job(state=state, ds=ds, **values)

    def delete_dataset(self, ds):
        response = self.client_for(self.owner).delete("/data/instances/%d/" % ds.pk)
        self.assertEqual(response.status_code, 204, response.content)

    def folder(self, job):
        return self.jobs_root / job.job_key

    def write_chunk(self, job, number, rows):
        self.folder(job).mkdir(exist_ok=True)
        path = self.folder(job) / ("chunk-%d.jsonl" % number)
        with path.open("wb") as handle:
            for each in rows:
                line = each if isinstance(each, bytes) else json.dumps(each).encode()
                handle.write(line + b"\n")
        return path

    def ingest(self, job, number, rows, **counted):
        self.write_chunk(job, number, rows)
        tasks.ingest_chunk(job.pk, number, counts(len(rows), **counted))
        job.refresh_from_db()
        return job

    def records(self, ds=None):
        return DocumentRecord.objects.filter(instance_id=ds or self.ds).order_by("pk")

    def texts(self, ds=None):
        return [record.fields_json["text"] for record in self.records(ds)]

    def age(self, job, minutes):
        """Make the job look as if nothing has happened to it for this long."""
        then = timezone.now() - datetime.timedelta(minutes=minutes)
        changes = {"created_at": then}
        if job.heartbeat_at is not None:
            changes["heartbeat_at"] = then
        progress = dict(HubImportJob.objects.get(pk=job.pk).progress_json)
        if "requeued_at" in progress:
            progress["requeued_at"] = then.isoformat()
            changes["progress_json"] = progress
        HubImportJob.objects.filter(pk=job.pk).update(**changes)
        job.refresh_from_db()
        return job

    def assert_ended(self, job, state):
        job.refresh_from_db()
        self.assertEqual(job.state, state, job.error_message)
        self.assertIsNotNone(job.finished_at)

    def assert_flag(self, job, is_set=True):
        self.assertEqual(bool(self.redis.exists("hubjob:%s:cancel" % job.job_key)), is_set)


class IngestTests(JobCase):
    def test_rows_are_saved_by_the_mapping(self):
        job = self.import_job()
        self.ingest(job, 0, [row(5, "Kaham phano", extra="not mapped")])
        record = self.records().get()
        self.assertEqual(
            record.fields_json,
            {"text": "Kaham phano", "source_url": "https://example.org/5", "doc_id": "doc-5"},
        )
        self.assertEqual(record.language, "Kokborok")
        self.assertEqual(record.external_id, "doc-5")
        self.assertIsNotNone(record.simhash)
        self.assertEqual(job.state, "running")
        self.assertIsNotNone(job.heartbeat_at)
        self.assertEqual(job.rows_accepted, 1)

    def test_the_external_id_column_need_not_be_a_mapped_column(self):
        columns = {"text": "text"}
        job = self.import_job(mapping_json=mapping(columns=columns))
        self.ingest(job, 0, [row(0, "one")])
        record = self.records().get()
        self.assertEqual(record.fields_json, {"text": "one"})
        self.assertEqual(record.external_id, "doc-0")

    def test_provenance_stored_per_row(self):
        job = self.import_job()
        self.ingest(job, 0, [row(41, "one")])
        record = self.records().get()
        self.assertEqual(
            record.source_json,
            {
                "kind": "hf",
                "repo_id": REPO,
                "revision_sha": SHA,
                "config": "trp_Latn",
                "split": "train",
                "row_index": 41,
                "license": "odc-by",
                "job_id": job.pk,
            },
        )
        self.assertRegex(record.source_key, r"^[0-9a-f]{64}$")

    def test_ingest_chunk_is_idempotent(self):
        job = self.import_job()
        rows = [row(0, words(1)), row(1, words(2))]
        self.ingest(job, 0, rows, fetched=3, filtered_out=1)
        before = job.progress_json
        self.assertFalse((self.folder(job) / "chunk-0.jsonl").exists())
        # the message again, without its file
        tasks.ingest_chunk(job.pk, 0, counts(2, fetched=3, filtered_out=1))
        # and again after a restarted hub-io wrote the same chunk again
        self.ingest(job, 0, rows, fetched=3, filtered_out=1)
        self.assertEqual(self.records().count(), 2)
        self.assertEqual(job.progress_json, before)
        self.assertEqual(job.rows_accepted, 2)
        self.assertEqual(
            (before["fetched"], before["filtered"], before["accepted"], before["chunks_done"]),
            (3, 1, 2, 1),
        )

    def test_a_row_imported_before_is_not_saved_again(self):
        first = self.import_job(state="running")
        self.ingest(first, 0, [row(0, words(1))])
        HubImportJob.objects.filter(pk=first.pk).update(state="done", finished_at=timezone.now())
        second = self.import_job(options={"dedupe": {"exact": False, "near": False, "near_distance": 3}})
        self.ingest(second, 0, [row(0, words(1)), row(1, words(2))])
        self.assertEqual(self.records().count(), 2)
        # not a duplicate of content: the same row of the same source, counted as such
        self.assertEqual(second.progress_json["duplicates_exact"], 0)
        self.assertEqual(second.progress_json["already_imported"], 1)
        self.assertEqual(second.rows_accepted, 1)

    def test_exact_and_near_duplicates_skipped_and_counted(self):
        long = words(1, 200)
        DocumentRecord.objects.create(
            instance_id=self.ds, language="Kokborok", fields_json={"text": long}
        )
        other = words(2, 200)
        job = self.import_job(options={"dedupe": {"exact": True, "near": True, "near_distance": 3}})
        self.ingest(
            job,
            0,
            [
                row(0, "  " + long.replace(" ", "\n")),  # exact, against the dataset
                row(1, long + " x"),  # near, against the dataset
                row(2, other),
                row(3, other),  # exact, within the chunk
                row(4, other + " y"),  # near, within the chunk
                row(5, words(3, 200)),
            ],
        )
        self.ingest(job, 1, [row(6, other), row(7, words(3, 200) + " z")])  # within the job
        self.assertEqual(self.texts(), [long, other, words(3, 200)])
        self.assertEqual(job.progress_json["duplicates_exact"], 3)
        self.assertEqual(job.progress_json["duplicates_near"], 3)
        self.assertEqual(job.progress_json["accepted"], 2)

    def test_near_duplicates_up_to_the_largest_distance_are_found(self):
        """Four bands only guarantee a match up to 3 differing bits; the options allow 6."""
        DocumentRecord.objects.create(instance_id=self.ds, language="Kokborok", fields_json={"text": "old"})
        DocumentRecord.objects.filter(instance_id=self.ds).update(simhash=0)
        # one differing bit in each of the four 16-bit bands, then two more
        six_bits = sum(1 << bit for bit in (0, 9, 18, 33, 50, 63)) - (1 << 64)
        seven_bits = six_bits + (1 << 40)
        for distance, value, kept in ((6, six_bits, 1), (6, seven_bits, 2), (5, six_bits, 2), (4, 0b1111, 1)):
            with self.subTest(distance=distance, value=value):
                DocumentRecord.objects.filter(instance_id=self.ds).exclude(fields_json={"text": "old"}).delete()
                job = self.import_job(
                    state="running", options={"dedupe": {"exact": True, "near": True, "near_distance": distance}}
                )
                with mock.patch("dataset.document_records.simhash64", return_value=value):
                    self.ingest(job, 0, [row(distance * 100 + kept, "new %d %d" % (distance, value))])
                self.assertEqual(self.records().count(), kept)
                HubImportJob.objects.all().delete()

    def test_dedupe_can_be_switched_off(self):
        job = self.import_job(options={"dedupe": {"exact": False, "near": False, "near_distance": 3}})
        self.ingest(job, 0, [row(0, "same"), row(1, "same")])
        self.assertEqual(self.texts(), ["same", "same"])

    def test_duplicates_are_looked_for_in_the_dataset_only(self):
        DocumentRecord.objects.create(instance_id=self.ds_b, language="Kokborok", fields_json={"text": "same"})
        job = self.import_job()
        self.ingest(job, 0, [row(0, "same")])
        self.assertEqual(self.texts(), ["same"])

    def test_nul_and_surrogates_replaced_and_counted(self):
        job = self.import_job()
        self.ingest(job, 0, [row(0, "a\x00b\x00c \ud800 d", url=["x\udfff"], id="i\x00d")])
        record = self.records().get()
        self.assertEqual(record.fields_json["text"], "a�b�c � d")
        self.assertEqual(record.fields_json["source_url"], '["x�"]')
        self.assertEqual(record.external_id, "i�d")
        self.assertEqual(job.progress_json["replaced_characters"], 5)
        self.assertEqual(record.source_json["cleaned"]["text"], ["nul", "surrogate"])

    def test_long_cells_are_cut_and_counted(self):
        job = self.import_job()
        self.ingest(job, 0, [row(0, "a" * 100001, id="k" * 300)])
        record = self.records().get()
        self.assertEqual(len(record.fields_json["text"]), 100000)
        self.assertEqual(len(record.external_id), 255)
        self.assertEqual(job.progress_json["cut_long"], 1)

    def test_bad_rows_are_skipped_and_counted(self):
        job = self.import_job()
        bad = [
            b"not json",
            b"\xff\xfe",
            b"[1, 2]",
            b"[" * 100000,
            {"row_index": 1},
            {"row_index": -1, "cells": {"text": "t"}},
            {"row_index": True, "cells": {"text": "t"}},
            {"row_index": 2, "cells": {"text": "t"}, "extra": 1},
            {"row_index": 3, "cells": ["t"]},
            row(4, None),
            row(5, " \n "),
        ]
        big = row(7, "আ" * 100000, url="আ" * 100000, id="z")  # over the 512 KB of one record
        self.ingest(job, 0, bad + [big, row(8, 12.5), row(9, "good")])
        self.assertEqual(self.texts(), ["12.5", "good"])
        self.assertEqual(job.progress_json["errors"], len(bad) + 1)
        self.assertEqual(job.state, "running")

    def test_a_line_built_to_use_up_the_memory_is_not_parsed(self):
        """A few MB of empty lists or dicts become hundreds of MB of objects; a long number takes minutes to read."""
        job = self.import_job()
        hostile = [
            b'{"row_index": 0, "cells": {"text": [' + b",".join([b"[]"] * 250000) + b"]}}",
            b'{"row_index": 1, "cells": {"text": [' + b",".join([b"{}"] * 250000) + b"]}}",
            b'{"row_index": 2, "cells": {"text": ' + b"7" * 1000 + b"}}",
            b'{"row_index": ' + b"7" * 1000 + b', "cells": {"text": "t"}}',
        ]
        with mock.patch("hub.ingest.json", wraps=json) as seen_by_ingest:
            self.ingest(job, 0, hostile[:2])
        seen_by_ingest.loads.assert_not_called()
        self.ingest(job, 1, hostile[2:] + [row(4, "a, " * 30000, id=2 ** 53)])
        self.assertEqual(job.progress_json["errors"], 4)
        record = self.records().get()
        self.assertEqual(record.external_id, str(2 ** 53))

    def test_a_deeply_nested_line_is_not_parsed(self):
        """Python 3.7 cannot always come back from the recursion a deeply nested line takes: a finalizer that happens to
        run down there ends the whole process (seen in CI, pull request 44)."""
        job = self.import_job()
        deep = [b"[" * 100000, b'{"row_index": 0, "cells": {"text": ' + b"[" * 200 + b"]" * 200 + b"}}"]
        with mock.patch("hub.ingest.json", wraps=json) as seen_by_ingest:
            self.ingest(job, 0, deep)
        seen_by_ingest.loads.assert_not_called()
        self.assertEqual(job.progress_json["errors"], 2)
        # brackets inside a text are not nesting, also after an escaped quote
        self.ingest(job, 1, [row(1, 'a "quoted \\" ' + "[{" * 500)])
        self.assertEqual(job.progress_json["errors"], 2)
        self.assertEqual(self.records().count(), 1)

    def test_finding_the_depth_of_a_line_takes_little_memory(self):
        """A pattern that repeats a group keeps a state per repetition (8 MiB of escapes took over a GB), and ``re.sub``
        keeps a piece between any two strings (review of pull request 44)."""
        size = jobfiles.MAX_LINE_BYTES - 100
        start = b'{"row_index": 0, "cells": {"text": "'
        for name, line in (
            ("escaped quotes", start + b'\\"' * (size // 2) + b'"}}'),
            ("escaped backslashes", start + b"\\\\" * (size // 2) + b'"}}'),
            ("millions of strings", b'x""' * (size // 3)),
        ):
            with self.subTest(name):
                self.assertLessEqual(len(line), jobfiles.MAX_LINE_BYTES)
                tracemalloc.start()
                try:
                    too_deep = ingest._too_deep(line)
                    peak = tracemalloc.get_traced_memory()[1]
                finally:
                    tracemalloc.stop()
                self.assertFalse(too_deep)
                self.assertLess(peak, 5 * len(line))

    def test_no_more_than_the_row_cap_is_ever_saved(self):
        job = self.import_job(options={"row_cap": 3})
        self.ingest(job, 0, [row(n, words(n)) for n in range(2)])
        self.ingest(job, 1, [row(n, words(n)) for n in range(2, 6)])
        self.ingest(job, 2, [row(n, words(n)) for n in range(6, 8)])
        self.assertEqual(self.records().count(), 3)
        self.assertEqual(job.rows_accepted, 3)
        self.assertEqual(job.progress_json["accepted"], 3)

    @override_settings(HUB_IMPORT_MAX_ROWS=2)
    def test_a_lowered_server_cap_holds_for_a_job_asked_for_before(self):
        job = self.import_job(options={"row_cap": 50})
        self.ingest(job, 0, [row(n, words(n)) for n in range(5)])
        self.assertEqual(self.records().count(), 2)

    def test_only_500_lines_of_a_chunk_are_read(self):
        job = self.import_job(options={"row_cap": 20000, "dedupe": {"exact": False}})
        self.write_chunk(job, 0, [b"x"] * 500 + [row(1, "beyond")])
        tasks.ingest_chunk(job.pk, 0, counts(500))
        job.refresh_from_db()
        self.assertEqual(self.records().count(), 0)
        self.assertEqual(job.progress_json["errors"], 501)

    def test_a_failure_in_a_chunk_saves_nothing_and_keeps_the_file(self):
        job = self.import_job()
        self.write_chunk(job, 0, [row(0, words(1)), row(1, words(2))])
        save = DocumentRecord.save
        calls = []

        def die_on_the_second(record, *args, **kwargs):
            calls.append(record)
            if len(calls) == 2:
                raise RuntimeError("the worker dies here")
            return save(record, *args, **kwargs)

        with mock.patch.object(DocumentRecord, "save", die_on_the_second):
            with self.assertRaises(RuntimeError):
                tasks.ingest_chunk(job.pk, 0, counts(2))
        job.refresh_from_db()
        self.assertEqual(self.records().count(), 0)
        self.assertEqual((job.rows_accepted, job.progress_json), (0, {}))
        self.assertTrue((self.folder(job) / "chunk-0.jsonl").exists())
        # the message comes again
        tasks.ingest_chunk(job.pk, 0, counts(2))
        self.assertEqual(self.records().count(), 2)

    def test_a_message_without_an_ack_is_given_out_again_after_a_crash(self):
        self.assertTrue(worker.app.tasks["hub.tasks.ingest_chunk"].acks_late)


class IgnoredMessageTests(JobCase):
    def test_only_queued_and_running_imports_accept_chunks(self):
        for state in ("done", "failed", "cancelled", "cancel_requested"):
            with self.subTest(state):
                job = self.import_job(state=state)
                self.ingest(job, 0, [row(0, "one")])
                self.assertEqual(self.records().count(), 0)
                self.assertEqual(job.state, state)
                self.assertEqual(job.progress_json, {})
                HubImportJob.objects.all().delete()

    def test_late_messages_for_cancelled_jobs_are_ignored(self):
        job = self.import_job(state="cancelled")
        finished = job.finished_at
        self.write_chunk(job, 0, [row(0, "one")])
        tasks.ingest_chunk(job.pk, 0, counts(1))
        tasks.fetch_finished(job.pk, summary(1))
        tasks.job_failed(job.pk, "boom", "boom")
        tasks.heartbeat(job.pk)
        job.refresh_from_db()
        self.assertEqual(
            (job.state, job.finished_at, job.heartbeat_at, job.error_message),
            ("cancelled", finished, None, ""),
        )
        self.assertEqual(self.records().count(), 0)

    def test_checks_and_previews_take_no_rows(self):
        for kind in ("inspect", "preview"):
            with self.subTest(kind):
                job = self.make_job(kind=kind, state="running")
                self.ingest(job, 0, [row(0, "one")])
                tasks.fetch_finished(job.pk, summary(1))
                job.refresh_from_db()
                self.assertEqual((job.state, self.records().count()), ("running", 0))

    def test_unknown_jobs(self):
        for job_id in (999999, 10 ** 30):
            tasks.ingest_chunk(job_id, 0, counts(1))
            tasks.fetch_finished(job_id, summary(1))
            tasks.job_failed(job_id, "boom", "boom")
            tasks.heartbeat(job_id)
        self.assertEqual(self.records().count(), 0)

    def test_an_absurd_chunk_number(self):
        job = self.import_job(state="running")
        tasks.ingest_chunk(job.pk, 10 ** 30, counts(1))
        job.refresh_from_db()
        self.assertEqual((job.state, job.progress_json), ("running", {}))

    def test_a_job_without_its_dataset_is_cancelled_by_every_message(self):
        messages = (
            ("ingest_chunk", lambda job: tasks.ingest_chunk(job.pk, 0, counts(1))),
            ("fetch_finished", lambda job: tasks.fetch_finished(job.pk, summary(1))),
            ("job_failed", lambda job: tasks.job_failed(job.pk, "boom", "boom")),
            ("heartbeat", lambda job: tasks.heartbeat(job.pk)),
        )
        for label, send in messages:
            with self.subTest(label):
                dataset = self.make_dataset("gone " + label, self.org)
                job = self.import_job(state="running", ds=dataset)
                self.write_chunk(job, 0, [row(0, "one")])
                self.delete_dataset(dataset)
                send(job)
                self.assert_ended(job, "cancelled")
                self.assert_flag(job)
                self.assertFalse(self.folder(job).exists())
                self.assertEqual(DocumentRecord.objects.count(), 0)

    def test_nothing_is_saved_into_a_dataset_that_moved_to_another_organisation(self):
        job = self.import_job(state="running")
        DatasetInstance.objects.filter(pk=self.ds.pk).update(organisation_id=self.other_org)
        self.ingest(job, 0, [row(0, "one")])
        self.assert_ended(job, "cancelled")
        self.assertEqual(self.records().count(), 0)


class ChunkFileTests(JobCase):
    """The volume belongs to a container that is treated as taken over."""

    def outside(self, content):
        handle, path = tempfile.mkstemp()
        os.write(handle, content)
        os.close(handle)
        self.addCleanup(os.remove, path)
        return path

    def assert_unreadable(self, job):
        tasks.ingest_chunk(job.pk, 0, counts(1))
        self.assert_ended(job, "failed")
        self.assertEqual(job.error_message, "The fetched rows could not be read.")
        self.assert_flag(job)
        self.assertEqual(self.records().count(), 0)
        self.assertFalse(os.path.lexists(str(self.folder(job))))

    def line(self):
        return json.dumps(row(0, "secret")).encode() + b"\n"

    def test_a_link_instead_of_a_chunk(self):
        job = self.import_job()
        target = self.outside(self.line())
        self.folder(job).mkdir()
        os.symlink(target, str(self.folder(job) / "chunk-0.jsonl"))
        self.assert_unreadable(job)
        self.assertTrue(os.path.exists(target))

    def test_a_link_instead_of_the_job_folder(self):
        job = self.import_job()
        elsewhere = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(elsewhere), True)
        (elsewhere / "chunk-0.jsonl").write_bytes(self.line())
        os.symlink(str(elsewhere), str(self.folder(job)))
        self.assert_unreadable(job)
        self.assertEqual((elsewhere / "chunk-0.jsonl").read_bytes(), self.line())

    def test_a_pipe_is_not_waited_for(self):
        job = self.import_job()
        self.folder(job).mkdir()
        os.mkfifo(str(self.folder(job) / "chunk-0.jsonl"))
        self.assert_unreadable(job)

    def test_a_directory_instead_of_a_chunk(self):
        job = self.import_job()
        (self.folder(job) / "chunk-0.jsonl").mkdir(parents=True)
        self.assert_unreadable(job)

    def test_a_file_that_is_too_large(self):
        job = self.import_job()
        self.write_chunk(job, 0, [row(0, "x" * 2000)])
        with mock.patch.object(jobfiles, "MAX_CHUNK_BYTES", 1000):
            self.assert_unreadable(job)

    def test_a_line_that_is_too_long_is_an_error_row(self):
        job = self.import_job()
        with mock.patch.object(jobfiles, "MAX_LINE_BYTES", 1000):
            self.ingest(job, 0, [row(0, "x" * 5000), row(1, "short")])
        self.assertEqual(self.texts(), ["short"])
        self.assertEqual(job.progress_json["errors"], 1)

    def test_a_job_folder_over_the_volume_budget_fails_the_import(self):
        job = self.import_job()
        self.write_chunk(job, 0, [row(0, "one")])
        (self.folder(job) / "junk").write_bytes(b"x" * 100000)
        with mock.patch.object(jobfiles, "VOLUME_BUDGET_BYTES", 50000):
            tasks.ingest_chunk(job.pk, 0, counts(1))
        self.assert_ended(job, "failed")
        self.assertEqual(self.records().count(), 0)
        self.assertFalse(self.folder(job).exists())


class EndingTests(JobCase):
    def test_fetch_finished(self):
        job = self.import_job()
        self.ingest(job, 0, [row(0, words(1))])
        tasks.fetch_finished(job.pk, summary(1, requested=100, found=1))
        self.assert_ended(job, "done")
        self.assertEqual((job.progress_json["requested"], job.progress_json["found"]), (100, 1))
        self.assertFalse(self.folder(job).exists())
        self.assertFalse(limits.has_active_import(self.org.pk))

    def test_fetch_finished_without_any_chunk(self):
        job = self.import_job()
        tasks.fetch_finished(job.pk, summary(0, found=0))
        self.assert_ended(job, "done")
        self.assertEqual(job.progress_json["accepted"], 0)

    def test_chunks_whose_message_was_lost_are_loaded_at_the_end(self):
        job = self.import_job()
        self.ingest(job, 0, [row(0, words(1))])
        self.write_chunk(job, 1, [row(1, words(2))])
        tasks.fetch_finished(job.pk, summary(2))
        self.assert_ended(job, "done")
        self.assertEqual(self.records().count(), 2)
        self.assertEqual(job.progress_json["chunks_done"], 2)
        # without the message the lines of the file are all that is known of what was fetched
        self.assertEqual(job.progress_json["fetched"], 2)

    def test_a_chunk_written_again_whose_message_was_lost_is_loaded(self):
        """hub-io sent a job again may write other rows under a number that was loaded before."""
        job = self.import_job()
        self.ingest(job, 0, [row(0, words(1))])
        self.ingest(job, 1, [row(1, words(2))])
        self.write_chunk(job, 0, [row(0, words(1)), row(5, words(3))])
        tasks.fetch_finished(job.pk, summary(2))
        self.assert_ended(job, "done")
        self.assertEqual(self.records().count(), 3)
        self.assertEqual(job.progress_json["chunks_done"], 2)

    def test_whole_numbers_written_with_a_point(self):
        """The contract calls 1.0 an integer."""
        job = self.import_job()
        self.write_chunk(job, 0, [row(0, "one")])
        tasks.ingest_chunk(job.pk, 0.0, {"rows": 1.0, "fetched": 1.0, "filtered_out": 0.0})
        self.write_chunk(job, 1, [row(1, "two")])
        tasks.fetch_finished(job.pk, {"requested": 2.0, "found": 2.0, "chunks": 2.0})
        self.assert_ended(job, "done")
        self.assertEqual(self.records().count(), 2)
        progress = job.progress_json
        self.assertEqual(progress["chunk_numbers"], [0, 1])
        for key in ("fetched", "filtered", "requested", "found"):
            self.assertIs(type(progress[key]), int, key)

    def test_every_message_of_hubio_about_a_job_is_a_sign_of_life(self):
        inspect = {
            "revision_sha": SHA,
            "private": False,
            "gated": False,
            "license": None,
            "viewer": True,
            "splits": [],
        }
        cases = (
            ("inspect", lambda pk: answers.inspect_ready(pk, inspect)),
            ("preview", lambda pk: answers.preview_ready(pk, {"columns": [], "rows": []})),
            ("inspect", lambda pk: tasks.job_failed(pk, "boom", "boom")),
            ("import", lambda pk: tasks.fetch_finished(pk, summary(0, found=0))),
        )
        for kind, send in cases:
            with self.subTest(kind=kind):
                job = self.import_job() if kind == "import" else self.make_job(kind=kind)
                send(job.pk)
                job.refresh_from_db()
                self.assertNotIn(job.state, HubImportJob.ACTIVE_STATES)
                self.assertIsNotNone(job.heartbeat_at)
                HubImportJob.objects.all().delete()

    def test_an_answer_for_a_dataset_that_moved_keeps_nothing(self):
        job = self.make_job(kind="preview", state="running")
        DatasetInstance.objects.filter(pk=self.ds.pk).update(organisation_id=self.other_org)
        answers.preview_ready(job.pk, {"columns": [], "rows": []})
        self.assert_ended(job, "cancelled")
        self.assertIsNone(job.preview_json)

    def test_a_chunk_that_is_nowhere_fails_the_job(self):
        job = self.import_job()
        self.ingest(job, 0, [row(0, words(1))])
        tasks.fetch_finished(job.pk, summary(2))
        self.assert_ended(job, "failed")
        self.assertEqual(job.error_message, "Some of the fetched rows could not be read.")
        self.assertEqual(self.records().count(), 1)

    def test_a_chunk_that_cannot_be_loaded_fails_the_job_at_the_end(self):
        job = self.import_job()
        self.write_chunk(job, 0, [row(0, "one")])
        with mock.patch.object(DocumentRecord, "save", side_effect=RuntimeError("password=hunter2")):
            tasks.fetch_finished(job.pk, summary(1))
        self.assert_ended(job, "failed")
        self.assertEqual(job.error_message, "Some of the fetched rows could not be read.")

    def test_the_search_for_lost_chunks_stops_at_the_first_that_is_nowhere(self):
        job = self.import_job()
        with mock.patch.object(jobfiles, "open_chunk", return_value=None) as opened:
            tasks.fetch_finished(job.pk, summary(9000))
        self.assertEqual(opened.call_count, 1)
        self.assert_ended(job, "failed")

    def test_an_absurd_number_of_chunks(self):
        job = self.import_job()
        tasks.fetch_finished(job.pk, summary(10 ** 30))
        self.assert_ended(job, "failed")

    def test_fetch_finished_ends_a_cancelled_import_and_loads_nothing(self):
        job = self.import_job(state="cancel_requested")
        self.write_chunk(job, 0, [row(0, "one")])
        tasks.fetch_finished(job.pk, summary(1))
        self.assert_ended(job, "cancelled")
        self.assertEqual(self.records().count(), 0)
        self.assertFalse(self.folder(job).exists())

    def test_job_failed(self):
        for kind in ("inspect", "preview", "import"):
            for state in ("queued", "running"):
                with self.subTest(kind=kind, state=state):
                    job = self.make_job(kind=kind, state=state)
                    self.folder(job).mkdir()
                    tasks.job_failed(job.pk, "source_changed", "The repository changed.")
                    self.assert_ended(job, "failed")
                    self.assertEqual(job.error_message, "The repository changed.")
                    self.assertEqual(job.progress_json["error_code"], "source_changed")
                    self.assertFalse(self.folder(job).exists())
                    HubImportJob.objects.all().delete()

    def test_a_job_that_was_asked_to_stop_ends_as_cancelled(self):
        job = self.import_job(state="cancel_requested")
        tasks.job_failed(job.pk, "boom", "boom")
        self.assert_ended(job, "cancelled")
        self.assertEqual(job.error_message, "")

    def test_error_messages_are_sanitised(self):
        cases = (
            "403 for url https://cdn-lfs.hf.co/x?Signature=SECRET1&Key-Pair-Id=SECRET2 (see logs)",
            "failed: Authorization: Bearer SECRET1\nCookie: session=SECRET2",
            "request had headers {'authorization': 'Bearer SECRET1', 'x-api-key': 'SECRET2'}",
            "token hf_SECRET1abcdefghij was refused; password=SECRET2",
            "GET //huggingface.co/a?sig=SECRET1 and www.example.com/b?t=SECRET2\x00\x1b[31m\ud800",
        )
        for message in cases:
            with self.subTest(message=message):
                job = self.import_job(state="running")
                tasks.job_failed(job.pk, "boom", message[:500])
                job.refresh_from_db()
                for hidden in ("SECRET", "://", "?", "\x00", "\x1b", "\n", "\ud800"):
                    self.assertNotIn(hidden, job.error_message)
                self.assertTrue(job.error_message)
                HubImportJob.objects.all().delete()
        job = self.import_job(state="running")
        tasks.job_failed(job.pk, "boom", "a" * 500)
        job.refresh_from_db()
        self.assertEqual(len(job.error_message), 500)

    def test_heartbeat(self):
        job = self.import_job()
        tasks.heartbeat(job.pk)
        job.refresh_from_db()
        self.assertEqual(job.state, "running")
        self.assertIsNotNone(job.heartbeat_at)
        cancelling = HubImportJob.objects.filter(pk=job.pk)
        cancelling.update(state="cancel_requested", heartbeat_at=None)
        tasks.heartbeat(job.pk)
        job.refresh_from_db()
        self.assertEqual(job.state, "cancel_requested")
        self.assertIsNotNone(job.heartbeat_at)

    def test_cancel_sets_flag_and_state_and_hub_ios_report_ends_it(self):
        job = self.import_job(state="running")
        response = self.post(self.owner, {}, url="/hub/imports/%d/cancel/" % job.pk)
        self.assertEqual(response.data["state"], "cancel_requested")
        self.assert_flag(job)
        tasks.job_failed(job.pk, "cancelled", "Cancelled.")
        self.assert_ended(job, "cancelled")


class ReaperTests(JobCase):
    def reap(self):
        tasks.reap_stale_jobs()

    def sent_jobs(self):
        return [call[0][1][0]["job_id"] for call in self.send.call_args_list]

    def test_reaper_requeues_then_fails(self):
        for kind, state in (("import", "queued"), ("import", "running"), ("inspect", "queued"), ("preview", "running")):
            with self.subTest(kind=kind, state=state):
                self.send.reset_mock()
                maker = self.import_job if kind == "import" else lambda **extra: self.make_job(kind=kind, **extra)
                job = maker(state=state, heartbeat_at=timezone.now() if state == "running" else None)
                self.age(job, 11)
                self.reap()
                job.refresh_from_db()
                self.assertEqual((job.state, job.finished_at), ("queued", None))
                self.assertEqual(job.progress_json["requeued"], 1)
                self.assertEqual(self.sent_jobs(), [job.pk])
                # it has ten minutes again
                self.reap()
                job.refresh_from_db()
                self.assertEqual(job.state, "queued")
                self.age(job, 11)
                self.reap()
                self.assert_ended(job, "failed")
                self.assertTrue(job.error_message)
                self.assert_flag(job)
                self.assertEqual(self.sent_jobs(), [job.pk])
                self.assertFalse(limits.has_active_import(self.org.pk))
                HubImportJob.objects.all().delete()

    def test_a_job_with_a_recent_sign_of_life_is_left_alone(self):
        job = self.import_job(state="running", heartbeat_at=timezone.now())
        HubImportJob.objects.filter(pk=job.pk).update(created_at=timezone.now() - datetime.timedelta(hours=2))
        fresh = self.make_job(kind="inspect")
        self.reap()
        for each, state in ((job, "running"), (fresh, "queued")):
            each.refresh_from_db()
            self.assertEqual(each.state, state)
        self.send.assert_not_called()

    def test_a_cancelled_request_without_an_answer_ends(self):
        job = self.import_job(state="cancel_requested")
        self.age(job, 11)
        self.reap()
        self.assert_ended(job, "cancelled")
        self.send.assert_not_called()

    def test_a_job_waiting_its_turn_is_not_stale(self):
        """hub-io does one job at a time: while it shows life on another, a queued job waits."""
        busy = self.import_job(state="running")
        waiting = self.make_job(kind="inspect", ds=self.ds_b)
        HubImportJob.objects.filter(pk=busy.pk).update(
            created_at=timezone.now() - datetime.timedelta(hours=2), heartbeat_at=timezone.now()
        )
        self.age(waiting, 60)
        self.reap()
        waiting.refresh_from_db()
        self.assertEqual((waiting.state, waiting.progress_json), ("queued", {}))
        # the other one has just been answered: hub-io is alive, and may not have started the next yet
        HubImportJob.objects.filter(pk=busy.pk).update(state="done", finished_at=timezone.now())
        self.reap()
        waiting.refresh_from_db()
        self.assertEqual(waiting.progress_json, {})

    def test_a_lost_job_is_found_although_hubio_is_busy_with_a_later_one(self):
        """hub-io takes one job at a time, in the order they were sent: once it is heard about a job sent after
        this one, this one is no longer waiting."""
        for answered in (False, True):
            with self.subTest(answered=answered):
                self.send.reset_mock()
                lost = self.import_job()
                self.age(lost, 600)
                later = self.make_job(kind="inspect", ds=self.ds_b)
                HubImportJob.objects.filter(pk=later.pk).update(
                    created_at=timezone.now() - datetime.timedelta(minutes=5)
                )
                if answered:
                    tasks.job_failed(later.pk, "not_found", "No such dataset.")
                else:
                    tasks.heartbeat(later.pk)
                self.reap()
                lost.refresh_from_db()
                self.assertEqual(lost.progress_json.get("requeued"), 1)
                self.assertEqual(self.sent_jobs(), [lost.pk])
                # sent again, it is behind that one in the queue and waits its turn
                self.age(lost, 30)
                HubImportJob.objects.filter(pk=later.pk).update(heartbeat_at=timezone.now())
                HubImportJob.objects.filter(pk=later.pk).update(
                    created_at=timezone.now() - datetime.timedelta(minutes=40)
                )
                self.reap()
                lost.refresh_from_db()
                self.assertEqual(lost.state, "queued")
                # lost again: something sent after it is heard from
                newest = self.make_job(kind="inspect", ds=self.ds_b)
                HubImportJob.objects.filter(pk=newest.pk).update(
                    created_at=timezone.now() - datetime.timedelta(minutes=5)
                )
                tasks.heartbeat(newest.pk)
                self.reap()
                self.assert_ended(lost, "failed")
                HubImportJob.objects.all().delete()

    def test_a_job_sent_at_almost_the_same_moment_may_have_gone_first(self):
        waiting = self.make_job(kind="inspect", ds=self.ds_b)
        other = self.import_job(state="running")
        then = timezone.now() - datetime.timedelta(minutes=30)
        HubImportJob.objects.filter(pk=waiting.pk).update(created_at=then)
        HubImportJob.objects.filter(pk=other.pk).update(
            created_at=then + datetime.timedelta(seconds=5), heartbeat_at=timezone.now()
        )
        self.reap()
        waiting.refresh_from_db()
        self.assertEqual((waiting.state, waiting.progress_json), ("queued", {}))

    def test_a_job_that_ended_by_the_reaper_is_not_a_sign_of_life(self):
        self.make_job(kind="inspect", state="failed", ds=self.ds_b)
        waiting = self.make_job(kind="inspect")
        self.age(waiting, 11)
        self.reap()
        waiting.refresh_from_db()
        self.assertEqual(waiting.progress_json["requeued"], 1)

    def test_no_job_lives_longer_than_a_day(self):
        self.import_job(state="running", ds=self.ds_b, heartbeat_at=timezone.now())
        job = self.import_job(state="running")
        HubImportJob.objects.filter(pk=job.pk).update(
            created_at=timezone.now() - datetime.timedelta(hours=25), heartbeat_at=timezone.now()
        )
        self.reap()
        self.assert_ended(job, "failed")
        self.assert_flag(job)

    def test_jobs_without_a_dataset_are_cancelled_at_once(self):
        job = self.import_job(state="running", heartbeat_at=timezone.now())
        self.folder(job).mkdir()
        self.delete_dataset(self.ds)
        self.reap()
        self.assert_ended(job, "cancelled")
        self.assertFalse(self.folder(job).exists())

    def test_a_job_that_cannot_be_sent_again_fails(self):
        job = self.import_job()
        self.age(job, 11)
        self.send.side_effect = redis.ConnectionError("redis://:pw@hubredis")
        self.reap()
        self.assert_ended(job, "failed")
        self.assertNotIn("redis", job.error_message)

    def test_one_broken_job_does_not_stop_the_others(self):
        broken = self.make_job(kind="import", state="queued", options_json={})
        other = self.make_job(kind="inspect", state="cancel_requested")
        for job in (broken, other):
            self.age(job, 11)
        self.reap()
        self.assert_ended(broken, "failed")
        self.assert_ended(other, "cancelled")

    def test_an_overfull_volume_is_emptied_of_what_no_job_needs_then_the_imports_stop(self):
        job = self.import_job(state="running", heartbeat_at=timezone.now())
        self.write_chunk(job, 0, [row(0, "one")])
        junk = self.jobs_root / "junk"
        junk.write_bytes(b"x" * 100000)
        with mock.patch.object(jobfiles, "VOLUME_BUDGET_BYTES", 50000):
            self.reap()
        self.assertFalse(junk.exists())
        self.assertTrue(self.folder(job).exists())
        with mock.patch.object(jobfiles, "VOLUME_BUDGET_BYTES", 10):
            self.reap()
        self.assert_ended(job, "failed")
        self.assertFalse(self.folder(job).exists())


class CleanupTests(JobCase):
    def make_old(self, path, hours=25):
        then = timezone.now().timestamp() - hours * 3600
        os.utime(str(path), (then, then), follow_symlinks=False)

    def directory(self, name, hours=25):
        path = self.jobs_root / name
        path.mkdir()
        (path / "chunk-0.jsonl").write_bytes(b"{}\n")
        self.make_old(path, hours)
        return path

    def test_cleanup_removes_old_directories_only(self):
        ended = self.import_job(state="failed")
        HubImportJob.objects.filter(pk=ended.pk).update(finished_at=timezone.now() - datetime.timedelta(hours=25))
        recently = self.make_job(kind="preview", state="failed")
        active = self.make_job(kind="inspect", state="queued")
        keep = [
            self.directory(uuid.uuid4().hex, hours=23),
            self.directory(recently.job_key),
            self.directory(active.job_key),
        ]
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(outside), True)
        (outside / "keep").write_text("keep")
        link = self.jobs_root / uuid.uuid4().hex
        os.symlink(str(outside), str(link))
        self.make_old(link)
        stray = self.jobs_root / "stray"
        stray.write_text("x")
        self.make_old(stray)
        nested = self.directory("nested")
        os.symlink(str(outside), str(nested / "link"))
        self.make_old(nested)
        gone = [
            self.directory(ended.job_key, hours=0),
            self.directory(uuid.uuid4().hex),
            self.directory("from-the-future", hours=-48),
            link,
            stray,
            nested,
        ]
        tasks.cleanup_job_dirs()
        for path in keep:
            self.assertTrue(path.exists(), path)
        for path in gone:
            self.assertFalse(os.path.lexists(str(path)), path)
        self.assertTrue((outside / "keep").exists())

    def test_a_name_that_is_not_text_does_not_stop_the_clean_up(self):
        """hub-io names the entries of the volume as it likes, also with bytes that are not UTF-8."""
        odd = os.path.join(os.fsencode(str(self.jobs_root)), b"\xff" * 32)
        os.mkdir(odd)
        then = timezone.now().timestamp() - 25 * 3600
        os.utime(odd, (then, then))
        tasks.cleanup_job_dirs()
        self.assertFalse(os.path.lexists(odd))

    def test_a_tree_too_deep_to_walk_by_name_is_over_budget_and_still_removed(self):
        """Deeper than Python can recurse and than a path can be long."""
        top = self.jobs_root / uuid.uuid4().hex
        top.mkdir()
        self.addCleanup(subprocess.call, ["rm", "-rf", str(top)])
        folder = os.open(str(top), os.O_RDONLY)
        for _ in range(1500):
            os.mkdir("dddd", dir_fd=folder)
            below = os.open("dddd", os.O_RDONLY, dir_fd=folder)
            os.close(folder)
            folder = below
        os.close(os.open("junk", os.O_WRONLY | os.O_CREAT, dir_fd=folder))
        os.symlink("/usr/src/backend/manage.py", "link", dir_fd=folder)
        os.close(folder)
        self.assertTrue(jobfiles.over_budget())
        jobfiles.remove(top.name)
        self.assertFalse(os.path.lexists(str(top)))
        self.assertTrue(os.path.exists("/usr/src/backend/manage.py"))

    def test_links_and_folders_inside_a_folder_are_removed_without_being_followed(self):
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(outside), True)
        (outside / "keep").write_text("keep")
        top = self.jobs_root / uuid.uuid4().hex
        for each in ("a/b/c", "a/d", "e"):
            (top / each).mkdir(parents=True)
            (top / each / "file").write_text("x")
            os.symlink(str(outside), str(top / each / "link"))
        jobfiles.remove(top.name)
        self.assertFalse(os.path.lexists(str(top)))
        self.assertEqual((outside / "keep").read_text(), "keep")

    def test_without_the_volume(self):
        with override_settings(HUB_JOBS_DIR=str(self.jobs_root / "absent")):
            tasks.cleanup_job_dirs()
            tasks.reap_stale_jobs()

    def test_old_jobs_are_pruned_but_never_one_that_imported_rows(self):
        def ended(kind, days, **extra):
            job = self.make_job(kind=kind, state="done", **extra)
            HubImportJob.objects.filter(pk=job.pk).update(finished_at=timezone.now() - datetime.timedelta(days=days))
            return job

        keep = [
            ended("inspect", 6),
            ended("preview", 6),
            ended("import", 29, rows_accepted=0),
            ended("import", 400, rows_accepted=1),
            self.make_job(kind="inspect", state="queued", age_hours=24 * 40),
        ]
        ended("inspect", 8)
        ended("preview", 8)
        ended("import", 31, rows_accepted=0)
        tasks.cleanup_job_dirs()
        self.assertEqual(
            set(HubImportJob.objects.values_list("pk", flat=True)), {job.pk for job in keep}
        )


class CheckCapTests(HubCase):
    """Checks and previews are not imports: they have their own caps per organisation (security review L2)."""

    def test_unfinished_checks_of_an_organisation(self):
        for _ in range(limits.OPEN_CHECKS):
            self.make_job(kind="inspect")
        response = self.assert_refused(self.inspect_body(), status=429, user=self.admin_a)
        self.assertNotIn(REPO, response.content.decode())
        # the superuser counts for the organisation of the dataset
        self.assert_refused(self.inspect_body(), status=429, user=self.superuser)
        # another organisation is not held back
        response = self.post(self.other_owner, self.inspect_body(dataset_instance_id=self.ds_b.pk))
        self.assertEqual(response.status_code, 201, response.content)
        HubImportJob.objects.filter(organization=self.org).update(state="done", finished_at=timezone.now())
        self.send.reset_mock()
        self.assertEqual(self.post(self.owner, self.inspect_body()).status_code, 201)

    def test_checks_of_a_day(self):
        with mock.patch.object(limits, "DAILY_CHECKS", 3):
            for _ in range(2):
                self.make_job(kind="inspect", state="done")
            self.make_job(kind="preview", state="failed")
            self.assert_refused(self.inspect_body(), status=429)
            HubImportJob.objects.update(created_at=timezone.now() - datetime.timedelta(hours=25))
            self.assertEqual(self.post(self.owner, self.inspect_body()).status_code, 201)

    def test_imports_do_not_count_as_checks(self):
        self.done_inspect()
        with mock.patch.object(limits, "OPEN_CHECKS", 0):
            response = self.post(self.owner, self.import_body())
        self.assertEqual(response.status_code, 201, response.content)


class BeatTests(HubCase):
    def test_the_periodic_tasks_are_scheduled_and_registered(self):
        schedule = worker.app.conf.beat_schedule
        self.assertEqual(
            {entry["task"]: entry["schedule"] for entry in schedule.values()},
            {
                "hub.tasks.reap_stale_jobs": crontab(minute="*/10"),
                "hub.tasks.cleanup_job_dirs": crontab(hour=3, minute=40),
                "hub.tasks.build_exports": crontab(minute="*/5"),
                "hub.tasks.push_exports": crontab(minute="*/5"),
                "hub.tasks.publish_exports": crontab(minute="*/5"),
            },
        )
        self.assertIn("hub.import_tasks", worker.app.conf.include)
        for name in (
            "hub.tasks.ingest_chunk",
            "hub.tasks.fetch_finished",
            "hub.tasks.job_failed",
            "hub.tasks.heartbeat",
            "hub.tasks.reap_stale_jobs",
            "hub.tasks.cleanup_job_dirs",
            "hub.tasks.build_exports",
            "hub.tasks.push_exports",
            "hub.tasks.publish_exports",
        ):
            self.assertIn(name, worker.app.tasks)
            self.assertEqual(name in contract.TO_DJANGO, name not in worker.MAINTENANCE)

    def test_the_default_job_folder_is_the_mount_point_of_the_volume(self):
        self.assertEqual(settings.HUB_JOBS_DIR, "/var/lib/shoonya-hub")


class ChunkRowContractTests(HubCase):
    def test_the_contract_describes_a_chunk_line(self):
        schema = contract.load()["$defs"]["chunk_row"]
        self.assertEqual(schema["required"], ["row_index", "cells"])
        self.assertFalse(schema["additionalProperties"])
