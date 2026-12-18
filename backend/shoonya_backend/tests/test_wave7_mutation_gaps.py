"""Wave 7: tests for the two mutants of the review of wave 6 that survived (m16, m23). The page size mutants m34 and m35
are in ``test_wave7_pages``. Each of these was run red against its mutant (see the report)."""
from tasks.models import Annotation, Task
from users.models import User

from .helpers import TenantTestCase


class EditorWithAStatusFilterIsNotDeallocatingByIds(TenantTestCase):
    """m16: an editor who sends ``task_ids`` AND a status filter (``<role>_status``) without naming anybody must not take
    the "deallocate whoever holds these tasks" path of the Advanced Operation screen: the status filter belongs to the
    ordinary rules (the caller's own work), and the editor is not a member of the project in that role."""

    QUERY = {
        "unassign_tasks": "annotation_status=['draft']",
        "unassign_review_tasks": "review_status=['draft']",
        "unassign_supercheck_tasks": "supercheck_status=['draft']",
    }

    def setUp(self):
        super().setUp()
        self.annotation_a.annotation_status = "draft"
        self.annotation_a.save()
        self.review = Annotation.objects.create(
            task=self.task_a, result=[], completed_by=self.reviewer, annotation_type=2, annotation_status="draft",
            parent_annotation=self.annotation_a)
        self.check = Annotation.objects.create(
            task=self.task_a, result=[], completed_by=self.checker, annotation_type=3, annotation_status="draft",
            parent_annotation=self.review)

    def test_status_filter_with_task_ids_does_not_touch_the_holders_work(self):
        for route, query in self.QUERY.items():
            for editor in (self.manager, self.owner):
                r = self.client_for(editor).post(
                    f"/projects/{self.project_a.id}/{route}/?{query}", {"task_ids": [self.task_a.id]}, format="json")
                self.assertGreaterEqual(r.status_code, 400, (route, editor.email, r.content[:120]))
                self.assertTrue(Annotation.objects.filter(pk=self.annotation_a.pk).exists(), (route, editor.email))
                self.assertTrue(Annotation.objects.filter(pk=self.review.pk).exists(), (route, editor.email))
                self.assertTrue(Annotation.objects.filter(pk=self.check.pk).exists(), (route, editor.email))
                self.task_a.refresh_from_db()
                self.assertEqual(list(self.task_a.annotation_users.all()), [self.annotator], (route, editor.email))
                self.assertEqual(self.task_a.review_user_id, self.reviewer.id, (route, editor.email))
                self.assertEqual(self.task_a.super_check_user_id, self.checker.id, (route, editor.email))

    def test_without_the_status_filter_the_same_request_does_deallocate(self):
        # positive control: the filter is what changes the outcome
        r = self.client_for(self.manager).post(
            f"/projects/{self.project_a.id}/unassign_tasks/", {"task_ids": [self.task_a.id]}, format="json")
        self.assertEqual(r.status_code, 200, r.content[:120])
        self.assertFalse(Annotation.objects.filter(pk=self.annotation_a.pk).exists())


class ProfileOfAWorkspaceMemberWhoIsOnNoProject(TenantTestCase):
    """m23: ``can_view_contact_details`` without the workspace clause. Every earlier fixture had the person on a project
    of the manager's workspace as well, so the project clause alone passed the tests."""

    def setUp(self):
        super().setUp()
        self.member = self.make_user("member@a.test", User.ANNOTATOR, phone="9999900000")
        self.ws_a.members.add(self.member)  # a member of workspace A, on no project at all
        self.co_manager = self.make_user("comanager@a.test", User.WORKSPACE_MANAGER)
        self.ws_a.managers.add(self.co_manager)  # manages workspace A, on no project

    def fetch(self, caller, target):
        return self.client_for(caller).get(f"/users/account/{target.id}/fetch/")

    def test_the_manager_of_the_workspace_gets_the_full_record_of_a_member_who_is_on_no_project(self):
        data = self.fetch(self.manager, self.member).json()
        self.assertEqual(data["email"], "member@a.test")
        self.assertEqual(data["phone"], "9999900000")

    def test_and_of_a_co_manager(self):
        self.assertEqual(self.fetch(self.manager, self.co_manager).json()["email"], "comanager@a.test")

    def test_the_manager_of_another_workspace_gets_the_slim_record(self):
        data = self.fetch(self.other_manager, self.member).json()
        self.assertNotIn("email", data)
        self.assertNotIn("phone", data)

    def test_a_colleague_gets_the_slim_record(self):
        for caller in (self.annotator, self.reviewer, self.outsider):
            data = self.fetch(caller, self.member).json()
            self.assertNotIn("email", data, caller.email)
            self.assertNotIn("phone", data, caller.email)

    def test_a_member_who_left_the_workspace_is_slim_again(self):
        self.ws_a.members.remove(self.member)
        self.assertNotIn("email", self.fetch(self.manager, self.member).json())
