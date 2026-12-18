"""Wave 4, C1: the three unassign routes (annotation, review, super check).

Before: ``{"task_ids": [...]}`` in the body made any project member delete everybody's annotations on those
tasks and reset ``Task.objects.filter(id__in=task_ids)`` with no project filter (so tasks of other projects
and organisations were reset too). Now: the caller acts only on their own work in THIS project.
"""
from projects.models import Project
from tasks.models import (
    ANNOTATED,
    ANNOTATOR_ANNOTATION,
    INCOMPLETE,
    LABELED,
    REVIEWED,
    REVIEWER_ANNOTATION,
    SUPER_CHECKER_ANNOTATION,
    Annotation,
    Task,
)
from users.models import User

from .helpers import TenantTestCase

ROUTES = ("unassign_tasks", "unassign_review_tasks", "unassign_supercheck_tasks")


def task_state(task):
    task.refresh_from_db()
    return (
        task.task_status,
        task.review_user_id,
        task.super_check_user_id,
        sorted(task.annotation_users.values_list("pk", flat=True)),
        task.revision_loop_count,
    )


class UnassignScopeTests(TenantTestCase):
    def post(self, user, route, task_ids, project=None, query=""):
        project = project or self.project_a
        return self.client_for(user).post(
            f"/projects/{project.id}/{route}/{query}", {"task_ids": task_ids}, format="json"
        )

    def test_foreign_organisation_task_is_never_touched(self):
        Task.objects.filter(pk=self.task_b.pk).update(
            task_status=ANNOTATED, review_user=self.reviewer_b
        )
        before = task_state(self.task_b)
        ann_before = list(Annotation.objects.filter(task=self.task_b).values_list("pk", flat=True))
        for route in ROUTES:
            for user in (self.annotator, self.reviewer, self.checker):
                self.post(user, route, [self.task_b.id])
                self.assertEqual(before, task_state(self.task_b), f"{route} as {user.email}")
        self.assertEqual(
            ann_before,
            list(Annotation.objects.filter(task=self.task_b).values_list("pk", flat=True)),
        )

    def test_task_of_another_project_of_the_same_organisation_is_never_touched(self):
        other = Project.objects.create(
            title="Other A project", organization_id=self.org, workspace_id=self.ws_a2,
            created_by=self.owner, is_published=True,
        )
        other.annotators.add(self.annotator)
        task = Task.objects.create(
            project_id=other, data={"text": "x"}, task_status=ANNOTATED, review_user=self.reviewer,
            super_check_user=self.checker,
        )
        task.annotation_users.add(self.annotator)
        ann = Annotation.objects.create(task=task, result=[], completed_by=self.annotator)
        before = task_state(task)
        for route in ROUTES:
            self.post(self.annotator, route, [task.id])  # named through project A
            self.assertEqual(before, task_state(task), route)
        self.assertTrue(Annotation.objects.filter(pk=ann.pk).exists())

    def test_coworkers_annotation_is_preserved(self):
        other = self.make_user("second@a.test", User.ANNOTATOR)
        self.project_a.annotators.add(other)
        task = Task.objects.create(project_id=self.project_a, data={"text": "t2"}, task_status=ANNOTATED)
        task.annotation_users.add(other)
        ann = Annotation.objects.create(
            task=task, result=[{"x": 1}], completed_by=other, annotation_status=LABELED
        )
        before = task_state(task)
        for route in ROUTES:
            self.post(self.annotator, route, [task.id])
        self.assertTrue(Annotation.objects.filter(pk=ann.pk).exists())
        self.assertEqual(before, task_state(task))

    def test_review_and_supercheck_annotations_of_others_are_preserved(self):
        task = Task.objects.create(
            project_id=self.project_a, data={"text": "t3"}, task_status=REVIEWED,
            review_user=self.reviewer, super_check_user=self.checker,
        )
        task.annotation_users.add(self.annotator)
        a = Annotation.objects.create(task=task, result=[], completed_by=self.annotator, annotation_status=LABELED)
        r = Annotation.objects.create(
            task=task, result=[], completed_by=self.reviewer, annotation_type=REVIEWER_ANNOTATION,
            parent_annotation=a, annotation_status="accepted",
        )
        s = Annotation.objects.create(
            task=task, result=[], completed_by=self.checker, annotation_type=SUPER_CHECKER_ANNOTATION,
            parent_annotation=r, annotation_status="validated",
        )
        # the annotator cannot reset the reviewer's or super checker's work through any route: the
        # other two routes act on the caller's own (annotator-type) work only, and the annotator route
        # refuses the caller's own labeled annotation because the others' work is built on it
        before = task_state(task)
        for route in ROUTES:
            self.post(self.annotator, route, [task.id])
        self.post(self.annotator, "unassign_tasks", [], query="?annotation_status=['labeled']")
        self.assertEqual(Annotation.objects.filter(pk__in=[a.pk, r.pk, s.pk]).count(), 3)
        self.assertEqual(before, task_state(task))
        task.refresh_from_db()
        self.assertEqual(task.review_user_id, self.reviewer.id)
        self.assertEqual(task.super_check_user_id, self.checker.id)

    def test_member_without_the_role_is_refused(self):
        reviewer_only = self.make_user("revonly@a.test", User.REVIEWER)
        self.project_a.annotation_reviewers.add(reviewer_only)
        before = task_state(self.task_a)
        r = self.post(reviewer_only, "unassign_tasks", [self.task_a.id])
        self.assertEqual(r.status_code, 403)
        r = self.post(reviewer_only, "unassign_supercheck_tasks", [self.task_a.id])
        self.assertEqual(r.status_code, 403)
        self.assertEqual(before, task_state(self.task_a))

    def test_non_member_gets_404(self):
        for route in ROUTES:
            self.assertEqual(self.post(self.outsider, route, [self.task_b.id]).status_code, 404)

    def test_naming_somebody_else_needs_a_project_editor(self):
        other = self.make_user("second@a.test", User.ANNOTATOR)
        self.project_a.annotators.add(other)
        before = task_state(self.task_a)
        r = self.post(self.annotator, "unassign_tasks", [self.task_a.id], query=f"?annotator_id={other.id}")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(before, task_state(self.task_a))

    def test_manager_cannot_name_somebody_of_another_organisation_or_project(self):
        before = task_state(self.task_a)
        for target in (self.annotator_b, self.outsider):  # other organisation / not a member
            r = self.post(self.manager, "unassign_tasks", [self.task_a.id], query=f"?annotator_id={target.id}")
            self.assertEqual(r.status_code, 404, target.email)
        r = self.post(self.manager, "unassign_tasks", [self.task_a.id], query="?annotator_id=999999999")
        self.assertEqual(r.status_code, 404)
        r = self.post(self.manager, "unassign_tasks", [self.task_a.id], query="?annotator_id=%2B5")
        self.assertEqual(r.status_code, 404)
        self.assertEqual(before, task_state(self.task_a))

    # ---- legitimate flows keep working ----
    def test_annotator_unassigns_own_task_by_ids(self):
        r = self.post(self.annotator, "unassign_tasks", [self.task_a.id])
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Annotation.objects.filter(pk=self.annotation_a.pk).exists())
        self.task_a.refresh_from_db()
        self.assertEqual(self.task_a.task_status, INCOMPLETE)
        self.assertEqual(self.task_a.annotation_users.count(), 0)

    def test_annotator_unassigns_by_status_as_the_frontend_does(self):
        # the frontend offers de-allocation for status "unlabeled" only (TaskTable.jsx)
        Annotation.objects.filter(pk=self.annotation_a.pk).update(annotation_status="unlabeled")
        r = self.client_for(self.annotator).post(
            f"/projects/{self.project_a.id}/unassign_tasks/?annotation_status=['unlabeled']", {}, format="json"
        )
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Annotation.objects.filter(pk=self.annotation_a.pk).exists())

    def test_manager_unassigns_an_annotator_by_status(self):
        Annotation.objects.filter(pk=self.annotation_a.pk).update(annotation_status=LABELED)
        r = self.client_for(self.manager).post(
            f"/projects/{self.project_a.id}/unassign_tasks/?annotator_id={self.annotator.id}"
            "&annotation_status=['labeled']",
            {},
            format="json",
        )
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Annotation.objects.filter(pk=self.annotation_a.pk).exists())

    def test_owner_may_unassign_an_annotator_by_ids(self):
        r = self.post(self.owner, "unassign_tasks", [self.task_a.id], query=f"?annotator_id={self.annotator.id}")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Annotation.objects.filter(pk=self.annotation_a.pk).exists())

    def test_reviewer_unassigns_own_review_by_ids(self):
        Task.objects.filter(pk=self.task_a.pk).update(task_status=ANNOTATED)
        Annotation.objects.filter(pk=self.annotation_a.pk).update(annotation_status=LABELED)
        rev = Annotation.objects.create(
            task=self.task_a, result=[], completed_by=self.reviewer, annotation_type=REVIEWER_ANNOTATION,
            parent_annotation=self.annotation_a, annotation_status="unreviewed",
        )
        r = self.post(self.reviewer, "unassign_review_tasks", [self.task_a.id])
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Annotation.objects.filter(pk=rev.pk).exists())
        self.assertTrue(Annotation.objects.filter(pk=self.annotation_a.pk).exists())
        self.task_a.refresh_from_db()
        self.assertEqual(self.task_a.task_status, ANNOTATED)
        self.assertIsNone(self.task_a.review_user_id)

    def test_checker_unassigns_own_supercheck_by_ids(self):
        Task.objects.filter(pk=self.task_a.pk).update(task_status=REVIEWED)
        sc = Annotation.objects.create(
            task=self.task_a, result=[], completed_by=self.checker, annotation_type=SUPER_CHECKER_ANNOTATION,
            parent_annotation=self.annotation_a, annotation_status="unvalidated",
        )
        r = self.post(self.checker, "unassign_supercheck_tasks", [self.task_a.id])
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Annotation.objects.filter(pk=sc.pk).exists())
        self.task_a.refresh_from_db()
        self.assertEqual(self.task_a.task_status, REVIEWED)
        self.assertIsNone(self.task_a.super_check_user_id)

    def test_malformed_ids_do_not_crash(self):
        for body in ("abc", {"x": 1}, [None, "1; drop", 1.5, -3, "+5"]):
            for route in ROUTES:
                r = self.client_for(self.annotator).post(
                    f"/projects/{self.project_a.id}/{route}/", {"task_ids": body}, format="json"
                )
                self.assertNotEqual(r.status_code, 500, (route, body))
        self.assertTrue(Annotation.objects.filter(pk=self.annotation_a.pk).exists())
