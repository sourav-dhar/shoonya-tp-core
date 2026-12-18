"""Wave 4, I2: routes whose URL id is a different kind of object than the viewset's model.

Wave 3 made every ViewSet look the URL id up in its own model before any action runs. The frontend calls
``/task/<PROJECT id>/find_and_replace_words_in_annotation/`` (and ``/task/<PROJECT id>/delete_project_tasks/``),
so the id was checked against tasks and find-and-replace answered 404 for every user.

The audit of all 86 id routes (see the report) found exactly three such actions. They are declared here; a test
fails when a ViewSet starts treating the id of any other action as another kind of object, or when a declared
one stops doing so.
"""
from types import SimpleNamespace

from django.urls import get_resolver

from dataset.models import DatasetInstance
from projects.models import Project
from tasks.models import Annotation, Task
from users.models import User

from .helpers import TenantTestCase
from .test_wave3_route_sweep import all_routes, view_class

#: (ViewSet name, action) -> model the URL id names, for every action where it is NOT the viewset's own model
ID_NAMES_ANOTHER_KIND = {
    ("TaskViewSet", "delete_project_tasks"): Project,
    ("TaskViewSet", "find_and_replace_words_in_annotation"): Project,
    ("DatasetItemsViewSet", "delete_data_items"): DatasetInstance,
}


class FindAndReplaceTests(TenantTestCase):
    def setUp(self):
        super().setUp()
        # a project whose id is not the id of any task (the id in the URL is the project's)
        self.project = Project.objects.create(
            id=987654, title="FR project", organization_id=self.org, workspace_id=self.ws_a,
            created_by=self.owner, is_published=True,
        )
        self.project.annotators.add(self.annotator)
        self.task = Task.objects.create(project_id=self.project, data={"text": "x"}, task_status="annotated")
        self.task.annotation_users.add(self.annotator)
        self.annotation = Annotation.objects.create(
            task=self.task, completed_by=self.annotator, annotation_status="labeled",
            result=[{"value": {"text": ["hello world, hello"]}}],
        )
        self.assertFalse(Task.objects.filter(pk=self.project.pk).exists())
        self.body = {
            "task_status": "annotated",
            "annotation_type": "annotation",
            "find_words": "hello",
            "replace_words": "bye",
        }

    def call(self, user, project_id=None):
        return self.client_for(user).post(
            "/task/%s/find_and_replace_words_in_annotation/" % (project_id or self.project.id),
            self.body,
            format="json",
        )

    def test_annotator_replaces_words_in_own_annotations_of_a_project_they_are_in(self):
        response = self.call(self.annotator)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["message"], "1 annotations are modified.")
        self.annotation.refresh_from_db()
        self.assertEqual(self.annotation.result[0]["value"]["text"][0], "bye world, bye")

    def test_only_the_callers_own_annotations_change(self):
        other = self.make_user("second@a.test", User.ANNOTATOR)
        self.project.annotators.add(other)
        task2 = Task.objects.create(project_id=self.project, data={"text": "t"}, task_status="annotated")
        mine = Annotation.objects.create(
            task=task2, completed_by=other, result=[{"value": {"text": ["hello"]}}], annotation_status="labeled"
        )
        self.call(self.annotator)
        mine.refresh_from_db()
        self.assertEqual(mine.result[0]["value"]["text"][0], "hello")

    def test_manager_and_owner_reach_the_route_too(self):
        for user in (self.manager, self.owner):
            self.assertEqual(self.call(user).status_code, 200, user.email)

    def test_other_organisation_and_non_member_get_404(self):
        for user, project_id in ((self.annotator, self.project_b.id), (self.outsider, self.project.id)):
            before = list(Annotation.objects.order_by("pk").values_list("pk", "result"))
            self.assertEqual(self.call(user, project_id).status_code, 404, user.email)
            self.assertEqual(before, list(Annotation.objects.order_by("pk").values_list("pk", "result")))

    def test_a_number_that_is_no_visible_project_is_404(self):
        self.assertEqual(self.call(self.annotator, 999999).status_code, 404)


class IdKindAudit(TenantTestCase):
    def test_declared_id_kinds_match_the_code(self):
        found = {}
        seen = set()
        for route, pattern in all_routes():
            cls = view_class(pattern.callback)
            if cls is None or "(?P<pk>" not in route or "(?P<format>" in route:
                continue
            if not hasattr(cls, "scoped_id_objects"):
                continue
            for action in (getattr(pattern.callback, "actions", None) or {}).values():
                if (cls.__name__, action) in seen:
                    continue
                seen.add((cls.__name__, action))
                view = cls()
                view.action = action
                view.request = SimpleNamespace(user=self.owner)
                try:
                    own = view.scoped_objects().model
                    named = view.scoped_id_objects().model
                except Exception:
                    continue  # public / not-an-id viewsets (invite code, login placeholder)
                if own is not named:
                    found[(cls.__name__, action)] = named
        self.assertEqual(found, ID_NAMES_ANOTHER_KIND)
        self.assertGreater(len(seen), 60)
