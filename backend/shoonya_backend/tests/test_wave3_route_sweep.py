"""Authenticated route sweep.

Walks every route of the project (``get_resolver()``) and, for every route that carries an object id,
calls it as people of organisation A with the id of an object of organisation B written in every
spelling Python's ``int()`` would accept (``5``, ``+5``, `` 5``, full-width digits, ``05``, ``5/``) or
that must simply not match (``5.0``, ``-5``). The answer must be 403/404/405 and the body must not
contain any of organisation B's data.

The build also fails when a NEW route appears that this sweep cannot classify: every route must be
served by a ViewSet that uses ``ScopedViewSetMixin`` (and has a fixture here for its ids), or be listed
in ``NOT_ID_SCOPED`` with a reason. Adding a route therefore forces a decision.
"""
import re
from urllib.parse import quote

from django.urls import get_resolver
from django.urls.resolvers import URLPattern, URLResolver

from dataset.models import DatasetInstance, SentenceText
from hub.models import ContributionExclusion, HubExportJob, HubExportTarget, HubImportJob
from shoonya_backend.scope import PLAIN_ID_REGEX, ScopedViewSetMixin
from tasks.models import Prediction

from .helpers import TenantTestCase

FOREIGN_MARKERS = (
    "org B secret",
    "Project B",
    "@b.test",
    "B ws",
    "org B dataset secret",
    "B data",
)

#: Third-party URL trees (prefix match is fine: we do not own their routes). Every entry says why.
FRAMEWORK_PREFIXES = {
    "admin/": "Django admin: staff session login only; Caddy does not serve it on the public hosts",
    "session/": "DRF browsable-API login pages (Caddy answers 404 on the public hosts)",
    "swagger": "API docs, staff only (IsAdminUser) and not served by Caddy",
    "redoc": "API docs, staff only (IsAdminUser) and not served by Caddy",
}
#: Routes that do not carry an object of ours in the URL, or that are public by design. Every route of OUR code
#: that is not served by a ScopedViewSetMixin ViewSet must be listed here, EXACTLY (no prefixes: a new route
#: next to an old one fails the build until somebody classifies it), with the reason and what covers it.
#: Their ids in the body / query string are exercised by test_wave4_body_sweep (every one of them is swept).
NOT_ID_SCOPED = {
    "tasks/get_celery_tasks/": "superuser only (test_wave2_platform)",
    "tasks/stopping_celery_tasks/": "superuser only (test_wave2_platform)",
    "tasks/resume_celery_task/": "superuser only (test_wave2_platform)",
    "tasks/delete_celery_task/": "superuser only (test_wave2_platform)",
    "notifications/": "own notifications only (receiver id = caller)",
    "notifications/changeState": "marks only the caller's own notifications as seen (test_wave3_scope.MinorItemTests)",
    "projects/user-projects/": "own bookmarks, limited to visible projects (test_wave3_scope)",
    "projects/<int:project_id>/bookmark/": "visible_projects check in the view (AuthenticatedRouteSweep.test_bookmarks_*)",
    "projects/<int:project_id>/unbookmark/": "visible_projects check in the view (AuthenticatedRouteSweep.test_bookmarks_*)",
    "data/dataset_fields/<str:dataset_type>/": "static field list for a dataset type: no data of ours",
    "logs/transliteration_selection/": "POST writes the caller's own log entry; GET is superuser only (test_wave3_scope.MinorItemTests)",
    "logs/transliteration-log/": "log read: superuser only (test_wave3_scope.MinorItemTests)",
    # functions/*: function views with ids in the body, one entry per route (review 4, I4: no prefix exemption)
    "functions/copy_from_block_text_to_sentence_text": "project must be editable by the caller and the target dataset belong to the project's organisation (_project_and_dataset_for_copy; test_wave3_scope.DatasetScopeTests.test_copy_functions_need_a_dataset_of_the_projects_organisation)",
    "functions/copy_from_ocr_document_to_block_text": "same check as copy_from_block_text_to_sentence_text (_project_and_dataset_for_copy)",
    "functions/automated_sentence_text_translation_job": "owner of the organisation only; every dataset id must belong to that organisation (check_if_particular_organization_owner; test_wave3_scope.DatasetScopeTests); filter_string whitelisted (test_wave4_lookups)",
    "functions/get_indic_trans_supported_languages": "static list of language codes: no data of ours",
    "functions/schedule_conversation_translation_job": "owner of the organisation only; dataset ids checked by check_if_particular_organization_owner (test_wave3_scope.DatasetScopeTests)",
    "functions/schedule_draft_data_json_population": "owner only; dataset ids checked by check_if_particular_organization_owner; filter_string whitelisted (test_wave4_lookups)",
    "functions/schedule_ocr_prediction_json_population": "owner only; dataset ids checked by check_if_particular_organization_owner; filter_string whitelisted (test_wave4_lookups)",
    "functions/schedule_asr_prediction_json_population": "owner only; dataset ids checked by check_if_particular_organization_owner; filter_string whitelisted (test_wave4_lookups)",
    "functions/schedule_project_reports_email": "workspace / organisation named in the body must be run by the caller (_require_scope_access; test_wave3_scope.WorkspaceManagerScopeTests); recipients limited to the caller's organisation",
    "functions/download_all_projects": "workspace / organisation named in the body must be run by the caller (_require_scope_access; test_wave3_scope.WorkspaceManagerScopeTests)",
}
#: framework views without data of ours
FRAMEWORK_VIEWS = {
    "APIRootView": "router index page: lists route names only",
    "LoginView": "DRF browsable-API login page",
    "LogoutView": "DRF browsable-API logout page",
}
#: ViewSets whose URL value is not an object id, with the reason
NOT_AN_ID = {
    "InviteViewSet": "invite code of the public sign-up call, checked together with the invitee's email",
    "AuthViewSet": "public login / reset only; the router's id placeholder means nothing",
}
#: ViewSets whose id is deliberately usable across organisations
PUBLIC_BY_DESIGN = {
    "OrganizationPublicViewSet": "public counter: any organisation id, other organisations only count workspaces that opted in",
}


