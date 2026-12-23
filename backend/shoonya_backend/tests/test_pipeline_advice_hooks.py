"""P8-3: the advice reaches the answer of the request that hands work in, and never changes what is saved."""

from unittest import mock

from projects.models import ANNOTATION_STAGE, SUPERCHECK_STAGE, Project
from tasks.models import (
    ANNOTATOR_ANNOTATION,
    REVIEWER_ANNOTATION,
    SUPER_CHECKER_ANNOTATION,
    Annotation,
    Task,
)

from .test_pipeline_custom_project import CustomProjectCase

SOURCE = "শিশুরা নদীর পাশের স্কুলে হেঁটে গিয়েছিল।"
GOOD = "পুয়াইনতে গাঙর কান্দার ইস্কুলো আটিয়া গেছলা।"

SCHEMA = {
    "format": 1,
    "title": "Writing",
    "fields": [
        {"name": "source", "title": "Source", "type": "text", "primary": True},
    ],
    "questions": [
        {
            "name": "written",
            "title": "Write it",
            "type": "text",
            "required": True,
            "publishable": True,
        }
    ],
}


def written(text):
    return [
        {
            "from_name": "q_written",
            "to_name": "f_source",
            "type": "textarea",
            "value": {"text": [text]},
        }
    ]


COPIED = written(SOURCE)
COPIED_ADVICE = [
    {
        "question": "written",
        "code": "same_as_source",
        "message": "Write it: this is the same as “Source”.",
    }
]


class AdviceCase(CustomProjectCase):
    def setUp(self):
        super().setUp()
        for record in self.records:
            record.fields_json = {"source": SOURCE}
            record.save()
        self.project = self.made(self.create(self.manager, self.body(schema=SCHEMA)))
        self.project.project_stage = SUPERCHECK_STAGE
        self.project.is_published = True
        self.project.save(update_fields=["project_stage", "is_published"])
        self.project.annotators.add(self.annotator)
        self.project.annotation_reviewers.add(self.reviewer)
        self.project.review_supercheckers.add(self.checker)
        self.task = Task.objects.filter(project_id=self.project).order_by("pk").first()
        self.task.annotation_users.add(self.annotator)

    def post(self, result, status="labeled", user=None, **extra):
        user = user or self.annotator
        body = {
            "task": self.task.pk,
            "completed_by": user.pk,
            "annotation_status": status,
            "result": result,
            "lead_time": 1,
        }
        body.update(extra)
        return self.client_for(user).post("/annotation/", body, format="json")

    def patch(self, row, status, result=None, **extra):
        body = {"task_id": row.task_id, "lead_time": 2}
        if status is None:
            body["auto_save"] = True
        else:
            body["annotation_status"] = status
        if result is not None:
            body["result"] = result
        if row.parent_annotation_id:
            body["parent_annotation"] = row.parent_annotation_id
        body.update(extra)
        return self.client_for(row.completed_by).patch(
            "/annotation/%d/" % row.pk, body, format="json"
        )

    def row(self, status="unlabeled", result=()):
        return Annotation.objects.create(
            task=self.task,
            completed_by=self.annotator,
            annotation_status=status,
            annotation_type=ANNOTATOR_ANNOTATION,
            result=list(result),
        )

    def review_row(self, status="unreviewed", result=COPIED):
        parent = self.row("labeled", result)
        self.task.review_user = self.reviewer
        self.task.task_status = "annotated"
        self.task.save()
        return Annotation.objects.create(
            task=self.task,
            completed_by=self.reviewer,
            parent_annotation=parent,
            annotation_type=REVIEWER_ANNOTATION,
            annotation_status=status,
            result=list(result),
        )

    def check_row(self):
        review = self.review_row("accepted")
        self.task.super_check_user = self.checker
        self.task.task_status = "reviewed"
        self.task.save()
        return Annotation.objects.create(
            task=self.task,
            completed_by=self.checker,
            parent_annotation=review,
            annotation_type=SUPER_CHECKER_ANNOTATION,
            annotation_status="unvalidated",
            result=COPIED,
        )

    def advice(self, response):
        self.assertIn(response.status_code, (200, 201), response.content[:400])
        return response.json().get("advice")


