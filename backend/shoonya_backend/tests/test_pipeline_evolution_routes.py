"""P1-5b: changing the questions of a project that is in use (design spec B.5).

  route                                who
  -----------------------------------  ------------------------------------------------------------------------------
  POST /projects/<id>/schema/diff/     as publishing: ``can_edit_project``, not archived, a custom project; a new
                                       record column needs access to every dataset of the project (404)
  POST /projects/<id>/schema/          the same; after the first annotation only what ``evolution`` allows (409)

No answer may be lost: a row that is saved again keeps what the form no longer shows, on every write path, and a
publish and a save of the same project never run at the same time.
"""

import copy
import json
import threading
from unittest import mock

from django.db import connection
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext

from organizations.models import Organization
from projects import label_config_source, schema_usage
from projects.annotation_schema.spec import parse_schema
from projects.annotation_schema.task_data import task_data_for
from projects.custom_export import iter_rows
from projects.label_config_source import publish_schema_version
from projects.models import ANNOTATION_STAGE, Project, ProjectSchemaVersion
from shoonya_backend import throttling
from tasks import result_checks
from tasks.models import (
    ANNOTATOR_ANNOTATION,
    Annotation,
    Task,
)
from users.models import User
from workspaces.models import Workspace

from .helpers import SecurityTestCase
from .test_pipeline_result_checks import (
    SCHEMA,
    TEXT,
    WORD,
    ResultCheckCase,
    choice,
    item,
    mark,
)

SCHEMA_URL = "/projects/%d/schema/"
DIFF_URL = "/projects/%d/schema/diff/"


def codes(*names):
    return [{"code": name, "label": name.upper()} for name in names]


def bigger_form():
    """``SCHEMA`` with two more choice questions and a second span label."""
    schema = copy.deepcopy(SCHEMA)
    schema["questions"][-1]["labels"].append({"code": "place", "label": "Place"})
    schema["questions"] += [
        {
            "name": "topics",
            "title": "Topics",
            "type": "multi_choice",
            "options": codes("a", "b", "c"),
        },
        {
            "name": "mood",
            "title": "Mood",
            "type": "single_choice",
            "options": codes("x", "y", "z"),
        },
    ]
    return schema


NOTE = item("note", "textarea", {"text": ["a remark"]})
MARK = mark("word")
ANSWERS = [
    choice("decision", "keep"),
    NOTE,
    choice("topics", "a", "b"),
    choice("mood", "x"),
    MARK,
]
#: what a screen with the new form sends back for a row that holds ``ANSWERS``, untouched
SHOWN = [choice("decision", "keep"), choice("topics", "a"), MARK]


def place_mark(ident="id_place"):
    return item(
        "marks",
        "labels",
        {"start": WORD[0], "end": WORD[1], "text": "word", "labels": ["place"]},
        ident,
    )


def values(result):
    """``from_name`` to the values of its items."""
    found = {}
    for entry in result:
        found.setdefault(entry["from_name"][2:], []).append(entry["value"])
    return found


def draft_of(schema_json):
    """A stored schema as the builder sends it: without what the server marked."""
    data = copy.deepcopy(schema_json)
    data["questions"] = [q for q in data["questions"] if not q.pop("retired", False)]
    for question in data["questions"]:
        for key in ("options", "labels"):
            if key in question:
                question[key] = [o for o in question[key] if "deprecated" not in o]
    return data


def by_name(data):
    return {question["name"]: question for question in data["questions"]}


def remove_questions(data, *names):
    data["questions"] = [q for q in data["questions"] if q["name"] not in names]


def remove_codes(data, name, *gone, key="options"):
    question = by_name(data)[name]
    question[key] = [o for o in question[key] if o["code"] not in gone]


def shrink(data):
    """Retire ``note``; deprecate ``topics.b`` and ``mood.x``."""
    remove_questions(data, "note")
    remove_codes(data, "topics", "b")
    remove_codes(data, "mood", "x")


class EvolutionCase(ResultCheckCase):
    def setUp(self):
        super().setUp()
        # before the first annotation everything may change
        self.assertEqual(self.publish(bigger_form()).status_code, 201)

    def active(self, project=None):
        return ProjectSchemaVersion.latest_for(project or self.project)

    def draft(self, change=None):
        data = draft_of(self.active().schema_json)
        if change is not None:
            change(data)
        return data

    def publish(self, change=None, user=None, expected=None, project=None):
        project = project or self.project
        throttling.store.clear()
        if callable(change) or change is None:
            schema = self.draft(change)
        else:
            schema = change
        if expected is None:
            expected = self.active(project).version
        return self.client_for(user or self.owner).post(
            SCHEMA_URL % project.pk,
            {"schema": schema, "expected_version": expected},
            format="json",
        )

    def evolve(self, change):
        response = self.publish(change)
        self.assertEqual(response.status_code, 201, response.content[:800])

    def diff(self, change=None, user=None, project=None, **body):
        throttling.store.clear()
        schema = change if isinstance(change, dict) else self.draft(change)
        body.setdefault("schema", schema)
        return self.client_for(user or self.owner).post(
            DIFF_URL % (project or self.project).pk, body, format="json"
        )

    def stored(self, row):
        row.refresh_from_db()
        return row.result

    def assert_all_kept(self, row, label=""):
        """``row`` still says everything ``ANSWERS`` said."""
        found = values(self.stored(row))
        self.assertEqual(found.get("note"), [NOTE["value"]], label)
        self.assertEqual(
            sorted(found["topics"][0]["choices"]), ["a", "b"], (label, found)
        )
        self.assertEqual(found.get("mood"), [{"choices": ["x"]}], label)
        self.assertEqual(found.get("marks"), [MARK["value"]], label)


