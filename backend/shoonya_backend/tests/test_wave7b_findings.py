"""Wave 7b (review 8): the four findings of the wave-7 verifier, as regression tests.

A  GET /task/?project_id=P&task_status=[..] chose its list by ROLE, so a workspace manager of another workspace who
   is a plain annotator of P listed every task of P (the right to edit the project decides, as everywhere else).
B  GET /data/instances/<id>/users/ gave e-mail, role and accepted-invite flag of the dataset's users to every manager
   who may see the dataset.
C  the project record gave its editors the full record of frozen (removed) members, also of people they may not view.
D  the organisation-wide project report (organization_id) was open to every workspace manager.
G  req_user=<text> was a 500 for editors in GET /task/.
"""
from unittest import mock

from dataset.models import DatasetInstance
from shoonya_backend.scope import can_view_contact_details
from tasks.models import Task
from users.models import User

from .helpers import TenantTestCase

SLIM = {"id", "username", "first_name", "last_name"}


class RV8_A_TaskStatusListByRole(TenantTestCase):
    """A plain member who happens to be a workspace manager lists his own tasks only, in every branch of the list."""

    def setUp(self):
        super().setUp()
        self.other_task = Task.objects.create(project_id=self.project_a, data={"text": "not yours"})
        self.other_task.annotation_users.add(self.annotator)
        self.project_a.annotators.add(self.other_manager)
        self.own = Task.objects.create(project_id=self.project_a, data={"text": "yours"})
        self.own.annotation_users.add(self.other_manager)

    def ids(self, user, query):
        r = self.client_for(user).get(f"/task/?project_id={self.project_a.id}&{query}&page=1&records=50")
        self.assertEqual(r.status_code, 200, r.content)
        return sorted(t["id"] for t in r.json()["result"])

    def test_plain_member_manager_lists_only_own_tasks(self):
        r = self.client_for(self.other_manager).get(
            f"/task/?project_id={self.project_a.id}&task_status=['incomplete']&page=1&records=50")
        self.assertEqual(r.status_code, 200)
        ids = sorted(t["id"] for t in r.json()["result"])
        self.assertEqual(ids, [self.own.id], "a plain member got other people's tasks")

    def test_a_pasted_req_user_does_not_widen_the_list_of_a_plain_member(self):
        for query in (f"task_status=['incomplete']&req_user={self.annotator.id}", "task_status=['incomplete']&req_user=abc"):
            r = self.client_for(self.other_manager).get(
                f"/task/?project_id={self.project_a.id}&{query}&page=1&records=50")
            self.assertEqual(r.status_code, 200, query)
            self.assertEqual(sorted(t["id"] for t in r.json()["result"]), [self.own.id], query)

    def test_the_other_status_lists_show_a_plain_member_nobody_elses_tasks(self):
        for query in ("annotation_status=['unlabeled']", "review_status=['unreviewed']", "supercheck_status=['unvalidated']"):
            r = self.client_for(self.other_manager).get(
                f"/task/?project_id={self.project_a.id}&{query}&page=1&records=50")
            self.assertEqual(r.status_code, 200, query)
            self.assertNotIn(self.other_task.id, [t["id"] for t in r.json()["result"]], query)

    def test_a_demoted_manager_who_is_still_listed_as_workspace_manager_lists_only_own_tasks(self):
        self.ws_a2.managers.add(self.annotator)  # role annotator, still in managers of another workspace
        self.project_a.annotators.add(self.annotator)
        own = Task.objects.create(project_id=self.project_a, data={"text": "annotator's"})
        own.annotation_users.add(self.annotator)
        ids = self.ids(self.annotator, "task_status=['incomplete']")
        self.assertNotIn(self.own.id, ids)
        self.assertIn(own.id, ids)

    def test_the_people_who_run_the_project_still_list_every_task(self):
        everything = sorted([self.task_a.id, self.other_task.id, self.own.id])
        for user in (self.manager, self.owner, self.superuser):
            self.assertEqual(self.ids(user, "task_status=['incomplete']"), everything, user.email)

    def test_an_editor_who_is_also_a_member_still_lists_every_task_of_the_project(self):
        self.project_a.annotators.add(self.manager)
        self.assertIn(self.other_task.id, self.ids(self.manager, "task_status=['incomplete']"))

    def test_other_organisations_and_non_members_get_nothing(self):
        for user in (self.outsider, self.manager_b, self.other_owner):
            r = self.client_for(user).get(f"/task/?project_id={self.project_a.id}&task_status=['incomplete']&page=1")
            self.assertEqual(r.status_code, 400, user.email)  # "this project not exist", as before
            self.assertNotIn(b"not yours", r.content)


