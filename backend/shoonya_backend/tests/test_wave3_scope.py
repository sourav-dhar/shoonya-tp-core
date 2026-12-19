"""Review 3: id formats (C1), activity of other users (Important 1), datasets and the schedule_* jobs
(Important 3) and the minor items."""
import os
from datetime import date
from unittest import mock

from dataset.models import DatasetInstance, SentenceText
from notifications.models import Notification
from organizations.models import Organization
from projects.models import Project
from tasks.models import Annotation, Task
from users.models import User

from .helpers import TenantTestCase
from .test_wave3_route_sweep import fullwidth

REPORT = {
    "start_date": "2000-01-01",
    "end_date": date.today().isoformat(),
    "reports_type": "annotation",
    "project_type": "all",
}


class IdFormatBypassTests(TenantTestCase):
    """C1: `+5`, ` 5`, full-width digits skipped the membership guards and the action then read the
    project. The named probes of the reviewer, with the exact routes."""

    def forms(self, number):
        return [
            "%2B" + str(number),
            "%20" + str(number),
            "%EF%BC%95" if number == 5 else "%EF%BC%90" + str(number),
            fullwidth(number),
        ]

    def test_project_routes_with_odd_ids_of_another_organisation(self):
        client = self.client_for(self.annotator)
        for form in self.forms(self.project_b.id):
            for url in (
                f"/projects/{form}/",
                f"/projects/{form}/get_project_annotators/",
                f"/projects/{form}/get_project_tasks/",
                f"/projects/{form}/export_project_tasks/",
            ):
                response = client.get(url)
                self.assertEqual(response.status_code, 404, (url, response.content[:200]))
                self.assertNotIn(b"@b.test", response.content)
        for form in self.forms(self.project_b.id):
            response = client.post(f"/projects/{form}/remove_frozen_user/", {"ids": []}, format="json")
            self.assertEqual(response.status_code, 404, form)

    def test_project_routes_with_odd_ids_as_organisation_mate_outside_the_project(self):
        client = self.client_for(self.outsider)
        for form in self.forms(self.project_a.id):
            for url in (f"/projects/{form}/", f"/projects/{form}/get_project_annotators/"):
                self.assertEqual(client.get(url).status_code, 404, url)

    def test_owner_and_manager_of_another_organisation_cannot_export_or_read_tasks(self):
        for user in (self.owner, self.manager):
            client = self.client_for(user)
            for form in self.forms(self.project_b.id):
                for url in (f"/projects/{form}/get_project_tasks/", f"/projects/{form}/export_project_tasks/"):
                    response = client.get(url)
                    self.assertEqual(response.status_code, 404, (user.email, url))
                    self.assertNotIn(b"org B secret", response.content)

    def test_workspace_routes_with_odd_ids_of_another_organisation(self):
        client = self.client_for(self.manager)
        for form in self.forms(self.ws_b.id):
            for url in (
                f"/workspaces/{form}/list-managers/",
                f"/workspaces/{form}/cumulative_tasks_count_all/",
                f"/workspaces/{form}/members/",
            ):
                response = client.get(url)
                self.assertEqual(response.status_code, 404, url)
                self.assertNotIn(b"@b.test", response.content)

    def test_plain_ids_still_work_for_members(self):
        client = self.client_for(self.annotator)
        self.assertEqual(client.get(f"/projects/{self.project_a.id}/").status_code, 200)
        self.assertEqual(client.get(f"/projects/0{self.project_a.id}/").status_code, 200)  # leading zero = same id
        self.assertEqual(self.client_for(self.manager).get(f"/workspaces/{self.ws_a.id}/members/").status_code, 200)

    def test_unknown_and_huge_ids_are_404_not_500(self):
        client = self.client_for(self.owner)
        for url in ("/projects/999999/", "/projects/99999999999999999999999/", "/task/999999/", "/data/instances/999999/"):
            self.assertEqual(client.get(url).status_code, 404, url)


