"""P8-4: ``GET /projects/<id>/schema/disagreements/``, the tasks whose annotators answered differently.

Who may read it is who may read the statistics. A row holds a task number, how many answers it has and the names of
the questions they differ on: no person and no answer. One request reads a bounded number of tasks and says where
the next one starts.
"""

import json
from datetime import timedelta
from unittest import mock

from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from projects import schema_stats
from projects.annotation_schema import presets
from projects.annotation_schema.agreement import disagreeing_questions
from projects.annotation_schema.spec import parse_schema
from shoonya_backend import throttling

from .test_pipeline_stats_route import SECRET_NOTE, StatsCase, answers, item

URL = "/projects/%d/schema/disagreements/"

OPTIONS = [{"code": "a", "label": "A"}, {"code": "b", "label": "B"}]
FORM = {
    "format": 1,
    "title": "Every kind of question",
    "fields": [
        {"name": "text", "source": "text", "title": "Text", "type": "text"},
    ],
    "questions": [
        {"name": "one", "title": "One", "type": "single_choice", "options": OPTIONS},
        {"name": "many", "title": "Many", "type": "multi_choice", "options": OPTIONS},
        {"name": "stars", "title": "Stars", "type": "rating", "min": 1, "max": 5},
        {"name": "count", "title": "Count", "type": "number"},
        {"name": "note", "title": "Note", "type": "text"},
        {
            "name": "fixed",
            "title": "Fixed",
            "type": "text",
            "prefill_field": "text",
        },
        {
            "name": "marks",
            "title": "Marks",
            "type": "span_labels",
            "target": "text",
            "labels": OPTIONS,
        },
    ],
}


def mark(start, end, *labels):
    return {"start": start, "end": end, "text": "x", "labels": list(labels)}


def same(**values):
    """One annotator's normalised answers: everything unanswered but ``values``."""
    return {q["name"]: values.get(q["name"]) for q in FORM["questions"]}


class ComparisonTests(SimpleTestCase):
    """``agreement.disagreeing_questions``, without a database."""

    def setUp(self):
        self.schema = parse_schema(FORM)

    def differ(self, first, second, texts=None, **extra):
        now = timezone.now()
        return disagreeing_questions(
            self.schema,
            [first, second],
            texts or {"f_text": "shown text"},
            [now, now],
            **extra,
        )

    def test_the_same_answers_are_no_disagreement(self):
        values = dict(
            one="a",
            many=["a"],
            stars=3,
            count=2,
            note="hello",
            fixed="better",
            marks=[mark(0, 3, "a")],
        )
        self.assertEqual(self.differ(same(**values), same(**values)), [])

    def test_each_kind_of_answer_that_can_differ_in_form_order(self):
        first = same(
            one="a",
            many=["a"],
            stars=3,
            count=2,
            note="hello",
            fixed="better",
            marks=[mark(0, 3, "a")],
        )
        second = same(
            one="b",
            many=["a", "b"],
            stars=4,
            count=2.5,
            note="something else",
            fixed="worse",
            marks=[mark(0, 3, "b")],
        )
        # a free comment is not an answer two people are expected to give alike
        self.assertEqual(
            self.differ(first, second),
            ["one", "many", "stars", "count", "fixed", "marks"],
        )

    def test_an_answer_only_one_of_them_gave_is_not_compared(self):
        self.assertEqual(
            self.differ(same(one="a", count=1, marks=[mark(0, 1, "a")]), same()), []
        )

    def test_the_keyboard_is_no_disagreement(self):
        first = same(fixed="caf\u00e9\r\nbar")
        second = same(fixed="cafe\u0301\nbar")
        self.assertEqual(self.differ(first, second), [])

    def test_a_box_one_left_as_it_was_differs_from_a_correction(self):
        self.assertEqual(self.differ(same(), same(fixed="corrected")), ["fixed"])

    def test_nothing_ticked_differs_from_something_ticked(self):
        self.assertEqual(self.differ(same(), same(many=["b"])), ["many"])

    def test_one_annotator_alone_disagrees_with_nobody(self):
        now = timezone.now()
        self.assertEqual(
            disagreeing_questions(self.schema, [same(one="a")], {}, [now]), []
        )

    def test_a_third_annotator_is_compared_too(self):
        now = timezone.now()
        found = disagreeing_questions(
            self.schema,
            [same(one="a"), same(one="a"), same(one="b")],
            {},
            [now] * 3,
        )
        self.assertEqual(found, ["one"])