# ---- the dry run ----


class DiffRouteTests(EvolutionCase):
    def test_changes_usage_and_answer_counts(self):
        self.annotator_row(status="labeled", result=ANSWERS)
        self.annotator_row(
            task=self.tasks[1],
            status="draft",
            result=[choice("topics", "b", "c"), NOTE],
        )
        response = self.diff(shrink)
        self.assertEqual(response.status_code, 200, response.content[:800])
        data = response.json()
        self.assertEqual(
            sorted(data),
            [
                "allowed",
                "answers",
                "changes",
                "current_version",
                "has_annotations",
                "usage",
                "usage_complete",
            ],
        )
        self.assertEqual(data["current_version"], 2)
        self.assertIs(data["has_annotations"], True)
        self.assertIs(data["allowed"], True)
        self.assertIs(data["usage_complete"], True)
        self.assertEqual(
            [(c["kind"], c["path"], c["allowed"]) for c in data["changes"]],
            [
                ("question_retired", "questions.note", True),
                ("option_deprecated", "questions.topics.options.b", True),
                ("option_deprecated", "questions.mood.options.x", True),
            ],
        )
        for change in data["changes"]:
            self.assertEqual(
                sorted(change), ["allowed", "kind", "path", "reason", "warning"]
            )
            self.assertEqual(change["reason"], "")
            self.assertTrue(change["warning"])
        self.assertEqual(data["usage"]["topics"], {"a": 1, "b": 2, "c": 1})
        self.assertEqual(data["usage"]["mood"], {"x": 1, "y": 0, "z": 0})
        self.assertEqual(data["usage"]["marks"], {"person": 1, "place": 0})
        self.assertEqual(data["usage"]["quality"], {str(n): 0 for n in range(1, 6)})
        self.assertNotIn("note", data["usage"])
        self.assertEqual(data["answers"]["note"], 2)
        self.assertEqual(data["answers"]["topics"], 2)
        self.assertEqual(data["answers"]["count"], 0)

    def test_the_dry_run_stores_nothing(self):
        self.annotator_row(status="draft", result=ANSWERS)
        before = self.state(), list(ProjectSchemaVersion.objects.values())
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.diff(shrink).status_code, 200)
        self.assertEqual(
            (self.state(), list(ProjectSchemaVersion.objects.values())), before
        )
        self.assertFalse(
            [q for q in queries if q["sql"].startswith(("UPDATE", "INSERT", "DELETE"))]
        )

    def test_without_annotations_everything_is_allowed(self):
        response = self.diff(lambda data: remove_questions(data, "note"))
        data = response.json()
        self.assertIs(data["has_annotations"], False)
        self.assertIs(data["allowed"], True)
        self.assertEqual([c["kind"] for c in data["changes"]], ["question_removed"])
        self.assertEqual(data["answers"]["note"], 0)

    def test_forbidden_changes_are_marked(self):
        self.annotator_row(status="draft", result=ANSWERS)

        def change(data):
            by_name(data)["count"]["max"] = 5
            remove_codes(data, "marks", "person", key="labels")

        data = self.diff(change).json()
        self.assertIs(data["allowed"], False)
        refused = {c["path"]: c["reason"] for c in data["changes"] if not c["allowed"]}
        self.assertEqual(
            sorted(refused),
            ["questions.count.max", "questions.marks.labels.person"],
        )
        self.assertIn("wider", refused["questions.count.max"])

    def test_a_deleted_annotation_no_longer_counts(self):
        row = self.annotator_row(status="draft", result=ANSWERS)
        row.delete()
        self.assertEqual(self.diff(shrink).json()["answers"]["note"], 0)

    def test_answers_of_another_project_are_not_counted(self):
        other = self.made(
            self.create(self.manager, self.body(schema=bigger_form(), title="other"))
        )
        task = Task.objects.filter(project_id=other).first()
        Annotation.objects.create(
            task=task, result=ANSWERS, completed_by=self.annotator
        )
        data = self.diff(shrink).json()
        self.assertIs(data["has_annotations"], False)
        self.assertEqual(data["answers"]["note"], 0)

    def test_counting_stops_when_the_time_is_up(self):
        for task in self.tasks:
            self.annotator_row(task=task, status="draft", result=ANSWERS)
        with mock.patch.object(schema_usage, "CHUNK", 1), mock.patch.object(
            schema_usage, "BUDGET_SECONDS", 0
        ):
            data = self.diff(shrink).json()
        self.assertIs(data["usage_complete"], False)
        # a lower bound: what was read before the time was up
        self.assertEqual(data["answers"]["note"], 1)

    def test_permissions(self):
        self.project.annotators.add(self.annotator, self.reviewer, self.checker)
        for user, code in (
            (self.annotator, 403),
            (self.reviewer, 403),
            (self.checker, 403),
            (self.other_manager, 404),
            (self.other_owner, 404),
        ):
            response = self.diff(user=user)
            self.assertEqual(response.status_code, code, user.email)
            self.assertNotIn("usage", response.json())
        response = self.client_for(None).post(
            DIFF_URL % self.project.pk, {"schema": self.draft()}, format="json"
        )
        self.assertEqual(response.status_code, 401)
        for user in (self.manager, self.owner, self.admin_a, self.superuser):
            self.assertEqual(self.diff(user=user).status_code, 200, user.email)

    def test_an_archived_project_and_a_project_without_questions(self):
        Project.objects.filter(pk=self.project.pk).update(is_archived=True)
        self.assertEqual(self.diff().status_code, 403)
        response = self.diff(user=self.owner, project=self.project_a)
        self.assertEqual(response.status_code, 400, response.content)

    def test_a_new_column_needs_access_to_the_datasets(self):
        def change(data):
            data["fields"].append(
                {"name": "extra", "title": "Extra", "type": "text", "source": "url"}
            )

        self.ds.users.remove(self.manager)
        self.assertEqual(self.diff(change, user=self.manager).status_code, 404)
        self.assertEqual(self.publish(change, user=self.manager).status_code, 404)
        self.assertEqual(self.diff(change, user=self.owner).status_code, 200)

    def test_bad_input(self):
        response = self.diff(expected_version=1)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["current_version"], 2)
        self.assertEqual(self.diff(expected_version=2).status_code, 200)
        for bad in ("2", True, -1):
            self.assertEqual(self.diff(expected_version=bad).status_code, 400, bad)
        response = self.diff(schema={"format": 1})
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.json()["problems"])

        marked = self.draft()
        marked["questions"][0]["retired"] = True
        response = self.diff(marked)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["problems"][0]["code"], "server_managed", response.content
        )
        response = self.client_for(self.owner).get(DIFF_URL % self.project.pk)
        self.assertEqual(response.status_code, 405)

    def test_problems_of_the_merged_form_point_into_the_draft(self):
        self.annotator_row(status="draft", result=ANSWERS)
        # what is kept counts towards the limit of options of a question
        self.evolve(
            lambda d: (
                remove_questions(d, "note"),
                remove_codes(d, "mood", "x"),
            )
        )

        def change(data):
            by_name(data)["mood"]["options"] = codes(*("z%d" % n for n in range(50)))

        data = self.draft(change)
        parse_schema(data)  # the draft itself is fine
        index = [q["name"] for q in data["questions"]].index("mood")
        for send in (self.diff, self.publish):
            response = send(change)
            self.assertEqual(response.status_code, 400, response.content[:500])
            problem = response.json()["problems"][0]
            self.assertEqual(problem["path"], "questions[%d].options" % index, problem)
            self.assertIn("kept", problem["message"])


