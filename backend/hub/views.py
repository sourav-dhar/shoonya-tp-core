"""The import routes (card P4-1a; owner decision D6: only the organisation's owner and Admins import).

  route                                     who
  ----------------------------------------  ---------------------------------------------------------------------------
  POST /hub/imports/                        organisation owner and Admin of the dataset's organisation, superuser.
  GET  /hub/imports/?dataset_instance_id=   Everybody else of an organisation: 403 (before any id is looked at).
  GET  /hub/imports/<id>/                   An owner or Admin of another organisation: 404. Not logged in: 401
  POST /hub/imports/<id>/cancel/

``POST /hub/imports/`` takes ``{dataset_instance_id, kind, repo_id, revision?}`` (``kind`` inspect), plus
``config`` and ``split`` (preview), plus ``mapping`` and ``options`` (import); see ``hub.payload``. A preview or an
import needs a finished inspect of the same repository (and revision) for the same dataset: it gives the commit the
job is pinned to, the licence and the configs and splits that exist.

201 the job; 400 the body; 404 the dataset or job; 409 another import is running, or the job is already finished;
413 body over 64 KB;
A private repository is the superuser's alone: anyone else's check of one fails, and their preview or import of it is
refused (400), whoever checked it.
(400 also: near-de-duplication for a dataset of more than ``limits.NEAR_DEDUP_MAX_ROWS`` records); 415 not JSON; 429 the daily limit of rows or of imports (``retry_at``, ``Retry-After``), too many checks and previews of
the organisation, or too many requests;
503 the job could not be handed to hub-io, or the job could not be cancelled (also when hub-io is switched off).
"""

import logging
import math

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from redis import RedisError
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response

from dataset.models import DatasetInstance, DocumentRecord
from projects.schema_views import LimitedJSONParser
from shoonya_backend.scope import (
    ScopedViewSetMixin,
    is_org_wide,
    require_dataset_access,
    visible_datasets,
)
from shoonya_backend.throttling import GlobalUserThrottle, HubJobThrottle

from . import findings, lifecycle, limits, messages, payload
from .models import HubImportJob
from .worker import HubOff

logger = logging.getLogger(__name__)

NOT_CHECKED = (
    "Check the repository first (kind inspect), for this dataset and revision."
)
NOT_FOUND_THERE = "The checked repository has no such config and split."
PRIVATE_REPOSITORY = "This dataset is private: only the server's administrator can preview or import it."
NO_SUCH_FILES = (
    "The checked repository has no such files. Files are listed only when the dataset viewer cannot show the dataset."
)
TOO_MANY_IMPORTS = (
    "Your organisation has asked for %d imports in the last 24 hours, the most there can be."
)
ALREADY_RUNNING = "Another import of your organisation is still running."
FINISHED = "This job has already finished."
NOT_HANDED_OVER = "The job could not be started. Try again later."
NOT_CANCELLED = "The job could not be cancelled. Try again later."
TOO_MANY_FOR_NEAR = (
    "This dataset has too many records for near-duplicate removal (at most %d). Switch it off to import."
)


class IsImporter(BasePermission):
    message = {
        "message": "Only an organisation owner or Admin can import from Hugging Face."
    }

    def has_permission(self, request, view):
        return is_org_wide(request.user)


def _refuse(message, code=status.HTTP_400_BAD_REQUEST, **extra):
    return Response(dict(message=message, **extra), status=code)


def _retry_later(message, retry_at, now, **extra):
    """A 429 that says when to ask again; ``retry_at`` None when it never helps."""
    response = _refuse(
        message,
        status.HTTP_429_TOO_MANY_REQUESTS,
        retry_at=None
        if retry_at is None
        else retry_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        **extra
    )
    if retry_at is not None:
        response["Retry-After"] = str(math.ceil((retry_at - now).total_seconds()))
    return response


def _is_private(job):
    """Whether the job read a private repository: its own check says so, or the check it was built on did."""
    return bool((job.inspect_json or {}).get("private") or (job.options_json or {}).get("private"))


