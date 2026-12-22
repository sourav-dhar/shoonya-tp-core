"""P4-2a: the hub worker's handlers of ``hub.tasks.inspect_ready`` and ``hub.tasks.preview_ready``.

They are called through the hub worker's own app, so the contract check of ``ContractTask`` runs, as it does for a
message from hub-io. hub-io is treated as possibly taken over: a result only ever ends the active job of its own kind,
and what Postgres cannot store is replaced."""

from hub import broker, worker
from hub.models import HubImportJob

from .test_pipeline_hub_import import REPO, SHA, URL, HubCase

SPLITS = [{"config": "trp_Latn", "split": "train", "num_rows": 222}]
INSPECT = {
    "revision_sha": SHA,
    "private": False,
    "gated": True,
    "license": "odc-by",
    "viewer": True,
    "splits": SPLITS,
}
PREVIEW = {
    "columns": [
        {"name": "translation_en", "type": "string"},
        {"name": "label", "type": "class_label"},
    ],
    "rows": [{"translation_en": "water", "label": "pos"}],
}


def run(name, *args):
    worker.app.loader.import_default_modules()
    return worker.app.tasks[name](*args)


class ResultTests(HubCase):
    def test_both_handlers_are_tasks_of_the_hub_worker_only(self):
        from shoonya_backend.celery import celery_app

        worker.app.loader.import_default_modules()
        celery_app.finalize()
        for name in ("hub.tasks.inspect_ready", "hub.tasks.preview_ready"):
            self.assertIn(name, worker.app.tasks)
            self.assertNotIn(name, celery_app.tasks)

    def test_inspect_result_ends_the_job(self):
        for state in ("queued", "running"):
            job = self.make_job(kind="inspect", state=state)
            run("hub.tasks.inspect_ready", job.pk, INSPECT)
            job.refresh_from_db()
            self.assertEqual(job.state, "done")
            self.assertEqual(job.inspect_json, INSPECT)
            self.assertEqual(job.revision_sha, SHA)
            self.assertEqual(job.source_license, "odc-by")
            self.assertTrue(job.gated)
            self.assertIsNotNone(job.finished_at)

    def test_no_licence_is_stored_as_empty(self):
        job = self.make_job(kind="inspect")
        run("hub.tasks.inspect_ready", job.pk, dict(INSPECT, license=None))
        job.refresh_from_db()
        self.assertEqual((job.state, job.source_license), ("done", ""))

    def test_preview_result_ends_the_job(self):
        job = self.make_job(kind="preview", revision_sha=SHA)
        run("hub.tasks.preview_ready", job.pk, PREVIEW)
        job.refresh_from_db()
        self.assertEqual((job.state, job.preview_json), ("done", PREVIEW))
        self.assertIsNotNone(job.finished_at)
        # what an inspect would set is left alone
        self.assertEqual(job.revision_sha, SHA)

    def test_a_result_for_a_finished_job_is_ignored(self):
        for state in ("done", "failed", "cancelled"):
            job = self.make_job(kind="inspect", state=state)
            before = HubImportJob.objects.filter(pk=job.pk).values().get()
            run("hub.tasks.inspect_ready", job.pk, INSPECT)
            self.assertEqual(
                HubImportJob.objects.filter(pk=job.pk).values().get(), before
            )

    def test_a_result_of_another_kind_is_ignored(self):
        for kind, name, result in (
            ("preview", "inspect_ready", INSPECT),
            ("import", "inspect_ready", INSPECT),
            ("inspect", "preview_ready", PREVIEW),
            ("import", "preview_ready", PREVIEW),
        ):
            job = self.make_job(kind=kind, state="running")
            run("hub.tasks." + name, job.pk, result)
            job.refresh_from_db()
            self.assertEqual(job.state, "running")
            self.assertIsNone(job.inspect_json)
            self.assertIsNone(job.preview_json)
            job.delete()

    def test_an_unknown_job_is_ignored(self):
        run("hub.tasks.inspect_ready", 999999, INSPECT)
        run("hub.tasks.preview_ready", 2**62, PREVIEW)
        run("hub.tasks.preview_ready", 10**30, PREVIEW)
        self.assertEqual(HubImportJob.objects.count(), 0)

    def test_a_result_after_a_cancel_request_is_not_kept(self):
        for kind, result in (("inspect", INSPECT), ("preview", PREVIEW)):
            job = self.make_job(kind=kind, state="cancel_requested")
            run("hub.tasks.%s_ready" % kind, job.pk, result)
            job.refresh_from_db()
            self.assertEqual(job.state, "cancelled")
            self.assertIsNone(job.inspect_json)
            self.assertIsNone(job.preview_json)
            self.assertIsNotNone(job.finished_at)

    def test_a_job_whose_dataset_is_gone_is_cancelled(self):
        job = self.make_job(kind="preview")
        HubImportJob.objects.filter(pk=job.pk).update(dataset_instance=None)
        run("hub.tasks.preview_ready", job.pk, PREVIEW)
        job.refresh_from_db()
        self.assertEqual((job.state, job.preview_json), ("cancelled", None))
        self.assertIsNotNone(job.finished_at)

    def test_a_commit_other_than_the_one_asked_for_fails_the_job(self):
        job = self.make_job(kind="inspect", revision_requested="b" * 40)
        run("hub.tasks.inspect_ready", job.pk, INSPECT)
        job.refresh_from_db()
        self.assertEqual((job.state, job.revision_sha), ("failed", ""))
        self.assertIsNone(job.inspect_json)
        self.assertTrue(job.error_message)
        self.assertIsNotNone(job.finished_at)

    def test_what_postgres_cannot_store_is_replaced_in_an_inspect(self):
        job = self.make_job(kind="inspect")
        hostile = dict(
            INSPECT,
            license="a\x00b\ud800",
            splits=SPLITS + [{"config": "c\ud800", "split": "train", "num_rows": 1}],
        )
        run("hub.tasks.inspect_ready", job.pk, hostile)
        job.refresh_from_db()
        self.assertEqual(job.source_license, "a�b�")
        # a split with such a name can never be asked for
        self.assertEqual(job.inspect_json["splits"], SPLITS)

    def test_what_postgres_cannot_store_is_replaced_in_a_preview(self):
        job = self.make_job(kind="preview")
        hostile = {
            "columns": [{"name": "a\ud800", "type": "s\ud800"}],
            "rows": [
                {"a\ud800": "n\x00ul\ud800", "no\x00t a column": "x"},
                {"a\ud800": float("nan")},
                {"a\ud800": float("inf")},
            ],
        }
        run("hub.tasks.preview_ready", job.pk, hostile)
        job.refresh_from_db()
        self.assertEqual(job.state, "done")
        self.assertEqual(job.preview_json["columns"], [{"name": "a�", "type": "s�"}])
        self.assertEqual(
            job.preview_json["rows"], [{"a�": "n�ul�"}, {"a�": None}, {"a�": None}]
        )

    def test_a_message_the_contract_refuses_changes_nothing(self):
        from hub import contract

        job = self.make_job(kind="preview")
        with self.assertRaises(contract.ContractError):
            run("hub.tasks.preview_ready", job.pk, dict(PREVIEW, extra=1))
        job.refresh_from_db()
        self.assertEqual(job.state, "queued")

    def test_check_then_preview_through_the_routes(self):
        """What the wizard does: the result of the check is what allows the preview."""
        client = self.client_for(self.owner)
        check = client.post(
            URL,
            {"dataset_instance_id": self.ds.pk, "kind": "inspect", "repo_id": REPO},
            format="json",
        )
        self.assertEqual(check.status_code, 201, check.content)
        run("hub.tasks.inspect_ready", check.json()["id"], INSPECT)
        preview = client.post(
            URL,
            {
                "dataset_instance_id": self.ds.pk,
                "kind": "preview",
                "repo_id": REPO,
                "config": "trp_Latn",
                "split": "train",
            },
            format="json",
        )
        self.assertEqual(preview.status_code, 201, preview.content)
        run("hub.tasks.preview_ready", preview.json()["id"], PREVIEW)
        shown = client.get("%s%d/" % (URL, preview.json()["id"])).json()
        self.assertEqual(shown["state"], "done")
        self.assertEqual(shown["preview"], PREVIEW)
        self.assertEqual(shown["source_license"], "odc-by")
        self.assertEqual(broker.send.call_count, 2)

    def test_a_commit_asked_for_in_capitals_is_kept_in_small_letters(self):
        body = {
            "dataset_instance_id": self.ds.pk,
            "kind": "inspect",
            "repo_id": REPO,
            "revision": SHA.upper(),
        }
        made = self.client_for(self.owner).post(URL, body, format="json")
        self.assertEqual(made.status_code, 201, made.content)
        self.assertEqual(made.json()["revision"], SHA)
        self.assertEqual(broker.send.call_args[0][1][0]["revision"], SHA)
        run("hub.tasks.inspect_ready", made.json()["id"], INSPECT)
        job = HubImportJob.objects.get(pk=made.json()["id"])
        self.assertEqual((job.state, job.revision_sha), ("done", SHA))

    def test_partial_splits_are_stored_as_flagged(self):
        splits = [dict(SPLITS[0], partial=True, estimated_num_rows=5000)]
        job = self.make_job(kind="inspect")
        run("hub.tasks.inspect_ready", job.pk, dict(INSPECT, splits=splits))
        job.refresh_from_db()
        self.assertEqual(job.inspect_json["splits"], splits)
