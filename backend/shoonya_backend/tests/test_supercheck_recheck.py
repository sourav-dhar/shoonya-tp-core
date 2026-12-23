"""A super checker rejects, the reviewer corrects and accepts again: the super check starts from the correction.

The reviewer's second accept gives the super checker's row back (``rejected`` -> ``unvalidated``). The row must not
keep the answers that were rejected: both super check screens show an ``unvalidated`` row's own result when it has
one, and the reviewer's otherwise (``SuperCheckerLSF`` and ``SuperCheckerAudioTranscriptionLandingPage``,
``filterAnnotations``), so "Validated No Changes" would make the rejected answers final again.
"""

from projects.models import SUPERCHECK_STAGE
from tasks.models import (
    REVIEWER_ANNOTATION,
    SUPER_CHECKER_ANNOTATION,
    Annotation,
    Task,
)

from .test_pipeline_result_checks import KEEP, ResultCheckCase, item


def quality(level):
    return item("quality", "choices", {"choices": [str(level)]})


def answers(level):
    return KEEP + [quality(level)]


#: what the super checker's screen loads for an ``unvalidated`` row: the row's own answers, else the reviewer's
def on_screen(check, review):
    return check.result if len(check.result) > 0 else review.result


class RecheckTests(ResultCheckCase):
    def rows(self, task):
        return (
            Annotation.objects.get(task=task, annotation_type=REVIEWER_ANNOTATION),
            Annotation.objects.get(task=task, annotation_type=SUPER_CHECKER_ANNOTATION),
        )

    def rejected_then_corrected(self):
        """A task the super checker has rejected (as 2) and the reviewer has corrected to 1 and accepted."""
        row = self.check_row(result=[])
        task = row.task
        review = row.parent_annotation
        Annotation.objects.filter(pk=review.pk).update(
            result=answers(4), review_notes="reviewer's note"
        )
        self.assert_saved(
            self.patch(row, answers(2), "rejected", supercheck_notes="why rejected")
        )
        review, row = self.rows(task)
        self.assertEqual(review.annotation_status, "rejected")
        self.assertEqual(review.result, answers(2))
        self.assert_saved(self.patch(review, answers(1), "accepted_with_major_changes"))
        return task

    def test_the_super_check_row_is_given_back_without_the_rejected_answers(self):
        task = self.rejected_then_corrected()
        review, check = self.rows(task)
        self.assertEqual(check.annotation_status, "unvalidated")
        self.assertEqual(check.result, [])
        self.assertEqual(review.result, answers(1))
        self.assertEqual(on_screen(check, review), answers(1))

    def test_notes_and_lead_time_are_kept(self):
        task = self.rejected_then_corrected()
        review, check = self.rows(task)
        self.assertEqual(check.supercheck_notes, "why rejected")
        self.assertEqual(check.lead_time, 2)
        self.assertEqual(check.parent_annotation_id, review.pk)
        self.assertEqual(review.supercheck_notes, "why rejected")
        self.assertEqual(review.review_notes, "reviewer's note")
        self.assertEqual(review.parent_annotation.result, KEEP)

    def test_the_super_checker_is_served_an_empty_row_and_the_correction(self):
        task = self.rejected_then_corrected()
        response = self.client_for(self.checker).get("/task/%d/annotations/" % task.pk)
        self.assertEqual(response.status_code, 200, response.content[:300])
        by_type = {row["annotation_type"]: row for row in response.json()}
        self.assertEqual(by_type[SUPER_CHECKER_ANNOTATION]["result"], [])
        self.assertEqual(by_type[REVIEWER_ANNOTATION]["result"], answers(1))

    def test_validated_no_changes_makes_the_correction_final(self):
        task = self.rejected_then_corrected()
        review, check = self.rows(task)
        saved = self.assert_saved(
            self.patch(check, on_screen(check, review), "validated")
        )
        task = Task.objects.get(pk=task.pk)
        self.assertEqual(task.task_status, "super_checked")
        self.assertEqual(task.correct_annotation_id, saved.pk)
        self.assertEqual(saved.result, answers(1))
        response = self.client_for(self.owner).get(
            "/projects/%d/download/" % self.project.pk
        )
        self.assertEqual(response.status_code, 200)
        body = b"".join(response.streaming_content).decode("utf-8")
        self.assertIn('"quality":1', body)
        self.assertNotIn('"quality":2', body)

    def test_a_second_rejection_starts_again_from_the_next_correction(self):
        self.project.revision_loop_count = 3
        self.project.save(update_fields=["revision_loop_count"])
        task = self.rejected_then_corrected()
        review, check = self.rows(task)
        self.assert_saved(self.patch(check, answers(3), "rejected"))
        review, check = self.rows(task)
        self.assert_saved(self.patch(review, answers(5), "accepted"))
        review, check = self.rows(task)
        self.assertEqual(check.result, [])
        self.assertEqual(on_screen(check, review), answers(5))


class FixedTypeRecheckTests(ResultCheckCase):
    """The reset is the same code for every project type."""

    def test_a_fixed_type_is_given_back_without_the_rejected_answers_too(self):
        project = self.project_a
        project.project_type = "TranslationEditing"
        project.project_stage = SUPERCHECK_STAGE
        project.save(update_fields=["project_type", "project_stage"])
        task = self.task_a
        task.annotation_users.add(self.annotator)
        task.review_user = self.reviewer
        task.super_check_user = self.checker
        task.task_status = "annotated"
        task.save()
        Annotation.objects.filter(task=task).delete()
        first = [{"value": {"text": ["annotator"]}}]
        rejected = [{"value": {"text": ["rejected"]}}]
        corrected = [{"value": {"text": ["corrected"]}}]
        annotation = Annotation.objects.create(
            task=task,
            completed_by=self.annotator,
            annotation_status="labeled",
            result=first,
        )
        review = Annotation.objects.create(
            task=task,
            completed_by=self.reviewer,
            parent_annotation=annotation,
            annotation_type=REVIEWER_ANNOTATION,
            annotation_status="rejected",
            result=rejected,
        )
        check = Annotation.objects.create(
            task=task,
            completed_by=self.checker,
            parent_annotation=review,
            annotation_type=SUPER_CHECKER_ANNOTATION,
            annotation_status="rejected",
            result=rejected,
            supercheck_notes="why rejected",
        )
        self.assert_saved(self.patch(review, corrected, "accepted"))
        check.refresh_from_db()
        self.assertEqual(check.annotation_status, "unvalidated")
        self.assertEqual(check.result, [])
        self.assertEqual(check.supercheck_notes, "why rejected")
        review.refresh_from_db()
        self.assertEqual(review.result, corrected)
