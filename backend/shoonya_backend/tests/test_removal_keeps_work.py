"""Taking somebody off work (deactivation, removal from a workspace, removal from a project) deletes only their own
unfinished rows that nothing is built on. Everything submitted, reviewed or sent back stays, and the task can still be
finished by somebody.

Every state is made through the real pull and submit routes, and every removal path is run against it.
"""

from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from projects.models import ANNOTATION_STAGE, REVIEW_STAGE, SUPERCHECK_STAGE, Project
from tasks.models import REVIEWER_ANNOTATION, Annotation, Task
from users.models import User
from workspaces.models import Workspace

from .test_owner_role_grant import OwnerRoleTestCase, edit_url

RESULT = [
    {
        "id": "x",
        "type": "textarea",
        "from_name": "a",
        "to_name": "t",
        "value": {"text": ["hello"]},
    }
]
PULL = {
    "annotator": "assign_new_tasks",
    "reviewer": "assign_new_review_tasks",
    "superchecker": "assign_new_supercheck_tasks",
}
PROJECT_REMOVAL = {
    "annotator": "remove_annotator",
    "reviewer": "remove_reviewer",
    "superchecker": "remove_superchecker",
}


class WorkTestCase(OwnerRoleTestCase):
    """Project ``work`` in workspace ws_a with two annotators, two reviewers and two super checkers."""

    def setUp(self):
        super().setUp()
        self.writer = self.person("writer", User.ANNOTATOR)
        self.writer2 = self.person("writer2", User.ANNOTATOR)
        self.rev = self.person("rev", User.REVIEWER)
        self.rev2 = self.person("rev2", User.REVIEWER)
        self.sc = self.person("sc", User.SUPER_CHECKER)
        self.sc2 = self.person("sc2", User.SUPER_CHECKER)
        self.work = Project.objects.create(
            title="Work",
            organization_id=self.org,
            workspace_id=self.ws_a,
            created_by=self.owner,
            is_published=True,
            project_stage=SUPERCHECK_STAGE,
            revision_loop_count=3,
            k_value=100,
        )
        self.work.annotators.add(self.writer, self.writer2)
        self.work.annotation_reviewers.add(self.rev, self.rev2)
        self.work.review_supercheckers.add(self.sc, self.sc2)
        self.task = Task.objects.create(project_id=self.work, data={"text": "t"})

    def person(self, name, role):
        user = self.make_user(f"{name}@a.test", role)
        self.ws_a.members.add(user)
        return user

    def set_project(self, **fields):
        Project.objects.filter(pk=self.work.pk).update(**fields)

    # ---- the routes people work through

    def post(self, user, url, body=None):
        return self.client_for(user).post(url, body or {}, format="json")

    def pull(self, user, role):
        response = self.post(user, f"/projects/{self.work.pk}/{PULL[role]}/")
        self.assertEqual(response.status_code, 200, response.content)

    def row(self, user):
        return Annotation.objects.filter(task=self.task, completed_by=user).first()

    def patch(self, user, status, parent=None, **more):
        row = self.row(user)
        body = dict(
            annotation_status=status,
            result=RESULT,
            lead_time=1.0,
            task_id=self.task.pk,
            **more,
        )
        if parent is not None:
            body["parent_annotation"] = self.row(parent).pk
        return self.client_for(user).patch(
            f"/annotation/{row.pk}/", body, format="json"
        )

    def save(self, user, status, parent=None, **more):
        response = self.patch(user, status, parent=parent, **more)
        self.assertEqual(response.status_code, 200, response.content)

    def submit(self, user=None):
        self.save(user or self.writer, "labeled")

    def review(self, status, user=None):
        self.save(
            user or self.rev,
            status,
            parent=self.writer,
            review_notes="review says",
        )

    def check(self, status, user=None):
        # the review row is whoever's it is now: it changes hands when somebody takes it over
        reviewed_by = Annotation.objects.get(
            task=self.task, annotation_type=REVIEWER_ANNOTATION
        ).completed_by
        self.save(
            user or self.sc,
            status,
            parent=reviewed_by,
            supercheck_notes="check says",
        )

    def submitted(self):
        self.pull(self.writer, "annotator")
        self.submit()

    def under_review(self):
        self.submitted()
        self.pull(self.rev, "reviewer")

    def under_check(self):
        self.under_review()
        self.review("accepted")
        self.pull(self.sc, "superchecker")

    # ---- what there is

    def rows(self):
        return {
            a.completed_by.username: a.annotation_status
            for a in Annotation.objects.filter(task=self.task)
        }

    def now(self):
        task = Task.objects.get(pk=self.task.pk)
        return (
            task.task_status,
            sorted(task.annotation_users.values_list("username", flat=True)),
            task.review_user and task.review_user.username,
            task.super_check_user and task.super_check_user.username,
        )

    # ---- every way of taking somebody off their work

    def removals(self):
        def deactivate(caller):
            return lambda user, role: self.client_for(caller).patch(
                edit_url(user), {"is_active": False}, format="json"
            )

        return (
            ("Admin deactivates", deactivate(self.admin_a)),
            ("owner deactivates", deactivate(self.owner)),
            (
                "manager removes from the workspace",
                lambda user, role: self.post(
                    self.manager,
                    f"/workspaces/{self.ws_a.pk}/removemembers/",
                    {"user_id": user.pk},
                ),
            ),
            (
                "manager removes from the project",
                lambda user, role: self.post(
                    self.manager,
                    f"/projects/{self.work.pk}/{PROJECT_REMOVAL[role]}/",
                    {"ids": [user.pk]},
                ),
            ),
        )

    def each_removal(self, scenario):
        """``scenario(remove)`` once for every removal path, each from the same state."""
        for name, call in self.removals():

            def remove(user, role):
                response = call(user, role)
                self.assertIn(response.status_code, (200, 201), response.content)

            with self.subTest(path=name):
                sid = transaction.savepoint()
                try:
                    scenario(remove)
                finally:
                    transaction.savepoint_rollback(sid)


