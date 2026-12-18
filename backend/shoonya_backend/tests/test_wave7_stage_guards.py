"""Wave 7, M-1, M-2 and M-8 (the stage rules of the annotation routes).

M-1: wave 6 refused an annotator who rewrites work a review is built on; a reviewer who rewrote a review a super check
is built on was not refused (``to_be_revised`` then overwrote the annotator's result while the super checker's work
stayed), and a super checker could write on a task that had not reached them (``incomplete`` / ``annotated``).
M-2: ``POST /annotation/`` with ``mode=review`` created a review on a task in any status.
M-8: the "sent back for revision" notification was sent before the author check, so anybody in the project could
trigger it again and again by patching somebody else's review."""
from notifications.models import Notification
from tasks.models import Annotation, Task

from .helpers import TenantTestCase
from .test_wave6_patch_guard import FinishedChain


class ReviewerRewritesWorkASuperCheckIsBuiltOn(FinishedChain):
    def assertRefused(self, response, before):
        self.assertEqual(response.status_code, 403, response.content[:200])
        self.assertEqual(self.snapshot(), before)

    def test_every_status_of_a_super_check_that_is_not_rejected_refuses_the_reviewer(self):
        for check_status in ("unvalidated", "draft", "skipped", "validated", "validated_with_changes"):
            for patch_status in ("to_be_revised", "accepted", "draft"):
                self.reset_chain()
                self.chain("reviewed", check_status=check_status)
                before = self.snapshot()
                r = self.patch(self.reviewer, self.review, patch_status, [{"v": "late"}],
                               parent_annotation=self.annotation_a.id)
                self.assertRefused(r, before)

    def test_the_reproduction_to_be_revised_while_a_super_check_is_in_progress(self):
        # the review of the reviewer: ``to_be_revised`` copies the review into the annotator's annotation
        self.chain("reviewed", check_status="draft")
        before = self.snapshot()
        r = self.patch(self.reviewer, self.review, "to_be_revised", [{"v": "reviewer rewrite"}],
                       parent_annotation=self.annotation_a.id)
        self.assertRefused(r, before)
        self.annotation_a.refresh_from_db()
        self.assertEqual(self.annotation_a.result, [{"v": "annotator work"}])

    def test_autosave_is_refused_too(self):
        self.chain("reviewed", check_status="unvalidated")
        Annotation.objects.filter(pk=self.review.pk).update(annotation_status="draft")
        before = self.snapshot()
        r = self.client_for(self.reviewer).patch(
            f"/annotation/{self.review.id}/",
            {"task_id": self.task_a.id, "result": [{"v": "auto"}], "lead_time": 1, "auto_save": True}, format="json")
        self.assertRefused(r, before)

    def test_a_rejected_super_check_does_not_stop_the_re_review(self):
        self.chain("annotated", review_status="rejected", check_status="rejected")
        r = self.patch(self.reviewer, self.review, "accepted", [{"v": "again"}], parent_annotation=self.annotation_a.id)
        self.assertEqual(r.status_code, 200, r.content[:200])
        self.task_a.refresh_from_db()
        self.assertEqual(self.task_a.task_status, "reviewed")
        self.supercheck.refresh_from_db()
        self.assertEqual(self.supercheck.annotation_status, "unvalidated")  # the loop hands it back to the checker

    def test_a_review_with_no_super_check_is_free_to_change(self):
        self.chain("reviewed", check_status=None)
        r = self.patch(self.reviewer, self.review, "to_be_revised", [{"v": "no"}], parent_annotation=self.annotation_a.id)
        self.assertEqual(r.status_code, 200, r.content[:200])

    def test_an_editor_is_not_limited(self):
        self.chain("reviewed", check_status="validated")
        Task.objects.filter(pk=self.task_a.pk).update(review_user=self.manager)
        Annotation.objects.filter(pk=self.review.pk).update(completed_by=self.manager)
        r = self.patch(self.manager, self.review, "draft", [{"v": "manager"}], parent_annotation=self.annotation_a.id)
        self.assertEqual(r.status_code, 200, r.content[:200])

    def test_a_manager_of_another_workspace_who_reviews_is_limited_like_a_reviewer(self):
        self.project_a.annotation_reviewers.add(self.other_manager)
        self.project_a.annotators.add(self.other_manager)
        self.chain("reviewed", check_status="unvalidated")
        Task.objects.filter(pk=self.task_a.pk).update(review_user=self.other_manager)
        Annotation.objects.filter(pk=self.review.pk).update(completed_by=self.other_manager)
        before = self.snapshot()
        r = self.patch(self.other_manager, self.review, "to_be_revised", parent_annotation=self.annotation_a.id)
        self.assertRefused(r, before)

    def test_find_and_replace_obeys_the_same_rule(self):
        self.chain("reviewed", check_status="unvalidated")
        for a in Annotation.objects.filter(task=self.task_a):
            a.result = [{"value": {"text": ["hello world"]}}]
            a.save()
        before = {a.id: a.result for a in Annotation.objects.filter(task=self.task_a)}
        r = self.client_for(self.reviewer).post(
            f"/task/{self.project_a.id}/find_and_replace_words_in_annotation/",
            {"task_status": "reviewed", "annotation_type": "review", "find_words": "hello", "replace_words": "bye"},
            format="json")
        self.assertEqual(r.status_code, 403, r.content[:200])
        self.assertEqual({a.id: a.result for a in Annotation.objects.filter(task=self.task_a)}, before)