# ---- publishing ----


class PublishAfterAnnotationsTests(EvolutionCase):
    def test_what_is_removed_is_kept_in_the_schema_and_left_out_of_the_form(self):
        row = self.annotator_row(status="labeled", result=ANSWERS)
        response = self.publish(shrink)
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json(), {"version": 3})
        version = self.active()
        questions = by_name(version.schema_json)
        self.assertTrue(questions["note"]["retired"])
        self.assertEqual(
            [o.get("deprecated", False) for o in questions["topics"]["options"]],
            [False, True, False],
        )
        self.assertNotIn("q_note", version.label_config)
        self.assertNotIn('alias="x"', version.label_config)
        self.assertNotIn('alias="b"', version.label_config)
        self.project.refresh_from_db()
        self.assertEqual(self.project.label_config, version.label_config)
        self.assertEqual(
            version.changes_json,
            [
                {"kind": "question_retired", "path": "questions.note"},
                {"kind": "option_deprecated", "path": "questions.topics.options.b"},
                {"kind": "option_deprecated", "path": "questions.mood.options.x"},
            ],
        )
        # the stored answers are not touched by publishing
        self.assertEqual(self.stored(row), ANSWERS)

    def test_forbidden_changes_answer_409_with_the_list(self):
        self.annotator_row(status="draft", result=ANSWERS)
        before = self.state()

        def change(data):
            by_name(data)["count"]["max"] = 5
            remove_questions(data, "note")

        response = self.publish(change)
        self.assertEqual(response.status_code, 409, response.content)
        data = response.json()
        self.assertEqual(data["current_version"], 2)
        self.assertEqual(
            [(c["path"], c["allowed"]) for c in data["changes"]],
            [("questions.count.max", False)],
        )
        self.assertTrue(data["changes"][0]["reason"])
        self.assertEqual(self.active().version, 2)
        self.assertEqual(self.state(), before)

    def test_a_span_label_that_marks_use_cannot_be_removed(self):
        self.annotator_row(status="draft", result=ANSWERS)

        def change(data):
            remove_codes(data, "marks", "person", key="labels")

        response = self.publish(change)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(
            response.json()["changes"][0]["path"], "questions.marks.labels.person"
        )
        self.evolve(lambda d: remove_codes(d, "marks", "place", key="labels"))

    def test_task_data_is_not_built_again_after_annotations(self):
        self.annotator_row(status="draft", result=ANSWERS)
        before = list(Task.objects.order_by("pk").values_list("data", flat=True))

        def change(data):
            data["fields"][0]["max_display_chars"] = 5

        with CaptureQueriesContext(connection) as queries:
            self.evolve(change)
        self.assertEqual(
            list(Task.objects.order_by("pk").values_list("data", flat=True)), before
        )
        self.assertFalse(
            [q for q in queries if q["sql"].startswith('UPDATE "tasks_task"')]
        )

    def test_the_marks_are_read_after_the_project_and_the_tasks_are_locked(self):
        self.annotator_row(status="draft", result=ANSWERS)
        with CaptureQueriesContext(connection) as queries:
            self.evolve(lambda d: remove_codes(d, "marks", "place", key="labels"))
        sql = [query["sql"] for query in queries]

        def position(predicate):
            return next(i for i, text in enumerate(sql) if predicate(text))

        project = position(
            lambda s: 'FROM "projects_project"' in s and "FOR NO KEY UPDATE" in s
        )
        tasks = position(lambda s: 'FROM "tasks_task"' in s and "FOR UPDATE" in s)
        marks = position(lambda s: '"tasks_annotation"."result"' in s and "@>" in s)
        self.assertLess(project, tasks)
        self.assertLess(tasks, marks)