class UnfinishedWorkTests(WorkTestCase):
    """Nothing is built on it: it goes, and somebody else can take the task."""

    def test_an_annotators_unfinished_row_goes_and_the_task_is_pulled_again(self):
        for status in (None, "draft", "skipped"):

            def scenario(remove):
                self.pull(self.writer, "annotator")
                if status:
                    self.save(self.writer, status)
                remove(self.writer, "annotator")
                self.assertEqual(self.rows(), {})
                self.assertEqual(self.now(), ("incomplete", [], None, None))
                self.pull(self.writer2, "annotator")
                self.assertEqual(self.rows(), {"writer2": "unlabeled"})

            with self.subTest(status=status):
                self.each_removal(scenario)

    def test_a_reviewers_unfinished_row_goes_and_the_task_is_pulled_again(self):
        for status in (None, "draft", "skipped"):

            def scenario(remove):
                self.under_review()
                if status:
                    self.review(status)
                remove(self.rev, "reviewer")
                self.assertEqual(self.rows(), {"writer": "labeled"})
                self.assertEqual(self.now(), ("annotated", ["writer"], None, None))
                self.pull(self.rev2, "reviewer")
                self.assertEqual(self.rows()["rev2"], "unreviewed")

            with self.subTest(status=status):
                self.each_removal(scenario)

    def test_a_super_checkers_unfinished_row_goes(self):
        def scenario(remove):
            self.under_check()
            remove(self.sc, "superchecker")
            self.assertEqual(self.rows(), {"writer": "labeled", "rev": "accepted"})
            self.assertEqual(self.now(), ("reviewed", ["writer"], "rev", None))
            self.pull(self.sc2, "superchecker")

        self.each_removal(scenario)


