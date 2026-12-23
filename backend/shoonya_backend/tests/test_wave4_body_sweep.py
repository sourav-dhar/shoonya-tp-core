"""Body / query-string sweep (review 4, I4).

Complements test_wave3_route_sweep: there the id in the PATH names a foreign object; here the id in the path is the
actor's OWN object (so the scoping check of ScopedViewSetMixin passes and the action body runs) and every id in the
BODY and in the QUERY STRING names an object of a THIRD organisation (organisation C, ids 88000x). Routes without an id
in the path are swept as well (they are exactly the ones the path-id sweep cannot reach).

For every route x method x actor (annotator, reviewer, super checker, workspace manager, owner, Admin role of org A)
it fails on:
  * a response that contains text of organisation C;
  * any change to organisation C's rows, or any new link between organisation A and C rows (DB snapshot compare);
  * any Celery job queued with an id or address of organisation C in its arguments (jobs are captured, not run);
  * any mail to an address of organisation C;
  * a 500 answer that is not listed in KNOWN_500 (with a reason).
Each call runs in a savepoint that is rolled back, so calls do not influence each other.

A route the sweep did not reach (other than framework routes) also fails: a new route cannot escape the sweep.
"""
import re
from unittest import mock

from django.core import mail
from django.db import transaction
from django.urls import get_resolver
from django.urls.resolvers import URLPattern, URLResolver

from dataset.models import DatasetInstance, SentenceText
from hub.models import ContributionExclusion, HubExportJob, HubExportTarget, HubImportJob
from notifications.models import Notification
from organizations.models import Organization
from projects.annotation_schema import presets
from projects.models import Project
from tasks.models import Annotation, Prediction, Task
from users.models import User
from workspaces.models import Workspace

from .helpers import PASSWORD, TenantTestCase

ORG_C, WS_C, P_C, T_C, A_C, PR_C, DS_C, I_C, U_C, M_C, O_C, R_C, N_C = range(880001, 880014)
C_IDS = {str(i) for i in (ORG_C, WS_C, P_C, T_C, A_C, PR_C, DS_C, I_C, U_C, M_C, O_C, R_C, N_C)}
C_MARKERS = ("org C secret", "@c.test", "Project C", "C ws", "C data", "C dataset secret")

#: third-party URL trees that are not ours (see FRAMEWORK_PREFIXES in test_wave3_route_sweep)
SKIP_PREFIXES = ("admin/", "session/", "swagger", "redoc")
#: public routes with no data of ours: login, reset and sign-up are throttled and covered by their own tests
SKIP_ACTIONS = {"login", "reset_password", "sign_up_user"}
#: Calls that answer 500 on this body, with the reason. A new 500 fails the build. Keep this EMPTY where possible.
KNOWN_500 = {}


def walk(patterns, prefix=""):
    for p in patterns:
        if isinstance(p, URLResolver):
            yield from walk(p.url_patterns, prefix + str(p.pattern))
        elif isinstance(p, URLPattern):
            yield prefix + str(p.pattern), p