class RestoreTests(EvolutionCase):
    """A screen that was open while something was removed does not have its answers. Were it put back, a save from
    that screen would be taken to have deleted them: so nothing is put back once there are annotations.
    """

    def put_back(self, data):
        data["questions"].insert(4, copy.deepcopy(by_name(SCHEMA)["note"]))
        by_name(data)["topics"]["options"] = codes("a", "b", "c")
        by_name(data)["mood"]["options"] = codes("x", "y", "z")

    def test_publishing_and_the_dry_run_refuse_it(self):
        row = self.annotator_row(status="draft", result=ANSWERS)
        self.evolve(shrink)
        refused = [
            "questions.note",
            "questions.topics.options.b",
            "questions.mood.options.x",
        ]
        dry = self.diff(self.put_back).json()
        self.assertIs(dry["allowed"], False)
        self.assertEqual(
            sorted(c["path"] for c in dry["changes"] if not c["allowed"]),
            sorted(refused),
        )
        response = self.publish(self.put_back)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(
            sorted(c["path"] for c in response.json()["changes"]), sorted(refused)
        )
        for change in response.json()["changes"]:
            self.assertIn("cannot be put back", change["reason"])
        self.assertEqual(self.active().version, 3)
        # so what a screen opened meanwhile sends still keeps everything
        self.assert_saved(self.patch(row, SHOWN, "labeled"))
        self.assert_all_kept(row)

    def test_without_annotations_it_may_be_put_back(self):
        row = self.annotator_row(status="draft", result=ANSWERS)
        self.evolve(shrink)
        row.delete()
        self.evolve(self.put_back)


# ---- no answer is lost ----


class ScreenTests(EvolutionCase):
    """What the three annotation screens load: ``GET /task/<id>/annotations/``."""

    def shown(self, row, user=None):
        response = self.client_for(user or row.completed_by).get(
            "/task/%d/annotations/" % row.task_id
        )
        self.assertEqual(response.status_code, 200, response.content)
        return {entry["id"]: entry["result"] for entry in response.json()}[row.pk]

    def test_hidden_answers_are_not_sent_to_the_screen(self):
        row = self.annotator_row(status="draft", result=ANSWERS)
        self.assertEqual(self.shown(row), ANSWERS)
        self.evolve(shrink)
        self.assertEqual(self.shown(row), SHOWN)
        self.assertEqual(self.stored(row), ANSWERS)

    def test_a_retired_answer_stored_first_does_not_come_first(self):
        # the annotator's screen saves only when the first item it has is the first it was given
        row = self.annotator_row(status="draft", result=[NOTE] + SHOWN)
        self.evolve(lambda d: remove_questions(d, "note"))
        self.assertEqual(self.shown(row)[0]["from_name"], "q_decision")


