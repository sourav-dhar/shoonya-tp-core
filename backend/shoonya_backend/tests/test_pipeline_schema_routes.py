"""P1-4b: the schema routes the question builder needs (design spec B.5, B.13, B.14).

Who reaches what (every other organisation gets 404 for an object of ours; unauthenticated callers 401):

  route                                     who
  ----------------------------------------  --------------------------------------------------------------------------
  GET  /projects/schema/presets/            organisation owner, Admin, workspace manager, superuser; others 403
  POST /projects/schema/preview/            the same; a named dataset must be in ``visible_datasets`` (else 404) and a
                                            named record must be a record of it; 30/min per user
  GET  /data/instances/<id>/columns/        dataset readers as ``DatasetInstancePermission``: manager added to it (or
                                            public to managers), organisation owner, superuser
  GET  /projects/<id>/schema/               members who may see the project; only editors get history, author and
                                            ``has_annotations``, everybody else only the active version and schema
  POST /projects/<id>/schema/               ``can_edit_project`` and not archived; 10/min per user

No body is parsed when it is over 64 KiB; JSON nested over 20 levels is refused.
"""

import copy
import json
from unittest import mock

from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from dataset.models import DatasetInstance, DocumentRecord, SentenceText
from projects.annotation_schema import presets
from projects.annotation_schema.generator import generate_label_config
from projects.annotation_schema.spec import canonical_dict, parse_schema, schema_sha256
from projects.annotation_schema.task_data import task_data_for
from projects.label_config_source import publish_schema_version, served_label_config
from projects.models import Project, ProjectSchemaVersion
from shoonya_backend import throttling
from tasks.models import Annotation, Task
from users.models import User

from .test_pipeline_custom_project import CustomProjectCase, HYPERTEXT, PRESET

#: the card's limits, as literals: changing the constants in ``body.py`` must fail these tests
MAX_BODY_BYTES = 64 * 1024
MAX_DEPTH = 20

PRESETS_URL = "/projects/schema/presets/"
PREVIEW_URL = "/projects/schema/preview/"
COLUMNS_URL = "/data/instances/%d/columns/"
SCHEMA_URL = "/projects/%d/schema/"
PRESET_IDS = [
    "dialect_validation",
    "entity_spans",
    "toxicity",
    "translation_correctness",
    "web_text_keep_drop",
]


def keep_drop():
    return presets.preset_json(PRESET)


def with_question_title(schema, title):
    schema = copy.deepcopy(schema)
    schema["questions"][0]["title"] = title
    return schema


def with_field(schema, name="extra", source="secret_note"):
    schema = copy.deepcopy(schema)
    schema["fields"].append(
        {"name": name, "title": "Extra", "type": "text", "source": source}
    )
    return schema


def nested(depth):
    """A body with ``depth`` levels of containers: the outer object is level 1."""
    return b'{"schema":' + b"[" * (depth - 1) + b"]" * (depth - 1) + b"}"


class SchemaRoutesCase(CustomProjectCase):
    def setUp(self):
        super().setUp()
        self.superuser_a = self.superuser
        # the dataset of another organisation, with values that must never be shown to organisation A
        self.ds_b = DatasetInstance.objects.create(
            instance_name="B data",
            organisation_id=self.other_org,
            dataset_type="DocumentRecord",
        )
        self.ds_b.users.add(self.manager_b)
        self.record_b = DocumentRecord.objects.create(
            instance_id=self.ds_b,
            language="Bengali",
            fields_json={"text": "org B dataset secret", "url": "https://b.test/x"},
        )

    def make_project(self, preset=PRESET, **extra):
        response = self.create(self.owner, self.body(preset=preset, **extra))
        self.assertEqual(response.status_code, 201, response.content)
        return Project.objects.get(pk=response.data["id"])

    def post_json(self, user, url, data):
        return self.client_for(user).post(url, data, format="json")

    def post_raw(self, user, url, raw, content_type="application/json"):
        return self.client_for(user).generic(
            "POST", url, raw, content_type=content_type
        )

    def publish(self, user, project, schema, expected=1, **extra):
        data = {"schema": schema, "expected_version": expected}
        data.update(extra)
        return self.post_json(user, SCHEMA_URL % project.pk, data)

    def versions(self, project):
        return list(
            ProjectSchemaVersion.objects.filter(project=project)
            .order_by("version")
            .values_list("version", flat=True)
        )


class PresetRouteTests(SchemaRoutesCase):
    def test_lists_the_five_presets_with_their_schemas(self):
        response = self.client_for(self.owner).get(PRESETS_URL)
        self.assertEqual(response.status_code, 200, response.content)
        rows = response.json()
        self.assertEqual([row["id"] for row in rows], PRESET_IDS)
        for row in rows:
            self.assertEqual(sorted(row), ["description", "id", "schema", "title"])
            self.assertEqual(row["schema"], presets.preset_json(row["id"]))
            parsed = presets.preset_schema(row["id"])
            self.assertEqual(row["title"], parsed.title)
            self.assertEqual(row["description"], parsed.instructions)

    def test_roles_matrix(self):
        expected = [
            (self.annotator, 403),
            (self.reviewer, 403),
            (self.checker, 403),
            (self.outsider, 403),
            (self.annotator_b, 403),
            (self.manager, 200),
            (self.other_manager, 200),
            (self.owner, 200),
            (self.admin_a, 200),
            (self.superuser_a, 200),
            (self.other_owner, 200),
            (None, 401),
        ]
        for user, code in expected:
            response = self.client_for(user).get(PRESETS_URL)
            self.assertEqual(response.status_code, code, getattr(user, "email", None))
            if code != 200:
                self.assertNotIn("questions", response.content.decode())

    def test_a_superuser_may_whatever_their_role(self):
        root = self.make_user("root2@a.test", User.ANNOTATOR, is_superuser=True)
        self.assertEqual(self.client_for(root).get(PRESETS_URL).status_code, 200)

    def test_only_get(self):
        self.assertEqual(self.post_json(self.owner, PRESETS_URL, {}).status_code, 405)


