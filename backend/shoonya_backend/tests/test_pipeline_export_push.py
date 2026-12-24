"""P5-3a: the Django side of a push (``hub.export_push``, ``manage.py hub_push``): what is checked before a built
export goes to hub-io, the dataset card, the message, and what hub-io's answers do.

Nothing reaches Hugging Face, and no token exists on this side: the messages to hub-io and ``celery-hub`` are patched
and the handlers are called directly. hub-io's own half is tested in ``hubio/tests/test_export_push.py``.
"""

import datetime
import hashlib
import io
import json
import os
import shutil
from unittest import mock

import yaml
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.utils import timezone

from dataset.models import DocumentRecord
from hub import broker, contract, export_jobs, export_push, import_tasks
from hub import tasks as hub_tasks
from hub.models import ContributionExclusion, HubExportJob, HubImportJob
from hub.worker import MAINTENANCE, HubOff, app
from projects.models import Project

from .test_pipeline_export_jobs import NAMESPACE, ExportRouteCase

COMMIT = "a" * 40


class PushCase(ExportRouteCase):
    def setUp(self):
        super().setUp()
        self.done(0)
        sender = mock.patch.object(broker, "send")
        self.to_hubio = sender.start()
        self.addCleanup(sender.stop)

    def requested(self, job=None, user=None):
        job = job or self.built()
        self.assertEqual(job.state, HubExportJob.BUILT, job.error_message)
        with self.captureOnCommitCallbacks(execute=True):
            export_push.request_push(job.pk, user or self.owner)
        job.refresh_from_db()
        return job

    def sent(self, job=None):
        """A job whose push has left for hub-io, and the message."""
        job = self.requested(job)
        self.to_hubio.reset_mock()
        hub_tasks.push_exports()
        job.refresh_from_db()
        self.to_hubio.assert_called_once()
        name, args = self.to_hubio.call_args[0]
        self.assertEqual(name, "hubio.push")
        contract.validate(name, args)
        return job, args[0]

    def result(self, job, commit=COMMIT):
        files = [{"path": "README.md", "sha256": "0" * 64, "bytes": 3}]
        return {"commit_sha": commit, "tag": "shoonya-export-%d" % job.version, "files": files}

    def pushed(self, job=None, commit=COMMIT):
        job, _ = self.sent(job)
        hub_tasks.export_pushed(job.pk, self.result(job, commit))
        job.refresh_from_db()
        self.assertEqual(job.state, HubExportJob.PUSHED)
        return job

    def refused(self, job, user=None, says=None):
        before = HubExportJob.objects.filter(pk=job.pk).values().get()
        self.send.reset_mock()
        self.to_hubio.reset_mock()
        with self.assertRaises(export_push.PushRefused) as caught:
            export_push.request_push(job.pk, user or self.owner)
        self.assertEqual(HubExportJob.objects.filter(pk=job.pk).values().get(), before)
        self.send.assert_not_called()
        self.to_hubio.assert_not_called()
        if says:
            self.assertIn(says, str(caught.exception))
        return str(caught.exception)

    def back_to_built(self, job, says):
        job.refresh_from_db()
        self.assertEqual(job.state, HubExportJob.BUILT)
        self.assertIn(says, job.error_message)
        return job


