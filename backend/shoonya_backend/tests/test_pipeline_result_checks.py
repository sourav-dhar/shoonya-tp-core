"""P3-1b: every write of ``Annotation.result`` of a custom project is checked against its form (design spec B.7).

The write paths, each probed here:

  * ``POST /annotation/``                       an annotator's first save
  * ``POST /annotation/`` with ``mode=review``  a review made by hand
  * ``PATCH /annotation/<id>/``                 annotator, reviewer and super checker; auto-save and every status
  * the copy a reviewer's ``to_be_revised`` and a super checker's ``rejected`` make onto the row below
  * ``POST /task/<project id>/find_and_replace_words_in_annotation/``   refused for custom projects
  * the Django admin

The other writers give a custom project no client input: a pull creates an empty result (checked by the flow test).
A refused request stores nothing: every annotation and task row is compared before and after. Fixed project types
behave as before.
"""

import copy
import json
from unittest import mock

from django.test import override_settings
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser

from projects.annotation_schema.spec import canonical_dict, parse_schema
from projects.annotation_schema.generator import generate_label_config
from projects.models import (
    ANNOTATION_STAGE,
    SUPERCHECK_STAGE,
    Project,
    ProjectSchemaVersion,
)
from tasks.models import (
    ANNOTATOR_ANNOTATION,
    REVIEWER_ANNOTATION,
    SUPER_CHECKER_ANNOTATION,
    Annotation,
    Task,
)
from tasks.views import AnnotationViewSet

from .test_pipeline_custom_project import CustomProjectCase

#: the emoji and the second line are there for the span offsets (code points)
TEXT = "😀 first line\nsecond word here"
#: "word" counted in code points
WORD = (TEXT.index("word"), TEXT.index("word") + 4)

SCHEMA = {
    "format": 1,
    "title": "Result checks",
    "fields": [
        {"name": "text", "title": "Document", "type": "long_text", "primary": True}
    ],
    "questions": [
        {
            "name": "decision",
            "title": "Keep this document?",
            "type": "single_choice",
            "required": True,
            "options": [
                {"code": "keep", "label": "Keep"},
                {"code": "drop", "label": "Drop"},
            ],
        },
        {
            "name": "reasons",
            "title": "Why drop it?",
            "type": "multi_choice",
            "required": True,
            "min_selected": 2,
            "max_selected": 2,
            "visible_when": {"question": "decision", "any_of": ["drop"]},
            "options": [
                {"code": "spam", "label": "Spam"},
                {"code": "garbled", "label": "Garbled"},
                {"code": "other", "label": "Other"},
            ],
        },
        {"name": "quality", "title": "Quality", "type": "rating", "min": 1, "max": 5},
        {"name": "count", "title": "Errors", "type": "number", "min": 0, "max": 100},
        {"name": "note", "title": "Comment", "type": "text", "max_chars": 20},
        {
            "name": "marks",
            "title": "Names in the text",
            "type": "span_labels",
            "labels": [{"code": "person", "label": "Person"}],
        },
    ],
}


def item(question, kind, value, ident=None):
    return {
        "id": ident or "id_" + question,
        "from_name": "q_" + question,
        "to_name": "f_text",
        "type": kind,
        "value": value,
        "origin": "manual",
    }


def choice(question, *codes):
    return item(question, "choices", {"choices": list(codes)})


def mark(text, start=WORD[0], end=WORD[1]):
    return item(
        "marks",
        "labels",
        {"start": start, "end": end, "text": text, "labels": ["person"]},
    )


KEEP = [choice("decision", "keep")]
UNKNOWN = [choice("decision", "maybe")]
UNKNOWN_MESSAGE = "Keep this document?: The answer is not one of the options."
HIDDEN = [choice("decision", "keep"), choice("reasons", "spam", "garbled")]