class SuperCheckerOnlyOnTasksThatReachedThem(FinishedChain):
    def test_a_task_that_has_not_reached_the_super_check_refuses_the_checker(self):
        for task_status in ("incomplete", "annotated", "exported", "freezed"):
            self.reset_chain()
            self.chain(task_status, check_status="unvalidated")
            before = self.snapshot()
            for patch_status in ("validated", "rejected", "draft"):
                r = self.patch(self.checker, self.supercheck, patch_status, parent_annotation=self.review.id)
                self.assertEqual(r.status_code, 403, (task_status, patch_status))
                self.assertEqual(self.snapshot(), before, (task_status, patch_status))

    def test_reviewed_and_super_checked_tasks_are_open_to_the_checker(self):
        self.chain("reviewed", check_status="unvalidated")
        for patch_status in ("draft", "validated"):
            r = self.patch(self.checker, self.supercheck, patch_status, [{"v": "ok"}], parent_annotation=self.review.id)
            self.assertEqual(r.status_code, 200, (patch_status, r.content[:200]))
        self.task_a.refresh_from_db()
        self.assertEqual(self.task_a.task_status, "super_checked")
        r = self.patch(self.checker, self.supercheck, "validated_with_changes", [{"v": "changed my mind"}],
                       parent_annotation=self.review.id)
        self.assertEqual(r.status_code, 200, r.content[:200])

    def test_the_full_legitimate_loop_still_runs(self):
        # annotator submits, reviewer sends back, annotator revises, reviewer accepts, checker rejects, reviewer
        # re-reviews, checker validates
        from projects.models import Project

        Project.objects.filter(pk=self.project_a.pk).update(project_stage=3, revision_loop_count=5)
        a = self.annotation_a
        r = self.patch(self.annotator, a, "labeled", [{"v": "first"}])
        self.assertEqual(r.status_code, 200, r.content[:200])
        self.review = Annotation.objects.create(task=self.task_a, result=[], completed_by=self.reviewer,
                                                annotation_type=2, annotation_status="unreviewed", parent_annotation=a)
        r = self.patch(self.reviewer, self.review, "to_be_revised", [{"v": "fix this"}], parent_annotation=a.id)
        self.assertEqual(r.status_code, 200, r.content[:200])
        r = self.patch(self.annotator, a, "labeled", [{"v": "fixed"}])
        self.assertEqual(r.status_code, 200, r.content[:200])
        r = self.patch(self.reviewer, self.review, "accepted", [{"v": "ok"}], parent_annotation=a.id)
        self.assertEqual(r.status_code, 200, r.content[:200])
        self.supercheck = Annotation.objects.create(
            task=self.task_a, result=[], completed_by=self.checker, annotation_type=3,
            annotation_status="unvalidated", parent_annotation=self.review)
        r = self.patch(self.checker, self.supercheck, "rejected", [{"v": "no"}], parent_annotation=self.review.id)
        self.assertEqual(r.status_code, 200, r.content[:200])
        self.task_a.refresh_from_db()
        self.assertEqual(self.task_a.task_status, "annotated")
        r = self.patch(self.reviewer, self.review, "accepted", [{"v": "again"}], parent_annotation=a.id)
        self.assertEqual(r.status_code, 200, r.content[:200])
        r = self.patch(self.checker, self.supercheck, "validated", [{"v": "yes"}], parent_annotation=self.review.id)
        self.assertEqual(r.status_code, 200, r.content[:200])
        self.task_a.refresh_from_db()
        self.assertEqual(self.task_a.task_status, "super_checked")

    def test_an_editor_who_checks_is_not_limited(self):
        self.chain("annotated", check_status="unvalidated")
        Task.objects.filter(pk=self.task_a.pk).update(super_check_user=self.manager)
        Annotation.objects.filter(pk=self.supercheck.pk).update(completed_by=self.manager)
        r = self.patch(self.manager, self.supercheck, "draft", parent_annotation=self.review.id)
        self.assertEqual(r.status_code, 200, r.content[:200])


