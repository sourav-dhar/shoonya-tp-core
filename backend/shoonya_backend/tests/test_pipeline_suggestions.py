"""P8-1: suggestions beside choice and rating questions (owner decision N3: shown, never pre-selected).

A question may name the field of the form that holds a suggested answer (``suggestion_field``) and, with it, the field
that holds how sure the source was (``suggestion_score_field``). The form itself does not change: a suggestion is read
from the task's data, and no write path puts it into an answer.
"""

import copy
import csv
import io
import json
from types import SimpleNamespace
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase

from dataset.document_records import clean_cell
from dataset.models import DocumentRecord
from hub.export_bundle import _public_form
from projects import custom_export, schema_stats
from projects.annotation_schema import evolution, presets
from projects.annotation_schema.errors import SchemaError
from projects.annotation_schema.generator import generate_label_config
from projects.annotation_schema.spec import canonical_dict, parse_schema, schema_sha256
from projects.annotation_schema.suggestions import matches_answer, suggestion_of
from projects.models import ProjectSchemaVersion
from shoonya_backend import throttling
from tasks.models import Annotation, Prediction, Task

from .test_pipeline_custom_project import CustomProjectCase

#: the hashes of the presets before suggestions existed: a form that uses none keeps its hash
PRESET_HASHES = {
    "compare_two_texts": "4f9b0552af08d66f640ad8c0518c139097925d6354333f64a442554cb9b4a96b",
    "dialect_validation": "a10a825695ff3820f9598050b0298b8ee36f1fbed7950b959694f33caa5e75c4",
    "dialect_writing": "7cfac66f10918bea42a4c8500a839865437d5fcca2c2aaab591e76984ced87eb",
    "entity_spans": "1c34c1133df96b20e229d7cee30cb781c3774e02f73740306213c2c7e34bf207",
    "toxicity": "8c9aa75a9b5a9f9c2265bb9cef33407745e387f21eba09347f2f83b4b1a635b3",
    "translation_correctness": "f62c41d1b82e02d42620d88c8678852ef3d72138f92ed7f77b4c17cba87ac30c",
    "web_text_keep_drop": "8920a34d56c71007e38e19f3f40e3371e49b37d792bf3ed2f38d10e6b3bd610e",
}


def _field(name, kind="metadata", **extra):
    return dict({"name": name, "title": name.title(), "type": kind}, **extra)


def _codes(*codes):
    return [{"code": code, "label": code.title()} for code in codes]


FORM = {
    "format": 1,
    "title": "Suggestions",
    "fields": [
        _field("text", "long_text"),
        _field("guess", source="predicted_label"),
        _field("sure", source="predicted_score"),
        _field("topics_guess"),
        _field("quality_guess"),
    ],
    "questions": [
        {
            "name": "decision",
            "title": "Keep?",
            "type": "single_choice",
            "required": True,
            "options": _codes("keep", "drop"),
        },
        {
            "name": "topics",
            "title": "Topics",
            "type": "multi_choice",
            "options": _codes("news", "sport", "law"),
        },
        {
            "name": "quality",
            "title": "Quality",
            "type": "rating",
            "max": 5,
            "scale_labels": {"5": "Excellent"},
        },
        {"name": "note", "title": "Comment", "type": "text"},
    ],
}
SOURCES = {
    "decision": ("guess", "sure"),
    "topics": ("topics_guess", None),
    "quality": ("quality_guess", "sure"),
}


def form(sources=SOURCES):
    data = copy.deepcopy(FORM)
    for question in data["questions"]:
        field, score = sources.get(question["name"], (None, None))
        if field:
            question["suggestion_field"] = field
        if score:
            question["suggestion_score_field"] = score
    return data


def question_of(schema, name):
    return next(q for q in schema.questions if q.name == name)


def read(name, value, score=None, offered_only=False, schema=None):
    schema = schema or parse_schema(form())
    question = question_of(schema, name)
    data = {"f_" + question.suggestion_field: value}
    if score is not None:
        data["f_" + question.suggestion_score_field] = score
    return suggestion_of(question, data, offered_only=offered_only)


