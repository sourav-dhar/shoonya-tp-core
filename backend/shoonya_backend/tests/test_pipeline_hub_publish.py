"""P5-3b: the routes that push a built export into its private repository and publish a pushed version
(``hub.export_publish``): who may, what has to be confirmed, what is checked again before the message leaves, what the
history of the repository may hold, and what hub-io's answers do.

Nothing reaches Hugging Face, and no token exists on this side: the messages to hub-io and ``celery-hub`` are patched
and the handlers are called directly. hub-io's own half is tested in ``hubio/tests/test_export_publish.py``.
"""

import datetime
from unittest import mock

from django.core.cache import cache
from django.utils import timezone

from dataset.models import DocumentRecord
from hub import contract, export_bundle, export_jobs, export_publish, export_push, import_tasks
from hub import tasks as hub_tasks
from hub.models import ContributionExclusion, HubExportJob, HubExportPublication, HubImportJob
from hub.worker import MAINTENANCE, HubOff, app
from projects.models import Project
from tasks.models import Annotation

from . import test_pipeline_export_bundle as bundle
from .test_pipeline_export_bundle import choice, typed
from .test_pipeline_export_jobs import URL
from .test_pipeline_export_push import PushCase


class PublishCase(PushCase):
    def setUp(self):
        super().setUp()
        cache.clear()

    def push_url(self, job):
        return "%s%d/push/" % (URL, job.pk)

    def publish_url(self, job):
        return "%s%d/publish/" % (URL, job.pk)

    def acknowledge(self, job, user=None):
        response = self.get("%s%d/?acknowledge_scrub=1" % (URL, job.pk), user)
        self.assertEqual(response.status_code, 200, response.content[:600])
        return response.json()

    def ready(self, job=None, user=None):
        """A pushed version whose scrub report its publisher has seen."""
        job = self.pushed(job)
        self.acknowledge(job, user)
        return job

    def publish_body(self, job, **changes):
        body = {
            "confirm_repo_id": job.target.repo_id,
            "visibility": "public",
            "license": "cc-by-4.0",
            "attestation": {
                "text_version": export_publish.STATEMENT_VERSION,
                "text": export_publish.STATEMENT,
            },
        }
        body.update(changes)
        return {key: value for key, value in body.items() if value is not None}

    def publish_it(self, job, user=None, body=None):
        cache.clear()
        with self.captureOnCommitCallbacks(execute=True):
            return self.client_for(user or self.owner).post(
                self.publish_url(job), self.publish_body(job) if body is None else body, format="json"
            )

    def accepted(self, job, **changes):
        response = self.publish_it(job, body=self.publish_body(job, **changes))
        self.assertEqual(response.status_code, 202, response.content[:600])
        return HubExportPublication.objects.filter(job=job).order_by("-pk").first()

    def left(self, publication):
        """The message to hub-io, or None when nothing left."""
        self.to_hubio.reset_mock()
        hub_tasks.publish_exports()
        publication.refresh_from_db()
        if not self.to_hubio.called:
            return None
        self.to_hubio.assert_called_once()
        name, args = self.to_hubio.call_args[0]
        self.assertEqual(name, "hubio.set_visibility")
        contract.validate(name, args)
        return args[0]

    def published(self, job, **changes):
        publication = self.accepted(job, **changes)
        self.assertIsNotNone(self.left(publication))
        hub_tasks.visibility_changed(publication.pk)
        publication.refresh_from_db()
        self.assertEqual(publication.state, HubExportPublication.DONE)
        return publication

    def not_published(self, job, says=None, status=400, user=None, body=None):
        count = HubExportPublication.objects.count()
        self.send.reset_mock()
        self.to_hubio.reset_mock()
        response = self.publish_it(job, user, body)
        self.assertEqual(response.status_code, status, response.content[:600])
        self.assertEqual(HubExportPublication.objects.count(), count)
        self.send.assert_not_called()
        self.to_hubio.assert_not_called()
        if says:
            self.assertIn(says, response.json()["message"])
        return response