class OptionWindowTests(SimpleTestCase):
    """A choice or a label that one of two annotators was not offered."""

    def setUp(self):
        self.schema = parse_schema(FORM)
        self.later = timezone.now()
        self.earlier = self.later - timedelta(days=1)
        self.changed = self.later - timedelta(hours=1)

    def differ(self, first, second, windows):
        return disagreeing_questions(
            self.schema,
            [first, second],
            {"f_text": "shown text"},
            [self.earlier, self.later],
            windows,
        )

    def test_one_choice_replaced_by_another_is_no_disagreement(self):
        replaced = {
            ("one", "a"): (None, self.changed),
            ("one", "b"): (self.changed, None),
        }
        self.assertEqual(self.differ(same(one="a"), same(one="b"), replaced), [])

    def test_a_choice_the_other_was_offered_and_passed_over_is_one(self):
        added = {("one", "b"): (self.changed, None)}
        self.assertEqual(self.differ(same(one="a"), same(one="b"), added), ["one"])

    def test_a_label_one_of_them_did_not_have_is_no_disagreement(self):
        added = {("marks", "b"): (self.changed, None)}
        first = same(marks=[mark(0, 3, "a")])
        second = same(marks=[mark(0, 3, "a"), mark(4, 9, "b")])
        self.assertEqual(self.differ(first, second, added), [])
        both = same(marks=[mark(0, 3, "a", "b")])
        self.assertEqual(self.differ(first, both, added), [])
        self.assertEqual(self.differ(first, second, {}), ["marks"])

    def test_marks_that_differ_on_a_label_both_had_are_one(self):
        added = {("marks", "b"): (self.changed, None)}
        first = same(marks=[mark(0, 3, "a")])
        second = same(marks=[mark(0, 4, "a"), mark(4, 9, "b")])
        self.assertEqual(self.differ(first, second, added), ["marks"])

    def test_two_labels_on_one_mark_are_the_same_as_two_marks(self):
        one = same(marks=[mark(0, 3, "a", "b")])
        two = same(marks=[mark(0, 3, "a"), mark(0, 3, "b")])
        self.assertEqual(self.differ(one, two, {}), [])


class DisagreementCase(StatsCase):
    def setUp(self):
        super().setUp()
        self.url = URL % self.project.pk

    def pair(self, task, first=None, second=None, **extra):
        self.answer(task, first or answers("keep"), **extra)
        self.answer(task, second or answers("drop"), self.reviewer, **extra)

    def listed(self, data):
        return [(row["task_id"], row["questions"]) for row in data["tasks"]]

    def page(self, query="", user=None):
        response = self.client_for(user or self.owner).get(self.url + query)
        self.assertEqual(response.status_code, 200, response.content[:600])
        return response.json()


class AccessTests(DisagreementCase):
    def test_roles_matrix(self):
        self.pair(self.tasks[0])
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
            response = self.client_for(user).get(self.url)
            name = getattr(user, "email", None)
            self.assertEqual(response.status_code, code, name)
            if code != 200:
                self.assertNotIn("task_id", response.content.decode(), name)

    def test_access_is_decided_before_the_query_is_read(self):
        response = self.client_for(self.other_owner).get(self.url + "?after=x")
        self.assertEqual(response.status_code, 404)
        response = self.client_for(self.annotator).get(self.url + "?after=x")
        self.assertEqual(response.status_code, 403)

    def test_only_get(self):
        for method in ("post", "put", "patch", "delete"):
            response = getattr(self.client_for(self.owner), method)(self.url)
            self.assertEqual(response.status_code, 405, method)

    def test_a_project_without_custom_questions_has_no_list(self):
        url = URL % self.project_a.pk
        self.assertEqual(self.client_for(self.owner).get(url).status_code, 404)
        self.assertEqual(self.client_for(self.annotator).get(url).status_code, 403)
        self.assertEqual(self.client_for(self.other_owner).get(url).status_code, 404)

    def test_requests_are_limited_per_account(self):
        with mock.patch.object(throttling.SchemaDisagreementsThrottle, "rate", "2/min"):
            codes = [
                self.client_for(self.owner).get(self.url).status_code for _ in range(3)
            ]
        self.assertEqual(codes, [200, 200, 429])

    def test_the_list_names_no_person_answer_or_text(self):
        self.pair(
            self.tasks[0],
            answers("keep", note=SECRET_NOTE),
            answers("drop", "1", ["adult"], note=SECRET_NOTE + " two"),
        )
        data = self.page()
        self.assertEqual(
            set(data), {"schema_version", "questions", "tasks", "checked", "next"}
        )
        self.assertEqual(set(data["tasks"][0]), {"task_id", "annotations", "questions"})
        body = json.dumps(data)
        for forbidden in (
            "secret",
            "adult",
            "drop_reasons_",
            "document number",
            "@a.test",
            "annotator",
            "reviewer",
            "completed_by",
            "user",
            "result",
        ):
            self.assertNotIn(forbidden, body, forbidden)


