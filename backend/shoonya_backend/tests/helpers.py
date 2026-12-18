"""Shared fixtures for the authorization tests."""
import os
from unittest import mock

from django.test import TestCase
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from organizations.models import Organization
from shoonya_backend import throttling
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
            token = RefreshToken.for_user(user).access_token
            client.credentials(HTTP_AUTHORIZATION="JWT " + str(token))
        return client