class PreviewRouteTests(SchemaRoutesCase):
    def preview(self, user=None, **data):
        data.setdefault("schema", keep_drop())
        return self.post_json(user or self.owner, PREVIEW_URL, data)

    def test_preview_returns_generated_config_and_task_data(self):
        parsed = parse_schema(keep_drop())
        record = self.records[1]
        response = self.preview(dataset_instance_id=self.ds.pk, record_id=record.pk)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            response.json(),
            {
                "label_config": generate_label_config(parsed),
                "task_data": task_data_for(
                    parsed, record.fields_json, record.language, record.pk
                ),
                "problems": [],
            },
        )
        self.assertNotIn("never shown to annotators", response.content.decode())

    def test_without_a_record_id_the_first_record_of_the_dataset_is_shown(self):
        response = self.preview(dataset_instance_id=self.ds.pk)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["task_data"]["record_id"], self.records[0].pk)

    def test_withdrawn_records_are_not_shown(self):
        DocumentRecord.objects.filter(pk=self.records[0].pk).update(
            withdrawn_at="2026-01-01T00:00:00Z"
        )
        response = self.preview(dataset_instance_id=self.ds.pk)
        self.assertEqual(response.json()["task_data"]["record_id"], self.records[1].pk)
        response = self.preview(
            dataset_instance_id=self.ds.pk, record_id=self.records[0].pk
        )
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("document number 0", response.content.decode())

    def test_an_empty_dataset_gives_empty_values(self):
        empty = DatasetInstance.objects.create(
            instance_name="empty",
            organisation_id=self.org,
            dataset_type="DocumentRecord",
        )
        response = self.preview(dataset_instance_id=empty.pk)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            response.json()["task_data"],
            task_data_for(parse_schema(keep_drop()), {}, "", None),
        )

    def test_sample_fields_and_no_data(self):
        parsed = parse_schema(keep_drop())
        sample = {"text": "a sample", "url": 7, "unused": "x"}
        response = self.preview(sample_fields=sample)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            response.json()["task_data"], task_data_for(parsed, sample, "", None)
        )
        response = self.preview()
        self.assertEqual(
            response.json()["task_data"], task_data_for(parsed, {}, "", None)
        )

    def test_sample_fields_must_be_an_object_and_not_both_sources(self):
        for bad in (["a"], "text", 3, True, [], "", 0, False):
            response = self.preview(sample_fields=bad)
            self.assertEqual(response.status_code, 400, bad)
        response = self.preview(
            dataset_instance_id=self.ds.pk, sample_fields={"text": "x"}
        )
        self.assertEqual(response.status_code, 400)
        response = self.preview(record_id=self.records[0].pk)
        self.assertEqual(response.status_code, 400)

    def test_preview_refuses_a_foreign_dataset_without_leaking(self):
        for user in (self.owner, self.manager, self.admin_a):
            for data in (
                {"dataset_instance_id": self.ds_b.pk},
                {"dataset_instance_id": str(self.ds_b.pk)},
                {"dataset_instance_id": self.ds_b.pk, "record_id": self.record_b.pk},
                # a record of organisation B named under a dataset of our own
                {"dataset_instance_id": self.ds.pk, "record_id": self.record_b.pk},
                {"dataset_instance_id": {"id": self.ds_b.pk}},
                {"dataset_instance_id": [self.ds_b.pk]},
                {"dataset_instance_id": True},
                {"dataset_instance_id": 999999},
            ):
                response = self.preview(user, **data)
                self.assertEqual(response.status_code, 404, (user.email, data))
                body = response.content.decode()
                self.assertNotIn("org B dataset secret", body)
                self.assertNotIn("b.test", body)

    def test_a_dataset_the_manager_was_not_added_to_does_not_exist(self):
        response = self.preview(self.other_manager, dataset_instance_id=self.ds.pk)
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("document number", response.content.decode())

    def test_a_record_of_another_dataset_of_our_own_is_not_found(self):
        other = DatasetInstance.objects.create(
            instance_name="other",
            organisation_id=self.org,
            dataset_type="DocumentRecord",
        )
        response = self.preview(
            dataset_instance_id=other.pk, record_id=self.records[0].pk
        )
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("document number", response.content.decode())

    def test_a_dataset_of_another_type_is_refused(self):
        sentences = DatasetInstance.objects.create(
            instance_name="s",
            organisation_id=self.org,
            dataset_type="SentenceText",
        )
        SentenceText.objects.create(
            instance_id=sentences, language="English", text="a sentence"
        )
        response = self.preview(dataset_instance_id=sentences.pk)
        self.assertEqual(response.status_code, 400)

    def test_roles_matrix(self):
        expected = [
            (self.annotator, 403),
            (self.reviewer, 403),
            (self.checker, 403),
            (self.outsider, 403),
            (self.annotator_b, 403),
            (self.manager, 200),
            (self.other_manager, 200),
            (self.owner, 200),
            (self.admin_a, 200),
            (self.superuser_a, 200),
            (self.other_owner, 200),
            (None, 401),
        ]
        for user, code in expected:
            response = (
                self.preview(user)
                if user
                else self.client_for(None).post(
                    PREVIEW_URL, {"schema": keep_drop()}, format="json"
                )
            )
            self.assertEqual(response.status_code, code, getattr(user, "email", None))

    def test_problems_are_listed_with_their_paths(self):
        schema = keep_drop()
        schema["questions"][0]["options"][0]["code"] = "Not A Code"
        schema["questions"][0]["style"] = "color: red"
        response = self.preview(schema=schema)
        self.assertEqual(response.status_code, 400)
        paths = [problem["path"] for problem in response.json()["problems"]]
        self.assertIn("questions[0].options[0].code", paths)
        self.assertEqual(response.json()["more"], 0)
        for problem in response.json()["problems"]:
            self.assertEqual(sorted(problem), ["code", "message", "path"])
        self.assertNotIn("color: red", response.content.decode())

    def test_the_server_marks_and_a_missing_schema_are_refused(self):
        schema = keep_drop()
        schema["questions"][0]["retired"] = True
        self.assertEqual(self.preview(schema=schema).status_code, 400)
        response = self.post_json(self.owner, PREVIEW_URL, {})
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.json()["problems"])

    def test_a_form_the_policy_or_the_size_bound_refuses_is_a_400(self):
        from projects.annotation_schema.errors import Problem, SchemaError

        error = SchemaError([Problem("", "form_refused", "The form is refused.")])
        with mock.patch(
            "projects.schema_views.generate_label_config", side_effect=error
        ):
            response = self.preview()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["problems"][0]["code"], "form_refused")

    def test_owner_text_with_format_syntax_is_left_alone(self):
        schema = with_question_title(keep_drop(), "{0.__class__} %s {title}")
        response = self.preview(schema=schema)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("{0.__class__} %s {title}", response.json()["label_config"])

    def test_preview_stores_nothing(self):
        before = (
            ProjectSchemaVersion.objects.count(),
            Project.objects.count(),
            Task.objects.count(),
        )
        self.assertEqual(self.preview(dataset_instance_id=self.ds.pk).status_code, 200)
        self.assertEqual(
            before,
            (
                ProjectSchemaVersion.objects.count(),
                Project.objects.count(),
                Task.objects.count(),
            ),
        )


