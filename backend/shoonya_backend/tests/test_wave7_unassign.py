"""Wave 7, M-3: the unassign routes reset the tasks the caller HOLDS (``annotation_users`` / ``review_user`` /
``super_check_user``) although the caller has no annotation on them. The wave 4 guard looked at the caller's annotations
only, so a person who held a task without an annotation (the review state: DELETE of an unvalidated super check leaves
``super_check_user`` set) could send an exported task back to ``reviewed`` / ``annotated`` / ``incomplete``. The same
blocked-status table applies to the held tasks now. Project editors are not limited."""
from tasks.models import Annotation, Task
from users.models import User

from .helpers import TenantTestCase

ROUTES = {
    "annotator": ("unassign_tasks", "annotation_users", "incomplete"),
    "reviewer": ("unassign_review_tasks", "review_user", "annotated"),
    "superchecker": ("unassign_supercheck_tasks", "super_check_user", "reviewed"),
}
CALLER = {"annotator": "annotator", "reviewer": "reviewer", "superchecker": "checker"}


class HeldTasks(TenantTestCase):
    def setUp(self):
        super().setUp()
        from projects.models import Project

        Project.objects.filter(pk=self.project_a.pk).update(project_stage=3)
        self.annotation_a.delete()  # nobody has an annotation on task_a any more

    def hold(self, role, task_status, user=None):
        """A task held by ``user`` (default: the caller of that role) in ``role`` with no annotation of theirs."""
        user = user or getattr(self, CALLER[role])
        task = Task.objects.create(project_id=self.project_a, data={"text": "held"}, task_status=task_status)
        field = ROUTES[role][1]
        if field == "annotation_users":
            task.annotation_users.add(user)
        else:
            setattr(task, field, user)
            task.save()
        return task

    def unassign(self, role, task_ids, user=None, query=""):
        user = user or getattr(self, CALLER[role])
        return self.client_for(user).post(
            f"/projects/{self.project_a.id}/{ROUTES[role][0]}/{query}", {"task_ids": task_ids}, format="json")

    def state(self, task):
        task.refresh_from_db()
        return task.task_status, task.review_user_id, task.super_check_user_id, \
            sorted(task.annotation_users.values_list("pk", flat=True))


class BlockedStatusesRefuseTheHolder(HeldTasks):
    def test_every_blocked_status_per_route(self):
        blocked = {"annotator": ("reviewed", "super_checked", "exported", "freezed"),
                   "reviewer": ("super_checked", "exported", "freezed"),
                   "superchecker": ("exported", "freezed")}
        for role, statuses in blocked.items():
            for task_status in statuses:
                task = self.hold(role, task_status)
                before = self.state(task)
                r = self.unassign(role, [task.id])
                self.assertEqual(r.status_code, 403, (role, task_status, r.content[:120]))
                self.assertEqual(self.state(task), before, (role, task_status))

    def test_one_blocked_task_among_others_refuses_the_whole_request(self):
        for role in ROUTES:
            ok = self.hold(role, ROUTES[role][2])
            bad = self.hold(role, "exported")
            before = (self.state(ok), self.state(bad))
            r = self.unassign(role, [ok.id, bad.id])
            self.assertEqual(r.status_code, 403, role)
            self.assertEqual((self.state(ok), self.state(bad)), before, role)

    def test_the_review_state_super_check_deleted_then_exported(self):
        # the super checker pulled a task (an unvalidated super check); a project manager deletes that super check (the
        # checker may not: the task is past their stage for DELETE): ``super_check_user`` stays set
        task = Task.objects.create(project_id=self.project_a, data={"text": "x"}, task_status="reviewed",
                                   review_user=self.reviewer, super_check_user=self.checker)
        task.annotation_users.add(self.annotator)
        a = Annotation.objects.create(task=task, result=[], completed_by=self.annotator, annotation_status="labeled")
        rev = Annotation.objects.create(task=task, result=[], completed_by=self.reviewer, annotation_type=2,
                                        annotation_status="accepted", parent_annotation=a)
        check = Annotation.objects.create(task=task, result=[], completed_by=self.checker, annotation_type=3,
                                          annotation_status="unvalidated", parent_annotation=rev)
        r = self.client_for(self.manager).delete(f"/annotation/{check.id}/")
        self.assertEqual(r.status_code, 200, r.content[:200])
        task.refresh_from_db()
        self.assertEqual(task.super_check_user_id, self.checker.id)  # held without an annotation
        Task.objects.filter(pk=task.pk).update(task_status="exported")  # the export runs
        r = self.unassign("superchecker", [task.id])
        self.assertEqual(r.status_code, 403, r.content[:200])
        task.refresh_from_db()
        self.assertEqual(task.task_status, "exported")
        self.assertEqual(task.super_check_user_id, self.checker.id)

    def test_the_same_state_before_the_export_is_a_legitimate_clean_up(self):
        task = self.hold("superchecker", "reviewed")
        r = self.unassign("superchecker", [task.id])
        self.assertEqual(r.status_code, 200, r.content[:200])
        task.refresh_from_db()
        self.assertIsNone(task.super_check_user_id)
        self.assertEqual(task.task_status, "reviewed")


