"""P3-4b: ``GET /projects/<id>/schema/stats/``, answer counts, agreement, reviewer changes and median time.

Who may read it: whoever may edit the project (organisation owner, Admin, manager of its workspace, superuser).
Members who only work in it get 403, everybody else 404. The answer is aggregate: it names no person, record or text.
"""

import json
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from projects import schema_stats
from projects.annotation_schema import presets
from projects.models import REVIEW_STAGE
from shoonya_backend import throttling
from tasks.models import Annotation, Task

from .test_pipeline_schema_routes import SchemaRoutesCase

STATS_URL = "/projects/%d/schema/stats/"
SECRET_NOTE = "annotator wrote this secret note"


def item(name, kind, value, target="text"):
    return {
        "from_name": "q_" + name,
        "to_name": "f_" + target,
        "type": kind,
        "value": value,
    }


def answers(decision="keep", quality="4", reasons=(), note=None):
    result = [item("decision", "choices", {"choices": [decision]})]
    if reasons:
        result.append(item("drop_reasons", "choices", {"choices": list(reasons)}))
    if quality is not None:
        result.append(item("quality", "choices", {"choices": [quality]}))
    if note is not None:
        result.append(item("note", "textarea", {"text": [note]}))
    return result


class StatsCase(SchemaRoutesCase):
    preset = "web_text_keep_drop"

    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.project = self.make_project(preset=self.preset)
        self.project.required_annotators_per_task = 2
        self.project.project_stage = REVIEW_STAGE
        self.project.save()
        self.project.annotators.add(self.annotator, self.reviewer, self.checker)
        self.tasks = list(Task.objects.filter(project_id=self.project).order_by("pk"))
        self.url = STATS_URL % self.project.pk

    def more_tasks(self, count, data=None):
        data = data or {"f_text": "a document"}
        made = [
            Task.objects.create(project_id=self.project, data=data)
            for _ in range(count)
        ]
        self.tasks += made
        return made

    def answer(self, task, result, user=None, status="labeled", seconds=10, **extra):
        return Annotation.objects.create(
            task=task,
            result=result,
            completed_by=user or self.annotator,
            annotation_status=status,
            lead_time=seconds,
            **extra
        )

    def review(self, parent, result, status="accepted"):
        return Annotation.objects.create(
            task=parent.task,
            result=result,
            completed_by=self.manager,
            annotation_type=2,
            parent_annotation=parent,
            annotation_status=status,
        )

    def read(self, user=None):
        response = self.client_for(user or self.owner).get(self.url)
        self.assertEqual(response.status_code, 200, response.content[:600])
        return response.json()

    def fresh(self):
        cache.clear()
        return self.read()

    def question(self, data, name):
        return next(q for q in data["questions"] if q["name"] == name)

    def counts(self, data, name):
        return {o["code"]: o["count"] for o in self.question(data, name)["options"]}


