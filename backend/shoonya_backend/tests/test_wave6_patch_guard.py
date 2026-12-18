"""Wave 6, I-B: ``PATCH /annotation/<id>/`` (and find-and-replace, the deferred M9) must not reset finished work.

A person who does not run the project may not change an annotation once the task is past the annotation's stage
(the same table as the unassign routes), and an annotator may not change work somebody has built on (a review that is
not ``to_be_revised``). The loops that exist on purpose still work: revising after ``to_be_revised``, re-reviewing after
a super check rejection, autosave, and everything a project editor does."""
from tasks.models import Annotation, Task

from .helpers import TenantTestCase

TEXT = [{"value": {"text": ["hello world"]}}]


class FinishedChain(TenantTestCase):
    """annotator -> reviewer -> super checker chain on ``task_a`` with the task in the given status."""

    def chain(self, task_status="super_checked", review_status="accepted", check_status="validated"):
        self.annotation_a.annotation_status = "labeled"
        self.annotation_a.result = [{"v": "annotator work"}]
        self.annotation_a.save()
        self.review = Annotation.objects.create(
            task=self.task_a, result=[{"v": "reviewer work"}], completed_by=self.reviewer,
            annotation_type=2, annotation_status=review_status, parent_annotation=self.annotation_a,
        )
        self.supercheck = None
        if check_status:
            self.supercheck = Annotation.objects.create(
                task=self.task_a, result=[{"v": "checker work"}], completed_by=self.checker,
                annotation_type=3, annotation_status=check_status, parent_annotation=self.review,
            )
        Task.objects.filter(pk=self.task_a.pk).update(
            task_status=task_status, correct_annotation=self.supercheck or self.review
        )

    def reset_chain(self):
        """drop the review and super check of a previous ``chain()`` (children first: the parent link is protected)"""
        Annotation.objects.filter(task=self.task_a, annotation_type=3).delete()
        Annotation.objects.filter(task=self.task_a, annotation_type=2).delete()

    def patch(self, user, annotation, status, result=None, **extra):
        body = {"task_id": self.task_a.id, "annotation_status": status, "result": result or [{"v": "overwritten"}],
                "lead_time": 1}
        body.update(extra)
        return self.client_for(user).patch(f"/annotation/{annotation.id}/", body, format="json")

    def snapshot(self):
        self.task_a.refresh_from_db()
        self.annotation_a.refresh_from_db()
        rows = {a.id: (a.annotation_status, a.result) for a in Annotation.objects.filter(task=self.task_a)}
        return self.task_a.task_status, self.task_a.correct_annotation_id, rows


