"""Wave 6: tests that kill the three mutants the independent review found alive after wave 5 (a05, b03, j02)."""
from datetime import timedelta
from unittest import mock

from django.db.models.query import QuerySet
from django.utils.timezone import now

from projects.models import ANNOTATION_LOCK, REVIEW_LOCK, ProjectTaskRequestLock
from tasks.models import Annotation, Task

from .helpers import TenantTestCase

PARENT_FILTER = '"tasks_annotation"."parent_annotation_id" ='


class UnassignStageCheckAloneTests(TenantTestCase):
    """a05: the stage check of the unassign guard. Every other layer of the guard (status of the annotation,
    flag, children) is satisfied here, so only the task status can refuse."""

    def build(self, task_status, who):
        """one unsubmitted annotation of ``who`` ("annotator", "reviewer", "superchecker") with nothing under it, on
        a task whose status is already past that stage"""
        t = Task.objects.create(project_id=self.project_a, data={"x": 1}, task_status=task_status,
                                review_user=self.reviewer, super_check_user=self.checker)
        t.annotation_users.add(self.annotator)
        base = Annotation.objects.create(task=t, result=[], completed_by=self.second_author(),
                                         annotation_status="labeled")
        if who == "annotator":
            base.delete()
            return t, Annotation.objects.create(task=t, result=[], completed_by=self.annotator,
                                                annotation_status="unlabeled")
        review = Annotation.objects.create(task=t, result=[], completed_by=self.reviewer, annotation_type=2,
                                           parent_annotation=base,
                                           annotation_status="unreviewed" if who == "reviewer" else "accepted")
        if who == "reviewer":
            return t, review
        return t, Annotation.objects.create(task=t, result=[], completed_by=self.checker, annotation_type=3,
                                            parent_annotation=review, annotation_status="unvalidated")

    def second_author(self):
        if not hasattr(self, "_other"):
            self._other = self.make_user("author2@a.test", 1)
            self.project_a.annotators.add(self._other)
        return self._other

    def post(self, user, route, task):
        return self.client_for(user).post(f"/projects/{self.project_a.id}/{route}/", {"task_ids": [task.id]},
                                          format="json")

    def test_super_checker_cannot_withdraw_an_unvalidated_check_on_an_exported_task(self):
        for task_status in ("exported", "freezed"):
            t, sc = self.build(task_status, "superchecker")
            r = self.post(self.checker, "unassign_supercheck_tasks", t)
            self.assertEqual(r.status_code, 403, task_status)
            t.refresh_from_db()
            self.assertEqual(t.task_status, task_status)
            self.assertTrue(Annotation.objects.filter(pk=sc.pk).exists())

    def test_reviewer_cannot_withdraw_an_unreviewed_review_on_a_super_checked_task(self):
        for task_status in ("super_checked", "exported", "freezed"):
            t, rv = self.build(task_status, "reviewer")
            r = self.post(self.reviewer, "unassign_review_tasks", t)
            self.assertEqual(r.status_code, 403, task_status)
            self.assertTrue(Annotation.objects.filter(pk=rv.pk).exists())

    def test_annotator_cannot_withdraw_an_unlabeled_annotation_on_a_reviewed_task(self):
        for task_status in ("reviewed", "super_checked", "exported", "freezed"):
            t, an = self.build(task_status, "annotator")
            r = self.post(self.annotator, "unassign_tasks", t)
            self.assertEqual(r.status_code, 403, task_status)
            self.assertTrue(Annotation.objects.filter(pk=an.pk).exists())
            t.refresh_from_db()
            self.assertEqual(t.task_status, task_status)

    def test_the_same_withdrawals_work_while_the_task_is_at_their_stage(self):
        t, sc = self.build("reviewed", "superchecker")
        self.assertEqual(self.post(self.checker, "unassign_supercheck_tasks", t).status_code, 200)
        self.assertFalse(Annotation.objects.filter(pk=sc.pk).exists())
        t, rv = self.build("annotated", "reviewer")
        self.assertEqual(self.post(self.reviewer, "unassign_review_tasks", t).status_code, 200)
        self.assertFalse(Annotation.objects.filter(pk=rv.pk).exists())


class DestroyRaceTests(TenantTestCase):
    """b03: a review that appears between the "is anything built on this?" check and the delete. The delete is
    refused (protected foreign key) and the task must keep its status: the status change belongs inside the
    same transaction as the delete."""

    def test_review_created_between_check_and_delete_keeps_the_task_status(self):
        t = Task.objects.create(project_id=self.project_a, data={"x": 1}, task_status="annotated")
        t.annotation_users.add(self.annotator)
        a = Annotation.objects.create(task=t, result=[], completed_by=self.annotator, annotation_status="labeled")
        Annotation.objects.create(task=t, result=[], completed_by=self.reviewer, annotation_type=2,
                                  parent_annotation=a, annotation_status="unreviewed")
        real = QuerySet.exists
        calls = {"n": 0}

        def first_check_says_nothing(qs):
            try:
                where = str(qs.query).split(" WHERE ")[-1]
            except Exception:
                where = ""
            if where.startswith(PARENT_FILTER) and calls["n"] == 0:
                calls["n"] += 1
                return False  # the review is not there yet when the check runs
            return real(qs)

        with mock.patch.object(QuerySet, "exists", first_check_says_nothing):
            r = self.client_for(self.annotator).delete(f"/annotation/{a.id}/")
        self.assertEqual(calls["n"], 1)  # the patch really replaced the check (not a vacuous pass)
        self.assertEqual(r.status_code, 409)
        t.refresh_from_db()
        self.assertEqual(t.task_status, "annotated")
        self.assertTrue(Annotation.objects.filter(pk=a.pk).exists())

    def test_the_delete_still_goes_through_and_resets_the_task_when_nothing_is_built_on_it(self):
        t = Task.objects.create(project_id=self.project_a, data={"x": 1}, task_status="annotated")
        t.annotation_users.add(self.annotator)
        a = Annotation.objects.create(task=t, result=[], completed_by=self.annotator, annotation_status="labeled")
        r = self.client_for(self.annotator).delete(f"/annotation/{a.id}/")
        self.assertEqual(r.status_code, 200)
        t.refresh_from_db()
        self.assertEqual(t.task_status, "incomplete")


class ReleaseOnlyMyLockTests(TenantTestCase):
    """j02 (M8): releasing a project's pull lock deletes only the caller's own lock."""

    def lock_for(self, user, context=ANNOTATION_LOCK):
        return ProjectTaskRequestLock.objects.create(
            project=self.project_a, user=user, lock_context=context, expires_at=now() + timedelta(seconds=60))

    def test_user_b_cannot_release_the_lock_user_a_holds(self):
        lock = self.lock_for(self.annotator)
        self.project_a.release_lock(ANNOTATION_LOCK, self.reviewer)
        self.assertTrue(ProjectTaskRequestLock.objects.filter(pk=lock.pk).exists())
        self.assertEqual(self.project_a.is_locked(ANNOTATION_LOCK), 1)

    def test_the_holder_releases_their_own_lock_and_only_for_that_context(self):
        mine = self.lock_for(self.annotator)
        review = self.lock_for(self.annotator, REVIEW_LOCK)
        self.project_a.release_lock(ANNOTATION_LOCK, self.annotator)
        self.assertFalse(ProjectTaskRequestLock.objects.filter(pk=mine.pk).exists())
        self.assertTrue(ProjectTaskRequestLock.objects.filter(pk=review.pk).exists())