def foreign_body(actor_id):
    return {
        "project_id": P_C, "task_id": T_C, "task": T_C, "task_ids": [T_C], "project_task_ids": [T_C],
        "project_task_start_id": T_C, "project_task_end_id": T_C,
        "user_id": U_C, "user_ids": [U_C], "ids": [U_C], "userId": U_C, "annotation_users": [U_C],
        "review_user": R_C, "super_check_user": R_C, "completed_by": actor_id,
        "dataset_id": [DS_C], "instance_ids": [DS_C], "dataset_instance_id": DS_C,
        "input_dataset_instance_id": DS_C, "output_dataset_instance_id": DS_C,
        "export_dataset_instance_id": DS_C, "workspace_id": WS_C, "workspace": WS_C,
        "organization_id": ORG_C, "organisation_id": ORG_C, "organization": ORG_C,
        "organisation": ORG_C, "parent_annotation": A_C, "parent_instance_id": DS_C,
        "data_item_ids": [I_C], "data_item_start_id": I_C, "data_item_end_id": I_C,
        "input_data": I_C, "output_data": I_C, "correct_annotation": A_C, "notif_id": [N_C],
        "id": WS_C, "report_level": 2, "users": [U_C], "managers": [M_C], "members": [U_C],
        "annotators": [U_C], "annotation_reviewers": [R_C], "frozen_users": [U_C],
        "from_date": "2000-01-01", "to_date": "2030-01-01", "start_date": "2000-01-01",
        "end_date": "2030-01-01", "project_type": "MonolingualTranslation", "reports_type": "annotation",
        "tgt_language": None, "task_status": "annotated", "annotation_status": "labeled",
        "review_status": "accepted", "mode": "annotation", "result": [], "data": {"text": "x"},
        "send_mail": True, "annotation_statistics": True, "fields_list": "text",
        "languages": "['Hindi']", "api_type": "indic-trans-v2", "automate_missing_data_items": "true",
        "checks_for_particular_languages": "false", "schedule": "Daily", "schedule_day": 1,
        "title": "t", "label_config": "<View></View>", "project_mode": "Annotation",
        "required_annotators_per_task": 1, "instance_name": "n", "dataset_type": "SentenceText",
        "workspace_name": "w", "find_words": "a", "replace_words": "b", "enable_mail": False,
        "lead_time": 1, "periodical_type": "weekly", "participation_types": [1, 2, 3],
        # the schema routes (P1-4b): a valid draft, so the preview gets as far as looking at the dataset and record ids
        "schema": presets.preset_json("web_text_keep_drop"), "record_id": I_C, "expected_version": 1,
    }


#: How the ids of organisation C are written in the body (review 5, I5): the integers of the first sweep, the same
#: ids as text, as floats, wrapped in a dict (``{"id": 5}``), and lists that mix every kind with junk.
SHAPES = ("int", "str", "float", "dict", "mixed")


def shaped(value, shape):
    if shape == "int":
        return value
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value >= ORG_C:
        return {
            "str": str(value),
            "float": float(value),
            "dict": {"id": value},
            "mixed": str(value),
        }[shape]
    if isinstance(value, list) and value and all(isinstance(v, int) and v >= ORG_C for v in value):
        if shape == "mixed":
            return [value[0], str(value[0]), float(value[0]), {"id": value[0]}, None, "x"]
        return [shaped(v, shape) for v in value]
    return value


def shaped_body(body, shape):
    return {k: shaped(v, shape) for k, v in body.items()}


FOREIGN_QUERY = (
    f"?project_id={P_C}&user_id={U_C}&task_id={T_C}&workspace_id={WS_C}&dataset_id={DS_C}"
    f"&annotator_id={U_C}&reviewer_id={R_C}&superchecker_id={R_C}&userId={U_C}&organisation_id={ORG_C}"
    f"&req_user={U_C}&task_name=projects.tasks.export_project_in_place&export_type=CSV"
    f"&annotation_status=['labeled']&review_status=['accepted']&supercheck_status=['validated']"
    f"&task_status=['annotated']&deduplicate_fields_list=text&project_type=MonolingualTranslation"
    f"&dataset_instance_id={DS_C}"
)


