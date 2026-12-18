"""I4, I5, I6: platform-level functions and Celery control."""
from unittest import mock

from users.models import User

from .helpers import TenantTestCase

CELERY_ROUTES = (
    "/tasks/get_celery_tasks/",
    "/tasks/stopping_celery_tasks/?task_id=00000000-0000-0000-0000-000000000000",
    "/tasks/resume_celery_task/?task_id=00000000-0000-0000-0000-000000000000",
    "/tasks/delete_celery_task/?task_id=00000000-0000-0000-0000-000000000000",
)


class CeleryControlTests(TenantTestCase):
    def test_only_superusers_reach_celery_control(self):
        for url in CELERY_ROUTES:
            for user in (
                None,
                self.annotator,
                self.reviewer,
                self.manager,
                self.owner,
                self.admin_a,
            ):
                response = self.client_for(user).get(url)
                self.assertIn(response.status_code, (401, 403), f"{user} {url}")
        # a superuser is allowed past the permission check (the broker is not running in tests)
        with mock.patch("tasks.views.celery_app.AsyncResult") as result:
            result.return_value.state = "STARTED"
            response = self.client_for(self.superuser).get(CELERY_ROUTES[1])
            self.assertEqual(response.status_code, 200)


class FunctionsEndpointsTests(TenantTestCase):
    COPY = (
        "/functions/copy_from_block_text_to_sentence_text",
        "/functions/copy_from_ocr_document_to_block_text",
    )

    def test_copy_functions_need_a_project_editor(self):
        from tasks.models import FREEZED

        body = {"project_id": self.project_a.id, "export_dataset_instance_id": 1}
        for url in self.COPY:
            for user in (
                None,
                self.annotator,
                self.reviewer,
                self.checker,
                self.outsider,
            ):
                response = self.client_for(user).post(url, body, format="json")
                self.assertIn(response.status_code, (401, 403, 404), f"{user} {url}")
        self.task_a.refresh_from_db()
        self.assertNotEqual(self.task_a.task_status, FREEZED)

    def test_copy_functions_do_not_cross_organisations(self):
        body = {"project_id": self.project_b.id, "export_dataset_instance_id": 1}
        for url in self.COPY:
            for user in (self.manager, self.owner, self.admin_a):
                response = self.client_for(user).post(url, body, format="json")
                self.assertIn(response.status_code, (403, 404), f"{user} {url}")

    def test_reports_and_downloads_ignore_a_user_id_in_the_body(self):
        # The annotator names the owner as the acting user; the request is still judged as the annotator.
        report = self.client_for(self.annotator).post(
            "/functions/schedule_project_reports_email",
            {
                "workspace_id": self.ws_a.id,
                "user_id": self.owner.id,
                "annotation_statistics": True,
                "project_type": "SentenceSplitting",
                "language": "Bengali",
            },
            format="json",
        )
        self.assertIn(report.status_code, (401, 403))
        download = self.client_for(self.annotator).post(
            f"/functions/download_all_projects?workspace_id={self.ws_a.id}",
            {"user_id": self.owner.id},
            format="json",
        )
        self.assertIn(download.status_code, (401, 403))

    def test_reports_for_another_organisations_workspace_are_refused(self):
        """Complete bodies (the old test omitted `user_id` and was refused for that reason alone), with the
        jobs mocked: nothing may be queued for a workspace of another organisation."""
        with mock.patch("functions.views.schedule_mail_for_project_reports.delay") as report, mock.patch(
            "functions.views.schedule_mail_to_download_all_projects.delay"
        ) as download, mock.patch("functions.views.Lock") as lock:
            lock.return_value.lockStatus.return_value = 0
            for user in (self.manager, self.owner, self.admin_a):
                response = self.client_for(user).post(
                    "/functions/schedule_project_reports_email",
                    {
                        "workspace_id": self.ws_b.id,
                        "annotation_statistics": True,
                        "project_type": "SentenceSplitting",
                        "language": "Bengali",
                        "user_id": user.id,
                    },
                    format="json",
                )
                self.assertIn(response.status_code, (403, 404), user.email)
                response = self.client_for(user).post(
                    f"/functions/download_all_projects?workspace_id={self.ws_b.id}",
                    {"user_id": user.id},
                    format="json",
                )
                self.assertIn(response.status_code, (403, 404), user.email)
            self.assertFalse(report.called)
            self.assertFalse(download.called)
            # positive control: the same complete body for the owner's own workspace is queued
            response = self.client_for(self.owner).post(
                "/functions/schedule_project_reports_email",
                {
                    "workspace_id": self.ws_a.id,
                    "annotation_statistics": True,
                    "project_type": "SentenceSplitting",
                    "language": "Bengali",
                    "user_id": self.owner.id,
                },
                format="json",
            )
            self.assertEqual(response.status_code, 200, response.content)
            self.assertTrue(report.called)


class StatementTimeoutTests(TenantTestCase):
    def test_statement_timeout_is_configurable_per_process(self):
        import os
        import subprocess
        import sys

        code = (
            "import os;os.environ['DJANGO_SETTINGS_MODULE']='shoonya_backend.settings';"
            "from django.conf import settings;print(settings.DATABASES['default'].get('OPTIONS'))"
        )
        env = dict(os.environ, DB_STATEMENT_TIMEOUT_MS="60000")
        out = subprocess.run(
            [sys.executable, "-c", code], env=env, capture_output=True, text=True
        ).stdout
        self.assertIn("statement_timeout=60000", out)
        env.pop("DB_STATEMENT_TIMEOUT_MS")
        out = subprocess.run(
            [sys.executable, "-c", code], env=env, capture_output=True, text=True
        ).stdout
        self.assertEqual(out.strip(), "None")