class PatchRefusedOnFinishedWork(FinishedChain):
    """The four reproductions of the review (``PatchResetsFinishedTaskProbe``)."""

    def assertRefused(self, response, before):
        self.assertEqual(response.status_code, 403, response.content[:200])
        self.assertEqual(self.snapshot(), before)

    def test_annotator_patch_to_draft_on_an_exported_task(self):
        self.chain("exported")
        before = self.snapshot()
        self.assertRefused(self.patch(self.annotator, self.annotation_a, "draft"), before)

    def test_annotator_patch_to_labeled_on_a_super_checked_task(self):
        self.chain("super_checked")
        before = self.snapshot()
        self.assertRefused(self.patch(self.annotator, self.annotation_a, "labeled", [{"v": "rewritten"}]), before)

    def test_reviewer_patch_to_draft_on_a_super_checked_task(self):
        self.chain("super_checked")
        before = self.snapshot()
        self.assertRefused(self.patch(self.reviewer, self.review, "draft"), before)

    def test_reviewer_patch_to_be_revised_on_a_super_checked_task_does_not_overwrite_the_annotator(self):
        self.chain("super_checked")
        before = self.snapshot()
        r = self.patch(self.reviewer, self.review, "to_be_revised", [{"v": "garbage"}],
                       parent_annotation=self.annotation_a.id)
        self.assertRefused(r, before)

    def test_every_blocked_task_status_per_annotation_type(self):
        blocked = {1: ("reviewed", "super_checked", "exported", "freezed"),
                   2: ("super_checked", "exported", "freezed"), 3: ("exported", "freezed")}
        for ann_type, statuses in blocked.items():
            for task_status in statuses:
                self.reset_chain()
                self.chain(task_status)
                ann = {1: self.annotation_a, 2: self.review, 3: self.supercheck}[ann_type]
                user = {1: self.annotator, 2: self.reviewer, 3: self.checker}[ann_type]
                before = self.snapshot()
                status = {1: "draft", 2: "draft", 3: "draft"}[ann_type]
                r = self.patch(user, ann, status, parent_annotation=ann.parent_annotation_id)
                self.assertEqual(r.status_code, 403, (ann_type, task_status))
                self.assertEqual(self.snapshot(), before, (ann_type, task_status))

    def test_annotator_cannot_change_work_that_a_review_is_built_on(self):
        # task still "annotated" but a review (not to_be_revised) exists under the annotation
        for review_status in ("unreviewed", "draft", "accepted", "skipped"):
            self.reset_chain()
            self.chain("annotated", review_status=review_status, check_status=None)
            before = self.snapshot()
            r = self.patch(self.annotator, self.annotation_a, "labeled", [{"v": "late edit"}])
            self.assertRefused(r, before)

    def test_the_guard_also_covers_a_request_that_carries_auto_save(self):
        self.chain("exported")
        before = self.snapshot()
        r = self.patch(self.annotator, self.annotation_a, "draft", auto_save=False)
        # any value of ``auto_save`` switches the autosave branch on; finished work is refused there as well
        self.assertIn(r.status_code, (400, 403))
        self.assertEqual(self.snapshot(), before)
        # ... and an annotator whose annotation is still a draft cannot autosave over a task that moved on
        Annotation.objects.filter(pk=self.annotation_a.pk).update(annotation_status="draft")
        before = self.snapshot()
        r = self.patch(self.annotator, self.annotation_a, "draft", auto_save=True)
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.snapshot(), before)

    def test_other_body_variants_do_not_slip_past(self):
        self.chain("exported")
        before = self.snapshot()
        for extra in ({"annotation_status": ["draft"]}, {"annotation_status": None}, {"task_id": str(self.task_a.id)},
                      {"parent_annotation": None}, {"completed_by": self.reviewer.id}, {"task": self.task_a.id}):
            r = self.patch(self.annotator, self.annotation_a, "draft", **extra)
            self.assertIn(r.status_code, (400, 403), extra)
            self.assertEqual(self.snapshot(), before, extra)