class ReviewCreatedOnlyOnAnnotatedTasks(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.annotation_a.annotation_status = "labeled"
        self.annotation_a.save()

    def create(self, user=None, **extra):
        body = {
            "result": [{"value": {"text": ["reviewed"]}}], "task": self.task_a.id,
            "completed_by": (user or self.reviewer).id, "parent_annotation": self.annotation_a.id,
            "lead_time": 2, "annotation_status": "draft", "mode": "review", "review_status": "draft",
        }
        body.update(extra)
        return self.client_for(user or self.reviewer).post("/annotation/", body, format="json")

    def reviews(self):
        return Annotation.objects.filter(task=self.task_a).exclude(pk=self.annotation_a.pk).count()

    def test_an_annotated_task_can_be_reviewed(self):
        Task.objects.filter(pk=self.task_a.pk).update(task_status="annotated")
        r = self.create()
        self.assertEqual(r.status_code, 201, r.content[:200])
        self.assertEqual(self.reviews(), 1)

    def test_no_other_task_status_takes_a_new_review(self):
        for task_status in ("incomplete", "reviewed", "super_checked", "exported", "freezed"):
            Task.objects.filter(pk=self.task_a.pk).update(task_status=task_status)
            r = self.create()
            self.assertEqual(r.status_code, 403, task_status)
            self.assertEqual(self.reviews(), 0, task_status)
            self.assertEqual(Task.objects.get(pk=self.task_a.pk).task_status, task_status)

    def test_a_review_of_an_accepted_status_on_a_finished_task_changes_nothing(self):
        Task.objects.filter(pk=self.task_a.pk).update(task_status="super_checked")
        r = self.create(review_status="accepted", annotation_status="accepted")
        self.assertEqual(r.status_code, 403)
        self.task_a.refresh_from_db()
        self.assertEqual(self.task_a.task_status, "super_checked")

    def test_the_other_checks_of_the_route_still_apply(self):
        Task.objects.filter(pk=self.task_a.pk).update(task_status="annotated")
        self.assertEqual(self.create(self.outsider_reviewer).status_code, 404)  # not in the project
        self.assertEqual(self.create(self.checker).status_code, 403)  # not the assigned reviewer
        self.assertEqual(self.create(completed_by=self.checker.id).status_code, 403)  # somebody else's name


class NotificationOnlyAfterTheAuthorCheck(FinishedChain):
    def to_be_revised_review(self):
        self.chain("incomplete", review_status="to_be_revised", check_status=None)
        Annotation.objects.filter(pk=self.annotation_a.pk).update(annotation_status="to_be_revised")

    def patch_autosave(self, user):
        return self.client_for(user).patch(
            f"/annotation/{self.review.id}/",
            {"task_id": self.task_a.id, "lead_time": 1, "result": [], "auto_save": True}, format="json")

    def test_somebody_else_patching_the_review_sends_nothing(self):
        self.to_be_revised_review()
        before = Notification.objects.count()
        for user in (self.checker, self.annotator, self.manager):
            r = self.patch_autosave(user)
            self.assertIn(r.status_code, (403, 404), user.email)
        self.assertEqual(Notification.objects.count(), before)

    def test_the_author_still_triggers_it(self):
        self.to_be_revised_review()
        before = Notification.objects.count()
        r = self.patch_autosave(self.reviewer)
        self.assertEqual(r.status_code, 200, r.content[:200])
        self.assertGreater(Notification.objects.count(), before)

    def test_a_refused_rewrite_of_finished_work_sends_nothing(self):
        self.chain("super_checked", review_status="to_be_revised", check_status=None)
        before = Notification.objects.count()
        r = self.patch(self.reviewer, self.review, "draft", parent_annotation=self.annotation_a.id)
        self.assertEqual(r.status_code, 403)
        self.assertEqual(Notification.objects.count(), before)

    def test_an_author_of_a_super_check_sends_nothing_either_way(self):
        # the super check branch compared the annotation TYPE with a status string (never true): no notification
        self.chain("reviewed", check_status="rejected")
        before = Notification.objects.count()
        r = self.client_for(self.checker).patch(
            f"/annotation/{self.supercheck.id}/",
            {"task_id": self.task_a.id, "lead_time": 1, "result": [], "auto_save": True}, format="json")
        self.assertEqual(r.status_code, 200, r.content[:200])
        self.assertEqual(Notification.objects.count(), before)