def _walk(patterns, prefix=""):
    for pattern in patterns:
        if isinstance(pattern, URLResolver):
            yield from _walk(pattern.url_patterns, prefix + str(pattern.pattern))
        else:
            yield prefix + str(pattern.pattern), pattern


def all_routes():
    return [
        (route, p) for route, p in _walk(get_resolver().url_patterns) if isinstance(p, URLPattern)
    ]


def view_class(callback):
    return getattr(callback, "cls", None) or getattr(callback, "view_class", None)


def fullwidth(number):
    return "".join(chr(0xFF10 + int(d)) for d in str(number))


def id_spellings(number):
    """(label, url text) pairs. url text is already percent-encoded where needed."""
    return [
        ("plain", str(number)),
        ("plus", "%2B" + str(number)),
        ("space", "%20" + str(number)),
        ("fullwidth", quote(fullwidth(number))),
        ("zero-padded", "0" + str(number)),
        ("trailing-slash", str(number) + "%2F"),
        ("float", str(number) + ".0"),
        ("negative", "-" + str(number)),
    ]


class RouteSweepBase(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.ds_b = DatasetInstance.objects.create(
            instance_name="B data",
            organisation_id=self.other_org,
            dataset_type="SentenceText",
        )
        self.ds_b.users.add(self.manager_b)
        self.item_b = SentenceText.objects.create(
            instance_id=self.ds_b, language="English", text="org B dataset secret"
        )
        self.project_b.dataset_id.add(self.ds_b)
        self.prediction_b = Prediction.objects.create(task=self.task_b, result={})
        self.prediction_a = Prediction.objects.create(task=self.task_a, result={})
        self.ds_a = DatasetInstance.objects.create(
            instance_name="A data", organisation_id=self.org, dataset_type="SentenceText"
        )
        self.job_a, self.job_b = (
            HubImportJob.objects.create(
                organization=dataset.organisation_id,
                dataset_instance=dataset,
                kind="preview",
                repo_id="a/b",
                preview_json={"columns": [], "rows": [{"text": marker}]},
            )
            for dataset, marker in ((self.ds_a, "org A text"), (self.ds_b, "org B secret"))
        )
        self.item_a = SentenceText.objects.create(
            instance_id=self.ds_a, language="English", text="org A text"
        )
        self.export_a, self.export_b = (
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
                (self.other_org, self.project_b, "space/b", "org B secret"),
            )
        )
        self.exclusion_a = ContributionExclusion.objects.create(organization=self.org, user=self.annotator)
        self.exclusion_b = ContributionExclusion.objects.create(
            organization=self.other_org, user=self.annotator_b, reason="org B secret"
        )

    def foreign_ids(self):
        """view class name -> {action name or '*': id of an object of organisation B}"""
        return {
            "ProjectViewSet": {"*": self.project_b.pk},
            "TaskViewSet": {"*": self.task_b.pk, "delete_project_tasks": self.project_b.pk},
            "AnnotationViewSet": {"*": self.annotation_b.pk},
            "PredictionViewSet": {"*": self.prediction_b.pk},
            "OrganizationViewSet": {"*": self.other_org.pk},
            "WorkspaceViewSet": {"*": self.ws_b.pk},
            "WorkspaceCustomViewSet": {"*": self.ws_b.pk},
            "WorkspaceusersViewSet": {"*": self.ws_b.pk},
            "DatasetInstanceViewSet": {"*": self.ds_b.pk},
            "DatasetItemsViewSet": {"*": self.item_b.pk, "delete_data_items": self.ds_b.pk},
            "UserViewSet": {"*": self.annotator_b.pk},
            "AnalyticsViewSet": {"*": self.manager_b.pk},
            "HubImportJobViewSet": {"*": self.job_b.pk},
            "HubExportViewSet": {"*": self.export_b.pk},
            "ContributionExclusionViewSet": {"*": self.exclusion_b.pk},
        }

    def in_org_ids(self):
        """Objects of organisation A that the 'outsider' (same organisation, in no project) must not reach."""
        return {
            "ProjectViewSet": {"*": self.project_a.pk},
            "TaskViewSet": {"*": self.task_a.pk, "delete_project_tasks": self.project_a.pk},
            "AnnotationViewSet": {"*": self.annotation_a.pk},
            "PredictionViewSet": {"*": self.prediction_a.pk},
            "HubImportJobViewSet": {"*": self.job_a.pk},
            "HubExportViewSet": {"*": self.export_a.pk},
            "ContributionExclusionViewSet": {"*": self.exclusion_a.pk},
        }

    def assert_no_foreign_data(self, response, context):
        if getattr(response, "streaming", False):
            body = b"".join(response.streaming_content).decode(errors="ignore")
        else:
            body = response.content.decode(errors="ignore")
        for marker in FOREIGN_MARKERS:
            self.assertNotIn(marker, body, "%s leaked %r" % (context, marker))