class AdviceOnHandingInTests(AdviceCase):
    def test_a_first_save_that_hands_in(self):
        response = self.post(COPIED)
        self.assertEqual(self.advice(response), COPIED_ADVICE)
        # advice, not a refusal: the answer is stored and handed in as sent
        row = Annotation.objects.get(pk=response.json()["id"])
        self.assertEqual(row.annotation_status, "labeled")
        self.assertEqual(row.result[0]["value"], {"text": [SOURCE]})

    def test_an_update_by_the_annotator(self):
        row = self.row()
        response = self.patch(row, "labeled", COPIED)
        self.assertEqual(self.advice(response), COPIED_ADVICE)
        self.assertEqual(response.json()["message"], "Task Successfully Submitted")

    def test_handing_in_the_stored_answer_without_sending_it_again(self):
        row = self.row("draft", COPIED)
        self.assertEqual(self.advice(self.patch(row, "labeled")), COPIED_ADVICE)

    def test_a_review(self):
        self.project.project_stage = ANNOTATION_STAGE + 1
        self.project.save(update_fields=["project_stage"])
        row = self.review_row()
        self.assertEqual(
            self.advice(self.patch(row, "accepted", COPIED)), COPIED_ADVICE
        )

    def test_a_review_made_by_hand(self):
        parent = self.row("labeled", COPIED)
        self.task.review_user = self.reviewer
        self.task.task_status = "annotated"
        self.task.save()
        response = self.post(
            COPIED,
            "accepted",
            user=self.reviewer,
            mode="review",
            review_status="accepted",
            parent_annotation=parent.pk,
        )
        self.assertEqual(self.advice(response), COPIED_ADVICE)

    def test_a_super_check(self):
        row = self.check_row()
        self.assertEqual(
            self.advice(self.patch(row, "validated", COPIED)), COPIED_ADVICE
        )

    def test_nothing_to_say_leaves_the_response_as_it_was(self):
        response = self.patch(self.row(), "labeled", written(GOOD))
        self.assertIsNone(self.advice(response))
        self.assertNotIn("advice", response.json())

    def test_the_language_of_the_project(self):
        self.project.tgt_language = "Kokborok"
        self.project.save(update_fields=["tgt_language"])
        advice = self.advice(self.patch(self.row(), "labeled", written(GOOD)))
        self.assertEqual([entry["code"] for entry in advice], ["wrong_script"])


class NoAdviceTests(AdviceCase):
    def test_auto_save_draft_and_skip(self):
        row = self.row()
        for status in (None, "draft"):
            self.assertIsNone(self.advice(self.patch(row, status, COPIED)), status)
        self.assertIsNone(self.advice(self.patch(row, "skipped")))

    def test_a_first_save_as_a_draft(self):
        self.assertIsNone(self.advice(self.post(COPIED, "draft")))

    def test_sending_work_back(self):
        self.project.project_stage = ANNOTATION_STAGE + 1
        self.project.save(update_fields=["project_stage"])
        row = self.review_row()
        self.assertIsNone(self.advice(self.patch(row, "to_be_revised", COPIED)))

    def test_fixed_types_are_not_looked_at(self):
        Project.objects.filter(pk=self.project.pk).update(
            project_type="MonolingualTranslation"
        )
        with mock.patch("tasks.result_checks.advise") as advise:
            self.assertIsNone(self.advice(self.patch(self.row(), "labeled", COPIED)))
        advise.assert_not_called()

    def test_a_refused_answer_has_no_advice(self):
        response = self.patch(self.row(), "labeled", written(""))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(list(response.json()), ["message"])


class NeverBlocksTests(AdviceCase):
    def test_a_failure_in_the_advice_does_not_fail_the_save(self):
        row = self.row()
        with mock.patch(
            "tasks.result_checks.advise", side_effect=RuntimeError("secret text")
        ), self.assertLogs("tasks.result_checks", "ERROR") as logs:
            response = self.patch(row, "labeled", COPIED)
        self.assertIsNone(self.advice(response))
        row.refresh_from_db()
        self.assertEqual(row.annotation_status, "labeled")
        self.assertNotIn(SOURCE, "\n".join(logs.output))

    def test_advice_does_not_depend_on_the_one_who_reads_it(self):
        """The same save, with and without advice, leaves the same rows."""
        row = self.row()
        with mock.patch("tasks.result_checks.advise", return_value=[]):
            self.patch(row, "labeled", COPIED)
        plain = Annotation.objects.filter(pk=row.pk).values(
            "result", "annotation_status"
        )
        plain = list(plain)
        self.patch(row, "labeled", COPIED)
        self.assertEqual(
            list(
                Annotation.objects.filter(pk=row.pk).values(
                    "result", "annotation_status"
                )
            ),
            plain,
        )