class ResultCheckCase(CustomProjectCase):
    def setUp(self):
        super().setUp()
        for record in self.records:
            record.fields_json = {"text": TEXT}
            record.save()
        self.project = self.made(
            self.create(self.manager, self.body(schema=copy.deepcopy(SCHEMA)))
        )
        self.project.project_stage = SUPERCHECK_STAGE
        self.project.is_published = True
        self.project.save(update_fields=["project_stage", "is_published"])
        self.project.annotators.add(self.annotator)
        self.project.annotation_reviewers.add(self.reviewer)
        self.project.review_supercheckers.add(self.checker)
        self.tasks = list(Task.objects.filter(project_id=self.project).order_by("pk"))

    # ---- rows, as the pulls make them ----

    def assigned(self, task, user=None):
        task.annotation_users.add(user or self.annotator)
        return task

    def annotator_row(self, task=None, status="unlabeled", result=()):
        task = self.assigned(task or self.tasks[0])
        return Annotation.objects.create(
            task=task,
            completed_by=self.annotator,
            annotation_status=status,
            result=list(result),
        )

    def review_row(self, status="unreviewed", result=()):
        parent = self.annotator_row(status="labeled", result=KEEP)
        task = parent.task
        task.review_user = self.reviewer
        task.task_status = "annotated"
        task.save()
        return Annotation.objects.create(
            task=task,
            completed_by=self.reviewer,
            parent_annotation=parent,
            annotation_type=REVIEWER_ANNOTATION,
            annotation_status=status,
            result=list(result),
        )

    def check_row(self, status="unvalidated", result=()):
        review = self.review_row(status="accepted", result=KEEP)
        task = review.task
        task.super_check_user = self.checker
        task.task_status = "reviewed"
        task.save()
        return Annotation.objects.create(
            task=task,
            completed_by=self.checker,
            parent_annotation=review,
            annotation_type=SUPER_CHECKER_ANNOTATION,
            annotation_status=status,
            result=list(result),
        )

    # ---- requests ----

    def post(self, result, status="labeled", task=None, user=None, **extra):
        user = user or self.annotator
        body = {
            "task": (task or self.tasks[0]).pk,
            "completed_by": user.pk,
            "annotation_status": status,
            "lead_time": 1,
        }
        if result is not None:
            body["result"] = result
        body.update(extra)
        return self.client_for(user).post("/annotation/", body, format="json")

    def patch(self, row, result, status=None, query="", **extra):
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
            "/annotation/%d/%s" % (row.pk, query), body, format="json"
        )

    def state(self):
        return (
            list(Annotation.objects.order_by("pk").values()),
            list(Task.objects.order_by("pk").values()),
        )

    def assert_refused(self, send, message=None, label=""):
        before = self.state()
        response = send()
        self.assertEqual(response.status_code, 400, (label, response.content[:300]))
        self.assertEqual(list(response.json()), ["message"], label)
        if message is not None:
            self.assertEqual(response.json()["message"], message, label)
        self.assertEqual(self.state(), before, "%s stored something" % label)
        return response.json()["message"]

    def assert_saved(self, response, label=""):
        self.assertIn(response.status_code, (200, 201), (label, response.content[:300]))
        return Annotation.objects.get(pk=response.json()["id"])


