"""Deactivating, reactivating or demoting a person really changes their workspaces and projects, for every caller who
may do it (owner, the Admin role, superuser), and a step that fails is never reported as done.

The workspace routes themselves (removemembers, unassign_manager, remove_frozen_user) still refuse the Admin role; the
user edit route, which the Admin role may use, no longer depends on calling them.
"""

from unittest import mock

from django.db import transaction

from rest_framework.response import Response

from projects.models import Project
from projects.views import ProjectViewSet
from tasks.models import ANNOTATOR_ANNOTATION, Annotation, Task
from users.models import User
from workspaces.models import Workspace

from .test_owner_role_grant import OwnerRoleTestCase

WM = User.WORKSPACE_MANAGER
REMOVED_MESSAGE = (
    "User removed from all workspaces both as workspace member and workspace manager"
)


class RemovalTestCase(OwnerRoleTestCase):
    """``target`` is a workspace manager with every kind of tie to the organisation's workspaces: manager and member
    of ws_a, manager only of ws_a2, member only of ws_a3; annotator, reviewer and super checker of project_a (ws_a)
    with an unfinished task, annotator of project_a3 (ws_a3)."""

    def setUp(self):
        super().setUp()
        self.target = self.make_user("target@a.test", WM)
        self.ws_a3 = Workspace.objects.create(
            organization=self.org, workspace_name="A ws 3", created_by=self.owner
        )
        self.ws_a.managers.add(self.target)
        self.ws_a.members.add(self.target)
        self.ws_a2.managers.add(self.target)
        self.ws_a3.members.add(self.target)
        self.project_a3 = Project.objects.create(
            title="Project A3",
            organization_id=self.org,
            workspace_id=self.ws_a3,
            created_by=self.owner,
            is_published=True,
        )
        self.project_a.annotators.add(self.target)
        self.project_a.annotation_reviewers.add(self.target)
        self.project_a.review_supercheckers.add(self.target)
        self.project_a3.annotators.add(self.target)
        self.task = Task.objects.create(
            project_id=self.project_a, data={"text": "unfinished"}
        )
        self.task.annotation_users.add(self.target)
        self.draft = Annotation.objects.create(
            task=self.task,
            result=[],
            completed_by=self.target,
            annotation_type=ANNOTATOR_ANNOTATION,
        )

    def state(self):
        user = User.objects.get(pk=self.target.pk)

        def names(queryset, field):
            return tuple(sorted(queryset.values_list(field, flat=True)))

        return {
            "role": user.role,
            "active": user.is_active,
            "mail": user.enable_mail,
            "manages": names(
                Workspace.objects.filter(managers=user), "workspace_name"
            ),
            "member": names(Workspace.objects.filter(members=user), "workspace_name"),
            "frozen_ws": names(
                Workspace.objects.filter(frozen_users=user), "workspace_name"
            ),
            "frozen_projects": names(
                Project.objects.filter(frozen_users=user), "title"
            ),
            "task_assigned": self.task.annotation_users.filter(pk=user.pk).exists(),
            "draft_kept": Annotation.objects.filter(pk=self.draft.pk).exists(),
        }

    def assert_removed(self, state):
        self.assertFalse(state["active"])
        self.assertFalse(state["mail"])
        self.assertEqual(state["manages"], ())
        self.assertEqual(state["frozen_ws"], ("A ws", "A ws 3"))
        self.assertEqual(state["frozen_projects"], ("Project A", "Project A3"))
        self.assertFalse(state["task_assigned"])
        self.assertFalse(state["draft_kept"])

    def allowed(self):
        return (self.owner, self.admin_a, self.superuser)

    def refused(self):
        return (
            self.annotator,
            self.reviewer,
            self.checker,
            self.manager,
            None,
        ) + self.people_of_b()

    def deactivate(self, caller):
        return self.edit(caller, self.target, role=WM, is_active=False)

    def rolled_back_call(self, call):
        """The response of ``call``, with every change it made undone (each caller starts from the same state)."""
        sid = transaction.savepoint()
        response = call()
        state = self.state()
        transaction.savepoint_rollback(sid)
        return response, state


class DeactivationTests(RemovalTestCase):
    def test_the_removal_happens_for_every_caller_who_may_deactivate(self):
        for caller in self.allowed():
            with self.subTest(caller=caller.email):
                response, state = self.rolled_back_call(lambda: self.deactivate(caller))
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(response.json(), {"message": REMOVED_MESSAGE})
                self.assert_removed(state)

    def test_an_admin_and_an_owner_leave_the_same_state(self):
        _, by_owner = self.rolled_back_call(lambda: self.deactivate(self.owner))
        _, by_admin = self.rolled_back_call(lambda: self.deactivate(self.admin_a))
        self.assertEqual(by_admin, by_owner)

    def test_nobody_else_changes_anything(self):
        before = self.state()
        for caller in self.refused():
            with self.subTest(caller=caller and caller.email):
                response = self.deactivate(caller)
                self.assertIn(response.status_code, (401, 403, 404))
                self.assertEqual(self.state(), before)

    def test_workspaces_of_another_organisation_are_not_touched(self):
        response = self.deactivate(self.admin_a)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(list(self.ws_b.managers.all()), [self.manager_b])
        self.assertEqual(self.ws_b.frozen_users.count(), 0)
        self.assertEqual(self.project_b.frozen_users.count(), 0)

    def test_the_string_false_deactivates_too(self):
        response = self.edit(
            self.admin_a, self.target, fmt="multipart", role=WM, is_active="false"
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assert_removed(self.state())

    def test_a_value_that_is_not_yes_or_no_is_refused(self):
        before = self.state()
        for value in (None, "", "maybe", [], {}):
            with self.subTest(value=value):
                response = self.edit(self.admin_a, self.target, is_active=value)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(self.state(), before)

    def test_a_project_the_person_was_already_removed_from_is_not_a_failure(self):
        self.project_a.frozen_users.add(self.target)
        self.ws_a3.frozen_users.add(self.target)
        response = self.deactivate(self.admin_a)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(self.state()["active"])
        self.assertEqual(self.state()["manages"], ())

    def test_a_failed_step_is_reported_and_nothing_is_changed(self):
        refusal = Response({"message": "Simulated refusal"}, status=403)
        before = self.state()
        for step in ("remove_annotator", "remove_reviewer", "remove_superchecker"):
            for caller in self.allowed():
                with self.subTest(step=step, caller=caller.email):
                    with mock.patch.object(
                        ProjectViewSet, step, return_value=refusal
                    ):
                        response = self.deactivate(caller)
                    self.assertEqual(response.status_code, 403, response.content)
                    self.assertIn("Simulated refusal", response.json()["message"])
                    self.assertIn("not deactivated", response.json()["message"])
                    self.assertEqual(self.state(), before)

    def test_a_crash_in_a_step_leaves_nothing_half_done(self):
        before = self.state()
        with mock.patch.object(
            ProjectViewSet, "remove_superchecker", side_effect=RuntimeError("boom")
        ):
            response = self.deactivate(self.admin_a)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.state(), before)