class PushRouteTests(PublishCase):
    def post_push(self, job, user=None, body=None):
        cache.clear()
        client = self.client_for(user) if user is not False else self.client_for()
        with self.captureOnCommitCallbacks(execute=True):
            return client.post(self.push_url(job), {} if body is None else body, format="json")

    def test_the_owner_an_admin_and_a_superuser_push(self):
        for user in (self.owner, self.admin_a, self.superuser):
            with self.subTest(user=user.email):
                job = self.built()
                self.send.reset_mock()
                response = self.post_push(job, user)
                self.assertEqual(response.status_code, 202, response.content[:600])
                self.assertEqual((response.json()["state"], response.json()["version"]), ("pushing", 1))
                self.send.assert_called_once_with("hub.tasks.push_exports")
                HubExportJob.objects.all().delete()

    def test_others_may_not(self):
        job = self.built()
        self.send.reset_mock()
        for user in (self.manager, self.reviewer, self.annotator, self.checker):
            with self.subTest(user=user.email):
                self.assertEqual(self.post_push(job, user).status_code, 403)
        self.assertEqual(self.post_push(job, False).status_code, 401)
        for user in (self.other_owner, self.admin_b):
            with self.subTest(user=user.email):
                self.assertEqual(self.post_push(job, user).status_code, 404)
        job.refresh_from_db()
        self.assertEqual(job.state, HubExportJob.BUILT)
        self.send.assert_not_called()

    def test_refusals_say_why(self):
        job = self.built()
        self.assertEqual(self.post_push(job, self.owner, {"visibility": "public"}).status_code, 400)
        self.assertEqual(self.get(self.push_url(job)).status_code, 405)
        ContributionExclusion.objects.create(organization=self.org, user=self.reviewer)
        response = self.post_push(job, self.owner)
        self.assertEqual(response.status_code, 400)
        self.assertIn(export_jobs.STALE_EXCLUSION, response.json()["message"])

    def test_another_unfinished_export_and_a_broker_that_is_off(self):
        job = self.built()
        self.send.side_effect = HubOff("off")
        self.assertEqual(self.post_push(job, self.owner).status_code, 503)
        self.send.side_effect = None
        self.queued(repo_name="second")
        self.assertEqual(self.post_push(job, self.owner).status_code, 409)


class PublishRoleTests(PublishCase):
    def test_the_owner_and_a_superuser_publish(self):
        job = self.ready()
        response = self.publish_it(job)
        self.assertEqual(response.status_code, 202, response.content[:600])
        publication = HubExportPublication.objects.get()
        self.assertEqual(
            (publication.state, publication.visibility, publication.license, publication.requested_by),
            (HubExportPublication.PENDING, "public", "cc-by-4.0", self.owner),
        )
        self.assertEqual(publication.requested_by_user_id, self.owner.pk)
        self.assertEqual(
            (publication.statement_version, publication.statement),
            (export_publish.STATEMENT_VERSION, export_publish.STATEMENT),
        )
        self.assertIsNotNone(publication.requested_at)
        self.send.assert_called_with("hub.tasks.publish_exports")
        HubExportPublication.objects.all().delete()
        self.acknowledge(job, self.superuser)
        self.assertEqual(self.publish_it(job, self.superuser).status_code, 202)

    def test_publish_only_by_the_owner(self):
        job = self.ready()
        for user in (self.admin_a, self.manager, self.reviewer, self.annotator, self.checker, self.admin_b):
            with self.subTest(user=user.email):
                self.not_published(job, status=403, user=user)
        self.not_published(job, status=404, user=self.other_owner)
        response = self.client_for().post(self.publish_url(job), self.publish_body(job), format="json")
        self.assertEqual(response.status_code, 401)
        self.assertFalse(HubExportPublication.objects.exists())

    def test_an_owner_who_lost_the_role_before_it_left(self):
        job = self.ready()
        publication = self.accepted(job)
        type(self.owner).objects.filter(pk=self.owner.pk).update(role=self.admin_a.role)
        self.assertIsNone(self.left(publication))
        self.assertEqual(publication.state, HubExportPublication.FAILED)
        self.assertIn(export_publish.GONE_USER, publication.error_message)

    def test_the_service_refuses_who_the_route_refuses(self):
        job = self.ready()
        for user in (self.admin_a, self.manager, self.other_owner):
            with self.subTest(user=user.email):
                with self.assertRaises(export_publish.PublishRefused):
                    export_publish.request_publish(job.pk, user, self.publish_body(job))
        self.assertFalse(HubExportPublication.objects.exists())


