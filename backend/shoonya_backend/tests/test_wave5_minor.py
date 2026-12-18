"""Wave 5, Minor items of review 5: M1 (workspace filter in removemembers), M2 (dataset sharing on project
creation), M3 (editor check of two project routes), M4 (JSON key whitelist), M5 (purpose claim of reset tokens),
M7 (formula injection in exports)."""
import csv
import io
import os
import tempfile
from datetime import datetime, timedelta
from unittest import mock

import jwt

from dataset.models import DatasetInstance, SentenceText
from filters.lookups import LookupRefused, clean_lookup_key, filterable_fields
from projects.models import Project
from tasks.models import ANNOTATED, Annotation, Task
from users.models import User
from utils.csv_safe import escape_cell, escape_csv_file, escape_row, safe_to_csv

from .helpers import RESET_SECRET, TenantTestCase


class RemoveMembersWorkspaceTests(TenantTestCase):
    """M1: removing somebody from a workspace freezes them in the projects of THAT workspace only."""

    def test_projects_of_other_workspaces_are_untouched(self):
        other = Project.objects.create(
            title="Other ws project", organization_id=self.org, workspace_id=self.ws_a2,
            created_by=self.owner, is_published=True,
        )
        other.annotators.add(self.annotator)
        t = Task.objects.create(project_id=other, data={"text": "x"}, task_status="incomplete")
        t.annotation_users.add(self.annotator)
        self.ws_a.members.add(self.annotator)
        r = self.client_for(self.manager).post(
            f"/workspaces/{self.ws_a.id}/removemembers/", {"user_id": self.annotator.id}, format="json"
        )
        self.assertEqual(r.status_code, 200, r.content[:200])
        self.assertTrue(self.project_a.frozen_users.filter(pk=self.annotator.pk).exists())
        self.assertFalse(other.frozen_users.filter(pk=self.annotator.pk).exists())
        self.assertTrue(t.annotation_users.filter(pk=self.annotator.pk).exists())
        self.assertTrue(self.ws_a.frozen_users.filter(pk=self.annotator.pk).exists())
        self.assertFalse(self.ws_a2.frozen_users.filter(pk=self.annotator.pk).exists())


class DatasetSharingTests(TenantTestCase):
    """M2: a manager builds projects only from datasets shared with them."""

    def body(self, ds):
        return {
            "title": "x", "organization_id": self.org.pk, "workspace_id": self.ws_a.pk,
            "project_type": "MonolingualTranslation", "project_mode": "Annotation",
            "dataset_id": [ds.pk], "required_annotators_per_task": 1, "sampling_mode": "f",
            "sampling_parameters_json": {}, "variable_parameters": {}, "filter_string": "",
            "tgt_language": "Hindi", "src_language": "English",
        }

    def make_dataset(self, **kw):
        ds = DatasetInstance.objects.create(
            instance_name="d", organisation_id=self.org, dataset_type="SentenceText", **kw
        )
        SentenceText.objects.create(instance_id=ds, language="English", text="t")
        return ds

    def create(self, user, ds):
        with mock.patch("projects.views.create_parameters_for_task_creation.delay") as job:
            r = self.client_for(user).post("/projects/", self.body(ds), format="json")
        return r, job

    def test_unshared_dataset_is_refused_and_nothing_is_queued(self):
        ds = self.make_dataset(public_to_managers=False)
        r, job = self.create(self.manager, ds)
        self.assertEqual(r.status_code, 400, r.content[:200])
        job.assert_not_called()
        self.assertFalse(Project.objects.filter(title="x").exists())

    def test_shared_datasets_and_owners_still_work(self):
        public = self.make_dataset(public_to_managers=True)
        added = self.make_dataset(public_to_managers=False)
        added.users.add(self.manager)
        for ds in (public, added):
            r, job = self.create(self.manager, ds)
            self.assertEqual(r.status_code, 201, r.content[:200])
            job.assert_called_once()
        private = self.make_dataset(public_to_managers=False)
        r, job = self.create(self.owner, private)
        self.assertEqual(r.status_code, 201, r.content[:200])

    def test_copy_functions_need_access_to_the_target_dataset(self):
        private = self.make_dataset(public_to_managers=False)
        r = self.client_for(self.manager).post(
            "/functions/copy_from_block_text_to_sentence_text",
            {"project_id": self.project_a.pk, "export_dataset_instance_id": private.pk},
            format="json",
        )
        self.assertIn(r.status_code, (403, 404), r.content[:200])