class SubmittedWorkTests(WorkTestCase):
    def test_a_submission_waiting_for_a_co_annotator_stays(self):
        self.set_project(required_annotators_per_task=2)

        def scenario(remove):
            self.pull(self.writer, "annotator")
            self.pull(self.writer2, "annotator")
            self.submit(self.writer)
            remove(self.writer, "annotator")
            self.assertEqual(self.rows(), {"writer": "labeled", "writer2": "unlabeled"})
            self.assertEqual(
                self.now(), ("incomplete", ["writer", "writer2"], None, None)
            )
            self.submit(self.writer2)
            self.assertEqual(self.now()[0], "annotated")

        self.each_removal(scenario)

    def test_finished_work_of_every_stage_stays(self):
        def scenario(remove):
            self.under_check()
            self.check("validated")
            before = (self.rows(), self.now())
            for user, role in (
                (self.writer, "annotator"),
                (self.rev, "reviewer"),
                (self.sc, "superchecker"),
            ):
                remove(user, role)
            self.assertEqual((self.rows(), self.now()), before)

        self.each_removal(scenario)

    def test_nothing_is_sent_back_to_an_annotator_who_is_gone(self):
        def scenario(remove):
            self.under_review()
            remove(self.writer, "annotator")
            response = self.patch(self.rev, "to_be_revised", parent=self.writer)
            self.assertEqual(response.status_code, 403, response.content)
            self.assertIn("no longer", response.json()["message"])
            self.assertEqual(self.now()[0], "annotated")
            self.review("accepted")
            self.assertEqual(self.now()[0], "reviewed")

        self.each_removal(scenario)

    def test_work_rejected_after_its_reviewer_left_is_taken_over(self):
        def scenario(remove):
            self.under_check()
            remove(self.rev, "reviewer")
            self.assertEqual(self.rows()["rev"], "accepted")
            self.check("rejected")
            self.assertEqual(self.now(), ("annotated", ["writer"], None, "sc"))
            self.pull(self.rev2, "reviewer")
            self.assertEqual(
                self.rows(), {"writer": "labeled", "rev2": "rejected", "sc": "rejected"}
            )
            self.review("accepted", user=self.rev2)
            self.assertEqual(self.now(), ("reviewed", ["writer"], "rev2", "sc"))
            self.check("validated")
            self.assertEqual(self.now()[0], "super_checked")

        self.each_removal(scenario)


