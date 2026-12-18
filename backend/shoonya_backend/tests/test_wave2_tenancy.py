"""K2, I1-I5: data of one organisation (or one project) is invisible and untouchable for outsiders."""
from unittest import mock

from organizations.models import Organization
from projects.models import Project
from tasks.models import Annotation, Task
from users.models import User

from .helpers import PASSWORD, TenantTestCase

DENIED = (401, 403, 404, 405)  # 405: PUT is not supported on these routes


class CrossOrganisationTests(TenantTestCase):
    """Every role of organisation A, and anonymous, against the data of organisation B."""

    def actors(self):
        return {
            "annotator": self.annotator,
            "reviewer": self.reviewer,
            "checker": self.checker,
            "manager": self.manager,
            "owner": self.owner,
            "admin": self.admin_a,
            "anonymous": None,
        }

    def assert_all_denied(self, method, url, body=None):
        for name, user in self.actors().items():
            response = getattr(self.client_for(user), method)(
                url, body or {}, format="json"
            )
            self.assertIn(
                response.status_code, DENIED, f"{name} {method.upper()} {url}"
            )

    def test_tasks_of_another_organisation(self):
        tb = self.task_b.id
        self.assert_all_denied("get", f"/task/{tb}/")
        self.assert_all_denied("patch", f"/task/{tb}/", {"data": {"text": "tampered"}})
        self.assert_all_denied("patch", f"/task/{tb}/", {"task_status": "skipped"})
        self.assert_all_denied("put", f"/task/{tb}/", {"data": {"text": "tampered"}})
        self.assert_all_denied("delete", f"/task/{tb}/")
        self.assert_all_denied("get", f"/task/{tb}/annotations/")
        self.assert_all_denied("get", f"/task/{tb}/predictions/")
        self.assert_all_denied(
            "post", f"/task/{tb}/assign/", {"user_ids": [self.annotator.id]}
        )
        self.task_b.refresh_from_db()
        self.assertEqual(self.task_b.data, {"text": "org B secret"})
        self.assertEqual(self.task_b.task_status, "incomplete")
        self.assertTrue(Task.objects.filter(pk=tb).exists())

    def test_creating_tasks_in_another_organisations_project(self):
        before = Task.objects.count()
        self.assert_all_denied(
            "post", "/task/", {"project_id": self.project_b.id, "data": {"x": 1}}
        )
        self.assertEqual(Task.objects.count(), before)

    def test_annotations_of_another_organisation(self):
        ab = self.annotation_b.id
        self.assert_all_denied("get", f"/annotation/{ab}/")
        self.assert_all_denied(
            "patch", f"/annotation/{ab}/", {"task_id": self.task_b.id, "result": []}
        )
        self.assert_all_denied("put", f"/annotation/{ab}/", {"result": [{"x": 1}]})
        self.assert_all_denied("delete", f"/annotation/{ab}/")
        self.assert_all_denied(
            "post",
            "/annotation/",
            {"task": self.task_b.id, "completed_by": self.annotator.id, "result": []},
        )
        self.annotation_b.refresh_from_db()
        self.assertEqual(self.annotation_b.result, [])
        self.assertTrue(Annotation.objects.filter(pk=ab).exists())
        self.assertEqual(Annotation.objects.filter(task=self.task_b).count(), 1)

    def test_predictions_cannot_be_written_by_outsiders(self):
        self.assert_all_denied(
            "post", "/prediction/", {"task": self.task_b.id, "result": []}
        )

    def test_projects_of_another_organisation(self):
        pb = self.project_b.id
        self.assert_all_denied("get", f"/projects/{pb}/")
        self.assert_all_denied("patch", f"/projects/{pb}/", {"title": "hijacked"})
        self.assert_all_denied("delete", f"/projects/{pb}/")
        self.assert_all_denied("post", f"/projects/{pb}/archive/")
        self.assert_all_denied("get", f"/projects/{pb}/export_project_tasks/")
        self.assert_all_denied(
            "get", f"/projects/{pb}/get_async_task_results/?task_name=x"
        )
        self.assert_all_denied("post", f"/task/{pb}/delete_project_tasks/", {})
        self.project_b.refresh_from_db()
        self.assertEqual(self.project_b.title, "Project B")
        self.assertFalse(self.project_b.is_archived)

    def test_users_and_organisations_of_another_organisation(self):
        other = self.annotator_b
        self.assert_all_denied("get", f"/users/account/{other.id}/fetch/")
        self.assert_all_denied(
            "patch",
            f"/users/account/{other.id}/edit_user_details/",
            {"role": 2, "is_active": True},
        )
        self.assert_all_denied(
            "post", f"/users/account/{other.id}/edit_user_profile_image/"
        )
        self.assert_all_denied("get", f"/organizations/{self.other_org.id}/")
        self.assert_all_denied("get", f"/organizations/{self.other_org.id}/users/")
        self.assert_all_denied(
            "patch", f"/organizations/{self.other_org.id}/", {"title": "x"}
        )
        self.assert_all_denied(
            "patch",
            f"/organizations/{self.other_org.id}/",
            {"title": "x", "organization": self.org.id},
        )
        self.assert_all_denied("get", f"/workspaces/{self.ws_b.id}/")
        self.assert_all_denied("get", f"/workspaces/{self.ws_b.id}/members/")
        other.refresh_from_db()
        self.assertEqual(other.role, User.ANNOTATOR)
        self.assertEqual(Organization.objects.get(pk=self.other_org.pk).title, "Org B")

    def test_organisation_lists_are_scoped_and_hide_other_creators(self):
        self.other_org.created_by = self.other_owner
        self.other_org.save()
        for user in (self.annotator, self.owner, self.admin_a):
            response = self.client_for(user).get("/organizations/")
            self.assertEqual(response.status_code, 200)
            body = response.content.decode()
            self.assertIn("Org A", body)
            self.assertNotIn("Org B", body)
            self.assertNotIn(self.other_owner.email, body)
        self.assertEqual(self.client_for(None).get("/organizations/").status_code, 401)

    def test_organisation_members_list_is_for_managers_of_that_organisation(self):
        url = f"/organizations/{self.org.id}/users/"
        for user in (self.annotator, self.reviewer, self.checker):
            self.assertEqual(
                self.client_for(user).get(url).status_code, 403, user.email
            )
        for user in (self.manager, self.owner, self.admin_a):
            response = self.client_for(user).get(url)
            self.assertEqual(response.status_code, 200, user.email)
            self.assertNotIn(self.annotator_b.email, response.content.decode())

    def test_creating_organisations_and_projects_in_other_organisations(self):
        self.assertEqual(
            self.client_for(self.owner)
            .post("/organizations/", {"title": "mine"}, format="json")
            .status_code,
            403,
        )
        project_count = Project.objects.count()
        body = {
            "title": "x",
            "project_mode": "Collection",
            "project_type": "SentenceSplitting",
            "workspace_id": self.ws_b.id,
            "organization_id": self.other_org.id,
        }
        for user in (
            self.annotator,
            self.reviewer,
            self.manager,
            self.owner,
            self.admin_a,
        ):
            response = self.client_for(user).post("/projects/", body, format="json")
            self.assertIn(response.status_code, DENIED + (400,), user.email)
        self.assertEqual(Project.objects.count(), project_count)

    def test_rejecting_and_approving_users_of_other_organisations(self):
        pending = self.make_user(
            "pend@b.test", User.ANNOTATOR, org=self.other_org, is_approved=False
        )
        reject = self.client_for(self.owner).delete(
            f"/users/invite/reject_user/?userId={pending.id}"
        )
        approve = self.client_for(self.owner).post(
            f"/users/invite/approve_user/?userId={pending.id}"
        )
        self.assertIn(reject.status_code, DENIED)
        self.assertIn(approve.status_code, DENIED)
        pending.refresh_from_db()
        self.assertFalse(pending.is_approved)

    def test_re_invite_does_not_reach_other_organisations(self):
        from organizations.models import Invite

        invitee = self.make_user(
            "inv@b.test", User.ANNOTATOR, org=self.other_org, has_accepted_invite=False
        )
        Invite.objects.create(
            user=invitee, organization=self.other_org, invite_code="ZZZZZZZZZZ"
        )
        from django.core import mail

        mail.outbox.clear()
        response = self.client_for(self.owner).post(
            "/users/invite/regenerate/", {"emails": [invitee.email]}, format="json"
        )
        self.assertEqual(
            len(mail.outbox), 0
        )  # nothing was sent to the other organisation's invitee

    def test_invite_messages_do_not_reveal_invites_of_other_organisations(self):
        from organizations.models import Invite

        invitee = self.make_user(
            "inv2@b.test", User.ANNOTATOR, org=self.other_org, has_accepted_invite=False
        )
        Invite.objects.create(
            user=invitee, organization=self.other_org, invite_code="YYYYYYYYYY"
        )
        response = self.client_for(self.owner).post(
            "/users/invite/generate/",
            {"emails": [invitee.email], "organization_id": self.org.id, "role": 1},
            format="json",
        )
        self.assertNotIn("already sent", response.content.decode())


