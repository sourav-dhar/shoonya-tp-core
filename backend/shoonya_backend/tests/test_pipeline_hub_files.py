"""P4-4a on the Django side: importing raw files of a dataset the viewer cannot show (``options.source`` = ``files``).

hub-io is not called: ``hub.broker.send`` is patched (``HubCase``). The real round trip with a hub-io worker is
``scripts/ci/hub_roundtrip.sh``; hub-io's own tests are ``hubio/tests/test_files.py``. No token exists on this side.
"""

from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError

from dataset.models import DocumentRecord
from hub import contract, messages, results
from hub import import_tasks as tasks
from hub.models import HubImportJob
from projects import custom_export

from . import test_pipeline_hub_ingest as ingest_tests
from .test_pipeline_hub_import import REPO, SHA, mapping

FILES = [{"path": "data/train.jsonl", "size": 120}, {"path": "data/more.csv.gz", "size": 40}]
LISTED = {
    "revision_sha": SHA,
    "private": False,
    "gated": False,
    "license": "odc-by",
    "viewer": False,
    "splits": [],
    "files": FILES,
}


def files_options(**changes):
    value = {"license_acknowledged": True, "source": "files", "files": ["data/train.jsonl"]}
    value.update(changes)
    return value


def line(file, index, text):
    return dict(ingest_tests.row(index, text), file=file)


class FilesCase(ingest_tests.JobCase):
    def listed_inspect(self, **extra):
        return self.done_inspect(inspect_json=LISTED, **extra)

    def files_body(self, **changes):
        body = self.inspect_body(kind="import", mapping=mapping(), options=files_options())
        body.update(changes)
        return body

    def files_job(self, files=("data/train.jsonl",), **options):
        return self.import_job(
            config="", split="", options=dict({"source": "files", "files": list(files)}, **options)
        )


class RouteTests(FilesCase):
    def test_a_files_import_is_accepted_and_sent_without_a_split(self):
        self.listed_inspect()
        response = self.post(self.owner, self.files_body())
        self.assertEqual(response.status_code, 201, response.content)
        job = HubImportJob.objects.get(pk=response.data["id"])
        self.assertEqual((job.config, job.split, job.revision_sha), ("", "", SHA))
        self.assertEqual(job.options_json["source"], "files")
        self.assertEqual(job.options_json["files"], ["data/train.jsonl"])
        self.assertEqual(job.options_json["mode"], "head")
        (name, args), _ = self.send.call_args
        self.assertEqual(name, "hubio.fetch")
        contract.validate(name, args)
        self.assertEqual(args[0]["files"], ["data/train.jsonl"])
        self.assertNotIn("config", args[0])
        self.assertNotIn("split", args[0])
        self.assertNotIn("source", args[0]["options"])

    def test_the_paths_must_come_from_the_check(self):
        self.listed_inspect()
        for files in (["data/other.jsonl"], ["data/train.jsonl", "data/other.jsonl"], ["../secrets.json"]):
            with self.subTest(files=files):
                self.assert_refused(self.files_body(options=files_options(files=files)))

    def test_a_check_without_files_allows_none(self):
        self.done_inspect()
        response = self.assert_refused(self.files_body())
        self.assertIn("files", response.data["message"])

    def test_bad_requests_are_refused(self):
        self.listed_inspect()
        for changes in (
            {"options": files_options(files=[])},
            {"options": files_options(files="data/train.jsonl")},
            {"options": files_options(files=[3])},
            {"options": files_options(files=["data/train.jsonl", "data/train.jsonl"])},
            {"options": files_options(files=["data/train.jsonl"] * 51)},
            {"options": files_options(source="parquet")},
            {"options": files_options(mode="spread")},
            {"options": files_options(mode="random")},
            {"options": {"license_acknowledged": True, "source": "files"}},
            {"options": {"license_acknowledged": True, "files": ["data/train.jsonl"]}},
            {"config": "trp_Latn", "split": "train"},
        ):
            with self.subTest(changes=changes):
                self.assert_refused(self.files_body(**changes))

    def test_a_viewer_import_still_needs_a_split(self):
        self.listed_inspect()
        body = self.files_body(options={"license_acknowledged": True, "source": "viewer"})
        self.assertIn("config", self.assert_refused(body).data["message"])