def job_data(job, user, results=True):
    """A job as ``user`` sees it. Never the job key; ``results`` adds what hub-io found (the long parts), which of a
    private repository only a superuser is shown."""
    data = {
        "id": job.pk,
        "kind": job.kind,
        "state": job.state,
        "dataset_instance_id": job.dataset_instance_id,
        "repo_id": job.repo_id,
        "revision": job.revision_requested,
        "revision_sha": job.revision_sha,
        "config": job.config,
        "split": job.split,
        "mapping": job.mapping_json,
        "options": job.options_json,
        "progress": job.progress_json,
        "source_license": job.source_license,
        "gated": job.gated,
        "error_message": job.error_message,
        "created_by": job.created_by_id,
        "created_at": job.created_at,
        "finished_at": job.finished_at,
    }
    if results:
        shown = user.is_superuser or not _is_private(job)
        data["inspect"] = job.inspect_json if shown else None
        data["preview"] = job.preview_json if shown else None
    return data


def _checked_repository(dataset, cleaned):
    """The latest finished inspect job that this preview or import may build on, or None."""
    checks = HubImportJob.objects.filter(
        dataset_instance=dataset,
        organization_id=dataset.organisation_id_id,
        kind=HubImportJob.INSPECT,
        state=HubImportJob.DONE,
        repo_id=cleaned["repo_id"],
    )
    revision = cleaned["revision"]
    if revision:
        checks = checks.filter(
            Q(revision_requested=revision) | Q(revision_sha=revision)
        )
    else:
        checks = checks.filter(revision_requested="")
    return checks.exclude(revision_sha="").order_by("-created_at", "-pk").first()


def _turned_private(job, check):
    """Whether a later check of the organisation found the repository private (and so kept nothing)."""
    return HubImportJob.objects.filter(
        organization_id=job.organization_id,
        kind=HubImportJob.INSPECT,
        repo_id__iexact=job.repo_id,
        created_at__gt=check.created_at,
        progress_json__private=True,
    ).exists()


def _has_files(check, files):
    listed = {entry.get("path") for entry in (check.inspect_json or {}).get("files", [])}
    return set(files) <= listed


def _has_split(check, config, split):
    return any(
        entry.get("config") == config and entry.get("split") == split
        for entry in (check.inspect_json or {}).get("splits", [])
    )