class AccessTests(StatsCase):
    def test_roles_matrix(self):
        self.answer(self.tasks[0], answers(note=SECRET_NOTE))
        expected = [
            (self.owner, 200),
            (self.admin_a, 200),
            (self.manager, 200),
            (self.superuser, 200),
            (self.annotator, 403),
            (self.reviewer, 403),
            (self.checker, 403),
            (self.other_manager, 404),
            (self.outsider, 404),
            (self.outsider_reviewer, 404),
            (self.other_owner, 404),
            (self.manager_b, 404),
            (self.reviewer_b, 404),
            (self.annotator_b, 404),
            (None, 401),
        ]
        for user, code in expected:
            # the cached answer of an editor must not reach anybody else
            response = self.client_for(user).get(self.url)
            name = getattr(user, "email", None)
            self.assertEqual(response.status_code, code, name)
            if code != 200:
                self.assertNotIn("questions", response.content.decode(), name)

    def test_a_manager_who_is_only_a_member_is_refused(self):
        self.project.annotators.add(self.other_manager)
        response = self.client_for(self.other_manager).get(self.url)
        self.assertEqual(response.status_code, 403)

    def test_only_get(self):
        for method in ("post", "put", "patch", "delete"):
            response = getattr(self.client_for(self.owner), method)(self.url)
            self.assertEqual(response.status_code, 405, method)

    def test_a_project_without_custom_questions_has_no_statistics(self):
        url = STATS_URL % self.project_a.pk
        response = self.client_for(self.owner).get(url)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.client_for(self.annotator).get(url).status_code, 403)
        self.assertEqual(self.client_for(self.other_owner).get(url).status_code, 404)

    def test_the_answer_names_no_person_record_or_text(self):
        parent = self.answer(self.tasks[0], answers(note=SECRET_NOTE))
        self.answer(self.tasks[0], answers(note=SECRET_NOTE + " two"), self.reviewer)
        self.review(parent, answers(note="reviewer secret"))
        body = json.dumps(self.read())
        for forbidden in (
            "secret",
            "document number",
            "example.test",
            "@a.test",
            "annotator",
            "reviewer",
            "completed_by",
            "user",
            "task_id",
        ):
            # "required_annotators_per_task" is a setting of the project, not a person
            self.assertNotIn(
                forbidden,
                body.replace("required_annotators_per_task", ""),
                forbidden,
            )

    def test_requests_are_limited_per_account(self):
        with mock.patch.object(throttling.SchemaStatsThrottle, "rate", "2/min"):
            codes = [
                self.client_for(self.owner).get(self.url).status_code for _ in range(3)
            ]
        self.assertEqual(codes, [200, 200, 429])


class ContentTests(StatsCase):
    def test_a_project_nobody_worked_on(self):
        data = self.read()
        self.assertEqual(
            {k: data[k] for k in data if k not in ("questions", "generated_at")},
            {
                "schema_version": 1,
                "required_annotators_per_task": 2,
                "min_tasks_for_agreement": 30,
                "complete": True,
                "tasks": 0,
                "annotations": 0,
                "reviews": 0,
                "median_seconds_per_task": None,
            },
        )
        self.assertEqual(
            [q["name"] for q in data["questions"]],
            ["decision", "drop_reasons", "quality", "note"],
        )
        decision = data["questions"][0]
        self.assertEqual(
            decision["options"],
            [
                {"code": "keep", "label": "Keep", "deprecated": False, "count": 0},
                {"code": "drop", "label": "Drop", "deprecated": False, "count": 0},
            ],
        )
        self.assertEqual(decision["title"], "Keep this document?")
        self.assertEqual(decision["type"], "single_choice")
        self.assertIs(decision["retired"], False)
        self.assertEqual(
            decision["review"], {"compared": 0, "changed": 0, "rate": None}
        )
        self.assertEqual(
            decision["agreement"]["alpha"],
            {"value": None, "reason": "fewer than 30 tasks with two or more answers"},
        )
        quality = self.question(data, "quality")
        self.assertEqual(
            [(o["code"], o["label"]) for o in quality["options"]],
            [("1", "Very poor"), ("2", "Poor"), ("3", "Acceptable"), ("4", "Good")]
            + [("5", "Excellent")],
        )
        note = self.question(data, "note")
        self.assertIsNone(note["options"])
        self.assertEqual(note["agreement"], {})

    def test_counts_and_median_cover_submitted_annotator_answers_only(self):
        first, second, third = self.tasks
        self.answer(first, answers("keep", "4"), seconds=10)
        parent = self.answer(
            first, answers("drop", "2", ["adult", "other"]), self.reviewer, seconds=30
        )
        self.answer(second, answers("keep", "5"), seconds=20)
        for status, user in (
            ("draft", self.reviewer),
            ("skipped", self.checker),
            ("to_be_revised", self.manager),
            ("unlabeled", self.owner),
        ):
            self.answer(third, answers("drop", "1"), user, status=status, seconds=999)
        self.review(parent, answers("drop", "1", ["adult"]))
        data = self.read()
        self.assertEqual(
            (data["tasks"], data["annotations"], data["reviews"]), (2, 3, 1)
        )
        self.assertEqual(data["median_seconds_per_task"], 20)
        self.assertEqual(self.counts(data, "decision"), {"keep": 2, "drop": 1})
        self.assertEqual(self.counts(data, "drop_reasons")["adult"], 1)
        self.assertEqual(self.counts(data, "quality")["1"], 0)
        decision = self.question(data, "decision")
        self.assertEqual(
            (decision["answers"], decision["tasks_with_two_or_more"]), (3, 1)
        )
        self.assertEqual(decision["pairs"], 1)

    def test_a_time_that_was_not_recorded_or_is_no_number_is_left_out(self):
        for task, seconds in zip(self.tasks, (0, float("inf"), 8)):
            self.answer(task, answers(), seconds=seconds)
        self.assertEqual(self.read()["median_seconds_per_task"], 8)

    def test_an_absurd_time_is_left_out(self):
        # two of these have an infinite median, which cannot be written as JSON
        for task, seconds in zip(self.tasks, (1.7e308, 1.7e308, 8)):
            self.answer(task, answers(), seconds=seconds)
        self.assertEqual(self.read()["median_seconds_per_task"], 8)

    def test_agreement_from_thirty_tasks(self):
        self.more_tasks(27)
        for number, task in enumerate(self.tasks):
            first = "keep" if number % 2 else "drop"
            second = "drop" if number < 3 else first
            self.answer(task, answers(first, "4"))
            self.answer(task, answers(second, "4"), self.reviewer)
        agreement = self.question(self.read(), "decision")["agreement"]
        self.assertIsNone(agreement["alpha"]["reason"])
        self.assertTrue(0.5 < agreement["alpha"]["value"] < 1)
        # only task 1 differs: tasks 0 and 2 are "drop" twice
        self.assertAlmostEqual(agreement["percent_agreement"]["value"], 29 / 30)
        reasons = self.question(self.read(), "drop_reasons")["agreement"]
        self.assertEqual(
            sorted(reasons["alpha_by_option"])[:2], ["adult", "boilerplate"]
        )

    def test_reviewer_change_rate_compares_accepted_reviews_with_their_parent(self):
        first, second, third = self.tasks
        for task, after, status in (
            (first, answers("drop", "4", ["adult"]), "accepted_with_major_changes"),
            (second, answers("keep", "4"), "accepted"),
            (third, answers("drop", "1", ["adult"]), "draft"),
        ):
            self.review(self.answer(task, answers("keep", "4")), after, status)
        data = self.read()
        self.assertEqual(data["reviews"], 2)
        self.assertEqual(
            self.question(data, "decision")["review"],
            {"compared": 2, "changed": 1, "rate": 0.5},
        )
        self.assertEqual(
            self.question(data, "quality")["review"],
            {"compared": 2, "changed": 0, "rate": 0.0},
        )