class ConfirmationTests(PublishCase):
    def test_publish_requires_exact_repo_id_license_attestation_and_scrub_ack(self):
        job = self.pushed()
        self.not_published(job, "scrub report")
        self.acknowledge(job)
        repo_id = job.target.repo_id
        statement = {"text_version": export_publish.STATEMENT_VERSION, "text": export_publish.STATEMENT}
        cases = (
            (dict(confirm_repo_id=None), "confirm_repo_id"),
            (dict(confirm_repo_id=repo_id.upper()), "confirm_repo_id"),
            (dict(confirm_repo_id=repo_id + " "), "confirm_repo_id"),
            (dict(confirm_repo_id="keep-or-drop"), "confirm_repo_id"),
            (dict(visibility=None), "visibility"),
            (dict(visibility="private"), "visibility"),
            (dict(visibility=["public"]), "visibility"),
            (dict(license=None), "license"),
            (dict(license="mit"), "license"),
            (dict(license="cc-by-sa-4.0"), "Build again"),
            (dict(attestation=None), "attestation"),
            (dict(attestation=True), "attestation"),
            (dict(attestation=dict(statement, text_version=99)), "attestation"),
            (dict(attestation=dict(statement, text="I agree.")), "attestation"),
            (dict(attestation=dict(statement, confirmed=True)), "attestation"),
            (dict(force=True), "not known"),
        )
        for changes, says in cases:
            with self.subTest(changes=changes):
                body = self.publish_body(job)
                body.update(changes)
                body = {key: value for key, value in body.items() if value is not None}
                self.not_published(job, says, body=body)
        self.assertEqual(self.publish_it(job).status_code, 202)

    def test_the_scrub_report_is_acknowledged_by_who_publishes(self):
        job = self.pushed()
        self.assertFalse(self.acknowledge(job, self.admin_a)["scrub_acknowledged"])
        self.not_published(job, "scrub report")
        self.assertTrue(self.acknowledge(job, self.superuser)["scrub_acknowledged"])
        self.not_published(job, "scrub report")
        # reading without asking for it acknowledges nothing
        self.assertFalse(self.detail(job)["scrub_acknowledged"])
        self.not_published(job, "scrub report")
        self.assertTrue(self.acknowledge(job)["scrub_acknowledged"])
        self.assertTrue(self.detail(job)["scrub_acknowledged"])
        job.refresh_from_db()
        self.assertEqual(job.scrub_acknowledged_by, self.owner)
        self.assertIsNotNone(job.scrub_acknowledged_at)

    def test_an_export_that_is_not_built_has_nothing_to_acknowledge(self):
        job = self.queued()
        self.assertFalse(self.acknowledge(job)["scrub_acknowledged"])

    def test_only_a_pushed_version(self):
        job = self.built()
        self.acknowledge(job)
        self.not_published(job, export_publish.NOT_PUSHED)
        job, _ = self.sent(job)
        self.not_published(job, export_publish.NOT_PUSHED)

    def test_an_export_without_the_confirmation_of_consent(self):
        job = self.ready()
        job.attestation.delete()
        self.not_published(job, export_publish.NO_CONSENT)


