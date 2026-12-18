"""C3: a reset token works for the account it was issued for, once, within two hours."""
import re
from datetime import datetime, timedelta
from unittest import mock

import jwt
from django.core import mail
from django.test import override_settings

from users.models import User

from .helpers import PASSWORD, RESET_SECRET, SecurityTestCase

NEW_PASSWORD = "Brand-New-Passw0rd-42"
CONFIRM_LINK = re.compile(r"/confirm/(\d+)/([\w\-.]+)")


def run_inline(func, *args):
    """Stand-in for the background thread so the test can see the mail synchronously."""
    func(*args)


@override_settings(DEFAULT_FROM_EMAIL="noreply@example.test")
class PasswordResetTokenTests(SecurityTestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch("users.views._run_in_background", run_inline)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = self.client_for(None)

    # --- helpers -----------------------------------------------------------------------------
    def request_link(self, user):
        """Ask for a reset mail through the API and return (uid, token) from the mailed link."""
        mail.outbox.clear()
        response = self.client.post(
            "/users/auth/reset_password", {"email": user.email}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        match = CONFIRM_LINK.search(str(mail.outbox[0].message()))
        self.assertIsNotNone(match, "no reset link in the mail")
        return match.group(1), match.group(2)

    def reset(self, uid, token, password=NEW_PASSWORD):
        return self.client.post(
            "/users/auth/reset_password",
            {"uid": uid, "token": token, "new_password": password},
            format="json",
        )

    def can_login(self, user, password):
        client = self.client_for(None)
        return (
            client.post(
                "/users/auth/jwt/create",
                {"email": user.email, "password": password},
                format="json",
            ).status_code
            == 200
        )

    def forge(self, user, **claims):
        payload = {
            "user_id": user.pk,
            "exp": datetime.utcnow() + timedelta(hours=1),
            "pwd": user._password_fingerprint(),
            "purpose": "password_reset",
        }
        payload.update(claims)
        return jwt.encode(payload, RESET_SECRET, algorithm="HS256")

    # --- the flow works ----------------------------------------------------------------------
    def test_own_token_resets_own_password(self):
        uid, token = self.request_link(self.annotator)
        self.assertEqual(uid, str(self.annotator.pk))
        response = self.reset(uid, token)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(self.can_login(self.annotator, NEW_PASSWORD))
        self.assertFalse(self.can_login(self.annotator, PASSWORD))

    # --- C3 ----------------------------------------------------------------------------------
    def test_token_for_one_user_cannot_reset_another(self):
        _, token_a = self.request_link(self.annotator)
        response = self.reset(self.owner.pk, token_a)  # A's token, B's uid
        self.assertEqual(response.status_code, 400)
        self.assertTrue(
            self.can_login(self.owner, PASSWORD), "victim's password changed"
        )
        self.assertFalse(self.can_login(self.owner, NEW_PASSWORD))

    def test_token_is_single_use(self):
        uid, token = self.request_link(self.annotator)
        self.assertEqual(self.reset(uid, token).status_code, 200)
        again = self.reset(uid, token, "Another-Passw0rd-77")
        self.assertEqual(again.status_code, 400)
        self.assertTrue(self.can_login(self.annotator, NEW_PASSWORD))

    def test_old_link_dies_when_a_newer_reset_was_used(self):
        uid, first = self.request_link(self.annotator)
        _, second = self.request_link(self.annotator)
        self.assertEqual(self.reset(uid, second).status_code, 200)
        self.assertEqual(self.reset(uid, first).status_code, 400)

    def test_expired_token_is_rejected(self):
        expired = self.forge(
            self.annotator, exp=datetime.utcnow() - timedelta(minutes=1)
        )
        response = self.reset(self.annotator.pk, expired)
        self.assertEqual(response.status_code, 400)
        self.assertTrue(self.can_login(self.annotator, PASSWORD))

    def test_valid_forged_looking_token_is_accepted_only_with_the_right_secret(self):
        good = self.forge(self.annotator)
        bad = jwt.encode(
            {
                "user_id": self.annotator.pk,
                "exp": datetime.utcnow() + timedelta(hours=1),
                "pwd": self.annotator._password_fingerprint(),
            },
            "some-other-secret",
            algorithm="HS256",
        )
        self.assertEqual(self.reset(self.annotator.pk, bad).status_code, 400)
        self.assertEqual(self.reset(self.annotator.pk, good).status_code, 200)

    def test_token_without_the_password_claim_or_with_none_algorithm_is_rejected(self):
        no_pwd = jwt.encode(
            {
                "user_id": self.annotator.pk,
                "exp": datetime.utcnow() + timedelta(hours=1),
            },
            RESET_SECRET,
            algorithm="HS256",
        )
        unsigned = jwt.encode(
            {
                "user_id": self.annotator.pk,
                "exp": datetime.utcnow() + timedelta(hours=1),
                "pwd": self.annotator._password_fingerprint(),
            },
            None,
            algorithm="none",
        )
        for token in (no_pwd, unsigned, "garbage", "", None):
            response = self.reset(self.annotator.pk, token)
            self.assertEqual(response.status_code, 400, token)
        self.assertTrue(self.can_login(self.annotator, PASSWORD))

    def test_bad_uid_values_are_a_plain_400(self):
        token = self.forge(self.annotator)
        for uid in ("999999", "abc", "", None, "1; drop"):
            self.assertEqual(self.reset(uid, token).status_code, 400, uid)

    def test_weak_new_password_is_refused_and_does_not_burn_the_token(self):
        uid, token = self.request_link(self.annotator)
        self.assertEqual(self.reset(uid, token, "123").status_code, 400)
        self.assertEqual(self.reset(uid, token).status_code, 200)

    # --- I1: no enumeration ---------------------------------------------------------------
    def test_same_answer_for_known_and_unknown_addresses(self):
        known = self.client.post(
            "/users/auth/reset_password", {"email": self.annotator.email}, format="json"
        )
        unknown = self.client.post(
            "/users/auth/reset_password", {"email": "nobody@a.test"}, format="json"
        )
        self.assertEqual(known.status_code, unknown.status_code)
        self.assertEqual(known.data, unknown.data)

    def test_no_mail_for_unknown_inactive_or_unapproved_accounts(self):
        inactive = self.make_user("off@a.test", User.ANNOTATOR, is_active=False)
        unapproved = self.make_user("wait@a.test", User.ANNOTATOR, is_approved=False)
        mail.outbox.clear()
        for email in ("nobody@a.test", inactive.email, unapproved.email):
            self.client.post(
                "/users/auth/reset_password", {"email": email}, format="json"
            )
        self.assertEqual(len(mail.outbox), 0)


class ResetUidParsingTests(SecurityTestCase):
    def test_unicode_digit_uid_is_a_plain_400_not_a_crash(self):
        client = self.client_for(None)
        for uid in ("²", "٣", "1²", "9" * 40):
            response = client.post(
                "/users/auth/reset_password",
                {"uid": uid, "token": "x.y.z", "new_password": "Whatever-Pass-123"},
                format="json",
            )
            self.assertEqual(response.status_code, 400, repr(uid))
