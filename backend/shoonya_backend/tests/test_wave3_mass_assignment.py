"""Writable identity and relationship fields (review 3: C2 and Important 2/3).

Each test sends a request that tries to move an object across organisations, to change who wrote it
or what it is, and checks that the stored data is exactly what it was.
"""
from unittest import mock

from dataset.models import DatasetInstance, SentenceText
from projects.models import Project
from tasks.models import (
    ANNOTATOR_ANNOTATION,
    REVIEWER_ANNOTATION,
    Annotation,
    Prediction,
    Task,
)
from users.models import User
from workspaces.models import Workspace

from .helpers import TenantTestCase


class AnnotationFieldTests(TenantTestCase):
    """C2: PATCH /annotation/<id>/ wrote every model field."""

    def patch(self, **fields):
        body = {
            "task_id": self.task_a.id,
            "result": [{"value": {"text": ["edited"]}}],
            "annotation_status": "draft",
            "lead_time": 3,
        }
        body.update(fields)
        return self.client_for(self.annotator).patch(
            f"/annotation/{self.annotation_a.id}/", body, format="json"
        )

    def test_the_task_cannot_be_moved_to_another_organisations_task(self):
        response = self.patch(task=self.task_b.id)
        self.assertEqual(response.status_code, 200, response.content)
        self.annotation_a.refresh_from_db()
        self.assertEqual(self.annotation_a.task_id, self.task_a.id)
        self.assertEqual(self.annotation_a.result[0]["value"]["text"], ["edited"])  # content did save

    def test_author_type_and_parent_cannot_be_rewritten(self):
        response = self.patch(
            completed_by=self.reviewer.id,
            annotation_type=REVIEWER_ANNOTATION,
            parent_annotation=self.annotation_b.id,
            annotation_source=2,
            annotated_at="2001-01-01T00:00:00Z",
            created_at="2001-01-01T00:00:00Z",
            id=99999,
        )
        self.assertEqual(response.status_code, 200, response.content)
        original_source = self.annotation_a.annotation_source
        self.annotation_a.refresh_from_db()
        self.assertEqual(self.annotation_a.completed_by_id, self.annotator.id)
        self.assertEqual(self.annotation_a.annotation_type, ANNOTATOR_ANNOTATION)
        self.assertIsNone(self.annotation_a.parent_annotation_id)
        self.assertEqual(self.annotation_a.annotation_source, original_source)
        self.assertIsNone(self.annotation_a.annotated_at)
        self.assertEqual(self.annotation_a.id, response.json()["id"])
        self.assertEqual(response.json()["completed_by"], self.annotator.id)

    def test_put_is_refused(self):
        response = self.client_for(self.annotator).put(
            f"/annotation/{self.annotation_a.id}/",
            {"task": self.task_b.id, "result": [], "completed_by": self.annotator.id},
            format="json",
        )
        self.assertEqual(response.status_code, 405)

    def test_create_ignores_type_and_parent_for_a_plain_annotation(self):
        task = Task.objects.create(project_id=self.project_a, data={"text": "second"})
        task.annotation_users.add(self.annotator)
        response = self.client_for(self.annotator).post(
            "/annotation/",
            {
                "task": task.id,
                "completed_by": self.annotator.id,
                "result": [],
                "lead_time": 1,
                "annotation_status": "draft",
                "annotation_type": REVIEWER_ANNOTATION,
                "parent_annotation": self.annotation_b.id,
                "annotated_at": "2001-01-01T00:00:00Z",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        created = Annotation.objects.get(pk=response.json()["id"])
        self.assertEqual(created.annotation_type, ANNOTATOR_ANNOTATION)
        self.assertIsNone(created.parent_annotation_id)
        self.assertIsNone(created.annotated_at)

    def test_a_second_annotator_of_the_task_cannot_overwrite_the_first(self):
        other = self.make_user("second@a.test", User.ANNOTATOR)
        self.project_a.annotators.add(other)
        self.task_a.annotation_users.add(other)
        response = self.client_for(other).patch(
            f"/annotation/{self.annotation_a.id}/",
            {"task_id": self.task_a.id, "result": [{"tampered": 1}], "annotation_status": "draft", "lead_time": 1},
            format="json",
        )
        self.assertEqual(response.status_code, 403, response.content)
        self.annotation_a.refresh_from_db()
        self.assertEqual(self.annotation_a.result, [])

    def test_a_prediction_cannot_move_to_another_task(self):
        prediction = Prediction.objects.create(task=self.task_a, result={})
        response = self.client_for(self.owner).patch(
            f"/prediction/{prediction.id}/", {"task": self.task_b.id, "result": {"x": 1}}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.content)
        prediction.refresh_from_db()
        self.assertEqual(prediction.task_id, self.task_a.id)
        self.assertEqual(prediction.result, {"x": 1})


class TaskFieldTests(TenantTestCase):
    """Important 2: task relationship fields."""

    def test_patch_cannot_move_a_task_or_reassign_people(self):
        response = self.client_for(self.manager).patch(
            f"/task/{self.task_a.id}/",
            {
                "project_id": self.project_b.id,
                "annotation_users": [self.annotator_b.id],
                "review_user": self.reviewer_b.id,
                "super_check_user": self.annotator_b.id,
                "correct_annotation": self.annotation_b.id,
                "data": {"text": "edited by manager"},
                "task_status": "incomplete",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.task_a.refresh_from_db()
        self.assertEqual(self.task_a.project_id_id, self.project_a.id)
        self.assertEqual(list(self.task_a.annotation_users.values_list("pk", flat=True)), [self.annotator.id])
        self.assertEqual(self.task_a.review_user_id, self.reviewer.id)
        self.assertEqual(self.task_a.super_check_user_id, self.checker.id)
        self.assertIsNone(self.task_a.correct_annotation_id)
        self.assertEqual(self.task_a.data, {"text": "edited by manager"})  # content and status do save
        self.assertEqual(self.task_a.task_status, "incomplete")

    def create(self, **fields):
        body = {"project_id": self.project_a.id, "data": {"text": "new"}}
        body.update(fields)
        return self.client_for(self.manager).post("/task/", body, format="json")

    def test_create_refuses_people_of_another_organisation(self):
        before = Task.objects.count()
        for fields in (
            {"annotation_users": [self.annotator_b.id]},
            {"annotation_users": [self.annotator.id, self.annotator_b.id]},
            {"review_user": self.reviewer_b.id},
            {"super_check_user": self.annotator_b.id},
        ):
            response = self.create(**fields)
            self.assertEqual(response.status_code, 400, (fields, response.content))
        self.assertEqual(Task.objects.count(), before)

    def test_create_refuses_data_items_of_another_organisation(self):
        ds_b = DatasetInstance.objects.create(
            instance_name="B data", organisation_id=self.other_org, dataset_type="SentenceText"
        )
        item_b = SentenceText.objects.create(instance_id=ds_b, language="English", text="org B dataset secret")
        before = Task.objects.count()
        for field in ("input_data", "output_data"):
            response = self.create(**{field: item_b.id})
            self.assertEqual(response.status_code, 400, (field, response.content))
        self.assertEqual(Task.objects.count(), before)

    def test_create_with_own_people_works(self):
        response = self.create(annotation_users=[self.annotator.id], review_user=self.reviewer.id)
        self.assertEqual(response.status_code, 201, response.content)

    def test_assign_route_refuses_people_of_another_organisation(self):
        response = self.client_for(self.manager).post(
            f"/task/{self.task_a.id}/assign/", {"user_ids": [self.annotator_b.id]}, format="json"
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(self.task_a.annotation_users.filter(pk=self.annotator_b.pk).exists())


class ProjectFieldTests(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.ds_a = DatasetInstance.objects.create(
            instance_name="A data", organisation_id=self.org, dataset_type="SentenceText"
        )
        self.ds_b = DatasetInstance.objects.create(
            instance_name="B data", organisation_id=self.other_org, dataset_type="SentenceText"
        )

    def test_patch_cannot_change_organisation_workspace_or_datasets(self):
        response = self.client_for(self.manager).patch(
            f"/projects/{self.project_a.id}/",
            {
                "organization_id": self.other_org.id,
                "workspace_id": self.ws_b.id,
                "dataset_id": [self.ds_b.pk],
                "created_by": self.other_owner.id,
                "title": "renamed",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.project_a.refresh_from_db()
        self.assertEqual(self.project_a.organization_id_id, self.org.id)
        self.assertEqual(self.project_a.workspace_id_id, self.ws_a.id)
        self.assertEqual(self.project_a.created_by_id, self.owner.id)
        self.assertFalse(self.project_a.dataset_id.filter(pk=self.ds_b.pk).exists())
        self.assertEqual(self.project_a.title, "renamed")  # ordinary fields do save

    def create(self, **fields):
        body = {
            "title": "New",
            "description": "d",
            "organization_id": self.org.id,
            "workspace_id": self.ws_a.id,
            "project_type": "MonolingualTranslation",
            "project_mode": "Collection",
            "dataset_id": [],
            "sampling_mode": "f",
        }
        body.update(fields)
        return self.client_for(self.owner).post("/projects/", body, format="json")

    def test_create_with_another_organisations_dataset_is_refused(self):
        before = Project.objects.count()
        with mock.patch("projects.views.create_parameters_for_task_creation.delay") as job:
            for mode in ("Collection", "Annotation"):
                response = self.create(dataset_id=[self.ds_b.pk], project_mode=mode)
                self.assertEqual(response.status_code, 400, response.content)
            self.assertFalse(job.called)
        self.assertEqual(Project.objects.count(), before)

    def test_create_in_another_organisations_workspace_is_refused(self):
        before = Project.objects.count()
        response = self.create(workspace_id=self.ws_b.id)
        self.assertIn(response.status_code, (403, 404))
        response = self.create(organization_id=self.other_org.id, workspace_id=self.ws_b.id)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Project.objects.count(), before)

    def test_create_with_own_dataset_works(self):
        with mock.patch("projects.views.create_parameters_for_task_creation.delay") as job:
            response = self.create(dataset_id=[self.ds_a.pk], project_mode="Annotation")
            self.assertEqual(response.status_code, 201, response.content)
            self.assertTrue(job.called)

    def test_people_of_another_organisation_cannot_be_added(self):
        for route, user in (
            ("add_project_annotators", self.annotator_b),
            ("add_project_reviewers", self.reviewer_b),
            ("add_project_supercheckers", self.annotator_b),
        ):
            response = self.client_for(self.owner).post(
                f"/projects/{self.project_a.id}/{route}/", {"ids": [user.id]}, format="json"
            )
            self.assertEqual(response.status_code, 404, (route, response.content))
        self.assertFalse(self.project_a.annotators.filter(pk=self.annotator_b.pk).exists())
        self.assertFalse(self.project_a.annotation_reviewers.filter(pk=self.reviewer_b.pk).exists())
        self.assertFalse(self.project_a.review_supercheckers.filter(pk=self.annotator_b.pk).exists())

    def test_export_into_another_organisations_dataset_is_refused(self):
        self.project_a.project_type = "MonolingualTranslation"
        self.project_a.save()
        with mock.patch("projects.views.export_project_new_record.delay") as job:
            response = self.client_for(self.owner).post(
                f"/projects/{self.project_a.id}/project_export/",
                {"export_dataset_instance_id": self.ds_b.pk},
                format="json",
            )
            self.assertEqual(response.status_code, 404, response.content)
            self.assertFalse(job.called)
            own = self.client_for(self.owner).post(
                f"/projects/{self.project_a.id}/project_export/",
                {"export_dataset_instance_id": DatasetInstance.objects.create(
                    instance_name="own target", organisation_id=self.org, dataset_type="TranslationPair"
                ).pk},
                format="json",
            )
            self.assertNotEqual(own.status_code, 404, own.content)


class WorkspaceFieldTests(TenantTestCase):
    def test_a_workspace_cannot_move_to_another_organisation(self):
        for method in ("patch", "put"):
            response = getattr(self.client_for(self.manager), method)(
                f"/workspaces/{self.ws_a.id}/",
                {
                    "organization": self.other_org.id,
                    "created_by": self.other_owner.id,
                    "workspace_name": "renamed-" + method,
                },
                format="json",
            )
            self.assertEqual(response.status_code, 200, (method, response.content))
            self.ws_a.refresh_from_db()
            self.assertEqual(self.ws_a.organization_id, self.org.id)
            self.assertEqual(self.ws_a.created_by_id, self.owner.id)
            self.assertEqual(self.ws_a.workspace_name, "renamed-" + method)

    def test_a_manager_of_another_organisation_cannot_be_assigned(self):
        response = self.client_for(self.owner).post(
            f"/workspaces/{self.ws_a.id}/assign_manager/", {"ids": [self.manager_b.id]}, format="json"
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(self.ws_a.managers.filter(pk=self.manager_b.pk).exists())

    def test_a_member_of_another_organisation_cannot_be_added(self):
        response = self.client_for(self.owner).post(
            f"/workspaces/{self.ws_a.id}/addmembers/", {"user_id": str(self.annotator_b.id)}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.ws_a.members.filter(pk=self.annotator_b.pk).exists())


class DatasetFieldTests(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.ds_a = DatasetInstance.objects.create(
            instance_name="A data", organisation_id=self.org, dataset_type="SentenceText"
        )
        self.ds_b = DatasetInstance.objects.create(
            instance_name="B data", organisation_id=self.other_org, dataset_type="SentenceText"
        )
        self.item_a = SentenceText.objects.create(instance_id=self.ds_a, language="English", text="a")

    def test_a_dataset_cannot_be_created_in_another_organisation(self):
        before = DatasetInstance.objects.count()
        response = self.client_for(self.owner).post(
            "/data/instances/",
            {"instance_name": "x", "organisation_id": self.other_org.id, "dataset_type": "SentenceText"},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(DatasetInstance.objects.count(), before)

    def test_a_dataset_cannot_move_or_take_foreign_users(self):
        response = self.client_for(self.owner).patch(
            f"/data/instances/{self.ds_a.pk}/",
            {"organisation_id": self.other_org.id, "instance_name": "renamed"},
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.content)
        response = self.client_for(self.owner).patch(
            f"/data/instances/{self.ds_a.pk}/", {"users": [self.manager_b.id]}, format="json"
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.ds_a.refresh_from_db()
        self.assertEqual(self.ds_a.organisation_id_id, self.org.id)
        self.assertEqual(self.ds_a.instance_name, "A data")
        self.assertFalse(self.ds_a.users.filter(pk=self.manager_b.pk).exists())

    def test_managers_of_another_organisation_cannot_be_added(self):
        response = self.client_for(self.owner).post(
            f"/data/instances/{self.ds_a.pk}/addworkspacemanagers/", {"ids": [self.manager_b.id]}, format="json"
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(self.ds_a.users.filter(pk=self.manager_b.pk).exists())

    def test_a_data_item_cannot_move_into_or_be_created_in_another_dataset(self):
        response = self.client_for(self.owner).patch(
            f"/data/dataitems/{self.item_a.pk}/", {"instance_id": self.ds_b.pk}, format="json"
        )
        self.assertEqual(response.status_code, 400, response.content)
        response = self.client_for(self.owner).post(
            "/data/dataitems/", {"instance_id": self.ds_b.pk}, format="json"
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.item_a.refresh_from_db()
        self.assertEqual(self.item_a.instance_id_id, self.ds_a.pk)
        self.assertEqual(SentenceText.objects.filter(instance_id=self.ds_b).count(), 0)