class LicenceTests(PublishCase):
    def test_publish_refused_for_an_unknown_source_licence(self):
        for record in DocumentRecord.objects.filter(pk__in=[r.pk for r in self.records]):
            record.source_json = dict(record.source_json, license="other")
            record.save()
        job = self.ready()
        for visibility in ("gated", "public"):
            for license_id in ("cc-by-4.0", "cc-by-nc-4.0"):
                with self.subTest(visibility=visibility, license=license_id):
                    self.not_published(job, "private", body=self.publish_body(job, visibility=visibility, license=license_id))
        self.assertEqual(self.detail(job)["publish"]["visibility_choices"], [])

    def test_publish_refused_for_an_incompatible_licence(self):
        job = self.ready()
        manifest = job.manifest_json
        manifest["licensing"]["choices"] = ["cc-by-nc-4.0"]
        HubExportJob.objects.filter(pk=job.pk).update(manifest_json=manifest)
        self.not_published(job, "cc-by-4.0")

    def test_community_texts_go_out_gated_under_cc_by_nc_only(self):
        self.done(1, [choice("decision", "keep"), typed("fixed", "A better heading")])
        job = self.ready()
        self.assertEqual(self.detail(job)["publish"]["visibility_choices"], ["gated"])
        self.not_published(job, "public", body=self.publish_body(job, license="cc-by-nc-4.0"))
        self.not_published(job, "Build again", body=self.publish_body(job, visibility="gated"))
        publication = self.accepted(job, visibility="gated", license="cc-by-nc-4.0")
        spec = self.left(publication)
        self.assertEqual((spec["visibility"], spec["community"]), ("gated", True))


class RevisionTests(PublishCase):
    def test_only_the_latest_pushed_version(self):
        first = self.ready()
        self.done(1)
        second = self.pushed()
        self.not_published(first, export_publish.NOT_LATEST)
        self.acknowledge(second)
        self.assertEqual(self.publish_it(second).status_code, 202)

    def test_not_while_a_later_one_is_pushing_or_may_be_on_the_hub(self):
        first = self.ready()
        later, _ = self.sent()
        self.not_published(first, export_publish.NOT_LATEST)
        hub_tasks.export_failed(later.pk, later.push_attempt, "network", True)
        self.not_published(first, export_publish.NOT_LATEST)

    def test_a_later_one_that_wrote_nothing_stands_in_no_ones_way(self):
        first = self.ready()
        later, _ = self.sent()
        hub_tasks.export_failed(later.pk, later.push_attempt, "repo_public", False)
        self.assertEqual(self.publish_it(first).status_code, 202)

    def test_stale_exports_are_refused(self):
        job = self.ready()
        changes = (
            (export_jobs.STALE_EXCLUSION,
             lambda: ContributionExclusion.objects.create(organization=self.org, user=self.reviewer)),
            (export_jobs.STALE_WITHDRAWN,
             lambda: DocumentRecord.objects.filter(pk=self.records[0].pk).update(withdrawn_at=timezone.now())),
            (export_jobs.STALE_SOURCE,
             lambda: HubImportJob.objects.filter(pk=self.job.pk).update(source_public=False)),
        )
        for says, change in changes:
            with self.subTest(says=says):
                change()
                self.not_published(job, says)
                self.assertIn(says, self.detail(job)["publish"]["blockers"])
                ContributionExclusion.objects.all().delete()
                DocumentRecord.objects.update(withdrawn_at=None)
                HubImportJob.objects.filter(pk=self.job.pk).update(source_public=None)

    def test_the_repository_must_still_belong_to_the_project(self):
        job = self.ready()
        other = Project.objects.create(
            title="other", organization_id=self.org, workspace_id=self.ws_a, project_type="CustomAnnotation"
        )
        job.target.project = other
        job.target.save()
        self.not_published(job, export_jobs.STALE_PROJECT)
        job.target.project = None
        job.target.save()
        self.not_published(job, export_jobs.STALE_PROJECT)

    def test_a_namespace_that_left_the_allow_list(self):
        job = self.ready()
        with self.settings(HUB_EXPORT_NAMESPACES=["second-space"]):
            self.not_published(job, "namespace")