class AnnotatorSaveTests(EvolutionCase):
    def row_after_the_change(self, status="draft"):
        row = self.annotator_row(status=status, result=ANSWERS)
        self.evolve(shrink)
        return row

    def test_every_kind_of_save(self):
        row = self.row_after_the_change()
        for status in (None, "draft", "labeled", "labeled"):
            with self.subTest(status=status):
                self.assert_saved(self.patch(row, SHOWN, status), status)
                self.assert_all_kept(row, status)
        # saving again and again does not add anything twice
        self.assertEqual(len(self.stored(row)), len(ANSWERS))

    def test_submitting_without_a_result(self):
        row = self.row_after_the_change()
        self.assert_saved(self.patch(row, None, "labeled"))
        self.assert_all_kept(row)

    def test_skipping_sends_no_result_and_changes_none(self):
        row = self.row_after_the_change()
        self.assert_saved(self.patch(row, None, "skipped"))
        self.assertEqual(self.stored(row), ANSWERS)

    def test_clearing_the_screen_keeps_what_it_did_not_show(self):
        row = self.row_after_the_change()
        self.assert_saved(self.patch(row, []))
        found = values(self.stored(row))
        self.assertEqual(sorted(found), ["mood", "note", "topics"])
        self.assertEqual(found["topics"], [{"choices": ["b"]}])

    def test_a_new_choice_replaces_a_single_choice_and_joins_a_multi_choice(self):
        row = self.row_after_the_change()
        sent = [choice("decision", "keep"), choice("topics", "c"), choice("mood", "y")]
        self.assert_saved(self.patch(row, sent, "draft"))
        found = values(self.stored(row))
        self.assertEqual(found["mood"], [{"choices": ["y"]}])
        self.assertEqual(found["topics"], [{"choices": ["c", "b"]}])
        self.assertEqual(found["note"], [NOTE["value"]])

    def test_a_tab_that_was_open_can_save_a_label_just_deprecated(self):
        row = self.annotator_row(status="draft", result=SHOWN[:1])
        self.evolve(lambda d: remove_codes(d, "marks", "place", key="labels"))
        sent = SHOWN[:1] + [place_mark()]
        self.assert_saved(self.patch(row, sent), "auto save")
        self.assert_saved(self.patch(row, sent, "labeled"), "submit")
        self.assertEqual(values(self.stored(row))["marks"], [place_mark()["value"]])
        # a new tab cannot show it, and saving from there keeps it
        self.assert_saved(self.patch(row, SHOWN[:1], "labeled"), "new tab")
        self.assertEqual(values(self.stored(row))["marks"], [place_mark()["value"]])

    def test_a_tab_that_was_open_can_save_a_question_just_retired(self):
        row = self.row_after_the_change()
        newer = item("note", "textarea", {"text": ["typed in the old tab"]})
        self.assert_saved(self.patch(row, SHOWN[:1] + [newer], "labeled"))
        self.assertEqual(values(self.stored(row))["note"], [newer["value"]])


