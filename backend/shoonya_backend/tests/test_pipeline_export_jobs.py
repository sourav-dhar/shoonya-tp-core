"""P5-1b: the routes of a Hugging Face export and of the exclusion list, the build in ``celery-hub``, and what
happens to its jobs and folders (``hub.export_views``, ``hub.export_jobs``; owner decisions D3, D4, D5).

  route                                     who
  ----------------------------------------  ---------------------------------------------------------------------------
  POST /hub/exports/                        organisation owner of the project's organisation, superuser.
  GET  /hub/exports/<id>/private_copy/      Everybody else: 403. Another organisation's owner: 404
  GET  /hub/exports/?project_id=            organisation owner and Admin, superuser. Everybody else: 403.
  GET  /hub/exports/<id>/                   An owner or Admin of another organisation: 404
  GET  /hub/exports/options/?project_id=
  GET, POST /hub/exclusions/                the same
  DELETE /hub/exclusions/<id>/

Nothing reaches Hugging Face: the message that wakes the worker is patched, and the build is called directly.
"""

import datetime
import gzip
import json
import os
import shutil
import tempfile
from unittest import mock

from django.contrib import admin
from django.test import RequestFactory, override_settings
from django.utils import timezone

from dataset.models import DocumentRecord
from hub import broker, export_bundle, export_jobs, jobfiles, lifecycle
from hub import tasks as hub_tasks
from hub.models import (
    ConsentAttestation,
    ContributionExclusion,
    HubExportJob,
    HubExportPrivateCopy,
    HubExportTarget,
    HubImportJob,
)
from projects.models import Project

from .test_pipeline_export_bundle import BundleCase, choice, typed

URL = "/hub/exports/"
EXCLUSIONS = "/hub/exclusions/"
OPTIONS_URL = URL + "options/"
NAMESPACE = "test-space"


class ExportRouteCase(BundleCase):
    def setUp(self):
        super().setUp()
        self.jobs_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.jobs_root, ignore_errors=True)
        setting = override_settings(HUB_JOBS_DIR=self.jobs_root, HUB_EXPORT_NAMESPACES=[NAMESPACE, "second-space"])
        setting.enable()
        self.addCleanup(setting.disable)
        sender = mock.patch.object(broker, "send_to_worker")
        self.send = sender.start()
        self.addCleanup(sender.stop)
        self.admin_b = self.make_user("admin@b.test", self.admin_a.role, org=self.other_org)

    def body_for(self, **changes):
        body = {
            "project_id": self.project.pk,
            "repo_name": "keep-or-drop",
            "consent": {"confirmed": True, "statement_version": export_bundle.CONSENT_VERSION},
            "options": {},
        }
        body.update(changes)
        return body

    def post(self, user=None, body=None, url=URL):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client_for(user or self.owner).post(
                url, self.body_for() if body is None else body, format="json"
            )

    def get(self, url, user=None):
        return self.client_for(user or self.owner).get(url)

    def queued(self, user=None, **changes):
        response = self.post(user, self.body_for(**changes))
        self.assertEqual(response.status_code, 201, response.content[:600])
        return HubExportJob.objects.get(pk=response.json()["id"])

    def built(self, user=None, **changes):
        job = self.queued(user, **changes)
        hub_tasks.build_exports()
        job.refresh_from_db()
        return job

    def detail(self, job, user=None):
        response = self.get("%s%d/" % (URL, job.pk), user)
        self.assertEqual(response.status_code, 200, response.content[:600])
        return response.json()

    def file_of(self, job, name):
        with open(os.path.join(export_jobs.folder(job), name), "rb") as handle:
            return handle.read()

    def rows_of(self, job):
        return self.rows({"rows.jsonl": self.file_of(job, "rows.jsonl")})

    def publish(self, job):
        """What P5-3 will do: the version is on the Hub."""
        HubExportJob.objects.filter(pk=job.pk).update(state=HubExportJob.PUSHED)


