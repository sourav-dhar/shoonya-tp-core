"""P1-4a, review round 1 (PR 28): the gaps the reviewer found, each as a test that fails on the code of the first round.

Important 1  metadata_json cannot carry an automatic-annotation mode on a custom project (POST, PATCH, PUT)
Important 2  at most 50 datasets in a custom create, refused before the ids are parsed
Minor 3      project_mode of a custom project cannot change; schema and preset_id must agree; sampling arguments are
             checked at create; one unreadable record does not abort the batch silently
Minor 7a     numeric lookups on a JSON key (a string compare in the database) are refused in a custom filter_string
Minor 7b     a withdrawn record never becomes a task (create, pull_new_items)
Minor 9      the list pages read the active versions with one query
Minor 11     pipeline_demo also needs ENV dev or ci
"""

import io
import os
import time
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from dataset.models import DocumentRecord
from projects.annotation_schema import presets
from projects.models import Project, ProjectSchemaVersion
from tasks.models import Task

from .test_pipeline_custom_project import CUSTOM, PRESET, CustomProjectCase, golden


class MetadataTests(CustomProjectCase):
    EVIL = {"automatic_annotation_creation_mode": "supercheck"}

    def test_create_refuses_an_automatic_annotation_mode_in_metadata_json(self):
        for metadata in (
            self.EVIL,
            {"automatic_annotation_creation_mode": ""},
            {"automatic_annotation_x": 1},
            {"note": "fine", "automatic_annotation_creation_mode": None},
        ):
            before = Project.objects.count()
            response = self.create(
                self.manager, self.body(metadata_json=metadata), run_tasks=False
            )
            self.assertEqual(
                response.status_code, 400, (metadata, response.content[:300])
            )
            self.assertEqual(Project.objects.count(), before, metadata)

    def test_other_metadata_is_still_accepted(self):
        project = self.made(
            self.create(
                self.manager,
                self.body(metadata_json={"note": "hello"}),
                run_tasks=False,
            )
        )
        self.assertEqual(project.metadata_json, {"note": "hello"})

    def test_patch_and_put_refuse_it_on_a_custom_project_only(self):
        custom = self.made()
        client = self.client_for(self.owner)
        for method in ("patch", "put"):
            body = {"title": "t", "metadata_json": self.EVIL}
            if method == "put":
                body = dict(
                    client.get("/projects/%d/" % custom.pk).json(),
                    metadata_json=self.EVIL,
                )
            response = getattr(client, method)(
                "/projects/%d/" % custom.pk, body, format="json"
            )
            self.assertEqual(
                response.status_code, 400, (method, response.content[:300])
            )
            custom.refresh_from_db()
            self.assertNotIn(
                "automatic_annotation_creation_mode", custom.metadata_json or {}
            )
        # a fixed project keeps the behaviour it has today
        response = client.patch(
            "/projects/%d/" % self.project_a.pk,
            {"title": "t", "metadata_json": self.EVIL},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content[:300])


class DatasetListTests(CustomProjectCase):
    def test_more_than_fifty_datasets_are_refused_before_parsing(self):
        for count in (51, 1000):
            before = Project.objects.count()
            response = self.create(
                self.manager,
                self.body(dataset_id=[self.ds.pk] * count),
                run_tasks=False,
            )
            self.assertEqual(response.status_code, 400, (count, response.content[:200]))
            self.assertEqual(Project.objects.count(), before)
        # exactly the cap is not refused for its length (a repeated id is the same dataset)
        response = self.create(
            self.manager, self.body(dataset_id=[self.ds.pk] * 50), run_tasks=False
        )
        self.assertEqual(response.status_code, 201, response.content[:300])

    def test_a_long_list_of_ids_is_refused_before_any_id_is_parsed(self):
        """The reviewer sent 1,000,000 ids (4 s of CPU in the id loop; on the first-round code the whole request
        used so much memory that the test process was killed, so the suite uses 20,000)."""
        body = self.body(dataset_id=list(range(1, 20001)))
        with mock.patch("projects.views.parse_plain_id") as parse:
            started = time.process_time()
            response = self.create(self.manager, body, run_tasks=False)
            spent = time.process_time() - started
        self.assertEqual(response.status_code, 400, response.content[:200])
        parse.assert_not_called()
        self.assertLess(spent, 5)