class ReviewerSaveTests(EvolutionCase):
    def test_the_first_save_takes_them_from_the_annotation(self):
        for status in (None, "draft", "accepted"):
            with self.subTest(status=status):
                # reviews first: they protect the annotation they are of
                Annotation.objects.filter(parent_annotation__isnull=False).delete()
                Annotation.objects.all().delete()
                row = self.review_row()
                Annotation.objects.filter(pk=row.parent_annotation_id).update(
                    result=ANSWERS
                )
                if self.active().version == 2:
                    self.evolve(shrink)
                self.assert_saved(self.patch(row, SHOWN, status))
                self.assert_all_kept(row, status)

    def test_accepting_without_a_result_takes_them_too(self):
        row = self.review_row()
        Annotation.objects.filter(pk=row.parent_annotation_id).update(result=ANSWERS)
        self.evolve(shrink)
        response = self.patch(row, SHOWN, "accepted")
        self.assert_saved(response)
        self.assert_saved(self.patch(row, None, "accepted"))
        self.assert_all_kept(row)

    def test_sending_back_an_untouched_review_without_a_result(self):
        # the empty row is given the hidden answers of the row the screen showed, which keeps them itself
        row = self.review_row()
        parent = row.parent_annotation
        Annotation.objects.filter(pk=parent.pk).update(result=ANSWERS)
        self.evolve(shrink)
        self.assert_saved(self.patch(row, None, "to_be_revised"))
        for holder in (row, parent):
            self.assertEqual(values(self.stored(holder))["note"], [NOTE["value"]])

    def test_a_review_created_by_hand(self):
        row = self.review_row()
        parent = row.parent_annotation
        row.delete()
        Annotation.objects.filter(pk=parent.pk).update(result=ANSWERS)
        self.evolve(shrink)
        response = self.post(
            SHOWN,
            "accepted",
            user=self.reviewer,
            mode="review",
            review_status="accepted",
            parent_annotation=parent.pk,
        )
        self.assert_all_kept(self.assert_saved(response))

    def test_sending_back_leaves_the_annotator_everything(self):
        row = self.review_row()
        parent = row.parent_annotation
        Annotation.objects.filter(pk=parent.pk).update(result=ANSWERS)
        self.evolve(shrink)
        sent = [choice("decision", "drop"), choice("reasons", "spam", "other")]
        self.assert_saved(self.patch(row, sent, "to_be_revised"))
        found = values(self.stored(parent))
        self.assertEqual(found["note"], [NOTE["value"]])
        self.assertEqual(found["mood"], [{"choices": ["x"]}])
        self.assertEqual(found["topics"], [{"choices": ["b"]}])
        self.assertEqual(values(self.stored(row))["note"], [NOTE["value"]])

    def test_sending_back_over_a_row_that_holds_more_keeps_it(self):
        # the reviewer's row was saved without the note while it was asked; the annotator's still has it
        row = self.review_row(status="draft", result=SHOWN[:1])
        parent = row.parent_annotation
        Annotation.objects.filter(pk=parent.pk).update(result=ANSWERS)
        self.evolve(shrink)
        for result in (SHOWN[:1], None):
            with self.subTest(result=result):
                self.assert_saved(self.patch(row, result, "to_be_revised"))
                self.assertEqual(values(self.stored(parent))["note"], [NOTE["value"]])
                # the reviewer had taken it out while it was asked: it does not come back
                self.assertNotIn("note", values(self.stored(row)))

    def test_a_row_with_hidden_answers_only_keeps_its_own_and_gets_the_others(self):
        # the screen is given nothing for this row and loads the annotator's answers instead
        mine = item("note", "textarea", {"text": ["the reviewer's remark"]})
        row = self.review_row(result=[mine])
        Annotation.objects.filter(pk=row.parent_annotation_id).update(result=ANSWERS)
        self.evolve(shrink)
        self.assert_saved(self.patch(row, SHOWN, "accepted"))
        found = values(self.stored(row))
        self.assertEqual(found["note"], [mine["value"]])
        self.assertEqual(found["mood"], [{"choices": ["x"]}])
        self.assertEqual(found["topics"], [{"choices": ["a", "b"]}])

    def test_after_a_revision_the_screen_shows_the_annotation_again(self):
        row = self.review_row(result=SHOWN[:1])
        parent = row.parent_annotation
        Annotation.objects.filter(pk=parent.pk).update(result=ANSWERS)
        task = row.task
        task.revision_loop_count = {"super_check_count": 0, "review_count": 1}
        task.save()
        self.evolve(shrink)
        self.assert_saved(self.patch(row, SHOWN, "accepted"))
        self.assert_all_kept(row)

    def test_an_export_after_the_review_still_says_the_retired_answer(self):
        row = self.review_row()
        Annotation.objects.filter(pk=row.parent_annotation_id).update(result=ANSWERS)
        self.evolve(shrink)
        self.assert_saved(self.patch(row, SHOWN, "accepted"))
        Task.objects.filter(pk=row.task_id).update(
            correct_annotation=row, task_status="reviewed"
        )
        self.project.project_stage = 2
        self.project.save(update_fields=["project_stage"])
        (exported,) = list(iter_rows(self.project))
        self.assertEqual(exported["answers"]["note"], "a remark")
        self.assertEqual(exported["answers"]["topics"], ["a", "b"])
        self.assertEqual(exported["answers"]["mood"], "x")


class SuperCheckerSaveTests(EvolutionCase):
    def rows(self, status="unvalidated", result=()):
        check = self.check_row(status, result)
        review = check.parent_annotation
        for pk in (review.pk, review.parent_annotation_id):
            Annotation.objects.filter(pk=pk).update(result=ANSWERS)
        self.evolve(shrink)
        return check, review

    def test_the_first_save_and_the_validation(self):
        check, review = self.rows()
        self.assert_saved(self.patch(check, SHOWN))
        self.assert_all_kept(check, "auto save")
        self.assert_saved(self.patch(check, SHOWN, "validated"))
        self.assert_all_kept(check, "validated")
        self.assert_all_kept(review, "the review")

    def test_rejecting_leaves_the_reviewer_everything(self):
        check, review = self.rows()
        self.assert_saved(self.patch(check, SHOWN[:1], "rejected"))
        found = values(self.stored(review))
        self.assertEqual(found["note"], [NOTE["value"]])
        self.assertEqual(found["mood"], [{"choices": ["x"]}])


class AdminSaveTests(EvolutionCase):
    def submit(self, row, result):
        self.client.force_login(self.superuser)
        return self.client.post(
            "/admin/tasks/annotation/%d/change/" % row.pk,
            {
                "result": json.dumps(result),
                "task": row.task_id,
                "annotation_status": "labeled",
                "completed_by": row.completed_by_id,
                "lead_time": "0",
                "annotation_type": ANNOTATOR_ANNOTATION,
                "annotation_source": 1,
            },
        )

    def test_the_admin_keeps_what_is_submitted_and_may_delete(self):
        # the admin shows the whole stored result: what is taken out there is meant to go
        def conditional(data):
            by_name(data)["note"]["visible_when"] = {
                "question": "decision",
                "any_of": ["drop"],
            }

        self.evolve(conditional)
        hidden_now = [choice("decision", "keep"), NOTE]
        row = self.annotator_row(status="draft", result=hidden_now)
        self.evolve(lambda d: remove_questions(d, "note"))
        self.assertEqual(self.submit(row, hidden_now).status_code, 302)
        self.assertIn("note", values(self.stored(row)))
        self.assertEqual(self.submit(row, hidden_now[:1]).status_code, 302)
        self.assertNotIn("note", values(self.stored(row)))