class RoleTests(ExportRouteCase):
    def setUp(self):
        super().setUp()
        self.done(0)

    def test_only_the_owner_starts_a_build(self):
        refused = (self.annotator, self.reviewer, self.checker, self.manager, self.admin_a)
        for user in refused:
            with self.subTest(user=user.email):
                self.assertEqual(self.post(user).status_code, 403)
        self.assertEqual(self.client_for().post(URL, self.body_for(), format="json").status_code, 401)
        self.assertFalse(HubExportJob.objects.exists())
        self.assertFalse(HubExportTarget.objects.exists())
        self.send.assert_not_called()

    def test_the_owner_and_a_superuser_start_one(self):
        self.queued(self.superuser)
        HubExportJob.objects.all().delete()
        job = self.queued(self.owner)
        self.assertEqual(job.state, HubExportJob.QUEUED)
        self.assertEqual(job.target.repo_id, NAMESPACE + "/keep-or-drop")
        self.send.assert_called_with("hub.tasks.build_exports")

    def test_another_organisation_finds_nothing(self):
        job = self.built()
        for user in (self.other_owner, self.admin_b):
            with self.subTest(user=user.email):
                self.assertEqual(self.get("%s%d/" % (URL, job.pk), user).status_code, 404)
                self.assertEqual(self.get("%s?project_id=%d" % (URL, self.project.pk), user).status_code, 404)
                self.assertEqual(self.get("%s?project_id=%d" % (OPTIONS_URL, self.project.pk), user).status_code, 404)
        self.assertEqual(self.post(self.other_owner).status_code, 404)
        self.assertEqual(self.get("%s%d/private_copy/" % (URL, job.pk), self.other_owner).status_code, 404)
        self.assertEqual(HubExportJob.objects.count(), 1)

    def test_reading_is_for_the_owner_and_admins(self):
        job = self.built()
        urls = (
            "%s%d/" % (URL, job.pk),
            "%s?project_id=%d" % (URL, self.project.pk),
            "%s?project_id=%d" % (OPTIONS_URL, self.project.pk),
        )
        for url in urls:
            with self.subTest(url=url):
                for user in (self.owner, self.admin_a, self.superuser):
                    self.assertEqual(self.get(url, user).status_code, 200, user.email)
                for user in (self.annotator, self.reviewer, self.checker, self.manager):
                    self.assertEqual(self.get(url, user).status_code, 403, user.email)

    def test_the_private_copy_is_the_owners_alone(self):
        job = self.built()
        url = "%s%d/private_copy/" % (URL, job.pk)
        for user in (self.annotator, self.reviewer, self.checker, self.manager, self.admin_a):
            self.assertEqual(self.get(url, user).status_code, 403, user.email)
        response = self.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertIn("attachment", response["Content-Disposition"])
        lines = gzip.decompress(response.content).decode("utf-8").splitlines()
        (line,) = [json.loads(entry) for entry in lines]
        self.assertEqual(line["annotated_by"], "Zelenka Zorkul")