class SpecTests(SimpleTestCase):
    def test_forms_without_suggestions_keep_their_hash(self):
        self.assertEqual(
            {i: schema_sha256(presets.preset_schema(i)) for i in presets.preset_ids()},
            PRESET_HASHES,
        )
        for question in canonical_dict(parse_schema(FORM))["questions"]:
            self.assertNotIn("suggestion_field", question)
            self.assertNotIn("suggestion_score_field", question)

    def test_the_keys_are_stored_and_read_back(self):
        parsed = parse_schema(form())
        stored = canonical_dict(parsed)
        decision, topics, quality, note = stored["questions"]
        self.assertEqual(decision["suggestion_field"], "guess")
        self.assertEqual(decision["suggestion_score_field"], "sure")
        self.assertEqual(topics["suggestion_field"], "topics_guess")
        self.assertNotIn("suggestion_score_field", topics)
        self.assertEqual(quality["suggestion_field"], "quality_guess")
        self.assertNotIn("suggestion_field", note)
        self.assertEqual(parse_schema(stored, server_managed=True), parsed)
        self.assertNotEqual(schema_sha256(parsed), schema_sha256(parse_schema(FORM)))

    def test_null_is_the_same_as_left_out(self):
        data = copy.deepcopy(FORM)
        data["questions"][0]["suggestion_field"] = None
        data["questions"][0]["suggestion_score_field"] = None
        self.assertEqual(
            schema_sha256(parse_schema(data)), schema_sha256(parse_schema(FORM))
        )

    def problems(self, position, **extra):
        data = copy.deepcopy(FORM)
        data["questions"][position].update(extra)
        with self.assertRaises(SchemaError) as caught:
            parse_schema(data)
        return {(p.path, p.code) for p in caught.exception.problems}

    def test_what_is_refused(self):
        at = "questions[0]."
        self.assertEqual(
            self.problems(0, suggestion_field="nowhere"),
            {(at + "suggestion_field", "unknown_reference")},
        )
        self.assertEqual(
            self.problems(0, suggestion_field=["guess"]),
            {(at + "suggestion_field", "wrong_type")},
        )
        self.assertEqual(
            self.problems(
                0, suggestion_field="guess", suggestion_score_field="nowhere"
            ),
            {(at + "suggestion_score_field", "unknown_reference")},
        )
        self.assertEqual(
            self.problems(0, suggestion_score_field="sure"),
            {(at + "suggestion_score_field", "bad_reference")},
        )
        # a comment has no codes to suggest
        self.assertEqual(
            self.problems(3, suggestion_field="guess"),
            {("questions[3].suggestion_field", "wrong_type_key")},
        )

    def test_the_form_on_the_screen_is_the_same(self):
        with_them = generate_label_config(parse_schema(form()))
        self.assertEqual(with_them, generate_label_config(parse_schema(FORM)))