class ReactivationTests(RemovalTestCase):
    def setUp(self):
        super().setUp()
        response = self.deactivate(self.owner)
        self.assertEqual(response.status_code, 200, response.content)

    def reactivate(self, caller, **more):
        return self.edit(caller, self.target, role=WM, is_active=True, **more)

    def test_every_caller_who_may_reactivate_unfreezes(self):
        for caller in self.allowed():
            with self.subTest(caller=caller.email):
                response, state = self.rolled_back_call(lambda: self.reactivate(caller))
                self.assertEqual(response.status_code, 200, response.content)
                self.assertTrue(state["active"])
                self.assertEqual(state["frozen_ws"], ())
                self.assertEqual(state["frozen_projects"], ())

    def test_nobody_else_changes_anything(self):
        before = self.state()
        for caller in self.refused():
            with self.subTest(caller=caller and caller.email):
                response = self.reactivate(caller)
                self.assertIn(response.status_code, (401, 403, 404))
                self.assertEqual(self.state(), before)

    def test_a_request_that_cannot_be_saved_unfreezes_nothing(self):
        before = self.state()
        response = self.reactivate(self.admin_a, username="x" * 400)
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(self.state(), before)


class DemotionTests(RemovalTestCase):
    LOWER = (User.ANNOTATOR, User.REVIEWER, User.SUPER_CHECKER)

    def demote(self, caller, role, **more):
        return self.edit(caller, self.target, role=role, is_active=True, **more)

    def test_every_caller_who_may_demote_takes_the_manager_off(self):
        for role in self.LOWER:
            for caller in self.allowed():
                with self.subTest(role=role, caller=caller.email):
                    response, state = self.rolled_back_call(
                        lambda: self.demote(caller, role)
                    )
                    self.assertEqual(response.status_code, 200, response.content)
                    self.assertEqual(state["role"], role)
                    self.assertEqual(state["manages"], ())
                    self.assertEqual(state["member"], ("A ws", "A ws 2", "A ws 3"))
                    self.assertTrue(state["draft_kept"])

    def test_nobody_else_changes_anything(self):
        before = self.state()
        for caller in self.refused():
            for role in self.LOWER:
                with self.subTest(role=role, caller=caller and caller.email):
                    response = self.demote(caller, role)
                    self.assertIn(response.status_code, (401, 403, 404))
                    self.assertEqual(self.state(), before)

    def test_a_request_that_cannot_be_saved_keeps_the_manager(self):
        before = self.state()
        response = self.demote(self.admin_a, User.ANNOTATOR, username="x" * 400)
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(self.state(), before)


class RemoveMembersRouteTests(RemovalTestCase):
    def remove(self, caller, user_id=None):
        return self.client_for(caller).post(
            f"/workspaces/{self.ws_a.id}/removemembers/",
            {"user_id": self.target.id if user_id is None else user_id},
            format="json",
        )

    def test_who_may_call_it_is_unchanged(self):
        for caller, status in (
            (self.owner, 200),
            (self.manager, 200),
            (self.superuser, 200),
            (self.admin_a, 403),
            (self.other_manager, 403),
            (self.annotator, 403),
        ):
            with self.subTest(caller=caller.email):
                response, state = self.rolled_back_call(lambda: self.remove(caller))
                self.assertEqual(response.status_code, status, response.content)
                self.assertEqual(
                    state["frozen_ws"], ("A ws",) if status == 200 else ()
                )

    def test_a_failed_step_is_reported_and_nothing_is_changed(self):
        refusal = Response({"message": "Simulated refusal"}, status=403)
        before = self.state()
        for step in ("remove_annotator", "remove_reviewer", "remove_superchecker"):
            with self.subTest(step=step):
                with mock.patch.object(ProjectViewSet, step, return_value=refusal):
                    response = self.remove(self.owner)
                self.assertEqual(response.status_code, 403, response.content)
                self.assertIn("Simulated refusal", response.json()["message"])
                self.assertEqual(self.state(), before)

    def test_an_id_written_oddly_does_not_skip_the_projects(self):
        response = self.remove(self.owner, user_id=self.target.id + 0.5)
        if response.status_code == 200:
            self.assertEqual(self.state()["frozen_projects"], ("Project A",))
            self.assertFalse(self.state()["task_assigned"])
        else:
            self.assertEqual(self.state()["frozen_ws"], ())
