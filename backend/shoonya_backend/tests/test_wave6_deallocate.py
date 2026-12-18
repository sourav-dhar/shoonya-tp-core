"""Wave 6: "deallocate by task ids" for the people who run a project, and the editor test of the unassign routes.

* The Advanced Operation screen of the frontend posts ``{"task_ids": [...]}`` to the unassign routes without naming a
  person. A project editor (owner, Admin, workspace manager of the project, superuser) deallocates the tasks of
  whoever holds them; anybody else can only give back their own tasks.
* ``caller_edits_project`` trusted the ``managers`` list of the workspace whatever the role of the person (a manager
  demoted to annotator stayed an editor of the project and could reset finished work); it now means ``can_edit_project``.
"""
from projects.models import Project
from tasks.models import Annotation, Task
from users.models import User

from .helpers import TenantTestCase

ROUTES = ("unassign_tasks", "unassign_review_tasks", "unassign_supercheck_tasks")


class OwnerDeallocateByIdsTests(TenantTestCase):
    def setUp(self):
        super().setUp()
        # ``task_a`` is held by the annotator, the reviewer and the super checker, annotator's work is unlabeled
        self.second = self.make_user("second@a.test", User.ANNOTATOR)
        self.project_a.annotators.add(self.second)
        self.task2 = Task.objects.create(project_id=self.project_a, data={"text": "t2"}, task_status="annotated",
                                         review_user=self.reviewer, super_check_user=self.checker)
        self.task2.annotation_users.add(self.second)
        self.ann2 = Annotation.objects.create(task=self.task2, result=[], completed_by=self.second,
                                              annotation_status="unlabeled")

    def post(self, user, route, task_ids, query=""):
        return self.client_for(user).post(
            f"/projects/{self.project_a.id}/{route}/{query}", {"task_ids": task_ids}, format="json")

    def test_editors_deallocate_other_peoples_tasks_by_ids_without_naming_anybody(self):
        for editor in (self.owner, self.admin_a, self.manager, self.superuser):
            Annotation.objects.filter(pk=self.ann2.pk).delete()
            self.ann2 = Annotation.objects.create(task=self.task2, result=[], completed_by=self.second,
                                                  annotation_status="unlabeled")
            self.task2.annotation_users.add(self.second)
            Task.objects.filter(pk=self.task2.pk).update(task_status="annotated")
            r = self.post(editor, "unassign_tasks", [self.task2.id])
            self.assertEqual(r.status_code, 200, (editor.email, r.content[:100]))
            self.assertFalse(Annotation.objects.filter(pk=self.ann2.pk).exists(), editor.email)
            self.task2.refresh_from_db()
            self.assertEqual(self.task2.task_status, "incomplete")
            self.assertEqual(self.task2.annotation_users.count(), 0)

    def test_the_annotator_of_the_owners_task_id_loses_only_that_task(self):
        r = self.post(self.owner, "unassign_tasks", [self.task2.id])
        self.assertEqual(r.status_code, 200)
        self.assertTrue(Annotation.objects.filter(pk=self.annotation_a.pk).exists())  # task_a not named
        self.task_a.refresh_from_db()
        self.assertEqual(list(self.task_a.annotation_users.all()), [self.annotator])

    def test_reviews_and_super_checks_by_ids(self):
        Task.objects.filter(pk=self.task2.pk).update(task_status="annotated")
        rev = Annotation.objects.create(task=self.task2, result=[], completed_by=self.reviewer, annotation_type=2,
                                        annotation_status="unreviewed", parent_annotation=self.ann2)
        r = self.post(self.manager, "unassign_review_tasks", [self.task2.id])
        self.assertEqual(r.status_code, 200, r.content[:100])
        self.assertFalse(Annotation.objects.filter(pk=rev.pk).exists())
        self.task2.refresh_from_db()
        self.assertIsNone(self.task2.review_user_id)
        sc = Annotation.objects.create(task=self.task2, result=[], completed_by=self.checker, annotation_type=3,
                                       annotation_status="unvalidated",
                                       parent_annotation=Annotation.objects.create(
                                           task=self.task2, result=[], completed_by=self.reviewer, annotation_type=2,
                                           annotation_status="accepted", parent_annotation=self.ann2))
        Task.objects.filter(pk=self.task2.pk).update(super_check_user=self.checker)
        r = self.post(self.owner, "unassign_supercheck_tasks", [self.task2.id])
        self.assertEqual(r.status_code, 200, r.content[:100])
        self.assertFalse(Annotation.objects.filter(pk=sc.pk).exists())

    def test_editor_by_ids_never_leaves_the_project_or_the_organisation(self):
        other = Project.objects.create(title="Other", organization_id=self.org, workspace_id=self.ws_a2,
                                       created_by=self.owner, is_published=True)
        foreign = Task.objects.create(project_id=other, data={"x": 1}, task_status="annotated")
        foreign.annotation_users.add(self.annotator)
        foreign_ann = Annotation.objects.create(task=foreign, result=[], completed_by=self.annotator)
        self.task_b.annotation_users.add(self.annotator_b)
        for editor in (self.owner, self.manager):
            r = self.post(editor, "unassign_tasks", [foreign.id, self.task_b.id])
            self.assertEqual(r.status_code, 200, editor.email)
            self.assertIn("No tasks", r.json()["message"])
        self.assertTrue(Annotation.objects.filter(pk=foreign_ann.pk).exists())
        self.assertTrue(Annotation.objects.filter(pk=self.annotation_b.pk).exists())
        self.assertEqual(list(foreign.annotation_users.all()), [self.annotator])

    def test_a_manager_of_another_workspace_gets_nothing(self):
        before = Annotation.objects.count()
        r = self.post(self.other_manager, "unassign_tasks", [self.task2.id])
        self.assertIn(r.status_code, (403, 404))
        self.assertEqual(Annotation.objects.count(), before)

    def test_id_format_variants_are_dropped(self):
        for ids in (["+%d" % self.task2.id], [" %d" % self.task2.id], ["%d.0" % self.task2.id],
                    ["".join(chr(0xFF10 + int(d)) for d in str(self.task2.id))], [True], [[self.task2.id]],
                    {"id": self.task2.id}, str(self.task2.id)):
            r = self.post(self.owner, "unassign_tasks", ids)
            self.assertIn(r.status_code, (200, 400), ids)
            self.assertTrue(Annotation.objects.filter(pk=self.ann2.pk).exists(), ids)

    def test_stringified_ids_are_plain_digits_only(self):
        r = self.post(self.owner, "unassign_tasks", [str(self.task2.id)])
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Annotation.objects.filter(pk=self.ann2.pk).exists())

    def test_naming_a_person_still_works_for_editors_and_stays_refused_for_members(self):
        r = self.post(self.owner, "unassign_tasks", [self.task2.id], query=f"?annotator_id={self.second.id}")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Annotation.objects.filter(pk=self.ann2.pk).exists())
        r = self.post(self.annotator, "unassign_tasks", [self.task_a.id], query=f"?annotator_id={self.second.id}")
        self.assertEqual(r.status_code, 403)

    # ---- an annotator can only deallocate their own tasks ----
    def test_an_annotator_by_ids_touches_only_their_own_tasks(self):
        r = self.post(self.annotator, "unassign_tasks", [self.task2.id, self.task_a.id])
        self.assertEqual(r.status_code, 200)
        self.assertTrue(Annotation.objects.filter(pk=self.ann2.pk).exists())  # the second annotator's work stays
        self.assertFalse(Annotation.objects.filter(pk=self.annotation_a.pk).exists())  # own unlabeled task goes

    def test_non_editors_cannot_use_the_editor_path_for_finished_work(self):
        Annotation.objects.filter(pk=self.ann2.pk).update(annotation_status="labeled")
        Task.objects.filter(pk=self.task2.pk).update(task_status="reviewed")
        r = self.post(self.second, "unassign_tasks", [self.task2.id])
        self.assertEqual(r.status_code, 403)
        self.assertTrue(Annotation.objects.filter(pk=self.ann2.pk).exists())

    def test_a_reviewer_is_not_an_editor_on_the_annotator_route(self):
        # the reviewer is listed as an annotator of the project too (the fixture): their own tasks only, so nothing here
        r = self.post(self.reviewer, "unassign_tasks", [self.task2.id])
        self.assertEqual(r.status_code, 200)
        self.assertTrue(Annotation.objects.filter(pk=self.ann2.pk).exists())

    def test_status_based_requests_without_a_person_still_act_on_the_caller(self):
        # ``annotation_status=...`` without ``annotator_id`` keeps meaning "my own work" even for an editor
        Annotation.objects.filter(pk=self.ann2.pk).update(annotation_status="unlabeled")
        self.project_a.annotators.add(self.manager)
        r = self.client_for(self.manager).post(
            f"/projects/{self.project_a.id}/unassign_tasks/?annotation_status=['unlabeled']", {}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(Annotation.objects.filter(pk=self.ann2.pk).exists())


class CallerEditsProjectTests(TenantTestCase):
    """``caller_edits_project`` is ``can_edit_project``: a demoted manager is no editor."""

    def setUp(self):
        super().setUp()
        self.demoted = self.make_user("demoted@a.test", User.ANNOTATOR)
        self.ws_a.managers.add(self.demoted)  # stale: still listed as manager of the workspace
        self.project_a.annotators.add(self.demoted)
        self.task_d = Task.objects.create(project_id=self.project_a, data={"x": 1}, task_status="reviewed")
        self.task_d.annotation_users.add(self.demoted)
        self.mine = Annotation.objects.create(task=self.task_d, result=[], completed_by=self.demoted,
                                              annotation_status="labeled")
        self.review = Annotation.objects.create(task=self.task_d, result=[], completed_by=self.reviewer,
                                                annotation_type=2, annotation_status="accepted",
                                                parent_annotation=self.mine)

    def test_helper_follows_can_edit_project(self):
        from projects.utils import caller_edits_project

        class R:  # only ``.user`` is read
            def __init__(self, user):
                self.user = user

        self.assertFalse(caller_edits_project(R(self.demoted), self.project_a))
        for user in (self.manager, self.owner, self.admin_a, self.superuser):
            self.assertTrue(caller_edits_project(R(user), self.project_a), user.email)
        for user in (self.other_manager, self.annotator, self.reviewer, self.outsider):
            self.assertFalse(caller_edits_project(R(user), self.project_a), user.email)

    def test_demoted_manager_cannot_reset_own_reviewed_work(self):
        r = self.client_for(self.demoted).post(
            f"/projects/{self.project_a.id}/unassign_tasks/", {"task_ids": [self.task_d.id]}, format="json")
        self.assertEqual(r.status_code, 403)
        self.assertTrue(Annotation.objects.filter(pk__in=[self.mine.pk, self.review.pk]).count() == 2)
        self.task_d.refresh_from_db()
        self.assertEqual(self.task_d.task_status, "reviewed")

    def test_demoted_manager_cannot_name_somebody_else(self):
        r = self.client_for(self.demoted).post(
            f"/projects/{self.project_a.id}/unassign_tasks/?annotator_id={self.annotator.id}",
            {"task_ids": [self.task_a.id]}, format="json")
        self.assertEqual(r.status_code, 403)
        self.assertTrue(Annotation.objects.filter(pk=self.annotation_a.pk).exists())

    def test_demoted_manager_cannot_delete_a_review_by_annotation_destroy(self):
        r = self.client_for(self.demoted).delete(f"/annotation/{self.review.id}/")
        self.assertIn(r.status_code, (403, 404))
        self.assertTrue(Annotation.objects.filter(pk=self.review.pk).exists())

    def test_a_current_manager_still_resets_finished_work(self):
        r = self.client_for(self.manager).post(
            f"/projects/{self.project_a.id}/unassign_tasks/?annotator_id={self.demoted.id}",
            {"task_ids": [self.task_d.id]}, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Annotation.objects.filter(pk__in=[self.mine.pk, self.review.pk]).exists())