class ModeAndPresetTests(CustomProjectCase):
    def test_the_project_mode_of_a_custom_project_cannot_change(self):
        custom = self.made()
        client = self.client_for(self.owner)
        for method in ("patch", "put"):
            body = {"title": "t", "project_mode": "Collection"}
            if method == "put":
                body = dict(
                    client.get("/projects/%d/" % custom.pk).json(),
                    project_mode="Collection",
                )
            response = getattr(client, method)(
                "/projects/%d/" % custom.pk, body, format="json"
            )
            self.assertEqual(
                response.status_code, 400, (method, response.content[:300])
            )
            custom.refresh_from_db()
            self.assertEqual(custom.project_mode, "Annotation")
        ok = client.patch(
            "/projects/%d/" % custom.pk,
            {"title": "x", "project_mode": "Annotation"},
            format="json",
        )
        self.assertEqual(ok.status_code, 200)

    def test_schema_and_preset_id_must_agree(self):
        different = presets.preset_json("toxicity")
        before = Project.objects.count()
        response = self.create(
            self.manager, self.body(schema=different, preset_id=PRESET), run_tasks=False
        )
        self.assertEqual(response.status_code, 400, response.content[:300])
        self.assertIn("one of them", response.json()["message"])
        self.assertEqual(Project.objects.count(), before)
        # the same schema as the preset: accepted, and the id is recorded
        project = self.made(
            self.create(self.manager, self.body(preset_id=PRESET), run_tasks=False)
        )
        self.assertEqual(ProjectSchemaVersion.latest_for(project).preset_id, PRESET)

    def test_a_schema_that_is_a_preset_with_edits_records_no_preset(self):
        edited = presets.preset_json(PRESET)
        edited["title"] = "My own title"
        project = self.made(
            self.create(self.manager, self.body(schema=edited), run_tasks=False)
        )
        self.assertEqual(ProjectSchemaVersion.latest_for(project).preset_id, "")


class SamplingTests(CustomProjectCase):
    def refused(self, **extra):
        before = Project.objects.count()
        response = self.create(self.manager, self.body(**extra), run_tasks=False)
        self.assertEqual(response.status_code, 400, (extra, response.content[:300]))
        self.assertEqual(Project.objects.count(), before, extra)

    def test_bad_sampling_is_refused_without_a_row(self):
        for mode in ("x", 5, "R", ["f"]):
            self.refused(sampling_mode=mode)
        # an unknown mode is refused even when its parameters would suit another mode
        self.refused(sampling_mode="x", sampling_parameters_json={"batch_size": 2})
        self.refused(sampling_mode="x", sampling_parameters_json={"count": 1})
        for params in ("abc", [1], 7):
            self.refused(sampling_mode="f", sampling_parameters_json=params)
        for params in (
            None,
            {},
            {"count": 0},
            {"count": -1},
            {"count": 4},
            {"count": True},
            {"count": "2"},
            {"count": 1.5},
            {"fraction": 0},
            {"fraction": 1.5},
            {"fraction": "x"},
        ):
            self.refused(sampling_mode="r", sampling_parameters_json=params)
        for params in (
            None,
            {},
            {"batch_size": 0},
            {"batch_size": "2"},
            {"batch_size": True},
            {"batch_size": 2, "batch_number": [0]},
            {"batch_size": 2, "batch_number": ["1"]},
            {"batch_size": 2, "batch_number": [True]},
            {"batch_size": 2, "batch_number": 1},
        ):
            self.refused(sampling_mode="b", sampling_parameters_json=params)

    def test_good_sampling_is_accepted(self):
        for extra in (
            dict(sampling_mode="f", sampling_parameters_json={}),
            dict(sampling_mode="r", sampling_parameters_json={"count": 3}),
            dict(
                sampling_mode="r",
                sampling_parameters_json={"count": 1, "sampling_seed": 5},
            ),
            dict(sampling_mode="r", sampling_parameters_json={"fraction": 0.5}),
            dict(sampling_mode="b", sampling_parameters_json={"batch_size": 2}),
            dict(
                sampling_mode="b",
                sampling_parameters_json={"batch_size": 2, "batch_number": [1, 2]},
            ),
        ):
            response = self.create(
                self.manager, self.body(title=str(extra), **extra), run_tasks=False
            )
            self.assertEqual(response.status_code, 201, (extra, response.content[:300]))

    def test_one_unreadable_record_does_not_abort_the_batch(self):
        DocumentRecord.objects.filter(pk=self.records[1].pk).update(
            fields_json=["not", "an", "object"]
        )
        client = self.client_for(self.manager)
        with mock.patch(
            "projects.views.create_parameters_for_task_creation.delay",
            side_effect=lambda **kw: __import__(
                "projects.tasks", fromlist=["x"]
            ).create_parameters_for_task_creation(**kw),
        ):
            with self.assertLogs("projects.tasks", level="WARNING") as logs:
                with self.captureOnCommitCallbacks(execute=True):
                    response = client.post("/projects/", self.body(), format="json")
        self.assertEqual(response.status_code, 201, response.content[:300])
        project = Project.objects.get(pk=response.json()["id"])
        self.assertEqual(
            sorted(
                Task.objects.filter(project_id=project).values_list(
                    "input_data", flat=True
                )
            ),
            sorted([self.records[0].pk, self.records[2].pk]),
        )
        text = "\n".join(logs.output)
        self.assertIn("1 of 3", text)
        self.assertIn(str(self.records[1].pk), text)