class ColumnRouteTests(SchemaRoutesCase):
    def columns(self, user=None, ds=None):
        return self.client_for(user or self.owner).get(COLUMNS_URL % (ds or self.ds).pk)

    def test_columns_lists_keys_kinds_and_cut_samples(self):
        ds = DatasetInstance.objects.create(
            instance_name="mixed",
            organisation_id=self.org,
            dataset_type="DocumentRecord",
        )
        rows = [
            {"text": "x" * 500, "score": 1, "flag": True, "maybe": None},
            {"text": "second", "score": 2.5, "flag": False, "maybe": None},
            {"text": "second", "score": "high", "extra": "only here"},
            {"text": "third", "score": 3},
            {"text": "fourth", "score": 4},
        ]
        for row in rows:
            DocumentRecord.objects.create(
                instance_id=ds, language="Bengali", fields_json=row
            )
        response = self.columns(ds=ds)
        self.assertEqual(response.status_code, 200, response.content)
        by_key = {column["key"]: column for column in response.json()}
        # in key order (a JSON column does not keep the order the keys were written in)
        self.assertEqual(
            [column["key"] for column in response.json()],
            ["extra", "flag", "maybe", "score", "text"],
        )
        self.assertEqual(by_key["text"]["kinds"], ["str"])
        self.assertEqual(by_key["text"]["present_in"], 5)
        self.assertEqual(by_key["text"]["samples"], ["x" * 200, "second", "third"])
        self.assertEqual(by_key["score"]["kinds"], ["str", "num"])
        self.assertEqual(by_key["score"]["samples"], ["1", "2.5", "high"])
        self.assertEqual(by_key["flag"]["kinds"], ["bool"])
        self.assertEqual(by_key["flag"]["samples"], ["true", "false"])
        self.assertEqual(
            by_key["maybe"],
            {"key": "maybe", "kinds": [], "samples": [], "present_in": 0},
        )
        self.assertEqual(by_key["extra"]["present_in"], 1)
        for column in response.json():
            self.assertEqual(sorted(column), ["key", "kinds", "present_in", "samples"])

    def test_nested_values_are_the_json_kind(self):
        # only possible for a row written around the model's rules
        DocumentRecord.objects.filter(pk=self.records[0].pk).update(
            fields_json={"text": {"a": [1]}}
        )
        response = self.columns()
        by_key = {column["key"]: column for column in response.json()}
        self.assertEqual(by_key["text"]["kinds"], ["str", "json"])
        self.assertEqual(by_key["text"]["samples"][0], '{"a":[1]}')

    def test_at_most_200_records_are_read_and_withdrawn_ones_are_not(self):
        ds = DatasetInstance.objects.create(
            instance_name="many",
            organisation_id=self.org,
            dataset_type="DocumentRecord",
        )
        for number in range(203):
            fields = {"text": "t%d" % number}
            if number == 0:
                fields["withdrawn_column"] = "withdrawn value"
            if number >= 201:
                fields["late_column"] = "too late"
            record = DocumentRecord.objects.create(
                instance_id=ds, language="Bengali", fields_json=fields
            )
            if number == 0:
                DocumentRecord.objects.filter(pk=record.pk).update(
                    withdrawn_at="2026-01-01T00:00:00Z"
                )
        response = self.columns(ds=ds)
        by_key = {column["key"]: column for column in response.json()}
        self.assertEqual(sorted(by_key), ["text"])
        self.assertEqual(by_key["text"]["present_in"], 200)
        self.assertNotIn("withdrawn value", response.content.decode())

    def test_another_dataset_type_is_a_400(self):
        sentences = DatasetInstance.objects.create(
            instance_name="s",
            organisation_id=self.org,
            dataset_type="SentenceText",
        )
        response = self.columns(ds=sentences)
        self.assertEqual(response.status_code, 400, response.content)

    def test_roles_matrix(self):
        expected = [
            (self.annotator, 403),
            (self.reviewer, 403),
            (self.checker, 403),
            (self.manager, 200),
            (self.other_manager, 404),
            (self.owner, 200),
            (self.admin_a, 403),  # DatasetInstancePermission refuses the Admin role
            (self.superuser_a, 200),
            (self.other_owner, 404),
            (self.manager_b, 404),
            (self.annotator_b, 403),
        ]
        for user, code in expected:
            response = self.columns(user)
            self.assertEqual(response.status_code, code, user.email)
            if code != 200:
                self.assertNotIn("document number", response.content.decode())
        self.assertEqual(
            self.client_for(None).get(COLUMNS_URL % self.ds.pk).status_code, 401
        )

    def test_the_other_organisation_does_not_leak(self):
        for user in (self.owner, self.manager):
            response = self.columns(user, self.ds_b)
            self.assertEqual(response.status_code, 404)
            self.assertNotIn("org B dataset secret", response.content.decode())

    def test_a_dataset_public_to_managers_is_readable(self):
        self.ds.public_to_managers = True
        self.ds.save()
        self.assertEqual(self.columns(self.other_manager).status_code, 200)


