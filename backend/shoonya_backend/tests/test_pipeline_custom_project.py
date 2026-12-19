"""P1-4a: a ``CustomAnnotation`` project, created from a schema, end to end (design spec B.6, B.13, B.14).

Who reaches what (no new HTTP route in this card; the existing ones change for the new type):

  * ``POST /projects/``        owner, Admin, manager of THAT workspace, superuser: exactly as for every project type;
  * ``GET /projects/<id>/`` and the lists   members (annotators too: they get the served config only), by scope;
  * ``GET /projects/types/``   any logged-in user; the custom type is left out unless ``?include_hidden=1``;
  * ``PATCH /projects/<id>/``  project type can not be changed to or from the custom type;
  * ``POST /projects/<id>/project_export/``  refused for custom projects until their own export exists (P3-3);
  * ``pipeline_demo``          a management command (no HTTP), refuses a server with ``PROD_SECURITY``.

The project's label config is ``generate_label_config(parsed schema)`` only and a project is bound to the
``ProjectSchemaVersion`` rows that belong to it (the active version is the highest).
"""

import io
import json
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings

from dataset.models import DatasetInstance, DocumentRecord
from projects.annotation_schema import presets
from projects.annotation_schema.generator import generate_label_config
from projects.annotation_schema.spec import parse_schema, schema_sha256
from projects.models import Project, ProjectSchemaVersion
from projects.registry_helper import ProjectRegistry
from projects.tasks import create_parameters_for_task_creation
from tasks.models import Annotation, Task
from users.models import User

from .helpers import TenantTestCase
from .pipeline_payloads import SPEC_EXAMPLE

GOLDEN = Path(__file__).resolve().parent / "golden" / "pipeline"
PRESET = "web_text_keep_drop"
HYPERTEXT = (
    '<View><HyperText name="p" value="&lt;img src=x onerror=alert(1)&gt;"/></View>'
)
CUSTOM = "CustomAnnotation"


def golden(preset_id=PRESET):
    return (GOLDEN / (preset_id + ".xml")).read_text(encoding="utf-8")


def run_inline(**kwargs):
    """What a Celery worker would do with the queued task."""
    return create_parameters_for_task_creation(**kwargs)