class PrefillTests(StatsCase):
    preset = "dialect_validation"

    def test_a_box_left_as_it_was_counts_as_the_prefilled_text(self):
        task = self.more_tasks(1, {"f_dialect_text": "old words"})[0]
        base = [
            item("is_claimed", "choices", {"choices": ["yes"]}, "dialect_text"),
            item("script", "choices", {"choices": ["romanised"]}, "dialect_text"),
        ]
        box = item(
            "corrected", "textarea", {"text": ["new words"]}, target="dialect_text"
        )
        self.review(self.answer(task, base), base + [box])
        corrected = self.question(self.read(), "corrected")
        self.assertEqual(
            corrected["review"], {"compared": 1, "changed": 1, "rate": 1.0}
        )
        self.assertEqual(corrected["answers"], 1)

    def test_retiring_the_box_keeps_what_was_left_unchanged(self):
        before = timezone.now() - timedelta(days=1)
        base = [
            item("is_claimed", "choices", {"choices": ["yes"]}, "dialect_text"),
            item("script", "choices", {"choices": ["romanised"]}, "dialect_text"),
        ]
        tasks = self.more_tasks(30, {"f_dialect_text": "old words"})
        for task in tasks:
            for user in (self.annotator, self.reviewer):
                self.answer(task, base, user, annotated_at=before)

        schema = presets.preset_json(self.preset)
        schema["questions"] = [
            q for q in schema["questions"] if q["name"] != "corrected"
        ]
        response = self.publish(self.owner, self.project, schema)
        self.assertEqual(response.status_code, 201, response.content)
        # handed in after it was retired: it was not asked
        later = self.more_tasks(1, {"f_dialect_text": "old words"})[0]
        self.answer(later, base, annotated_at=timezone.now())

        corrected = self.question(self.read(), "corrected")
        self.assertIs(corrected["retired"], True)
        self.assertEqual(
            (corrected["answers"], corrected["tasks_with_two_or_more"]), (60, 30)
        )
        self.assertEqual(
            corrected["agreement"]["mean_edit_distance"],
            {"value": 0.0, "reason": None},
        )