class ReadRouteTests(SchemaRoutesCase):
    def setUp(self):
        super().setUp()
        self.project = self.make_project()
        self.project.annotators.add(self.annotator, self.reviewer, self.checker)
        self.project.annotation_reviewers.add(self.reviewer, self.checker)
        self.project.review_supercheckers.add(self.checker)
        self.url = SCHEMA_URL % self.project.pk

    def full(self, user):
        return self.client_for(user).get(self.url)

    def test_editor_sees_versions_author_and_annotations_flag(self):
        second = with_question_title(keep_drop(), "A new title?")
        self.assertEqual(
            self.publish(self.owner, self.project, second).status_code, 201
        )
        response = self.full(self.manager)
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(sorted(data), ["active", "has_annotations", "versions"])
        self.assertEqual(
            sorted(data["active"]), ["created_at", "created_by", "schema", "version"]
        )
        self.assertEqual(data["active"]["version"], 2)
        self.assertEqual(data["active"]["schema"], canonical_dict(parse_schema(second)))
        self.assertEqual(
            data["active"]["created_by"],
            {"id": self.owner.pk, "username": self.owner.username},
        )
        self.assertEqual([v["version"] for v in data["versions"]], [1, 2])
        self.assertEqual([v["change_count"] for v in data["versions"]], [0, 1])
        for row in data["versions"]:
            self.assertEqual(sorted(row), ["change_count", "created_at", "version"])
        self.assertIs(data["has_annotations"], False)
        Annotation.objects.create(
            task=Task.objects.filter(project_id=self.project).first(),
            result=[],
            completed_by=self.annotator,
        )
        self.assertIs(self.full(self.owner).json()["has_annotations"], True)

    def test_a_deleted_author_is_null(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE projects_projectschemaversion SET created_by_id = NULL WHERE project_id = %s",
                [self.project.pk],
            )
        self.assertIsNone(self.full(self.owner).json()["active"]["created_by"])

    def test_roles_matrix_and_what_each_role_sees(self):
        restricted = {"active"}
        complete = {"active", "versions", "has_annotations"}
        expected = [
            (self.annotator, 200, restricted),
            (self.reviewer, 200, restricted),
            (self.checker, 200, restricted),
            (self.manager, 200, complete),
            (self.owner, 200, complete),
            (self.admin_a, 200, complete),
            (self.superuser_a, 200, complete),
            (self.other_manager, 404, None),
            (self.outsider, 404, None),
            (self.outsider_reviewer, 404, None),
            (self.other_owner, 404, None),
            (self.manager_b, 404, None),
            (self.annotator_b, 404, None),
            (None, 401, None),
        ]
        for user, code, keys in expected:
            response = self.client_for(user).get(self.url)
            name = getattr(user, "email", None)
            self.assertEqual(response.status_code, code, name)
            if keys is None:
                self.assertNotIn("questions", response.content.decode(), name)
                continue
            data = response.json()
            self.assertEqual(set(data), keys, name)
            if keys == restricted:
                self.assertEqual(sorted(data["active"]), ["schema", "version"], name)
                self.assertNotIn("created_by", response.content.decode(), name)

    def test_a_manager_who_is_only_a_member_gets_the_restricted_answer(self):
        self.project.annotators.add(self.other_manager)
        data = self.full(self.other_manager).json()
        self.assertEqual(set(data), {"active"})
        self.assertEqual(sorted(data["active"]), ["schema", "version"])

    def test_a_project_without_custom_questions_has_no_schema(self):
        response = self.client_for(self.owner).get(SCHEMA_URL % self.project_a.pk)
        self.assertEqual(response.status_code, 404)