class PayloadTests(ExportRouteCase):
    def setUp(self):
        super().setUp()
        self.done(0)

    def refused(self, body, code=400):
        response = self.post(body=body)
        self.assertEqual(response.status_code, code, (body, response.content[:300]))
        self.assertFalse(HubExportJob.objects.exists())
        return response.json()

    def test_keys_are_strict(self):
        self.refused(self.body_for(extra=1))
        self.refused(self.body_for(options={"extra": 1}))
        self.refused(self.body_for(options=[]))
        self.refused(self.body_for(consent={"confirmed": True, "statement_version": 1, "extra": 1}))
        for key in ("project_id", "repo_name", "consent"):
            body = self.body_for()
            del body[key]
            self.refused(body, 404 if key == "project_id" else 400)

    def test_the_consent_must_be_confirmed_for_the_text_that_is_shown(self):
        for consent in (
            {"confirmed": False, "statement_version": 1},
            {"confirmed": 1, "statement_version": 1},
            {"confirmed": True, "statement_version": 2},
            {"confirmed": True},
            True,
        ):
            with self.subTest(consent=consent):
                self.refused(self.body_for(consent=consent))

    def test_the_repository_name(self):
        for name in ("", "a/b", "../x", "-a", "a--b", "a..b", "a.git", "a.", "a b", "x" * 97, 7):
            with self.subTest(name=name):
                self.refused(self.body_for(repo_name=name))

    def test_the_namespace_comes_from_the_settings(self):
        self.refused(self.body_for(namespace="someone-else"))
        self.assertEqual(self.queued(namespace="second-space").target.repo_id, "second-space/keep-or-drop")

    def test_without_a_namespace_there_is_no_export(self):
        with override_settings(HUB_EXPORT_NAMESPACES=[]):
            self.refused(self.body_for(), 503)

    def test_types_of_the_options(self):
        for options in (
            {"annotator_codes": "yes"},
            {"remove_contacts": 0},
            {"community_texts": None},
            {"leave_out_guidance": "false"},
            {"leave_out_fields": "text"},
            {"leave_out_fields": [1]},
            {"leave_out_fields": ["no_such_field"]},
            {"credit_names": "a name"},
            {"credit_names": ["someone@example.test"]},
            {"license": "mit"},
            {"license": 3},
        ):
            with self.subTest(options=options):
                self.refused(self.body_for(options=options))

    def test_only_custom_projects(self):
        Project.objects.filter(pk=self.project.pk).update(project_type="MonolingualTranslation")
        self.refused(self.body_for())

    def test_a_repository_name_belongs_to_one_organisation_and_one_published_project(self):
        other = Project.objects.create(
            title="other", organization_id=self.org, workspace_id=self.ws_a, project_type="CustomAnnotation"
        )
        HubExportTarget.objects.create(
            organization=self.other_org, repo_id=NAMESPACE + "/Theirs", repo_key=(NAMESPACE + "/theirs"),
            pseudonym_secret=b"x" * 32,
        )
        self.refused(self.body_for(repo_name="theirs"))
        job = self.built()
        self.publish(job)
        target = job.target
        HubExportTarget.objects.filter(pk=target.pk).update(project=other)
        response = self.post(body=self.body_for(repo_name="Keep-Or-Drop"))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(HubExportJob.objects.count(), 1)

    def test_a_name_that_never_reached_the_hub_can_be_used_by_another_project(self):
        other = Project.objects.create(
            title="other", organization_id=self.org, workspace_id=self.ws_a, project_type="CustomAnnotation"
        )
        target = HubExportTarget.objects.create(
            organization=self.org, project=other, repo_id=NAMESPACE + "/keep-or-drop",
            repo_key=NAMESPACE + "/keep-or-drop", pseudonym_secret=b"y" * 32,
        )
        job = self.queued()
        target.refresh_from_db()
        self.assertEqual((job.target_id, target.project_id), (target.pk, self.project.pk))

    def test_one_build_at_a_time_per_organisation(self):
        self.queued()
        response = self.post(body=self.body_for(repo_name="second"))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(HubExportJob.objects.count(), 1)

    def test_a_broker_that_is_off_fails_the_job(self):
        from hub.worker import HubOff

        self.send.side_effect = HubOff("off")
        response = self.post()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(HubExportJob.objects.get().state, HubExportJob.FAILED)