class RV8_G_ReqUserIsAnId(TenantTestCase):
    def test_an_editor_who_sends_text_as_req_user_gets_a_400_not_a_500(self):
        for value in ("abc", "5.0", "[1]", "", "1e3", "--1", "1%202"):
            r = self.client_for(self.manager).get(
                f"/task/?project_id={self.project_a.id}&task_status=['incomplete']&req_user={value}&page=1")
            self.assertEqual(r.status_code, 400, repr(value))

    def test_an_editor_can_still_look_at_one_annotators_tasks(self):
        r = self.client_for(self.manager).get(
            f"/task/?project_id={self.project_a.id}&task_status=['incomplete']&req_user={self.annotator.id}&page=1")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual([t["id"] for t in r.json()["result"]], [self.task_a.id])

    def test_the_other_id_forms_are_not_ids_either(self):
        for value in ("+%d", "%%20%d", "%d.0"):
            r = self.client_for(self.manager).get(
                f"/task/?project_id={self.project_a.id}&task_status=['incomplete']&req_user={value % self.annotator.id}&page=1")
            self.assertEqual(r.status_code, 400, value)


class RV8_B_DatasetUsersList(TenantTestCase):
    """The member list of a dataset: e-mail, role and accepted-invite flag only for people the caller may view."""

    def setUp(self):
        super().setUp()
        self.ds = DatasetInstance.objects.create(instance_name="ds", organisation_id=self.org,
                                                 dataset_type="TranslationPair", public_to_managers=True)
        self.ds.users.add(self.owner, self.manager, self.annotator)

    def rows(self, user, pk=None):
        r = self.client_for(user).get(f"/data/instances/{pk or self.ds.pk}/users/")
        self.assertEqual(r.status_code, 200, r.content)
        return {row["id"]: row for row in r.json()}

    def test_unrelated_manager_gets_no_contact_details(self):
        r = self.client_for(self.other_manager).get(f"/data/instances/{self.ds.pk}/users/")
        self.assertEqual(r.status_code, 200)
        for row in r.json():
            target = User.objects.get(pk=row["id"])
            if not can_view_contact_details(self.other_manager, target):
                self.assertNotIn("email", row, target.username)
                self.assertNotIn("role", row, target.username)

    def test_the_unrelated_manager_gets_names_only(self):
        rows = self.rows(self.other_manager)
        self.assertEqual(set(rows), {self.owner.id, self.manager.id, self.annotator.id})
        for row in rows.values():
            self.assertEqual(set(row), SLIM)

    def test_the_manager_of_the_workspace_sees_the_people_of_that_workspace_in_full(self):
        rows = self.rows(self.manager)
        self.assertEqual(rows[self.annotator.id]["email"], self.annotator.email)  # member of ws A
        self.assertIn("role", rows[self.annotator.id])
        self.assertIn("has_accepted_invite", rows[self.annotator.id])
        self.assertEqual(rows[self.manager.id]["email"], self.manager.email)  # himself
        self.assertEqual(set(rows[self.owner.id]), SLIM)  # the owner is not in his workspace

    def test_owner_admin_and_superuser_see_everybody_in_full(self):
        for user in (self.owner, self.superuser):
            for row in self.rows(user).values():
                self.assertIn("email", row, user.email)
                self.assertIn("role", row, user.email)
                self.assertIn("has_accepted_invite", row, user.email)

    def test_nothing_else_of_the_person_is_given(self):
        for user in (self.owner, self.superuser):
            for row in self.rows(user).values():
                self.assertFalse({"phone", "unverified_email", "is_active", "password", "organization"} & set(row))

    def test_a_dataset_that_is_not_public_to_managers_stays_hidden_from_a_manager_who_was_not_added(self):
        self.ds.public_to_managers = False
        self.ds.save()
        self.assertEqual(self.client_for(self.other_manager).get(f"/data/instances/{self.ds.pk}/users/").status_code, 404)

    def test_everybody_else_is_refused(self):
        for user in (self.annotator, self.reviewer, self.checker, self.outsider):
            self.assertIn(self.client_for(user).get(f"/data/instances/{self.ds.pk}/users/").status_code, (403, 404), user.email)
        for user in (self.manager_b, self.other_owner):
            self.assertEqual(self.client_for(user).get(f"/data/instances/{self.ds.pk}/users/").status_code, 404, user.email)
        self.assertIn(self.client_for(self.annotator_b).get(f"/data/instances/{self.ds.pk}/users/").status_code, (403, 404))
        self.assertEqual(self.client_for().get(f"/data/instances/{self.ds.pk}/users/").status_code, 401)

    def test_odd_id_forms_do_not_reach_the_list(self):
        for form in ("+%d", "%%20%d", "%d.0", "%d%%20", "%d/../%d"):
            pk = form % ((self.ds.pk,) * form.count("%d"))
            r = self.client_for(self.other_manager).get(f"/data/instances/{pk}/users/")
            self.assertEqual(r.status_code, 404, pk)
        self.assertEqual(self.client_for(self.other_manager).get("/data/instances/１/users/").status_code, 404)