class IndependentBodyIdSweep(TenantTestCase):
    def setUp(self):
        super().setUp()
        c = Organization.objects.create(id=ORG_C, title="Org C")
        self.org_c = c
        mk = lambda pk, email, role: User.objects.create_user(
            id=pk, email=email, password=PASSWORD, username=email.split("@")[0], role=role,
            organization=c, is_approved=True, has_accepted_invite=True, invited_by=None, enable_mail=True,
        )
        self.u_c = mk(U_C, "annotator@c.test", User.ANNOTATOR)
        self.m_c = mk(M_C, "manager@c.test", User.WORKSPACE_MANAGER)
        self.o_c = mk(O_C, "owner@c.test", User.ORGANIZATION_OWNER)
        self.r_c = mk(R_C, "reviewer@c.test", User.REVIEWER)
        self.ws_c = Workspace.objects.create(id=WS_C, organization=c, workspace_name="C ws", created_by=self.o_c)
        self.ws_c.managers.add(self.m_c)
        self.ws_c.members.add(self.u_c, self.r_c)
        self.ds_c = DatasetInstance.objects.create(
            instance_id=DS_C, instance_name="C data", organisation_id=c, dataset_type="SentenceText"
        )
        self.ds_c.users.add(self.m_c)
        self.item_c = SentenceText.objects.create(id=I_C, instance_id=self.ds_c, language="English", text="C dataset secret")
        self.p_c = Project.objects.create(
            id=P_C, title="Project C", organization_id=c, workspace_id=self.ws_c, created_by=self.o_c,
            is_published=True, project_type="MonolingualTranslation",
        )
        self.p_c.annotators.add(self.u_c, self.r_c)
        self.p_c.annotation_reviewers.add(self.r_c)
        self.p_c.dataset_id.add(self.ds_c)
        self.t_c = Task.objects.create(
            id=T_C, project_id=self.p_c, data={"text": "org C secret"}, task_status="annotated",
            review_user=self.r_c, input_data=self.item_c,
        )
        self.t_c.annotation_users.add(self.u_c)
        self.a_c = Annotation.objects.create(
            id=A_C, task=self.t_c, result=[{"v": "org C secret"}], completed_by=self.u_c, annotation_status="labeled"
        )
        self.pr_c = Prediction.objects.create(id=PR_C, task=self.t_c, result={"v": "org C secret"})
        n = Notification.objects.create(id=N_C, title="org C secret", notification_type="x")
        n.reciever_user_id.add(self.u_c)

        # Org A objects the actors may legitimately use in the path
        self.ds_a = DatasetInstance.objects.create(instance_name="A data", organisation_id=self.org, dataset_type="SentenceText")
        self.ds_a.users.add(self.manager)
        self.item_a = SentenceText.objects.create(instance_id=self.ds_a, language="English", text="org A text")
        self.project_a.dataset_id.add(self.ds_a)
        self.project_a.project_type = "MonolingualTranslation"
        self.project_a.save()
        self.prediction_a = Prediction.objects.create(task=self.task_a, result={})
        # a hub job on each side; the one of organisation A is on its own DocumentRecord dataset
        docs_a = DatasetInstance.objects.create(instance_name="A docs", organisation_id=self.org, dataset_type="DocumentRecord")
        self.job_a = HubImportJob.objects.create(
            organization=self.org, dataset_instance=docs_a, kind="preview", repo_id="a/b"
        )
        HubImportJob.objects.create(
            organization=c, dataset_instance=self.ds_c, kind="import", repo_id="c/d", error_message="org C secret",
            preview_json={"columns": [], "rows": [{"text": "org C secret"}]},
        )
        # an export job and an exclusion on each side
        self.export_a, _ = (
            HubExportJob.objects.create(
                organization=organization,
                target=HubExportTarget.objects.create(
                    organization=organization, repo_id=name, repo_key=name, pseudonym_secret=b"s" * 32
                ),
                project=project,
                state=HubExportJob.BUILT,
                report_json={"form_text": [{"where": "title", "text": marker}]},
            )
            for organization, project, name, marker in (
                (self.org, self.project_a, "space/a", "org A text"),
                (c, self.p_c, "space/c", "org C secret"),
            )
        )
        self.exclusion_a = ContributionExclusion.objects.create(organization=self.org, user=self.outsider)
        ContributionExclusion.objects.create(organization=c, user=self.u_c, reason="org C secret")

    # ---- state of org C and of links between org A and org C ----
    def snapshot(self):
        c = self.org_c
        return (
            list(Task.objects.filter(project_id__organization_id=c).order_by("pk").values_list(
                "pk", "data", "project_id", "task_status", "review_user", "super_check_user", "correct_annotation", "input_data")),
            sorted(Task.objects.filter(project_id__organization_id=c).values_list("pk", "annotation_users")),
            list(Annotation.objects.filter(task__project_id__organization_id=c).order_by("pk").values_list(
                "pk", "result", "task", "completed_by", "annotation_type", "annotation_status", "parent_annotation")),
            list(Prediction.objects.filter(task__project_id__organization_id=c).values_list("pk", "result", "task")),
            list(Project.objects.filter(organization_id=c).values_list(
                "pk", "title", "workspace_id", "is_archived", "is_published", "project_stage", "metadata_json")),
            sorted(Project.objects.filter(organization_id=c).values_list("pk", "annotators")),
            sorted(Project.objects.filter(organization_id=c).values_list("pk", "annotation_reviewers")),
            sorted(Project.objects.filter(organization_id=c).values_list("pk", "frozen_users")),
            sorted(Project.objects.filter(organization_id=c).values_list("pk", "dataset_id")),
            list(Workspace.objects.filter(organization=c).values_list("pk", "workspace_name", "is_archived", "public_analytics")),
            sorted(Workspace.objects.filter(organization=c).values_list("pk", "managers")),
            sorted(Workspace.objects.filter(organization=c).values_list("pk", "members")),
            sorted(Workspace.objects.filter(organization=c).values_list("pk", "frozen_users")),
            list(DatasetInstance.objects.filter(organisation_id=c).values_list("pk", "instance_name", "public_to_managers")),
            sorted(DatasetInstance.objects.filter(organisation_id=c).values_list("pk", "users")),
            list(SentenceText.objects.filter(instance_id__organisation_id=c).values_list("pk", "text", "instance_id")),
            list(User.objects.filter(organization=c).order_by("pk").values_list(
                "pk", "email", "role", "is_active", "is_approved", "enable_mail", "username", "unverified_email")),
            list(Organization.objects.filter(pk=c.pk).values_list("title")),
            list(Notification.objects.filter(pk=N_C).values_list("seen_json")),
            # wave 5 (review 5, I5): frozen users, notifications, reviewer / super check links
            sorted(Notification.objects.filter(reciever_user_id__organization=c).values_list("pk", "title")),
            sorted(Project.objects.filter(organization_id=c).values_list("pk", "review_supercheckers")),
            sorted(Task.objects.filter(project_id__organization_id=c).values_list("pk", "super_check_user", "review_user")),
            # links between the organisations
            Task.objects.filter(project_id__organization_id=self.org, annotation_users__organization=c).count(),
            Task.objects.filter(project_id__organization_id=self.org, review_user__organization=c).count(),
            Annotation.objects.filter(task__project_id__organization_id=self.org, completed_by__organization=c).count(),
            Annotation.objects.filter(task__project_id__organization_id=self.org, parent_annotation__task__project_id__organization_id=c).count(),
            Project.objects.filter(organization_id=self.org, dataset_id__organisation_id=c).count(),
            Project.objects.filter(organization_id=self.org, annotators__organization=c).count(),
            Project.objects.filter(organization_id=self.org, workspace_id__organization=c).count(),
            Workspace.objects.filter(organization=self.org, managers__organization=c).count(),
            Workspace.objects.filter(organization=self.org, members__organization=c).count(),
            DatasetInstance.objects.filter(organisation_id=self.org, users__organization=c).count(),
            DatasetInstance.objects.filter(organisation_id=self.org, parent_instance_id=DS_C).count(),
            Task.objects.filter(project_id__organization_id=self.org, input_data__instance_id__organisation_id=c).count(),
            Project.objects.filter(organization_id=c, annotators__organization=self.org).count(),
            Workspace.objects.filter(organization=c, managers__organization=self.org).count(),
            DatasetInstance.objects.filter(organisation_id=c, users__organization=self.org).count(),
            Task.objects.filter(project_id__organization_id=c, annotation_users__organization=self.org).count(),
            Project.objects.filter(organization_id=self.org, frozen_users__organization=c).count(),
            Project.objects.filter(organization_id=self.org, annotation_reviewers__organization=c).count(),
            Project.objects.filter(organization_id=self.org, review_supercheckers__organization=c).count(),
            Task.objects.filter(project_id__organization_id=self.org, super_check_user__organization=c).count(),
            Workspace.objects.filter(organization=self.org, frozen_users__organization=c).count(),
            Notification.objects.filter(reciever_user_id__organization=c, title__contains="Project A").count(),
            Notification.objects.filter(reciever_user_id__organization=c).exclude(pk=N_C).count(),
            Project.objects.filter(organization_id=c, frozen_users__organization=self.org).count(),
            Project.objects.filter(organization_id=c, review_supercheckers__organization=self.org).count(),
            list(HubImportJob.objects.filter(dataset_instance__organisation_id=c).order_by("pk").values_list(
                "pk", "state", "organization", "created_by", "kind", "repo_id")),
            HubImportJob.objects.filter(organization=c).count(),
            list(HubExportJob.objects.filter(organization=c).order_by("pk").values_list("pk", "state", "project", "target")),
            list(HubExportTarget.objects.filter(organization=c).order_by("pk").values_list("pk", "project", "repo_id")),
            list(ContributionExclusion.objects.filter(organization=c).order_by("pk").values_list("pk", "user")),
            # no person of organisation C in the list of organisation A, and no export of C's project for A
            ContributionExclusion.objects.filter(organization=self.org, user__organization=c).count(),
            HubExportJob.objects.filter(organization=self.org, project__organization_id=c).count(),
        )

    def own_path_id(self, actor, cls_name, action):
        if cls_name == "TaskViewSet" and action in ("delete_project_tasks", "find_and_replace_words_in_annotation"):
            return self.project_a.pk
        if cls_name == "DatasetItemsViewSet" and action == "delete_data_items":
            return self.ds_a.pk
        return {
            "ProjectViewSet": self.project_a.pk, "TaskViewSet": self.task_a.pk,
            "AnnotationViewSet": self.annotation_a.pk, "PredictionViewSet": self.prediction_a.pk,
            "OrganizationViewSet": self.org.pk, "OrganizationPublicViewSet": self.org.pk,
            "WorkspaceViewSet": self.ws_a.pk, "WorkspaceCustomViewSet": self.ws_a.pk,
            "WorkspaceusersViewSet": self.ws_a.pk, "DatasetInstanceViewSet": self.ds_a.pk,
            "DatasetItemsViewSet": self.item_a.pk, "UserViewSet": actor.pk, "AnalyticsViewSet": actor.pk,
            "InviteViewSet": "QQQQ", "AuthViewSet": 1, "HubImportJobViewSet": self.job_a.pk,
            "HubExportViewSet": self.export_a.pk, "ContributionExclusionViewSet": self.exclusion_a.pk,
        }.get(cls_name, self.project_a.pk)

    def build(self, route, actor, cls_name, action):
        url = route.replace("^", "").replace("$", "")
        pid = self.own_path_id(actor, cls_name, action)
        url = re.sub(r"\(\?P<pk>[^)]*\)", str(pid), url)
        url = url.replace("<int:project_id>", str(self.project_a.pk)).replace("<str:dataset_type>", "SentenceText")
        if "(?P<" in url or "<" in url:
            return None
        return "/" + url.lstrip("/")

    def calls(self):
        for route, p in walk(get_resolver().url_patterns):
            plain = route.lstrip("^")
            if plain.startswith(SKIP_PREFIXES) or "(?P<format>" in route:
                continue
            cb = p.callback
            cls = getattr(cb, "cls", None) or getattr(cb, "view_class", None)
            name = cls.__name__ if cls else cb.__name__
            if name in ("APIRootView", "LoginView", "LogoutView"):
                continue
            actions = getattr(cb, "actions", None)
            if actions:
                pairs = [(m, a) for m, a in actions.items() if a not in SKIP_ACTIONS and m not in ("head", "options")]
            else:
                pairs = [(m, m) for m in ("get", "post", "put", "patch", "delete") if cls and hasattr(cls, m)]
            for method, action in pairs:
                yield route, name, method, action

    def test_sweep(self):
        actors = [("annotator", self.annotator), ("reviewer", self.reviewer), ("checker", self.checker),
                  ("manager", self.manager), ("owner", self.owner), ("admin", self.admin_a)]
        findings, errors500, n = [], [], 0
        reached = set()
        queued = []

        def fake_apply_async(task_self, args=None, kwargs=None, *a, **kw):
            queued.append((task_self.name, repr(args), repr(kwargs)))

            class R:
                id = "fake"
            return R()

        def fake_send_task(app_self, name, args=None, kwargs=None, *a, **kw):
            queued.append((name, repr(args), repr(kwargs)))

        base = self.snapshot()
        with mock.patch("celery.app.task.Task.apply_async", fake_apply_async), mock.patch(
            "celery.app.base.Celery.send_task", fake_send_task
        ):
            for label, actor in actors:
                client = self.client_for(actor)
                for route, cls_name, method, action in self.calls():
                    url = self.build(route, actor, cls_name, action)
                    if url is None:
                        continue
                    reached.add(route)
                    variants = [("body", "", "int"), ("body+query", FOREIGN_QUERY, "int")] + [
                        ("body", "", shape) for shape in SHAPES[1:]
                    ]
                    for variant, query, shape in variants:
                        if method in ("get", "delete") and variant == "body":
                            continue
                        n += 1
                        queued.clear()
                        mail.outbox = []
                        where = (
                            f"{method.upper()} {url}{'?..' if query else ''} as {label} "
                            f"[{cls_name}.{action}] ids={shape}"
                        )
                        status, body, after = "EXC", "", base
                        try:
                            with transaction.atomic():
                                if method == "get":
                                    resp = client.get(url + query)
                                else:
                                    resp = getattr(client, method)(
                                        url + query, shaped_body(foreign_body(actor.pk), shape), format="json"
                                    )
                                status = resp.status_code
                                body = (b"".join(resp.streaming_content) if getattr(resp, "streaming", False) else resp.content).decode(errors="ignore")
                                try:
                                    after = self.snapshot()
                                except Exception:
                                    findings.append(f"BROKEN-TX {where} -> {status}")
                                    after = base
                                transaction.set_rollback(True)
                        except Exception as exc:  # a crash inside the test client
                            status, body = "EXC", repr(exc)[:120]
                        if status == 500 or status == "EXC":
                            if (cls_name, action) not in KNOWN_500:
                                errors500.append(where)
                        leaked = [m for m in C_MARKERS if m in body]
                        if leaked:
                            findings.append(f"LEAK {where} -> {status} markers={leaked}")
                        if after != base:
                            diff = [i for i, (x, y) in enumerate(zip(base, after)) if x != y]
                            findings.append(f"WRITE {where} -> {status} changed snapshot parts {diff}")
                        jobs = [q for q in queued if any(i in (q[1] + q[2]) for i in C_IDS) or "@c.test" in (q[1] + q[2])]
                        if jobs:
                            findings.append(f"CELERY {where} -> {status} {jobs[0][0]} {jobs[0][2][:160]}")
                        mails = [m.to for m in mail.outbox if any("@c.test" in t for t in m.to)]
                        if mails:
                            findings.append(f"MAIL {where} -> {status} to {mails}")
        self.assertGreater(n, 4000, "the sweep did not run")
        # every route of ours that has a ViewSet action or a view must have been reached by at least one call
        missing = []
        for route, p in walk(get_resolver().url_patterns):
            plain = route.lstrip("^")
            if plain.startswith(SKIP_PREFIXES) or "(?P<format>" in route:
                continue
            cls = getattr(p.callback, "cls", None) or getattr(p.callback, "view_class", None)
            if cls is not None and cls.__name__ in ("APIRootView", "LoginView", "LogoutView"):
                continue
            actions = getattr(p.callback, "actions", None)
            if actions and set(actions.values()) <= SKIP_ACTIONS:
                continue
            if route not in reached:
                missing.append(route)
        self.assertEqual(missing, [], "routes the body sweep never called:\n" + "\n".join(missing))
        print("\nBODY SWEEP calls=%d findings=%d" % (n, len(findings)))
        self.assertEqual(findings, [], "\n".join(findings[:40]))
        self.assertEqual(errors500, [], "500 answers (fix them or list them in KNOWN_500 with a reason):\n" + "\n".join(errors500[:60]))
