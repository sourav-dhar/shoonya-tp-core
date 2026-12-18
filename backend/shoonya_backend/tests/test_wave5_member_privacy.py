"""Wave 5, I4: people who do not run a project get a slim record (id, username, first and last name) of its
other members; project editors keep the full record the Members screens need."""
from .helpers import TenantTestCase

PHONE = "8888800000"
PENDING = "pending-new@a.test"
SLIM = {"id", "username", "first_name", "last_name"}


class CoMemberPrivacyTests(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.reviewer.phone = PHONE
        self.reviewer.unverified_email = PENDING
        self.reviewer.first_name = "Rita"
        self.reviewer.save()
        self.project_a.frozen_users.add(self.checker)
        from projects.models import ProjectBookmark

        ProjectBookmark.objects.create(user=self.annotator, project=self.project_a)

    def text(self, response):
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def assertNoPii(self, text, where):
        for secret in (PHONE, PENDING, "reviewer@a.test", "checker@a.test", "manager@a.test", "owner@a.test"):
            self.assertNotIn(secret, text, f"{where}: {secret}")

    def test_annotator_gets_no_pii_of_co_members_on_any_project_route(self):
        c = self.client_for(self.annotator)
        pid = self.project_a.id
        for url in (
            "/projects/",
            f"/projects/{pid}/",
            "/projects/projects_list/optimized/",
            f"/projects/{pid}/get_project_annotators/",
            "/projects/user-projects/",
        ):
            self.assertNoPii(self.text(c.get(url)), url)

    def test_members_are_slim_and_still_identify_the_person(self):
        data = self.client_for(self.annotator).get(f"/projects/{self.project_a.id}/").json()
        for field in ("annotators", "annotation_reviewers", "review_supercheckers", "frozen_users"):
            self.assertTrue(data[field], field)
            for person in data[field]:
                self.assertEqual(set(person), SLIM, field)
        reviewer = [p for p in data["annotation_reviewers"] if p["id"] == self.reviewer.id][0]
        self.assertEqual((reviewer["username"], reviewer["first_name"]), ("reviewer", "Rita"))
        self.assertEqual(set(data["created_by"]), SLIM)

    def test_reviewer_and_checker_are_slim_too(self):
        for user in (self.reviewer, self.checker):
            self.assertNoPii(
                self.text(self.client_for(user).get(f"/projects/{self.project_a.id}/")), user.email
            )

    def test_a_manager_of_another_workspace_gets_the_slim_record(self):
        # same organisation, but not a manager of this project's workspace and not a member
        c = self.client_for(self.other_manager)
        r = c.get(f"/projects/{self.project_a.id}/")
        self.assertEqual(r.status_code, 404)  # not even visible
        self.project_a.annotators.add(self.other_manager)
        self.assertNoPii(self.text(c.get(f"/projects/{self.project_a.id}/")), "other manager")

    def test_editors_keep_the_full_record(self):
        for user in (self.manager, self.owner, self.admin_a, self.superuser):
            data = self.client_for(user).get(f"/projects/{self.project_a.id}/").json()
            reviewer = [p for p in data["annotation_reviewers"] if p["id"] == self.reviewer.id][0]
            self.assertEqual(reviewer["email"], "reviewer@a.test", user.email)
            self.assertEqual(reviewer["phone"], PHONE, user.email)
            self.assertIn("is_active", reviewer)
            data = self.client_for(user).get(
                f"/projects/{self.project_a.id}/get_project_annotators/"
            ).json()
            self.assertEqual(data["annotation_reviewers"][0].get("email") is not None, True)

    def test_manager_lists_keep_the_full_record(self):
        c = self.client_for(self.manager)
        text = self.text(c.get("/projects/projects_list/optimized/"))
        # created_by of the project (the owner) is the one person the manager has no business with: slim since wave 7
        # (test_wave7_creator); the members the manager runs stay in full (below)
        self.assertNotIn("owner@a.test", text)
        text = self.text(c.get(f"/workspaces/{self.ws_a.id}/projects/"))
        self.assertIn("reviewer@a.test", text)

    def test_the_slim_form_does_not_break_the_pull_flows(self):
        # these routes read only the member ids from the serializer
        for route in ("assign_new_tasks", "assign_new_review_tasks"):
            user = self.annotator if route == "assign_new_tasks" else self.reviewer
            r = self.client_for(user).post(f"/projects/{self.project_a.id}/{route}/", {}, format="json")
            self.assertNotEqual(r.status_code, 500, route)
            self.assertNotIn(r.status_code, (400,), route)
            self.assertNotIn("not assigned", r.content.decode().lower(), route)
