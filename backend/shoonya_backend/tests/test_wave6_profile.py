"""Wave 6, I-A: ``GET /users/account/<id>/fetch/`` is the I4 bypass of wave 5 (a profile record with phone, e-mail,
pending e-mail and active flag for any person of the organisation). The full record goes to the person themselves, a
superuser, the owner/Admin of the organisation and the workspace managers of the people they manage; everybody else
gets the slim record (name, photo, languages, participation type, organisation title)."""
from users.models import User

from .helpers import TenantTestCase

PHONE = "8888800000"
PENDING = "pending-new@a.test"
SLIM = {
    "id", "username", "first_name", "last_name", "profile_photo", "languages", "participation_type", "organization",
}
SECRETS = (PHONE, PENDING, "reviewer@a.test")


class ProfileFetchTests(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.reviewer.phone = PHONE
        self.reviewer.unverified_email = PENDING
        self.reviewer.first_name = "Rita"
        self.reviewer.languages = ["Hindi"]
        self.reviewer.save()

    def fetch(self, caller, target):
        return self.client_for(caller).get(f"/users/account/{target.id}/fetch/")

    def assertSlim(self, response, target, who):
        self.assertEqual(response.status_code, 200, who)
        data = response.json()
        self.assertEqual(set(data), SLIM, who)
        self.assertEqual(data["id"], target.id)
        self.assertEqual(data["username"], target.username)
        self.assertEqual(set(data["organization"]), {"id", "title"}, who)
        text = response.content.decode()
        for secret in SECRETS:
            self.assertNotIn(secret, text, f"{who}: {secret}")

    def assertFull(self, response, who):
        self.assertEqual(response.status_code, 200, who)
        data = response.json()
        self.assertEqual(data["email"], "reviewer@a.test", who)
        self.assertEqual(data["phone"], PHONE, who)
        self.assertEqual(data["unverified_email"], PENDING, who)
        self.assertIn("is_active", data)
        self.assertIn("role", data)

    # the reproduction of the review (``ProfileFetchPiiProbe``)
    def test_annotator_reading_a_co_member_gets_the_slim_record(self):
        self.assertSlim(self.fetch(self.annotator, self.reviewer), self.reviewer, "annotator")

    def test_members_of_the_organisation_who_share_nothing_get_the_slim_record(self):
        for caller in (self.annotator, self.reviewer, self.checker, self.outsider, self.outsider_reviewer):
            self.assertSlim(self.fetch(caller, self.reviewer), self.reviewer, caller.email)
        self.assertSlim(self.fetch(self.annotator, self.owner), self.owner, "owner read by annotator")
        self.assertSlim(self.fetch(self.annotator, self.manager), self.manager, "manager read by annotator")
        self.assertSlim(self.fetch(self.outsider, self.annotator), self.annotator, "outsider")

    def test_the_person_themselves_keep_the_full_record(self):
        self.assertFull(self.fetch(self.reviewer, self.reviewer), "self")
        self.assertEqual(self.fetch(self.annotator, self.annotator).json()["email"], "annotator@a.test")

    def test_superuser_owner_and_admin_get_the_full_record(self):
        for caller in (self.superuser, self.owner, self.admin_a):
            self.assertFull(self.fetch(caller, self.reviewer), caller.email)

    def test_owner_and_admin_of_another_organisation_get_nothing(self):
        for caller in (self.other_owner, self.manager_b, self.annotator_b):
            self.assertEqual(self.fetch(caller, self.reviewer).status_code, 404, caller.email)

    def test_workspace_manager_gets_the_full_record_of_people_of_their_workspace(self):
        # reviewer is a member of ws A, which this manager manages
        self.assertFull(self.fetch(self.manager, self.reviewer), "manager of the workspace")

    def test_workspace_manager_gets_the_full_record_of_a_project_member_who_is_not_a_workspace_member(self):
        self.ws_a.members.remove(self.reviewer)  # still in project A (a project of the manager's workspace)
        self.assertFull(self.fetch(self.manager, self.reviewer), "project member")

    def test_workspace_manager_gets_the_slim_record_of_people_they_do_not_manage(self):
        # outsider is in the organisation but in no workspace and no project of ws A
        self.assertSlim(self.fetch(self.manager, self.outsider), self.outsider, "manager vs outsider")
        # a member of another workspace, managed by someone else
        self.ws_a2.members.add(self.outsider_reviewer)
        self.assertSlim(self.fetch(self.manager, self.outsider_reviewer), self.outsider_reviewer, "other ws")
        # and the manager of the other workspace does not see ws A's reviewer
        self.assertSlim(self.fetch(self.other_manager, self.reviewer), self.reviewer, "other manager")

    def test_a_demoted_workspace_manager_is_a_plain_member(self):
        # still listed in ``managers`` but with an annotator role since: no manager rights
        self.manager.role = User.ANNOTATOR
        self.manager.save()
        self.assertSlim(self.fetch(self.manager, self.reviewer), self.reviewer, "demoted manager")

    def test_a_manager_who_is_a_plain_member_of_a_project_is_not_a_manager_of_the_person(self):
        # other_manager manages only ws A2; being added as annotator to project A does not make them its manager
        self.project_a.annotators.add(self.other_manager)
        self.assertSlim(self.fetch(self.other_manager, self.reviewer), self.reviewer, "member manager")

    def test_ids_in_odd_formats_and_other_organisations_do_not_confirm_anything(self):
        c = self.client_for(self.annotator)
        for odd in (f"+{self.annotator_b.id}", f"{self.annotator_b.id}.0", f" {self.annotator_b.id}",
                    "".join(chr(0xFF10 + int(d)) for d in str(self.reviewer.id)), "-1"):
            self.assertEqual(c.get(f"/users/account/{odd}/fetch/").status_code, 404, odd)
        self.assertEqual(c.get(f"/users/account/{self.annotator_b.id}/fetch/").status_code, 404)
        self.assertEqual(c.get("/users/account/99999999/fetch/").status_code, 404)

    def test_other_routes_of_the_same_data_stay_closed(self):
        c = self.client_for(self.annotator)
        text = c.get("/users/account/me/fetch/").content.decode()
        self.assertIn("annotator@a.test", text)  # the caller's own record is still the full one