class EditorOnlyRoutesTests(TenantTestCase):
    """M3: a manager of ANOTHER workspace who is merely a member of the project cannot use manager routes."""

    def test_member_manager_of_another_workspace_is_refused(self):
        self.project_a.annotators.add(self.other_manager)
        before = dict(Task.objects.get(pk=self.task_a.pk).data)
        c = self.client_for(self.other_manager)
        for route in ("export_project_tasks", "change_task_language_field_to_project_target_language"):
            r = c.get(f"/projects/{self.project_a.id}/{route}/")
            self.assertEqual(r.status_code, 403, route)
        self.assertEqual(before, Task.objects.get(pk=self.task_a.pk).data)

    def test_the_workspace_manager_and_owner_still_can(self):
        for user in (self.manager, self.owner):
            r = self.client_for(user).get(
                f"/projects/{self.project_a.id}/change_task_language_field_to_project_target_language/"
            )
            self.assertEqual(r.status_code, 200, user.email)
            r = self.client_for(user).get(f"/projects/{self.project_a.id}/export_project_tasks/?export_type=json")
            self.assertEqual(r.status_code, 200, user.email)


class JsonKeyWhitelistTests(TenantTestCase):
    """M4: a trailing ``regex``, ``in``, ``range`` or ``has_key`` on a JSON field is not a key."""

    def test_trailing_lookup_names_are_refused(self):
        fields = filterable_fields(Task)
        for name in ("regex", "iregex", "in", "range", "has_key", "has_keys", "has_any_keys", "contained_by"):
            with self.assertRaises(LookupRefused, msg=name):
                clean_lookup_key("data__text__" + name, fields)
            with self.assertRaises(LookupRefused, msg=name):
                clean_lookup_key("data__" + name, fields)

    def test_ordinary_keys_and_operators_pass(self):
        fields = filterable_fields(Task)
        for key in ("data__text", "data__text__icontains", "data__a__b__startswith", "task_status", "id__gte"):
            clean_lookup_key(key, fields)


class ResetTokenPurposeTests(TenantTestCase):
    """M5: only a token issued for password reset is a reset token."""

    def test_a_token_without_the_purpose_is_not_a_reset_token(self):
        payload = {
            "user_id": self.annotator.pk,
            "exp": datetime.utcnow() + timedelta(hours=1),
            "pwd": self.annotator._password_fingerprint(),
        }
        for extra in ({}, {"purpose": "other"}, {"purpose": "password_reset", "token_type": "access"}):
            token = jwt.encode(dict(payload, **extra), RESET_SECRET, algorithm="HS256")
            self.assertFalse(self.annotator.verify_reset_token(token), extra)

    def test_an_access_token_is_not_a_reset_token_even_with_equal_secrets(self):
        from users.authentication import tokens_for

        with mock.patch.dict(os.environ, {"SECRET_KEY_RESET_PASSWORD": "same-secret-for-both"}):
            access = jwt.encode(
                dict(
                    user_id=self.annotator.pk,
                    exp=datetime.utcnow() + timedelta(hours=1),
                    pwd=self.annotator._password_fingerprint(),
                    token_type="access",
                ),
                "same-secret-for-both",
                algorithm="HS256",
            )
            self.assertFalse(self.annotator.verify_reset_token(access))
            self.assertTrue(self.annotator.verify_reset_token(self.annotator.generate_reset_token()))


