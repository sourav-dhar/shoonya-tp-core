"""Wave 4, I3: changing the e-mail address.

Before: the HTML part of the mail to the NEW address was built from the message that carried the OLD address's
code, so the new mailbox received both codes and a stolen access token turned into a permanent account takeover.
Now each address receives only its own code, the new address is validated, and guessing the codes is throttled.
"""
from django.core import mail

from shoonya_backend import throttling
from users.models import User

from .helpers import TenantTestCase

NEW = "new-address@example.test"


def mail_text(message):
    return message.body + "".join(content for content, _ in message.alternatives)


class EmailChangeTests(TenantTestCase):
    def start(self, user=None, email=NEW):
        user = user or self.annotator
        throttling.store.clear()  # these tests loop over many requests; the limit has its own test
        mail.outbox = []
        response = self.client_for(user).post("/users/account/update_email/", {"email": email}, format="json")
        user.refresh_from_db()
        return response

    def test_each_address_receives_only_its_own_code(self):
        response = self.start()
        self.assertEqual(response.status_code, 200, response.content)
        old_code = self.annotator.old_email_update_code
        new_code = self.annotator.new_email_verification_code
        self.assertTrue(old_code and new_code and old_code != new_code)
        to_old = [m for m in mail.outbox if m.to == ["annotator@a.test"]]
        to_new = [m for m in mail.outbox if m.to == [NEW]]
        self.assertEqual((len(to_old), len(to_new), len(mail.outbox)), (1, 1, 2))
        self.assertIn(old_code, mail_text(to_old[0]))
        self.assertNotIn(new_code, mail_text(to_old[0]))
        self.assertIn(new_code, mail_text(to_new[0]))
        self.assertNotIn(old_code, mail_text(to_new[0]))

    def test_the_new_mailbox_alone_cannot_complete_the_change(self):
        self.start()
        new_code = self.annotator.new_email_verification_code
        blob = "".join(mail_text(m) for m in mail.outbox if m.to == [NEW])
        guesses = [word for word in blob.replace("<", " ").replace(">", " ").replace(":", " ").split() if len(word) == 10]
        self.assertIn(new_code, guesses)
        for guess in guesses:  # whatever the attacker can read in the new mailbox, twice or in either slot
            response = self.client_for(self.annotator).post(
                "/users/account/verify_email_updation/",
                {"old_email_update_code": guess, "new_email_verification_code": new_code},
                format="json",
            )
            self.assertEqual(response.status_code, 403)
        self.annotator.refresh_from_db()
        self.assertEqual(self.annotator.email, "annotator@a.test")

    def test_both_codes_complete_the_change(self):
        self.start()
        response = self.client_for(self.annotator).post(
            "/users/account/verify_email_updation/",
            {
                "old_email_update_code": self.annotator.old_email_update_code,
                "new_email_verification_code": self.annotator.new_email_verification_code,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.annotator.refresh_from_db()
        self.assertEqual(self.annotator.email, NEW)
        self.assertEqual(self.annotator.unverified_email, "")
        self.assertEqual(self.annotator.old_email_update_code, "")

    def test_invalid_addresses_are_refused_without_mail_or_state(self):
        for bad in (None, "", " ", "not-an-email", "a@b", "x" * 300 + "@example.test", ["a@example.test"],
                    {"e": 1}, 12, True, "two@example.test, three@example.test", "a@example.test\nBcc: b@example.test"):
            response = self.start(email=bad)
            self.assertEqual(response.status_code, 403, repr(bad))
            self.assertEqual(len(mail.outbox), 0, repr(bad))
            self.assertEqual(self.annotator.unverified_email, "", repr(bad))
            self.assertEqual(self.annotator.old_email_update_code, "", repr(bad))

    def test_current_and_taken_addresses_are_refused(self):
        for address in ("annotator@a.test", "ANNOTATOR@a.test", "owner@a.test", "Owner@B.test"):
            response = self.start(email=address)
            self.assertEqual(response.status_code, 403, address)
            self.assertEqual(len(mail.outbox), 0, address)

    def test_an_address_taken_after_the_request_cannot_be_claimed(self):
        self.start()
        self.make_user("late@example.test", User.ANNOTATOR)
        User.objects.filter(pk=self.annotator.pk).update(unverified_email="late@example.test")
        self.annotator.refresh_from_db()
        response = self.client_for(self.annotator).post(
            "/users/account/verify_email_updation/",
            {
                "old_email_update_code": self.annotator.old_email_update_code,
                "new_email_verification_code": self.annotator.new_email_verification_code,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        self.annotator.refresh_from_db()
        self.assertEqual(self.annotator.email, "annotator@a.test")

    def test_empty_codes_never_verify(self):
        for body in ({}, {"old_email_update_code": "", "new_email_verification_code": ""},
                     {"old_email_update_code": None, "new_email_verification_code": None},
                     {"old_email_update_code": 1, "new_email_verification_code": 2}):
            response = self.client_for(self.annotator).post("/users/account/verify_email_updation/", body, format="json")
            self.assertEqual(response.status_code, 403, body)

    def test_code_guessing_is_throttled(self):
        self.start()
        client = self.client_for(self.annotator)
        codes = set()
        for _ in range(14):
            response = client.post(
                "/users/account/verify_email_updation/",
                {"old_email_update_code": "WRONGWRONG", "new_email_verification_code": "WRONGWRONG"},
                format="json",
            )
            codes.add(response.status_code)
        self.assertIn(429, codes)