class SameOrganisationNonMemberTests(TenantTestCase):
    """Same organisation, but not a member of the project (or not manager of its workspace)."""

    def outsiders(self):
        return {
            "outsider annotator": self.outsider,
            "outsider reviewer": self.outsider_reviewer,
            "manager of another workspace": self.other_manager,
        }

    def test_outsiders_see_and_change_nothing(self):
        ta, pa, aa = self.task_a.id, self.project_a.id, self.annotation_a.id
        for name, user in self.outsiders().items():
            client = self.client_for(user)
            for method, url, body in (
                ("get", f"/task/{ta}/", None),
                ("patch", f"/task/{ta}/", {"data": {"text": "x"}}),
                ("patch", f"/task/{ta}/", {"task_status": "skipped"}),
                ("delete", f"/task/{ta}/", None),
                ("get", f"/task/{ta}/annotations/", None),
                ("get", f"/annotation/{aa}/", None),
                ("patch", f"/annotation/{aa}/", {"task_id": ta, "result": []}),
                ("delete", f"/annotation/{aa}/", None),
                ("get", f"/projects/{pa}/", None),
                ("patch", f"/projects/{pa}/", {"title": "x"}),
                ("delete", f"/projects/{pa}/", None),
            ):
                response = getattr(client, method)(url, body or {}, format="json")
                self.assertIn(response.status_code, DENIED, f"{name} {method} {url}")
        self.task_a.refresh_from_db()
        self.assertEqual(self.task_a.data, {"text": "org A text"})
        self.assertEqual(self.task_a.task_status, "incomplete")
        self.assertTrue(Annotation.objects.filter(pk=aa).exists())
        self.project_a.refresh_from_db()
        self.assertEqual(self.project_a.title, "Project A")

    def test_project_lists_only_show_member_projects(self):
        response = self.client_for(self.outsider).get("/projects/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    def test_members_cannot_edit_or_delete_tasks_but_can_skip(self):
        ta = self.task_a.id
        for user in (self.annotator, self.reviewer, self.checker):
            client = self.client_for(user)
            self.assertEqual(
                client.patch(
                    f"/task/{ta}/", {"data": {"text": "x"}}, format="json"
                ).status_code,
                403,
            )
            self.assertEqual(
                client.patch(
                    f"/task/{ta}/", {"task_status": "reviewed"}, format="json"
                ).status_code,
                403,
            )
            self.assertEqual(client.delete(f"/task/{ta}/").status_code, 403)
            self.assertEqual(
                client.post(
                    f"/task/{ta}/assign/", {"user_ids": [user.id]}, format="json"
                ).status_code,
                403,
            )
        self.task_a.refresh_from_db()
        self.assertEqual(self.task_a.data, {"text": "org A text"})
        # The annotation screen's "skip" PATCH is allowed through. (The model has no "skipped" task
        # status, so the serializer answers 400 exactly as it always did; the point is that it is not a 403.)
        response = self.client_for(self.annotator).patch(
            f"/task/{ta}/", {"task_status": "skipped"}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_editors_can_manage_tasks(self):
        ta = self.task_a.id
        for editor in (self.manager, self.owner, self.admin_a):
            response = self.client_for(editor).patch(
                f"/task/{ta}/", {"data": {"text": f"by {editor.id}"}}, format="json"
            )
            self.assertEqual(response.status_code, 200, editor.email)
        self.task_a.refresh_from_db()
        self.assertEqual(self.task_a.data["text"], f"by {self.admin_a.id}")
        # assigning is limited to people of the same organisation
        response = self.client_for(self.owner).post(
            f"/task/{ta}/assign/", {"user_ids": [self.annotator_b.id]}, format="json"
        )
        self.assertEqual(response.status_code, 404)

    def test_a_member_cannot_touch_another_members_annotation(self):
        other = self.make_user("second@a.test", User.ANNOTATOR)
        self.project_a.annotators.add(other)
        aa = self.annotation_a.id
        client = self.client_for(other)
        self.assertEqual(client.delete(f"/annotation/{aa}/").status_code, 403)
        response = client.patch(
            f"/annotation/{aa}/",
            {"task_id": self.task_a.id, "result": [{"x": 1}]},
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            client.put(
                f"/annotation/{aa}/", {"result": [{"x": 1}]}, format="json"
            ).status_code,
            405,
        )
        self.annotation_a.refresh_from_db()
        self.assertEqual(self.annotation_a.result, [])

    def test_annotators_cannot_create_projects_or_predictions(self):
        project_count = Project.objects.count()
        body = {
            "title": "x",
            "project_mode": "Collection",
            "project_type": "SentenceSplitting",
            "workspace_id": self.ws_a.id,
            "organization_id": self.org.id,
        }
        for user in (self.annotator, self.reviewer, self.checker):
            self.assertEqual(
                self.client_for(user)
                .post("/projects/", body, format="json")
                .status_code,
                403,
            )
            response = self.client_for(user).post(
                "/prediction/", {"task": self.task_a.id, "result": []}, format="json"
            )
            self.assertEqual(response.status_code, 403)
        self.assertEqual(Project.objects.count(), project_count)


class PasswordChangeTests(TenantTestCase):
    """I3: only your own password, and not guessable at speed."""

    def change(self, caller, target, current, new="Zz-new-password-123"):
        return self.client_for(caller).patch(
            f"/users/account/{target.id}/update_my_password/",
            {"current_password": current, "new_password": new},
            format="json",
        )

    def test_cannot_change_another_users_password_even_with_the_right_current_password(
        self,
    ):
        for target in (self.owner, self.outsider, self.annotator_b):
            response = self.change(self.annotator, target, PASSWORD)
            # same organisation: refused (403); another organisation: the user does not exist (404)
            self.assertEqual(response.status_code, 404 if target is self.annotator_b else 403)
            target.refresh_from_db()
            self.assertTrue(target.check_password(PASSWORD))

    def test_own_password_change_works(self):
        response = self.change(self.annotator, self.annotator, PASSWORD)
        self.assertEqual(response.status_code, 200, response.content)
        self.annotator.refresh_from_db()
        self.assertTrue(self.annotator.check_password("Zz-new-password-123"))

    def test_wrong_current_password_is_throttled(self):
        codes = [
            self.change(self.annotator, self.annotator, f"guess{i}").status_code
            for i in range(8)
        ]
        self.assertEqual(codes[:5], [400] * 5)
        self.assertEqual(codes[5:], [429] * 3)
        # the throttle follows the account, not the address
        client = self.client_for(self.annotator, REMOTE_ADDR="203.0.113.77")
        response = client.patch(
            f"/users/account/{self.annotator.id}/update_my_password/",
            {"current_password": "x", "new_password": "y"},
            format="json",
        )
        self.assertEqual(response.status_code, 429)
        self.assertIn("message", response.json())

    def upload(self, caller, target):
        from django.core.files.uploadedfile import SimpleUploadedFile

        picture = SimpleUploadedFile("me.png", b"\x89PNG\r\n\x1a\n" + b"0" * 32, content_type="image/png")
        return self.client_for(caller).post(
            f"/users/account/{target.id}/edit_user_profile_image/", {"image": picture}, format="multipart"
        )

    def test_profile_image_only_for_yourself(self):
        """A real image is sent, so a 403 can only come from the ownership rule (and not from the
        missing file, which used to make the old version of this test pass whatever the code did)."""
        with mock.patch("users.views.BlobClient") as blob:
            blob.from_connection_string.return_value.url = "https://storage.invalid/photo.png"
            for target in (self.owner, self.outsider):
                response = self.upload(self.annotator, target)
                self.assertEqual(response.status_code, 403, target.email)
            self.assertFalse(blob.from_connection_string.called)  # nothing was uploaded for them
            # positive control: the same request for your own account goes through
            own = self.upload(self.annotator, self.annotator)
            self.assertEqual(own.status_code, 201, own.content)
            self.assertTrue(blob.from_connection_string.called)
        self.owner.refresh_from_db()
        self.assertNotEqual(self.owner.profile_photo, "https://storage.invalid/photo.png")

    def test_profile_image_of_another_organisation(self):
        with mock.patch("users.views.BlobClient") as blob:
            response = self.upload(self.annotator, self.annotator_b)
            self.assertIn(response.status_code, (403, 404))
            self.assertFalse(blob.from_connection_string.called)
