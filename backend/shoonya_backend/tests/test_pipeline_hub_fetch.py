"""P4-2b on the Django side: the counts hub-io adds to its messages (contract version 3), the bound on near
de-duplication and the ``hub_import`` command.

hub-io is not called: ``hub.broker.send`` is patched (``HubCase``) and, for the command, answers as hub-io would. The
real round trip with a hub-io worker is ``scripts/ci/hub_roundtrip.sh``.
"""

import json
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError

from dataset.models import DocumentRecord
from hub import import_tasks as tasks
from hub import limits, results
from hub.models import HubImportJob

from . import test_pipeline_hub_ingest as ingest_tests
from .test_pipeline_hub_import import REPO, SHA, SPLITS, mapping

NEAR = {"dedupe": {"exact": True, "near": True, "near_distance": 3}}


class CountTests(ingest_tests.JobCase):
    def test_rows_hub_io_could_not_take_are_counted_once_as_errors(self):
        job = self.import_job()
        rows = [ingest_tests.row(0, "one")]
        for _ in range(2):  # the same chunk again, as a restarted hub-io sends it
            self.write_chunk(job, 0, rows)
            tasks.ingest_chunk(
                job.pk, 0,
                {"rows": 1, "fetched": 3, "filtered_out": 0, "errors": 2, "replaced_characters": 5},
            )
            job.refresh_from_db()
        self.assertEqual(job.progress_json["errors"], 2)
        self.assertEqual(job.progress_json["replaced_characters"], 5)
        self.assertEqual(job.progress_json["fetched"], 3)

    def test_fetch_finished_says_that_the_split_could_only_be_read_in_part(self):
        job = self.import_job()
        tasks.fetch_finished(job.pk, {"requested": 100, "found": 0, "chunks": 0, "partial": True})
        job.refresh_from_db()
        self.assertEqual(job.state, "done")
        self.assertIs(job.progress_json["partial"], True)


class NearDuplicateBoundTests(ingest_tests.JobCase):
    def fill(self, texts):
        for text in texts:
            DocumentRecord.objects.create(instance_id=self.ds, language="Kokborok", fields_json={"text": text})

    def test_an_import_with_near_dedupe_into_a_large_dataset_is_refused(self):
        self.fill(["one", "two", "three"])
        self.done_inspect()
        body = self.import_body(options={"license_acknowledged": True, "dedupe": {"near": True}})
        with mock.patch.object(limits, "NEAR_DEDUP_MAX_ROWS", 2):
            before = HubImportJob.objects.count()
            response = self.post(self.owner, body)
            self.assertEqual(response.status_code, 400, response.content)
            self.assertIn("near-duplicate", response.data["message"])
            self.assertEqual(HubImportJob.objects.count(), before)
            self.send.assert_not_called()
            # without near de-duplication the same import is accepted
            body["options"]["dedupe"] = {"near": False}
            self.assertEqual(self.post(self.owner, body).status_code, 201)

    def test_a_dataset_at_the_limit_is_accepted(self):
        self.fill(["one", "two"])
        self.done_inspect()
        body = self.import_body(options={"license_acknowledged": True, "dedupe": {"near": True}})
        with mock.patch.object(limits, "NEAR_DEDUP_MAX_ROWS", 2):
            self.assertEqual(self.post(self.owner, body).status_code, 201)

    def test_the_index_never_holds_more_than_its_bound(self):
        """The dataset can grow while a job runs (uploads): only the newest rows are compared then."""
        old, new = ingest_tests.words(1, 200), ingest_tests.words(2, 200)
        self.fill([old, new])
        job = self.import_job(options=NEAR)
        with mock.patch.object(limits, "NEAR_INDEX_MAX_ROWS", 1):
            self.ingest(job, 0, [ingest_tests.row(0, old + " x"), ingest_tests.row(1, new + " y")])
        self.assertEqual(job.progress_json["duplicates_near"], 1)
        self.assertEqual(self.texts(), [old, new, old + " x"])