class UnknownCodeTests(ResultCheckCase):
    """``every write path refuses an unknown code and stores nothing``, and takes a good result (so the refusal is
    the check's and not a permission's)."""

    def probe(self, send, label):
        self.assert_refused(lambda: send(UNKNOWN), UNKNOWN_MESSAGE, label)
        row = self.assert_saved(send(KEEP), label)
        self.assertEqual(row.result, KEEP, label)

    def test_first_save(self):
        for number, status in enumerate(("labeled", "draft", "skipped")):
            task = self.assigned(self.tasks[number])
            self.probe(
                lambda result: self.post(result, status, task=task),
                "POST " + status,
            )

    def test_review_create(self):
        parent = self.annotator_row(status="labeled", result=KEEP)
        task = parent.task
        task.review_user = self.reviewer
        task.task_status = "annotated"
        task.save()

        def send(result):
            return self.post(
                result,
                "accepted",
                user=self.reviewer,
                mode="review",
                review_status="accepted",
                parent_annotation=parent.pk,
            )

        self.probe(send, "POST review")

    def test_annotator_patch(self):
        row = self.annotator_row()
        for status in (None, "draft", "skipped", "unlabeled", "labeled"):
            self.probe(
                lambda result: self.patch(row, result, status),
                "PATCH annotator %s" % status,
            )

    def test_reviewer_patch(self):
        row = self.review_row()
        for status in (
            None,
            "draft",
            "skipped",
            "unreviewed",
            "to_be_revised",
            "accepted",
            "accepted_with_minor_changes",
            "accepted_with_major_changes",
        ):
            # each status from a fresh review of an open task
            Annotation.objects.filter(pk=row.pk).update(annotation_status="unreviewed")
            Task.objects.filter(pk=row.task_id).update(task_status="annotated")
            Annotation.objects.filter(pk=row.parent_annotation_id).update(
                annotation_status="labeled"
            )
            self.probe(
                lambda result: self.patch(row, result, status),
                "PATCH reviewer %s" % status,
            )

    def test_super_checker_patch(self):
        row = self.check_row()
        for status in (
            None,
            "draft",
            "skipped",
            "unvalidated",
            "rejected",
            "validated",
            "validated_with_changes",
        ):
            Annotation.objects.filter(pk=row.pk).update(annotation_status="unvalidated")
            Task.objects.filter(pk=row.task_id).update(task_status="reviewed")
            Annotation.objects.filter(pk=row.parent_annotation_id).update(
                annotation_status="accepted"
            )
            self.probe(
                lambda result: self.patch(row, result, status),
                "PATCH super checker %s" % status,
            )

    def test_a_sent_back_row_holds_only_checked_answers(self):
        row = self.review_row()
        self.assert_saved(self.patch(row, HIDDEN, "to_be_revised"))
        parent = Annotation.objects.get(pk=row.parent_annotation_id)
        self.assertEqual(parent.result, KEEP)
        self.assertEqual(parent.annotation_status, "to_be_revised")

    def test_sending_back_without_a_result_checks_the_one_that_would_be_copied(self):
        for make, status in (
            (self.review_row, "to_be_revised"),
            (self.check_row, "rejected"),
        ):
            row = make(result=UNKNOWN)
            self.assert_refused(
                lambda: self.patch(row, None, status), UNKNOWN_MESSAGE, status
            )
            self.tasks.pop(0)

    def test_a_person_who_may_not_write_is_told_so_and_not_about_the_answers(self):
        row = self.annotator_row()
        other = self.client_for(self.reviewer)
        response = other.patch(
            "/annotation/%d/" % row.pk,
            {"task_id": row.task_id, "result": UNKNOWN, "annotation_status": "draft"},
            format="json",
        )
        self.assertEqual(response.status_code, 403, response.content[:300])
        response = self.post(UNKNOWN, task=self.tasks[1])
        self.assertEqual(response.status_code, 403, response.content[:300])