class RequestTests(PushCase):
    def test_the_owner_an_admin_and_a_superuser_may_ask(self):
        for user in (self.owner, self.admin_a, self.superuser):
            with self.subTest(user=user.email):
                job = self.requested(user=user)
                self.assertEqual(
                    (job.state, job.version, job.push_requested_by), (HubExportJob.PUSHING, 1, user)
                )
                self.assertIsNotNone(job.push_requested_at)
                self.send.assert_called_with("hub.tasks.push_exports")
                HubExportJob.objects.all().delete()
        self.to_hubio.assert_not_called()

    def test_others_may_not(self):
        job = self.built()
        for user in (self.manager, self.reviewer, self.annotator, self.checker, self.other_owner, self.admin_b):
            with self.subTest(user=user.email):
                self.refused(job, user)

    def test_only_a_built_export(self):
        job = self.built()
        for state in (HubExportJob.QUEUED, HubExportJob.BUILDING, HubExportJob.FAILED, HubExportJob.PUSHING,
                      HubExportJob.PUSHED):
            HubExportJob.objects.filter(pk=job.pk).update(state=state)
            with self.subTest(state=state):
                self.refused(job)

    def test_a_job_that_is_not_there(self):
        with self.assertRaises(export_push.PushRefused):
            export_push.request_push(999999, self.owner)

    def test_a_namespace_that_left_the_allow_list_is_refused(self):
        job = self.built()
        with override_settings(HUB_EXPORT_NAMESPACES=["second-space"]):
            self.refused(job, says="namespace")
        with override_settings(HUB_EXPORT_NAMESPACES=[]):
            self.refused(job)

    def test_someone_who_said_no_since_the_build(self):
        job = self.built()
        ContributionExclusion.objects.create(organization=self.org, user=self.reviewer)
        self.refused(job, says=export_jobs.STALE_EXCLUSION)

    def test_a_record_withdrawn_since_the_build(self):
        job = self.built()
        DocumentRecord.objects.filter(pk=self.records[0].pk).update(withdrawn_at=timezone.now())
        self.refused(job, says=export_jobs.STALE_WITHDRAWN)

    def test_files_that_are_kept_no_longer(self):
        job = self.built()
        HubExportJob.objects.filter(pk=job.pk).update(finished_at=timezone.now() - datetime.timedelta(days=8))
        self.refused(job, says="Build")

    def test_a_licence_the_rows_do_not_allow(self):
        job = self.built()
        manifest = job.manifest_json
        manifest["licensing"]["choices"] = ["cc-by-nc-4.0"]
        HubExportJob.objects.filter(pk=job.pk).update(manifest_json=manifest)
        self.refused(job, says="cc-by-4.0")

    def test_one_unfinished_export_per_organisation(self):
        job = self.built()
        self.queued(repo_name="second")
        self.refused(job, says="not finished")

    def test_a_broker_that_is_off_leaves_the_export_built(self):
        job = self.built()
        self.send.side_effect = HubOff("off")
        with self.assertRaises(export_push.PushRefused):
            export_push.request_push(job.pk, self.owner)
        job = self.back_to_built(job, export_push.NOT_STARTED)
        self.assertFalse(job.may_be_on_hub)

    def test_the_version_counts_per_repository_and_stays_on_a_retry(self):
        first = self.pushed()
        second, _ = self.sent()
        self.assertEqual((first.version, second.version), (1, 2))
        hub_tasks.export_failed(second.pk, second.push_attempt, "network", False)
        second.refresh_from_db()
        again = self.requested(second)
        self.assertEqual((again.version, again.error_message), (2, ""))
        hub_tasks.export_failed(again.pk, again.push_attempt, "network", False)
        self.assertEqual(self.requested(self.built(repo_name="elsewhere")).version, 1)