class DailyImportCountTests(ingest_tests.JobCase):
    """An import that saves nothing uses no row allowance, but it holds hub-io's only worker (review of pull request
    44): an organisation also asks for a bounded number of imports a day."""

    def imports(self, number, age_hours=0, state="done"):
        for _ in range(number):
            self.make_job(state=state, age_hours=age_hours)

    def test_the_21st_import_of_a_day_is_refused(self):
        self.done_inspect()
        self.imports(19, age_hours=2)
        self.imports(1, age_hours=1, state="failed")
        response = self.post(self.owner, self.import_body())
        self.assertEqual(response.status_code, 429, response.content)
        self.assertIn("20 imports", response.data["message"])
        self.assertTrue(response.data["retry_at"])
        # the oldest of the counted ones leaves the window in 22 hours
        self.assertAlmostEqual(int(response["Retry-After"]), 22 * 3600, delta=60)
        self.send.assert_not_called()
        self.assertEqual(HubImportJob.objects.filter(kind="import").count(), 20)

    def test_older_imports_and_checks_do_not_count(self):
        self.done_inspect()
        self.imports(30, age_hours=25)
        self.imports(19, age_hours=1)
        self.assertEqual(self.post(self.owner, self.import_body()).status_code, 201)

    def test_another_organisation_has_its_own_count(self):
        self.done_inspect()
        for _ in range(25):
            self.make_job(state="done", ds=self.ds_b)
        self.assertEqual(self.post(self.owner, self.import_body()).status_code, 201)


INSPECTED = {
    "revision_sha": SHA,
    "private": False,
    "gated": False,
    "license": "odc-by",
    "viewer": True,
    "splits": SPLITS,
}