class HubImportJobViewSet(ScopedViewSetMixin, viewsets.GenericViewSet):
    permission_classes = [IsAuthenticated, IsImporter]
    parser_classes = [LimitedJSONParser]

    #: OPTIONS answers 405: DRF's description of a route asks for a serializer, which these routes do not have (500).
    #: A browser's preflight is answered by the CORS middleware before this.
    metadata_class = None

    def scoped_objects(self):
        user = self.request.user
        if user.is_superuser:
            return HubImportJob.objects.all()
        # a job outlives its dataset: then its organisation alone decides
        return HubImportJob.objects.filter(
            Q(dataset_instance__in=visible_datasets(user))
            | Q(dataset_instance__isnull=True),
            organization_id=user.organization_id,
        )

    def get_throttles(self):
        if self.action == "create":
            return [GlobalUserThrottle(), HubJobThrottle()]
        return super().get_throttles()

    def create(self, request):
        # 404 for a dataset the caller may not use, before anything about it is said
        dataset_id = require_dataset_access(
            request.user, request.data.get("dataset_instance_id")
        )
        dataset = DatasetInstance.objects.get(pk=dataset_id)
        if dataset.dataset_type != "DocumentRecord":
            return _refuse("Choose a dataset of the DocumentRecord type.")
        try:
            cleaned = payload.clean(request.data)
        except payload.Refused as error:
            return _refuse(str(error))

        job = HubImportJob(
            organization_id=dataset.organisation_id_id,
            dataset_instance=dataset,
            created_by=request.user,
            kind=cleaned["kind"],
            repo_id=cleaned["repo_id"],
            revision_requested=cleaned["revision"],
            config=cleaned["config"],
            split=cleaned["split"],
            mapping_json=cleaned["mapping"],
            options_json=cleaned["options"],
        )
        if job.kind != HubImportJob.INSPECT:
            check = _checked_repository(dataset, cleaned)
            superuser = request.user.is_superuser
            private = bool(check and (check.inspect_json or {}).get("private"))
            # a superuser's check does not open a private repository to the others of the organisation
            if not superuser and (private or (check and _turned_private(job, check))):
                return _refuse(PRIVATE_REPOSITORY)
            if check is None:
                return _refuse(NOT_CHECKED)
            files = job.options_json.get("files")
            if files:
                if not _has_files(check, files):
                    return _refuse(NO_SUCH_FILES)
            elif not _has_split(check, job.config, job.split):
                return _refuse(NOT_FOUND_THERE)
            job.revision_sha = check.revision_sha
            job.source_license = check.source_license
            job.gated = check.gated
            job.source_public = (
                not check.gated
                and (check.inspect_json or {}).get("private") is False
                and not findings.since(job.organization_id, job.repo_id, check.created_at).exists()
            )
            if private:
                job.options_json = dict(job.options_json, private=True)
        if job.kind == HubImportJob.IMPORT:
            if job.options_json["dedupe"]["near"]:
                records = DocumentRecord.objects.filter(instance_id=dataset).count()
                if records > limits.NEAR_DEDUP_MAX_ROWS:
                    return _refuse(TOO_MANY_FOR_NEAR % limits.NEAR_DEDUP_MAX_ROWS)
            refusal = self._over_limit(job)
            if refusal is not None:
                return refusal
        try:
            with transaction.atomic():
                now = timezone.now()
                if job.kind != HubImportJob.IMPORT:
                    refusal = limits.over_check_limit(job.organization_id, now)
                    if refusal is not None:
                        return _refuse(refusal, status.HTTP_429_TOO_MANY_REQUESTS)
                else:
                    retry_at = limits.over_import_count(job.organization_id, now)
                    if retry_at is not None:
                        return _retry_later(
                            TOO_MANY_IMPORTS % limits.DAILY_IMPORTS, retry_at, now
                        )
                job.save()
        except IntegrityError as error:
            if "hub_one_active_import" not in str(error):
                raise
            return _refuse(ALREADY_RUNNING, status.HTTP_409_CONFLICT)

        # the row is committed before the message leaves, so hub-io's answer always finds it
        try:
            messages.send(job)
        except Exception as error:
            # not the text of the error: it can name the broker's address
            logger.error("hub job %s not sent: %s", job.pk, type(error).__name__)
            HubImportJob.objects.filter(pk=job.pk).update(
                state=HubImportJob.FAILED,
                error_message=NOT_HANDED_OVER,
                finished_at=timezone.now(),
            )
            return _refuse(NOT_HANDED_OVER, status.HTTP_503_SERVICE_UNAVAILABLE)
        return Response(job_data(job, request.user), status=status.HTTP_201_CREATED)

    def _over_limit(self, job):
        """The answer that refuses this import, or None."""
        if limits.has_active_import(job.organization_id):
            return _refuse(ALREADY_RUNNING, status.HTTP_409_CONFLICT)
        now = timezone.now()
        over = limits.over_daily_limit(
            job.organization_id, job.options_json["row_cap"], now
        )
        if over is None:
            return None
        rows_left, retry_at = over
        return _retry_later(
            "The daily limit of imported rows of your organisation is reached (%d rows left)."
            % rows_left,
            retry_at,
            now,
            rows_left=rows_left,
        )

    def list(self, request):
        """The jobs of one dataset, newest first."""
        dataset_id = require_dataset_access(
            request.user, request.query_params.get("dataset_instance_id")
        )
        jobs = (
            self.get_queryset()
            .filter(dataset_instance_id=dataset_id)
            .defer("inspect_json", "preview_json")
            .order_by("-created_at", "-pk")
        )
        page = self.paginate_queryset(jobs)
        return self.get_paginated_response(
            [job_data(job, request.user, results=False) for job in page]
        )

    def retrieve(self, request, pk=None):
        return Response(job_data(self.get_object(), request.user))

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        job = self.get_object()
        stoppable = HubImportJob.CANCELLABLE_STATES + (HubImportJob.CANCEL_REQUESTED,)
        if job.state not in stoppable:
            return _refuse(FINISHED, status.HTTP_409_CONFLICT)
        # the flag first: a job marked as cancelling that hub-io never hears about would block the next import
        try:
            messages.set_cancel_flag(job)
        except (RedisError, HubOff) as error:
            logger.error("hub job %s not cancelled: %s", job.pk, type(error).__name__)
            return _refuse(NOT_CANCELLED, status.HTTP_503_SERVICE_UNAVAILABLE)
        HubImportJob.objects.filter(
            pk=job.pk, state__in=HubImportJob.CANCELLABLE_STATES
        ).update(state=HubImportJob.CANCEL_REQUESTED)
        job.refresh_from_db()
        if job.state not in (HubImportJob.CANCEL_REQUESTED, HubImportJob.CANCELLED):
            return _refuse(FINISHED, status.HTTP_409_CONFLICT)
        return Response(job_data(job, request.user))