class WriteLockOrderTests(EvolutionCase):
    def test_a_save_locks_the_project_then_the_rows_then_reads_the_form(self):
        row = self.annotator_row(status="draft", result=ANSWERS)
        with CaptureQueriesContext(connection) as queries:
            self.assert_saved(self.patch(row, ANSWERS))
        sql = [query["sql"] for query in queries]

        def position(predicate):
            return next(i for i, text in enumerate(sql) if predicate(text))

        project = position(lambda s: "projects_project" in s and "FOR SHARE" in s)
        rows = position(
            lambda s: 'FROM "tasks_annotation"' in s and "FOR NO KEY UPDATE" in s
        )
        form = position(lambda s: 'FROM "projects_projectschemaversion"' in s)
        write = position(lambda s: s.startswith('UPDATE "tasks_annotation"'))
        self.assertLess(project, rows)
        self.assertLess(rows, form)
        self.assertLess(form, write)

    def assert_locked_before_it_writes(self, send, write):
        with CaptureQueriesContext(connection) as queries:
            response = send()
        sql = [query["sql"] for query in queries]
        lock = next(
            i for i, s in enumerate(sql) if "projects_project" in s and "FOR SHARE" in s
        )
        self.assertLess(lock, next(i for i, s in enumerate(sql) if s.startswith(write)))
        return response

    def test_a_first_save_and_a_review_made_by_hand_lock_too(self):
        task = self.assigned(self.tasks[0])
        insert = 'INSERT INTO "tasks_annotation"'
        response = self.assert_locked_before_it_writes(
            lambda: self.post(ANSWERS, "labeled", task=task), insert
        )
        parent = self.assert_saved(response)
        task.refresh_from_db()
        task.review_user = self.reviewer
        task.save()
        response = self.assert_locked_before_it_writes(
            lambda: self.post(
                ANSWERS,
                "accepted",
                user=self.reviewer,
                mode="review",
                review_status="accepted",
                parent_annotation=parent.pk,
            ),
            insert,
        )
        self.assert_saved(response)

    def test_the_admin_locks_too(self):
        row = self.annotator_row(status="draft", result=ANSWERS)
        self.client.force_login(self.superuser)
        response = self.assert_locked_before_it_writes(
            lambda: self.client.post(
                "/admin/tasks/annotation/%d/change/" % row.pk,
                {
                    "result": json.dumps(ANSWERS),
                    "task": row.task_id,
                    "annotation_status": "draft",
                    "completed_by": row.completed_by_id,
                    "lead_time": "0",
                    "annotation_type": ANNOTATOR_ANNOTATION,
                    "annotation_source": 1,
                },
            ),
            'UPDATE "tasks_annotation"',
        )
        self.assertEqual(response.status_code, 302, response.content[:2000])

    def test_a_failed_read_for_the_advice_does_not_lose_the_answer(self):
        # advice (card P8-3) is read inside the transaction of the write
        row = self.annotator_row(status="draft", result=SHOWN)
        read, calls = result_checks.active_schema, []

        def failing(project):
            # the first two reads are of the check and of the hidden answers; the next one is the advice's
            calls.append(None)
            if len(calls) > 1:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT 1/0")
            return read(project)

        with mock.patch.object(result_checks, "active_schema", failing):
            response = self.patch(row, ANSWERS, "labeled")
        self.assertEqual(len(calls), 2)
        self.assert_saved(response)
        self.assertEqual(self.stored(row), ANSWERS)

    def test_a_fixed_type_takes_no_project_lock(self):
        task = Task.objects.create(project_id=self.project_a, data={"text": "t"})
        task.annotation_users.add(self.annotator)
        row = Annotation.objects.create(
            task=task, result=[{"kept": True}], completed_by=self.annotator
        )
        with CaptureQueriesContext(connection) as queries:
            self.assert_saved(self.patch(row, [{"anything": 1}]))
        self.assertFalse(
            [q for q in queries if "FOR SHARE" in q["sql"] or "FOR NO KEY" in q["sql"]]
        )
        self.assertEqual(self.stored(row), [{"anything": 1}])


# ---- a publish and a save at the same moment ----