class FormulaEscapeTests(TenantTestCase):
    """M7: cells that start a formula are written as text."""

    def test_cells(self):
        for bad in ("=1+1", "+cmd", "-cmd|' /C calc'!A0", "@SUM(1)", "\tx", "\rx"):
            self.assertEqual(escape_cell(bad), "'" + bad)
        for ok in ("hello", "", "-3", "+1.5", "-0.25e3", "3", None, 5, "a=b", "नमस्ते"):
            self.assertEqual(escape_cell(ok), ok)
        self.assertEqual(escape_row(["=x", 1, "y"]), ["'=x", 1, "y"])

    def test_dataframe_export(self):
        import pandas as pd

        df = pd.DataFrame({"=name": ["=HYPERLINK(\"http://evil\")", "fine"], "n": [-1, 2]})
        out = safe_to_csv(df, index=False)
        rows = list(csv.reader(io.StringIO(out)))
        self.assertEqual(rows[0], ["'=name", "n"])
        self.assertEqual(rows[1], ["'=HYPERLINK(\"http://evil\")", "-1"])

    def test_file_rewrite_keeps_quoting_and_newlines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "x.csv")
            with open(path, "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerows([["a", "b"], ["=1+1", 'multi\nline, "quoted"'], ["-5", "@x"]])
            escape_csv_file(path)
            rows = list(csv.reader(open(path, newline="", encoding="utf-8")))
        self.assertEqual(rows, [["a", "b"], ["'=1+1", 'multi\nline, "quoted"'], ["-5", "'@x"]])

    def test_dataset_download_is_escaped(self):
        ds = DatasetInstance.objects.create(instance_name="d", organisation_id=self.org, dataset_type="SentenceText")
        ds.users.add(self.owner)
        SentenceText.objects.create(instance_id=ds, language="English", text='=HYPERLINK("http://evil","x")')
        r = self.client_for(self.owner).get(f"/data/instances/{ds.pk}/download/?export_type=csv")
        self.assertEqual(r.status_code, 200)
        body = b"".join(r.streaming_content).decode()
        self.assertIn("'=HYPERLINK", body)
        self.assertNotIn(",=HYPERLINK", body.replace('"', ""))


class ProjectExportEscapeTests(TenantTestCase):
    def test_converter_csv_export_is_escaped(self):
        from types import SimpleNamespace

        from label_studio_tools.core.label_config import parse_config

        from tasks import models as task_models

        config = (
            '<View><Text name="text" value="$text"/>'
            '<TextArea name="t" toName="text"/></View>'
        )
        project = SimpleNamespace(
            id=424243, title="export check", label_config=config,
            tasks=SimpleNamespace(count=lambda: 1), get_parsed_config=lambda: parse_config(config),
        )
        tasks = [
            {
                "id": 1,
                "data": {"text": "=1+1"},
                "annotations": [
                    {"id": 1, "result": [{"from_name": "t", "to_name": "text", "type": "textarea",
                                          "value": {"text": ["=HYPERLINK(\"http://evil\")"]}}]}
                ],
            }
        ]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            task_models, "EXPORT_DIR", os.path.join(tmp, "exports")
        ), mock.patch.object(task_models.Annotation, "objects") as annotations:
            annotations.filter.return_value.count.return_value = 0
            stream, _, filename = task_models.DataExport.generate_export_file(
                project, tasks, "CSV", False, {}
            )
            text = stream.read().decode("utf-8")
        self.assertTrue(filename.endswith(".csv"))
        cells = [c for row in csv.reader(io.StringIO(text)) for c in row]
        self.assertIn("'=1+1", cells)
        self.assertIn("'=HYPERLINK(\"http://evil\")", cells)
        self.assertNotIn("=1+1", cells)


class PasswordChangeTokensTests(TenantTestCase):
    """The password-change answer carries fresh tokens (the old ones died with the old password)."""

    def test_fresh_tokens_work_and_old_ones_do_not(self):
        from rest_framework.test import APIClient

        from .helpers import PASSWORD

        old = self.client_for(self.annotator)
        r = old.patch(
            f"/users/account/{self.annotator.pk}/update_my_password/",
            {"current_password": PASSWORD, "new_password": "Brand-New-Passw0rd-42"},
            format="json",
        )
        self.assertEqual(r.status_code, 200, r.content[:200])
        data = r.json()
        self.assertEqual(data["message"], "User password changed.")
        self.assertEqual(old.get("/users/account/me/fetch/").status_code, 401)
        fresh = APIClient()
        fresh.credentials(HTTP_AUTHORIZATION="JWT " + data["access"])
        self.assertEqual(fresh.get("/users/account/me/fetch/").status_code, 200)