class PatchLoopsStillWork(FinishedChain):
    def test_annotator_revises_after_to_be_revised(self):
        self.chain("incomplete", review_status="to_be_revised", check_status=None)
        Annotation.objects.filter(pk=self.annotation_a.pk).update(annotation_status="to_be_revised")
        r = self.patch(self.annotator, self.annotation_a, "labeled", [{"v": "revised"}])
        self.assertEqual(r.status_code, 200, r.content[:200])
        self.annotation_a.refresh_from_db()
        self.review.refresh_from_db()
        self.assertEqual(self.annotation_a.result, [{"v": "revised"}])
        self.assertEqual(self.review.annotation_status, "unreviewed")
        self.task_a.refresh_from_db()
        self.assertEqual(self.task_a.task_status, "annotated")

    def test_annotator_saves_a_draft_while_revising(self):
        self.chain("incomplete", review_status="to_be_revised", check_status=None)
        Annotation.objects.filter(pk=self.annotation_a.pk).update(annotation_status="to_be_revised")
        self.assertEqual(self.patch(self.annotator, self.annotation_a, "draft").status_code, 200)

    def test_annotator_submits_a_first_annotation(self):
        r = self.patch(self.annotator, self.annotation_a, "labeled", [{"v": "first"}])
        self.assertEqual(r.status_code, 200, r.content[:200])
        self.task_a.refresh_from_db()
        self.assertEqual(self.task_a.task_status, "annotated")

    def test_reviewer_reviews_an_annotated_task_and_changes_their_mind_while_reviewed(self):
        self.chain("annotated", review_status="unreviewed", check_status=None)
        Annotation.objects.filter(pk=self.annotation_a.pk).update(annotation_status="labeled")
        r = self.patch(self.reviewer, self.review, "accepted", [{"v": "ok"}], parent_annotation=self.annotation_a.id)
        self.assertEqual(r.status_code, 200, r.content[:200])
        self.task_a.refresh_from_db()
        self.assertEqual(self.task_a.task_status, "reviewed")
        r = self.patch(self.reviewer, self.review, "to_be_revised", [{"v": "no"}],
                       parent_annotation=self.annotation_a.id)
        self.assertEqual(r.status_code, 200, r.content[:200])
        self.task_a.refresh_from_db()
        self.assertEqual(self.task_a.task_status, "incomplete")

    def test_reviewer_re_reviews_after_a_super_check_rejection(self):
        # task is back at "annotated" with the rejected review and the rejected super check below it
        self.chain("annotated", review_status="rejected", check_status="rejected")
        Annotation.objects.filter(pk=self.annotation_a.pk).update(annotation_status="labeled")
        r = self.patch(self.reviewer, self.review, "accepted", [{"v": "again"}],
                       parent_annotation=self.annotation_a.id)
        self.assertEqual(r.status_code, 200, r.content[:200])
        self.task_a.refresh_from_db()
        self.assertEqual(self.task_a.task_status, "reviewed")

    def test_super_checker_validates_a_reviewed_task_and_rejects_a_super_checked_one(self):
        self.chain("reviewed", check_status="unvalidated")
        r = self.patch(self.checker, self.supercheck, "validated", [{"v": "fine"}], parent_annotation=self.review.id)
        self.assertEqual(r.status_code, 200, r.content[:200])
        self.task_a.refresh_from_db()
        self.assertEqual(self.task_a.task_status, "super_checked")
        r = self.patch(self.checker, self.supercheck, "rejected", [{"v": "no"}], parent_annotation=self.review.id)
        self.assertEqual(r.status_code, 200, r.content[:200])  # super_checked is not past the super checker's stage
        self.task_a.refresh_from_db()
        self.assertEqual(self.task_a.task_status, "annotated")

    def test_autosave_while_working_and_while_revising(self):
        r = self.client_for(self.annotator).patch(
            f"/annotation/{self.annotation_a.id}/",
            {"task_id": self.task_a.id, "result": [{"v": "auto"}], "lead_time": 2, "auto_save": True}, format="json")
        self.assertEqual(r.status_code, 200, r.content[:200])
        self.chain("incomplete", review_status="to_be_revised", check_status=None)
        Annotation.objects.filter(pk=self.annotation_a.pk).update(annotation_status="to_be_revised")
        r = self.client_for(self.annotator).patch(
            f"/annotation/{self.annotation_a.id}/",
            {"task_id": self.task_a.id, "result": [{"v": "auto 2"}], "lead_time": 3, "auto_save": True}, format="json")
        self.assertEqual(r.status_code, 200, r.content[:200])
        self.annotation_a.refresh_from_db()
        self.assertEqual(self.annotation_a.result, [{"v": "auto 2"}])

    def test_a_project_editor_may_still_rewrite_finished_work(self):
        # the workspace manager is the assigned reviewer of an exported task: editors are not limited
        self.chain("exported")
        Task.objects.filter(pk=self.task_a.pk).update(review_user=self.manager)
        Annotation.objects.filter(pk=self.review.pk).update(completed_by=self.manager)
        r = self.patch(self.manager, self.review, "draft", [{"v": "manager edit"}],
                       parent_annotation=self.annotation_a.id)
        self.assertEqual(r.status_code, 200, r.content[:200])

    def test_a_demoted_manager_is_not_an_editor(self):
        from users.models import User

        self.chain("exported")
        Task.objects.filter(pk=self.task_a.pk).update(review_user=self.manager)
        Annotation.objects.filter(pk=self.review.pk).update(completed_by=self.manager)
        User.objects.filter(pk=self.manager.pk).update(role=User.REVIEWER)  # still in ws_a.managers
        self.manager.refresh_from_db()
        before = self.snapshot()
        r = self.patch(self.manager, self.review, "draft", parent_annotation=self.annotation_a.id)
        self.assertIn(r.status_code, (403, 404))  # 404: no longer a member, the project is not visible to them
        self.assertEqual(self.snapshot(), before)


