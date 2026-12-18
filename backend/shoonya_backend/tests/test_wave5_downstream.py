"""Wave 5, I1: a person may give back only their own UNSUBMITTED work, and nobody destroys the work other
people built on it through the unassign routes or through annotation DELETE (only project editors reset
finished work, deliberately, through the unassign routes)."""
from tasks.models import (
    ANNOTATED,
    ANNOTATOR_ANNOTATION,
    EXPORTED,
    INCOMPLETE,
    LABELED,
    REVIEWED,
    REVIEWER_ANNOTATION,
    SUPER_CHECKED,
    SUPER_CHECKER_ANNOTATION,
    Annotation,
    Task,
)

from .helpers import TenantTestCase


def state(task):
    task.refresh_from_db()
    return (
        task.task_status,
        task.review_user_id,
        task.super_check_user_id,
        sorted(task.annotation_users.values_list("pk", flat=True)),
        task.revision_loop_count,
    )


class Chain:
    """A task with an annotator annotation, the reviewer's review under it and a super check under that."""

    def __init__(self, case, task_status=SUPER_CHECKED, ann_status="labeled"):
        self.task = Task.objects.create(
            project_id=case.project_a,
            data={"text": "chain"},
            task_status=task_status,
            review_user=case.reviewer,
            super_check_user=case.checker,
        )
        self.task.annotation_users.add(case.annotator)
        self.ann = Annotation.objects.create(
            task=self.task,
            result=[],
            completed_by=case.annotator,
            annotation_status=ann_status,
        )
        self.rev = Annotation.objects.create(
            task=self.task,
            result=[],
            completed_by=case.reviewer,
            annotation_type=REVIEWER_ANNOTATION,
            parent_annotation=self.ann,
            annotation_status="accepted",
        )
        self.sc = Annotation.objects.create(
            task=self.task,
            result=[],
            completed_by=case.checker,
            annotation_type=SUPER_CHECKER_ANNOTATION,
            parent_annotation=self.rev,
            annotation_status="validated",
        )

    def all_exist(self):
        return (
            Annotation.objects.filter(pk__in=[self.ann.pk, self.rev.pk, self.sc.pk]).count()
            == 3
        )