class CustomProjectCase(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.ds = DatasetInstance.objects.create(
            instance_name="web text",
            organisation_id=self.org,
            dataset_type="DocumentRecord",
        )
        self.ds.users.add(self.owner, self.manager, self.admin_a)
        self.records = []
        for number in range(3):
            self.records.append(
                DocumentRecord.objects.create(
                    instance_id=self.ds,
                    language="Bengali",
                    external_id="doc-%d" % number,
                    fields_json={
                        "text": "document number %d" % number,
                        "url": "https://example.test/%d" % number,
                        "language_score": 0.97,
                        "secret_note": "never shown to annotators",
                    },
                    source_json={"kind": "upload", "file_name": "private-name.csv"},
                )
            )

    def body(self, preset=PRESET, schema=None, **extra):
        data = {
            "title": "custom one",
            "description": "d",
            "organization_id": self.org.pk,
            "workspace_id": self.ws_a.pk,
            "project_type": CUSTOM,
            "project_mode": "Annotation",
            "dataset_id": [self.ds.pk],
            "required_annotators_per_task": 1,
            "label_config": "string",
            "sampling_mode": "f",
            "sampling_parameters_json": {},
            "variable_parameters": {},
            "filter_string": "",
            "annotation_schema": schema
            if schema is not None
            else presets.preset_json(preset),
        }
        data.update(extra)
        return data

    def create(self, user, body=None, run_tasks=True):
        """POST /projects/ with task creation run in-process when the transaction commits."""
        client = self.client_for(user)
        with mock.patch(
            "projects.views.create_parameters_for_task_creation.delay",
            side_effect=run_inline if run_tasks else None,
        ) as delay:
            with self.captureOnCommitCallbacks(execute=True):
                response = client.post(
                    "/projects/",
                    body if body is not None else self.body(),
                    format="json",
                )
        self.delay = delay
        return response

    def made(self, response=None):
        response = response or self.create(self.manager)
        self.assertEqual(response.status_code, 201, response.content[:600])
        return Project.objects.get(pk=response.json()["id"])


class CreationTests(CustomProjectCase):
    def test_manager_creates_custom_project_with_schema(self):
        response = self.create(self.manager)
        project = self.made(response)
        self.assertEqual(project.project_type, CUSTOM)
        self.assertEqual(project.project_mode, "Annotation")
        versions = list(ProjectSchemaVersion.objects.filter(project=project))
        self.assertEqual([v.version for v in versions], [1])
        version = versions[0]
        parsed = presets.preset_schema(PRESET)
        self.assertEqual(version.schema_sha256, schema_sha256(parsed))
        self.assertEqual(version.created_by, self.manager)
        self.assertEqual(version.preset_id, "")
        self.assertEqual(version.label_config, golden())
        self.assertEqual(project.label_config, golden())
        # the answer shows the generated form, not the placeholder
        self.assertEqual(response.json()["label_config"], golden())
        self.assertEqual(
            sorted(
                Task.objects.filter(project_id=project).values_list(
                    "input_data", flat=True
                )
            ),
            sorted(r.pk for r in self.records),
        )

    def test_tasks_are_queued_only_after_the_commit(self):
        client = self.client_for(self.manager)
        with mock.patch(
            "projects.views.create_parameters_for_task_creation.delay"
        ) as delay:
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                response = client.post("/projects/", self.body(), format="json")
            self.assertEqual(response.status_code, 201, response.content[:400])
            delay.assert_not_called()
            self.assertEqual(len(callbacks), 1)
            callbacks[0]()
        delay.assert_called_once()
        self.assertEqual(delay.call_args[1]["project_type"], CUSTOM)
        self.assertEqual(delay.call_args[1]["project_id"], response.json()["id"])

    def test_a_preset_id_alone_is_enough_and_is_recorded(self):
        body = self.body()
        del body["annotation_schema"]
        body["preset_id"] = "toxicity"
        project = self.made(self.create(self.manager, body, run_tasks=False))
        version = ProjectSchemaVersion.latest_for(project)
        self.assertEqual(version.preset_id, "toxicity")
        self.assertEqual(version.label_config, golden("toxicity"))

    def test_preset_id_must_name_a_preset(self):
        for bad in ("nope", "../../etc/passwd", "", 5, ["toxicity"], None, "TOXICITY"):
            body = self.body()
            del body["annotation_schema"]
            body["preset_id"] = bad
            before = Project.objects.count()
            response = self.create(self.manager, body, run_tasks=False)
            self.assertEqual(response.status_code, 400, (bad, response.content[:300]))
            self.assertEqual(Project.objects.count(), before, bad)

    def test_a_schema_and_the_preset_it_is_record_that_preset(self):
        body = self.body(preset_id=PRESET)
        project = self.made(self.create(self.manager, body, run_tasks=False))
        version = ProjectSchemaVersion.latest_for(project)
        self.assertEqual(version.label_config, golden(PRESET))
        self.assertEqual(version.preset_id, PRESET)

    def test_invalid_schema_is_refused_before_any_row_exists(self):
        bad = presets.preset_json(PRESET)
        bad["questions"][0]["options"][0]["label"] = "Pay $f_url now"
        bad["questions"][0]["bogus"] = 1
        before = (
            Project.objects.count(),
            ProjectSchemaVersion.objects.count(),
            Task.objects.count(),
        )
        response = self.create(self.manager, self.body(schema=bad), run_tasks=False)
        self.assertEqual(response.status_code, 400, response.content[:400])
        data = response.json()
        self.assertIn("message", data)
        paths = {p["path"] for p in data["problems"]}
        self.assertIn("questions[0].options[0].label", paths)
        self.assertIn("questions[0].bogus", paths)
        for problem in data["problems"]:
            self.assertEqual(set(problem), {"path", "message"})
        self.assertEqual(
            before,
            (
                Project.objects.count(),
                ProjectSchemaVersion.objects.count(),
                Task.objects.count(),
            ),
        )
        self.delay.assert_not_called()

    def test_missing_or_odd_schemas_are_refused_without_a_row(self):
        deep = cur = {}
        for _ in range(60):
            cur["x"] = {}
            cur = cur["x"]
        cases = {
            "missing": None,
            "not an object": ["a"],
            "text": "{}",
            "number": 5,
            "empty": {},
            "deep": deep,
            "huge": {"format": 1, "title": "x" * 80000, "fields": [], "questions": []},
            "server marks": dict(
                presets.preset_json(PRESET),
                questions=[
                    dict(q, retired=True) if i == 0 else q
                    for i, q in enumerate(presets.preset_json(PRESET)["questions"])
                ],
            ),
        }
        for name, schema in cases.items():
            body = self.body()
            if schema is None:
                del body["annotation_schema"]
            else:
                body["annotation_schema"] = schema
            before = Project.objects.count()
            response = self.create(self.manager, body, run_tasks=False)
            self.assertEqual(response.status_code, 400, (name, response.content[:300]))
            self.assertEqual(Project.objects.count(), before, name)
            self.assertEqual(ProjectSchemaVersion.objects.count(), 0, name)

    def test_client_label_config_is_ignored_for_custom_projects(self):
        payloads = [
            HYPERTEXT,
            "<View><Style>body{background:url(http://evil/x)}</Style></View>",
            '<View><Text name="t" value="$text" onclick="alert(1)"/></View>',
            "plain text",
        ]
        for payload in payloads:
            response = self.create(
                self.manager,
                self.body(title="x %d" % len(payload), label_config=payload),
                run_tasks=False,
            )
            project = self.made(response)
            self.assertEqual(project.label_config, golden())
            self.assertNotIn("HyperText", response.content.decode())
            self.assertNotIn("evil", json.dumps(response.json()))

    def test_the_owner_cannot_smuggle_xml_through_the_schema(self):
        """Every string slot of the schema only ever becomes an attribute value."""
        schema = presets.preset_json(PRESET)
        schema["title"] = 'a"/><HyperText name="x" value="y'
        response = self.create(self.manager, self.body(schema=schema), run_tasks=False)
        self.assertEqual(response.status_code, 400)
        schema = presets.preset_json(PRESET)
        schema["questions"][0]["title"] = "Keep &amp; <b>this</b>?"
        response = self.create(self.manager, self.body(schema=schema), run_tasks=False)
        self.assertEqual(response.status_code, 400)
        schema = presets.preset_json(PRESET)
        schema["questions"][0]["title"] = "Keep &amp; this?"
        project = self.made(
            self.create(self.manager, self.body(schema=schema), run_tasks=False)
        )
        self.assertNotIn("<b>", project.label_config)
        self.assertNotIn("HyperText", project.label_config)

    def test_automatic_annotation_mode_is_refused_for_custom_projects(self):
        for mode in ("annotation", "review", "supercheck", "", 0):
            before = Project.objects.count()
            response = self.create(
                self.manager,
                self.body(automatic_annotation_creation_mode=mode),
                run_tasks=False,
            )
            self.assertEqual(response.status_code, 400, (mode, response.content[:300]))
            self.assertEqual(Project.objects.count(), before)

    def test_a_custom_project_is_an_annotation_project(self):
        before = Project.objects.count()
        response = self.create(
            self.manager, self.body(project_mode="Collection"), run_tasks=False
        )
        self.assertEqual(response.status_code, 400)
        response = self.create(
            self.manager, self.body(project_mode=None), run_tasks=False
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Project.objects.count(), before)

    def test_the_datasets_must_be_document_records_the_caller_may_use(self):
        from dataset.models import SentenceText

        old = DatasetInstance.objects.create(
            instance_name="old", organisation_id=self.org, dataset_type="SentenceText"
        )
        old.users.add(self.manager)
        SentenceText.objects.create(instance_id=old, language="Bengali", text="x")
        unshared = DatasetInstance.objects.create(
            instance_name="not shared",
            organisation_id=self.org,
            dataset_type="DocumentRecord",
        )
        foreign = DatasetInstance.objects.create(
            instance_name="other org",
            organisation_id=self.other_org,
            dataset_type="DocumentRecord",
        )
        cases = {
            "an old dataset type": [old.pk],
            "mixed": [self.ds.pk, old.pk],
            "not shared with this manager": [unshared.pk],
            "another organisation": [foreign.pk],
            "none": [],
            "not a list of ids": ["x"],
            "missing id": [999999],
        }
        for name, ids in cases.items():
            before = Project.objects.count()
            response = self.create(
                self.manager, self.body(dataset_id=ids), run_tasks=False
            )
            self.assertEqual(response.status_code, 400, (name, response.content[:300]))
            self.assertEqual(Project.objects.count(), before, name)
        before = Project.objects.count()
        response = self.create(
            self.manager, self.body(dataset_id=None), run_tasks=False
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Project.objects.count(), before)

    def test_a_bad_sampling_seed_is_refused_without_a_row(self):
        for seed in (True, -1, 2**63, "x" * 65, "", 1.5, [1]):
            before = Project.objects.count()
            response = self.create(
                self.manager,
                self.body(
                    sampling_mode="r",
                    sampling_parameters_json={"count": 1, "sampling_seed": seed},
                ),
                run_tasks=False,
            )
            self.assertEqual(response.status_code, 400, (seed, response.content[:300]))
            self.assertEqual(Project.objects.count(), before, seed)
        project = self.made(
            self.create(
                self.manager,
                self.body(
                    sampling_mode="r",
                    sampling_parameters_json={"count": 2, "sampling_seed": 7},
                ),
            )
        )
        self.assertEqual(Task.objects.filter(project_id=project).count(), 2)

    def test_a_bad_filter_string_is_refused_without_a_row(self):
        before = Project.objects.count()
        response = self.create(
            self.manager,
            self.body(filter_string="id__in=1&__class__=2"),
            run_tasks=False,
        )
        self.assertEqual(response.status_code, 400, response.content[:300])
        self.assertEqual(Project.objects.count(), before)

    def test_more_than_one_annotator_per_task_enables_review(self):
        project = self.made(
            self.create(
                self.manager, self.body(required_annotators_per_task=2), run_tasks=False
            )
        )
        self.assertEqual(project.project_stage, 2)

    def test_nothing_is_kept_when_the_publish_step_fails(self):
        before = (Project.objects.count(), ProjectSchemaVersion.objects.count())
        with mock.patch(
            "projects.label_config_source.generate_label_config",
            side_effect=RuntimeError("boom"),
        ):
            client = self.client_for(self.manager)
            client.raise_request_exception = False
            with mock.patch(
                "projects.views.create_parameters_for_task_creation.delay"
            ) as delay:
                with self.captureOnCommitCallbacks(execute=True):
                    response = client.post("/projects/", self.body(), format="json")
        self.assertEqual(response.status_code, 500)
        self.assertEqual(
            before, (Project.objects.count(), ProjectSchemaVersion.objects.count())
        )
        delay.assert_not_called()


class WhoCanCreateTests(CustomProjectCase):
    """Exactly the people who can create a project today (``projects/views.py`` ``create``)."""

    def attempt(self, user, **extra):
        before = Project.objects.count()
        response = self.create(user, self.body(**extra), run_tasks=False)
        return response, Project.objects.count() - before

    def test_owner_manager_of_the_workspace_and_superuser_can(self):
        for user in (self.manager, self.owner, self.superuser):
            response, added = self.attempt(user, title="by %s" % user.email)
            self.assertEqual(
                response.status_code, 201, (user.email, response.content[:300])
            )
            self.assertEqual(added, 1)

    def test_the_other_roles_cannot(self):
        # the Admin role is refused by the existing decorator (``is_organization_owner_or_workspace_manager``) for
        # every project type: not changed here
        for user in (
            self.admin_a,
            self.annotator,
            self.reviewer,
            self.checker,
            self.outsider,
        ):
            response, added = self.attempt(user)
            self.assertEqual(response.status_code, 403, user.email)
            self.assertEqual(added, 0)
        anonymous = self.client_for(None).post("/projects/", self.body(), format="json")
        self.assertIn(anonymous.status_code, (401, 403))

    def test_a_manager_of_another_workspace_or_organisation_cannot(self):
        response, added = self.attempt(self.other_manager)
        self.assertEqual(response.status_code, 403)
        response, added2 = self.attempt(self.manager_b)
        self.assertEqual(response.status_code, 403)
        response, added3 = self.attempt(self.other_owner)
        self.assertEqual(response.status_code, 403)
        self.assertEqual((added, added2, added3), (0, 0, 0))

    def test_a_workspace_of_another_organisation_is_refused(self):
        response, added = self.attempt(self.manager, workspace_id=self.ws_b.pk)
        self.assertIn(response.status_code, (403, 404))
        self.assertEqual(added, 0)

    def test_no_schema_without_the_right_to_create(self):
        """A refused caller learns nothing about the schema or the datasets."""
        bad = presets.preset_json(PRESET)
        bad["questions"] = "x"
        response, added = self.attempt(self.annotator, schema=bad)
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("problems", response.json())


class ServedConfigTests(CustomProjectCase):
    def setUp(self):
        super().setUp()
        self.project = self.made()
        Project.objects.filter(pk=self.project.pk).update(is_published=True)
        self.project.annotators.add(self.annotator)

    def served(self, user, url):
        response = self.client_for(user).get(url)
        self.assertEqual(response.status_code, 200, (url, response.content[:300]))
        return response.json()

    def test_annotator_reads_the_generated_config(self):
        data = self.served(self.annotator, "/projects/%d/" % self.project.pk)
        self.assertEqual(data["label_config"], golden())
        listed = self.served(self.annotator, "/projects/")
        self.assertEqual(
            [p["label_config"] for p in listed if p["id"] == self.project.pk],
            [golden()],
        )

    def test_members_only(self):
        url = "/projects/%d/" % self.project.pk
        self.assertEqual(self.client_for(self.outsider).get(url).status_code, 404)
        self.assertEqual(self.client_for(self.annotator_b).get(url).status_code, 404)
        self.assertEqual(self.client_for(self.manager_b).get(url).status_code, 404)
        self.assertEqual(self.client_for(self.other_manager).get(url).status_code, 404)

    def test_served_config_is_regenerated_when_the_stored_one_breaks_the_policy(self):
        Project.objects.filter(pk=self.project.pk).update(label_config=HYPERTEXT)
        for user in (self.annotator, self.manager, self.owner):
            data = self.served(user, "/projects/%d/" % self.project.pk)
            self.assertEqual(data["label_config"], golden(), user.email)
        optimized = self.served(self.owner, "/projects/projects_list/optimized/")
        self.assertEqual(
            [p["label_config"] for p in optimized if p["id"] == self.project.pk],
            [golden()],
        )
        listed = self.served(self.owner, "/projects/")
        self.assertEqual(
            [p["label_config"] for p in listed if p["id"] == self.project.pk],
            [golden()],
        )

    def test_the_stored_config_of_a_custom_project_is_not_what_is_served(self):
        """Even a harmless difference in ``Project.label_config`` does not change what annotators get: the
        active version decides."""
        Project.objects.filter(pk=self.project.pk).update(
            label_config='<View><Text name="t" value="$text"/></View>'
        )
        data = self.served(self.annotator, "/projects/%d/" % self.project.pk)
        self.assertEqual(data["label_config"], golden())

    def test_a_version_row_that_breaks_the_policy_is_regenerated_from_its_schema(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE projects_projectschemaversion SET label_config = %s WHERE project_id = %s",
                [HYPERTEXT, self.project.pk],
            )
        data = self.served(self.annotator, "/projects/%d/" % self.project.pk)
        self.assertEqual(data["label_config"], golden())

    def test_a_custom_project_without_a_version_serves_the_placeholder(self):
        bare = Project.objects.create(
            title="bare",
            organization_id=self.org,
            workspace_id=self.ws_a,
            created_by=self.owner,
            project_type=CUSTOM,
            project_mode="Annotation",
            is_published=True,
            label_config=HYPERTEXT,
        )
        bare.annotators.add(self.annotator)
        data = self.served(self.annotator, "/projects/%d/" % bare.pk)
        self.assertEqual(
            data["label_config"],
            ProjectRegistry.get_instance().get_label_studio_jsx_payload(CUSTOM),
        )
        self.assertNotIn("HyperText", data["label_config"])

    def test_every_served_config_passes_the_wave5_policy(self):
        from projects.label_config_policy import check_label_config

        for preset_id in presets.preset_ids():
            body = self.body(preset=preset_id, title="p %s" % preset_id)
            project = self.made(self.create(self.manager, body, run_tasks=False))
            version = ProjectSchemaVersion.latest_for(project)
            check_label_config(version.label_config)
            self.assertEqual(version.label_config, golden(preset_id), preset_id)
            self.assertEqual(
                generate_label_config(parse_schema(presets.preset_json(preset_id))),
                project.label_config,
            )


class TaskDataTests(CustomProjectCase):
    def test_task_data_is_minimal_and_complete(self):
        self.records[0].fields_json = dict(
            self.records[0].fields_json, text="y" * 30000, language_score=None
        )
        self.records[0].save()
        del_key = self.records[1]
        del_key.fields_json = {"text": "no url here"}
        del_key.save()
        project = self.made()
        tasks = Task.objects.filter(project_id=project).order_by("input_data")
        self.assertEqual(tasks.count(), 3)
        expected_keys = {"record_id", "language", "f_text", "f_url", "f_language_score"}
        for task in tasks:
            self.assertEqual(set(task.data), expected_keys, task.data.keys())
            self.assertNotIn("secret_note", json.dumps(task.data))
            self.assertNotIn("never shown", json.dumps(task.data))
            self.assertEqual(task.data["record_id"], task.input_data_id)
            self.assertEqual(task.data["language"], "Bengali")
            for key in expected_keys - {"record_id"}:
                self.assertIsInstance(task.data[key], str, key)
        first, second, third = tasks
        self.assertTrue(first.data["f_text"].endswith(" [truncated]"))
        self.assertEqual(len(first.data["f_text"]), 20000 + len(" [truncated]"))
        self.assertEqual(first.data["f_language_score"], "")
        self.assertEqual(second.data["f_url"], "")
        self.assertEqual(second.data["f_language_score"], "")
        self.assertEqual(third.data["f_language_score"], "0.97")

    def test_no_prediction_user_is_needed(self):
        # the prediction pre-fill of the fixed types looks up a user by a hard-coded address; none exists here
        self.assertFalse(User.objects.filter(email__startswith="prediction").exists())
        info = ProjectRegistry.get_instance().get_input_dataset_and_fields(CUSTOM)
        self.assertIsNone(info["prediction"])
        project = self.made()
        self.assertEqual(Task.objects.filter(project_id=project).count(), 3)
        self.assertEqual(Annotation.objects.filter(task__project_id=project).count(), 0)

    def test_tasks_are_created_from_the_version_the_project_is_bound_to(self):
        project = self.made(
            self.create(self.manager, self.body(schema=presets.preset_json("toxicity")))
        )
        data = Task.objects.filter(project_id=project).first().data
        # the toxicity preset has only a text field
        self.assertEqual(set(data), {"record_id", "language", "f_text"})

    def test_a_task_never_carries_the_record_row(self):
        project = self.made()
        for task in Task.objects.filter(project_id=project):
            text = json.dumps(task.data)
            for word in (
                "fields_json",
                "source_json",
                "content_hash",
                "simhash",
                "private-name",
                "doc-0",
            ):
                self.assertNotIn(word, text)

    def test_a_batch_project_skips_records_that_already_have_a_task_in_a_batch_project(
        self,
    ):
        batch = dict(
            sampling_mode="b",
            sampling_parameters_json={"batch_size": 2, "batch_number": [1]},
        )
        first = self.made(
            self.create(self.manager, self.body(title="batch one", **batch))
        )
        self.assertEqual(Task.objects.filter(project_id=first).count(), 2)
        second = self.made(
            self.create(self.manager, self.body(title="batch two", **batch))
        )
        # the same first two records are already tasked in a batch project: nothing new for the second
        self.assertEqual(Task.objects.filter(project_id=second).count(), 0)
        full = self.made(self.create(self.manager, self.body(title="full one")))
        self.assertEqual(Task.objects.filter(project_id=full).count(), 3)

    def test_pulling_new_items_keeps_the_same_shape(self):
        project = self.made()
        extra = DocumentRecord.objects.create(
            instance_id=self.ds,
            language="English",
            fields_json={
                "text": "late arrival",
                "url": "https://example.test/late",
                "language_score": 1,
                "x": "y",
            },
        )
        with mock.patch(
            "projects.views.add_new_data_items_into_project.delay"
        ) as delay:
            response = self.client_for(self.owner).post(
                "/projects/%d/pull_new_items/" % project.pk
            )
        self.assertEqual(response.status_code, 200, response.content[:300])
        from projects.tasks import add_new_data_items_into_project

        add_new_data_items_into_project(**delay.call_args[1])
        task = Task.objects.get(project_id=project, input_data=extra.pk)
        self.assertEqual(
            set(task.data),
            {"record_id", "language", "f_text", "f_url", "f_language_score"},
        )
        self.assertEqual(task.data["f_language_score"], "1")
        self.assertEqual(task.data["language"], "English")


class TypesRouteTests(CustomProjectCase):
    def test_types_route_hides_custom_unless_asked(self):
        client = self.client_for(self.annotator)
        data = client.get("/projects/types/").json()
        self.assertNotIn("Custom", data)
        flat = [name for domain in data.values() for name in domain["project_types"]]
        self.assertNotIn(CUSTOM, flat)
        self.assertEqual(len(flat), 25)
        shown = client.get("/projects/types/?include_hidden=1").json()
        self.assertIn(CUSTOM, shown["Custom"]["project_types"])
        self.assertEqual(sum(len(d["project_types"]) for d in shown.values()), 26)
        for flag in ("0", "", "true", "yes", "2"):
            data = client.get("/projects/types/?include_hidden=%s" % flag).json()
            self.assertNotIn("Custom", data, flag)

    def test_asking_for_the_type_by_name_still_works(self):
        data = (
            self.client_for(self.annotator)
            .get("/projects/types/?project_type=%s" % CUSTOM)
            .json()
        )
        self.assertEqual(data["project_mode"], "Annotation")
        self.assertEqual(data["output_dataset"]["save_type"], "in_place")

    def test_the_registry_entry_is_valid_and_hidden(self):
        registry = ProjectRegistry.get_instance()
        self.assertTrue(registry.validate_registry())
        entry = registry.project_types[CUSTOM]
        self.assertTrue(entry["hidden_from_type_list"])
        self.assertEqual(entry["domain"], "Custom")
        self.assertEqual(entry["input_dataset"]["class"], "DocumentRecord")
        self.assertEqual(
            entry["input_dataset"]["fields"], ["language", "fields_json", "external_id"]
        )
        self.assertNotIn("prediction", entry["input_dataset"])
        self.assertEqual(
            entry["output_dataset"]["fields"]["annotations"], ["answers_json"]
        )
        self.assertEqual(
            registry.data["Custom"]["description"],
            "Custom questions defined by the project owner",
        )
        hidden = [
            name
            for name, t in registry.project_types.items()
            if t.get("hidden_from_type_list")
        ]
        self.assertEqual(hidden, [CUSTOM])


class FixedTypesTests(CustomProjectCase):
    def test_fixed_project_types_are_unchanged(self):
        body = {
            "title": "fixed one",
            "organization_id": self.org.pk,
            "workspace_id": self.ws_a.pk,
            "project_type": "MonolingualTranslation",
            "project_mode": "Annotation",
            "dataset_id": [],
            "required_annotators_per_task": 1,
            "label_config": HYPERTEXT,
            "sampling_mode": "f",
            "sampling_parameters_json": {},
            "variable_parameters": {},
            "filter_string": "",
            "tgt_language": "Hindi",
            "src_language": "English",
            "annotation_schema": presets.preset_json(PRESET),
        }
        client = self.client_for(self.manager)
        with mock.patch(
            "projects.views.create_parameters_for_task_creation.delay"
        ) as delay:
            response = client.post("/projects/", body, format="json")
        self.assertEqual(response.status_code, 201, response.content[:300])
        delay.assert_called_once()  # queued at once, as before (no on_commit)
        project = Project.objects.get(pk=response.json()["id"])
        registry = ProjectRegistry.get_instance()
        self.assertEqual(
            project.label_config,
            registry.get_label_studio_jsx_payload("MonolingualTranslation"),
        )
        self.assertFalse(ProjectSchemaVersion.objects.filter(project=project).exists())

    def test_a_fixed_project_still_serves_its_stored_config(self):
        good = '<View><Text name="text" value="$text"/></View>'
        self.project_a.label_config = good
        self.project_a.project_type = "MonolingualTranslation"
        self.project_a.project_mode = "Annotation"
        self.project_a.save()
        data = (
            self.client_for(self.manager)
            .get("/projects/%d/" % self.project_a.pk)
            .json()
        )
        self.assertEqual(data["label_config"], good)
        Project.objects.filter(pk=self.project_a.pk).update(label_config=HYPERTEXT)
        data = (
            self.client_for(self.manager)
            .get("/projects/%d/" % self.project_a.pk)
            .json()
        )
        self.assertEqual(
            data["label_config"],
            ProjectRegistry.get_instance().get_label_studio_jsx_payload(
                "MonolingualTranslation"
            ),
        )

    def test_the_project_type_cannot_become_or_stop_being_custom(self):
        custom = self.made()
        client = self.client_for(self.owner)
        for method in ("patch", "put"):
            fixed = Project.objects.get(pk=self.project_a.pk)
            body = {"title": "t", "project_type": CUSTOM}
            if method == "put":
                body = dict(
                    client.get("/projects/%d/" % fixed.pk).json(), project_type=CUSTOM
                )
            response = getattr(client, method)(
                "/projects/%d/" % fixed.pk, body, format="json"
            )
            self.assertEqual(
                response.status_code, 400, (method, response.content[:300])
            )
            fixed.refresh_from_db()
            self.assertNotEqual(fixed.project_type, CUSTOM)
            body = {"title": "t", "project_type": "MonolingualTranslation"}
            if method == "put":
                body = dict(
                    client.get("/projects/%d/" % custom.pk).json(),
                    project_type="MonolingualTranslation",
                )
            response = getattr(client, method)(
                "/projects/%d/" % custom.pk, body, format="json"
            )
            self.assertEqual(
                response.status_code, 400, (method, response.content[:300])
            )
            custom.refresh_from_db()
            self.assertEqual(custom.project_type, CUSTOM)
        # an unrelated edit of a custom project (or the same type again) is fine, and keeps the form
        response = client.patch(
            "/projects/%d/" % custom.pk,
            {"title": "renamed", "project_type": CUSTOM, "label_config": HYPERTEXT},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content[:300])
        custom.refresh_from_db()
        self.assertEqual(custom.title, "renamed")
        self.assertEqual(custom.label_config, golden())
        self.assertEqual(response.json()["label_config"], golden())


class PublishTests(CustomProjectCase):
    def test_publish_stores_version_one_and_the_served_config(self):
        from projects.label_config_source import publish_schema_version

        project = Project.objects.create(
            title="p",
            organization_id=self.org,
            workspace_id=self.ws_a,
            created_by=self.owner,
            project_type=CUSTOM,
            project_mode="Annotation",
        )
        version = publish_schema_version(
            project, presets.preset_json(PRESET), self.owner, preset_id=PRESET
        )
        self.assertEqual((version.version, version.preset_id), (1, PRESET))
        self.assertEqual(version.label_config, golden())
        self.assertEqual(
            version.schema_sha256, schema_sha256(presets.preset_schema(PRESET))
        )
        project.refresh_from_db()
        self.assertEqual(project.label_config, golden())
        self.assertTrue(ProjectSchemaVersion.objects.filter(pk=version.pk).exists())

    def test_a_second_publish_is_refused_until_evolution_exists(self):
        from projects.label_config_source import publish_schema_version

        project = self.made()
        with self.assertRaises(ValueError):
            publish_schema_version(project, presets.preset_json("toxicity"), self.owner)
        self.assertEqual(
            ProjectSchemaVersion.objects.filter(project=project).count(), 1
        )
        project.refresh_from_db()
        self.assertEqual(project.label_config, golden())

    def test_publish_takes_only_the_custom_type(self):
        from projects.label_config_source import publish_schema_version

        with self.assertRaises(ValueError):
            publish_schema_version(
                self.project_a, presets.preset_json(PRESET), self.owner
            )
        self.assertFalse(
            ProjectSchemaVersion.objects.filter(project=self.project_a).exists()
        )

    def test_publish_refuses_a_schema_the_validator_refuses(self):
        from projects.annotation_schema.errors import SchemaError
        from projects.label_config_source import publish_schema_version

        project = Project.objects.create(
            title="p",
            organization_id=self.org,
            workspace_id=self.ws_a,
            created_by=self.owner,
            project_type=CUSTOM,
            project_mode="Annotation",
        )
        bad = presets.preset_json(PRESET)
        bad["title"] = "a<b"
        with self.assertRaises(SchemaError):
            publish_schema_version(project, bad, self.owner)
        self.assertEqual(ProjectSchemaVersion.objects.count(), 0)

    def test_the_version_rows_are_saved_one_by_one(self):
        """bulk_create is refused by the model, so publish must (and does) use save()."""
        project = self.made()
        self.assertEqual(
            ProjectSchemaVersion.objects.filter(project=project).count(), 1
        )
        with self.assertRaises(ValueError):
            ProjectSchemaVersion.objects.bulk_create([ProjectSchemaVersion()])


class AnnotatorFlowTests(CustomProjectCase):
    """The real annotator path: pull tasks, fetch the next one, submit codes."""

    RESULT = [
        {
            "id": "r1",
            "from_name": "q_decision",
            "to_name": "f_text",
            "type": "choices",
            "value": {"choices": ["keep"]},
        },
        {
            "id": "r2",
            "from_name": "q_quality",
            "to_name": "f_text",
            "type": "choices",
            "value": {"choices": ["4"]},
        },
    ]

    def setUp(self):
        super().setUp()
        self.project = self.made()
        Project.objects.filter(pk=self.project.pk).update(is_published=True)
        self.project.annotators.add(self.annotator)
        self.client = self.client_for(self.annotator)

    def test_pull_next_and_submit(self):
        pulled = self.client.post(
            "/projects/%d/assign_new_tasks/" % self.project.pk, {}, format="json"
        )
        self.assertEqual(pulled.status_code, 200, pulled.content[:300])
        response = self.client.post(
            "/projects/%d/next/" % self.project.pk,
            {"mode": "annotation"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content[:300])
        task = response.json()
        self.assertEqual(
            set(task["data"]),
            {"record_id", "language", "f_text", "f_url", "f_language_score"},
        )
        text = json.dumps(task)
        for word in (
            "fields_json",
            "source_json",
            "secret_note",
            "content_hash",
            "private-name",
        ):
            self.assertNotIn(word, text)
        annotation = Annotation.objects.get(
            task_id=task["id"], completed_by=self.annotator
        )
        saved = self.client.patch(
            "/annotation/%d/" % annotation.pk,
            {
                "result": self.RESULT,
                "task_id": task["id"],
                "lead_time": 4.0,
                "annotation_status": "labeled",
            },
            format="json",
        )
        self.assertEqual(saved.status_code, 200, saved.content[:300])
        annotation.refresh_from_db()
        self.assertEqual(annotation.annotation_status, "labeled")
        self.assertEqual(annotation.result[0]["value"], {"choices": ["keep"]})
        self.assertEqual(annotation.result[1]["value"], {"choices": ["4"]})
        self.assertEqual(Task.objects.get(pk=task["id"]).task_status, "annotated")
        again = self.client.get("/task/%d/annotations/" % task["id"])
        self.assertEqual(again.status_code, 200)

    def test_another_annotator_of_the_same_organisation_gets_nothing(self):
        response = self.client_for(self.outsider).post(
            "/projects/%d/assign_new_tasks/" % self.project.pk, {}, format="json"
        )
        self.assertEqual(response.status_code, 404)
        task = Task.objects.filter(project_id=self.project).first()
        self.assertEqual(
            self.client_for(self.outsider).get("/task/%d/" % task.pk).status_code, 404
        )
        self.assertEqual(
            self.client_for(self.annotator_b).get("/task/%d/" % task.pk).status_code,
            404,
        )

    def test_export_in_place_is_refused_until_the_custom_export_exists(self):
        before = list(
            Task.objects.filter(project_id=self.project).values_list(
                "task_status", "output_data"
            )
        )
        response = self.client_for(self.owner).post(
            "/projects/%d/project_export/" % self.project.pk
        )
        self.assertEqual(response.status_code, 400, response.content[:300])
        self.assertIn("message", response.json())
        # a workspace manager is not allowed to export (as for every project type)
        self.assertEqual(
            self.client_for(self.manager)
            .post("/projects/%d/project_export/" % self.project.pk)
            .status_code,
            403,
        )
        self.assertEqual(
            before,
            list(
                Task.objects.filter(project_id=self.project).values_list(
                    "task_status", "output_data"
                )
            ),
        )
        self.assertEqual(
            self.client_for(self.annotator)
            .post("/projects/%d/project_export/" % self.project.pk)
            .status_code,
            403,
        )


class DemoCommandTests(CustomProjectCase):
    def run_demo(self, *args, **options):
        out = io.StringIO()
        with override_settings(PROD_SECURITY=False):
            with mock.patch.dict("os.environ", {"ENV": "dev"}):
                call_command("pipeline_demo", *args, stdout=out, **options)
        return out.getvalue()

    def test_pipeline_demo_command(self):
        output = self.run_demo(
            preset=PRESET, workspace=self.ws_a.pk, annotator=self.annotator.pk
        )
        project = Project.objects.get(title__startswith="Pipeline demo")
        self.assertEqual(project.project_type, CUSTOM)
        self.assertTrue(project.is_published)
        self.assertEqual(project.organization_id, self.org)
        self.assertEqual(project.workspace_id, self.ws_a)
        self.assertIn(self.annotator, project.annotators.all())
        self.assertEqual(Task.objects.filter(project_id=project).count(), 20)
        dataset = project.dataset_id.get()
        self.assertEqual(dataset.dataset_type, "DocumentRecord")
        self.assertEqual(dataset.organisation_id, self.org)
        records = DocumentRecord.objects.filter(instance_id=dataset)
        self.assertEqual(records.count(), 20)
        self.assertEqual(
            ProjectSchemaVersion.latest_for(project).label_config, golden()
        )
        self.assertEqual(project.label_config, golden())
        self.assertIn("/projects/%d" % project.pk, output)
        self.assertNotIn("http", output)
        languages = set(records.values_list("language", flat=True))
        self.assertEqual(languages, {"English", "Bengali"})
        hostile = [r for r in records if "<script" in r.fields_json["text"]]
        self.assertEqual(len(hostile), 1)
        for record in records:
            self.assertEqual(set(record.fields_json), {"text", "url", "language_score"})
            self.assertEqual(record.source_json["kind"], "demo")
        # an annotator can pull and see them
        client = self.client_for(self.annotator)
        self.assertEqual(
            client.post(
                "/projects/%d/assign_new_tasks/" % project.pk, {}, format="json"
            ).status_code,
            200,
        )

    def test_a_failure_half_way_leaves_nothing_behind(self):
        before = (
            Project.objects.count(),
            DatasetInstance.objects.count(),
            DocumentRecord.objects.count(),
        )
        with mock.patch(
            "projects.management.commands.pipeline_demo.create_parameters_for_task_creation",
            side_effect=RuntimeError("boom"),
        ):
            with self.assertRaises(RuntimeError):
                self.run_demo(preset=PRESET)
        self.assertEqual(
            before,
            (
                Project.objects.count(),
                DatasetInstance.objects.count(),
                DocumentRecord.objects.count(),
            ),
        )
        self.assertEqual(ProjectSchemaVersion.objects.count(), 0)

    def test_every_preset_has_demo_rows_that_fit_its_fields(self):
        for preset_id in presets.preset_ids():
            self.run_demo(
                preset=preset_id, workspace=self.ws_a.pk, annotator=self.annotator.pk
            )
            project = Project.objects.get(title="Pipeline demo: %s" % preset_id)
            schema = presets.preset_schema(preset_id)
            sources = {f.source for f in schema.fields}
            records = DocumentRecord.objects.filter(
                instance_id=project.dataset_id.get()
            )
            self.assertEqual(records.count(), 20, preset_id)
            for record in records:
                self.assertEqual(set(record.fields_json), sources, preset_id)
            self.assertEqual(
                Task.objects.filter(project_id=project).count(), 20, preset_id
            )
            self.assertEqual(
                ProjectSchemaVersion.latest_for(project).schema_sha256,
                schema_sha256(schema),
            )

    def test_the_defaults_pick_the_oldest_workspace_and_an_owner(self):
        self.run_demo(preset="toxicity")
        project = Project.objects.get(title="Pipeline demo: toxicity")
        self.assertIsNotNone(project.workspace_id)
        self.assertEqual(
            project.workspace_id.organization_id, project.organization_id.pk
        )
        self.assertEqual(project.annotators.count(), 1)
        person = project.annotators.get()
        self.assertEqual(person.organization_id, project.organization_id.pk)
        self.assertIn(person.role, (User.ORGANIZATION_OWNER, User.ADMIN))

    def test_refuses_on_a_server_with_prod_security(self):
        with override_settings(PROD_SECURITY=True):
            with self.assertRaises(CommandError):
                call_command("pipeline_demo", preset=PRESET, stdout=io.StringIO())
        self.assertFalse(
            Project.objects.filter(title__startswith="Pipeline demo").exists()
        )
        self.assertFalse(
            DatasetInstance.objects.filter(
                instance_name__startswith="Pipeline demo"
            ).exists()
        )
        with override_settings(PROD_SECURITY=True):
            call_command(
                "pipeline_demo", preset=PRESET, allow_prod=True, stdout=io.StringIO()
            )
        self.assertTrue(
            Project.objects.filter(title__startswith="Pipeline demo").exists()
        )

    def test_a_second_run_with_the_same_name_refuses(self):
        self.run_demo(preset=PRESET)
        with self.assertRaises(CommandError):
            self.run_demo(preset=PRESET)
        self.assertEqual(
            Project.objects.filter(title="Pipeline demo: %s" % PRESET).count(), 1
        )
        self.assertEqual(
            DatasetInstance.objects.filter(
                instance_name="Pipeline demo: %s" % PRESET
            ).count(),
            1,
        )
        self.run_demo(preset=PRESET, name="Another demo")
        self.assertTrue(Project.objects.filter(title="Another demo").exists())

    def test_bad_arguments_refuse_and_leave_nothing(self):
        before = (
            Project.objects.count(),
            DatasetInstance.objects.count(),
            DocumentRecord.objects.count(),
        )
        for options in (
            dict(preset="nope"),
            dict(preset=None),
            dict(preset=PRESET, workspace=999999),
            dict(preset=PRESET, workspace=self.ws_b.pk, annotator=self.annotator.pk),
            dict(preset=PRESET, annotator=999999),
            dict(preset=PRESET, annotator=self.annotator_b.pk, workspace=self.ws_a.pk),
            dict(preset=PRESET, name=""),
            dict(preset=PRESET, name="x" * 101),
        ):
            with self.assertRaises(CommandError, msg=str(options)):
                self.run_demo(**options)
        self.assertEqual(
            before,
            (
                Project.objects.count(),
                DatasetInstance.objects.count(),
                DocumentRecord.objects.count(),
            ),
        )

    def test_the_command_is_not_reachable_over_http(self):
        from django.urls import get_resolver

        names = {str(p.pattern) for p in get_resolver().url_patterns}
        self.assertFalse([n for n in names if "demo" in n])
        self.assertEqual(
            self.client_for(self.owner).post("/projects/pipeline_demo/").status_code,
            404,
        )


class MigrationTests(CustomProjectCase):
    def test_the_project_type_choices_change_produces_no_sql(self):
        from .test_pipeline_migrations import sql_of, statements

        self.assertEqual(
            statements(sql_of("projects", "0063_custom_annotation_project_type")), []
        )
        self.assertEqual(
            statements(
                sql_of(
                    "projects", "0063_custom_annotation_project_type", backwards=True
                )
            ),
            [],
        )

    def test_the_migration_only_changes_choices(self):
        migration = MigrationExecutor(connection).loader.get_migration(
            "projects", "0063_custom_annotation_project_type"
        )
        self.assertEqual(
            [
                (type(op).__name__, op.model_name, op.name)
                for op in migration.operations
            ],
            [("AlterField", "project", "project_type")],
        )
        self.assertEqual(
            migration.dependencies, [("projects", "0062_projectschemaversion")]
        )


PROJECTS_BEFORE = ("projects", "0062_projectschemaversion")
PROJECTS_NEW = ("projects", "0063_custom_annotation_project_type")
LIVE_TABLES = [
    "projects_project",
    "projects_projectschemaversion",
    "dataset_datasetbase",
    "dataset_instance",
    "tasks_task",
    "tasks_annotation",
    "organizations_organization",
]


class ForwardAndBackTests(TransactionTestCase):
    """A database that is in use: existing projects first, then forward, back, forward (spec B.15)."""

    def migrate(self, target):
        MigrationExecutor(connection).migrate([target])
        return MigrationExecutor(connection).loader.project_state([target]).apps

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def file_nodes(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT relname, relfilenode FROM pg_class WHERE relname = ANY(%s)",
                [LIVE_TABLES],
            )
            return dict(cursor.fetchall())

    def projects(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT id, title, project_type, label_config FROM projects_project ORDER BY id"
            )
            return cursor.fetchall()

    def test_forward_and_back_on_a_database_with_existing_projects(self):
        apps = self.migrate(PROJECTS_BEFORE)
        Organization = apps.get_model("organizations", "Organization")
        Project = apps.get_model("projects", "Project")
        org = Organization.objects.create(title="Old org")
        for number, kind in enumerate(
            ("MonolingualTranslation", "TextAuditing", "TranslationEditing")
        ):
            Project.objects.create(
                title="Old project %d" % number,
                organization_id=org,
                project_type=kind,
                label_config="<View><Text name='t' value='$text'/></View>",
            )
        before = self.projects()
        nodes = self.file_nodes()
        self.assertEqual(len(before), 3)
        self.assertIn("projects_project", nodes)
        for round_number in (1, 2):
            self.migrate(PROJECTS_NEW)
            self.assertEqual(self.projects(), before, round_number)
            self.assertEqual(
                self.file_nodes(), nodes, "an existing table was rewritten"
            )
            from projects.models import Project as RealProject

            RealProject.objects.create(
                title="New custom %d" % round_number,
                organization_id_id=org.pk,
                project_type=CUSTOM,
                project_mode="Annotation",
            )
            # a project of the new type does not stop the old ones going back (only the choices change)
            self.migrate(PROJECTS_BEFORE)
            self.assertEqual(self.projects()[:3], before, round_number)
            self.assertEqual(
                self.file_nodes(), nodes, "an existing table was rewritten"
            )
            RealProject.objects.filter(title__startswith="New custom").delete()