class ContentTests(DisagreementCase):
    def test_a_project_nobody_worked_on(self):
        self.assertEqual(
            self.page(),
            {
                "schema_version": 1,
                # the free comment is not compared
                "questions": [
                    {"name": "decision", "title": "Keep this document?"},
                    {"name": "drop_reasons", "title": "Why drop it?"},
                    {"name": "quality", "title": "Content quality"},
                ],
                "tasks": [],
                "checked": 0,
                "next": None,
            },
        )

    def test_tasks_whose_submitted_answers_differ_are_listed(self):
        first, second, third = self.tasks
        self.pair(first)
        self.pair(second, answers("keep", "4"), answers("keep", "4"))
        self.pair(third, answers("keep", "4"), answers("keep", "2"))
        data = self.page()
        self.assertEqual(
            self.listed(data),
            [(first.pk, ["decision"]), (third.pk, ["quality"])],
        )
        self.assertEqual(data["tasks"][0]["annotations"], 2)
        self.assertEqual((data["checked"], data["next"]), (3, None))

    def test_drafts_skips_work_sent_back_and_reviews_are_not_compared(self):
        first, second, third = self.tasks
        parent = self.answer(first, answers("keep"))
        self.review(parent, answers("drop"))
        for task, status in ((second, "draft"), (third, "to_be_revised")):
            self.answer(task, answers("keep"))
            self.answer(task, answers("drop"), self.reviewer, status=status)
        data = self.page()
        self.assertEqual((data["tasks"], data["checked"]), ([], 0))

    def test_only_this_project(self):
        other = self.make_project(preset=self.preset)
        other_task = other.tasks.order_by("pk").first()
        self.pair(other_task)
        self.assertEqual(self.page()["tasks"], [])