class DownstreamWorkTests(TenantTestCase):
    def call(self, user, route, task_ids=None, query=""):
        return self.client_for(user).post(
            f"/projects/{self.project_a.id}/{route}/{query}",
            {"task_ids": task_ids} if task_ids is not None else {},
            format="json",
        )

    # ---- annotator route
    def test_annotator_cannot_reset_finished_work_by_task_ids(self):
        c = Chain(self)
        before = state(c.task)
        r = self.call(self.annotator, "unassign_tasks", [c.task.id])
        self.assertEqual(r.status_code, 403)
        self.assertTrue(c.all_exist())
        self.assertEqual(before, state(c.task))

    def test_annotator_cannot_reset_finished_work_by_status(self):
        c = Chain(self)
        before = state(c.task)
        r = self.call(
            self.annotator, "unassign_tasks", query="?annotation_status=['labeled']"
        )
        self.assertEqual(r.status_code, 403)
        self.assertTrue(c.all_exist())
        self.assertEqual(before, state(c.task))

    def test_annotator_cannot_reset_an_exported_task(self):
        c = Chain(self, task_status=EXPORTED)
        r = self.call(self.annotator, "unassign_tasks", [c.task.id])
        self.assertEqual(r.status_code, 403)
        self.assertTrue(c.all_exist())
        self.assertEqual(c.task.refresh_from_db() or c.task.task_status, EXPORTED)

    def test_annotator_cannot_reset_a_labeled_task_nobody_reviewed_yet(self):
        # submitted work is not "unsubmitted": only a project editor resets it
        Annotation.objects.filter(pk=self.annotation_a.pk).update(annotation_status=LABELED)
        Task.objects.filter(pk=self.task_a.pk).update(task_status=ANNOTATED)
        r = self.call(self.annotator, "unassign_tasks", [self.task_a.id])
        self.assertEqual(r.status_code, 403)
        self.assertTrue(Annotation.objects.filter(pk=self.annotation_a.pk).exists())

    def test_unsubmitted_work_with_a_child_annotation_is_not_given_back(self):
        c = Chain(self, task_status=ANNOTATED, ann_status="draft")
        r = self.call(self.annotator, "unassign_tasks", [c.task.id])
        self.assertEqual(r.status_code, 403)
        self.assertTrue(c.all_exist())

    def test_unlabeled_draft_and_skipped_work_can_be_given_back(self):
        # what the frontend sends (unlabeled) and the other two unsubmitted states
        for ann_status in ("unlabeled", "draft", "skipped"):
            t = Task.objects.create(project_id=self.project_a, data={"text": ann_status})
            t.annotation_users.add(self.annotator)
            a = Annotation.objects.create(
                task=t, result=[], completed_by=self.annotator, annotation_status=ann_status
            )
            r = self.call(self.annotator, "unassign_tasks", [t.id])
            self.assertEqual(r.status_code, 200, ann_status)
            self.assertFalse(Annotation.objects.filter(pk=a.pk).exists(), ann_status)
            t.refresh_from_db()
            self.assertEqual(t.task_status, INCOMPLETE)
            self.assertEqual(t.annotation_users.count(), 0)

    def test_unlabeled_work_by_status_as_the_frontend_does(self):
        t = Task.objects.create(project_id=self.project_a, data={"text": "u"})
        t.annotation_users.add(self.annotator)
        a = Annotation.objects.create(
            task=t, result=[], completed_by=self.annotator, annotation_status="unlabeled"
        )
        r = self.call(
            self.annotator, "unassign_tasks", query="?annotation_status=['unlabeled']"
        )
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Annotation.objects.filter(pk=a.pk).exists())

    # ---- reviewer route
    def test_reviewer_cannot_delete_the_super_check_below_their_review(self):
        c = Chain(self, task_status=SUPER_CHECKED)
        before = state(c.task)
        r = self.call(self.reviewer, "unassign_review_tasks", [c.task.id])
        self.assertEqual(r.status_code, 403)
        self.assertTrue(c.all_exist())
        self.assertEqual(before, state(c.task))
        r = self.call(
            self.reviewer, "unassign_review_tasks", query="?review_status=['accepted']"
        )
        self.assertEqual(r.status_code, 403)
        self.assertTrue(c.all_exist())

    def test_reviewer_gives_back_an_unreviewed_review(self):
        t = Task.objects.create(
            project_id=self.project_a, data={"text": "r"}, task_status=ANNOTATED,
            review_user=self.reviewer,
        )
        a = Annotation.objects.create(task=t, result=[], completed_by=self.annotator, annotation_status="labeled")
        rev = Annotation.objects.create(
            task=t, result=[], completed_by=self.reviewer, annotation_type=REVIEWER_ANNOTATION,
            parent_annotation=a, annotation_status="unreviewed",
        )
        r = self.call(
            self.reviewer, "unassign_review_tasks", query="?review_status=['unreviewed']"
        )
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Annotation.objects.filter(pk=rev.pk).exists())
        self.assertTrue(Annotation.objects.filter(pk=a.pk).exists())
        t.refresh_from_db()
        self.assertEqual((t.task_status, t.review_user_id), (ANNOTATED, None))

    # ---- super checker route
    def test_checker_cannot_reset_a_finished_super_check(self):
        c = Chain(self, task_status=EXPORTED)
        r = self.call(self.checker, "unassign_supercheck_tasks", [c.task.id])
        self.assertEqual(r.status_code, 403)
        self.assertTrue(c.all_exist())
        r = self.call(
            self.checker, "unassign_supercheck_tasks", query="?supercheck_status=['validated']"
        )
        self.assertEqual(r.status_code, 403)
        self.assertTrue(c.all_exist())

    def test_checker_gives_back_an_unvalidated_super_check(self):
        t = Task.objects.create(
            project_id=self.project_a, data={"text": "s"}, task_status=REVIEWED,
            super_check_user=self.checker,
        )
        a = Annotation.objects.create(task=t, result=[], completed_by=self.annotator, annotation_status="labeled")
        rev = Annotation.objects.create(
            task=t, result=[], completed_by=self.reviewer, annotation_type=REVIEWER_ANNOTATION,
            parent_annotation=a, annotation_status="accepted",
        )
        sc = Annotation.objects.create(
            task=t, result=[], completed_by=self.checker, annotation_type=SUPER_CHECKER_ANNOTATION,
            parent_annotation=rev, annotation_status="unvalidated",
        )
        r = self.call(
            self.checker, "unassign_supercheck_tasks", query="?supercheck_status=['unvalidated']"
        )
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Annotation.objects.filter(pk=sc.pk).exists())
        self.assertTrue(Annotation.objects.filter(pk__in=[a.pk, rev.pk]).count() == 2)

    # ---- project editors keep the deliberate reset
    def test_project_editors_may_reset_finished_work(self):
        for editor in (self.manager, self.owner):
            c = Chain(self)
            r = self.call(
                editor,
                "unassign_tasks",
                [c.task.id],
                query=f"?annotator_id={self.annotator.id}",
            )
            self.assertEqual(r.status_code, 200, editor.email)
            self.assertFalse(
                Annotation.objects.filter(pk__in=[c.ann.pk, c.rev.pk, c.sc.pk]).exists()
            )
            self.assertEqual(state(c.task)[0], INCOMPLETE)

    def test_a_manager_who_is_also_an_annotator_is_an_editor(self):
        self.project_a.annotators.add(self.manager)
        c = Chain(self)
        Annotation.objects.filter(pk=c.ann.pk).update(completed_by=self.manager)
        c.task.annotation_users.add(self.manager)
        r = self.call(self.manager, "unassign_tasks", [c.task.id])
        self.assertEqual(r.status_code, 200)


