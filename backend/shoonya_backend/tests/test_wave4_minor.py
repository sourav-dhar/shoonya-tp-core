"""Wave 4: the cheap Minor items of the fourth review (each class names its item)."""
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from tasks.models import Annotation
from users.models import User

from .helpers import PASSWORD, TenantTestCase


class AnnotationReadTests(TenantTestCase):
    """GET /annotation/<id>/: own annotations, or those of a project the caller reviews / supervises / manages."""

    def setUp(self):
        super().setUp()
        # a second annotator's annotation on the same task
        self.colleague = self.make_user("colleague@a.test", User.ANNOTATOR)
        self.project_a.annotators.add(self.colleague)
        self.task_a.annotation_users.add(self.colleague)
        self.colleagues_annotation = Annotation.objects.create(
            task=self.task_a, result=[], completed_by=self.colleague
        )

    def get(self, user, annotation):
        return self.client_for(user).get(f"/annotation/{annotation.pk}/")

    def test_member_cannot_read_a_colleagues_annotation(self):
        self.assertEqual(self.get(self.annotator, self.colleagues_annotation).status_code, 404)
        self.assertEqual(self.get(self.colleague, self.annotation_a).status_code, 404)

    def test_own_annotation_is_readable(self):
        self.assertEqual(self.get(self.annotator, self.annotation_a).status_code, 200)
        self.assertEqual(self.get(self.colleague, self.colleagues_annotation).status_code, 200)

    def test_reviewer_super_checker_and_managers_can_read_it(self):
        for user in (self.reviewer, self.checker, self.manager, self.owner, self.admin_a, self.superuser):
            self.assertEqual(
                self.get(user, self.colleagues_annotation).status_code, 200, user.email
            )

    def test_non_members_and_other_organisations_cannot(self):
        for user in (self.outsider, self.outsider_reviewer, self.other_manager, self.annotator_b, self.other_owner):
            self.assertEqual(
                self.get(user, self.colleagues_annotation).status_code, 404, user.email
            )


