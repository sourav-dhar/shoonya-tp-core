"""The schema routes of ``ProjectViewSet`` (card P1-4b, design spec B.5, B.13, B.14): what the question builder calls.

``SchemaRoutesMixin`` is one of the view set's bases, so the routes have its scoping (``ScopedViewSetMixin``): a
project outside the caller's scope answers 404 before any of this runs. Every other organisation gets 404 for an
object of ours.

  route                              who
  ---------------------------------  ------------------------------------------------------------------------------
  GET  /projects/schema/presets/     who may build a form: organisation owner, Admin, workspace manager, superuser
  POST /projects/schema/preview/     the same; a named dataset must be in ``visible_datasets``; 30/min per user
  GET  /projects/<id>/schema/        ``can_view_project``; history, author and ``has_annotations`` only for
                                     ``can_edit_project``
  POST /projects/<id>/schema/        ``can_edit_project``, not archived; 10/min per user. A version that reads a
                                     record column the active one does not also needs access to every dataset of
                                     the project (404). Once there are annotations, only what
                                     ``annotation_schema/evolution.py`` allows (409 with the refused changes)
  POST /projects/<id>/schema/diff/   as publishing; 30/min per user. A dry run: nothing is stored
  GET  /projects/<id>/schema/stats/  ``can_edit_project``, archived or not; 30/min per user. Aggregates only
                                     (``schema_stats.py``), kept 5 minutes per project and form version
  GET  /projects/<id>/schema/disagreements/
                                     as the statistics; 30/min per user. Task numbers and question names only,
                                     ``?after=<task id>&page_size=<1 to 100>``, a bounded number of tasks a request

(``GET /data/instances/<id>/columns/`` is with the other dataset routes, ``dataset/views.py``.)

Owner JSON is only read by ``LimitedJSONParser``: at most 64 KB, at most 20 levels, no duplicate keys
(``annotation_schema/body.py``). It is a parser and not a call in the view because Django REST framework parses the
body itself while it checks CSRF for a session login, before the view runs. Of a publish body only ``schema`` and
``expected_version`` are read; version, author, form, hash and project are the server's.
"""

from django.core.cache import cache
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, NotFound
from rest_framework.parsers import BaseParser
from rest_framework.response import Response

from dataset.models import DatasetInstance, DocumentRecord
from shoonya_backend.scope import (
    MANAGER_ROLES,
    can_edit_project,
    parse_plain_id,
    require_dataset_access,
)
from shoonya_backend.throttling import (
    GlobalUserThrottle,
    SchemaDiffThrottle,
    SchemaDisagreementsThrottle,
    SchemaPreviewThrottle,
    SchemaPublishThrottle,
    SchemaStatsThrottle,
)

from . import schema_stats, schema_usage
from .annotation_schema import evolution, presets
from .annotation_schema.body import BodyError, load_limited_json
from .annotation_schema.errors import SchemaError
from .annotation_schema.generator import generate_label_config
from .annotation_schema.spec import parse_schema
from .annotation_schema.task_data import task_data_for
from .decorators import PERMISSION_ERROR, PROJECT_IS_ARCHIVED_ERROR
from .label_config_source import (
    PublishConflict,
    is_custom_project_type,
    publish_next_schema_version,
)
from .models import ProjectSchemaVersion

NO_SCHEMA_ERROR = {"message": "This project has no custom questions."}
DISAGREEMENT_PAGE = 20
MAX_DISAGREEMENT_PAGE = 100


class BodyRefused(APIException):
    def __init__(self, error):
        self.status_code = error.status
        super().__init__(detail={"message": error.message}, code=error.code)


class LimitedJSONParser(BaseParser):
    """``application/json`` under the limits of spec B.13; anything else is not accepted (415)."""

    media_type = "application/json"

    def parse(self, stream, media_type=None, parser_context=None):
        request = (parser_context or {}).get("request")
        length = None if request is None else request.META.get("CONTENT_LENGTH")
        try:
            return load_limited_json(stream, length)
        except BodyError as error:
            raise BodyRefused(error) from None