class HistoryTests(PublishCase):
    """Hugging Face keeps every version. A version is published only when the earlier ones hold nothing that it does
    not: nothing is rewritten; the way out is a new repository."""

    def two_versions(self, between, first=None, second=None):
        self.done(1)
        self.pushed(self.built(**(first or {})))
        between()
        job = self.pushed(self.built(**(second or {})))
        self.acknowledge(job)
        return job

    def refused_for_history(self, job, says):
        response = self.not_published(job, "new repository")
        self.assertIn(says, response.json()["message"])
        self.assertTrue(any("new repository" in reason for reason in self.detail(job)["publish"]["blockers"]))

    def test_rows_that_were_added_are_fine(self):
        self.pushed()
        self.done(1)
        job = self.ready()
        self.assertEqual(self.publish_it(job).status_code, 202)

    def test_a_row_that_was_dropped(self):
        job = self.two_versions(
            lambda: DocumentRecord.objects.filter(pk=self.records[1].pk).update(withdrawn_at=timezone.now())
        )
        self.refused_for_history(job, "1 row")

    def test_a_row_that_was_changed(self):
        def change():
            Annotation.objects.filter(task=self.tasks[1]).update(result=[choice("decision", "drop")])

        self.refused_for_history(self.two_versions(change), "1 row")

    def test_names_of_annotators_as_codes_do_not_make_rows_differ(self):
        # codes are drawn anew for every build: here the second build numbers the two people the other way round
        codes = {"options": {"annotator_codes": True}}
        self.done(1, user=self.reviewer)
        draws = iter((lambda people: people.sort(), lambda people: people.sort(reverse=True)))
        with mock.patch.object(export_bundle._RANDOM, "shuffle", lambda people: next(draws)(people)):
            first = self.pushed(self.built(**codes))
            second = self.pushed(self.built(**codes))
        self.assertEqual(first.row_digests, second.row_digests)
        self.acknowledge(second)
        self.assertEqual(self.publish_it(second).status_code, 202)

    def test_codes_that_were_published_and_no_longer_are(self):
        job = self.two_versions(lambda: None, first={"options": {"annotator_codes": True}})
        self.refused_for_history(job, "annotator")

    def test_a_credit_that_was_dropped(self):
        job = self.two_versions(lambda: None, first={"options": {"credit_names": ["Aina Debbarma"]}})
        self.refused_for_history(job, "credit")

    def test_guidance_that_is_now_left_out(self):
        job = self.two_versions(lambda: None, second={"options": {"leave_out_guidance": True}})
        self.refused_for_history(job, "guidance")

    def test_another_licence_stated_before(self):
        job = self.two_versions(lambda: None, first={"options": {"license": "cc-by-sa-4.0"}})
        self.refused_for_history(job, "licence")

    def test_an_earlier_version_that_cannot_be_compared(self):
        self.pushed()
        HubExportJob.objects.update(row_digests=[])
        self.done(1)
        self.refused_for_history(self.ready(), "compared")

    def test_a_push_that_may_have_reached_the_hub_counts(self):
        self.done(1)
        lost, _ = self.sent()
        hub_tasks.export_failed(lost.pk, lost.push_attempt, "network", True)
        DocumentRecord.objects.filter(pk=self.records[1].pk).update(withdrawn_at=timezone.now())
        self.refused_for_history(self.ready(self.built()), "1 row")

    def test_a_push_that_wrote_nothing_does_not(self):
        self.done(1)
        lost, _ = self.sent()
        hub_tasks.export_failed(lost.pk, lost.push_attempt, "repo_public", False)
        DocumentRecord.objects.filter(pk=self.records[1].pk).update(withdrawn_at=timezone.now())
        job = self.ready(self.built())
        self.assertEqual(self.publish_it(job).status_code, 202)

    def test_a_new_repository_has_a_clean_history(self):
        self.done(1)
        self.pushed()
        DocumentRecord.objects.filter(pk=self.records[1].pk).update(withdrawn_at=timezone.now())
        job = self.ready(self.built(repo_name="second-try"))
        self.assertEqual(self.publish_it(job).status_code, 202)

    def test_the_digests_are_not_shown_and_hold_no_text(self):
        job = self.pushed()
        self.assertEqual(len(job.row_digests), 1)
        self.assertRegex(job.row_digests[0], r"^[0-9a-f]{32}$")
        self.assertNotIn(job.row_digests[0], str(self.detail(job)))