class SentBackWorkTests(WorkTestCase):
    def test_removing_the_annotator_returns_the_task_to_its_reviewer(self):
        for then in (None, "draft"):

            def scenario(remove):
                self.under_review()
                self.review("to_be_revised")
                if then:
                    self.save(self.writer, then)
                remove(self.writer, "annotator")
                self.assertEqual(
                    self.rows(), {"writer": "labeled", "rev": "unreviewed"}
                )
                self.assertEqual(self.now(), ("annotated", ["writer"], "rev", None))
                self.assertEqual(self.row(self.writer).review_notes, "review says")
                self.review("accepted")
                self.assertEqual(self.now()[0], "reviewed")

            with self.subTest(annotator_then=then):
                self.each_removal(scenario)

    def test_removing_the_reviewer_who_sent_it_back_frees_it_when_it_returns(self):
        def scenario(remove):
            self.under_review()
            self.review("to_be_revised")
            remove(self.rev, "reviewer")
            self.assertEqual(
                self.rows(), {"writer": "to_be_revised", "rev": "to_be_revised"}
            )
            self.submit()
            self.assertEqual(self.rows(), {"writer": "labeled", "rev": "unreviewed"})
            self.assertEqual(self.now(), ("annotated", ["writer"], None, None))
            self.pull(self.rev2, "reviewer")
            self.assertEqual(self.rows(), {"writer": "labeled", "rev2": "unreviewed"})
            self.assertEqual(self.row(self.rev2).review_notes, "review says")
            self.review("accepted", user=self.rev2)
            self.assertEqual(self.now()[0], "reviewed")

        self.each_removal(scenario)

    def test_removing_the_reviewer_of_rejected_work_leaves_it_to_another_reviewer(self):
        for then in (None, "draft", "skipped"):

            def scenario(remove):
                self.under_check()
                self.check("rejected")
                if then:
                    self.review(then)
                status = then or "rejected"
                remove(self.rev, "reviewer")
                self.assertEqual(
                    self.rows(), {"writer": "labeled", "rev": status, "sc": "rejected"}
                )
                self.assertEqual(self.now(), ("annotated", ["writer"], None, "sc"))
                self.pull(self.rev2, "reviewer")
                self.assertEqual(self.rows()["rev2"], status)
                self.assertEqual(self.row(self.rev2).supercheck_notes, "check says")
                self.review("accepted", user=self.rev2)
                self.assertEqual(self.now(), ("reviewed", ["writer"], "rev2", "sc"))
                self.check("validated")
                self.assertEqual(self.now()[0], "super_checked")

            with self.subTest(reviewer_then=then):
                self.each_removal(scenario)

    def test_removing_the_super_checker_who_rejected_it_frees_it_when_it_returns(self):
        def scenario(remove):
            self.under_check()
            self.check("rejected")
            remove(self.sc, "superchecker")
            self.assertEqual(self.rows()["sc"], "rejected")
            self.review("accepted")
            self.assertEqual(self.now(), ("reviewed", ["writer"], "rev", None))
            self.pull(self.sc2, "superchecker")
            self.assertEqual(
                self.rows(),
                {"writer": "labeled", "rev": "accepted", "sc2": "unvalidated"},
            )
            self.check("validated", user=self.sc2)
            self.assertEqual(self.now()[0], "super_checked")

        self.each_removal(scenario)

    def test_reviewer_and_then_annotator_both_removed_while_it_is_sent_back(self):
        def scenario(remove):
            self.under_review()
            self.review("to_be_revised")
            remove(self.rev, "reviewer")
            remove(self.writer, "annotator")
            self.assertEqual(self.rows(), {"writer": "labeled", "rev": "unreviewed"})
            self.assertEqual(self.now(), ("annotated", ["writer"], None, None))
            self.pull(self.rev2, "reviewer")
            self.assertEqual(self.rows(), {"writer": "labeled", "rev2": "unreviewed"})

        self.each_removal(scenario)