class ReadingTests(SimpleTestCase):
    def check(self, name, value, expected, ignored=0, **kwargs):
        found = read(name, value, **kwargs)
        self.assertEqual((found.value, found.ignored), (expected, ignored), repr(value))

    def test_one_choice(self):
        self.check("decision", "drop", "drop")
        self.check("decision", " keep\n", "keep")
        self.check("decision", "", None)
        self.check("decision", "   ", None)
        # codes, not labels and not another spelling
        for unknown in ("Drop", "maybe", "keep;drop", '["keep"]', "kee [truncated]"):
            self.check("decision", unknown, None, ignored=1)

    def test_a_task_without_the_value(self):
        question = question_of(parse_schema(form()), "decision")
        for data in ({}, {"f_guess": None}, {"f_guess": 7}, None):
            found = suggestion_of(question, data)
            self.assertEqual(
                (found.value, found.score, found.ignored), (None, None, 0), data
            )

    def test_a_question_without_a_suggestion_field(self):
        question = question_of(parse_schema(FORM), "decision")
        self.assertIsNone(suggestion_of(question, {"f_guess": "drop"}))

    def test_several_choices(self):
        self.check("topics", '["law","news"]', ["news", "law"])
        self.check("topics", "sport; news", ["news", "sport"])
        self.check("topics", "sport", ["sport"])
        self.check("topics", "news;news", ["news"])
        self.check("topics", "[]", None)
        self.check("topics", ";", None)
        self.check("topics", '["news","art",3]', ["news"], ignored=2)
        self.check("topics", "art;food", None, ignored=2)
        self.check("topics", '["news"', None, ignored=1)
        self.check("topics", "[" * 100000, None, ignored=1)

    def test_more_or_fewer_choices_than_the_question_takes(self):
        data = form()
        data["questions"][1].update(min_selected=2, max_selected=2)
        schema = parse_schema(data)
        # such a suggestion could never be the answer: nothing of it is used, and every value of it is counted
        self.check("topics", "news;law", ["news", "law"], schema=schema)
        self.check("topics", "news", None, ignored=1, schema=schema)
        self.check("topics", "news;sport;law", None, ignored=3, schema=schema)
        self.check("topics", "news;art", None, ignored=2, schema=schema)
        self.check("topics", "", None, schema=schema)

    def test_a_list_column_as_an_import_stores_it(self):
        stored, _ = clean_cell(["sport", "news"])
        self.check("topics", stored, ["news", "sport"])

    def test_a_rating(self):
        self.check("quality", "4", 4)
        self.check("quality", "4.0", 4)
        for unknown in ("4.5", "0", "6", "-1", "four", "true", "nan", "inf", "1_0"):
            self.check("quality", unknown, None, ignored=1)

    def test_the_score(self):
        for text, expected in (
            ("0.93", 0.93),
            ("1", 1.0),
            (" 9e-1 ", 0.9),
            ("-2.5", -2.5),
            ("high", None),
            ("nan", None),
            ("inf", None),
            ("1e999", None),
            ("1_0", None),
            ("", None),
        ):
            found = read("decision", "drop", score=text)
            self.assertEqual((found.value, found.score), ("drop", expected), text)
        # no suggestion, no score
        self.assertIsNone(read("decision", "maybe", score="0.9").score)

    def test_a_deprecated_option_is_not_offered_but_still_compares(self):
        schema = parse_schema(form())
        stored = canonical_dict(schema)
        stored["questions"][0]["options"].append(
            {"code": "old", "label": "Old", "deprecated": True}
        )
        schema = parse_schema(stored, server_managed=True)
        self.check("decision", "old", "old", schema=schema)
        self.check("decision", "old", None, ignored=1, schema=schema, offered_only=True)

    def test_whether_the_answer_is_the_suggestion(self):
        schema = parse_schema(form())
        decision, topics, quality = schema.questions[:3]
        for question, answer, value, expected in (
            (decision, "drop", "drop", True),
            (decision, "keep", "drop", False),
            (decision, None, "drop", None),
            (decision, "drop", None, None),
            (topics, ["news", "law"], ["news", "law"], True),
            (topics, ["news"], ["news", "law"], False),
            (topics, [], ["news"], False),
            (topics, None, ["news"], None),
            (quality, 4, 4, True),
            (quality, 3, 4, False),
        ):
            self.assertIs(
                matches_answer(question, answer, value), expected, (answer, value)
            )