PARQUET = [{"path": "data/a.parquet", "size": 10}, {"path": "data/b.parquet", "size": 10}]


class ParquetTests(FilesCase):
    """P4-4b: rows of Parquet files can be reached by their number, so the sampling modes work on them."""

    def listed(self):
        self.done_inspect(inspect_json=dict(LISTED, files=FILES + PARQUET))

    def test_parquet_files_are_chosen_from_the_check(self):
        self.listed()
        for mode in ("head", "spread", "random"):
            with self.subTest(mode=mode):
                options = files_options(files=["data/a.parquet", "data/b.parquet"], mode=mode)
                response = self.post(self.owner, self.files_body(options=options))
                self.assertEqual(response.status_code, 201, response.content)
                job = HubImportJob.objects.get(pk=response.data["id"])
                self.assertEqual(job.options_json["mode"], mode)
                (name, args), _ = self.send.call_args
                contract.validate(name, args)
                HubImportJob.objects.filter(pk=job.pk).update(state="done")

    def test_from_their_start_is_the_default(self):
        self.listed()
        response = self.post(self.owner, self.files_body(options=files_options(files=["data/a.parquet"])))
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(HubImportJob.objects.get(pk=response.data["id"]).options_json["mode"], "head")

    def test_a_sample_is_refused_when_a_file_is_not_parquet(self):
        self.listed()
        for mode in ("spread", "random"):
            options = files_options(files=["data/a.parquet", "data/train.jsonl"], mode=mode)
            response = self.assert_refused(self.files_body(options=options))
            self.assertIn("mode", response.data["message"])


class CheckTests(FilesCase):
    def test_the_files_of_a_check_are_stored(self):
        job = self.make_job(kind="inspect", state="running")
        listed = dict(LISTED, files=FILES + [{"path": "a\ud800.jsonl", "size": 1}], files_truncated=True)
        results.save_inspect(job.pk, listed)
        job.refresh_from_db()
        self.assertEqual(job.state, "done")
        # a name that would have to be changed to be stored could never be asked for
        self.assertEqual(job.inspect_json["files"], FILES)
        self.assertIs(job.inspect_json["files_truncated"], True)

    def test_the_contract_holds_no_field_for_a_token(self):
        with self.assertRaises(contract.ContractError):
            job = self.files_job()
            contract.validate("hubio.fetch", [dict(messages.spec_for(job), token="x")])


class IngestTests(FilesCase):
    def test_rows_say_which_file_and_row_they_are_from(self):
        job = self.files_job(files=["data/train.jsonl", "data/more.csv.gz"])
        self.ingest(job, 0, [line(0, 3, "from the first"), line(1, 3, "from the second")])
        self.assertEqual(self.texts(), ["from the first", "from the second"])
        sources = [record.source_json for record in self.records()]
        self.assertEqual(
            sources[0],
            {"kind": "hf", "repo_id": REPO, "revision_sha": SHA, "file": "data/train.jsonl", "row_index": 3,
             "license": "odc-by", "job_id": job.pk},
        )
        self.assertEqual(sources[1]["file"], "data/more.csv.gz")
        self.assertEqual(len({record.source_key for record in self.records()}), 2)

    def test_the_same_row_of_the_same_file_is_imported_once_whatever_else_is_chosen(self):
        first = self.files_job(files=["data/train.jsonl"])
        self.ingest(first, 0, [line(0, 0, "one")])
        HubImportJob.objects.filter(pk=first.pk).update(state="done")
        second = self.files_job(files=["data/more.csv.gz", "data/train.jsonl"])
        # another text at the same row of another file is not the same row
        self.ingest(second, 0, [line(0, 0, "two"), line(1, 0, "one changed")])
        self.assertEqual(self.texts(), ["one", "two"])
        self.assertEqual(second.progress_json["already_imported"], 1)

    def test_a_line_that_does_not_fit_the_job_is_an_error(self):
        job = self.files_job()
        self.ingest(job, 0, [line(1, 0, "no such file"), line(-1, 1, "negative"), ingest_tests.row(2, "no file")])
        self.assertEqual(self.texts(), [])
        self.assertEqual(job.progress_json["errors"], 3)
        HubImportJob.objects.filter(pk=job.pk).update(state="done")
        viewer = self.import_job()
        self.ingest(viewer, 0, [line(0, 0, "a file in a viewer import")])
        self.assertEqual((self.texts(), viewer.progress_json["errors"]), ([], 1))

    def test_the_file_is_part_of_what_an_export_says_of_the_source(self):
        job = self.files_job()
        self.ingest(job, 0, [line(0, 3, "a row")])
        record = {"source_json": self.records().get().source_json}
        self.assertEqual(
            custom_export._source(record, None),
            {"kind": "hf", "repo_id": REPO, "revision": SHA, "file": "data/train.jsonl", "row_index": 3,
             "license": "odc-by"},
        )