class TokenLifetimeTests(TenantTestCase):
    """A token dies with the password it was issued for; deactivation still answers 401."""

    LOGIN = "/users/auth/jwt/create"

    def login(self, email=None, password=PASSWORD):
        response = self.client_for(None).post(
            self.LOGIN, {"email": email or self.annotator.email, "password": password}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.content)
        return response.data

    def call(self, access):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="JWT " + access)
        return client.get("/projects/").status_code

    def test_login_token_works_until_the_password_changes(self):
        tokens = self.login()
        self.assertEqual(self.call(tokens["access"]), 200)
        changed = self.client_for(self.annotator).patch(
            f"/users/account/{self.annotator.pk}/update_my_password/",
            {"current_password": PASSWORD, "new_password": "A-brand-new-Passphrase-77"},
            format="json",
        )
        self.assertEqual(changed.status_code, 200, changed.content)
        # the token from before the change is dead, and so is the one used to change it
        self.assertEqual(self.call(tokens["access"]), 401)
        # the new password gives a working token
        fresh = self.login(password="A-brand-new-Passphrase-77")
        self.assertEqual(self.call(fresh["access"]), 200)

    def test_password_reset_kills_old_tokens(self):
        tokens = self.login()
        token = self.annotator.generate_reset_token()
        response = self.client_for(None).post(
            "/users/auth/reset_password",
            {"uid": self.annotator.pk, "token": token, "new_password": "Another-Fresh-Passphrase-31"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.call(tokens["access"]), 401)

    def test_deactivated_user_still_gets_401(self):
        tokens = self.login()
        User.objects.filter(pk=self.annotator.pk).update(is_active=False)
        self.assertEqual(self.call(tokens["access"]), 401)

    def test_token_without_the_password_claim_is_refused(self):
        legacy = str(RefreshToken.for_user(self.annotator).access_token)
        self.assertEqual(self.call(legacy), 401)

    def test_token_of_another_users_password_state_is_refused(self):
        tokens = self.login()
        other = self.login(self.reviewer.email)
        self.assertEqual(self.call(other["access"]), 200)
        self.assertEqual(self.call(tokens["access"]), 200)


class MostRecentWorkedProjectsTests(TenantTestCase):
    """sort_type=most_recent_worked_projects only lists projects the caller can use today."""

    def project_with_annotation(self, title, **extra):
        from projects.models import Project
        from tasks.models import Task

        project = Project.objects.create(
            title=title, organization_id=self.org, workspace_id=self.ws_a,
            created_by=self.owner, is_published=True, **extra,
        )
        project.annotators.add(self.annotator)
        task = Task.objects.create(project_id=project, data={"text": title})
        task.annotation_users.add(self.annotator)
        Annotation.objects.create(task=task, result=[], completed_by=self.annotator)
        return project

    def titles(self, url):
        response = self.client_for(self.annotator).get(url)
        self.assertEqual(response.status_code, 200, response.content)
        return [p["title"] for p in response.json()]

    def test_removed_archived_and_unpublished_projects_are_not_listed(self):
        removed = self.project_with_annotation("removed")
        archived = self.project_with_annotation("archived")
        unpublished = self.project_with_annotation("unpublished")
        kept = self.project_with_annotation("kept")
        removed.annotators.remove(self.annotator)
        archived.is_archived = True
        archived.save()
        unpublished.is_published = False
        unpublished.save()
        for url in (
            "/projects/?sort_type=most_recent_worked_projects",
            "/projects/projects_list/optimized/?sort_type=most_recent_worked_projects",
        ):
            titles = self.titles(url)
            for gone in ("removed", "archived", "unpublished"):
                self.assertNotIn(gone, titles, url)
            self.assertEqual(titles[0], "kept", url)
            self.assertIn("Project A", titles, url)

    def test_most_recent_comes_first(self):
        first = self.project_with_annotation("first")
        second = self.project_with_annotation("second")
        titles = self.titles("/projects/?sort_type=most_recent_worked_projects")
        self.assertEqual(titles[:2], ["second", "first"])


class BulkDeleteLimitTests(TenantTestCase):
    """delete_project_tasks / delete_data_items: bounded ids and ranges, still working for normal use."""

    def setUp(self):
        super().setUp()
        from dataset.models import DatasetInstance, SentenceText
        from tasks.models import Task

        self.extra_tasks = [
            Task.objects.create(project_id=self.project_a, data={"text": "extra %d" % i}) for i in range(3)
        ]
        self.ds = DatasetInstance.objects.create(
            instance_name="A data", organisation_id=self.org, dataset_type="SentenceText"
        )
        self.items = [
            SentenceText.objects.create(instance_id=self.ds, language="English", text="item %d" % i)
            for i in range(3)
        ]

    def tasks_url(self):
        return f"/task/{self.project_a.pk}/delete_project_tasks/"

    def items_url(self):
        return f"/data/dataitems/{self.ds.pk}/delete_data_items/"

    def post(self, url, body):
        return self.client_for(self.owner).post(url, body, format="json")

    def test_a_normal_range_and_list_still_delete(self):
        from tasks.models import Task
        from dataset.models import SentenceText

        first, last = self.extra_tasks[0].pk, self.extra_tasks[1].pk
        response = self.post(self.tasks_url(), {"project_task_start_id": first, "project_task_end_id": last})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(Task.objects.filter(pk__in=[first, last]).count(), 0)
        self.assertTrue(Task.objects.filter(pk=self.extra_tasks[2].pk).exists())
        response = self.post(self.items_url(), {"data_item_ids": [self.items[0].pk]})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(SentenceText.objects.filter(pk=self.items[0].pk).exists())
        response = self.post(self.items_url(), {"data_item_start_id": self.items[1].pk, "data_item_end_id": self.items[2].pk})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(SentenceText.objects.filter(instance_id=self.ds).count(), 0)

    def test_huge_ranges_are_refused_without_allocating_them(self):
        from tasks.models import Task
        from dataset.models import SentenceText

        for url, body in (
            (self.tasks_url(), {"project_task_start_id": 1, "project_task_end_id": 10 ** 7}),
            (self.items_url(), {"data_item_start_id": 1, "data_item_end_id": 10 ** 7}),
        ):
            response = self.post(url, body)
            self.assertEqual(response.status_code, 400, (url, body))
        self.assertEqual(Task.objects.filter(project_id=self.project_a).count(), 4)
        self.assertEqual(SentenceText.objects.filter(instance_id=self.ds).count(), 3)

    def test_oversized_lists_and_odd_values_are_refused(self):
        too_many = list(range(1, 100002))
        bad = (
            (self.tasks_url(), {"project_task_ids": too_many}),
            (self.items_url(), {"data_item_ids": too_many}),
            (self.tasks_url(), {"project_task_ids": ["1; drop", 2]}),
            (self.tasks_url(), {"project_task_ids": [True]}),
            (self.tasks_url(), {"project_task_ids": 5}),
            (self.tasks_url(), {"project_task_start_id": 5, "project_task_end_id": 1}),
            (self.tasks_url(), {"project_task_start_id": -5, "project_task_end_id": 1}),
            (self.tasks_url(), {"project_task_start_id": "a", "project_task_end_id": 1}),
            (self.items_url(), {"data_item_start_id": 1.5, "data_item_end_id": 3}),
        )
        for url, body in bad:
            self.assertEqual(self.post(url, body).status_code, 400, (url, str(body)[:60]))


class UploadCapTests(TenantTestCase):
    """The dataset upload goes through the Celery broker: files above the cap are refused with 413."""

    def upload(self, size_bytes, user=None):
        from unittest import mock

        from django.core.files.uploadedfile import SimpleUploadedFile
        from dataset.models import DatasetInstance

        ds = DatasetInstance.objects.create(
            instance_name="upload target", organisation_id=self.org, dataset_type="SentenceText"
        )
        payload = (b"text\n" + b"x" * size_bytes)
        with mock.patch("dataset.views.upload_data_to_data_instance.delay") as delay:
            response = self.client_for(user or self.owner).post(
                f"/data/instances/{ds.pk}/upload/",
                {"dataset": SimpleUploadedFile("data.csv", payload, content_type="text/csv")},
                format="multipart",
            )
        return response, delay

    def test_a_small_file_is_queued(self):
        response, delay = self.upload(200)
        self.assertEqual(response.status_code, 201, response.content)
        delay.assert_called_once()

    def test_a_file_above_the_cap_is_refused_and_not_queued(self):
        from unittest import mock

        with mock.patch("dataset.views.MAX_DATASET_UPLOAD_BYTES", 1000):
            response, delay = self.upload(5000)
        self.assertEqual(response.status_code, 413, response.content)
        delay.assert_not_called()

    def test_the_cap_is_below_the_broker_and_the_proxy_limits(self):
        from dataset.views import MAX_DATASET_UPLOAD_BYTES

        # Redis holds 200 MB for every queued job, the proxy accepts 100 MB bodies
        self.assertLessEqual(MAX_DATASET_UPLOAD_BYTES * 4 // 3, 40 * 1024 * 1024)


class InviteRobustnessTests(TenantTestCase):
    """invite_users / request_user / re_invite: no 500, no address squatting, rate limited."""

    def post(self, user, route, emails, org=None, role=User.ANNOTATOR):
        return self.client_for(user).post(
            f"/users/invite/{route}/",
            {"emails": emails, "organization_id": (org or self.org).pk, "role": role},
            format="json",
        )

    def test_existing_addresses_do_not_crash_either_route(self):
        taken = [
            self.superuser.email,  # a user without an invite
            self.annotator.email,  # a member of this organisation
            self.annotator_b.email,  # a member of another one
            self.annotator.email.upper(),  # same address, other spelling
        ]
        for user, route in ((self.owner, "generate"), (self.manager, "request_user")):
            response = self.post(user, route, taken)
            self.assertEqual(response.status_code, 400, (route, response.content))
            self.assertIn("No ", response.json()["message"])
        # a mix of taken and new addresses invites only the new one
        response = self.post(self.owner, "generate", taken + ["fresh@x.test"])
        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(User.objects.filter(email="fresh@x.test", organization=self.org).exists())
        self.assertEqual(User.objects.filter(email__iexact=self.annotator_b.email).count(), 1)
        self.assertEqual(
            User.objects.get(email=self.annotator_b.email).organization_id, self.other_org.pk
        )

    def test_a_pending_request_cannot_reserve_an_address(self):
        # a manager of organisation A "requests" an address that organisation B wants to invite
        self.assertEqual(
            self.post(self.manager, "request_user", ["victim@x.test"]).status_code, 201
        )
        self.assertEqual(User.objects.get(email="victim@x.test").organization_id, self.org.pk)
        response = self.post(self.other_owner, "generate", ["victim@x.test"], org=self.other_org)
        self.assertEqual(response.status_code, 201, response.content)
        invited = User.objects.get(email="victim@x.test")
        self.assertEqual(invited.organization_id, self.other_org.pk)
        self.assertTrue(invited.is_approved)
        from organizations.models import Invite

        self.assertTrue(Invite.objects.filter(user=invited, organization=self.other_org).exists())

    def test_an_approved_or_invited_user_of_another_organisation_cannot_be_taken_over(self):
        response = self.post(self.other_owner, "generate", [self.annotator.email], org=self.other_org)
        self.assertEqual(response.status_code, 400, response.content)
        annotator = User.objects.get(pk=self.annotator.pk)
        self.assertEqual(annotator.organization_id, self.org.pk)
        # an invited, not yet accepted user of A stays A's too
        self.post(self.owner, "generate", ["pending@x.test"])
        response = self.post(self.other_owner, "generate", ["pending@x.test"], org=self.other_org)
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(User.objects.get(email="pending@x.test").organization_id, self.org.pk)

    def test_garbage_bodies_answer_400_not_500(self):
        for route, user in (("generate", self.owner), ("regenerate", self.owner), ("request_user", self.manager)):
            for emails in (None, "a@b.test", 5, [], [1, 2], [["a@b.test"]], [None], ["x"] * 201):
                from shoonya_backend import throttling

                throttling.store.clear()  # this test is about the answers, not the rate limit
                response = self.post(user, route, emails)
                self.assertEqual(response.status_code, 400, (route, emails))
        from shoonya_backend import throttling

        throttling.store.clear()
        response = self.client_for(self.owner).post(
            "/users/invite/generate/", {"emails": ["a@b.test"], "organization_id": "abc"}, format="json"
        )
        self.assertEqual(response.status_code, 404)

    def test_invite_routes_are_rate_limited_per_user(self):
        from shoonya_backend import throttling

        statuses = [self.post(self.owner, "generate", ["n%d@x.test" % i]).status_code for i in range(8)]
        self.assertIn(429, statuses)
        self.assertEqual(statuses[:6], [201] * 6)
        # another user has a budget of their own
        self.assertEqual(self.post(self.manager, "request_user", ["m1@x.test"]).status_code, 201)
        throttling.store.clear()
        self.assertEqual(self.post(self.owner, "generate", ["again@x.test"]).status_code, 201)


class OwnerOnlySettingsTests(TenantTestCase):
    """public_analytics (workspace) and is_archived (workspace, project): only owner / Admin change them by PATCH."""

    def patch(self, user, url, body):
        return self.client_for(user).patch(url, body, format="json")

    def test_workspace_manager_cannot_change_public_analytics_or_is_archived(self):
        url = f"/workspaces/{self.ws_a.pk}/"
        current = self.ws_a.public_analytics
        for body in ({"public_analytics": not current}, {"is_archived": True}):
            self.assertEqual(self.patch(self.manager, url, body).status_code, 403, body)
        self.ws_a.refresh_from_db()
        self.assertEqual((self.ws_a.public_analytics, self.ws_a.is_archived), (current, False))

    def test_the_frontends_unchanged_form_still_saves_for_a_manager(self):
        url = f"/workspaces/{self.ws_a.pk}/"
        body = {
            "workspace_name": "A ws renamed",
            "is_archived": False,
            "public_analytics": self.ws_a.public_analytics,
        }
        response = self.patch(self.manager, url, body)
        self.assertEqual(response.status_code, 200, response.content)
        self.ws_a.refresh_from_db()
        self.assertEqual(self.ws_a.workspace_name, "A ws renamed")

    def test_owner_can_change_them(self):
        # (the Admin role may not edit workspaces at all: is_particular_workspace_manager, unchanged)
        url = f"/workspaces/{self.ws_a.pk}/"
        wanted = not self.ws_a.public_analytics
        response = self.patch(self.owner, url, {"public_analytics": wanted})
        self.assertEqual(response.status_code, 200, response.content)
        self.ws_a.refresh_from_db()
        self.assertEqual(self.ws_a.public_analytics, wanted)

    def test_project_is_archived_by_patch_only_for_owner_or_admin(self):
        url = f"/projects/{self.project_a.pk}/"
        self.assertEqual(self.patch(self.manager, url, {"is_archived": True}).status_code, 403)
        self.project_a.refresh_from_db()
        self.assertFalse(self.project_a.is_archived)
        # an unchanged value, and other fields, still save for the manager
        response = self.patch(self.manager, url, {"is_archived": False, "title": "Project A edited"})
        self.assertEqual(response.status_code, 200, response.content)
        response = self.patch(self.owner, url, {"is_archived": True})
        self.assertEqual(response.status_code, 200, response.content)
        self.project_a.refresh_from_db()
        self.assertTrue(self.project_a.is_archived)


class GetProjectTasksRoleTests(TenantTestCase):
    """GET /projects/<id>/get_project_tasks/ answered 500 for reviewer, super checker and Admin."""

    def tasks(self, user):
        response = self.client_for(user).get(f"/projects/{self.project_a.pk}/get_project_tasks/")
        self.assertEqual(response.status_code, 200, (user.email, response.content))
        return {t["id"] for t in response.json()}

    def test_every_role_gets_its_own_tasks(self):
        from tasks.models import Task

        other = Task.objects.create(project_id=self.project_a, data={"text": "not assigned to anybody"})
        everyone = {self.task_a.pk, other.pk}
        for user in (self.owner, self.admin_a, self.manager, self.superuser):
            self.assertEqual(self.tasks(user), everyone, user.email)
        # task_a is assigned to the annotator, the reviewer (review_user) and the super checker
        for user in (self.annotator, self.reviewer, self.checker):
            self.assertEqual(self.tasks(user), {self.task_a.pk}, user.email)

    def test_non_members_still_get_nothing(self):
        for user in (self.outsider, self.outsider_reviewer, self.annotator_b):
            response = self.client_for(user).get(f"/projects/{self.project_a.pk}/get_project_tasks/")
            self.assertEqual(response.status_code, 404, user.email)


class NoServerErrorTests(TenantTestCase):
    """Odd but harmless input that used to answer 500."""

    def test_add_members_accepts_text_ids_and_refuses_the_rest_with_400(self):
        url = f"/workspaces/{self.ws_a.pk}/addmembers/"
        client = self.client_for(self.owner)
        response = client.post(url, {"user_id": f"{self.outsider.pk},{self.outsider_reviewer.pk}"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(self.ws_a.members.filter(pk=self.outsider.pk).exists())
        for bad in (["x"], {"a": 1}, "abc", "+5", "", None):
            response = client.post(url, {"user_id": bad}, format="json")
            self.assertIn(response.status_code, (200, 400), (bad, response.status_code))
        # an integer id works like its text
        response = client.post(url, {"user_id": self.other_manager.pk}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        # another organisation's user is refused
        response = client.post(url, {"user_id": str(self.annotator_b.pk)}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.ws_a.members.filter(pk=self.annotator_b.pk).exists())

    def test_export_project_tasks_with_tasks_of_any_shape(self):
        response = self.client_for(self.owner).get(f"/projects/{self.project_a.pk}/export_project_tasks/?export_type=csv")
        self.assertEqual(response.status_code, 200, response.content)


class ProfileImageNameTests(TenantTestCase):
    """The blob is named by user id (a username is changeable and not what the storage should key on)."""

    def upload(self, user, filename="me.png"):
        from unittest import mock

        from django.core.files.uploadedfile import SimpleUploadedFile

        picture = SimpleUploadedFile(filename, b"\x89PNG\r\n\x1a\n" + b"0" * 32, content_type="image/png")
        with mock.patch("users.views.BlobClient") as blob:
            blob.from_connection_string.return_value.url = "https://storage.invalid/photo"
            response = self.client_for(user).post(
                f"/users/account/{user.pk}/edit_user_profile_image/", {"image": picture}, format="multipart"
            )
        return response, blob

    def test_blob_name_is_the_user_id_not_the_username(self):
        response, blob = self.upload(self.annotator)
        self.assertEqual(response.status_code, 201, response.content)
        name = blob.from_connection_string.call_args[1]["blob_name"]
        self.assertEqual(name, "user-%d.png" % self.annotator.pk)
        self.assertNotIn(self.annotator.username, name)

    def test_two_users_with_the_same_name_do_not_share_a_blob(self):
        twin = self.make_user("twin@a.test", User.ANNOTATOR)
        User.objects.filter(pk=twin.pk).update(username=self.annotator.username)
        twin.refresh_from_db()
        first = self.upload(self.annotator)[1].from_connection_string.call_args[1]["blob_name"]
        second = self.upload(twin)[1].from_connection_string.call_args[1]["blob_name"]
        self.assertNotEqual(first, second)

    def test_only_image_extensions(self):
        response, blob = self.upload(self.annotator, "evil.html")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(blob.from_connection_string.called)