class EvolutionTests(SimpleTestCase):
    def changes(self, before, after, annotated):
        found = evolution.diff(
            parse_schema(before), parse_schema(after), annotated, set()
        )
        return {(c.path, c.allowed) for c in found}

    def test_free_before_the_first_annotation(self):
        other = form(dict(SOURCES, decision=("topics_guess", "quality_guess")))
        for before, after in ((FORM, form()), (form(), FORM), (form(), other)):
            self.assertTrue(
                all(allowed for _, allowed in self.changes(before, after, False))
            )

    def test_the_source_of_a_suggestion_is_fixed_once_there_are_answers(self):
        # the download says for every answer whether it is the suggestion: it has to be the one that was shown
        decision = {"decision": SOURCES["decision"]}
        for before, after in (
            (FORM, form(decision)),
            (form(decision), FORM),
            (form(decision), form({"decision": ("topics_guess", "sure")})),
        ):
            self.assertIn(
                ("questions.decision.suggestion_field", False),
                self.changes(before, after, True),
            )
        self.assertEqual(
            self.changes(
                form(decision), form({"decision": ("guess", "quality_guess")}), True
            ),
            {("questions.decision.suggestion_score_field", False)},
        )

    #: changes that alter what a column says, with the path refused for each
    READING = (
        (
            0,
            lambda q: q["options"].append({"code": "maybe", "label": "Maybe"}),
            "decision.options.maybe",
        ),
        (1, lambda q: q["options"].pop(), "topics.options.law"),
        (1, lambda q: q.update(min_selected=1), "topics.min_selected"),
        (1, lambda q: q.update(max_selected=2), "topics.max_selected"),
        (2, lambda q: q.update(max=10), "quality.max"),
        (2, lambda q: q.update(min=0), "quality.min"),
    )

    def test_how_a_column_is_read_is_fixed_once_there_are_answers(self):
        # an earlier answer would be compared with a suggestion its annotator was never shown
        for position, change, path in self.READING:
            after = form()
            change(after["questions"][position])
            self.assertEqual(
                self.changes(form(), after, True), {("questions." + path, False)}, path
            )
            self.assertEqual(
                {ok for _, ok in self.changes(form(), after, False)}, {True}, path
            )
            # without a suggestion the same change is as free as it was
            plain = copy.deepcopy(FORM)
            change(plain["questions"][position])
            self.assertEqual(
                {ok for _, ok in self.changes(FORM, plain, True)}, {True}, path
            )

    def test_a_limit_of_several_choices_is_fixed_in_both_directions(self):
        before = form()
        before["questions"][1].update(min_selected=1, max_selected=2)
        self.assertEqual(
            self.changes(before, form(), True),
            {
                ("questions.topics.min_selected", False),
                ("questions.topics.max_selected", False),
            },
        )

    def test_other_changes_of_such_a_question_are_allowed(self):
        after = form()
        after["questions"][0]["title"] = "Keep it?"
        after["questions"][0]["options"][0]["label"] = "Keep it"
        after["questions"][0]["options"].reverse()
        self.assertEqual({ok for _, ok in self.changes(form(), after, True)}, {True})

    def test_a_new_question_may_have_one_and_a_retired_one_keeps_it(self):
        after = form()
        after["questions"].pop(0)
        after["questions"].append(
            {
                "name": "again",
                "title": "Keep?",
                "type": "single_choice",
                "options": _codes("keep", "drop"),
                "suggestion_field": "guess",
            }
        )
        stored = evolution.apply(parse_schema(form()), parse_schema(after), True, set())
        kept = question_of(stored, "decision")
        self.assertTrue(kept.retired)
        self.assertEqual(kept.suggestion_field, "guess")
        self.assertEqual(question_of(stored, "again").suggestion_field, "guess")


class PublishedFormTests(SimpleTestCase):
    """The ``schema.json`` of a Hugging Face export."""

    def published(self, left_out=()):
        schema = parse_schema(form())
        version = SimpleNamespace(version=1, parsed=lambda: schema)
        fields = [f for f in schema.fields if f.name not in left_out]
        out = _public_form(version, fields, schema.questions, lambda v: v, False)
        return {q["name"]: q for q in out["questions"]}

    def test_a_field_that_stays_here_is_not_named(self):
        everything = self.published()
        self.assertEqual(everything["decision"]["suggestion_field"], "guess")
        without_score = self.published(left_out=("sure",))["decision"]
        self.assertEqual(without_score["suggestion_field"], "guess")
        self.assertNotIn("suggestion_score_field", without_score)
        without_guess = self.published(left_out=("guess",))["decision"]
        self.assertNotIn("suggestion_field", without_guess)
        self.assertNotIn("suggestion_score_field", without_guess)


RECORDS = (
    # everything usable
    {
        "predicted_label": "drop",
        "predicted_score": 0.93,
        "topics_guess": '["news","law"]',
        "quality_guess": 4,
    },
    # nothing usable
    {
        "predicted_label": "maybe",
        "predicted_score": 0.5,
        "topics_guess": "art;sport",
        "quality_guess": 4.5,
    },
    # nothing at all
    {},
)