class HistoryContactTests(PublishCase):
    """A form whose own words hold a contact: they go into ``schema.json``, which the digests of the rows do not see."""

    INSTRUCTIONS = "Questions? Write to secret.person@private.example or call +91 98765 43210."

    def setUp(self):
        form = dict(bundle.FORM, instructions=self.INSTRUCTIONS)
        patch = mock.patch.object(bundle, "FORM", form)
        patch.start()
        self.addCleanup(patch.stop)
        super().setUp()
        # only a row without a contact goes out: the rows of the two versions are the same
        self.tasks[0].task_status = "incomplete"
        self.tasks[0].save()
        self.done(1)

    def versions(self, first, second):
        one = self.pushed(self.built(options={"remove_contacts": first}))
        two = self.pushed(self.built(options={"remove_contacts": second}))
        self.assertEqual(one.row_digests, two.row_digests)
        self.acknowledge(two)
        return two

    def test_contacts_that_an_earlier_version_left_in(self):
        job = self.versions(False, True)
        response = self.not_published(job, "new repository")
        self.assertIn("contact", response.json()["message"])

    def test_removal_on_both_times(self):
        self.assertEqual(self.publish_it(self.versions(True, True)).status_code, 202)

    def test_removal_that_is_off_now_hides_nothing_the_history_shows(self):
        self.assertEqual(self.publish_it(self.versions(False, False)).status_code, 202)


class HistoryWithoutContactsTests(PublishCase):
    def test_removal_turned_on_with_nothing_to_remove(self):
        self.tasks[0].task_status = "incomplete"
        self.tasks[0].save()
        self.done(1)
        self.pushed(self.built(options={"remove_contacts": False}))
        job = self.ready(self.built(options={"remove_contacts": True}))
        self.assertEqual(self.publish_it(job).status_code, 202)


class RepeatTests(PublishCase):
    def test_double_publish_is_idempotent(self):
        job = self.ready()
        self.send.reset_mock()
        first = self.publish_it(job)
        second = self.publish_it(job)
        self.assertEqual((first.status_code, second.status_code), (202, 200))
        self.assertEqual(HubExportPublication.objects.count(), 1)
        self.send.assert_called_once_with("hub.tasks.publish_exports")
        publication = HubExportPublication.objects.get()
        self.assertIsNotNone(self.left(publication))
        self.assertEqual(self.publish_it(job).status_code, 200)
        self.assertIsNone(self.left(publication))

    def test_another_choice_while_one_is_waiting(self):
        job = self.ready()
        self.accepted(job)
        self.not_published(job, export_publish.ALREADY_PUBLISHING, status=409, body=self.publish_body(job, visibility="gated"))

    def test_a_publish_can_be_asked_again_once_it_has_an_answer(self):
        job = self.ready()
        self.published(job)
        self.published(job)
        self.assertEqual(HubExportPublication.objects.count(), 2)

    def test_nothing_is_pushed_into_a_repository_that_is_being_published(self):
        job = self.ready()
        self.done(1)
        later = self.built()
        self.accepted(job)
        with self.assertRaisesMessage(export_push.PushRefused, export_push.BEING_PUBLISHED):
            export_push.request_push(later.pk, self.owner)

    def test_a_broker_that_is_off(self):
        job = self.ready()
        self.send.side_effect = HubOff("off")
        response = self.publish_it(job)
        self.assertEqual(response.status_code, 503)
        publication = HubExportPublication.objects.get()
        self.assertEqual(
            (publication.state, publication.may_be_public, publication.error_message),
            (HubExportPublication.FAILED, False, export_publish.NOT_STARTED),
        )