class RuleTests(ResultCheckCase):
    def test_structural_refusals(self):
        row = self.annotator_row()
        wrong_target = dict(KEEP[0], to_name="f_other")
        wrong_type = dict(KEEP[0], type="textarea", value={"text": ["keep"]})
        for label, result in (
            ("unknown question", [choice("nothing", "keep")]),
            ("wrong target", [wrong_target]),
            ("wrong type", [wrong_type]),
            ("501 items", KEEP * 501),
            ("not a list", {"q_decision": "keep"}),
            ("long text", [item("note", "textarea", {"text": ["x" * 21]})]),
            ("rating", [choice("quality", "6")]),
            ("number", [item("count", "number", {"number": 101})]),
            ("span", [mark("word", 5, 500)]),
        ):
            self.assert_refused(lambda: self.patch(row, result, "draft"), label=label)
        self.assert_refused(
            lambda: self.client_for(self.annotator).patch(
                "/annotation/%d/" % row.pk,
                {"task_id": row.task_id, "result": None, "auto_save": True},
                format="json",
            ),
            "The answer must be a list.",
            "null",
        )

    def test_the_message_names_the_question_title_and_repeats_nothing_sent(self):
        row = self.annotator_row()
        message = self.assert_refused(
            lambda: self.patch(row, [choice("decision", "<script>x</script>")], "draft")
        )
        self.assertEqual(message, UNKNOWN_MESSAGE)

    def test_a_deprecated_code_is_still_accepted(self):
        data = canonical_dict(parse_schema(copy.deepcopy(SCHEMA)))
        data["questions"][0]["options"][0]["deprecated"] = True
        parsed = parse_schema(data, server_managed=True)
        ProjectSchemaVersion.from_schema(
            self.project,
            2,
            parsed,
            generate_label_config(parsed),
            created_by=self.manager,
        ).save()
        row = self.annotator_row()
        saved = self.assert_saved(self.patch(row, KEEP, "labeled"))
        self.assertEqual(saved.result, KEEP)

    def test_hidden_answers_are_removed_before_storing(self):
        task = self.assigned(self.tasks[1])
        row = self.assert_saved(self.post(HIDDEN, task=task))
        self.assertEqual(row.result, KEEP)
        row = self.annotator_row()
        for status in (None, "draft", "labeled"):
            saved = self.assert_saved(self.patch(row, HIDDEN, status))
            self.assertEqual(saved.result, KEEP, status)

    def test_required_and_min_max_only_on_submission(self):
        row = self.annotator_row()
        drop = [choice("decision", "drop")]
        one = drop + [choice("reasons", "spam")]
        three = drop + [choice("reasons", "spam", "garbled", "other")]
        for result in ([], drop, one, three):
            for status in (None, "draft", "skipped", "unlabeled"):
                self.assert_saved(self.patch(row, result, status), (status, result))
        Annotation.objects.filter(pk=row.pk).update(annotation_status="unlabeled")
        for result, message in (
            ([], "Keep this document?: Please answer this question."),
            (drop, "Why drop it?: Please answer this question."),
            (one, "Why drop it?: Choose at least 2."),
            (three, "Why drop it?: Choose at most 2."),
        ):
            self.assert_refused(
                lambda: self.patch(row, result, "labeled"), message, message
            )
        task = self.assigned(self.tasks[1])
        self.assert_refused(
            lambda: self.post([], task=task),
            "Keep this document?: Please answer this question.",
        )
        self.assert_saved(self.post([], "draft", task=task))

    def test_a_first_save_cannot_call_itself_an_auto_save(self):
        task = self.assigned(self.tasks[0])
        self.assert_refused(lambda: self.post([], task=task, auto_save=True))

    def test_a_review_and_a_super_check_must_be_complete_to_pass(self):
        required = "Keep this document?: Please answer this question."
        review = self.review_row()
        for status in (
            "accepted",
            "accepted_with_minor_changes",
            "accepted_with_major_changes",
        ):
            self.assert_refused(
                lambda: self.patch(review, [], status), required, status
            )
        # sending back is not a submission
        self.assert_saved(self.patch(review, [], "to_be_revised"))
        self.tasks.pop(0)
        check = self.check_row()
        for status in ("validated", "validated_with_changes"):
            self.assert_refused(lambda: self.patch(check, [], status), required, status)
        self.assert_saved(self.patch(check, [], "rejected"))

    def test_review_create_is_judged_by_its_review_status_too(self):
        parent = self.annotator_row(status="labeled", result=KEEP)
        task = parent.task
        task.review_user = self.reviewer
        task.task_status = "annotated"
        task.save()
        self.assert_refused(
            lambda: self.post(
                [],
                "draft",
                user=self.reviewer,
                mode="review",
                review_status="accepted",
                parent_annotation=parent.pk,
            ),
            "Keep this document?: Please answer this question.",
        )

    def test_submitting_without_a_result_checks_the_stored_one(self):
        row = self.annotator_row(status="draft")
        self.assert_refused(
            lambda: self.patch(row, None, "labeled"),
            "Keep this document?: Please answer this question.",
        )
        Annotation.objects.filter(pk=row.pk).update(result=HIDDEN)
        saved = self.assert_saved(self.patch(row, None, "labeled"))
        self.assertEqual(saved.result, KEEP)
        # skipping sends no result, whatever the row holds
        Annotation.objects.filter(pk=row.pk).update(result=UNKNOWN)
        saved = self.assert_saved(self.patch(row, None, "skipped"))
        self.assertEqual(saved.result, UNKNOWN)

    def test_converted_and_non_json_requests_are_refused(self):
        row = self.annotator_row()
        for status in (None, "draft"):
            self.assert_refused(
                lambda: self.patch(row, KEEP, status, query="?cl_format=true"),
                label=status,
            )
        task = self.assigned(self.tasks[1])
        parsers = [JSONParser, FormParser, MultiPartParser]
        as_json = "Send the answers as JSON."
        first = {
            "task": task.pk,
            "completed_by": self.annotator.pk,
            "annotation_status": "draft",
            "result": "[]",
        }
        # the second update hands in the stored result: there is nothing to clean in a body that cannot be changed
        updates = (
            {"task_id": row.task_id, "result": "[]", "auto_save": "1"},
            {"task_id": row.task_id, "annotation_status": "labeled", "lead_time": 1},
        )
        with mock.patch.object(AnnotationViewSet, "parser_classes", parsers):
            client = self.client_for(self.annotator)
            self.assert_refused(
                lambda: client.post("/annotation/", first, format="multipart"),
                as_json,
                "multipart POST",
            )
            for body in updates:
                self.assert_refused(
                    lambda: client.patch(
                        "/annotation/%d/" % row.pk, body, format="multipart"
                    ),
                    as_json,
                    "multipart PATCH",
                )

    def test_a_custom_project_without_questions_stores_nothing(self):
        row = self.annotator_row()
        with mock.patch("tasks.result_checks.active_schema", return_value=None):
            self.assert_refused(lambda: self.patch(row, KEEP, "draft"))