class PublishRouteTests(SchemaRoutesCase):
    def setUp(self):
        super().setUp()
        self.project = self.make_project()
        self.url = SCHEMA_URL % self.project.pk

    def test_publish_creates_next_version_and_updates_served_config(self):
        second = with_question_title(keep_drop(), "A new title?")
        response = self.publish(self.manager, self.project, second)
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json(), {"version": 2})
        version = ProjectSchemaVersion.latest_for(self.project)
        parsed = parse_schema(second)
        self.assertEqual(version.version, 2)
        self.assertEqual(version.schema_json, canonical_dict(parsed))
        self.assertEqual(version.schema_sha256, schema_sha256(parsed))
        self.assertEqual(version.label_config, generate_label_config(parsed))
        self.assertEqual(version.created_by, self.manager)
        self.project.refresh_from_db()
        self.assertEqual(self.project.label_config, version.label_config)
        self.assertEqual(served_label_config(self.project), version.label_config)
        self.assertIn(
            "A new title?",
            self.client_for(self.owner)
            .get("/projects/%d/" % self.project.pk)
            .json()["label_config"],
        )
        self.assertEqual(
            version.changes_json,
            [{"kind": "question_changed", "path": "questions.decision"}],
        )
        # and version 1 is untouched
        first = ProjectSchemaVersion.objects.get(project=self.project, version=1)
        self.assertEqual(first.schema_json, canonical_dict(parse_schema(keep_drop())))

    def test_stale_expected_version_answers_409(self):
        second = with_question_title(keep_drop(), "A new title?")
        for expected in (0, 2, 99):
            response = self.publish(self.owner, self.project, second, expected=expected)
            self.assertEqual(response.status_code, 409, expected)
            self.assertEqual(response.json()["current_version"], 1)
        self.assertEqual(self.versions(self.project), [1])
        self.assertEqual(
            self.publish(self.owner, self.project, second).status_code, 201
        )
        self.assertEqual(
            self.publish(self.owner, self.project, second).status_code, 409
        )
        self.assertEqual(self.versions(self.project), [1, 2])

    def test_expected_version_must_be_a_whole_number(self):
        for bad in (None, "1", 1.0, True, -1, [1], {"version": 1}):
            response = self.publish(self.owner, self.project, keep_drop(), expected=bad)
            self.assertEqual(response.status_code, 400, repr(bad))
        response = self.post_json(self.owner, self.url, {"schema": keep_drop()})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.versions(self.project), [1])

    def test_publish_after_annotations_answers_409_until_evolution_exists(self):
        task = Task.objects.filter(project_id=self.project).first()
        Annotation.objects.create(task=task, result=[], completed_by=self.annotator)
        response = self.publish(
            self.owner, self.project, with_question_title(keep_drop(), "New?")
        )
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("annotat", response.json()["message"].lower())
        self.assertEqual(self.versions(self.project), [1])

    def test_an_annotation_of_another_project_does_not_block(self):
        response = self.publish(
            self.owner, self.project, with_question_title(keep_drop(), "New?")
        )
        self.assertEqual(response.status_code, 201, response.content)

    def test_archived_project_refuses_publish(self):
        Project.objects.filter(pk=self.project.pk).update(is_archived=True)
        response = self.publish(self.owner, self.project, keep_drop())
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(self.versions(self.project), [1])
        # reading stays possible
        self.assertEqual(self.client_for(self.owner).get(self.url).status_code, 200)

    def test_a_project_without_custom_questions_refuses_publish(self):
        response = self.publish(self.owner, self.project_a, keep_drop(), expected=0)
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(self.versions(self.project_a), [])

    def test_invalid_schemas_are_listed_and_store_nothing(self):
        schema = keep_drop()
        schema["questions"][0]["title"] = "$f_url <b>"
        response = self.publish(self.owner, self.project, schema)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["problems"][0]["path"], "questions[0].title")
        self.assertNotIn("$f_url", response.content.decode())
        response = self.post_json(self.owner, self.url, {"expected_version": 1})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.versions(self.project), [1])

    def test_mass_assignment_is_ignored(self):
        second = with_question_title(keep_drop(), "A new title?")
        response = self.post_json(
            self.owner,
            self.url,
            {
                "schema": second,
                "expected_version": 1,
                "version": 99,
                "created_by": self.annotator.pk,
                "label_config": HYPERTEXT,
                "project": self.project_b.pk,
                "project_id": self.project_b.pk,
                "schema_sha256": "0" * 64,
                "preset_id": "toxicity",
                "changes_json": [{"kind": "x"}],
            },
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json(), {"version": 2})
        version = ProjectSchemaVersion.latest_for(self.project)
        parsed = parse_schema(second)
        self.assertEqual(version.project_id, self.project.pk)
        self.assertEqual(version.created_by, self.owner)
        self.assertEqual(version.label_config, generate_label_config(parsed))
        self.assertEqual(version.schema_sha256, schema_sha256(parsed))
        self.assertEqual(version.preset_id, "")
        self.assertEqual(
            version.changes_json,
            [{"kind": "question_changed", "path": "questions.decision"}],
        )
        self.assertEqual(
            ProjectSchemaVersion.objects.filter(project=self.project_b).count(), 0
        )

    def test_roles_matrix(self):
        self.project.annotators.add(self.annotator, self.reviewer, self.checker)
        self.project.annotation_reviewers.add(self.reviewer, self.checker)
        self.project.review_supercheckers.add(self.checker)
        refused = [
            (self.annotator, 403),
            (self.reviewer, 403),
            (self.checker, 403),
            (self.other_manager, 404),
            (self.outsider, 404),
            (self.other_owner, 404),
            (self.manager_b, 404),
            (self.annotator_b, 404),
            (None, 401),
        ]
        for user, code in refused:
            response = (
                self.publish(user, self.project, keep_drop())
                if user
                else (
                    self.client_for(None).post(
                        self.url,
                        {"schema": keep_drop(), "expected_version": 1},
                        format="json",
                    )
                )
            )
            self.assertEqual(response.status_code, code, getattr(user, "email", None))
            self.assertNotIn("version", response.json())
        self.assertEqual(self.versions(self.project), [1])
        expected = 1
        for user in (self.manager, self.owner, self.admin_a, self.superuser_a):
            response = self.publish(user, self.project, keep_drop(), expected=expected)
            self.assertEqual(response.status_code, 201, (user.email, response.content))
            expected += 1
        self.assertEqual(self.versions(self.project), [1, 2, 3, 4, 5])

    def test_a_member_manager_of_another_workspace_cannot_publish(self):
        self.project.annotators.add(self.other_manager)
        response = self.publish(self.other_manager, self.project, keep_drop())
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(self.versions(self.project), [1])

    def test_new_fields_reach_the_existing_tasks(self):
        before = {
            task.pk: task.data for task in Task.objects.filter(project_id=self.project)
        }
        self.assertEqual(len(before), 3)
        second = with_field(keep_drop())
        del second["fields"][1]  # the url field goes away
        response = self.publish(self.owner, self.project, second)
        self.assertEqual(response.status_code, 201, response.content)
        parsed = parse_schema(second)
        after = {task.pk: task for task in Task.objects.filter(project_id=self.project)}
        self.assertEqual(sorted(after), sorted(before))
        for task in after.values():
            record = DocumentRecord.objects.get(pk=task.input_data_id)
            self.assertEqual(
                task.data,
                task_data_for(parsed, record.fields_json, record.language, record.pk),
            )
            self.assertNotIn("f_url", task.data)
            self.assertEqual(task.data["f_extra"], "never shown to annotators")

    def test_a_changed_source_or_display_length_reaches_the_tasks(self):
        second = keep_drop()
        second["fields"][0]["source"] = "secret_note"
        self.assertEqual(
            self.publish(self.owner, self.project, second).status_code, 201
        )
        data = Task.objects.filter(project_id=self.project).first().data
        self.assertEqual(data["f_text"], "never shown to annotators")
        second["fields"][0]["max_display_chars"] = 5
        self.assertEqual(
            self.publish(self.owner, self.project, second, expected=2).status_code, 201
        )
        data = Task.objects.filter(project_id=self.project).first().data
        self.assertEqual(data["f_text"], "never [truncated]")

    def test_the_server_marks_are_not_taken_from_an_owner(self):
        schema = keep_drop()
        schema["questions"][3]["retired"] = True
        response = self.publish(self.owner, self.project, schema)
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(self.versions(self.project), [1])

    def test_other_projects_tasks_are_not_rebuilt(self):
        other = self.make_project(title="second custom project")
        before = list(
            Task.objects.filter(project_id=other)
            .order_by("pk")
            .values_list("data", flat=True)
        )
        response = self.publish(self.owner, self.project, with_field(keep_drop()))
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            list(
                Task.objects.filter(project_id=other)
                .order_by("pk")
                .values_list("data", flat=True)
            ),
            before,
        )

    def test_a_question_only_change_does_not_touch_the_tasks(self):
        with CaptureQueriesContext(connection) as queries:
            response = self.publish(
                self.owner, self.project, with_question_title(keep_drop(), "New?")
            )
        self.assertEqual(response.status_code, 201)
        self.assertFalse(
            [q for q in queries if q["sql"].startswith('UPDATE "tasks_task"')]
        )

    def test_the_project_row_and_the_tasks_are_locked_before_the_annotations_are_checked(
        self,
    ):
        with CaptureQueriesContext(connection) as queries:
            self.publish(self.owner, self.project, keep_drop())
        sql = [query["sql"] for query in queries]

        def position(predicate):
            return next(i for i, text in enumerate(sql) if predicate(text))

        project_lock = position(
            lambda s: 'FROM "projects_project"' in s and "FOR UPDATE" in s
        )
        task_lock = position(lambda s: 'FROM "tasks_task"' in s and "FOR UPDATE" in s)
        check = position(lambda s: 'FROM "tasks_annotation"' in s)
        insert = position(
            lambda s: s.startswith('INSERT INTO "projects_projectschemaversion"')
        )
        self.assertLess(project_lock, check)
        self.assertLess(task_lock, check)
        self.assertLess(check, insert)

    def test_task_creation_takes_the_same_project_lock(self):
        from projects.tasks import create_custom_tasks

        record = self.records[0]
        item = {
            "id": record.pk,
            "language": record.language,
            "fields_json": record.fields_json,
        }
        with CaptureQueriesContext(connection) as queries:
            create_custom_tasks([item], self.project)
        sql = [query["sql"] for query in queries]
        lock = next(
            i
            for i, s in enumerate(sql)
            if 'FROM "projects_project"' in s and "FOR UPDATE" in s
        )
        schema = next(
            i for i, s in enumerate(sql) if 'FROM "projects_projectschemaversion"' in s
        )
        self.assertLess(lock, schema)

    def test_the_publish_is_all_or_nothing(self):
        before = list(
            Task.objects.filter(project_id=self.project)
            .order_by("pk")
            .values_list("data", flat=True)
        )
        with mock.patch(
            "projects.label_config_source.task_data_for",
            side_effect=RuntimeError("boom"),
        ):
            response = self.publish(self.owner, self.project, with_field(keep_drop()))
        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.versions(self.project), [1])
        self.assertEqual(
            list(
                Task.objects.filter(project_id=self.project)
                .order_by("pk")
                .values_list("data", flat=True)
            ),
            before,
        )

    def test_publish_of_a_project_without_a_version_needs_expected_zero(self):
        bare = Project.objects.create(
            title="bare",
            organization_id=self.org,
            workspace_id=self.ws_a,
            created_by=self.owner,
            project_type="CustomAnnotation",
            project_mode="Annotation",
        )
        self.assertEqual(
            self.client_for(self.owner).get(SCHEMA_URL % bare.pk).status_code, 404
        )
        self.assertEqual(
            self.publish(self.owner, bare, keep_drop(), expected=1).status_code, 409
        )
        self.assertEqual(
            self.publish(self.owner, bare, keep_drop(), expected=0).status_code, 201
        )

    def test_publish_schema_version_still_publishes_only_the_first(self):
        with self.assertRaises(ValueError):
            publish_schema_version(self.project, keep_drop(), self.owner)