class SendTests(PublishCase):
    def test_the_message(self):
        job = self.ready()
        publication = self.accepted(job, visibility="gated")
        spec = self.left(publication)
        deadline = timezone.now().timestamp() + export_publish.PUBLISH_WITHIN.total_seconds()
        self.assertAlmostEqual(spec.pop("not_after"), deadline, delta=30)
        self.assertEqual(
            spec,
            {
                "publication_id": publication.pk,
                "repo_id": job.target.repo_id,
                "version": 1,
                "commit_sha": job.commit_sha,
                "visibility": "gated",
                "community": False,
                "sources": [{"repo_id": "HuggingFaceFW/fineweb-2", "license": "odc-by"}],
            },
        )
        self.assertIsNotNone(publication.sent_at)
        self.assertIsNone(self.left(publication))

    def test_it_is_checked_again_when_it_leaves(self):
        job = self.ready()
        changes = (
            (export_jobs.STALE_EXCLUSION,
             lambda: ContributionExclusion.objects.create(organization=self.org, user=self.reviewer)),
            (export_publish.NOT_LATEST, lambda: HubExportJob.objects.create(
                organization=self.org, target=job.target, project=job.project, state=HubExportJob.PUSHED,
                version=2,
            )),
        )
        for says, change in changes:
            with self.subTest(says=says):
                publication = self.accepted(job)
                change()
                self.assertIsNone(self.left(publication))
                self.assertEqual((publication.state, publication.may_be_public), ("failed", False))
                self.assertIn(says, publication.error_message)
                ContributionExclusion.objects.all().delete()
                HubExportJob.objects.exclude(pk=job.pk).delete()

    def test_a_message_that_cannot_leave(self):
        job = self.ready()
        publication = self.accepted(job)
        self.to_hubio.side_effect = HubOff("off")
        hub_tasks.publish_exports()
        publication.refresh_from_db()
        self.assertEqual((publication.state, publication.may_be_public), ("failed", False))
        self.assertEqual(publication.error_message, export_publish.NOT_STARTED)

    def test_an_unforeseen_error_leaves_nothing_stuck(self):
        job = self.ready()
        publication = self.accepted(job)
        with mock.patch.object(export_jobs, "stale", side_effect=KeyError("what a record says")):
            with self.assertLogs("hub.export_publish", "ERROR") as logs:
                self.assertIsNone(self.left(publication))
        self.assertEqual(publication.state, "failed")
        self.assertNotIn("what a record says", " ".join(logs.output))


