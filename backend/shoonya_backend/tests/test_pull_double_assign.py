"""The three pulls (annotation, review, super check) hand a task to one person only, and only together with its
annotation.

A pull is guarded by a lock of its project that expires after PROJECT_LOCK_TTL (5 s), so a longer pull runs beside the
next one. The races below set the TTL to 0, run two real requests on two database connections and hold each of them at
chosen statements, so that they interleave the same way on every run."""

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from unittest import mock

from django.db import IntegrityError, connection, transaction
from django.test import TransactionTestCase, override_settings

from organizations.models import Organization
from projects.label_config_source import CUSTOM_PROJECT_TYPE
from projects.models import Project
from shoonya_backend import throttling
from tasks.models import Annotation, Task
from users.models import User
from workspaces.models import Workspace

from .helpers import SecurityTestCase, TenantTestCase

PULLS = {
    "assign_new_tasks": {"state": "incomplete", "type": 1, "role": User.ANNOTATOR, "before": None},
    "assign_new_review_tasks": {"state": "annotated", "type": 2, "role": User.REVIEWER, "before": 1},
    "assign_new_supercheck_tasks": {"state": "reviewed", "type": 3, "role": User.SUPER_CHECKER, "before": 2},
}
NONE_LEFT = {
    "assign_new_tasks": "No tasks left for assignment in this project",
    "assign_new_review_tasks": "No tasks available for review in this project",
    "assign_new_supercheck_tasks": "No tasks available for supercheck in this project",
}
BASE_TIME = datetime(2026, 1, 1, tzinfo=timezone.utc)


def claims(sql):
    """The first statement with which a pull takes a task."""
    return sql.startswith(('UPDATE "tasks_task"', 'INSERT INTO "tasks_task_annotation_users"')) or (
        'FROM "tasks_task"' in sql and "FOR UPDATE" in sql
    )


def inserts_annotation(sql):
    return sql.startswith('INSERT INTO "tasks_annotation"')


def holders(task, route):
    """Who holds ``task`` after pulls of ``route``."""
    task = Task.objects.get(pk=task.pk)
    if route == "assign_new_tasks":
        return set(task.annotation_users.values_list("pk", flat=True))
    held = task.review_user_id if route == "assign_new_review_tasks" else task.super_check_user_id
    return set() if held is None else {held}


