"""I1: uniform login errors, approval gate and rate limits on the anonymous endpoints."""
from users.models import User

from .helpers import PASSWORD, SecurityTestCase

LOGIN = "/users/auth/jwt/create"


class LoginBehaviourTests(SecurityTestCase):
    def login(self, email, password, client=None):
        return (client or self.client_for(None)).post(
            LOGIN, {"email": email, "password": password}, format="json"
        )

    def test_unknown_email_and_wrong_password_look_identical(self):
        unknown = self.login("ghost@a.test", "whatever-123")
        wrong = self.login(self.annotator.email, "whatever-123")
        self.assertEqual(unknown.status_code, 400)
        self.assertEqual(unknown.status_code, wrong.status_code)
        self.assertEqual(unknown.data, wrong.data)

    def test_good_credentials_return_tokens(self):
        response = self.login(self.annotator.email.upper(), PASSWORD)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["access"] and response.data["refresh"])

    def test_unapproved_user_cannot_log_in(self):
        waiting = self.make_user("wait@a.test", User.ANNOTATOR, is_approved=False)
        response = self.login(waiting.email, PASSWORD)
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("access", response.data)

    def test_inactive_user_cannot_log_in(self):
        off = self.make_user("off@a.test", User.ANNOTATOR, is_active=False)
        response = self.login(off.email, PASSWORD)
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("access", response.data)

    def test_superuser_is_exempt_from_the_approval_flag(self):
        root = User.objects.create_superuser(
            email="r2@a.test",
            password=PASSWORD,
            username="r2",
            is_approved=False,
            invited_by=None,
        )
        self.assertEqual(self.login(root.email, PASSWORD).status_code, 200)

    def test_non_string_credentials_do_not_crash(self):
        client = self.client_for(None)
        for body in (
            {"email": ["a"], "password": {"b": 1}},
            {"email": None, "password": None},
            {},
        ):
            self.assertIn(client.post(LOGIN, body, format="json").status_code, (400,))


class ThrottlingTests(SecurityTestCase):
    def bad_login(self, client):
        return client.post(
            LOGIN, {"email": "x@a.test", "password": "nope-nope"}, format="json"
        )

    def test_login_is_limited_per_client_address(self):
        client = self.client_for(None, REMOTE_ADDR="198.51.100.7")
        codes = [self.bad_login(client).status_code for _ in range(12)]
        self.assertEqual(codes[:10], [400] * 10)
        self.assertEqual(codes[10:], [429, 429])
        # another client is unaffected
        other = self.client_for(None, REMOTE_ADDR="198.51.100.8")
        self.assertEqual(self.bad_login(other).status_code, 400)

    def test_a_throttled_client_cannot_log_in_even_with_the_right_password(self):
        client = self.client_for(None, REMOTE_ADDR="198.51.100.9")
        for _ in range(10):
            self.bad_login(client)
        response = client.post(
            LOGIN, {"email": self.annotator.email, "password": PASSWORD}, format="json"
        )
        self.assertEqual(response.status_code, 429)

    def test_password_reset_requests_are_limited(self):
        client = self.client_for(None, REMOTE_ADDR="198.51.100.10")
        codes = [
            client.post(
                "/users/auth/reset_password", {"email": "z@a.test"}, format="json"
            ).status_code
            for _ in range(7)
        ]
        self.assertEqual(codes[:5], [200] * 5)
        self.assertEqual(codes[5:], [429, 429])

    def test_sign_up_attempts_are_limited(self):
        client = self.client_for(None, REMOTE_ADDR="198.51.100.11")
        body = {"email": "ghost@a.test", "username": "g", "password": PASSWORD}
        codes = [
            client.patch(
                "/users/invite/NOPE000000/accept/", body, format="json"
            ).status_code
            for _ in range(12)
        ]
        self.assertEqual(codes[:10], [400] * 10)
        self.assertEqual(codes[10:], [429, 429])

    def test_other_endpoints_are_not_throttled(self):
        client = self.client_for(self.annotator, REMOTE_ADDR="198.51.100.12")
        for _ in range(15):
            self.assertEqual(client.get("/users/account/me/fetch/").status_code, 200)


import unittest as _u


class NegativeControl(_u.TestCase):
    def test_negative_control_must_fail(self):
        self.fail("negative control: this test is meant to fail")