class CommandTests(ingest_tests.JobCase):
    """``hub_import``: an inspect job, then an import job, through the same route as the screens."""

    def setUp(self):
        super().setUp()
        self.specs = []
        self.inspected = dict(INSPECTED)
        self.hubio_fails = None
        self.send.side_effect = self.hubio

    def hubio(self, name, args):
        """What hub-io answers, at once."""
        spec = args[0]
        self.specs.append((name, spec))
        job = HubImportJob.objects.get(pk=spec["job_id"])
        if self.hubio_fails == name:
            tasks.job_failed(job.pk, "not_found", "Hugging Face has no such dataset or revision.")
        elif name == "hubio.inspect":
            results.save_inspect(job.pk, self.inspected)
        else:
            self.write_chunk(job, 0, [ingest_tests.row(3, "kok one"), ingest_tests.row(8, "kok two")])
            tasks.ingest_chunk(job.pk, 0, {"rows": 2, "fetched": 2, "filtered_out": 0})
            tasks.fetch_finished(job.pk, {"requested": spec["options"]["row_cap"], "found": 2, "chunks": 1})

    def run_command(self, *extra, user=None, accept=True):
        out = StringIO()
        arguments = [
            "--as-user", str((user or self.owner).pk), "--dataset", str(self.ds.pk), "--repo", REPO,
            "--config", "trp_Latn", "--split", "train", "--rows", "50", "--seed", "7", "--language", "Kokborok",
            "--external-id-column", "id", "--column", "url=source_url",
        ] + (["--accept-license"] if accept else []) + list(extra)
        try:
            call_command("hub_import", *arguments, stdout=out)
        finally:
            self.output = out.getvalue()
        return self.output

    def test_it_checks_the_repository_and_imports(self):
        output = self.run_command()
        inspect, imported = HubImportJob.objects.order_by("pk")
        self.assertEqual((inspect.kind, inspect.state), ("inspect", "done"))
        self.assertEqual((imported.kind, imported.state), ("import", "done"))
        self.assertEqual(imported.created_by, self.owner)
        self.assertEqual(
            imported.mapping_json,
            {"columns": {"text": "text", "url": "source_url"}, "text_column": "text",
             "external_id_column": "id", "language": "Kokborok"},
        )
        self.assertEqual(
            {key: imported.options_json[key] for key in ("row_cap", "seed", "mode", "license_acknowledged")},
            {"row_cap": 50, "seed": 7, "mode": "spread", "license_acknowledged": True},
        )
        self.assertEqual(self.texts(), ["kok one", "kok two"])
        for expected in ("odc-by", SHA, "226 rows", "found 2 of 50", "2 saved"):
            self.assertIn(expected, output)

    def test_mode_filters_and_near_dedupe_are_passed_on(self):
        self.run_command(
            "--mode", "random", "--block-size", "10", "--near-dedupe",
            "--filter", "language_score:min:0.5", "--filter", "text:len_max:2000", "--filter", "script:equals:Latn",
        )
        options = HubImportJob.objects.get(kind="import").options_json
        self.assertEqual((options["mode"], options["block_size"], options["dedupe"]["near"]), ("random", 10, True))
        self.assertEqual(
            options["filters"],
            [
                {"column": "language_score", "op": "min", "value": 0.5},
                {"column": "text", "op": "len_max", "value": 2000},
                {"column": "script", "op": "equals", "value": "Latn"},
            ],
        )

    def test_an_equals_filter_on_a_number_is_sent_as_a_number(self):
        self.run_command(
            "--filter", "year:equals:2024", "--filter", "score:equals:-0.5", "--filter", 'code:equals:"2024"',
            "--filter", "code:equals:007", "--filter", "flag:equals:true", "--filter", "odd:equals:NaN",
        )
        values = [entry["value"] for entry in HubImportJob.objects.get(kind="import").options_json["filters"]]
        self.assertEqual(values, [2024, -0.5, "2024", "007", "true", "NaN"])
        self.assertEqual([type(value) for value in values[:3]], [int, float, str])

    def test_the_licence_has_to_be_accepted(self):
        with self.assertRaisesMessage(CommandError, "--accept-license"):
            self.run_command(accept=False)
        self.assertIn("odc-by", self.output)
        self.assertEqual(list(HubImportJob.objects.values_list("kind", flat=True)), ["inspect"])

    def test_it_is_refused_to_who_may_not_import(self):
        for user in (self.manager, self.outsider):
            with self.assertRaises(CommandError):
                self.run_command(user=user)
        self.assertEqual(HubImportJob.objects.count(), 0)
        self.send.assert_not_called()

    def test_an_inactive_account_is_refused(self):
        self.owner.is_active = False
        self.owner.save()
        with self.assertRaises(CommandError):
            self.run_command()
        self.send.assert_not_called()

    def test_a_failed_job_ends_the_command_with_its_message(self):
        for name in ("hubio.inspect", "hubio.fetch"):
            with self.subTest(name):
                self.hubio_fails = name
                with self.assertRaisesMessage(CommandError, "no such dataset"):
                    self.run_command()

    def test_a_split_the_repository_does_not_have(self):
        with self.assertRaisesMessage(CommandError, "no such config and split"):
            self.run_command("--split", "validation")

    def test_a_partial_split_is_said(self):
        self.inspected["splits"] = [
            {"config": "trp_Latn", "split": "train", "num_rows": 226, "partial": True, "estimated_num_rows": 9000}
        ]
        self.assertIn("only the first 226 rows", self.run_command())

    def test_it_gives_up_when_nothing_answers(self):
        self.send.side_effect = None
        with self.assertRaisesMessage(CommandError, "still queued"):
            self.run_command("--timeout", "0")

    def test_an_interrupt_cancels_the_job(self):
        self.send.side_effect = None
        with mock.patch("hub.management.commands.hub_import.time.sleep", side_effect=KeyboardInterrupt):
            with self.assertRaises(CommandError):
                self.run_command()
        job = HubImportJob.objects.get()
        self.assertEqual(job.state, "cancel_requested")
        self.assert_flag(job)