class SendTests(PushCase):
    def test_the_message_and_the_card(self):
        job, spec = self.sent()
        folder = export_jobs.folder(job)
        self.assertEqual(
            (spec["job_id"], spec["job_key"], spec["repo_id"], spec["version"], spec["community"]),
            (job.pk, job.job_key, NAMESPACE + "/keep-or-drop", 1, False),
        )
        self.assertNotIn("parent", spec)
        self.assertEqual(spec["unconfirmed"], [])
        deadline = timezone.now().timestamp() + export_push.PUSH_WITHIN.total_seconds()
        self.assertAlmostEqual(spec["not_after"], deadline, delta=30)
        self.assertEqual(
            sorted(spec["files"]), ["README.md", "export_manifest.json", "rows.jsonl", "schema.json"]
        )
        for name, entry in spec["files"].items():
            data = self.file_of(job, name)
            self.assertEqual(entry, {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}, name)
        card = self.file_of(job, "README.md").decode("utf-8")
        front = yaml.safe_load(card.split("---\n")[1])
        self.assertEqual(front["license"][0] if isinstance(front["license"], list) else front["license"], "cc-by-4.0")
        self.assertEqual(front["configs"][0]["data_files"][0]["path"], "data/train-*.parquet")
        self.assertIn("# Keep or drop", card)
        self.assertIsNotNone(job.push_sent_at)
        self.assertNotIn(job.job_key, card)

    def test_it_leaves_once(self):
        self.sent()
        self.to_hubio.reset_mock()
        hub_tasks.push_exports()
        self.to_hubio.assert_not_called()

    def test_written_answers_make_it_a_community_export(self):
        self.done(1, self.written_answer())
        job, spec = self.sent()
        self.assertTrue(spec["community"])
        front = yaml.safe_load(self.file_of(job, "README.md").decode("utf-8").split("---\n")[1])
        self.assertIn("extra_gated_prompt", front)

    def written_answer(self):
        from .test_pipeline_export_bundle import choice, typed

        return [choice("decision", "keep"), typed("fixed", "A better heading")]

    def test_the_next_version_names_the_last_commit_and_the_pushes_without_an_answer(self):
        self.pushed()
        second, spec = self.sent()
        self.assertEqual((spec["parent"], spec["unconfirmed"], spec["version"]), (COMMIT, [], 2))
        hub_tasks.export_failed(second.pk, second.push_attempt, "network", True)
        third, spec = self.sent()
        data = self.file_of(second, "export_manifest.json")
        second.refresh_from_db()
        lost = {"version": 2, "manifest_blob": second.manifest_blob_id}
        self.assertEqual((spec["parent"], spec["unconfirmed"], spec["version"]), (COMMIT, [lost], 3))
        self.assertEqual(second.manifest_blob_id, hashlib.sha1(b"blob %d\x00" % len(data) + data).hexdigest())

    def test_it_is_checked_again_when_it_leaves(self):
        job = self.requested()
        ContributionExclusion.objects.create(organization=self.org, user=self.reviewer)
        hub_tasks.push_exports()
        self.to_hubio.assert_not_called()
        self.back_to_built(job, export_jobs.STALE_EXCLUSION)

    def test_who_asked_may_no_longer(self):
        job = self.requested(user=self.admin_a)
        type(self.admin_a).objects.filter(pk=self.admin_a.pk).update(is_active=False)
        hub_tasks.push_exports()
        self.to_hubio.assert_not_called()
        self.back_to_built(job, "can no longer")

    def test_a_folder_that_is_gone(self):
        job = self.requested()
        shutil.rmtree(export_jobs.folder(job))
        hub_tasks.push_exports()
        self.to_hubio.assert_not_called()
        self.back_to_built(job, "Build")

    def test_files_that_were_changed_on_the_volume(self):
        for name in ("rows.jsonl", "schema.json", "export_manifest.json"):
            with self.subTest(name=name):
                HubExportJob.objects.all().delete()
                job = self.requested()
                path = os.path.join(export_jobs.folder(job), name)
                with open(path, "rb") as handle:
                    data = handle.read()
                os.unlink(path)
                with open(path, "wb") as handle:
                    handle.write(data.replace(b"1", b"2", 1) if b"1" in data else data[:-1] + b" ")
                hub_tasks.push_exports()
                self.to_hubio.assert_not_called()
                self.back_to_built(job, "Build")

    def test_a_link_in_place_of_a_file_is_not_followed(self):
        job = self.requested()
        path = os.path.join(export_jobs.folder(job), "rows.jsonl")
        outside = os.path.join(self.jobs_root, "outside")
        shutil.move(path, outside)
        os.symlink(outside, path)
        hub_tasks.push_exports()
        self.to_hubio.assert_not_called()
        self.back_to_built(job, "Build")

    def test_a_link_in_place_of_the_card_is_replaced_not_written_through(self):
        job = self.requested()
        outside = os.path.join(self.jobs_root, "outside")
        os.symlink(outside, os.path.join(export_jobs.folder(job), "README.md"))
        hub_tasks.push_exports()
        self.to_hubio.assert_called_once()
        self.assertFalse(os.path.exists(outside))
        self.assertFalse(os.path.islink(os.path.join(export_jobs.folder(job), "README.md")))

    def test_a_card_that_cannot_be_written(self):
        # no single ISO 639-3 code is certainly Halam's: the card names the language of every row or is not made
        HubExportJob.objects.all().delete()
        DocumentRecord.objects.filter(pk__in=[record.pk for record in self.records]).update(language="Halam")
        job = self.requested()
        hub_tasks.push_exports()
        self.to_hubio.assert_not_called()
        self.back_to_built(job, "language code")

    def test_a_message_that_cannot_leave(self):
        job = self.requested()
        self.to_hubio.side_effect = HubOff("off")
        hub_tasks.push_exports()
        job = self.back_to_built(job, export_push.NOT_STARTED)
        self.assertFalse(job.may_be_on_hub)

    def test_an_unforeseen_error_leaves_no_export_stuck_and_quotes_nothing(self):
        job = self.requested()
        with mock.patch.object(export_push.card, "render_card", side_effect=KeyError("what a record says")):
            with self.assertLogs("hub.export_push", "ERROR") as logs:
                hub_tasks.push_exports()
        self.back_to_built(job, export_push.NOT_PREPARED)
        self.assertNotIn("what a record says", " ".join(logs.output))