class PageTests(DisagreementCase):
    def fill(self, pattern):
        """A task per character: ``x`` differs, ``=`` agrees."""
        made = self.more_tasks(len(pattern))
        for task, kind in zip(made, pattern):
            self.pair(task, answers("keep"), answers("drop" if kind == "x" else "keep"))
        return [task.pk for task, kind in zip(made, pattern) if kind == "x"]

    def every_page(self, size):
        seen, after, pages = [], 0, 0
        while after is not None:
            data = self.page("?page_size=%d&after=%d" % (size, after))
            self.assertLessEqual(len(data["tasks"]), size)
            if data["next"] is not None:
                self.assertGreater(data["next"], after)
            seen += [row["task_id"] for row in data["tasks"]]
            after = data["next"]
            pages += 1
        return seen, pages

    def test_pages_hold_every_disagreement_once_and_in_task_order(self):
        differing = self.fill("x=xx==x=x")
        for size in (1, 2, 3, 5, 100):
            with mock.patch.object(schema_stats, "DISAGREEMENT_BATCH", 2):
                seen, _ = self.every_page(size)
            self.assertEqual(seen, differing, size)

    def test_a_page_full_at_the_last_task_has_no_next(self):
        differing = self.fill("=x")
        data = self.page("?page_size=1")
        self.assertEqual([row["task_id"] for row in data["tasks"]], differing)
        self.assertIsNone(data["next"])

    def test_one_request_reads_a_bounded_number_of_tasks(self):
        differing = self.fill("=====x=")
        with mock.patch.object(schema_stats, "MAX_SCANNED", 4), mock.patch.object(
            schema_stats, "DISAGREEMENT_BATCH", 3
        ):
            data = self.page()
            self.assertEqual((data["tasks"], data["checked"]), ([], 4))
            self.assertIsNotNone(data["next"])
            rest = self.page("?after=%d" % data["next"])
        self.assertEqual([row["task_id"] for row in rest["tasks"]], differing)
        self.assertEqual((rest["checked"], rest["next"]), (3, None))

    def test_out_of_time_it_stops_after_a_batch_and_says_where(self):
        differing = self.fill("xxxxx")
        with mock.patch.object(
            schema_stats, "DISAGREEMENT_SECONDS", -1
        ), mock.patch.object(schema_stats, "DISAGREEMENT_BATCH", 2):
            data = self.page()
            seen, pages = self.every_page(20)
        self.assertEqual([row["task_id"] for row in data["tasks"]], differing[:2])
        self.assertEqual(data["next"], differing[1])
        self.assertEqual((seen, pages), (differing, 3))

    def test_twenty_to_a_page_by_default(self):
        self.fill("x" * 21)
        data = self.page()
        self.assertEqual(len(data["tasks"]), 20)
        self.assertEqual(data["next"], data["tasks"][-1]["task_id"])

    def test_the_tasks_to_compare_are_looked_up_once_however_many_batches(self):
        self.fill("=" * 7)
        with mock.patch.object(schema_stats, "DISAGREEMENT_BATCH", 2):
            with CaptureQueriesContext(connection) as queries:
                data = self.page()
        self.assertEqual(data["checked"], 7)
        grouped = [q for q in queries.captured_queries if "GROUP BY" in q["sql"]]
        self.assertEqual(len([q for q in grouped if "tasks_annotation" in q["sql"]]), 1)

    def test_the_number_of_queries_does_not_grow_with_the_tasks(self):
        def count():
            with CaptureQueriesContext(connection) as queries:
                self.page("?page_size=100")
            return len(queries)

        self.fill("x=")
        few = count()
        self.fill("x=" * 20)
        self.assertEqual(count(), few)

    def test_a_query_that_is_not_understood_is_refused(self):
        for query in (
            "after=-1",
            "after=x",
            "after=1.5",
            "after=",
            "page_size=0",
            "page_size=101",
            "page_size=x",
            "after=99999999999999999999",
        ):
            response = self.client_for(self.owner).get(self.url + "?" + query)
            self.assertEqual(response.status_code, 400, query)


class LiveFormTests(DisagreementCase):
    """The form is changed while the project runs (``evolution``)."""

    TOPICS = {
        "name": "topics",
        "title": "Topics",
        "type": "multi_choice",
        "options": [{"code": "news", "label": "News"}],
    }

    def publish_change(self, change):
        schema = presets.preset_json(self.preset)
        change(schema)
        response = self.publish(self.owner, self.project, schema)
        self.assertEqual(response.status_code, 201, response.content)

    def test_a_removed_question_is_not_compared(self):
        self.pair(self.tasks[0], answers(quality="4"), answers(quality="1"))

        def change(schema):
            del schema["questions"][2]  # quality

        self.publish_change(change)
        data = self.page()
        self.assertEqual(data["schema_version"], 2)
        self.assertEqual(data["tasks"], [])
        self.assertEqual(
            [q["name"] for q in data["questions"]], ["decision", "drop_reasons"]
        )

    def test_an_annotator_who_never_had_a_question_does_not_disagree_on_it(self):
        before = timezone.now() - timedelta(days=1)
        old = self.answer(self.tasks[0], answers(), annotated_at=before)
        self.assertEqual(old.annotated_at, before)
        self.publish_change(lambda schema: schema["questions"].append(self.TOPICS))
        news = item("topics", "choices", {"choices": ["news"]})
        self.answer(
            self.tasks[0],
            answers() + [news],
            self.reviewer,
            annotated_at=timezone.now(),
        )
        self.assertEqual(self.page()["tasks"], [])

        # both had it: nothing ticked is an answer
        for user, result in (
            (self.annotator, answers()),
            (self.reviewer, answers() + [news]),
        ):
            self.answer(self.tasks[1], result, user, annotated_at=timezone.now())
        self.assertEqual(self.listed(self.page()), [(self.tasks[1].pk, ["topics"])])

    def test_an_option_one_of_them_could_not_choose_is_no_disagreement(self):
        before = timezone.now() - timedelta(days=1)
        self.answer(
            self.tasks[0], answers("drop", reasons=["adult"]), annotated_at=before
        )

        def change(schema):
            schema["questions"][1]["options"].append(
                {"code": "duplicate", "label": "Duplicate"}
            )

        self.publish_change(change)
        self.answer(
            self.tasks[0],
            answers("drop", reasons=["adult", "duplicate"]),
            self.reviewer,
            annotated_at=timezone.now(),
        )
        self.assertEqual(self.page()["tasks"], [])

        for user, reasons in (
            (self.annotator, ["adult"]),
            (self.reviewer, ["adult", "duplicate"]),
        ):
            self.answer(
                self.tasks[1],
                answers("drop", reasons=reasons),
                user,
                annotated_at=timezone.now(),
            )
        self.assertEqual(
            self.listed(self.page()), [(self.tasks[1].pk, ["drop_reasons"])]
        )


