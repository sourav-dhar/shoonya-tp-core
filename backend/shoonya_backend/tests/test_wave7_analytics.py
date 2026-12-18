"""Wave 7, I-2: ``POST /projects/<id>/get_analytics/`` decided "may I see everybody's report (with e-mail address)"
by ``request.user.role == WORKSPACE_MANAGER`` and not by the right to edit the project, so a manager of ANOTHER workspace
who had been added to a project as a plain annotator got the e-mail address of every annotator, reviewer and super
checker. The right to edit the project (``can_edit_project``) decides now, for the annotation, review and super check
reports; the Admin role, which the role check forgot, is an editor.

Sibling route of the sweep: ``GET /projects/<id>/get_project_tasks/`` listed every task of the project to any
workspace manager by role (not the data of an annotator's co-members, but every task of the project)."""
import datetime

from projects.models import Project
from tasks.models import Annotation, Task
from users.models import User

from .helpers import TenantTestCase

BODY = {"from_date": "2020-01-01", "to_date": datetime.date.today().isoformat()}


class AnalyticsBase(TenantTestCase):
    def setUp(self):
        super().setUp()
        Project.objects.filter(pk=self.project_a.pk).update(project_stage=3)
        self.project_a.refresh_from_db()

    def report(self, user, reports_type=None, project=None):
        body = dict(BODY)
        if reports_type:
            body["reports_type"] = reports_type
        project = project or self.project_a
        return self.client_for(user).post(f"/projects/{project.id}/get_analytics/", body, format="json")

    def mails_in(self, response):
        text = response.content.decode()
        return {m for m in ("annotator@a.test", "reviewer@a.test", "checker@a.test") if m in text}


class EditorsSeeEveryonesReport(AnalyticsBase):
    def test_the_manager_of_the_workspace_gets_every_person_for_every_report_type(self):
        self.assertEqual(
            self.mails_in(self.report(self.manager)), {"annotator@a.test", "reviewer@a.test", "checker@a.test"})
        self.assertIn("reviewer@a.test", self.report(self.manager, "review_reports").content.decode())
        self.assertIn("checker@a.test", self.report(self.manager, "superchecker_reports").content.decode())

    def test_owner_admin_and_superuser_get_every_person_too(self):
        for editor in (self.owner, self.admin_a, self.superuser):
            self.assertEqual(
                self.mails_in(self.report(editor)), {"annotator@a.test", "reviewer@a.test", "checker@a.test"},
                editor.email)
            self.assertIn("reviewer@a.test", self.report(editor, "review_reports").content.decode(), editor.email)
            self.assertIn("checker@a.test", self.report(editor, "superchecker_reports").content.decode(),
                          editor.email)


class PlainMembersSeeTheirOwnReportOnly(AnalyticsBase):
    def test_a_manager_of_another_workspace_added_as_annotator_gets_nobody_elses_address(self):
        self.project_a.annotators.add(self.other_manager)
        self.project_a.annotation_reviewers.add(self.other_manager)
        self.project_a.review_supercheckers.add(self.other_manager)
        for reports_type in (None, "review_reports", "superchecker_reports"):
            r = self.report(self.other_manager, reports_type)
            self.assertEqual(r.status_code, 200, reports_type)
            text = r.content.decode()
            for mail in ("annotator@a.test", "reviewer@a.test", "checker@a.test", "owner@a.test"):
                self.assertNotIn(mail, text, f"{reports_type}: {mail}")

    def test_that_manager_still_gets_their_own_report(self):
        self.project_a.annotators.add(self.other_manager)
        r = self.report(self.other_manager)
        self.assertEqual(r.status_code, 200)
        self.assertIn("manager2@a.test", r.content.decode())

    def test_the_reviewer_report_of_a_member_is_their_own(self):
        r = self.report(self.reviewer, "review_reports")
        text = r.content.decode()
        self.assertIn("reviewer@a.test", text)
        for mail in ("annotator@a.test", "checker@a.test"):
            self.assertNotIn(mail, text)

    def test_annotator_reviewer_and_checker_see_only_themselves(self):
        for user, mine in ((self.annotator, "annotator@a.test"), (self.reviewer, "reviewer@a.test"),
                           (self.checker, "checker@a.test")):
            self.assertEqual(self.mails_in(self.report(user)), {mine}, user.email)

    def test_a_demoted_manager_who_is_still_listed_gets_only_their_own_report(self):
        demoted = self.make_user("demoted@a.test", User.ANNOTATOR)
        self.ws_a.managers.add(demoted)
        self.project_a.annotators.add(demoted)
        text = self.report(demoted).content.decode()
        for mail in ("annotator@a.test", "reviewer@a.test", "checker@a.test"):
            self.assertNotIn(mail, text)
        self.assertIn("demoted@a.test", text)

    def test_a_manager_of_another_workspace_who_is_not_a_member_does_not_see_the_project(self):
        self.assertEqual(self.report(self.other_manager).status_code, 404)

    def test_other_organisations_are_still_404(self):
        for user in (self.other_owner, self.annotator_b, self.manager_b):
            self.assertEqual(self.report(user).status_code, 404, user.email)


class ProjectTasksRoute(AnalyticsBase):
    def setUp(self):
        super().setUp()
        self.mine = Task.objects.create(project_id=self.project_a, data={"text": "only for the manager of A2"})
        self.mine.annotation_users.add(self.other_manager)
        self.project_a.annotators.add(self.other_manager)

    def ids(self, user):
        r = self.client_for(user).get(f"/projects/{self.project_a.id}/get_project_tasks/")
        if r.status_code != 200:
            return r.status_code, set()
        return 200, {t["id"] for t in r.json()}

    def test_a_manager_of_another_workspace_who_is_a_plain_member_lists_only_their_own_tasks(self):
        code, ids = self.ids(self.other_manager)
        self.assertEqual(code, 200)
        self.assertEqual(ids, {self.mine.id})

    def test_editors_list_every_task(self):
        for editor in (self.manager, self.owner, self.admin_a, self.superuser):
            code, ids = self.ids(editor)
            self.assertEqual(code, 200, editor.email)
            self.assertEqual(ids, {self.task_a.id, self.mine.id}, editor.email)

    def test_an_annotator_lists_their_own_tasks(self):
        self.assertEqual(self.ids(self.annotator), (200, {self.task_a.id}))