class UserActivityTests(TenantTestCase):
    """Important 1."""

    def body(self, user):
        return dict(REPORT, user_id=user.id)

    def test_user_analytics_of_another_organisation_or_a_colleague(self):
        for caller, target in (
            (self.annotator, self.annotator_b),
            (self.owner, self.annotator_b),
            (self.manager, self.manager_b),
            (self.annotator, self.outsider),  # colleague who is not me
            (self.annotator, self.owner),
        ):
            response = self.client_for(caller).post("/users/user_analytics/", self.body(target), format="json")
            self.assertEqual(response.status_code, 404, (caller.email, target.email, response.content[:200]))
            self.assertNotIn(b"Project B", response.content)

    def test_user_analytics_of_yourself_and_of_your_people(self):
        self.assertEqual(
            self.client_for(self.annotator).post("/users/user_analytics/", self.body(self.annotator), format="json").status_code,
            200,
        )
        # owner / Admin of the organisation: anyone in it
        for caller in (self.owner, self.admin_a):
            self.assertEqual(
                self.client_for(caller).post("/users/user_analytics/", self.body(self.annotator), format="json").status_code,
                200,
            )
        # the manager of the workspace the annotator works in
        self.assertEqual(
            self.client_for(self.manager).post("/users/user_analytics/", self.body(self.annotator), format="json").status_code,
            200,
        )
        # but not the manager of another workspace, for somebody who does not work there
        self.assertEqual(
            self.client_for(self.other_manager).post("/users/user_analytics/", self.body(self.annotator), format="json").status_code,
            404,
        )

    def test_recent_tasks_of_other_users(self):
        url = "/task/annotated_and_reviewed_tasks/get_users_recent_tasks/?user_id=%s"
        for caller, target in (
            (self.annotator, self.annotator_b),
            (self.owner, self.annotator_b),
            (self.annotator, self.outsider),
            (self.annotator, self.owner),
        ):
            response = self.client_for(caller).get(url % target.id)
            self.assertEqual(response.status_code, 404, (caller.email, target.email))
            self.assertNotIn(b'"Task ID"', response.content)
        self.assertEqual(self.client_for(self.annotator).get(url % self.annotator.id).status_code, 200)
        self.assertEqual(self.client_for(self.annotator).get("/task/annotated_and_reviewed_tasks/get_users_recent_tasks/").status_code, 200)
        response = self.client_for(self.owner).get(url % self.annotator.id)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'"Task ID"', response.content)

    def test_scheduled_mails_belong_to_their_owner(self):
        self.assertEqual(self.client_for(self.manager).get(f"/users/{self.manager_b.id}/get_scheduled_mails/").status_code, 404)
        self.assertEqual(self.client_for(self.owner).get(f"/users/{self.manager.id}/get_scheduled_mails/").status_code, 403)
        self.assertEqual(self.client_for(self.owner).get(f"/users/{self.owner.id}/get_scheduled_mails/").status_code, 200)


class WorkspaceManagerScopeTests(TenantTestCase):
    """A manager runs the workspaces they manage, not every workspace of the organisation."""

    def test_manager_of_another_workspace_of_the_same_organisation(self):
        client = self.client_for(self.other_manager)
        for method, url in (
            ("get", f"/workspaces/{self.ws_a.id}/members/"),
            ("get", f"/workspaces/{self.ws_a.id}/list-managers/"),
            ("get", f"/workspaces/{self.ws_a.id}/cumulative_tasks_count_all/"),
            ("post", f"/workspaces/{self.ws_a.id}/user_analytics/"),
            ("post", f"/workspaces/{self.ws_a.id}/project_analytics/"),
        ):
            response = getattr(client, method)(url, {}, format="json") if method == "post" else client.get(url)
            self.assertEqual(response.status_code, 403, url)

    def test_the_workspaces_own_manager_and_the_owner_are_let_in(self):
        for caller in (self.manager, self.owner):
            client = self.client_for(caller)
            self.assertEqual(client.get(f"/workspaces/{self.ws_a.id}/members/").status_code, 200, caller.email)
            self.assertEqual(client.get(f"/workspaces/{self.ws_a.id}/list-managers/").status_code, 200, caller.email)

    def test_an_annotator_does_not_get_workspace_reports(self):
        client = self.client_for(self.annotator)
        self.assertEqual(client.get(f"/workspaces/{self.ws_a.id}/members/").status_code, 403)
        self.assertEqual(client.get(f"/workspaces/{self.ws_a.id}/list-managers/").status_code, 403)

    def test_download_all_projects_needs_the_workspace_or_the_organisation(self):
        with mock.patch("functions.views.schedule_mail_to_download_all_projects.delay") as job, mock.patch(
            "functions.views.Lock"
        ) as lock:
            lock.return_value.lockStatus.return_value = 0
            response = self.client_for(self.other_manager).post(
                f"/functions/download_all_projects?workspace_id={self.ws_a.id}", {}, format="json"
            )
            self.assertEqual(response.status_code, 403)
            response = self.client_for(self.manager).post(
                f"/functions/download_all_projects?workspace_id={self.ws_b.id}", {}, format="json"
            )
            self.assertEqual(response.status_code, 404)
            self.assertFalse(job.called)
            response = self.client_for(self.manager).post(
                f"/functions/download_all_projects?workspace_id={self.ws_a.id}", {}, format="json"
            )
            self.assertEqual(response.status_code, 200, response.content)
            self.assertTrue(job.called)


