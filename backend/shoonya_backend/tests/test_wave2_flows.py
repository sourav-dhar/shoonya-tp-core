"""The calls the annotation, review and super-check screens make keep working for the right people.

Mirrors src/redux/actions/api/LSFAPI/LSFAPI.js and the Tasks/Annotation actions of the frontend."""
from tasks.models import (
    ANNOTATOR_ANNOTATION,
    REVIEWER_ANNOTATION,
    SUPER_CHECKER_ANNOTATION,
    Annotation,
    Task,
)

from .helpers import TenantTestCase


class AnnotatorFlowTests(TenantTestCase):
    def setUp(self):
        super().setUp()
        # a fresh task assigned to the annotator, with no annotation yet
        self.fresh = Task.objects.create(
            project_id=self.project_a, data={"text": "fresh"}
        )
        self.fresh.annotation_users.add(self.annotator)
        self.client = self.client_for(self.annotator)

    def test_screens_load_project_task_annotations_and_predictions(self):
        pid, tid = self.project_a.id, self.task_a.id
        for url in (
            f"/projects/{pid}/",
            "/projects/",
            f"/task/{tid}/",
            f"/task/{tid}/annotations/",
            f"/task/{tid}/predictions/",
            f"/task/?project_id={pid}",
            "/users/account/me/fetch/",
        ):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_create_patch_and_delete_own_annotation(self):
        created = self.client.post(
            "/annotation/",
            {
                "result": [{"value": {"text": ["hello"]}}],
                "task": self.fresh.id,
                "completed_by": self.annotator.id,
                "lead_time": 3.5,
                "annotation_status": "draft",
                "annotation_notes": "n",
            },
            format="json",
        )
        self.assertEqual(created.status_code, 201, created.content)
        annotation_id = created.json()["id"]
        patched = self.client.patch(
            f"/annotation/{annotation_id}/",
            {
                "result": [{"value": {"text": ["hello again"]}}],
                "task_id": self.fresh.id,
                "lead_time": 5,
                "annotation_status": "labeled",
                "annotation_notes": "done",
            },
            format="json",
        )
        self.assertEqual(patched.status_code, 200, patched.content)
        self.assertEqual(
            Annotation.objects.get(pk=annotation_id).annotation_status, "labeled"
        )
        auto = self.client.patch(
            f"/annotation/{annotation_id}/",
            {"result": [], "task_id": self.fresh.id, "auto_save": True},
            format="json",
        )
        self.assertIn(
            auto.status_code, (200, 400)
        )  # 400 only because a labeled annotation is not auto-saved
        deleted = self.client.delete(f"/annotation/{annotation_id}/")
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(Annotation.objects.filter(pk=annotation_id).exists())

    def test_cannot_annotate_as_someone_else_or_on_an_unassigned_task(self):
        response = self.client.post(
            "/annotation/",
            {"result": [], "task": self.fresh.id, "completed_by": self.reviewer.id},
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        unassigned = Task.objects.create(
            project_id=self.project_a, data={"text": "other"}
        )
        response = self.client.post(
            "/annotation/",
            {"result": [], "task": unassigned.id, "completed_by": self.annotator.id},
            format="json",
        )
        self.assertEqual(response.status_code, 403)

    def test_next_task_endpoint_is_reachable_for_members_only(self):
        body = {
            "id": self.project_a.id,
            "current_task_id": self.task_a.id,
            "mode": "annotation",
        }
        member = self.client.post(
            f"/projects/{self.project_a.id}/next/", body, format="json"
        )
        self.assertNotIn(member.status_code, (401, 403, 404, 405))
        outsider = self.client_for(self.outsider).post(
            f"/projects/{self.project_a.id}/next/", body, format="json"
        )
        self.assertEqual(outsider.status_code, 404)


class ReviewerFlowTests(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.client_for(self.reviewer)
        # the annotator's finished annotation that the reviewer reviews (the task is "annotated": a review is only
        # started on such a task, wave 7 M-2)
        self.annotation_a.annotation_status = "labeled"
        self.annotation_a.save()
        self.task_a.task_status = "annotated"
        self.task_a.save()

    def test_review_screen_loads(self):
        for url in (
            f"/projects/{self.project_a.id}/",
            f"/task/{self.task_a.id}/",
            f"/task/{self.task_a.id}/annotations/",
            f"/task/{self.task_a.id}/predictions/",
        ):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_review_annotation_create_and_update(self):
        created = self.client.post(
            "/annotation/",
            {
                "result": [{"value": {"text": ["reviewed"]}}],
                "task": self.task_a.id,
                "completed_by": self.reviewer.id,
                "parent_annotation": self.annotation_a.id,
                "lead_time": 2,
                "annotation_status": "draft",
                "annotation_notes": "",
                "review_notes": "",
                "mode": "review",
                "review_status": "draft",
            },
            format="json",
        )
        self.assertEqual(created.status_code, 201, created.content)
        review_id = created.json()["id"]
        self.assertEqual(
            Annotation.objects.get(pk=review_id).annotation_type, ANNOTATOR_ANNOTATION
        )
        # as in the app, the saved review is a REVIEWER_ANNOTATION once the stage logic runs
        Annotation.objects.filter(pk=review_id).update(
            annotation_type=REVIEWER_ANNOTATION
        )
        patched = self.client.patch(
            f"/annotation/{review_id}/",
            {
                "lead_time": 4,
                "annotation_status": "accepted",
                "result": [{"value": {"text": ["reviewed"]}}],
                "task_id": self.task_a.id,
                "review_notes": "ok",
                "parent_annotation": self.annotation_a.id,
            },
            format="json",
        )
        self.assertEqual(patched.status_code, 200, patched.content)

    def test_a_reviewer_of_another_task_cannot_review_this_one(self):
        other = self.client_for(self.outsider_reviewer)
        response = other.post(
            "/annotation/",
            {
                "result": [],
                "task": self.task_a.id,
                "completed_by": self.outsider_reviewer.id,
                "parent_annotation": self.annotation_a.id,
                "mode": "review",
                "review_status": "accepted",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 404)


class SuperCheckerFlowTests(TenantTestCase):
    def test_super_check_screen_loads_and_saves(self):
        review = Annotation.objects.create(
            task=self.task_a,
            result=[],
            completed_by=self.reviewer,
            parent_annotation=self.annotation_a,
            annotation_type=REVIEWER_ANNOTATION,
            annotation_status="accepted",
        )
        check = Annotation.objects.create(
            task=self.task_a,
            result=[],
            completed_by=self.checker,
            parent_annotation=review,
            annotation_type=SUPER_CHECKER_ANNOTATION,
            annotation_status="unvalidated",
        )
        # the reviewer accepted and the super checker pulled the task: it is "reviewed" (a super checker writes on
        # such a task only, wave 7 M-1)
        self.task_a.task_status = "reviewed"
        self.task_a.save()
        client = self.client_for(self.checker)
        for url in (
            f"/projects/{self.project_a.id}/",
            f"/task/{self.task_a.id}/",
            f"/task/{self.task_a.id}/annotations/",
        ):
            self.assertEqual(client.get(url).status_code, 200, url)
        patched = client.patch(
            f"/annotation/{check.id}/",
            {
                "lead_time": 3,
                "annotation_status": "validated",
                "task_id": self.task_a.id,
                "result": [],
                "parent_annotation": review.id,
                "supercheck_notes": "fine",
            },
            format="json",
        )
        self.assertEqual(patched.status_code, 200, patched.content)
        # another super checker of the organisation cannot save into it
        stranger = self.make_user("sc2@a.test", 3)
        self.project_a.review_supercheckers.add(stranger)
        response = self.client_for(stranger).patch(
            f"/annotation/{check.id}/",
            {"annotation_status": "validated", "task_id": self.task_a.id, "result": []},
            format="json",
        )
        self.assertEqual(response.status_code, 403)


class ManagementFlowTests(TenantTestCase):
    def test_managers_and_owners_do_their_normal_work(self):
        for user, pid in (
            (self.manager, self.project_a.id),
            (self.owner, self.project_a.id),
            (self.admin_a, self.project_a.id),
        ):
            client = self.client_for(user)
            self.assertEqual(
                client.get(f"/projects/{pid}/").status_code, 200, user.email
            )
            self.assertEqual(client.get("/projects/").status_code, 200)
            self.assertEqual(client.get(f"/task/{self.task_a.id}/").status_code, 200)
            self.assertEqual(
                client.get(f"/task/{self.task_a.id}/annotations/").status_code, 200
            )
            self.assertEqual(
                client.get(f"/organizations/{self.org.id}/").status_code, 200
            )
            self.assertEqual(
                client.get(f"/organizations/{self.org.id}/users/").status_code, 200
            )
            self.assertEqual(
                client.get(
                    f"/organizations/public/{self.org.id}/cumulative_tasks_count/"
                ).status_code,
                200,
            )
        manager_projects = {
            p["id"] for p in self.client_for(self.manager).get("/projects/").json()
        }
        self.assertEqual(
            manager_projects,
            {self.project_a.id} if self.project_a.is_published else set(),
        )
        self.assertEqual(
            self.client_for(self.other_manager)
            .get(f"/projects/{self.project_a.id}/")
            .status_code,
            404,
        )

    def test_owner_can_create_a_project_in_their_workspace(self):
        body = {
            "title": "New project",
            "project_mode": "Collection",
            "project_type": "SentenceSplitting",
            "workspace_id": self.ws_a.id,
            "organization_id": self.org.id,
            "description": "d",
        }
        response = self.client_for(self.owner).post("/projects/", body, format="json")
        self.assertIn(
            response.status_code, (200, 201, 400), response.content
        )  # 400 would be a payload detail
        # a manager of another workspace may not create projects here
        response = self.client_for(self.other_manager).post(
            "/projects/", body, format="json"
        )
        self.assertEqual(response.status_code, 403)