PRIVATE = dict(LISTED, private=True)
PRIVATE_VIEWED = dict(
    PRIVATE, viewer=True, files=[], splits=[{"config": "trp_Latn", "split": "train", "num_rows": 3}]
)
NOT_SEEN = "Hugging Face has no such dataset or revision, or it is private."


class PrivateRepositoryTests(FilesCase):
    """The server's read token reads whatever its account can: a private repository is the superuser's alone (security
    review of pull request 48)."""

    def checked(self, user, inspect, ds=None):
        body = self.inspect_body(dataset_instance_id=(ds or self.ds).pk)
        response = self.post(user, body)
        self.assertEqual(response.status_code, 201, response.content)
        results.save_inspect(response.data["id"], dict(inspect))
        self.send.reset_mock()
        return HubImportJob.objects.get(pk=response.data["id"])

    def bodies(self, ds=None):
        dataset = (ds or self.ds).pk
        return (
            self.files_body(dataset_instance_id=dataset),
            self.preview_body(dataset_instance_id=dataset),
            self.import_body(dataset_instance_id=dataset),
        )

    def test_the_check_of_a_private_repository_fails_for_everyone_but_the_superuser(self):
        for user in (self.owner, self.admin_a):
            for inspect in (PRIVATE, PRIVATE_VIEWED):
                with self.subTest(user=user.email, viewer=inspect["viewer"]):
                    job = self.checked(user, inspect)
                    self.assertEqual((job.state, job.revision_sha, job.inspect_json), ("failed", "", None))
                    self.assertIn(NOT_SEEN, job.error_message)
        for body in self.bodies():
            self.assert_refused(body)

    def test_a_name_that_is_not_there_reads_the_same(self):
        """Else the two messages would tell which private repositories exist."""
        private = self.checked(self.owner, PRIVATE)
        for code, message in (("not_found", "no such"), ("not_accessible", "no access")):
            missing = self.make_job(kind="inspect", state="running")
            tasks.job_failed(missing.pk, code, message)
            missing.refresh_from_db()
            self.assertEqual(missing.error_message, private.error_message)
        theirs = self.make_job(kind="inspect", state="running", created_by=self.superuser)
        tasks.job_failed(theirs.pk, "not_found", "no such")
        theirs.refresh_from_db()
        self.assertEqual(theirs.error_message, "no such")

    def test_a_check_without_a_creator_is_nobodys_superuser(self):
        job = self.make_job(kind="inspect", state="running", created_by=None)
        results.save_inspect(job.pk, dict(PRIVATE))
        job.refresh_from_db()
        self.assertEqual((job.state, job.inspect_json), ("failed", None))

    def test_the_superuser_checks_previews_and_imports_it(self):
        job = self.checked(self.superuser, PRIVATE)
        self.assertEqual((job.state, job.inspect_json["files"]), ("done", FILES))
        response = self.post(self.superuser, self.files_body())
        self.assertEqual(response.status_code, 201, response.content)
        self.assertIs(HubImportJob.objects.get(pk=response.data["id"]).options_json["private"], True)
        _, (spec,) = self.send.call_args[0]
        contract.validate("hubio.fetch", [spec])
        self.assertNotIn("private", spec["options"])

    def test_nobody_else_builds_on_the_superusers_check(self):
        self.checked(self.superuser, PRIVATE)
        for user in (self.owner, self.admin_a):
            response = self.assert_refused(self.files_body(), user=user)
            self.assertIn("private", response.data["message"])
        self.checked(self.superuser, PRIVATE_VIEWED)
        for body in self.bodies()[1:]:
            self.assert_refused(body)

    def test_nor_does_another_organisation_or_another_dataset(self):
        self.checked(self.superuser, PRIVATE)
        for body in self.bodies(self.ds_b):
            # their own dataset has no check; the other organisation's dataset does not exist for them
            self.assert_refused(body, user=self.admin_b)
            self.assert_refused(body, user=self.superuser)
        for body in self.bodies():
            self.assert_refused(body, status=404, user=self.admin_b)

    def test_what_the_superuser_saw_is_not_shown_to_others(self):
        check = self.checked(self.superuser, PRIVATE_VIEWED)
        response = self.post(self.superuser, self.preview_body())
        self.assertEqual(response.status_code, 201, response.content)
        preview = HubImportJob.objects.get(pk=response.data["id"])
        results.save_preview(preview.pk, {"columns": [{"name": "text", "type": "string"}],
                                          "rows": [{"text": "a private row"}]})
        for job in (check, preview):
            url = "/hub/imports/%d/" % job.pk
            seen = self.get(self.superuser, url)
            self.assertTrue(seen.data["inspect"] or seen.data["preview"])
            hidden = self.get(self.owner, url)
            self.assertEqual(hidden.status_code, 200)
            self.assertEqual((hidden.data["inspect"], hidden.data["preview"]), (None, None))
            self.assertNotIn(b"a private row", hidden.content)
            self.assertNotIn(b"data/train.jsonl", hidden.content)

    def test_an_older_public_check_does_not_outlive_a_repository_that_turned_private(self):
        self.checked(self.owner, LISTED)
        self.checked(self.admin_a, PRIVATE)
        self.assertIn("private", self.assert_refused(self.files_body()).data["message"])
        # public again, and checked again
        self.checked(self.owner, LISTED)
        self.assertEqual(self.post(self.owner, self.files_body()).status_code, 201)

    def test_a_gated_public_repository_stays_open_to_the_organisation(self):
        job = self.checked(self.owner, dict(LISTED, gated=True))
        self.assertEqual(job.state, "done")
        self.assertEqual(self.post(self.owner, self.files_body()).status_code, 201)


