"""Shared fixtures for the authorization tests."""
import os
from unittest import mock

from django.test import TestCase
from rest_framework.test import APIClient

from organizations.models import Organization
from shoonya_backend import throttling
from users.authentication import tokens_for
from users.models import User

PASSWORD = "Correct-Horse-Battery-9"
RESET_SECRET = "unit-test-reset-secret-0123456789abcdef"


class SecurityTestCase(TestCase):
    """Fresh throttle counters, a known reset secret and two organisations with one user per role."""

    def setUp(self):
        super().setUp()
        throttling.store.clear()
        self.addCleanup(throttling.store.clear)
        patcher = mock.patch.dict(
            os.environ, {"SECRET_KEY_RESET_PASSWORD": RESET_SECRET}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        # the global per-account throttle is tested on its own; sweeps make thousands of calls
        rate = mock.patch.object(throttling.GlobalUserThrottle, "rate", "1000000/min")
        rate.start()
        self.addCleanup(rate.stop)

        self.org = Organization.objects.create(title="Org A")
        self.other_org = Organization.objects.create(title="Org B")
        self.annotator = self.make_user("annotator@a.test", User.ANNOTATOR)
        self.reviewer = self.make_user("reviewer@a.test", User.REVIEWER)
        self.checker = self.make_user("checker@a.test", User.SUPER_CHECKER)
        self.manager = self.make_user("manager@a.test", User.WORKSPACE_MANAGER)
        self.owner = self.make_user("owner@a.test", User.ORGANIZATION_OWNER)
        self.other_owner = self.make_user(
            "owner@b.test", User.ORGANIZATION_OWNER, org=self.other_org
        )
        self.superuser = User.objects.create_superuser(
            email="root@a.test",
            password=PASSWORD,
            username="root",
            role=User.ORGANIZATION_OWNER,
            organization=self.org,
            is_approved=True,
            has_accepted_invite=True,
            invited_by=None,
        )

    def make_user(self, email, role, org=None, **extra):
        defaults = dict(
            username=email.split("@")[0],
            role=role,
            organization=org or self.org,
            is_approved=True,
            has_accepted_invite=True,
            invited_by=None,
        )
        defaults.update(extra)
        return User.objects.create_user(email=email, password=PASSWORD, **defaults)

    def client_for(self, user=None, **client_kwargs):
        """APIClient authenticated with a real JWT for user, or anonymous when user is None."""
        client = APIClient(**client_kwargs)
        client.raise_request_exception = (
            False  # a 500 is a failed assertion, not a crash
        )
        if user is not None:
            token = tokens_for(user).access_token
            client.credentials(HTTP_AUTHORIZATION="JWT " + str(token))
        return client


class TenantTestCase(SecurityTestCase):
    """Two organisations with a project each, and every role in organisation A.

    Organisation A: workspace wsA (manager is its manager), project pA with annotator, reviewer and
    super checker as members, task tA assigned to all three. Same-organisation users who are NOT
    members: outsider (annotator), outsider_reviewer, other_manager (manager of another workspace).
    Organisation B: owner, annotator, workspace, project pB, task tB and an annotation on it.
    """

    def setUp(self):
        super().setUp()
        from projects.models import Project
        from tasks.models import Annotation, Task
        from workspaces.models import Workspace

        self.admin_a = self.make_user("admin@a.test", User.ADMIN)
        self.outsider = self.make_user("outsider@a.test", User.ANNOTATOR)
        self.outsider_reviewer = self.make_user("outrev@a.test", User.REVIEWER)
        self.other_manager = self.make_user("manager2@a.test", User.WORKSPACE_MANAGER)
        self.annotator_b = self.make_user(
            "annotator@b.test", User.ANNOTATOR, org=self.other_org
        )
        self.reviewer_b = self.make_user(
            "reviewer@b.test", User.REVIEWER, org=self.other_org
        )
        self.manager_b = self.make_user(
            "manager@b.test", User.WORKSPACE_MANAGER, org=self.other_org
        )

        self.ws_a = Workspace.objects.create(
            organization=self.org, workspace_name="A ws", created_by=self.owner
        )
        self.ws_a.managers.add(self.manager)
        self.ws_a.members.add(self.annotator, self.reviewer, self.checker)
        self.ws_a2 = Workspace.objects.create(
            organization=self.org, workspace_name="A ws 2", created_by=self.owner
        )
        self.ws_a2.managers.add(self.other_manager)
        self.ws_b = Workspace.objects.create(
            organization=self.other_org,
            workspace_name="B ws",
            created_by=self.other_owner,
        )
        self.ws_b.managers.add(self.manager_b)

        self.project_a = Project.objects.create(
            title="Project A",
            organization_id=self.org,
            workspace_id=self.ws_a,
            created_by=self.owner,
            is_published=True,
        )
        self.project_a.annotators.add(self.annotator, self.reviewer, self.checker)
        self.project_a.annotation_reviewers.add(self.reviewer, self.checker)
        self.project_a.review_supercheckers.add(self.checker)
        self.project_b = Project.objects.create(
            title="Project B",
            organization_id=self.other_org,
            workspace_id=self.ws_b,
            created_by=self.other_owner,
            is_published=True,
        )
        self.project_b.annotators.add(self.annotator_b)

        self.task_a = Task.objects.create(
            project_id=self.project_a, data={"text": "org A text"}
        )
        self.task_a.annotation_users.add(self.annotator)
        self.task_a.review_user = self.reviewer
        self.task_a.super_check_user = self.checker
        self.task_a.save()
        self.task_b = Task.objects.create(
            project_id=self.project_b, data={"text": "org B secret"}
        )
        self.task_b.annotation_users.add(self.annotator_b)
        self.annotation_b = Annotation.objects.create(
            task=self.task_b, result=[], completed_by=self.annotator_b
        )
        self.annotation_a = Annotation.objects.create(
            task=self.task_a, result=[], completed_by=self.annotator
        )