class EveryTieIsCutTests(WorkTestCase):
    """Deactivation reaches projects whatever the person's tie to the workspace is, so its "removed" is true."""

    def deactivate(self, user):
        response = self.client_for(self.admin_a).patch(
            edit_url(user), {"is_active": False}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.content)

    def assert_off_the_work(self, user):
        self.assertTrue(self.work.frozen_users.filter(pk=user.pk).exists())
        self.assertTrue(self.ws_a.frozen_users.filter(pk=user.pk).exists())
        self.assertFalse(self.task.annotation_users.filter(pk=user.pk).exists())
        self.assertIsNone(self.row(user))

    def test_a_project_member_who_is_not_a_workspace_member(self):
        self.ws_a.members.remove(self.writer)
        self.pull(self.writer, "annotator")
        self.deactivate(self.writer)
        self.assert_off_the_work(self.writer)

    def test_a_person_already_frozen_in_the_workspace_who_was_given_a_project(self):
        self.ws_a.frozen_users.add(self.writer)
        self.pull(self.writer, "annotator")
        self.deactivate(self.writer)
        self.assert_off_the_work(self.writer)

    def test_reactivation_unfreezes_what_deactivation_froze(self):
        self.ws_a.members.remove(self.writer)
        self.deactivate(self.writer)
        response = self.client_for(self.admin_a).patch(
            edit_url(self.writer), {"is_active": True}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(self.work.frozen_users.filter(pk=self.writer.pk).exists())
        self.assertFalse(Workspace.objects.filter(frozen_users=self.writer).exists())

    def test_a_demoted_owner_is_no_longer_listed_as_a_manager(self):
        for role in (User.ANNOTATOR, User.REVIEWER, User.SUPER_CHECKER):
            with self.subTest(role=role):
                target = self.make_user(f"o{role}@a.test", User.ORGANIZATION_OWNER)
                self.ws_a.managers.add(target)
                response = self.client_for(self.owner).patch(
                    edit_url(target), {"role": role}, format="json"
                )
                self.assertEqual(response.status_code, 200, response.content)
                self.assertFalse(self.ws_a.managers.filter(pk=target.pk).exists())
                self.assertTrue(self.ws_a.members.filter(pk=target.pk).exists())

    def test_a_review_stage_project_is_the_same(self):
        self.set_project(project_stage=REVIEW_STAGE)
        self.under_review()
        self.review("to_be_revised")
        self.deactivate(self.writer)
        self.assertEqual(self.rows(), {"writer": "labeled", "rev": "unreviewed"})
        self.assertEqual(self.now()[0], "annotated")


class SubmittedThenReopenedTests(WorkTestCase):
    """Submitted work that its author turned back into a draft, or skipped, is still submitted work."""

    def test_it_counts_as_submitted_again(self):
        for stage in (ANNOTATION_STAGE, REVIEW_STAGE):
            for status in ("draft", "skipped"):

                def scenario(remove):
                    self.submitted()
                    self.save(self.writer, status)
                    remove(self.writer, "annotator")
                    self.assertEqual(self.rows(), {"writer": "labeled"})
                    self.assertEqual(self.now(), ("annotated", ["writer"], None, None))
                    correct = Task.objects.get(pk=self.task.pk).correct_annotation
                    self.assertEqual(
                        correct and correct.pk,
                        self.row(self.writer).pk if stage == ANNOTATION_STAGE else None,
                    )

                self.set_project(project_stage=stage)
                with self.subTest(stage=stage, status=status):
                    self.each_removal(scenario)

    def test_it_counts_towards_a_task_with_two_annotators(self):
        self.set_project(required_annotators_per_task=2)

        def scenario(remove):
            self.pull(self.writer, "annotator")
            self.pull(self.writer2, "annotator")
            self.submit(self.writer)
            self.save(self.writer, "skipped")
            remove(self.writer, "annotator")
            self.assertEqual(self.rows(), {"writer": "labeled", "writer2": "unlabeled"})
            self.submit(self.writer2)
            self.assertEqual(self.now()[0], "annotated")

        self.each_removal(scenario)


class EmptyHandedRowTests(WorkTestCase):
    """A row that was submitted or sent back but now holds nothing to check (no answers, or a skipped return) is
    kept, not passed on as submitted: the next annotator to pull the task takes it over.
    """

    def give_up(self, status, result):
        row = self.row(self.writer)
        response = self.client_for(self.writer).patch(
            f"/annotation/{row.pk}/",
            {
                "annotation_status": status,
                "result": result,
                "lead_time": 2.0,
                "task_id": self.task.pk,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)

    def test_a_sent_back_task_that_was_skipped_or_emptied(self):
        for status, result in (("skipped", []), ("skipped", RESULT), ("draft", [])):

            def scenario(remove):
                self.under_review()
                self.review("to_be_revised")
                self.give_up(status, result)
                remove(self.writer, "annotator")
                self.assertEqual(
                    self.rows(), {"writer": status, "rev": "to_be_revised"}
                )
                self.assertEqual(self.now(), ("incomplete", [], "rev", None))
                self.pull(self.writer2, "annotator")
                self.assertEqual(
                    self.rows(), {"writer2": "to_be_revised", "rev": "to_be_revised"}
                )
                self.submit(self.writer2)
                self.assertEqual(self.now(), ("annotated", ["writer2"], "rev", None))
                self.save(
                    self.rev,
                    "to_be_revised",
                    parent=self.writer2,
                    review_notes="again",
                )

            with self.subTest(status=status, result=bool(result)):
                self.each_removal(scenario)

    def test_a_submission_that_was_emptied_before_any_review(self):
        def scenario(remove):
            self.submitted()
            self.give_up("skipped", [])
            remove(self.writer, "annotator")
            self.assertEqual(self.rows(), {"writer": "skipped"})
            self.assertEqual(self.now(), ("incomplete", [], None, None))
            self.pull(self.writer2, "annotator")
            self.assertEqual(self.rows(), {"writer2": "unlabeled"})
            # removed again before doing anything: still nothing to pass on
            remove(self.writer2, "annotator")
            self.assertEqual(self.rows(), {"writer2": "unlabeled"})
            self.assertEqual(self.now(), ("incomplete", [], None, None))

        self.each_removal(scenario)


class EveryRoleIsReleasedTests(WorkTestCase):
    """Removal freezes a person in the whole project, so no stage of it may go on waiting for them."""

    def test_removing_an_annotator_who_also_reviews_frees_the_review(self):
        self.work.annotators.add(self.rev2)

        def scenario(remove):
            self.submitted()
            self.pull(self.rev2, "reviewer")
            remove(self.rev2, "annotator")
            self.assertEqual(self.rows(), {"writer": "labeled"})
            self.assertEqual(self.now(), ("annotated", ["writer"], None, None))
            self.pull(self.rev, "reviewer")

        self.each_removal(scenario)

    def test_removing_a_reviewer_who_also_super_checks_frees_the_super_check(self):
        self.work.review_supercheckers.add(self.rev2)  # a reviewer already

        def scenario(remove):
            self.under_review()
            self.review("accepted")
            self.pull(self.rev2, "superchecker")
            remove(self.rev2, "reviewer")
            self.assertEqual(self.now(), ("reviewed", ["writer"], "rev", None))
            self.pull(self.sc, "superchecker")

        self.each_removal(scenario)

    def test_a_project_the_person_was_frozen_in_before_is_released_too(self):
        # as an earlier removal of one role left it
        def scenario(remove):
            self.under_review()
            self.work.frozen_users.add(self.rev)
            self.deactivate_as_admin(self.rev)
            self.assertEqual(self.now(), ("annotated", ["writer"], None, None))
            self.pull(self.rev2, "reviewer")

        scenario(None)

    def deactivate_as_admin(self, user):
        response = self.client_for(self.admin_a).patch(
            edit_url(user), {"is_active": False}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.content)


class StageChangeTests(WorkTestCase):
    def move_to(self, stage):
        response = self.post(
            self.owner,
            f"/projects/{self.work.pk}/change_project_stage/",
            {"project_stage": stage},
        )
        self.assertEqual(response.status_code, 200, response.content)

    def test_a_removed_reviewer_gets_nothing_back(self):
        self.set_project(project_stage=REVIEW_STAGE)

        def scenario(remove):
            self.under_review()
            self.review("to_be_revised")
            self.submit()
            remove(self.rev, "reviewer")
            self.move_to(ANNOTATION_STAGE)
            self.move_to(REVIEW_STAGE)
            self.assertEqual(self.now(), ("annotated", ["writer"], None, None))
            self.pull(self.rev2, "reviewer")

        self.each_removal(scenario)

    def test_a_removed_super_checker_gets_nothing_back(self):
        def scenario(remove):
            self.under_check()
            self.check("rejected")
            self.review("accepted")
            remove(self.sc, "superchecker")
            self.move_to(REVIEW_STAGE)
            self.move_to(SUPERCHECK_STAGE)
            self.assertEqual(self.now(), ("reviewed", ["writer"], "rev", None))
            self.pull(self.sc2, "superchecker")

        self.each_removal(scenario)


class RowLockTests(WorkTestCase):
    def test_a_removal_locks_the_task_and_the_row_it_decides_on(self):
        self.under_review()
        with CaptureQueriesContext(connection) as queries:
            response = self.post(
                self.manager,
                f"/projects/{self.work.pk}/remove_reviewer/",
                {"ids": [self.rev.pk]},
            )
        self.assertEqual(response.status_code, 200, response.content)
        locked = [q["sql"] for q in queries if "FOR UPDATE" in q["sql"]]
        self.assertTrue(any('FROM "tasks_task"' in sql for sql in locked), locked)
        self.assertTrue(any('FROM "tasks_annotation"' in sql for sql in locked), locked)