class LiveFormTests(StatsCase):
    """The form is changed while the project runs (``evolution``)."""

    def publish_change(self, change):
        schema = presets.preset_json(self.preset)
        change(schema)
        response = self.publish(self.owner, self.project, schema)
        self.assertEqual(response.status_code, 201, response.content)

    def test_retired_questions_and_deprecated_options_are_still_counted(self):
        parent = self.answer(self.tasks[0], answers("drop", "2", ["adult"]))
        self.review(parent, answers("drop", "2", ["adult"]))
        self.assertEqual(self.read()["schema_version"], 1)

        def change(schema):
            questions = schema["questions"]
            options = questions[1]["options"]
            questions[1]["options"] = [o for o in options if o["code"] != "adult"]
            del questions[2]  # quality

        self.publish_change(change)
        data = self.read()  # not the cached answer of version 1
        self.assertEqual(data["schema_version"], 2)
        quality = self.question(data, "quality")
        self.assertIs(quality["retired"], True)
        self.assertEqual(self.counts(data, "quality")["2"], 1)
        # a reviewer is no longer shown it: "unchanged" would say nothing
        self.assertIsNone(quality["review"])
        adult = next(
            o
            for o in self.question(data, "drop_reasons")["options"]
            if o["code"] == "adult"
        )
        self.assertEqual((adult["deprecated"], adult["count"]), (True, 1))

    def test_answers_given_before_a_question_was_added_are_not_read_as_answers(self):
        self.more_tasks(27)
        before = timezone.now() - timedelta(days=1)
        parents = []
        for task in self.tasks:
            for user in (self.annotator, self.reviewer):
                parents.append(self.answer(task, answers(), user, annotated_at=before))

        def change(schema):
            schema["questions"].append(
                {
                    "name": "topics",
                    "title": "Topics",
                    "type": "multi_choice",
                    "options": [{"code": "news", "label": "News"}],
                }
            )

        self.publish_change(change)
        news = item("topics", "choices", {"choices": ["news"]})
        # a review made after the change of an answer handed in before it
        self.review(parents[0], answers() + [news])
        data = self.read()
        topics = self.question(data, "topics")
        self.assertEqual(
            (topics["answers"], topics["tasks_with_two_or_more"], topics["pairs"]),
            (0, 0, 0),
        )
        self.assertEqual(topics["review"], {"compared": 0, "changed": 0, "rate": None})
        # the older questions are unaffected
        self.assertEqual(self.question(data, "decision")["answers"], 60)
        self.assertEqual(self.question(data, "decision")["review"]["compared"], 1)

        # handed in after the change: nothing selected is an answer again
        later = self.more_tasks(1)[0]
        parent = self.answer(later, answers(), annotated_at=timezone.now())
        self.review(parent, answers() + [news])
        topics = self.question(self.fresh(), "topics")
        self.assertEqual(topics["answers"], 1)
        self.assertEqual(topics["review"], {"compared": 1, "changed": 1, "rate": 1.0})

    TOPICS = {
        "name": "topics",
        "title": "Topics",
        "type": "multi_choice",
        "options": [{"code": "news", "label": "News"}],
    }

    def test_retiring_a_question_keeps_that_nothing_was_selected(self):
        # before the first annotation, so it is part of the form every answer was given on
        self.publish_change(lambda schema: schema["questions"].append(self.TOPICS))
        before = timezone.now()
        for user in (self.annotator, self.reviewer):
            self.answer(self.tasks[0], answers(), user, annotated_at=before)

        schema = presets.preset_json(self.preset)  # without topics
        response = self.publish(self.owner, self.project, schema, expected=2)
        self.assertEqual(response.status_code, 201, response.content)
        self.answer(self.tasks[1], answers(), annotated_at=timezone.now())

        topics = self.question(self.read(), "topics")
        self.assertIs(topics["retired"], True)
        self.assertEqual((topics["answers"], topics["tasks_with_two_or_more"]), (2, 1))

    def test_a_question_taken_out_and_put_back_before_any_answer_was_added_then(self):
        def without_quality(schema):
            del schema["questions"][2]

        self.publish_change(without_quality)  # nothing is annotated: really removed
        parent = self.answer(
            self.tasks[0], answers(quality=None), annotated_at=timezone.now()
        )
        response = self.publish(
            self.owner, self.project, presets.preset_json(self.preset), expected=2
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.review(parent, answers(quality="4"))
        quality = self.question(self.read(), "quality")
        self.assertEqual(quality["review"], {"compared": 0, "changed": 0, "rate": None})

    def test_agreement_on_an_option_covers_only_those_who_could_choose_it(self):
        def both(first_code):
            made = self.more_tasks(30)
            for number, task in enumerate(made):
                second = first_code if number % 2 else "other"
                for user, code in (
                    (self.annotator, first_code),
                    (self.reviewer, second),
                ):
                    self.answer(
                        task,
                        answers("drop", "3", [code]),
                        user,
                        annotated_at=timezone.now(),
                    )

        both("adult")

        def change(schema):
            options = schema["questions"][1]["options"]
            schema["questions"][1]["options"] = [
                o for o in options if o["code"] != "adult"
            ] + [{"code": "duplicate", "label": "Duplicate"}]

        self.publish_change(change)
        both("duplicate")
        by_option = self.question(self.read(), "drop_reasons")["agreement"][
            "alpha_by_option"
        ]
        # 15 pairs both chose it and 15 where one did; the other half of the project adds nothing
        for code in ("adult", "duplicate"):
            self.assertAlmostEqual(by_option[code]["value"], 1 - 59 / 45, msg=code)


class BoundTests(StatsCase):
    def fill(self, count):
        for task in self.more_tasks(count):
            self.answer(task, answers())
            self.answer(task, answers(), self.reviewer)

    def test_the_answer_is_cached_for_five_minutes(self):
        self.fill(1)
        first = self.read()
        self.answer(self.tasks[0], answers())
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.read(), first)
        self.assertFalse(
            [q for q in queries.captured_queries if "tasks_annotation" in q["sql"]]
        )
        self.assertEqual(schema_stats.CACHE_SECONDS, 300)

    def test_the_number_of_queries_does_not_grow_with_the_tasks(self):
        def count():
            cache.clear()
            with CaptureQueriesContext(connection) as queries:
                self.read()
            return len(queries)

        self.fill(2)
        few = count()
        self.fill(40)
        self.assertEqual(count(), few)

    def test_past_the_limit_whole_tasks_are_left_out_and_it_says_so(self):
        self.fill(5)
        with mock.patch.object(schema_stats, "MAX_ANNOTATIONS", 5), mock.patch.object(
            schema_stats, "BATCH", 2
        ):
            data = self.read()
        self.assertIs(data["complete"], False)
        self.assertEqual((data["tasks"], data["annotations"]), (2, 4))

    def test_agreement_that_takes_too_long_is_left_out_and_it_says_so(self):
        self.fill(30)
        with mock.patch.object(schema_stats, "COMPARE_SECONDS", -1):
            data = self.read()
        self.assertIs(data["complete"], False)
        self.assertEqual(data["tasks"], 30)
        self.assertEqual(self.counts(data, "decision")["keep"], 60)
        decision = self.question(data, "decision")
        self.assertEqual(
            decision["agreement"]["alpha"],
            {"value": None, "reason": "too much to compute in time"},
        )
        self.assertIs(self.fresh()["complete"], True)

    def test_the_text_and_time_limits(self):
        self.fill(5)
        for name, value in (("MAX_KEPT_CHARS", 1), ("BUDGET_SECONDS", -1)):
            cache.clear()
            with mock.patch.object(schema_stats, name, value), mock.patch.object(
                schema_stats, "BATCH", 2
            ):
                data = self.read()
            self.assertIs(data["complete"], False, name)
            # something is always given
            self.assertGreaterEqual(data["tasks"], 1, name)
            self.assertLess(data["tasks"], 5, name)