class AnswerTests(PushCase):
    def test_pushed(self):
        job, _ = self.sent()
        folder = export_jobs.folder(job)
        self.assertTrue(os.path.isdir(folder))
        hub_tasks.export_pushed(job.pk, self.result(job))
        job.refresh_from_db()
        self.assertEqual((job.state, job.commit_sha, job.may_be_on_hub), (HubExportJob.PUSHED, COMMIT, False))
        self.assertEqual(job.pushed_files, self.result(job)["files"])
        self.assertIsNotNone(job.pushed_at)
        self.assertFalse(os.path.exists(folder))
        data = self.detail(job)
        self.assertEqual(
            (data["state"], data["commit_sha"], data["tag"], data["files_until"]),
            ("pushed", COMMIT, "shoonya-export-1", None),
        )
        # a second answer changes nothing
        hub_tasks.export_pushed(job.pk, self.result(job, "b" * 40))
        hub_tasks.export_failed(job.pk, job.push_attempt, "network", True)
        job.refresh_from_db()
        self.assertEqual((job.state, job.commit_sha, job.may_be_on_hub), (HubExportJob.PUSHED, COMMIT, False))

    def test_an_answer_that_does_not_fit_is_ignored(self):
        job = self.built()
        hub_tasks.export_pushed(job.pk, {"commit_sha": COMMIT, "tag": "shoonya-export-1", "files": []})
        hub_tasks.export_pushed(10**30, {"commit_sha": COMMIT, "tag": "shoonya-export-1", "files": []})
        hub_tasks.export_failed(10**30, 1, "network", True)
        job.refresh_from_db()
        self.assertEqual(job.state, HubExportJob.BUILT)
        job, _ = self.sent(job)
        hub_tasks.export_pushed(job.pk, dict(self.result(job), tag="shoonya-export-9"))
        job.refresh_from_db()
        self.assertEqual(job.state, HubExportJob.PUSHING)

    def test_every_failure_has_its_own_words(self):
        codes = contract.load()["$defs"]["push_failure"]["enum"]
        self.assertEqual(set(codes), set(export_push.FAILURES))
        job = self.built()
        for code in codes:
            with self.subTest(code=code):
                job, _ = self.sent(job)
                hub_tasks.export_failed(job.pk, job.push_attempt, code, False)
                job = self.back_to_built(job, export_push.FAILURES[code])
                self.assertFalse(job.may_be_on_hub)
        self.assertEqual(export_jobs.files_until(job), job.finished_at + export_jobs.FILES_KEPT)

    def test_rows_that_may_be_on_the_hub_count_as_published(self):
        job, _ = self.sent()
        hub_tasks.export_failed(job.pk, job.push_attempt, "network", True)
        job = self.back_to_built(job, export_push.FAILURES["network"])
        self.assertTrue(job.may_be_on_hub)
        # a later failure that wrote nothing does not take that back
        job, _ = self.sent(job)
        hub_tasks.export_failed(job.pk, job.push_attempt, "expired", False)
        job.refresh_from_db()
        self.assertTrue(job.may_be_on_hub)
        # another version is compared with it
        DocumentRecord.objects.filter(pk=self.records[0].pk).update(withdrawn_at=timezone.now())
        self.done(1)
        later = self.built()
        self.assertEqual(export_jobs.changes_since_published(later)["rows_dropped"], 1)
        # and the repository stays with its project
        other = Project.objects.create(
            title="other", organization_id=self.org, workspace_id=self.ws_a, project_type="CustomAnnotation"
        )
        job.target.project = other
        job.target.save()
        response = self.post(body=self.body_for())
        self.assertEqual(response.status_code, 400)

    def test_a_pushed_export_still_says_why_it_may_not_be_published(self):
        job = self.pushed()
        self.assertEqual(export_jobs.stale(job), [])
        ContributionExclusion.objects.create(organization=self.org, user=self.reviewer)
        self.assertEqual(export_jobs.stale(job), [export_jobs.STALE_EXCLUSION])