class BuildTests(ExportRouteCase):
    def test_private_by_default_with_no_identity_and_the_consent_recorded(self):
        self.done(0)
        job = self.built()
        self.assertEqual(job.state, HubExportJob.BUILT, job.error_message)
        self.assertEqual(sorted(os.listdir(export_jobs.folder(job))), sorted(
            ["rows.jsonl", "schema.json", "export_manifest.json"]))
        (row,) = self.rows_of(job)
        self.assertNotIn("annotated_by", row)
        attestation = ConsentAttestation.objects.get(export_job=job)
        self.assertEqual(
            (attestation.attested_by, attestation.attested_by_user_id, attestation.text_version, attestation.text),
            (self.owner, self.owner.pk, export_bundle.CONSENT_VERSION, export_bundle.CONSENT_STATEMENT),
        )
        self.assertIsNotNone(attestation.attested_at)

        data = self.detail(job)
        self.assertEqual(data["state"], "built")
        self.assertEqual(data["repo_id"], NAMESPACE + "/keep-or-drop")
        self.assertEqual(data["consent"]["confirmed_by_id"], self.owner.pk)
        self.assertEqual(data["report"]["rows"], 1)
        self.assertIn({"where": "title", "text": "Keep or drop"}, data["report"]["form_text"])
        self.assertEqual(data["report"]["licensing"]["license"], "cc-by-4.0")
        self.assertEqual(data["manifest"]["licensing"], data["report"]["licensing"])
        self.assertIsNone(data["changes_since_published"])
        self.assertEqual(data["stale"], [])
        self.assertTrue(data["has_private_copy"])
        self.assertIsNotNone(data["files_until"])
        self.assertNotIn(job.job_key, json.dumps(data))
        self.assertNotIn("record_ids", json.dumps(data))

    def test_codes_when_asked_and_stable_record_ids_per_repository(self):
        record = self.records[1]
        DocumentRecord.objects.filter(pk=record.pk).update(external_id="not-shown-%d" % record.pk)
        self.done(1)
        first = self.built(options={"annotator_codes": True})
        second = self.built()
        third = self.built(repo_name="elsewhere")
        (one,), (two,), (three,) = (self.rows_of(job) for job in (first, second, third))
        self.assertEqual(one["annotated_by"], "annotator_01")
        self.assertEqual(one["record_id"], two["record_id"])
        self.assertNotEqual(one["record_id"], three["record_id"])
        self.assertTrue(one["record_id"].startswith("r_"))

    def test_a_licence_the_sources_do_not_allow_fails_the_build(self):
        DocumentRecord.objects.filter(pk=self.records[0].pk).update(
            source_json=dict(self.records[0].source_json, license="cc-by-nc-4.0")
        )
        self.done(0)
        job = self.built(options={"license": "cc-by-4.0"})
        self.assertEqual(job.state, HubExportJob.FAILED)
        self.assertIn("cc-by-4.0", job.error_message)
        self.assertFalse(os.path.exists(export_jobs.folder(job)))
        self.assertFalse(HubExportPrivateCopy.objects.exists())

    def test_nothing_finished_fails_with_the_reason(self):
        job = self.built()
        self.assertEqual(job.state, HubExportJob.FAILED)
        self.assertIn("No finished task", job.error_message)

    def test_an_owner_who_is_no_longer_one_builds_nothing(self):
        self.done(0)
        for change in ({"role": self.manager.role}, {"is_active": False}):
            job = self.queued()
            type(self.owner).objects.filter(pk=self.owner.pk).update(**change)
            hub_tasks.build_exports()
            job.refresh_from_db()
            self.assertEqual(job.state, HubExportJob.FAILED, change)
            type(self.owner).objects.filter(pk=self.owner.pk).update(role=self.owner.role, is_active=True)

    def test_a_project_that_was_deleted_builds_nothing(self):
        self.done(0)
        job = self.queued()
        Project.objects.filter(pk=self.project.pk).delete()
        hub_tasks.build_exports()
        job.refresh_from_db()
        self.assertEqual(job.state, HubExportJob.FAILED)

    def test_an_unexpected_error_leaves_no_files_and_no_text_of_it(self):
        self.done(0)
        with mock.patch.object(export_bundle, "_public_form", side_effect=RuntimeError("secret detail")):
            job = self.built()
        self.assertEqual(job.state, HubExportJob.FAILED)
        self.assertNotIn("secret", job.error_message)
        self.assertEqual(os.listdir(self.jobs_root), [])

    def test_each_run_builds_one_job_and_an_empty_queue_is_fine(self):
        hub_tasks.build_exports()
        self.done(0)
        job = self.queued()
        hub_tasks.build_exports()
        hub_tasks.build_exports()
        job.refresh_from_db()
        self.assertEqual(job.state, HubExportJob.BUILT)

    def test_the_task_is_one_of_the_hub_worker_without_arguments(self):
        from hub import worker

        self.assertIn("hub.tasks.build_exports", worker.MAINTENANCE)
        task = worker.app.tasks["hub.tasks.build_exports"]
        with self.assertRaises(Exception):
            task(1)
        self.assertIn(
            "hub.tasks.build_exports", [entry["task"] for entry in worker.app.conf.beat_schedule.values()]
        )