class RV8_C_ProjectFrozenUsers(TenantTestCase):
    """The project record gives its editors the FULL record of a frozen member only when they may view that person."""

    def frozen_row(self, caller, person):
        r = self.client_for(caller).get(f"/projects/{self.project_a.id}/")
        self.assertEqual(r.status_code, 200, r.content)
        return [p for p in r.json()["frozen_users"] if p["id"] == person.id][0]

    def test_frozen_former_member_is_slim_for_the_manager(self):
        self.project_a.frozen_users.add(self.outsider_reviewer)
        User.objects.filter(pk=self.outsider_reviewer.pk).update(phone="9999900000")
        self.assertFalse(can_view_contact_details(self.manager, self.outsider_reviewer))
        r = self.client_for(self.manager).get(f"/projects/{self.project_a.id}/")
        self.assertEqual(r.status_code, 200)
        frozen = [p for p in r.json()["frozen_users"] if p["id"] == self.outsider_reviewer.id][0]
        for key in ("email", "phone", "unverified_email", "role", "is_active"):
            self.assertNotIn(key, frozen)

    def test_a_frozen_member_of_the_managers_workspace_is_still_in_full_for_him(self):
        self.project_a.frozen_users.add(self.annotator)  # member of ws A
        self.assertTrue(can_view_contact_details(self.manager, self.annotator))
        row = self.frozen_row(self.manager, self.annotator)
        self.assertEqual(row["email"], self.annotator.email)

    def test_the_owner_sees_every_frozen_member_in_full(self):
        self.project_a.frozen_users.add(self.outsider_reviewer, self.annotator)
        for person in (self.outsider_reviewer, self.annotator):
            self.assertEqual(self.frozen_row(self.owner, person)["email"], person.email)

    def test_a_frozen_member_with_no_request_user_is_slim(self):
        from projects.serializers import ProjectSerializer

        self.project_a.frozen_users.add(self.annotator)
        data = ProjectSerializer(self.project_a).data
        row = [p for p in data["frozen_users"] if p["id"] == self.annotator.id][0]
        self.assertNotIn("email", row)

    def test_the_other_member_lists_of_a_non_editor_stay_slim(self):
        self.project_a.frozen_users.add(self.outsider_reviewer)
        r = self.client_for(self.annotator).get(f"/projects/{self.project_a.id}/")
        self.assertEqual(r.status_code, 200)
        for p in r.json()["frozen_users"]:
            self.assertEqual(set(p), SLIM)