def _may_build_forms(user):
    return user.is_superuser or user.role in MANAGER_ROLES


def _refuse(message, code=status.HTTP_400_BAD_REQUEST, **extra):
    return Response(dict(message=message, **extra), status=code)


def _change(change):
    return {
        "kind": change.kind,
        "path": change.path,
        "allowed": change.allowed,
        "reason": change.reason,
        "warning": change.warning,
    }


def _is_version_number(value):
    # ``type`` and not ``isinstance``: true is an int in Python
    return type(value) is int and value >= 0


def _refuse_publisher(user, project):
    """The answer to somebody who may not publish a new version of this project's questions, or None."""
    if not can_edit_project(user, project):
        return Response(PERMISSION_ERROR, status=status.HTTP_403_FORBIDDEN)
    if project.is_archived:
        return Response(PROJECT_IS_ARCHIVED_ERROR, status=status.HTTP_403_FORBIDDEN)
    if not is_custom_project_type(project.project_type):
        return Response(NO_SCHEMA_ERROR, status=status.HTTP_400_BAD_REQUEST)
    return None


def _require_datasets(user, project):
    # a new column of the records appears in the tasks: the publisher must be allowed to read it (404)
    for dataset_id in project.dataset_id.values_list("pk", flat=True):
        require_dataset_access(user, dataset_id)


def _stale(current):
    return _refuse(
        "The questions were changed in the meantime. Load them again, then publish.",
        status.HTTP_409_CONFLICT,
        current_version=current,
    )


def _problems(error):
    return _refuse(
        "The questions are not valid.",
        problems=[
            {"path": p.path, "code": p.code, "message": p.message}
            for p in error.problems
        ],
        more=error.more,
    )