@override_settings(PROJECT_LOCK_TTL=0)
class PullsThatOutliveTheirLock(TransactionTestCase):
    """Two people pull at the same time and the lock of the first has expired."""

    make_user = SecurityTestCase.make_user
    client_for = SecurityTestCase.client_for

    def setUp(self):
        super().setUp()
        throttling.store.clear()
        self.addCleanup(throttling.store.clear)
        rate = mock.patch.object(throttling.GlobalUserThrottle, "rate", "1000000/min")
        rate.start()
        self.addCleanup(rate.stop)
        self.org = Organization.objects.create(title="Race Org")
        self.owner = self.make_user("owner@race.test", User.ORGANIZATION_OWNER)
        self.author = self.make_user("author@race.test", User.ANNOTATOR)
        self.ws = Workspace.objects.create(organization=self.org, workspace_name="race", created_by=self.owner)

    def seed(self, route, count, **fields):
        """A project with ``count`` tasks ready for ``route`` and two people who may pull them."""
        spec = PULLS[route]
        project = Project.objects.create(
            title=route,
            organization_id=self.org,
            workspace_id=self.ws,
            created_by=self.owner,
            is_published=True,
            project_stage=3,
            k_value=100,
            **fields,
        )
        name = route.split("_")[-2]
        people = [self.make_user(f"{name}{i}@race.test", spec["role"]) for i in (1, 2)]
        for person in people:
            project.annotators.add(person)
            project.annotation_reviewers.add(person)
            project.review_supercheckers.add(person)
        tasks = []
        for i in range(count):
            task = Task.objects.create(project_id=project, data={"text": f"t{i}"}, task_status=spec["state"])
            if spec["before"]:
                annotation = Annotation.objects.create(
                    task=task, result=[], completed_by=self.author, annotation_type=spec["before"]
                )
                # the first task is pulled first
                Annotation.objects.filter(pk=annotation.pk).update(updated_at=BASE_TIME - timedelta(minutes=i))
            tasks.append(task)
        return project, people, tasks

    def pull_in_thread(self, project, route, person, wrapper, answers):
        def run():
            try:
                with connection.execute_wrapper(wrapper):
                    answers[person.pk] = self.client_for(person).post(
                        f"/projects/{project.pk}/{route}/", {"num_tasks": 3}, format="json"
                    )
            finally:
                connection.close()

        thread = threading.Thread(target=run)
        thread.start()
        return thread

    def check(self, route, people, tasks, expected):
        """``expected`` tasks for each person, nobody shares one, and a taken task has exactly its holder's
        annotation."""
        spec = PULLS[route]
        taken = {person.pk: 0 for person in people}
        for task in tasks:
            holding = holders(task, route)
            authors = list(
                Annotation.objects.filter(task=task, annotation_type=spec["type"]).values_list(
                    "completed_by", flat=True
                )
            )
            self.assertLessEqual(len(holding), 1, f"task {task.data['text']} is held by two people")
            self.assertEqual(sorted(authors), sorted(holding), f"task {task.data['text']}: holders and annotations")
            for pk in holding:
                taken[pk] += 1
        self.assertEqual([taken[person.pk] for person in people], expected)

    def side_by_side(self, route, **fields):
        """Both pulls have read the eligible tasks before either takes one, and both are about to insert their first
        annotation at the same moment (unless one of them is made to wait by the other)."""
        project, people, tasks = self.seed(route, 6, **fields)
        gates = [(claims, threading.Barrier(2)), (inserts_annotation, threading.Barrier(2))]
        answers = {}

        def wrapper_of():
            passed = set()

            def wrapper(execute, sql, params, many, context):
                for matches, barrier in gates:
                    if barrier not in passed and matches(sql):
                        passed.add(barrier)
                        try:
                            barrier.wait(timeout=3)
                        except threading.BrokenBarrierError:
                            pass  # the other pull is waiting for this one's row
                return execute(sql, params, many, context)

            return wrapper

        threads = [self.pull_in_thread(project, route, person, wrapper_of(), answers) for person in people]
        for thread in threads:
            thread.join(60)
        self.assertEqual([answers[p.pk].status_code for p in people], [200, 200], [a.content for a in answers.values()])
        self.check(route, people, tasks, [3, 3])

    def paused_before_its_first_claim(self, project, route, person, meanwhile):
        """One pull of ``person``: it reads the eligible tasks, then ``meanwhile`` runs, then it goes on."""
        paused, resume, answers = threading.Event(), threading.Event(), {}

        def pause(execute, sql, params, many, context):
            if not paused.is_set() and claims(sql):
                paused.set()
                resume.wait(30)
            return execute(sql, params, many, context)

        thread = self.pull_in_thread(project, route, person, pause, answers)
        self.assertTrue(paused.wait(30))
        meanwhile()
        resume.set()
        thread.join(60)
        return answers[person.pk]

    def another_pull(self, project, route, person):
        """A pull from start to end, on a connection of its own."""
        answers = {}
        self.pull_in_thread(project, route, person, lambda execute, *args: execute(*args), answers).join(60)
        self.assertEqual(answers[person.pk].status_code, 200, answers[person.pk].content)

    def overtaken(self, route, count, expected, status):
        """The first pull reads the eligible tasks, then the second one runs from start to end."""
        project, (slow, fast), tasks = self.seed(route, count)
        response = self.paused_before_its_first_claim(
            project, route, slow, lambda: self.another_pull(project, route, fast)
        )
        self.assertEqual(response.status_code, status, response.content)
        self.check(route, [slow, fast], tasks, expected)
        if status == 404:
            self.assertEqual(response.json(), {"message": NONE_LEFT[route]})

    def left_the_stage(self, route, new_state):
        """The first three tasks of the list move on after the pull has read it: it takes the other three."""
        project, people, tasks = self.seed(route, 6)
        first_three = Task.objects.filter(pk__in=[task.pk for task in tasks[:3]])
        response = self.paused_before_its_first_claim(
            project, route, people[0], lambda: first_three.update(task_status=new_state)
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            [holders(task, route) for task in tasks],
            [set()] * 3 + [{people[0].pk}] * 3,
        )

    def test_an_annotation_pull_skips_a_task_that_has_left_the_stage(self):
        self.left_the_stage("assign_new_tasks", "annotated")

    def test_a_review_pull_skips_a_task_that_has_left_the_stage(self):
        self.left_the_stage("assign_new_review_tasks", "incomplete")

    def test_a_super_check_pull_skips_a_task_that_has_left_the_stage(self):
        self.left_the_stage("assign_new_supercheck_tasks", "annotated")

    def test_a_second_pull_of_the_same_annotator_takes_other_tasks(self):
        """With two annotators per task the tasks of the first pull are still open, but not to the same person."""
        project, (person, _), tasks = self.seed("assign_new_tasks", 6)
        Project.objects.filter(pk=project.pk).update(required_annotators_per_task=2)
        response = self.paused_before_its_first_claim(
            project,
            "assign_new_tasks",
            person,
            lambda: self.another_pull(project, "assign_new_tasks", person),
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([holders(task, "assign_new_tasks") for task in tasks], [{person.pk}] * 6)

    def test_annotation_pulls_side_by_side(self):
        self.side_by_side("assign_new_tasks")

    def test_review_pulls_side_by_side(self):
        self.side_by_side("assign_new_review_tasks")

    def test_super_check_pulls_side_by_side(self):
        self.side_by_side("assign_new_supercheck_tasks")

    def test_annotation_pulls_of_a_custom_project_side_by_side(self):
        """They run one after the other under the lock of the project row, without a lock of the task rows."""
        self.side_by_side("assign_new_tasks", project_type=CUSTOM_PROJECT_TYPE)

    def test_a_custom_project_pull_does_not_hold_the_rows_of_the_tasks_it_has_taken(self):
        """The whole pull of a custom project is one transaction (the schema lock): row locks would add up in it, and a
        bulk update of the tasks would wait for the pull, or deadlock with it."""
        project, (person, _), tasks = self.seed("assign_new_tasks", 3, project_type=CUSTOM_PROJECT_TYPE)
        paused, resume, answers, inserts = threading.Event(), threading.Event(), {}, []

        def pause(execute, sql, params, many, context):
            if inserts_annotation(sql):
                inserts.append(sql)
                if len(inserts) == 2:  # the first task is taken, the pull is not over
                    paused.set()
                    resume.wait(30)
            return execute(sql, params, many, context)

        thread = self.pull_in_thread(project, "assign_new_tasks", person, pause, answers)
        try:
            self.assertTrue(paused.wait(30))
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '3s'")
                Task.objects.filter(project_id=project).update(metadata_json={"moved": True})
        finally:
            resume.set()
            thread.join(60)
        self.assertEqual(answers[person.pk].status_code, 200, answers[person.pk].content)
        self.assertEqual([holders(task, "assign_new_tasks") for task in tasks], [{person.pk}] * 3)

    def test_an_overtaken_annotation_pull_takes_the_next_tasks(self):
        self.overtaken("assign_new_tasks", 6, [3, 3], 200)

    def test_an_overtaken_review_pull_takes_the_next_tasks(self):
        self.overtaken("assign_new_review_tasks", 6, [3, 3], 200)

    def test_an_overtaken_super_check_pull_takes_the_next_tasks(self):
        self.overtaken("assign_new_supercheck_tasks", 6, [3, 3], 200)

    def test_an_overtaken_annotation_pull_with_nothing_left_says_so(self):
        self.overtaken("assign_new_tasks", 3, [0, 3], 404)

    def test_an_overtaken_review_pull_with_nothing_left_says_so(self):
        self.overtaken("assign_new_review_tasks", 3, [0, 3], 404)

    def test_an_overtaken_super_check_pull_with_nothing_left_says_so(self):
        self.overtaken("assign_new_supercheck_tasks", 3, [0, 3], 404)


class Pulls(TenantTestCase):
    def setUp(self):
        super().setUp()
        Project.objects.filter(pk=self.project_a.pk).update(project_stage=3, k_value=100)
        Task.objects.filter(pk=self.task_a.pk).delete()

    def task(self, name, state, annotations=(), minutes=0):
        """A task in ``state`` with ``annotations`` of (user, type), updated ``minutes`` before BASE_TIME."""
        task = Task.objects.create(project_id=self.project_a, data={"text": name}, task_status=state)
        parent = None
        for user, kind in annotations:
            parent = Annotation.objects.create(
                task=task, result=[], completed_by=user, annotation_type=kind, parent_annotation=parent
            )
            Annotation.objects.filter(pk=parent.pk).update(updated_at=BASE_TIME - timedelta(minutes=minutes))
        return task

    def pull(self, user, route, num_tasks):
        return self.client_for(user).post(
            f"/projects/{self.project_a.pk}/{route}/", {"num_tasks": num_tasks}, format="json"
        )


class APullerWhoAlreadyHasAnAnnotationOnTheTask(Pulls):
    """(task, completed_by) is unique, so no second annotation can be made for them: the task is not theirs to take."""

    def cases(self):
        """route -> (puller, annotations of the task they cannot take, annotations of one they can)"""
        rev, chk, ann = self.reviewer, self.checker, self.annotator
        return {
            # they annotated or reviewed it and are no longer in annotation_users / review_user
            "assign_new_tasks": (ann, [(ann, 2)], []),
            "assign_new_review_tasks": (rev, [(rev, 1)], [(ann, 1)]),
            "assign_new_supercheck_tasks": (chk, [(ann, 1), (chk, 2)], [(ann, 1), (rev, 2)]),
        }

    def scenario(self, route, others):
        Annotation.objects.filter(task__project_id=self.project_a, annotation_type=3).delete()
        Annotation.objects.filter(task__project_id=self.project_a, annotation_type=2).delete()
        Task.objects.filter(project_id=self.project_a).delete()
        user, blocked, free = self.cases()[route]
        state = PULLS[route]["state"]
        bad = self.task("bad", state, blocked)
        good = [self.task(f"good{i}", state, free, minutes=1 + i) for i in range(others)]
        before = Annotation.objects.filter(task=bad).count()
        response = self.pull(user, route, 1)
        # not taken, and nothing of it left behind
        self.assertEqual(holders(bad, route), set())
        self.assertEqual(Annotation.objects.filter(task=bad).count(), before)
        return user, response, good

    def test_it_is_left_and_the_next_task_is_taken(self):
        for route in PULLS:
            with self.subTest(route=route):
                user, response, good = self.scenario(route, 2)
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual([holders(t, route) for t in good], [{user.pk}, set()])
                self.assertTrue(
                    Annotation.objects.filter(
                        task=good[0], completed_by=user, annotation_type=PULLS[route]["type"]
                    ).exists()
                )

    def test_alone_it_is_the_answer_that_nothing_is_left(self):
        for route in PULLS:
            with self.subTest(route=route):
                _, response, _ = self.scenario(route, 0)
                self.assertEqual(response.status_code, 404, response.content)
                self.assertEqual(response.json(), {"message": NONE_LEFT[route]})


class TheClaimAndTheAnnotationAreOne(Pulls):
    def fails(self, error):
        for route, spec in PULLS.items():
            with self.subTest(route=route):
                user = {1: self.annotator, 2: self.reviewer, 3: self.checker}[spec["type"]]
                Task.objects.filter(project_id=self.project_a).exclude(task_status=spec["state"]).update(
                    task_status="exported"
                )
                before = [] if spec["before"] is None else [(self.other_manager, spec["before"])]
                task = self.task(route, spec["state"], before)
                with mock.patch.object(Annotation, "save", side_effect=error):
                    response = self.pull(user, route, 1)
                self.assertEqual(response.status_code, 500, response.content)
                self.assertEqual(holders(task, route), set())

    def test_a_failing_insert_leaves_the_task_unclaimed(self):
        self.fails(RuntimeError("the insert failed"))

    def test_an_integrity_error_that_is_not_a_second_annotation_is_not_swallowed(self):
        self.fails(IntegrityError("something else"))


class ARefusedPullLeavesNoLock(Pulls):
    """A lock left behind makes the next pull of the project wait for PROJECT_LOCK_TTL."""

    def test_the_super_check_limit(self):
        Project.objects.filter(pk=self.project_a.pk).update(k_value=0)
        self.task("t", "reviewed", [(self.annotator, 1), (self.reviewer, 2)])
        response = self.pull(self.checker, "assign_new_supercheck_tasks", 1)
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(response.json(), {"message": "Maximum supercheck tasks limit reached!"})
        self.assertEqual(self.project_a.lock.count(), 0)

    def test_a_num_tasks_that_is_no_number(self):
        self.task("open", "incomplete")
        self.task("annotated", "annotated", [(self.annotator, 1)])
        self.task("reviewed", "reviewed", [(self.annotator, 1), (self.reviewer, 2)])
        for route, user in (
            ("assign_new_tasks", self.annotator),
            ("assign_new_review_tasks", self.reviewer),
            ("assign_new_supercheck_tasks", self.checker),
        ):
            with self.subTest(route=route):
                response = self.pull(user, route, "three")
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(self.project_a.lock.count(), 0)
                self.project_a.lock.all().delete()


class PullResultsUnchanged(Pulls):
    """What a row of pulls leaves behind, recorded on the code of master (RECORD_GOLDEN=1) and compared now."""

    def setUp(self):
        super().setUp()
        ann, rev, chk = self.annotator, self.reviewer, self.checker
        self.rev2 = self.make_user("rev2@a.test", User.REVIEWER)
        self.ann2 = self.make_user("ann2@a.test", User.ANNOTATOR)
        self.ann3 = self.make_user("ann3@a.test", User.ANNOTATOR)
        self.project_a.annotators.add(self.rev2, self.ann2, self.ann3)
        self.project_a.annotation_reviewers.add(self.rev2)
        Project.objects.filter(pk=self.project_a.pk).update(
            required_annotators_per_task=2, max_pending_tasks_per_user=4, tasks_pull_count_per_batch=2
        )
        for i in range(6):
            self.task(f"new{i}", "incomplete")
        # one has two annotators already but nobody in annotation_users: it takes a place of a pull and stays
        self.task("full", "incomplete", [(self.other_manager, 1), (self.outsider, 1)])
        # the puller's own annotation is on it: taking it again only links them
        self.task("mine", "incomplete", [(ann, 1)])
        # two annotators' work: the task comes twice in the review order
        for i in range(5):
            self.task(f"done{i}", "annotated", [(self.other_manager, 1), (self.outsider, 1)], minutes=i // 2)
        # annotated at different times: the task stands twice in the order (done0 twice at its head) and counts twice
        for name, minutes in (("done0", -1), ("done3", 0)):
            Annotation.objects.filter(task__data__text=name, completed_by=self.outsider).update(
                updated_at=BASE_TIME - timedelta(minutes=minutes)
            )
        # reviewed once before, the reviewer unset: it goes back to them
        self.task("again", "annotated", [(self.outsider, 1), (self.rev2, 2)], minutes=1)
        for i in range(5):
            self.task(f"checked{i}", "reviewed", [(self.outsider, 1), (self.other_manager, 2)], minutes=i // 2)
        self.people = {
            "annotator": ann,
            "ann2": self.ann2,
            "ann3": self.ann3,
            "reviewer": rev,
            "rev2": self.rev2,
            "checker": chk,
        }

    def state(self):
        emails = dict(User.objects.values_list("pk", "email"))

        def who(pk):
            return None if pk is None else emails[pk].split("@")[0]

        out = {}
        for task in Task.objects.filter(project_id=self.project_a).order_by("pk"):
            out[task.data["text"]] = [
                task.task_status,
                sorted(who(pk) for pk in task.annotation_users.values_list("pk", flat=True)),
                who(task.review_user_id),
                who(task.super_check_user_id),
                self.annotations_of(task, who),
            ]
        return out

    def annotations_of(self, task, who):
        annotations = list(Annotation.objects.filter(task=task))

        def parent_of(annotation):
            parent = annotation.parent_annotation
            if parent is None:
                return None
            # which of two equally timed annotations a review is built on is up to the query plan of Postgres
            if annotation.annotation_type > 1 and any(
                other.pk != parent.pk
                and other.annotation_type == parent.annotation_type
                and other.updated_at == parent.updated_at
                for other in annotations
            ):
                return "either"
            return who(parent.completed_by_id)

        return sorted(
            f"{a.annotation_type}:{who(a.completed_by_id)}:{a.annotation_status}:{parent_of(a)}" for a in annotations
        )

    def test_a_row_of_pulls(self):
        steps = []
        for person, route, num in (
            ("annotator", "assign_new_tasks", 3),
            ("ann2", "assign_new_tasks", 10),
            ("ann3", "assign_new_tasks", 10),
            ("annotator", "assign_new_tasks", 10),
            ("reviewer", "assign_new_review_tasks", 3),
            ("rev2", "assign_new_review_tasks", 4),
            ("reviewer", "assign_new_review_tasks", 10),
            ("rev2", "assign_new_review_tasks", 10),
            ("checker", "assign_new_supercheck_tasks", 2),
            ("checker", "assign_new_supercheck_tasks", 10),
            ("checker", "assign_new_supercheck_tasks", 10),
        ):
            response = self.pull(self.people[person], route, num)
            steps.append([person, route, num, response.status_code, response.json()["message"], self.state()])
        got = json.loads(json.dumps(steps))
        path = os.path.join(os.path.dirname(__file__), "golden", "pulls.json")
        if os.environ.get("RECORD_GOLDEN"):
            with open(path, "w") as handle:
                json.dump(got, handle, indent=1, sort_keys=True)
        with open(path) as handle:
            self.assertEqual(got, json.load(handle))