class VersionTests(ExportRouteCase):
    def test_rows_and_credits_that_an_earlier_published_version_holds_are_warned_about(self):
        self.done(0)
        self.done(1, user=self.reviewer)
        first = self.built(options={"credit_names": ["Amar Debbarma", "Bina Reang"]})
        self.publish(first)
        DocumentRecord.objects.filter(pk=self.records[1].pk).update(withdrawn_at=timezone.now())
        second = self.built(options={"credit_names": ["Bina Reang"]})
        data = self.detail(second)
        self.assertEqual(data["changes_since_published"], {"rows_dropped": 1, "credits_dropped": ["Amar Debbarma"]})
        warnings = " ".join(data["report"]["warnings"])
        self.assertIn("1 row", warnings)
        self.assertIn("Amar Debbarma", warnings)

    def test_a_version_that_was_never_published_is_not_compared(self):
        self.done(0)
        self.done(1)
        self.built()
        DocumentRecord.objects.filter(pk=self.records[1].pk).update(withdrawn_at=timezone.now())
        self.assertIsNone(self.detail(self.built())["changes_since_published"])

    def test_every_published_version_counts_not_only_the_last(self):
        self.done(0)
        self.done(1)
        self.publish(self.built())
        DocumentRecord.objects.filter(pk=self.records[1].pk).update(withdrawn_at=timezone.now())
        self.publish(self.built())
        self.assertEqual(self.detail(self.built())["changes_since_published"]["rows_dropped"], 1)

    def test_a_build_is_stale_when_someone_said_no_since(self):
        self.done(0)
        job = self.built()
        self.assertEqual(export_jobs.stale(job), [])
        self.exclude(self.reviewer)
        self.assertEqual(len(export_jobs.stale(job)), 1)
        self.assertEqual(len(self.detail(job)["stale"]), 1)

    def test_an_older_build_is_compared_with_what_was_published_after_it_was_asked_for(self):
        self.done(0)
        older = self.built()
        self.done(1)
        self.publish(self.built())
        self.assertEqual(self.detail(older)["changes_since_published"]["rows_dropped"], 1)

    def test_a_build_is_stale_when_a_record_of_it_was_withdrawn_since(self):
        self.done(0)
        job = self.built()
        DocumentRecord.objects.filter(pk=self.records[0].pk).update(withdrawn_at=timezone.now())
        self.assertEqual(len(export_jobs.stale(job)), 1)


class OptionsTests(ExportRouteCase):
    def options(self, query=""):
        response = self.get("%s?project_id=%d%s" % (OPTIONS_URL, self.project.pk, query))
        self.assertEqual(response.status_code, 200, response.content[:600])
        return response.json()

    def test_what_the_dialog_needs_before_a_build(self):
        self.done(0)
        self.exclude(self.reviewer)
        data = self.options()
        self.assertEqual(data["namespaces"], [NAMESPACE, "second-space"])
        self.assertEqual(
            data["consent"],
            {"statement_version": export_bundle.CONSENT_VERSION, "statement": export_bundle.CONSENT_STATEMENT},
        )
        self.assertEqual([field["name"] for field in data["fields"]], ["text", "heading", "contact", "doc"])
        self.assertEqual(data["finished_tasks"], 1)
        self.assertEqual(data["excluded_people"], 1)
        self.assertEqual(data["sources"], [{"repo_id": "HuggingFaceFW/fineweb-2", "license": "odc-by", "records": 1}])
        self.assertEqual(data["licensing"]["default"], "cc-by-4.0")
        self.assertEqual(data["repositories"], [])
        self.built()
        self.assertEqual(self.options()["repositories"], [NAMESPACE + "/keep-or-drop"])

    def test_the_licences_offered_are_those_of_the_build(self):
        self.done(0, [choice("decision", "keep"), typed("fixed", "A better heading")])
        offered = self.options()["licensing"]
        self.assertEqual(offered["choices"], ["cc-by-nc-4.0"])
        built = self.detail(self.built())["report"]["licensing"]
        self.assertEqual((built["choices"], built["visibility"]), (offered["choices"], offered["visibility"]))

    def test_own_texts_and_the_owners_word(self):
        DocumentRecord.objects.filter(pk=self.records[0].pk).update(source_json={"kind": "upload"})
        self.done(0)
        self.assertEqual(self.options()["licensing"]["choices"], [])
        self.assertEqual(self.options("&community_texts=true")["licensing"]["choices"], ["cc-by-nc-4.0"])