def build_url(route, pattern, id_text):
    """Concrete URL for a route, or None when it has parameters the sweep does not fill."""
    text = route
    text = text.replace("(?P<pk>%s)" % PLAIN_ID_REGEX, id_text)
    text = text.replace("<int:project_id>", id_text)
    text = text.replace("^", "").replace("$", "")
    if "(?P<" in text or "<" in text or "\\" in text:
        return None
    return "/" + text.lstrip("/")


class AuthenticatedRouteSweep(RouteSweepBase):
    def test_every_route_is_classified(self):
        """A new route (or ViewSet) that the sweep cannot classify fails the build."""
        problems = []
        for route, pattern in all_routes():
            cls = view_class(pattern.callback)
            if cls is not None and issubclass(cls, ScopedViewSetMixin):
                if "(?P<pk>" in route or "<int:" in route:
                    if cls.__name__ in NOT_AN_ID or cls.__name__ in PUBLIC_BY_DESIGN:
                        continue
                    if cls.__name__ not in self.foreign_ids():
                        problems.append(
                            "%s (%s): no fixture for its ids in foreign_ids()" % (route, cls.__name__)
                        )
                    if cls.scoped_objects is ScopedViewSetMixin.scoped_objects:
                        problems.append("%s: does not implement scoped_objects()" % cls.__name__)
                    if cls.lookup_value_regex != PLAIN_ID_REGEX and cls.scoped_id_kwarg:
                        problems.append("%s: lookup_value_regex is not [0-9]+" % cls.__name__)
                continue
            if cls is not None and hasattr(cls, "get_queryset") and "ViewSet" in cls.__name__:
                problems.append("%s (%s): a ViewSet without ScopedViewSetMixin" % (route, cls.__name__))
                continue
            if cls is not None and cls.__name__ in FRAMEWORK_VIEWS:
                continue
            plain = route.lstrip("^")
            if plain in NOT_ID_SCOPED or any(plain.startswith(p) for p in FRAMEWORK_PREFIXES):
                continue
            problems.append("%s: unclassified (add it to NOT_ID_SCOPED with a reason)" % route)
        self.assertEqual(problems, [], "\n".join(problems))

    def test_every_viewset_uses_the_numeric_id_regex(self):
        # a LITERAL, not the imported constant: changing PLAIN_ID_REGEX (to \\d+, [0-9]* ...) must fail here
        self.assertEqual(PLAIN_ID_REGEX, "[0-9]+")
        checked = 0
        for route, pattern in all_routes():
            if "(?P<pk>" in route:
                cls = view_class(pattern.callback)
                if cls.__name__ in NOT_AN_ID:
                    continue
                self.assertIn("(?P<pk>[0-9]+)", route, route)
                self.assertEqual(cls.lookup_value_regex, "[0-9]+", cls.__name__)
                checked += 1
        self.assertGreater(checked, 60)

    def run_sweep(self, actor, ids, label):
        client = self.client_for(actor)
        calls = 0
        failures = []
        for route, pattern in all_routes():
            cls = view_class(pattern.callback)
            if cls is None or cls.__name__ not in ids:
                continue
            if "(?P<format>" in route or "(?P<pk>" not in route:
                continue
            actions = dict(getattr(pattern.callback, "actions", None) or {})
            for method, action in list(actions.items()):
                targets = ids[cls.__name__]
                number = targets.get(action, targets["*"])
                for form, id_text in id_spellings(number):
                    url = build_url(route, pattern, id_text)
                    if url is None:
                        failures.append("cannot build %s" % route)
                        continue
                    response = getattr(client, method)(url, {}, format="json")
                    calls += 1
                    where = "%s %s as %s (%s id)" % (method.upper(), url, label, form)
                    if response.status_code not in (401, 403, 404, 405):
                        failures.append("%s -> %s" % (where, response.status_code))
                    try:
                        self.assert_no_foreign_data(response, where)
                    except AssertionError as exc:
                        failures.append(str(exc))
        self.assertGreater(calls, 100, "the sweep did not run")
        self.assertEqual(failures, [], "\n".join(failures[:40]))
        return calls

    def snapshot(self):
        from projects.models import Project
        from tasks.models import Annotation, Task

        return (
            list(Task.objects.order_by("pk").values_list("pk", "data", "project_id", "task_status")),
            list(Annotation.objects.order_by("pk").values_list("pk", "result", "task_id", "completed_by_id", "annotation_type")),
            list(Project.objects.order_by("pk").values_list("pk", "title", "organization_id", "workspace_id")),
            list(DatasetInstance.objects.order_by("pk").values_list("pk", "instance_name", "organisation_id")),
            SentenceText.objects.count(),
            list(self.ws_b.managers.values_list("pk", flat=True)),
            list(self.project_b.annotators.values_list("pk", flat=True)),
            list(HubImportJob.objects.order_by("pk").values_list("pk", "state", "organization", "dataset_instance")),
        )

    def test_annotator_of_another_organisation(self):
        before = self.snapshot()
        self.run_sweep(self.annotator, self.foreign_ids(), "annotator A")
        self.assertEqual(before, self.snapshot())

    def test_workspace_manager_of_another_organisation(self):
        before = self.snapshot()
        self.run_sweep(self.manager, self.foreign_ids(), "workspace manager A")
        self.assertEqual(before, self.snapshot())

    def test_owner_of_another_organisation(self):
        before = self.snapshot()
        self.run_sweep(self.owner, self.foreign_ids(), "owner A")
        self.assertEqual(before, self.snapshot())

    def test_admin_role_of_another_organisation(self):
        before = self.snapshot()
        self.run_sweep(self.admin_a, self.foreign_ids(), "Admin role A")
        self.assertEqual(before, self.snapshot())

    def test_organisation_mate_outside_the_project(self):
        """Same organisation but not a member: project, task, annotation and prediction do not exist."""
        before = self.snapshot()
        self.run_sweep(self.outsider, self.in_org_ids(), "outsider annotator A")
        self.run_sweep(self.other_manager, self.in_org_ids(), "manager of another workspace A")
        self.assertEqual(before, self.snapshot())

    def test_list_routes_show_no_foreign_data(self):
        """Every id-less GET route, as people of organisation A."""
        calls = 0
        for actor in (self.annotator, self.manager, self.owner, self.admin_a):
            client = self.client_for(actor)
            for route, pattern in all_routes():
                if route.lstrip("^").startswith(("admin/", "session/", "swagger", "redoc")):
                    continue
                if "(?P<format>" in route:
                    continue
                url = build_url(route, pattern, "1")
                actions = getattr(pattern.callback, "actions", None)
                if url is None or "(?P<pk>" in route or "<int:" in route:
                    continue
                if actions is not None and "get" not in actions:
                    continue
                if "celery" in url or "download_all" in url:
                    continue
                response = client.get(url)
                calls += 1
                self.assertNotEqual(response.status_code, 500, url)
                self.assert_no_foreign_data(response, "GET %s as %s" % (url, actor.email))
        self.assertGreater(calls, 20)

    def test_bookmarks_of_foreign_and_non_member_projects(self):
        for form, text in id_spellings(self.project_b.pk):
            client = self.client_for(self.annotator)
            response = client.post("/projects/%s/bookmark/" % text)
            self.assertIn(response.status_code, (404,), form)
        response = self.client_for(self.outsider).post(
            "/projects/%s/bookmark/" % self.project_a.pk
        )
        self.assertEqual(response.status_code, 404)
        listed = self.client_for(self.outsider).get("/projects/user-projects/")
        self.assertEqual(listed.json().get("results", listed.json()), [])