class RV8_D_OrgLevelProjectReportForAnyManager(TenantTestCase):
    """POST /functions/schedule_project_reports_email with organization_id is for the owner / Admin of that
    organisation (the statistics of every project of it); a manager runs the report of a workspace he manages."""

    URL = "/functions/schedule_project_reports_email"

    def post(self, user, body):
        data = {"annotation_statistics": True, "project_type": "TranslationEditing"}
        data.update(body)
        with mock.patch("functions.views.schedule_mail_for_project_reports.delay") as delay, mock.patch(
            "functions.views.Lock"
        ) as lock:
            lock.return_value.lockStatus.return_value = 0
            r = self.client_for(user).post(self.URL, data, format="json")
        return r, delay

    def test_manager_of_another_workspace_cannot_order_the_organisation_report(self):
        with mock.patch("functions.views.schedule_mail_for_project_reports.delay") as delay:
            r = self.client_for(self.other_manager).post(
                "/functions/schedule_project_reports_email",
                {"organization_id": self.org.id, "annotation_statistics": True, "project_type": "TranslationEditing"},
                format="json")
        self.assertFalse(delay.called)
        self.assertIn(r.status_code, (403, 404))

    def test_no_workspace_manager_can_order_it_not_even_of_a_workspace_he_runs(self):
        for user in (self.manager, self.other_manager):
            r, delay = self.post(user, {"organization_id": self.org.id})
            self.assertEqual(r.status_code, 403, user.email)
            self.assertFalse(delay.called, user.email)

    def test_owner_admin_and_superuser_still_can(self):
        for user in (self.owner, self.admin_a, self.superuser):
            r, delay = self.post(user, {"organization_id": self.org.id})
            self.assertEqual(r.status_code, 200, (user.email, r.content))
            self.assertTrue(delay.called, user.email)

    def test_nobody_orders_the_report_of_another_organisation(self):
        for user in (self.owner, self.admin_a, self.manager, self.other_manager):
            r, delay = self.post(user, {"organization_id": self.other_org.id})
            self.assertIn(r.status_code, (403, 404), user.email)
            self.assertFalse(delay.called, user.email)

    def test_odd_organisation_ids_are_refused_and_nothing_is_queued(self):
        org = self.org.id
        for value in (f"+{org}", f" {org}", f"{org}.0", f"{org} ", "１", [org], [str(org)], {"id": org}, "", 0, None, False,
                      "abc", -1, "0"):
            for user in (self.owner, self.manager, self.other_manager):
                r, delay = self.post(user, {"organization_id": value})
                self.assertIn(r.status_code, (400, 403, 404), (user.email, value, r.status_code))
                self.assertFalse(delay.called, (user.email, value))

    def test_the_report_of_a_workspace_stays_with_the_manager_of_that_workspace(self):
        for user, allowed in ((self.manager, True), (self.owner, True), (self.admin_a, True), (self.other_manager, False)):
            r, delay = self.post(user, {"workspace_id": self.ws_a.id})
            self.assertEqual(r.status_code, 200 if allowed else 403, user.email)
            self.assertEqual(delay.called, allowed, user.email)

    def test_an_annotator_cannot_order_any_report(self):
        for body in ({"organization_id": self.org.id}, {"workspace_id": self.ws_a.id}):
            r, delay = self.post(self.annotator, body)
            self.assertIn(r.status_code, (401, 403))
            self.assertFalse(delay.called)