class OddBodyTypeTests(TenantTestCase):
    """M6: a body or query value of the wrong type is a 400, never a 500."""

    def test_num_tasks_must_be_a_whole_number(self):
        from projects.views import parse_num_tasks
        from rest_framework.exceptions import ParseError

        for ok, expected in ((5, 5), ("7", 7), (10000, 10000)):
            self.assertEqual(parse_num_tasks(ok), expected)
        for bad in ("x", "1.5", 1.5, True, None, [1], {"a": 1}, 0, -1, 10001, "٣", "9999999"):
            with self.assertRaises(ParseError, msg=repr(bad)):
                parse_num_tasks(bad)

    def test_pull_routes_refuse_odd_num_tasks_without_a_500(self):
        for user, route in (
            (self.annotator, "assign_new_tasks"),
            (self.reviewer, "assign_new_review_tasks"),
            (self.checker, "assign_new_supercheck_tasks"),
        ):
            for bad in ("x", {"a": 1}, 1.5, [1]):
                r = self.client_for(user).post(
                    f"/projects/{self.project_a.id}/{route}/", {"num_tasks": bad}, format="json"
                )
                self.assertNotEqual(r.status_code, 500, (route, bad))

    def test_next_with_a_dict_current_task_id(self):
        for bad in ({"a": 1}, [1], "x"):
            r = self.client_for(self.annotator).post(
                f"/projects/{self.project_a.id}/next/", {"current_task_id": bad}, format="json"
            )
            self.assertNotEqual(r.status_code, 500, bad)

    def test_deeply_nested_status_lists(self):
        c = self.client_for(self.annotator)
        for name in ("annotation_status", "review_status", "supercheck_status", "task_status"):
            for value in ("[" * 5000, "[" * 150 + "]" * 150, "(" * 900, "x" * 3000, "__import__('os')"):
                r = c.get("/task/", {"project_id": self.project_a.id, name: value})
                self.assertNotEqual(r.status_code, 500, (name, len(value)))

    def test_ids_shaped_as_dict_or_list_in_lookups_are_400(self):
        c = self.client_for(self.owner)
        for route, body in (
            ("/users/account/enable_email/", {"user_id": {"id": 1}, "enable_mail": True}),
            (f"/workspaces/{self.ws_a.id}/removemembers/", {"user_id": {"id": 1}}),
            (f"/workspaces/{self.ws_a.id}/remove_frozen_user/", {"ids": [{"id": 1}]}),
        ):
            r = c.post(route, body, format="json")
            self.assertIn(r.status_code, (400, 404), (route, r.status_code))

    def test_enable_email_does_not_reveal_who_exists_elsewhere(self):
        c = self.client_for(self.manager)
        unknown = c.post("/users/account/enable_email/", {"user_id": 987654, "enable_mail": True}, format="json")
        elsewhere = c.post(
            "/users/account/enable_email/", {"user_id": self.annotator_b.id, "enable_mail": True}, format="json"
        )
        self.assertEqual((unknown.status_code, unknown.json()), (elsewhere.status_code, elsewhere.json()))
        self.annotator_b.refresh_from_db()
        self.assertTrue(self.annotator_b.enable_mail in (True, False))


class ExportResultsAreForEditorsTests(TenantTestCase):
    """M9: the Celery results of a project's exports are read by the people who run the project."""

    def test_members_without_edit_rights_are_refused(self):
        url = f"/projects/{self.project_a.id}/get_async_task_results/?task_name=x"
        for user in (self.annotator, self.reviewer, self.checker):
            self.assertEqual(self.client_for(user).get(url).status_code, 403, user.email)
        for user in (self.manager, self.owner):
            self.assertNotEqual(self.client_for(user).get(url).status_code, 403, user.email)