class ExclusionRouteTests(ExportRouteCase):
    def add(self, user=None, person=None, **extra):
        body = dict({"user_id": (person or self.annotator).pk}, **extra)
        return self.client_for(user or self.owner).post(EXCLUSIONS, body, format="json")

    def listed(self, user=None):
        response = self.get(EXCLUSIONS, user)
        self.assertEqual(response.status_code, 200, response.content[:400])
        data = response.json()
        return data["results"] if isinstance(data, dict) else data

    def test_owner_and_admin_see_add_and_remove(self):
        for actor in (self.owner, self.admin_a, self.superuser):
            with self.subTest(actor=actor.email):
                response = self.add(actor, reason="asked by phone")
                self.assertEqual(response.status_code, 201, response.content[:300])
                made = response.json()
                self.assertEqual(made["user"]["id"], self.annotator.pk)
                self.assertEqual(made["user"]["name"], "Zelenka Zorkul")
                self.assertEqual(made["reason"], "asked by phone")
                self.assertEqual(made["created_by"], actor.pk)
                self.assertEqual([entry["id"] for entry in self.listed(actor)], [made["id"]])
                again = self.add(actor)
                self.assertEqual((again.status_code, again.json()["id"]), (200, made["id"]))
                self.assertEqual(self.client_for(actor).delete("%s%d/" % (EXCLUSIONS, made["id"])).status_code, 204)
                self.assertFalse(ContributionExclusion.objects.exists())

    def test_nobody_else(self):
        entry = self.exclude(self.reviewer)
        for user in (self.annotator, self.reviewer, self.checker, self.manager):
            with self.subTest(user=user.email):
                self.assertEqual(self.get(EXCLUSIONS, user).status_code, 403)
                self.assertEqual(self.add(user).status_code, 403)
                self.assertEqual(self.client_for(user).delete("%s%d/" % (EXCLUSIONS, entry.pk)).status_code, 403)
        self.assertEqual(self.client_for().get(EXCLUSIONS).status_code, 401)
        self.assertEqual(list(ContributionExclusion.objects.all()), [entry])

    def test_the_list_is_the_organisations(self):
        entry = self.exclude(self.reviewer)
        for user in (self.other_owner, self.admin_b):
            with self.subTest(user=user.email):
                self.assertEqual(self.listed(user), [])
                self.assertEqual(self.client_for(user).delete("%s%d/" % (EXCLUSIONS, entry.pk)).status_code, 404)
                self.assertEqual(self.add(user, self.annotator).status_code, 404)
        self.assertEqual(self.add(self.owner, self.annotator_b).status_code, 404)
        self.assertEqual(list(ContributionExclusion.objects.all()), [entry])

    def test_a_person_who_left_the_organisation_can_still_be_excluded(self):
        self.done(0)
        type(self.annotator).objects.filter(pk=self.annotator.pk).update(organization=self.other_org)
        self.assertEqual(self.add().status_code, 201)

    def test_keys_are_strict(self):
        for body in ({}, {"user_id": "x"}, {"user_id": self.annotator.pk, "organization_id": self.other_org.pk},
                     {"user_id": self.annotator.pk, "reason": "x" * 501}, {"user_id": self.annotator.pk, "reason": 3},
                     {"user_id": self.annotator.pk, "reason": "a\x00b"}):
            with self.subTest(body=body):
                response = self.client_for(self.owner).post(EXCLUSIONS, body, format="json")
                self.assertIn(response.status_code, (400, 404))
        self.assertFalse(ContributionExclusion.objects.exists())


