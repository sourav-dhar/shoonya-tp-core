"""Wave 5, I5: each layer of the unassign routes is tested on its own, because each layer hides the others.

Mutants of review 5 that survived the wave 4 tests: (m02) ``completed_by=user.id`` removed from
``get_annotations_for_project``; the ``project_id`` filter removed from ``assigned_task_ids``; the ``project_id``
filter removed from the final ``Task`` update of the three unassign routes."""
from unittest import mock

from projects.models import Project
from projects.utils import assigned_task_ids, get_annotations_for_project
from tasks.models import (
    ANNOTATED,
    ANNOTATOR_ANNOTATION,
    REVIEWED,
    REVIEWER_ANNOTATION,
    SUPER_CHECKER_ANNOTATION,
    Annotation,
    Task,
)
from users.models import User

from .helpers import TenantTestCase


def task_state(task):
    task.refresh_from_db()
    return (
        task.task_status,
        task.review_user_id,
        task.super_check_user_id,
        sorted(task.annotation_users.values_list("pk", flat=True)),
        task.revision_loop_count,
    )


class LayerTests(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.other_project = Project.objects.create(
            title="Other A project",
            organization_id=self.org,
            workspace_id=self.ws_a2,
            created_by=self.owner,
            is_published=True,
        )
        self.other_project.annotators.add(self.annotator, self.reviewer, self.checker)
        self.other_project.annotation_reviewers.add(self.reviewer, self.checker)
        self.other_project.review_supercheckers.add(self.checker)
        # a task of ANOTHER project, in progress for the same three people
        self.foreign_task = Task.objects.create(
            project_id=self.other_project,
            data={"text": "elsewhere"},
            task_status=ANNOTATED,
            review_user=self.reviewer,
            super_check_user=self.checker,
        )
        self.foreign_task.annotation_users.add(self.annotator)
        self.foreign_ann = Annotation.objects.create(
            task=self.foreign_task, result=[], completed_by=self.annotator, annotation_status="unlabeled"
        )
        self.foreign_rev = Annotation.objects.create(
            task=self.foreign_task, result=[], completed_by=self.reviewer,
            annotation_type=REVIEWER_ANNOTATION, annotation_status="unreviewed",
            parent_annotation=self.foreign_ann,
        )
        self.foreign_sc = Annotation.objects.create(
            task=self.foreign_task, result=[], completed_by=self.checker,
            annotation_type=SUPER_CHECKER_ANNOTATION, annotation_status="unvalidated",
            parent_annotation=self.foreign_rev,
        )

    # ---- layer 1: which annotations the status / id filters select
    def test_status_filter_selects_only_the_callers_own_annotations(self):
        t = Task.objects.create(project_id=self.project_a, data={"text": "two"})
        mine = Annotation.objects.create(
            task=t, result=[], completed_by=self.annotator, annotation_status="unlabeled"
        )
        second = self.make_user("second@a.test", User.ANNOTATOR)
        theirs = Annotation.objects.create(
            task=t, result=[], completed_by=second, annotation_status="unlabeled"
        )
        Annotation.objects.filter(pk=self.annotation_a.pk).update(annotation_status="labeled")
        ann, response = get_annotations_for_project(
            True, self.project_a.pk, self.annotator, ["unlabeled"], None, ANNOTATOR_ANNOTATION
        )
        self.assertIsNone(response)
        self.assertEqual(set(ann.values_list("pk", flat=True)), {mine.pk})
        self.assertNotIn(theirs.pk, ann.values_list("pk", flat=True))

    def test_status_filter_never_reaches_into_another_project(self):
        ann, _ = get_annotations_for_project(
            True, self.project_a.pk, self.annotator, ["unlabeled"], None, ANNOTATOR_ANNOTATION
        )
        self.assertNotIn(self.foreign_ann.pk, ann.values_list("pk", flat=True))
        ann, _ = get_annotations_for_project(
            False, self.project_a.pk, self.annotator, None, [self.foreign_task.pk], ANNOTATOR_ANNOTATION
        )
        self.assertEqual(list(ann), [])

    def test_manager_unassigning_one_annotator_by_status_keeps_the_others_work(self):
        second = self.make_user("second@a.test", User.ANNOTATOR)
        self.project_a.annotators.add(second)
        t2 = Task.objects.create(project_id=self.project_a, data={"text": "t2"})
        t2.annotation_users.add(second)
        theirs = Annotation.objects.create(
            task=t2, result=[], completed_by=second, annotation_status="labeled"
        )
        Annotation.objects.filter(pk=self.annotation_a.pk).update(annotation_status="labeled")
        r = self.client_for(self.manager).post(
            f"/projects/{self.project_a.id}/unassign_tasks/?annotator_id={self.annotator.id}"
            "&annotation_status=['labeled']",
            {},
            format="json",
        )
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Annotation.objects.filter(pk=self.annotation_a.pk).exists())
        self.assertTrue(Annotation.objects.filter(pk=theirs.pk).exists())

    # ---- layer 2: which task ids are acted on
    def test_assigned_task_ids_is_limited_to_the_project(self):
        ids = [self.task_a.pk, self.foreign_task.pk]
        self.assertEqual(
            assigned_task_ids(self.project_a.pk, self.annotator, "annotator", ids), [self.task_a.pk]
        )
        self.assertEqual(
            assigned_task_ids(self.other_project.pk, self.annotator, "annotator", ids),
            [self.foreign_task.pk],
        )
        self.assertEqual(
            assigned_task_ids(self.project_a.pk, self.reviewer, "reviewer", ids), [self.task_a.pk]
        )
        self.assertEqual(
            assigned_task_ids(self.project_a.pk, self.checker, "superchecker", ids), [self.task_a.pk]
        )

    def test_assigned_task_ids_drops_other_peoples_tasks(self):
        second = self.make_user("second@a.test", User.ANNOTATOR)
        self.assertEqual(
            assigned_task_ids(self.project_a.pk, second, "annotator", [self.task_a.pk]), []
        )

    # ---- layer 3: the final update of the tasks, even if the layers above let a foreign id through
    def route_call(self, user, route):
        # ids of own tasks plus the foreign task, handed to the final update by a (mocked) broken layer 2
        with mock.patch(
            "projects.views.assigned_task_ids", return_value=[self.foreign_task.pk]
        ):
            return self.client_for(user).post(
                f"/projects/{self.project_a.id}/{route}/",
                {"task_ids": [self.foreign_task.pk]},
                format="json",
            )

    def test_final_task_update_of_unassign_tasks_is_limited_to_the_project(self):
        before = task_state(self.foreign_task)
        self.route_call(self.annotator, "unassign_tasks")
        self.assertEqual(before, task_state(self.foreign_task))
        self.assertTrue(Annotation.objects.filter(pk=self.foreign_ann.pk).exists())

    def test_final_task_update_of_unassign_review_tasks_is_limited_to_the_project(self):
        before = task_state(self.foreign_task)
        self.route_call(self.reviewer, "unassign_review_tasks")
        self.assertEqual(before, task_state(self.foreign_task))
        self.assertTrue(Annotation.objects.filter(pk=self.foreign_rev.pk).exists())

    def test_final_task_update_of_unassign_supercheck_tasks_is_limited_to_the_project(self):
        before = task_state(self.foreign_task)
        self.route_call(self.checker, "unassign_supercheck_tasks")
        self.assertEqual(before, task_state(self.foreign_task))
        self.assertTrue(Annotation.objects.filter(pk=self.foreign_sc.pk).exists())

    def test_final_task_update_even_when_the_foreign_task_is_named_through_status(self):
        # status route: ids come from the selected annotations, which are project-limited
        before = task_state(self.foreign_task)
        r = self.client_for(self.annotator).post(
            f"/projects/{self.project_a.id}/unassign_tasks/?annotation_status=['unlabeled']", {}, format="json"
        )
        self.assertEqual(before, task_state(self.foreign_task))
        self.assertIn(r.status_code, (200, 404))