class SchemaRoutesMixin:
    """See the module docstring. The actions with ``detail=False`` name no object in their URL, so anything they
    are given in the body is checked here."""

    @action(
        detail=False,
        methods=["get"],
        url_path="schema/presets",
        url_name="schema-presets",
    )
    def schema_presets(self, request):
        """The ready-made schemas (spec B.12)."""
        if not _may_build_forms(request.user):
            return Response(PERMISSION_ERROR, status=status.HTTP_403_FORBIDDEN)
        rows = []
        for preset_id in presets.preset_ids():
            schema = presets.preset_schema(preset_id)
            rows.append(
                {
                    "id": preset_id,
                    "title": schema.title,
                    "description": schema.instructions,
                    "schema": presets.preset_json(preset_id),
                }
            )
        return Response(rows)

    @action(
        detail=False,
        methods=["post"],
        url_path="schema/preview",
        url_name="schema-preview",
        parser_classes=[LimitedJSONParser],
        throttle_classes=[GlobalUserThrottle, SchemaPreviewThrottle],
    )
    def schema_preview(self, request):
        """The form and the task data a draft schema would give. Nothing is stored.

        Body: ``schema`` and, to show data, either ``dataset_instance_id`` (with ``record_id``, else its first
        record) or ``sample_fields`` (an object of column to value)."""
        if not _may_build_forms(request.user):
            return Response(PERMISSION_ERROR, status=status.HTTP_403_FORBIDDEN)
        data = request.data
        dataset_id = data.get("dataset_instance_id")
        record_id = data.get("record_id")
        sample = data.get("sample_fields")
        if sample is not None and not isinstance(sample, dict):
            return _refuse("sample_fields must be an object.")
        if record_id is not None and dataset_id is None:
            return _refuse("record_id needs dataset_instance_id.")
        if sample is not None and dataset_id is not None:
            return _refuse("Send dataset_instance_id or sample_fields, not both.")
        record = None
        if dataset_id is not None:
            # 404 for a dataset the caller may not use, before anything about it is said
            dataset_id = require_dataset_access(request.user, dataset_id)
            if not DatasetInstance.objects.filter(
                pk=dataset_id, dataset_type="DocumentRecord"
            ).exists():
                return _refuse("Choose a dataset of the DocumentRecord type.")
            records = DocumentRecord.objects.filter(
                instance_id=dataset_id, withdrawn_at__isnull=True
            )
            if record_id is None:
                record = records.order_by("pk").first()
            else:
                pk = parse_plain_id(record_id)
                record = None if pk is None else records.filter(pk=pk).first()
                if record is None:
                    raise NotFound("Not found.")
        try:
            schema = parse_schema(data.get("schema"))
            label_config = generate_label_config(schema)
        except SchemaError as error:
            return _problems(error)
        if record is None:
            fields, language, shown_id = sample or {}, "", None
        else:
            fields, language, shown_id = record.fields_json, record.language, record.pk
        try:
            task_data = task_data_for(schema, fields, language, shown_id)
        except TypeError:
            return _refuse("This record cannot be read.")
        return Response(
            {"label_config": label_config, "task_data": task_data, "problems": []}
        )

    @action(
        detail=True,
        methods=["get", "post"],
        url_path="schema",
        url_name="schema",
        parser_classes=[LimitedJSONParser],
        throttle_classes=[GlobalUserThrottle, SchemaPublishThrottle],
    )
    def project_schema(self, request, pk=None):
        """Read the questions of a custom project, or publish a new version of them."""
        project = self.get_object()  # scoped: 404 outside the caller's projects
        if request.method == "POST":
            return self._publish_schema(request, project)
        return self._read_schema(request, project)

    def _read_schema(self, request, project):
        versions = ProjectSchemaVersion.objects.filter(project=project)
        active = versions.select_related("created_by").order_by("-version").first()
        if not is_custom_project_type(project.project_type) or active is None:
            return Response(NO_SCHEMA_ERROR, status=status.HTTP_404_NOT_FOUND)
        answer = {"active": {"version": active.version, "schema": active.schema_json}}
        # everybody else (annotators, reviewers, super checkers) gets the questions and nothing about the owners
        if can_edit_project(request.user, project):
            author = active.created_by
            answer["active"]["created_at"] = active.created_at
            answer["active"]["created_by"] = (
                None
                if author is None
                else {"id": author.pk, "username": author.username}
            )
            answer["versions"] = [
                {
                    "version": row["version"],
                    "created_at": row["created_at"],
                    "change_count": len(row["changes_json"] or []),
                }
                for row in versions.order_by("version").values(
                    "version", "created_at", "changes_json"
                )
            ]
            answer["has_annotations"] = schema_usage.has_annotations(project)
        return Response(answer)

    def _publish_schema(self, request, project):
        refusal = _refuse_publisher(request.user, project)
        if refusal is not None:
            return refusal
        data = request.data
        expected = data.get("expected_version")
        if not _is_version_number(expected):
            return _refuse(
                "expected_version must be the number of the version you are changing."
            )

        try:
            version = publish_next_schema_version(
                project,
                data.get("schema"),
                request.user,
                expected,
                lambda: _require_datasets(request.user, project),
            )
        except SchemaError as error:
            return _problems(error)
        except evolution.EvolutionRefused as refused:
            return _refuse(
                "Some of these changes cannot be made now that there are annotations.",
                status.HTTP_409_CONFLICT,
                current_version=expected,
                changes=[_change(change) for change in refused.changes],
            )
        except PublishConflict as conflict:
            return _refuse(
                conflict.message,
                status.HTTP_409_CONFLICT,
                current_version=conflict.current_version,
            )
        return Response({"version": version.version}, status=status.HTTP_201_CREATED)

    @action(
        detail=True,
        methods=["post"],
        url_path="schema/diff",
        url_name="schema-diff",
        parser_classes=[LimitedJSONParser],
        throttle_classes=[GlobalUserThrottle, SchemaDiffThrottle],
    )
    def schema_diff(self, request, pk=None):
        """What publishing ``schema`` would change, whether it may, and how many annotations each question and
        option is in. Nothing is stored. ``expected_version`` is optional and checked as by publishing.
        """
        project = self.get_object()  # scoped: 404 outside the caller's projects
        refusal = _refuse_publisher(request.user, project)
        if refusal is not None:
            return refusal
        data = request.data
        expected = data.get("expected_version")
        if expected is not None and not _is_version_number(expected):
            return _refuse("expected_version must be the number of a version.")
        previous = ProjectSchemaVersion.latest_for(project)
        if previous is None:
            return Response(NO_SCHEMA_ERROR, status=status.HTTP_404_NOT_FOUND)
        if expected is not None and expected != previous.version:
            return _stale(previous.version)
        try:
            parsed = parse_schema(data.get("schema"))
            generate_label_config(parsed)
            before = previous.parsed()
            if {f.source for f in parsed.fields} - {f.source for f in before.fields}:
                _require_datasets(request.user, project)
            annotated = schema_usage.has_annotations(project)
            used = schema_usage.labels_in_use(project, before) if annotated else set()
            changes = evolution.diff(before, parsed, annotated, used)
            allowed = all(change.allowed for change in changes)
            if allowed:
                generate_label_config(evolution.apply(before, parsed, annotated, used))
        except SchemaError as error:
            return _problems(error)
        usage, answers, complete = schema_usage.usage_counts(project, before)
        return Response(
            {
                "current_version": previous.version,
                "has_annotations": annotated,
                "allowed": allowed,
                "changes": [_change(change) for change in changes],
                "usage": usage,
                "answers": answers,
                "usage_complete": complete,
            }
        )

    def _answers_of(self, request):
        """``(project, latest form version, None)`` for somebody who may read what annotators answered in a custom
        project (whoever may edit it), else ``(None, None, the refusal)``."""
        project = self.get_object()  # scoped: 404 outside the caller's projects
        if not can_edit_project(request.user, project):
            return (
                None,
                None,
                Response(PERMISSION_ERROR, status=status.HTTP_403_FORBIDDEN),
            )
        version = None
        if is_custom_project_type(project.project_type):
            version = ProjectSchemaVersion.latest_for(project)
        if version is None:
            return (
                None,
                None,
                Response(NO_SCHEMA_ERROR, status=status.HTTP_404_NOT_FOUND),
            )
        return project, version, None

    @action(
        detail=True,
        methods=["get"],
        url_path="schema/stats",
        url_name="schema-stats",
        throttle_classes=[GlobalUserThrottle, SchemaStatsThrottle],
    )
    def schema_answer_stats(self, request, pk=None):
        """Answer counts, agreement, reviewer changes and median time of a custom project (spec B.9)."""
        project, version, refusal = self._answers_of(request)
        if refusal is not None:
            return refusal
        key = "schema-stats:%d:%d" % (project.pk, version.version)
        answer = cache.get(key)
        if answer is None:
            answer = schema_stats.project_stats(project, version)
            cache.set(key, answer, schema_stats.CACHE_SECONDS)
        return Response(answer)

    @action(
        detail=True,
        methods=["get"],
        url_path="schema/disagreements",
        url_name="schema-disagreements",
        throttle_classes=[GlobalUserThrottle, SchemaDisagreementsThrottle],
    )
    def schema_disagreeing_tasks(self, request, pk=None):
        """The tasks whose annotators answered differently, a page at a time (card P8-4)."""
        project, version, refusal = self._answers_of(request)
        if refusal is not None:
            return refusal
        after = parse_plain_id(request.query_params.get("after", 0))
        size = parse_plain_id(request.query_params.get("page_size", DISAGREEMENT_PAGE))
        if after is None or size is None or not 1 <= size <= MAX_DISAGREEMENT_PAGE:
            return _refuse(
                "after must be a task number, and page_size a number from 1 to %d."
                % MAX_DISAGREEMENT_PAGE
            )
        return Response(schema_stats.disagreements(project, version, after, size))