class FindAndReplaceGuard(FinishedChain):
    def url(self):
        return f"/task/{self.project_a.id}/find_and_replace_words_in_annotation/"

    def replace(self, user, task_status, annotation_type="annotation"):
        return self.client_for(user).post(self.url(), {
            "task_status": task_status, "annotation_type": annotation_type,
            "find_words": "hello", "replace_words": "bye"}, format="json")

    def texts(self):
        return {a.id: a.result for a in Annotation.objects.filter(task=self.task_a)}

    def setUp(self):
        super().setUp()
        self.annotation_a.result = [{"value": {"text": ["hello world"]}}]
        self.annotation_a.save()

    def chain_with_text(self, task_status, **kw):
        self.chain(task_status, **kw)
        for a in Annotation.objects.filter(task=self.task_a):
            a.result = [{"value": {"text": ["hello world"]}}]
            a.save()

    def test_annotator_cannot_rewrite_work_on_a_task_past_their_stage(self):
        for task_status in ("reviewed", "super_checked", "exported", "freezed"):
            self.reset_chain()
            self.chain_with_text(task_status)
            before = self.texts()
            r = self.replace(self.annotator, task_status)
            self.assertEqual(r.status_code, 403, task_status)
            self.assertEqual(self.texts(), before, task_status)

    def test_annotator_cannot_rewrite_work_a_review_is_built_on(self):
        self.chain_with_text("annotated", review_status="unreviewed", check_status=None)
        before = self.texts()
        r = self.replace(self.annotator, "annotated")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.texts(), before)

    def test_reviewer_and_checker_cannot_rewrite_past_their_stage(self):
        self.chain_with_text("super_checked")
        before = self.texts()
        self.assertEqual(self.replace(self.reviewer, "super_checked", "review").status_code, 403)
        self.assertEqual(self.texts(), before)
        Task.objects.filter(pk=self.task_a.pk).update(task_status="exported")  # the super check is final too
        self.assertEqual(self.replace(self.checker, "exported", "review").status_code, 403)
        self.assertEqual(self.texts(), before)

    def test_the_normal_use_still_works(self):
        Task.objects.filter(pk=self.task_a.pk).update(task_status="annotated")
        r = self.replace(self.annotator, "annotated")
        self.assertEqual(r.status_code, 200, r.content[:200])
        self.assertIn("1 annotations are modified", r.json()["message"])
        self.annotation_a.refresh_from_db()
        self.assertEqual(self.annotation_a.result[0]["value"]["text"][0], "bye world")

    def test_reviewer_rewrites_a_review_on_a_reviewed_task(self):
        self.chain_with_text("reviewed", check_status=None)
        r = self.replace(self.reviewer, "reviewed", "review")
        self.assertEqual(r.status_code, 200, r.content[:200])
        self.review.refresh_from_db()
        self.assertEqual(self.review.result[0]["value"]["text"][0], "bye world")

    def test_a_project_editor_is_not_limited(self):
        from tasks.models import Annotation as A

        t = Task.objects.create(project_id=self.project_a, data={"x": 1}, task_status="exported")
        A.objects.create(task=t, result=[{"value": {"text": ["hello again"]}}], completed_by=self.manager)
        r = self.replace(self.manager, "exported")
        self.assertEqual(r.status_code, 200, r.content[:200])
        self.assertIn("1 annotations are modified", r.json()["message"])