class ReapTests(PushCase):
    def age(self, job, **fields):
        then = timezone.now() - datetime.timedelta(hours=25)
        HubExportJob.objects.filter(pk=job.pk).update(**{name: then for name in fields})

    def test_a_push_that_never_left(self):
        job = self.requested()
        import_tasks.reap_stale_jobs()
        job.refresh_from_db()
        self.assertEqual(job.state, HubExportJob.PUSHING)
        self.age(job, push_requested_at=True)
        import_tasks.reap_stale_jobs()
        job = self.back_to_built(job, export_push.NOT_STARTED)
        self.assertFalse(job.may_be_on_hub)

    def test_a_push_without_an_answer_may_be_on_the_hub_and_a_late_answer_counts(self):
        job, _ = self.sent()
        import_tasks.reap_stale_jobs()
        job.refresh_from_db()
        self.assertEqual(job.state, HubExportJob.PUSHING)
        self.age(job, push_requested_at=True, push_sent_at=True)
        import_tasks.reap_stale_jobs()
        job = self.back_to_built(job, export_push.NO_ANSWER)
        self.assertTrue(job.may_be_on_hub)
        hub_tasks.export_pushed(job.pk, self.result(job))
        job.refresh_from_db()
        self.assertEqual((job.state, job.may_be_on_hub, job.error_message), (HubExportJob.PUSHED, False, ""))

    def test_the_folder_of_a_push_is_kept(self):
        job, _ = self.sent()
        HubExportJob.objects.filter(pk=job.pk).update(finished_at=timezone.now() - datetime.timedelta(days=8))
        self.assertEqual(export_jobs.folders_to_keep([job.job_key]), {job.job_key})
        self.assertIn(job.job_key, export_jobs.folders_in_use())


class OlderBuildTests(PushCase):
    def test_a_build_older_than_what_reached_the_hub_is_not_pushed(self):
        older = self.built()
        self.pushed(self.built())
        for user in (self.owner, self.admin_a, self.superuser):
            with self.subTest(user=user.email):
                self.refused(older, user, says=export_push.NEWER_ON_HUB)

    def test_nor_older_than_one_that_may_have_reached_it(self):
        older = self.built()
        newer, _ = self.sent()
        hub_tasks.export_failed(newer.pk, newer.push_attempt, "network", True)
        self.to_hubio.reset_mock()
        self.refused(older, says=export_push.NEWER_ON_HUB)
        # the newer one itself is tried again, and a later build goes on top
        self.requested(HubExportJob.objects.get(pk=newer.pk))

    def test_a_newer_one_that_wrote_nothing_stands_in_no_ones_way(self):
        older = self.built()
        newer, _ = self.sent()
        hub_tasks.export_failed(newer.pk, newer.push_attempt, "repo_public", False)
        self.assertEqual(self.requested(older).state, HubExportJob.PUSHING)

    def test_it_is_asked_again_when_the_push_leaves(self):
        older = self.requested()
        HubExportJob.objects.create(
            organization=self.org, target=older.target, project=older.project, state=HubExportJob.PUSHED
        )
        hub_tasks.push_exports()
        self.to_hubio.assert_not_called()
        self.back_to_built(older, export_push.NEWER_ON_HUB)