class FilterTests(CustomProjectCase):
    def test_numeric_lookups_on_json_keys_are_refused(self):
        for operator in ("gt", "gte", "lt", "lte"):
            before = Project.objects.count()
            response = self.create(
                self.manager,
                self.body(
                    filter_string="fields_json__language_score__%s=0.99" % operator
                ),
                run_tasks=False,
            )
            self.assertEqual(
                response.status_code, 400, (operator, response.content[:300])
            )
            self.assertIn("not supported", response.json()["message"])
            self.assertEqual(Project.objects.count(), before)

    def test_text_lookups_on_json_keys_and_numeric_lookups_on_real_columns_still_work(
        self,
    ):
        for flt in (
            "fields_json__url__icontains=example",
            "fields_json__language_score=0.97",
            "language=Bengali",
        ):
            response = self.create(
                self.manager, self.body(title=flt, filter_string=flt), run_tasks=False
            )
            self.assertEqual(response.status_code, 201, (flt, response.content[:300]))

    def test_patching_the_filter_string_of_a_custom_project_is_checked_too(self):
        project = self.made()
        response = self.client_for(self.owner).patch(
            "/projects/%d/" % project.pk,
            {"filter_string": "fields_json__language_score__gte=0.99"},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.content[:300])


class WithdrawnTests(CustomProjectCase):
    def test_withdrawn_records_do_not_become_tasks(self):
        DocumentRecord.objects.filter(pk=self.records[0].pk).update(
            withdrawn_at=timezone.now()
        )
        project = self.made()
        self.assertEqual(
            sorted(
                Task.objects.filter(project_id=project).values_list(
                    "input_data", flat=True
                )
            ),
            sorted([self.records[1].pk, self.records[2].pk]),
        )

    def test_pull_new_items_skips_them_too(self):
        project = self.made()
        late = DocumentRecord.objects.create(
            instance_id=self.ds,
            language="English",
            fields_json={"text": "withdrawn late"},
        )
        DocumentRecord.objects.filter(pk=late.pk).update(withdrawn_at=timezone.now())
        fresh = DocumentRecord.objects.create(
            instance_id=self.ds, language="English", fields_json={"text": "fresh late"}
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
        self.assertTrue(
            Task.objects.filter(project_id=project, input_data=fresh.pk).exists()
        )
        self.assertFalse(
            Task.objects.filter(project_id=project, input_data=late.pk).exists()
        )


class ListQueryTests(CustomProjectCase):
    def versions_queries(self, url, user):
        client = self.client_for(user)
        with CaptureQueriesContext(connection) as context:
            response = client.get(url)
        self.assertEqual(response.status_code, 200)
        return len(
            [
                q
                for q in context.captured_queries
                if "projects_projectschemaversion" in q["sql"]
            ]
        )

    def test_the_lists_read_the_versions_with_one_query(self):
        for number in range(5):
            project = self.made(
                self.create(
                    self.manager, self.body(title="list %d" % number), run_tasks=False
                )
            )
            Project.objects.filter(pk=project.pk).update(is_published=True)
        for url in ("/projects/", "/projects/projects_list/optimized/"):
            self.assertLessEqual(self.versions_queries(url, self.owner), 1, url)
        data = self.client_for(self.owner).get("/projects/").json()
        self.assertEqual(
            [p["label_config"] for p in data if p["project_type"] == CUSTOM],
            [golden()] * 5,
        )


class DemoEnvTests(CustomProjectCase):
    def run_demo(self, env, **options):
        out = io.StringIO()
        with override_settings(PROD_SECURITY=False):
            with mock.patch.dict(os.environ, {"ENV": env} if env is not None else {}):
                if env is None:
                    os.environ.pop("ENV", None)
                call_command("pipeline_demo", preset=PRESET, stdout=out, **options)

    def test_refuses_unless_env_is_dev_or_ci(self):
        for env in ("prod", "production", "staging", "", None, "Dev "):
            with self.assertRaises(CommandError, msg=repr(env)):
                self.run_demo(env)
        self.assertFalse(
            Project.objects.filter(title__startswith="Pipeline demo").exists()
        )

    def test_dev_and_ci_are_accepted_and_allow_prod_overrides(self):
        self.run_demo("dev")
        self.run_demo("ci", name="second demo")
        self.run_demo("prod", name="third demo", allow_prod=True)
        self.assertEqual(Project.objects.filter(project_type=CUSTOM).count(), 3)
