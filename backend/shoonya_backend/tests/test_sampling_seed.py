"""Random sampling at project creation is reproducible: it is seeded and the seed is stored in the project's
``sampling_parameters_json`` (``sampling_seed``), so a later audit can draw the same sample again."""
from unittest import mock

from dataset.models import DatasetInstance, SentenceText
from projects.models import Project
from projects.tasks import create_parameters_for_task_creation
from tasks.models import Task

from .helpers import TenantTestCase


class SamplingSeedTests(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.ds = DatasetInstance.objects.create(
            instance_name="pool", organisation_id=self.org, dataset_type="SentenceText"
        )
        for i in range(200):  # (multi-table inheritance: no bulk_create)
            SentenceText.objects.create(instance_id=self.ds, language="English", text="line %d" % i)
        self.counter = 0

    def make_project(self, params=None, mode="r"):
        self.counter += 1
        project = Project.objects.create(
            title="p%d" % self.counter,
            organization_id=self.org,
            workspace_id=self.ws_a,
            created_by=self.owner,
            project_type="MonolingualTranslation",
            sampling_mode=mode,
            sampling_parameters_json=params if params is not None else {"count": 20},
            variable_parameters={"output_language": "Hindi"},
        )
        project.dataset_id.add(self.ds)
        return project

    def run_creation(self, project, params=None):
        create_parameters_for_task_creation(
            project_type="MonolingualTranslation",
            dataset_instance_ids=[self.ds.pk],
            filter_string="",
            sampling_mode=project.sampling_mode,
            sampling_parameters=params if params is not None else project.sampling_parameters_json,
            variable_parameters={"output_language": "Hindi"},
            project_id=project.pk,
            automatic_annotation_creation_mode=None,
        )
        project.refresh_from_db()
        return sorted(Task.objects.filter(project_id=project).values_list("input_data_id", flat=True))

    def test_the_same_seed_gives_the_same_ids(self):
        a = self.make_project({"count": 20, "sampling_seed": 12345})
        b = self.make_project({"count": 20, "sampling_seed": 12345})
        ids_a, ids_b = self.run_creation(a), self.run_creation(b)
        self.assertEqual(len(ids_a), 20)
        self.assertEqual(ids_a, ids_b)

    def test_different_seeds_differ(self):
        a = self.make_project({"count": 20, "sampling_seed": 1})
        b = self.make_project({"count": 20, "sampling_seed": 2})
        self.assertNotEqual(self.run_creation(a), self.run_creation(b))

    def test_a_string_seed_is_accepted(self):
        a = self.make_project({"count": 20, "sampling_seed": "audit-2026"})
        b = self.make_project({"count": 20, "sampling_seed": "audit-2026"})
        self.assertEqual(self.run_creation(a), self.run_creation(b))

    def test_the_default_is_recorded_and_reproduces_the_sample(self):
        a = self.make_project({"count": 20})
        ids = self.run_creation(a)
        seed = a.sampling_parameters_json["sampling_seed"]
        self.assertEqual(a.sampling_parameters_json["count"], 20)  # nothing else is lost
        # an audit draws it again from the stored seed
        again = self.make_project({"count": 20, "sampling_seed": seed})
        self.assertEqual(self.run_creation(again), ids)

    def test_the_default_differs_between_projects(self):
        a, b = self.make_project({"count": 20}), self.make_project({"count": 20})
        self.assertNotEqual(self.run_creation(a), self.run_creation(b))
        self.assertNotEqual(
            a.sampling_parameters_json["sampling_seed"], b.sampling_parameters_json["sampling_seed"]
        )

    def test_the_global_random_state_is_left_alone(self):
        import random

        random.seed(99)
        expected = random.random()
        random.seed(99)
        self.run_creation(self.make_project({"count": 20, "sampling_seed": 5}))
        self.assertEqual(random.random(), expected)

    def test_batch_and_full_modes_record_nothing_new(self):
        batch = self.make_project({"batch_size": 10, "batch_number": [1]}, mode="b")
        self.run_creation(batch)
        self.assertNotIn("sampling_seed", batch.sampling_parameters_json)
        full = self.make_project({}, mode="f")
        self.run_creation(full)
        self.assertNotIn("sampling_seed", full.sampling_parameters_json or {})

    def test_a_fraction_is_reproducible_too(self):
        a = self.make_project({"fraction": 0.1, "sampling_seed": 7})
        b = self.make_project({"fraction": 0.1, "sampling_seed": 7})
        ids_a = self.run_creation(a)
        self.assertEqual(len(ids_a), 20)
        self.assertEqual(ids_a, self.run_creation(b))


class SamplingSeedRouteTests(TenantTestCase):
    def body(self, ds, params):
        return {
            "title": "seeded", "organization_id": self.org.pk, "workspace_id": self.ws_a.pk,
            "project_type": "MonolingualTranslation", "project_mode": "Annotation",
            "dataset_id": [ds.pk], "required_annotators_per_task": 1, "sampling_mode": "r",
            "sampling_parameters_json": params, "variable_parameters": {}, "filter_string": "",
            "tgt_language": "Hindi", "src_language": "English",
        }

    def setUp(self):
        super().setUp()
        self.ds = DatasetInstance.objects.create(
            instance_name="pool", organisation_id=self.org, dataset_type="SentenceText"
        )
        SentenceText.objects.create(instance_id=self.ds, language="English", text="t")

    def create(self, params):
        with mock.patch("projects.views.create_parameters_for_task_creation.delay") as job:
            response = self.client_for(self.owner).post("/projects/", self.body(self.ds, params), format="json")
        return response, job

    def test_a_request_without_a_seed_is_unchanged(self):
        response, job = self.create({"count": 1})
        self.assertEqual(response.status_code, 201, response.content[:200])
        self.assertEqual(job.call_args[1]["sampling_parameters"], {"count": 1})

    def test_a_null_seed_means_no_seed(self):
        response, job = self.create({"count": 1, "sampling_seed": None})
        self.assertEqual(response.status_code, 201, response.content[:200])

    def test_a_seed_is_passed_through_and_stored(self):
        response, job = self.create({"count": 1, "sampling_seed": 42})
        self.assertEqual(response.status_code, 201, response.content[:200])
        self.assertEqual(job.call_args[1]["sampling_parameters"]["sampling_seed"], 42)
        project = Project.objects.get(pk=response.json()["id"])
        self.assertEqual(project.sampling_parameters_json["sampling_seed"], 42)

    def test_a_bad_seed_is_refused_before_anything_is_created(self):
        for bad in (1.5, True, [1], {"a": 1}, "x" * 100, "", -1, 2 ** 70):
            response, job = self.create({"count": 1, "sampling_seed": bad})
            self.assertEqual(response.status_code, 400, repr(bad))
            job.assert_not_called()
        self.assertFalse(Project.objects.filter(title="seeded").exists())


class NumericTextSeedTests(SamplingSeedTests):
    """M5: the text "5" and the integer 5 are the same seed."""

    def test_a_numeric_text_seed_equals_the_integer(self):
        a = self.make_project({"count": 20, "sampling_seed": 5})
        b = self.make_project({"count": 20, "sampling_seed": "5"})
        ids = self.run_creation(a)
        self.assertEqual(ids, self.run_creation(b))
        self.assertEqual(b.sampling_parameters_json["sampling_seed"], 5)
        c = self.make_project({"count": 20, "sampling_seed": "05"})  # not a plain number: its own text seed
        self.assertNotEqual(ids, self.run_creation(c))