class ConditionTests(DisagreementCase):
    """A condition that was widened while the project ran: who answered before was not shown the question."""

    EXTRA = {
        "name": "extra",
        "title": "Extra",
        "type": "multi_choice",
        "visible_when": {"question": "decision", "any_of": ["drop"]},
        "options": [{"code": "news", "label": "News"}],
    }

    def test_nothing_ticked_is_not_read_into_who_was_not_shown_the_question(self):
        schema = presets.preset_json(self.preset)
        schema["questions"].append(self.EXTRA)
        response = self.publish(self.owner, self.project, schema)
        self.assertEqual(response.status_code, 201, response.content)
        before = timezone.now()
        self.answer(self.tasks[0], answers("keep"), annotated_at=before)

        schema["questions"][-1] = dict(
            self.EXTRA,
            visible_when={"question": "decision", "any_of": ["drop", "keep"]},
        )
        response = self.publish(self.owner, self.project, schema, expected=2)
        self.assertEqual(response.status_code, 201, response.content)
        news = item("extra", "choices", {"choices": ["news"]})
        self.answer(
            self.tasks[0],
            answers("keep") + [news],
            self.reviewer,
            annotated_at=timezone.now(),
        )
        self.assertEqual(self.page()["tasks"], [])

        # both after the change: nothing ticked is an answer
        for user, result in (
            (self.annotator, answers("keep")),
            (self.reviewer, answers("keep") + [news]),
        ):
            self.answer(self.tasks[1], result, user, annotated_at=timezone.now())
        self.assertEqual(self.listed(self.page()), [(self.tasks[1].pk, ["extra"])])


class SpanTests(DisagreementCase):
    preset = "entity_spans"

    def mark(self, start, end, text, label):
        value = {"start": start, "end": end, "text": text, "labels": [label]}
        return item("entities", "labels", value)

    def test_a_label_added_later_is_not_held_against_who_did_not_have_it(self):
        task = self.more_tasks(1, {"f_text": "Agartala has tigers"})[0]
        place = self.mark(0, 8, "Agartala", "place")
        before = timezone.now()
        self.answer(task, [place], annotated_at=before)

        schema = presets.preset_json(self.preset)
        schema["questions"][0]["labels"].append({"code": "animal", "label": "Animal"})
        response = self.publish(self.owner, self.project, schema)
        self.assertEqual(response.status_code, 201, response.content)
        animal = self.mark(13, 19, "tigers", "animal")
        self.answer(task, [place, animal], self.reviewer, annotated_at=timezone.now())
        self.assertEqual(self.page()["tasks"], [])

        self.answer(
            task,
            [self.mark(0, 8, "Agartala", "person")],
            self.checker,
            annotated_at=timezone.now(),
        )
        self.assertEqual(self.listed(self.page()), [(task.pk, ["entities"])])


class PrefillTests(DisagreementCase):
    preset = "dialect_validation"

    def test_a_correction_differs_from_the_box_left_as_it_was(self):
        task = self.more_tasks(1, {"f_dialect_text": "old words"})[0]
        base = [
            item("is_claimed", "choices", {"choices": ["yes"]}, "dialect_text"),
            item("script", "choices", {"choices": ["romanised"]}, "dialect_text"),
        ]
        box = item(
            "corrected", "textarea", {"text": ["new words"]}, target="dialect_text"
        )
        self.answer(task, base)
        self.answer(task, base + [box], self.reviewer)
        data = self.page()
        self.assertEqual(self.listed(data), [(task.pk, ["corrected"])])
        self.assertNotIn("new words", json.dumps(data))