class LegitimateReleasesStillWork(HeldTasks):
    def test_a_holder_releases_a_task_in_the_normal_statuses(self):
        for role, (route, field, expected) in ROUTES.items():
            for task_status in ("incomplete", "annotated") if role != "superchecker" else ("reviewed",):
                task = self.hold(role, task_status)
                r = self.unassign(role, [task.id])
                self.assertEqual(r.status_code, 200, (role, task_status, r.content[:150]))
                task.refresh_from_db()
                self.assertEqual(task.task_status, expected, (role, task_status))
                if field == "annotation_users":
                    self.assertEqual(task.annotation_users.count(), 0)
                else:
                    self.assertIsNone(getattr(task, field))

    def test_a_task_the_person_does_not_hold_is_not_touched(self):
        for role in ROUTES:
            mine = self.hold(role, "exported", user=self.outsider_reviewer if role != "annotator" else self.outsider)
            r = self.unassign(role, [mine.id])
            self.assertNotEqual(r.status_code, 500, role)
            self.assertEqual(self.state(mine)[0], "exported", role)

    def test_with_own_annotations_the_old_rules_stay(self):
        # work with an annotation of the caller on a finished task is refused by the older check, as before
        task = Task.objects.create(project_id=self.project_a, data={"text": "x"}, task_status="exported")
        task.annotation_users.add(self.annotator)
        Annotation.objects.create(task=task, result=[], completed_by=self.annotator, annotation_status="draft")
        r = self.unassign("annotator", [task.id])
        self.assertEqual(r.status_code, 403)
        self.assertEqual(Task.objects.get(pk=task.pk).task_status, "exported")


class EditorsAreNotLimited(HeldTasks):
    def test_the_manager_resets_a_held_exported_task_by_ids(self):
        for role, (route, field, expected) in ROUTES.items():
            task = self.hold(role, "exported")
            r = self.client_for(self.manager).post(
                f"/projects/{self.project_a.id}/{route}/", {"task_ids": [task.id]}, format="json")
            self.assertEqual(r.status_code, 200, (role, r.content[:150]))
            task.refresh_from_db()
            self.assertEqual(task.task_status, expected, role)

    def test_owner_admin_and_superuser_too(self):
        for editor in (self.owner, self.admin_a, self.superuser):
            task = self.hold("superchecker", "exported")
            r = self.client_for(editor).post(
                f"/projects/{self.project_a.id}/unassign_supercheck_tasks/", {"task_ids": [task.id]}, format="json")
            self.assertEqual(r.status_code, 200, (editor.email, r.content[:150]))
            self.assertEqual(Task.objects.get(pk=task.pk).task_status, "reviewed", editor.email)

    def test_a_demoted_manager_and_a_manager_of_another_workspace_are_limited(self):
        demoted = self.make_user("demoted@a.test", User.REVIEWER)
        self.ws_a.managers.add(demoted)
        self.project_a.annotation_reviewers.add(demoted)
        task = self.hold("reviewer", "exported", user=demoted)
        r = self.client_for(demoted).post(
            f"/projects/{self.project_a.id}/unassign_review_tasks/", {"task_ids": [task.id]}, format="json")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(Task.objects.get(pk=task.pk).task_status, "exported")
        self.project_a.review_supercheckers.add(self.other_manager)
        task = self.hold("superchecker", "exported", user=self.other_manager)
        r = self.client_for(self.other_manager).post(
            f"/projects/{self.project_a.id}/unassign_supercheck_tasks/", {"task_ids": [task.id]}, format="json")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(Task.objects.get(pk=task.pk).task_status, "exported")


class IdSpellings(HeldTasks):
    def test_odd_ids_never_reach_a_blocked_task(self):
        task = self.hold("superchecker", "exported")
        full_width = "".join(chr(0xFF10 + int(d)) for d in str(task.id))
        for ids in ([f"+{task.id}"], [f" {task.id}"], [float(task.id)], [full_width], [True], [[task.id]],
                    [str(task.id) + ".0"], [f"{task.id}e0"]):
            r = self.unassign("superchecker", ids)
            self.assertIn(r.status_code, (200, 400, 403, 404), ids)
            self.assertEqual(Task.objects.get(pk=task.pk).task_status, "exported", ids)
            self.assertEqual(Task.objects.get(pk=task.pk).super_check_user_id, self.checker.id, ids)