class DatasetScopeTests(TenantTestCase):
    """Important 3: dataset instance and item actions, `DatasetItemsViewSet.list`, the schedule_* jobs."""

    def setUp(self):
        super().setUp()
        self.ds_b = DatasetInstance.objects.create(
            instance_name="B data", organisation_id=self.other_org, dataset_type="SentenceText"
        )
        self.ds_b.users.add(self.manager_b)
        self.item_b = SentenceText.objects.create(instance_id=self.ds_b, language="English", text="org B dataset secret")
        self.ds_a = DatasetInstance.objects.create(
            instance_name="A data", organisation_id=self.org, dataset_type="SentenceText"
        )
        self.ds_a.users.add(self.manager)
        self.item_a = SentenceText.objects.create(instance_id=self.ds_a, language="English", text="org A text")

    def test_instance_routes_for_another_organisations_dataset(self):
        pk = self.ds_b.pk
        for caller in (self.owner, self.manager):
            client = self.client_for(caller)
            for method, url in (
                ("get", f"/data/instances/{pk}/"),
                ("get", f"/data/instances/{pk}/users/"),
                ("get", f"/data/instances/{pk}/projects/"),
                ("get", f"/data/instances/{pk}/download/?export_type=CSV"),
                ("get", f"/data/instances/{pk}/get_async_task_results/?task_name=x"),
                ("get", f"/data/instances/{pk}/remove_duplicates_from_dataset_instance/?deduplicate_fields_list=text"),
                ("post", f"/data/instances/{pk}/project_analytics/"),
                ("post", f"/data/instances/{pk}/addworkspacemanagers/"),
                ("post", f"/data/instances/{pk}/upload/"),
                ("delete", f"/data/instances/{pk}/"),
            ):
                with mock.patch("dataset.views.deduplicate_dataset_instance_items.delay") as dedupe:
                    response = getattr(client, method)(url) if method != "post" else client.post(url, {}, format="json")
                    self.assertEqual(response.status_code, 404, (caller.email, url, response.content[:100]))
                    self.assertFalse(dedupe.called)
                self.assertNotIn(b"org B dataset secret", response.content)
        self.assertTrue(DatasetInstance.objects.filter(pk=pk).exists())

    def test_item_routes_for_another_organisations_dataset(self):
        client = self.client_for(self.owner)
        self.assertEqual(client.get(f"/data/dataitems/{self.item_b.pk}/").status_code, 404)
        self.assertEqual(client.post(f"/data/dataitems/{self.ds_b.pk}/delete_data_items/", {"data_item_ids": [self.item_b.pk]}, format="json").status_code, 404)
        self.assertTrue(SentenceText.objects.filter(pk=self.item_b.pk).exists())
        response = client.post(
            "/data/dataitems/get_data_items/",
            {"instance_ids": [self.ds_b.pk], "dataset_type": "SentenceText"},
            format="json",
        )
        self.assertEqual(response.status_code, 404)
        self.assertNotIn(b"org B dataset secret", response.content)
        # a mixed list only returns our own
        response = client.post(
            "/data/dataitems/get_data_items/",
            {"instance_ids": [self.ds_a.pk, self.ds_b.pk], "dataset_type": "SentenceText"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"org A text", response.content)
        self.assertNotIn(b"org B dataset secret", response.content)

    def test_item_list_is_scoped_to_the_caller(self):
        response = self.client_for(self.owner).get("/data/dataitems/")
        self.assertEqual(response.status_code, 200)
        ids = [row["instance_id"] for row in response.json()]
        self.assertIn(self.ds_a.pk, ids)
        self.assertNotIn(self.ds_b.pk, ids)

    def test_own_dataset_routes_still_work(self):
        owner = self.client_for(self.owner)
        self.assertEqual(owner.get(f"/data/instances/{self.ds_a.pk}/").status_code, 200)
        self.assertEqual(owner.get(f"/data/instances/{self.ds_a.pk}/users/").status_code, 200)
        self.assertEqual(owner.get(f"/data/instances/{self.ds_a.pk}/download/?export_type=csv").status_code, 200)
        manager = self.client_for(self.manager)  # added to this dataset
        self.assertEqual(manager.get(f"/data/instances/{self.ds_a.pk}/users/").status_code, 200)
        self.assertEqual(self.client_for(self.other_manager).get(f"/data/instances/{self.ds_a.pk}/users/").status_code, 404)

    def test_the_schedule_jobs_refuse_another_organisations_dataset(self):
        routes = (
            ("schedule_draft_data_json_population", {"dataset_instance_id": self.ds_b.pk, "fields_list": "text"}, "functions.views.populate_draft_data_json"),
            ("schedule_ocr_prediction_json_population", {"dataset_instance_id": self.ds_b.pk}, "functions.views.generate_ocr_prediction_json.delay"),
            ("schedule_asr_prediction_json_population", {"dataset_instance_id": self.ds_b.pk}, "functions.views.generate_asr_prediction_json.delay"),
            (
                "automated_sentence_text_translation_job",
                {
                    "input_dataset_instance_id": self.ds_b.pk,
                    "output_dataset_instance_id": self.ds_a.pk,
                    "languages": "['Hindi']",
                    "checks_for_particular_languages": False,
                    "api_type": "google",
                },
                "functions.views.sentence_text_translate_and_save_translation_pairs.delay",
            ),
            (
                "schedule_conversation_translation_job",
                {
                    "input_dataset_instance_id": self.ds_a.pk,
                    "output_dataset_instance_id": self.ds_b.pk,
                    "languages": "['Hindi']",
                    "checks_for_particular_languages": False,
                    "api_type": "google",
                },
                "functions.views.conversation_data_machine_translation.delay",
            ),
        )
        client = self.client_for(self.owner)
        for route, body, target in routes:
            with mock.patch(target) as job:
                response = client.post(f"/functions/{route}", dict(body, organization_id=self.org.id), format="json")
                self.assertEqual(response.status_code, 404, (route, response.content))
                self.assertFalse(job.called, route)

    def test_the_schedule_job_runs_for_the_owners_own_dataset(self):
        with mock.patch("functions.views.populate_draft_data_json") as job:
            response = self.client_for(self.owner).post(
                "/functions/schedule_draft_data_json_population",
                {"organization_id": self.org.id, "dataset_instance_id": self.ds_a.pk, "fields_list": "text"},
                format="json",
            )
            self.assertEqual(response.status_code, 200, response.content)
            self.assertTrue(job.called)

    def test_copy_functions_need_a_dataset_of_the_projects_organisation(self):
        with mock.patch("functions.views.dataset_models.SentenceText.save") as save:
            response = self.client_for(self.owner).post(
                "/functions/copy_from_block_text_to_sentence_text",
                {"project_id": self.project_a.id, "export_dataset_instance_id": self.ds_b.pk},
                format="json",
            )
            self.assertEqual(response.status_code, 404)
            self.assertFalse(save.called)


class MinorItemTests(TenantTestCase):
    def test_bookmarks_need_project_membership(self):
        response = self.client_for(self.outsider).post(f"/projects/{self.project_a.id}/bookmark/")
        self.assertEqual(response.status_code, 404)
        response = self.client_for(self.annotator).post(f"/projects/{self.project_a.id}/bookmark/")
        self.assertEqual(response.status_code, 201)
        listing = self.client_for(self.annotator).get("/projects/user-projects/")
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(len(listing.json().get("results", listing.json())), 1)

    def test_a_member_cannot_unfreeze_users(self):
        frozen = self.make_user("frozen@a.test", User.ANNOTATOR)
        self.project_a.frozen_users.add(frozen)
        response = self.client_for(self.annotator).post(
            f"/projects/{self.project_a.id}/remove_frozen_user/", {"ids": [frozen.id]}, format="json"
        )
        self.assertEqual(response.status_code, 403)
        self.assertTrue(self.project_a.frozen_users.filter(pk=frozen.pk).exists())
        response = self.client_for(self.owner).post(
            f"/projects/{self.project_a.id}/remove_frozen_user/", {"ids": [frozen.id]}, format="json"
        )
        self.assertEqual(response.status_code, 200)

    def test_get_audio_file_is_off_without_storage_and_limited_to_task_audio(self):
        client = self.client_for(self.annotator)
        with mock.patch.dict(os.environ, {"MINIO_ENDPOINT": ""}):
            response = client.get("/task/get_audio_file/?audio_url=anything.wav")
            self.assertEqual(response.status_code, 503)
        self.task_a.data = {"audio_url": "projectA/clip.wav"}
        self.task_a.save()
        with mock.patch.dict(os.environ, {"MINIO_ENDPOINT": "minio.invalid", "MINIO_ACCESS_KEY": "k", "MINIO_SECRET_KEY": "s"}):
            with mock.patch("minio.Minio") as minio:
                minio.return_value.get_object.return_value.data = b"audio"
                response = client.get("/task/get_audio_file/?audio_url=some/other/bucket/key.wav")
                self.assertEqual(response.status_code, 404)
                self.assertFalse(minio.return_value.get_object.called)
                response = client.get("/task/get_audio_file/?audio_url=projectA/clip.wav")
                self.assertEqual(response.status_code, 200, response.content)
                response = client.get(f"/task/get_audio_file/?task_id={self.task_b.id}")
                self.assertEqual(response.status_code, 400)

    def test_update_email_is_rate_limited(self):
        client = self.client_for(self.annotator)
        with mock.patch("users.views.EmailMultiAlternatives") as mail:
            codes = [
                client.post("/users/account/update_email/", {"email": "new%d@a.test" % i}, format="json").status_code
                for i in range(6)
            ]
            self.assertEqual(codes[:3], [200] * 3)
            self.assertEqual(codes[3:], [429] * 3)
            self.assertEqual(mail.return_value.send.call_count, 6)  # 2 mails per accepted request

    def test_ocr_language_update_waits_for_the_user_check(self):
        self.project_a.project_type = "OCRSegmentCategorization"
        self.project_a.save()
        self.task_a.data = {"language": "Hindi", "ocr_domain": "BO"}
        self.task_a.save()
        # a project member who is neither the author nor assigned to the task
        other = self.make_user("ocr-other@a.test", User.ANNOTATOR)
        self.project_a.annotators.add(other)
        response = self.client_for(other).patch(
            f"/annotation/{self.annotation_a.id}/",
            {"task_id": self.task_a.id, "result": [], "annotation_status": "draft", "lead_time": 1,
             "languages": ["Tamil"], "ocr_domain": "FO", "language": "Tamil"},
            format="json",
        )
        self.assertEqual(response.status_code, 403, response.content)
        self.task_a.refresh_from_db()
        self.assertEqual(self.task_a.data, {"language": "Hindi", "ocr_domain": "BO"})

    def test_mark_seen_only_touches_own_notifications(self):
        mine = Notification.objects.create(title="t", notification_type="x", seen_json={})
        mine.reciever_user_id.add(self.annotator)
        theirs = Notification.objects.create(title="t", notification_type="x", seen_json={})
        theirs.reciever_user_id.add(self.annotator_b)
        response = self.client_for(self.annotator).patch(
            "/notifications/changeState", {"notif_id": [mine.id, theirs.id]}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        mine.refresh_from_db()
        theirs.refresh_from_db()
        self.assertEqual(mine.seen_json, {str(self.annotator.id): True})
        self.assertEqual(theirs.seen_json, {})

    def test_the_transliteration_log_read_is_for_superusers(self):
        response = self.client_for(self.owner).get(f"/logs/transliteration_selection/?user_id={self.owner.id}")
        self.assertEqual(response.status_code, 403)


import unittest as _u


class NegativeControl(_u.TestCase):
    def test_negative_control_must_fail(self):
        self.fail("negative control: this test is meant to fail")