class OlderScreenRowTests(ResultCheckCase):
    """The screens before P3-2 stored ``value.text`` of a mark as a list holding its first character (``["w"]``), or
    holding the whole text (``["word"]``). Such a row must still be saveable."""

    def test_a_row_of_the_older_screen_is_saved_again_and_repaired(self):
        row = self.annotator_row()
        for kept in (["w"], ["word"]):
            for status in (None, "draft", "labeled"):
                Annotation.objects.filter(pk=row.pk).update(
                    annotation_status="unlabeled", result=KEEP + [mark(kept)]
                )
                Task.objects.filter(pk=row.task_id).update(task_status="incomplete")
                row.refresh_from_db()
                saved = self.assert_saved(
                    self.patch(row, row.result, status), (kept, status)
                )
                self.assertEqual(saved.result[1]["value"]["text"], "word")

    def test_a_reviewer_accepts_a_row_with_an_old_mark(self):
        row = self.review_row(result=KEEP + [mark(["w"])])
        saved = self.assert_saved(self.patch(row, row.result, "accepted"))
        self.assertEqual(saved.result[1]["value"]["text"], "word")

    def test_an_old_mark_at_the_wrong_place_is_refused_and_can_be_removed(self):
        row = self.annotator_row(result=KEEP + [mark(["w"], 2, 7)])
        self.assert_refused(
            lambda: self.patch(row, row.result, "draft"),
            "Names in the text: A mark does not match the text. "
            "Remove it and mark the words again.",
        )
        self.assert_saved(self.patch(row, KEEP, "labeled"))
        self.assertEqual(Annotation.objects.get(pk=row.pk).result, KEEP)


class PulledTaskTests(ResultCheckCase):
    """The rows as the pull routes make them: empty, then saved and handed in stage by stage."""

    def pull(self, user, route):
        response = self.client_for(user).post(
            "/projects/%d/%s/" % (self.project.pk, route),
            {"num_tasks": 1},
            format="json",
        )
        self.assertEqual(response.status_code, 200, (route, response.content[:300]))

    def row(self, kind):
        row = Annotation.objects.get(
            task__project_id=self.project, annotation_type=kind
        )
        return row

    def test_a_task_goes_through_all_three_stages(self):
        answers = KEEP + [mark("word")]
        for user, route, kind, status, done in (
            (
                self.annotator,
                "assign_new_tasks",
                ANNOTATOR_ANNOTATION,
                "labeled",
                "annotated",
            ),
            (
                self.reviewer,
                "assign_new_review_tasks",
                REVIEWER_ANNOTATION,
                "accepted",
                "reviewed",
            ),
            (
                self.checker,
                "assign_new_supercheck_tasks",
                SUPER_CHECKER_ANNOTATION,
                "validated",
                "super_checked",
            ),
        ):
            self.pull(user, route)
            row = self.row(kind)
            self.assertEqual(row.result, [])
            self.assert_refused(
                lambda: self.patch(row, UNKNOWN, status), UNKNOWN_MESSAGE, route
            )
            self.assert_saved(self.patch(row, answers, None), route)
            saved = self.assert_saved(self.patch(row, answers, status), route)
            self.assertEqual(saved.result, answers, route)
            self.assertEqual(Task.objects.get(pk=row.task_id).task_status, done)