class LifecycleTests(ExportRouteCase):
    def age(self, job, **delta):
        then = timezone.now() - datetime.timedelta(**delta)
        HubExportJob.objects.filter(pk=job.pk).update(created_at=then, started_at=then, finished_at=then)

    def test_a_built_folder_is_kept_for_a_week(self):
        self.done(0)
        job = self.built()
        self.age(job, days=6)
        old = (timezone.now() - datetime.timedelta(days=6)).timestamp()
        os.utime(export_jobs.folder(job), (old, old))
        lifecycle.clean_folders()
        self.assertTrue(os.path.isdir(export_jobs.folder(job)))
        self.age(job, days=8)
        lifecycle.clean_folders()
        self.assertFalse(os.path.exists(export_jobs.folder(job)))

    def test_the_folder_of_a_running_build_survives_a_full_volume(self):
        self.done(0)
        job = self.queued()
        HubExportJob.objects.filter(pk=job.pk).update(state=HubExportJob.BUILDING, started_at=timezone.now())
        os.mkdir(export_jobs.folder(job))
        with mock.patch.object(jobfiles, "over_budget", return_value=True):
            lifecycle._keep_volume_in_budget()
        self.assertTrue(os.path.isdir(export_jobs.folder(job)))

    def test_a_build_that_died_does_not_block_the_next(self):
        self.done(0)
        job = self.queued()
        HubExportJob.objects.filter(pk=job.pk).update(
            state=HubExportJob.BUILDING, started_at=timezone.now() - datetime.timedelta(minutes=5)
        )
        export_jobs.reap()
        job.refresh_from_db()
        self.assertEqual(job.state, HubExportJob.BUILDING)
        HubExportJob.objects.filter(pk=job.pk).update(started_at=timezone.now() - datetime.timedelta(hours=2))
        export_jobs.reap()
        job.refresh_from_db()
        self.assertEqual(job.state, HubExportJob.FAILED)
        self.queued()

    def test_a_queued_job_that_nobody_built_in_a_day_fails(self):
        self.done(0)
        job = self.queued()
        self.age(job, hours=25)
        export_jobs.reap()
        job.refresh_from_db()
        self.assertEqual(job.state, HubExportJob.FAILED)

    def test_the_periodic_task_reaps_exports_too(self):
        from hub import import_tasks

        self.done(0)
        job = self.queued()
        self.age(job, hours=25)
        import_tasks.reap_stale_jobs()
        job.refresh_from_db()
        self.assertEqual(job.state, HubExportJob.FAILED)


class CheckedSourceTests(ExportRouteCase):
    def test_rows_stay_exportable_after_the_checks_of_the_import_are_pruned(self):
        self.done(0)
        HubImportJob.objects.filter(pk=self.job.pk).update(source_public=True)
        HubImportJob.objects.update(finished_at=timezone.now() - datetime.timedelta(days=8))
        lifecycle.prune_jobs()
        self.assertFalse(HubImportJob.objects.filter(kind=HubImportJob.INSPECT).exists())
        self.assertEqual(self.built().state, HubExportJob.BUILT)

    def test_an_import_without_that_record_and_without_a_check_stays_restricted(self):
        self.done(0)
        HubImportJob.objects.filter(kind=HubImportJob.INSPECT).delete()
        self.assertEqual(self.built().state, HubExportJob.FAILED)

    def test_a_later_check_that_finds_it_private_still_restricts(self):
        self.done(0)
        HubImportJob.objects.filter(pk=self.job.pk).update(source_public=True)
        HubImportJob.objects.filter(kind=HubImportJob.INSPECT).update(inspect_json={"private": True})
        self.assertEqual(self.built().state, HubExportJob.FAILED)


class TurnedPrivateTests(ExportRouteCase):
    def test_a_repository_that_a_later_check_found_private_is_restricted(self):
        """Pull request 48: a check that finds a repository private keeps nothing but that it did."""
        self.done(0)
        HubImportJob.objects.create(
            organization=self.org, kind=HubImportJob.INSPECT, state=HubImportJob.FAILED,
            repo_id="huggingfacefw/fineweb-2", progress_json={"private": True},
        )
        self.assertEqual(self.built().state, HubExportJob.FAILED)


class AdminExportTests(ExportRouteCase):
    def test_jobs_are_shown_to_their_organisation_only_and_without_secrets(self):
        self.done(0)
        job = self.built()
        model_admin = admin.site._registry[HubExportJob]
        request = RequestFactory().get("/admin/")
        request.user = self.owner
        self.assertEqual(list(model_admin.get_queryset(request)), [job])
        request.user = self.other_owner
        self.assertEqual(list(model_admin.get_queryset(request)), [])
        self.assertFalse(model_admin.has_change_permission(request))
        self.assertFalse(model_admin.has_add_permission(request))
        shown = model_admin.get_fields(request, job)
        for secret in ("job_key", "record_ids", "target"):
            self.assertNotIn(secret, shown)
        self.assertNotIn(HubExportTarget, admin.site._registry)
        self.assertNotIn(HubExportPrivateCopy, admin.site._registry)