class AttemptTests(PushCase):
    def test_the_answer_of_an_earlier_attempt_does_not_end_the_next(self):
        first, spec = self.sent()
        self.assertEqual((spec["attempt"], first.push_attempt), (1, 1))
        hub_tasks.export_failed(first.pk, 1, "network", False)
        first.refresh_from_db()
        second, spec = self.sent(first)
        self.assertEqual((spec["attempt"], second.version), (2, 1))
        hub_tasks.export_failed(second.pk, 1, "expired", False)
        second.refresh_from_db()
        self.assertEqual((second.state, second.error_message, second.may_be_on_hub), (HubExportJob.PUSHING, "", False))
        # but what it says about the Hub is kept
        hub_tasks.export_failed(second.pk, 1, "network", True)
        second.refresh_from_db()
        self.assertEqual((second.state, second.may_be_on_hub), (HubExportJob.PUSHING, True))
        hub_tasks.export_failed(second.pk, 2, "expired", False)
        self.back_to_built(second, export_push.FAILURES["expired"])


class HeartbeatTests(PushCase):
    def test_an_import_waits_its_turn_behind_a_push(self):
        job, _ = self.sent()
        then = timezone.now() - datetime.timedelta(minutes=30)
        waiting = HubImportJob.objects.create(
            organization=self.org, dataset_instance=self.ds, kind=HubImportJob.INSPECT, repo_id="org/name",
            state=HubImportJob.QUEUED,
        )
        HubImportJob.objects.filter(pk=waiting.pk).update(created_at=then)
        hub_tasks.export_heartbeat(job.pk)
        import_tasks.reap_stale_jobs()
        waiting.refresh_from_db()
        self.assertEqual((waiting.state, waiting.progress_json), (HubImportJob.QUEUED, {}))

    def test_only_a_push_that_is_waited_for_has_a_heartbeat(self):
        job = self.built()
        hub_tasks.export_heartbeat(job.pk)
        hub_tasks.export_heartbeat(10**30)
        job.refresh_from_db()
        self.assertIsNone(job.push_heartbeat_at)
        job, _ = self.sent(job)
        hub_tasks.export_heartbeat(job.pk)
        job.refresh_from_db()
        self.assertIsNotNone(job.push_heartbeat_at)


class WorkerTests(PushCase):
    def test_the_hub_worker_runs_the_push(self):
        self.assertIn("hub.tasks.push_exports", MAINTENANCE)
        for name in ("hub.tasks.push_exports", "hub.tasks.export_pushed", "hub.tasks.export_failed",
                     "hub.tasks.export_heartbeat"):
            self.assertIn(name, app.tasks)
        self.assertIn("hub.tasks.push_exports", [entry["task"] for entry in app.conf.beat_schedule.values()])


class CommandTests(PushCase):
    def run_push(self, job, user, hub_answers=None):
        """``hub_push``, with ``celery-hub`` and hub-io run while it waits."""

        def celery_hub(*args):
            hub_tasks.push_exports()
            if hub_answers:
                hub_answers()

        out = io.StringIO()
        with mock.patch("time.sleep", celery_hub):
            call_command("hub_push", str(job.pk), "--as-user", str(user.pk), "--timeout", "30", stdout=out)
        return out.getvalue()

    def test_it_pushes_and_says_where(self):
        job = self.built()

        def answer():
            job.refresh_from_db()
            hub_tasks.export_pushed(job.pk, self.result(job))

        said = self.run_push(job, self.owner, answer)
        for part in (NAMESPACE + "/keep-or-drop", COMMIT, "shoonya-export-1", "private"):
            self.assertIn(part, said)

    def test_it_says_what_went_wrong(self):
        job = self.built()

        def answer():
            job.refresh_from_db()
            hub_tasks.export_failed(job.pk, job.push_attempt, "repo_public", False)

        with self.assertRaisesMessage(CommandError, export_push.FAILURES["repo_public"]):
            self.run_push(job, self.owner, answer)
        with self.assertRaises(CommandError):
            self.run_push(job, self.manager)
        with self.assertRaises(CommandError):
            call_command("hub_push", str(job.pk), "--as-user", "999999")