class FindAndReplaceTests(ResultCheckCase):
    def replace(self, project, user, status="incomplete"):
        return self.client_for(user).post(
            "/task/%d/find_and_replace_words_in_annotation/" % project.pk,
            {
                "task_status": status,
                "annotation_type": "annotation",
                "find_words": "old",
                "replace_words": "new",
            },
            format="json",
        )

    def test_find_and_replace_refuses_custom_projects(self):
        note = item("note", "textarea", {"text": ["old words"]})
        self.annotator_row(status="draft", result=KEEP + [note])
        for user in (self.annotator, self.owner):
            message = self.assert_refused(lambda: self.replace(self.project, user))
            self.assertIn("custom questions", message)

    def test_fixed_types_still_replace(self):
        task = self.task_a
        task.annotation_users.add(self.annotator)
        Annotation.objects.filter(task=task).delete()
        row = Annotation.objects.create(
            task=task,
            completed_by=self.annotator,
            result=[{"value": {"text": ["old words"]}}],
        )
        response = self.replace(self.project_a, self.annotator, task.task_status)
        self.assertEqual(response.status_code, 200, response.content[:300])
        row.refresh_from_db()
        self.assertEqual(row.result, [{"value": {"text": ["new words"]}}])


class FixedTypeTests(CustomProjectCase):
    ANYTHING = [{"from_name": "x", "value": {"choices": ["maybe"]}, "extra": 1}]

    def test_fixed_types_are_untouched(self):
        self.project_a.project_type = "TranslationEditing"
        self.project_a.project_stage = ANNOTATION_STAGE
        self.project_a.save()
        task = self.task_a
        task.annotation_users.add(self.annotator)
        Annotation.objects.filter(task=task).delete()
        client = self.client_for(self.annotator)
        response = client.post(
            "/annotation/",
            {
                "task": task.pk,
                "completed_by": self.annotator.pk,
                "annotation_status": "draft",
                "result": self.ANYTHING,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content[:300])
        url = "/annotation/%d/" % response.json()["id"]
        for extra in ({"auto_save": True}, {"annotation_status": "labeled"}):
            result = self.ANYTHING + [dict(extra)]
            body = dict(extra, task_id=task.pk, lead_time=1, result=result)
            response = client.patch(url, body, format="json")
            self.assertEqual(response.status_code, 200, response.content[:300])
            self.assertEqual(Annotation.objects.get(task=task).result, result)


@override_settings(
    STATICFILES_STORAGE="django.contrib.staticfiles.storage.StaticFilesStorage"
)
class AdminTests(ResultCheckCase):
    def submit(self, row, result, status):
        self.client.force_login(self.superuser)
        return self.client.post(
            "/admin/tasks/annotation/%d/change/" % row.pk,
            {
                "result": json.dumps(result),
                "task": row.task_id,
                "annotation_status": status,
                "completed_by": row.completed_by_id,
                "lead_time": "0",
                "annotation_type": ANNOTATOR_ANNOTATION,
                "annotation_source": 1,
            },
        )

    def test_the_admin_checks_the_result_of_a_custom_project(self):
        row = self.annotator_row(status="draft", result=KEEP)
        for result, status in (
            (UNKNOWN, "draft"),
            ([choice("quality", "1")], "labeled"),
        ):
            before = self.state()
            response = self.submit(row, result, status)
            self.assertEqual(response.status_code, 200, "the form is shown again")
            self.assertTrue(response.context["adminform"].form.errors.get("result"))
            self.assertEqual(self.state(), before)
        response = self.submit(row, HIDDEN, "labeled")
        self.assertEqual(response.status_code, 302, response.content[:2000])
        row.refresh_from_db()
        self.assertEqual(row.result, KEEP)