class ConcurrencyTests(TransactionTestCase):
    """Two real requests on two database connections, one held in the middle of its transaction."""

    make_user = SecurityTestCase.make_user
    client_for = SecurityTestCase.client_for

    def setUp(self):
        super().setUp()
        throttling.store.clear()
        self.addCleanup(throttling.store.clear)
        rate = mock.patch.object(throttling.GlobalUserThrottle, "rate", "1000000/min")
        rate.start()
        self.addCleanup(rate.stop)
        self.org = Organization.objects.create(title="Race Org")
        self.owner = self.make_user("owner@race.test", User.ORGANIZATION_OWNER)
        self.author = self.make_user("author@race.test", User.ANNOTATOR)
        workspace = Workspace.objects.create(
            organization=self.org, workspace_name="race", created_by=self.owner
        )
        self.project = Project.objects.create(
            title="race",
            organization_id=self.org,
            workspace_id=workspace,
            created_by=self.owner,
            project_type="CustomAnnotation",
            project_mode="Annotation",
            project_stage=ANNOTATION_STAGE,
        )
        self.project.annotators.add(self.author)
        publish_schema_version(self.project, bigger_form(), self.owner)
        schema = parse_schema(bigger_form())
        self.task = Task.objects.create(
            project_id=self.project,
            data=task_data_for(schema, {"text": TEXT}, "Bengali", 1),
        )
        self.task.annotation_users.add(self.author)
        self.row = Annotation.objects.create(
            task=self.task,
            completed_by=self.author,
            annotation_status="draft",
            result=[NOTE],
        )
        self.answers = {}
        self.entered, self.release = threading.Event(), threading.Event()
        self.addCleanup(self.release.set)

    def holding(self, function):
        """``function``, but the first call waits for ``release`` before it returns."""

        def held(*args, **kwargs):
            value = function(*args, **kwargs)
            if not self.entered.is_set():
                self.entered.set()
                self.release.wait(30)
            return value

        return held

    def start(self, name, send):
        def run():
            try:
                self.answers[name] = send()
            finally:
                connection.close()

        thread = threading.Thread(target=run)
        thread.start()
        self.addCleanup(thread.join, 30)
        return thread

    def save(self, result):
        return self.client_for(self.author).patch(
            "/annotation/%d/" % self.row.pk,
            {
                "task_id": self.task.pk,
                "lead_time": 1,
                "auto_save": True,
                "result": result,
            },
            format="json",
        )

    def publish(self, change):
        data = draft_of(ProjectSchemaVersion.latest_for(self.project).schema_json)
        change(data)
        return self.client_for(self.owner).post(
            SCHEMA_URL % self.project.pk,
            {"schema": data, "expected_version": 1},
            format="json",
        )

    def test_a_publish_waits_for_a_save_in_flight_and_sees_its_marks(self):
        held = self.holding(result_checks.check_result)
        with mock.patch.object(result_checks, "check_result", held):
            writer = self.start("save", lambda: self.save([place_mark()]))
            self.assertTrue(self.entered.wait(30))
            publisher = self.start(
                "publish",
                lambda: self.publish(
                    lambda d: remove_codes(d, "marks", "place", key="labels")
                ),
            )
            publisher.join(2)
            self.assertTrue(publisher.is_alive(), "the publish did not wait")
            self.release.set()
            writer.join(30)
            publisher.join(30)
        self.assertEqual(self.answers["save"].status_code, 200)
        self.assertEqual(self.answers["publish"].status_code, 409)
        self.assertEqual(ProjectSchemaVersion.latest_for(self.project).version, 1)

    def test_a_save_waits_for_a_publish_and_uses_the_new_form(self):
        original = label_config_source.generate_label_config
        held, calls = self.holding(original), []

        def generate(schema):
            # the first call is the check of the owner's draft, before any lock is taken
            calls.append(None)
            return (original if len(calls) == 1 else held)(schema)

        with mock.patch.object(label_config_source, "generate_label_config", generate):
            publisher = self.start(
                "publish",
                lambda: self.publish(lambda d: remove_questions(d, "note")),
            )
            self.assertTrue(self.entered.wait(30))
            writer = self.start("save", lambda: self.save([choice("decision", "keep")]))
            writer.join(2)
            self.assertTrue(writer.is_alive(), "the save did not wait")
            self.release.set()
            publisher.join(30)
            writer.join(30)
        self.assertEqual(self.answers["publish"].status_code, 201)
        self.assertEqual(self.answers["save"].status_code, 200)
        self.row.refresh_from_db()
        self.assertEqual(sorted(values(self.row.result)), ["decision", "note"])

    def test_two_saves_of_one_task_run_one_after_the_other(self):
        held = self.holding(result_checks.check_result)
        with mock.patch.object(result_checks, "check_result", held):
            first = self.start("first", lambda: self.save([choice("decision", "keep")]))
            self.assertTrue(self.entered.wait(30))
            second = self.start(
                "second", lambda: self.save([choice("decision", "drop")])
            )
            second.join(2)
            self.assertTrue(second.is_alive(), "the second save did not wait")
            self.release.set()
            first.join(30)
            second.join(30)
        self.assertEqual(
            [self.answers[n].status_code for n in ("first", "second")], [200, 200]
        )
        self.row.refresh_from_db()
        self.assertEqual(values(self.row.result)["decision"], [{"choices": ["drop"]}])