class AnswerTests(PublishCase):
    def test_changed(self):
        job = self.ready()
        self.assertEqual(self.detail(job)["repository_visibility"], "private")
        publication = self.published(job)
        self.assertIsNotNone(publication.finished_at)
        data = self.detail(job)
        self.assertEqual(data["repository_visibility"], "public")
        (entry,) = data["publications"]
        self.assertEqual(
            (entry["visibility"], entry["license"], entry["state"], entry["requested_by_id"]),
            ("public", "cc-by-4.0", "done", self.owner.pk),
        )
        self.assertTrue(entry["requested_by"] and entry["requested_at"] and entry["finished_at"])
        listed = self.get("%s?project_id=%d" % (URL, self.project.pk)).json()["results"]
        self.assertEqual(listed[0]["repository_visibility"], "public")
        self.assertEqual(listed[0]["publications"][0]["state"], "done")
        # a later answer changes nothing
        hub_tasks.visibility_failed(publication.pk, "network", True)
        publication.refresh_from_db()
        self.assertEqual((publication.state, publication.may_be_public), ("done", False))

    def test_a_version_pushed_afterwards_finds_a_private_repository(self):
        job = self.ready()
        self.published(job)
        self.done(1)
        later = self.pushed()  # the push goes into private repositories only
        self.assertEqual(self.detail(later)["repository_visibility"], "private")

    def test_every_failure_has_its_own_words(self):
        codes = contract.load()["$defs"]["publish_failure"]["enum"]
        self.assertEqual(set(codes), set(export_publish.FAILURES))
        job = self.ready()
        for code in codes:
            with self.subTest(code=code):
                publication = self.accepted(job)
                self.left(publication)
                hub_tasks.visibility_failed(publication.pk, code, False)
                publication.refresh_from_db()
                self.assertEqual((publication.state, publication.error_message),
                                 ("failed", export_publish.FAILURES[code]))
                # the same answer twice changes nothing
                hub_tasks.visibility_failed(publication.pk, code, False)
                publication.refresh_from_db()
                self.assertFalse(publication.may_be_public)
        self.assertEqual(self.detail(job)["repository_visibility"], "private")

    def test_a_failure_that_may_have_left_it_open(self):
        job = self.ready()
        publication = self.accepted(job)
        self.left(publication)
        hub_tasks.visibility_failed(publication.pk, "network", True)
        data = self.detail(job)
        self.assertEqual(data["repository_visibility"], "unknown")
        self.assertTrue(data["publications"][0]["may_be_public"])

    def test_an_answer_for_what_was_not_sent_is_ignored(self):
        job = self.ready()
        publication = self.accepted(job)
        hub_tasks.visibility_changed(publication.pk)
        hub_tasks.visibility_failed(publication.pk, "network", True)
        hub_tasks.visibility_changed(10**30)
        hub_tasks.visibility_failed(10**30, "network", True)
        publication.refresh_from_db()
        self.assertEqual((publication.state, publication.may_be_public), ("pending", False))

    def test_what_was_never_sent_or_never_answered_is_given_up(self):
        job = self.ready()
        publication = self.accepted(job)
        import_tasks.reap_stale_jobs()
        publication.refresh_from_db()
        self.assertEqual(publication.state, "pending")
        then = timezone.now() - datetime.timedelta(hours=25)
        HubExportPublication.objects.filter(pk=publication.pk).update(requested_at=then)
        import_tasks.reap_stale_jobs()
        publication.refresh_from_db()
        self.assertEqual(
            (publication.state, publication.may_be_public, publication.error_message),
            ("failed", False, export_publish.NOT_STARTED),
        )
        second = self.accepted(job)
        self.left(second)
        HubExportPublication.objects.filter(pk=second.pk).update(sent_at=then)
        import_tasks.reap_stale_jobs()
        second.refresh_from_db()
        self.assertEqual(
            (second.state, second.may_be_public, second.error_message), ("failed", True, export_publish.NO_ANSWER)
        )
        # an earlier "it is private" does not take that back; a late success counts
        hub_tasks.visibility_failed(second.pk, "expired", False)
        second.refresh_from_db()
        self.assertTrue(second.may_be_public)
        hub_tasks.visibility_changed(second.pk)
        second.refresh_from_db()
        self.assertEqual((second.state, second.may_be_public, second.error_message), ("done", False, ""))


class DetailTests(PublishCase):
    def test_what_the_screen_needs(self):
        job = self.pushed()
        publish = self.detail(job)["publish"]
        self.assertEqual(
            publish,
            {
                "statement": {"text_version": export_publish.STATEMENT_VERSION, "text": export_publish.STATEMENT},
                "license": "cc-by-4.0",
                "visibility_choices": ["gated", "public"],
                "blockers": [],
            },
        )

    def test_an_export_that_cannot_be_published_yet(self):
        job = self.queued()
        data = self.detail(job)
        self.assertEqual(data["publish"]["blockers"], [export_publish.NOT_PUSHED])
        self.assertEqual((data["publish"]["license"], data["publish"]["visibility_choices"]), (None, []))
        self.assertEqual(data["publications"], [])


class WorkerTests(PublishCase):
    def test_the_hub_worker_runs_it(self):
        self.assertIn("hub.tasks.publish_exports", MAINTENANCE)
        for name in ("hub.tasks.publish_exports", "hub.tasks.visibility_changed", "hub.tasks.visibility_failed"):
            self.assertIn(name, app.tasks)
        self.assertIn("hub.tasks.publish_exports", [entry["task"] for entry in app.conf.beat_schedule.values()])
        self.assertIn("hubio.set_visibility", contract.TO_HUBIO)

    def test_the_contract_allows_no_other_visibility_and_no_extra_value(self):
        job = self.ready()
        spec = self.left(self.accepted(job))
        for changes in ({"visibility": "private"}, {"token": "x"}, {"commit_sha": "main"}):
            with self.subTest(changes=changes), self.assertRaises(contract.ContractError):
                contract.validate("hubio.set_visibility", [dict(spec, **changes)])