class BodyLimitTests(SchemaRoutesCase):
    def setUp(self):
        super().setUp()
        self.project = self.make_project()
        self.urls = [PREVIEW_URL, SCHEMA_URL % self.project.pk]

    def check(self, raw, codes, url=None, user=None, content_type="application/json"):
        for target in [url] if url else self.urls:
            throttling.store.clear()  # the publish throttle allows ten calls a minute; limits are the point here
            response = self.post_raw(user or self.owner, target, raw, content_type)
            self.assertIn(
                response.status_code, codes, (target, raw[:60], response.content[:200])
            )
            self.assertIn("message", response.json())
        return response

    def test_body_size_and_depth_limits(self):
        big = json.dumps({"schema": keep_drop(), "pad": "x" * MAX_BODY_BYTES}).encode()
        self.assertGreater(len(big), 65 * 1024)
        self.check(big, (413,))
        self.check(nested(5000), (400,))
        self.check(b"[" * 5000 + b"]" * 5000, (400,))
        self.check(b'{"a":' * 5000 + b"1" + b"}" * 5000, (400,))
        response = self.check(nested(MAX_DEPTH + 1), (400,))
        self.assertIn("nested", response.json()["message"])
        self.assertEqual(self.versions(self.project), [1])

    def test_invalid_json_answers_400(self):
        for raw in (
            b"{",
            b"not json",
            b'{"schema": NaN}',
            b'{"schema": Infinity}',
            b'{"schema": 1e999}',
            b'{"expected_version": ' + b"9" * 4301 + b"}",
            b'{"expected_version": 1, "expected_version": 2}',
            b'{"schema": {"a": 1, "a": 2}}',
            b"\xff\xfe{}",
            "{}".encode("utf-16"),
            b'[{"schema": 1}]',
            b'"schema"',
            b"5",
            b"null",
        ):
            self.check(raw, (400,))
        self.assertEqual(self.versions(self.project), [1])

    def test_only_json_is_accepted(self):
        for content_type in ("text/plain", "application/x-www-form-urlencoded"):
            for url in self.urls:
                response = self.post_raw(self.owner, url, b"schema=1", content_type)
                self.assertEqual(response.status_code, 415, (url, content_type))

    def test_a_session_login_with_csrf_checks_gets_the_same_limits(self):
        # DRF reads request.POST while it checks CSRF, which parses the body before the view runs
        client = APIClient(enforce_csrf_checks=True)
        client.raise_request_exception = False
        client.force_login(self.owner)
        token = "a" * 64
        client.cookies[
            "csrftoken"
        ] = token  # without the cookie Django refuses before it reads the body
        response = client.post(
            PREVIEW_URL,
            {"schema": keep_drop()},
            format="json",
            HTTP_X_CSRFTOKEN=token,
        )
        self.assertEqual(response.status_code, 200, response.content[:200])
        for raw, code in ((nested(5000), 400), (b"x" * (MAX_BODY_BYTES + 1), 413)):
            for url in self.urls:
                response = client.generic(
                    "POST", url, raw, content_type="application/json"
                )
                self.assertEqual(
                    response.status_code, code, (url, response.content[:200])
                )

    def test_duplicate_keys_are_named_without_their_values(self):
        response = self.check(
            b'{"schema": "secret-value", "schema": "secret-value"}', (400,)
        )
        self.assertNotIn("secret-value", response.content.decode())

    def test_a_body_at_the_limits_is_read(self):
        schema = json.dumps(keep_drop()).encode()
        raw = b'{"schema":' + schema + b',"pad":"'
        raw += b"x" * (MAX_BODY_BYTES - len(raw) - 2) + b'"}'
        self.assertEqual(len(raw), MAX_BODY_BYTES)
        response = self.post_raw(self.owner, PREVIEW_URL, raw)
        self.assertEqual(response.status_code, 200, response.content[:200])
        response = self.post_raw(self.owner, PREVIEW_URL, raw[:-2] + b'x"}')
        self.assertEqual(response.status_code, 413)


