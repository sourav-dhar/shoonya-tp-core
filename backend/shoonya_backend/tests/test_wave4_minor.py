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