class CommandTests(FilesCase):
    def setUp(self):
        super().setUp()
        self.specs = []
        self.send.side_effect = self.hubio

    def hubio(self, name, args):
        spec = args[0]
        self.specs.append((name, spec))
        job = HubImportJob.objects.get(pk=spec["job_id"])
        if name == "hubio.inspect":
            results.save_inspect(job.pk, LISTED)
        else:
            self.write_chunk(job, 0, [line(0, 0, "kok one"), line(0, 1, "kok two")])
            tasks.ingest_chunk(job.pk, 0, {"rows": 2, "fetched": 2, "filtered_out": 0})
            tasks.fetch_finished(job.pk, {"requested": spec["options"]["row_cap"], "found": 2, "chunks": 1})

    def run_command(self, *arguments):
        out = StringIO()
        try:
            call_command(
                "hub_import", "--as-user", str(self.owner.pk), "--dataset", str(self.ds.pk), "--repo", REPO,
                "--language", "Kokborok", *arguments, stdout=out
            )
        finally:
            self.output = out.getvalue()
        return self.output

    def test_it_imports_the_named_files(self):
        output = self.run_command("--files", "data/train.jsonl", "data/more.csv.gz", "--rows", "100",
                                  "--accept-license")
        imported = HubImportJob.objects.get(kind="import")
        self.assertEqual(imported.options_json["files"], ["data/train.jsonl", "data/more.csv.gz"])
        self.assertEqual((imported.options_json["mode"], imported.options_json["row_cap"]), ("head", 100))
        self.assertEqual(self.texts(), ["kok one", "kok two"])
        self.assertIn("2 saved", output)

    def test_a_check_of_a_dataset_without_a_viewer_lists_the_files(self):
        with self.assertRaises(CommandError):
            self.run_command()
        self.assertIn("data/train.jsonl (120 bytes)", self.output)
        self.assertIn("data/more.csv.gz (40 bytes)", self.output)
        self.assertEqual(DocumentRecord.objects.count(), 0)

    def test_it_needs_files_or_a_split_but_not_both(self):
        for arguments in (
            ("--accept-license",),
            ("--accept-license", "--config", "trp_Latn"),
            ("--files", "data/train.jsonl", "--config", "trp_Latn", "--split", "train"),
        ):
            with self.subTest(arguments=arguments), self.assertRaises(CommandError):
                self.run_command(*arguments)
        self.assertEqual(self.specs, [])