class _Stream:
    def __init__(self, data):
        self.data = data
        self.requested = []

    def read(self, size=None):
        self.requested.append(size)
        return self.data if size is None else self.data[:size]


class BodyUnitTests(SimpleTestCase):
    def load(self, data):
        from projects.annotation_schema.body import load_limited_json

        return load_limited_json(_Stream(data), len(data))

    def refused(self, stream, length):
        from projects.annotation_schema.body import BodyError, load_limited_json

        with self.assertRaises(BodyError) as caught:
            load_limited_json(stream, length)
        return caught.exception.status

    def test_a_declared_length_over_the_cap_is_refused_without_reading(self):
        stream = _Stream(b"{}")
        self.assertEqual(self.refused(stream, str(MAX_BODY_BYTES + 1)), 413)
        self.assertEqual(stream.requested, [])

    def test_a_long_stream_without_a_length_is_read_only_to_the_cap(self):
        stream = _Stream(b" " * (10 * MAX_BODY_BYTES))
        self.assertEqual(self.refused(stream, None), 413)
        self.assertEqual(stream.requested, [MAX_BODY_BYTES + 1])

    def test_depth_is_counted_outside_strings_only(self):
        text = "[{" * 100 + '\\" ]}'
        self.assertEqual(self.load(json.dumps({"a": text}).encode()), {"a": text})
        self.assertEqual(self.load(nested(MAX_DEPTH)), json.loads(nested(MAX_DEPTH)))
        for data in (
            nested(MAX_DEPTH + 1),
            b'{"a\\\\":' + b"[" * 20 + b"]" * 20 + b"}",
        ):
            self.assertEqual(self.refused(_Stream(data), len(data)), 400)

    def test_an_escaped_quote_does_not_end_a_string(self):
        data = json.dumps({"a": '"' + "[{" * 30, "b": "\\", "c": [1]}).encode()
        self.assertEqual(self.load(data), json.loads(data))

    def test_what_python_would_accept_silently_is_refused(self):
        for data in (
            b'{"a": 1, "a": 1}',
            b'{"a": {"b": 1, "b": 2}}',
            b'{"a": NaN}',
            b'{"a": Infinity}',
            b'{"a": -Infinity}',
            b'{"a": 1e999}',
            b'{"a": -1e999}',
        ):
            self.assertEqual(self.refused(_Stream(data), len(data)), 400, data)
        self.assertEqual(self.load(b'{"a": 1.5e3}'), {"a": 1500.0})

    def test_siblings_do_not_add_depth(self):
        data = json.dumps({"a": [[1]] * 200, "b": [{}] * 200}).encode()
        self.assertEqual(self.load(data), json.loads(data))

    def test_recursion_and_number_errors_are_body_errors(self):
        for error in (RecursionError(), ValueError("Exceeds the limit (4300)")):
            with mock.patch(
                "projects.annotation_schema.body.json.loads", side_effect=error
            ):
                self.assertEqual(self.refused(_Stream(b"{}"), 2), 400)

    def test_unicode_and_empty_objects(self):
        self.assertEqual(self.load('{"ক": "খ"}'.encode()), {"ক": "খ"})
        self.assertEqual(self.load(b"{}"), {})