class SuggestionCase(CustomProjectCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        for record, values in zip(self.records, RECORDS):
            record.fields_json = dict(values, text="a document")
            record.save()

    def make(self, schema=None):
        project = self.made(
            self.create(self.manager, self.body(schema=schema or form()))
        )
        project.is_published = True
        project.save(update_fields=["is_published"])
        project.annotators.add(self.annotator)
        by_record = {
            t.input_data_id: t for t in Task.objects.filter(project_id=project)
        }
        return project, [by_record[r.pk] for r in self.records]

    def get(self, url, user=None, status=200):
        throttling.store.clear()
        response = self.client_for(user or self.owner).get(url)
        self.assertEqual(response.status_code, status, response.content[:600])
        return response

    def answer(self, task, decision, topics=(), quality=None):
        def item(name, codes):
            return {
                "id": "id_" + name,
                "from_name": "q_" + name,
                "to_name": "f_text",
                "type": "choices",
                "value": {"choices": list(codes)},
            }

        result = [item("decision", [decision])]
        if topics:
            result.append(item("topics", topics))
        if quality:
            result.append(item("quality", [str(quality)]))
        annotation = Annotation.objects.create(
            task=task,
            completed_by=self.annotator,
            result=result,
            annotation_status="labeled",
        )
        task.correct_annotation = annotation
        task.task_status = "annotated"
        task.save()
        return annotation


class RouteTests(SuggestionCase):
    url = "/task/%d/suggestions/"

    def test_an_annotator_reads_the_suggestions_of_a_task(self):
        project, tasks = self.make()
        data = self.get(self.url % tasks[0].pk, self.annotator).json()
        self.assertEqual(
            data,
            {
                "schema_version": 1,
                "ignored": 0,
                "suggestions": {
                    "decision": {
                        "value": "drop",
                        "labels": ["Drop"],
                        "score": 0.93,
                        "field": "guess",
                        "column": "predicted_label",
                    },
                    "topics": {
                        "value": ["news", "law"],
                        "labels": ["News", "Law"],
                        "score": None,
                        "field": "topics_guess",
                        "column": "topics_guess",
                    },
                    "quality": {
                        "value": 4,
                        "labels": ["4"],
                        "score": 0.93,
                        "field": "quality_guess",
                        "column": "quality_guess",
                    },
                },
            },
        )

    def test_unknown_codes_are_left_out_and_counted(self):
        project, tasks = self.make()
        data = self.get(self.url % tasks[1].pk).json()
        self.assertEqual(data["ignored"], 3)  # "maybe", "art" and 4.5
        self.assertEqual(list(data["suggestions"]), ["topics"])
        self.assertEqual(data["suggestions"]["topics"]["value"], ["sport"])
        empty = self.get(self.url % tasks[2].pk).json()
        self.assertEqual((empty["suggestions"], empty["ignored"]), ({}, 0))

    def test_reading_writes_nothing_and_no_answer_is_filled_in(self):
        project, tasks = self.make()
        data = dict(tasks[0].data)
        before = (Annotation.objects.count(), Prediction.objects.count())
        self.get(self.url % tasks[0].pk, self.annotator)
        self.assertEqual(
            (Annotation.objects.count(), Prediction.objects.count()), before
        )
        self.assertFalse(Annotation.objects.filter(task__project_id=project).exists())
        tasks[0].refresh_from_db()
        self.assertEqual(tasks[0].data, data)

    def test_who_cannot_read_them(self):
        project, tasks = self.make()
        url = self.url % tasks[0].pk
        throttling.store.clear()
        self.assertEqual(self.client_for(None).get(url).status_code, 401)
        self.get(url, self.other_owner, status=404)
        self.get(self.url % 999999, status=404)

    def test_a_project_without_custom_questions(self):
        self.get(self.url % self.task_a.pk, status=404)


class DownloadTests(SuggestionCase):
    def rows(self, project):
        return {row["record_id"]: row for row in custom_export.iter_rows(project)}

    def test_each_row_says_whether_the_answer_is_the_suggestion(self):
        project, tasks = self.make()
        first = self.answer(tasks[0], "drop", topics=("news",), quality=4)
        self.answer(tasks[1], "keep", topics=("sport",))
        stored = copy.deepcopy(first.result)
        rows = self.rows(project)
        self.assertEqual(
            rows[self.records[0].pk]["suggestions"],
            {
                "decision": {
                    "value": "drop",
                    "score": 0.93,
                    "matches_answer": True,
                    "ignored": 0,
                },
                "topics": {
                    "value": ["news", "law"],
                    "score": None,
                    "matches_answer": False,
                    "ignored": 0,
                },
                "quality": {
                    "value": 4,
                    "score": 0.93,
                    "matches_answer": True,
                    "ignored": 0,
                },
            },
        )
        self.assertEqual(
            rows[self.records[1].pk]["suggestions"],
            {
                "decision": {
                    "value": None,
                    "score": None,
                    "matches_answer": None,
                    "ignored": 1,
                },
                "topics": {
                    "value": ["sport"],
                    "score": None,
                    "matches_answer": True,
                    "ignored": 1,
                },
                "quality": {
                    "value": None,
                    "score": None,
                    "matches_answer": None,
                    "ignored": 1,
                },
            },
        )
        first.refresh_from_db()
        self.assertEqual(first.result, stored)

    def test_csv_has_the_columns(self):
        project, tasks = self.make()
        self.answer(tasks[0], "drop", topics=("news", "law"))
        schema = ProjectSchemaVersion.latest_for(project).parsed()
        out = io.StringIO()
        custom_export.write_csv(custom_export.iter_rows(project), out, schema)
        row = next(csv.DictReader(io.StringIO(out.getvalue())))
        self.assertEqual(row["suggestions.decision"], "drop")
        self.assertEqual(row["suggestion_scores.decision"], "0.93")
        self.assertEqual(row["suggestion_matches.decision"], "true")
        self.assertEqual(row["suggestions_ignored.decision"], "0")
        self.assertEqual(row["suggestions.topics"], "news;law")
        self.assertEqual(row["suggestion_matches.topics"], "true")
        self.assertEqual(row["suggestion_matches.quality"], "")
        self.assertNotIn("suggestions.note", row)

    def test_a_form_without_suggestions_downloads_as_before(self):
        project, tasks = self.make(schema=copy.deepcopy(FORM))
        self.answer(tasks[0], "drop")
        self.assertNotIn("suggestions", self.rows(project)[self.records[0].pk])
        schema = ProjectSchemaVersion.latest_for(project).parsed()
        self.assertFalse(
            [c for c in custom_export.csv_columns(schema) if c.startswith("suggestion")]
        )

    def test_the_export_into_the_dataset_holds_answers_only(self):
        project, tasks = self.make()
        self.answer(tasks[0], "keep")
        custom_export.export_in_place(project)
        entry = DocumentRecord.objects.get(pk=self.records[0].pk).answers_json[
            "p%d" % project.pk
        ]
        self.assertEqual(
            sorted(entry), ["answers", "exported_at", "schema_version", "stage"]
        )
        self.assertEqual(entry["answers"]["decision"], "keep")
        self.assertIsNone(entry["answers"]["quality"])


class StatsTests(SuggestionCase):
    def stats(self, project):
        cache.clear()
        data = self.get("/projects/%d/schema/stats/" % project.pk).json()
        self.assertTrue(data["complete"])
        return {q["name"]: q for q in data["questions"]}

    def test_the_owner_sees_how_many_values_are_ignored_before_anyone_answers(self):
        project, _ = self.make()
        found = self.stats(project)
        self.assertEqual(found["decision"]["suggestions"], {"tasks": 1, "ignored": 1})
        self.assertEqual(found["topics"]["suggestions"], {"tasks": 2, "ignored": 1})
        self.assertEqual(found["quality"]["suggestions"], {"tasks": 1, "ignored": 1})
        self.assertNotIn("suggestions", found["note"])

    def test_a_form_without_suggestions_has_no_counts(self):
        project, _ = self.make(schema=copy.deepcopy(FORM))
        for question in self.stats(project).values():
            self.assertNotIn("suggestions", question)


class GoneTests(SuggestionCase):
    """What is no longer in the form is not on the screen and not counted; the answers keep their comparison."""

    def stats(self, project):
        cache.clear()
        data = self.get("/projects/%d/schema/stats/" % project.pk).json()
        return {q["name"]: q for q in data["questions"]}

    def next_version(self, project, schema):
        ProjectSchemaVersion.from_schema(
            project, 2, schema, "<View/>", server_managed=True
        ).save()

    def test_a_retired_question(self):
        project, tasks = self.make()
        self.answer(tasks[0], "drop")
        stored = form()
        stored["questions"][0]["retired"] = True
        self.next_version(project, stored)
        data = self.get("/task/%d/suggestions/" % tasks[0].pk).json()
        self.assertEqual(sorted(data["suggestions"]), ["quality", "topics"])
        second = self.get("/task/%d/suggestions/" % tasks[1].pk).json()
        self.assertEqual(second["ignored"], 2)  # "art" and 4.5, no longer "maybe"
        self.assertNotIn("suggestions", self.stats(project)["decision"])
        row = next(custom_export.iter_rows(project))
        self.assertIs(row["suggestions"]["decision"]["matches_answer"], True)

    def test_a_deprecated_option(self):
        # no publish makes one for such a question, so the version is stored directly
        project, tasks = self.make()
        self.answer(tasks[0], "drop")
        stored = form()
        stored["questions"][0]["options"][1]["deprecated"] = True
        stored["questions"][0]["options"].append({"code": "bin", "label": "Bin"})
        self.next_version(project, stored)
        data = self.get("/task/%d/suggestions/" % tasks[0].pk).json()
        self.assertNotIn("decision", data["suggestions"])
        self.assertEqual(data["ignored"], 1)
        self.assertEqual(
            self.stats(project)["decision"]["suggestions"], {"tasks": 0, "ignored": 2}
        )
        row = next(custom_export.iter_rows(project))
        self.assertIs(row["suggestions"]["decision"]["matches_answer"], True)

    def test_counting_that_runs_out_of_time_says_so(self):
        project, _ = self.make()
        with mock.patch.object(schema_stats, "BUDGET_SECONDS", 0):
            cache.clear()
            data = self.get("/projects/%d/schema/stats/" % project.pk).json()
        self.assertFalse(data["complete"])
        counted = {q["name"]: q for q in data["questions"]}["topics"]["suggestions"]
        self.assertEqual(counted, {"tasks": 1, "ignored": 0})  # the first task only


class PublishTests(SuggestionCase):
    def publish(self, project, schema, expected=1):
        throttling.store.clear()
        return self.client_for(self.owner).post(
            "/projects/%d/schema/" % project.pk,
            {"schema": schema, "expected_version": expected},
            format="json",
        )

    def test_a_live_form(self):
        project, tasks = self.make(schema=copy.deepcopy(FORM))
        response = self.publish(project, form())
        self.assertEqual(response.status_code, 201, response.content[:600])
        url = "/task/%d/suggestions/" % tasks[0].pk
        self.assertEqual(
            self.get(url).json()["suggestions"]["decision"]["value"], "drop"
        )
        self.answer(tasks[0], "drop")
        more = form()
        more["questions"][0]["options"].append({"code": "maybe", "label": "Maybe"})
        response = self.publish(project, more, expected=2)
        self.assertEqual(response.status_code, 409, response.content[:600])
        row = next(custom_export.iter_rows(project))
        self.assertIs(row["suggestions"]["decision"]["matches_answer"], True)
        response = self.publish(project, copy.deepcopy(FORM), expected=2)
        self.assertEqual(response.status_code, 409, response.content[:600])
        refused = {c["path"] for c in response.json()["changes"] if not c["allowed"]}
        self.assertIn("questions.decision.suggestion_field", refused)
        self.assertEqual(ProjectSchemaVersion.latest_for(project).version, 2)