class AnnotationDestroyTests(TenantTestCase):
    def delete(self, user, annotation):
        return self.client_for(user).delete(f"/annotation/{annotation.pk}/")

    def test_delete_with_a_review_under_it_is_refused_and_changes_nothing(self):
        c = Chain(self, task_status=REVIEWED)
        before = state(c.task)
        r = self.delete(self.annotator, c.ann)
        self.assertEqual(r.status_code, 409)
        self.assertTrue(c.all_exist())
        self.assertEqual(before, state(c.task))
        # not even a project editor deletes work that others built on from this route
        r = self.delete(self.manager, c.ann)
        self.assertEqual(r.status_code, 409)
        self.assertTrue(c.all_exist())
        self.assertEqual(before, state(c.task))

    def test_delete_on_an_exported_task_is_refused_for_the_author(self):
        t = Task.objects.create(project_id=self.project_a, data={"x": 1}, task_status=EXPORTED)
        a = Annotation.objects.create(task=t, result=[], completed_by=self.annotator, annotation_status="labeled")
        r = self.delete(self.annotator, a)
        self.assertEqual(r.status_code, 403)
        self.assertTrue(Annotation.objects.filter(pk=a.pk).exists())
        self.assertEqual(state(t)[0], EXPORTED)

    def test_author_deletes_own_unreviewed_annotation(self):
        # what Label Studio's delete button does while the annotator is still working
        Task.objects.filter(pk=self.task_a.pk).update(task_status=ANNOTATED)
        r = self.delete(self.annotator, self.annotation_a)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Annotation.objects.filter(pk=self.annotation_a.pk).exists())
        self.assertEqual(state(self.task_a)[0], INCOMPLETE)

    def test_task_status_is_not_changed_when_the_delete_does_not_happen(self):
        # another annotator's annotation may not be deleted by a colleague: task stays as it was
        Task.objects.filter(pk=self.task_a.pk).update(task_status=ANNOTATED)
        r = self.delete(self.reviewer, self.annotation_a)
        self.assertEqual(r.status_code, 403)
        self.assertEqual(state(self.task_a)[0], ANNOTATED)
        self.assertTrue(Annotation.objects.filter(pk=self.annotation_a.pk).exists())

    def test_reviewer_deleting_own_review_returns_the_task_to_annotated(self):
        t = Task.objects.create(project_id=self.project_a, data={"x": 2}, task_status=ANNOTATED)
        a = Annotation.objects.create(task=t, result=[], completed_by=self.annotator, annotation_status="labeled")
        rev = Annotation.objects.create(
            task=t, result=[], completed_by=self.reviewer, annotation_type=REVIEWER_ANNOTATION,
            parent_annotation=a, annotation_status="unreviewed",
        )
        r = self.delete(self.reviewer, rev)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(Annotation.objects.filter(pk=a.pk).exists())
        self.assertEqual(state(t)[0], ANNOTATED)