class ChangeListTests(SimpleTestCase):
    def changes(self, new):
        from projects.annotation_schema.changes import changes_between

        return changes_between(
            canonical_dict(parse_schema(keep_drop())), canonical_dict(parse_schema(new))
        )

    def test_nothing_changed(self):
        self.assertEqual(self.changes(keep_drop()), [])

    def test_added_removed_changed_and_reordered(self):
        schema = keep_drop()
        schema["title"] = "Another"
        schema["instructions"] = "Other"
        schema["fields"][1]["title"] = "Link"
        schema["fields"][2], schema["fields"][1] = (
            schema["fields"][1],
            schema["fields"][2],
        )
        schema["fields"].append({"name": "note2", "title": "N", "type": "metadata"})
        del schema["questions"][3]
        schema["questions"].append({"name": "added", "title": "Added?", "type": "text"})
        self.assertEqual(
            self.changes(schema),
            [
                {"kind": "title_changed", "path": "title"},
                {"kind": "instructions_changed", "path": "instructions"},
                {"kind": "field_changed", "path": "fields.url"},
                {"kind": "field_added", "path": "fields.note2"},
                {"kind": "fields_reordered", "path": "fields"},
                {"kind": "question_removed", "path": "questions.note"},
                {"kind": "question_added", "path": "questions.added"},
            ],
        )


class ThrottleTests(SchemaRoutesCase):
    def test_throttles(self):
        client = self.client_for(self.owner)
        with mock.patch(
            "shoonya_backend.throttling.SimpleRateThrottle.timer", return_value=1000.0
        ):
            for _ in range(30):
                response = client.post(
                    PREVIEW_URL, {"schema": keep_drop()}, format="json"
                )
                self.assertEqual(response.status_code, 200)
            response = client.post(PREVIEW_URL, {"schema": keep_drop()}, format="json")
        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response["Retry-After"]), 0)
        self.assertIn("message", response.json())
        # counted per account, not for everybody
        response = self.post_json(self.manager, PREVIEW_URL, {"schema": keep_drop()})
        self.assertEqual(response.status_code, 200)

    def test_publish_is_limited_and_reading_is_not(self):
        project = self.make_project()
        url = SCHEMA_URL % project.pk
        client = self.client_for(self.owner)
        for _ in range(10):
            response = client.post(url, {}, format="json")
            self.assertEqual(response.status_code, 400)
        response = client.post(url, {}, format="json")
        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response["Retry-After"]), 0)
        for _ in range(12):
            self.assertEqual(client.get(url).status_code, 200)

    def test_the_rates_come_from_the_environment_with_these_defaults(self):
        self.assertEqual(throttling.SchemaPreviewThrottle.rate, "30/min")
        self.assertEqual(throttling.SchemaPublishThrottle.rate, "10/min")


class RouteTableTests(SimpleTestCase):
    def test_the_new_routes_exist_and_the_sweeps_walk_them(self):
        from .test_wave3_route_sweep import all_routes, view_class

        found = {}
        for route, pattern in all_routes():
            if "schema" in route or "columns" in route:
                if "(?P<format>" in route or not hasattr(pattern.callback, "actions"):
                    continue
                found[route] = (
                    view_class(pattern.callback).__name__,
                    # "head" is added to the mapping by DRF once a GET route has been called
                    sorted(set(pattern.callback.actions) - {"head"}),
                )
        self.assertEqual(
            sorted(found.items()),
            sorted(
                {
                    "projects/^schema/presets/$": ("ProjectViewSet", ["get"]),
                    "projects/^schema/preview/$": ("ProjectViewSet", ["post"]),
                    "projects/^(?P<pk>[0-9]+)/schema/$": (
                        "ProjectViewSet",
                        ["get", "post"],
                    ),
                    "data/^instances/(?P<pk>[0-9]+)/columns/$": (
                        "DatasetInstanceViewSet",
                        ["get"],
                    ),
                }.items()
            ),
        )
