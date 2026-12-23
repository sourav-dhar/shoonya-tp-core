"""The routes of an export and of the exclusion list (card P5-1b; owner decisions D3, D4, D5).

  route                                     who
  ----------------------------------------  ---------------------------------------------------------------------------
  POST /hub/exports/                        organisation owner of the project's organisation, superuser: the
  GET  /hub/exports/<id>/private_copy/      confirmation of consent and the names are the owner's. Others: 403
  GET  /hub/exports/?project_id=            organisation owner and Admin, superuser. Others: 403 (before any id is
  GET  /hub/exports/<id>/                   looked at)
  GET  /hub/exports/options/?project_id=
  POST /hub/exports/<id>/push/              the same
  POST /hub/exports/<id>/publish/           organisation owner of the job's organisation, superuser. Others: 403
  GET, POST /hub/exclusions/                the same
  DELETE /hub/exclusions/<id>/

An owner or Admin of another organisation gets 404; not logged in: 401.

``POST /hub/exports/`` takes ``{project_id, repo_name, consent: {confirmed: true, statement_version}, namespace?,
options?}``; ``options`` are ``annotator_codes``, ``remove_contacts``, ``leave_out_guidance``, ``community_texts``
(booleans), ``leave_out_fields``, ``credit_names`` (lists) and ``license`` (``hub.export_payload``). It saves a
queued job and wakes ``celery-hub``, which builds the files (``hub.export_jobs``). Nothing goes to Hugging Face here.

``POST .../push/`` takes ``{}`` and asks for a built export to go into its private repository (``hub.export_push``):
202 the job. ``POST .../publish/`` takes ``{confirm_repo_id, visibility: gated|public, license, attestation:
{text_version, text}}`` and asks for a pushed version to be made gated or public (``hub.export_publish``): 202 the job,
200 when the same publication is waiting already. ``GET /hub/exports/<id>/`` says under ``publish`` what to confirm and
what stands in the way; with ``?acknowledge_scrub=1``, the owner's or a superuser's, it records that they saw the
report, which publishing asks for. 400 a refused push or publication says why.

201 the job; 400 the body; 404 the project or job; 409 another export of the organisation is unfinished; 413, 415 as
for every JSON body; 429 too many requests; 503 exports are not set up on this server or the worker could not be told.
"""

import logging
import secrets

from django.conf import settings
from django.db import IntegrityError, transaction
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response

from projects.label_config_source import is_custom_project_type
from projects.models import Project
from projects.schema_views import LimitedJSONParser
from shoonya_backend.scope import (
    ScopedViewSetMixin,
    is_org_wide,
    parse_plain_id,
    visible_projects,
)
from shoonya_backend.throttling import GlobalUserThrottle, HubJobThrottle
from tasks.models import Annotation
from users.models import User

from . import broker, export_bundle, export_jobs, export_payload, export_publish, export_push
from .models import (
    ConsentAttestation,
    ContributionExclusion,
    HubExportJob,
    HubExportPrivateCopy,
    HubExportTarget,
)

logger = logging.getLogger(__name__)

NOT_SET_UP = "Export to Hugging Face is not set up on this server."
NO_SUCH_NAMESPACE = "This server does not export into that namespace."
NAME_TAKEN = "This repository name is taken. Choose another."
OTHER_PROJECT = "Another project has published into this repository. Choose another name."
ALREADY_RUNNING = "Another export of your organisation is not finished yet."
NAMED_BY_SUPERUSER = "Only the server's administrator names an organisation or a project."
WHICH_ORGANIZATION = "This person has been in more than one organisation: name organization_id or project_id."


class IsExportOwner(BasePermission):
    message = {"message": "Only the owner of the organisation can do this."}

    def has_permission(self, request, view):
        user = request.user
        return user.is_superuser or (user.role == User.ORGANIZATION_OWNER and user.organization_id is not None)


class IsExportReader(BasePermission):
    message = {"message": "Only an organisation owner or Admin can see the exports to Hugging Face."}

    def has_permission(self, request, view):
        return is_org_wide(request.user)


class _Refusal(Exception):
    def __init__(self, message, code=status.HTTP_400_BAD_REQUEST):
        super().__init__(message)
        self.code = code


def _refuse(message, code=status.HTTP_400_BAD_REQUEST):
    return Response({"message": message}, status=code)


def _project(user, value):
    """The project of this id that the caller may see, or None."""
    project_id = parse_plain_id(value)
    if project_id is None:
        return None
    return visible_projects(user).filter(pk=project_id).first()


def _not_found():
    return _refuse("Not found.", status.HTTP_404_NOT_FOUND)


def _person(user):
    if user is None:
        return None
    return {
        "id": user.pk,
        "name": ("%s %s" % (user.first_name, user.last_name)).strip() or user.username,
        "username": user.username,
        "email": user.email,
    }


def publication_data(publication):
    who = _person(publication.requested_by)
    return {
        "id": publication.pk,
        "visibility": publication.visibility,
        "license": publication.license,
        "state": publication.state,
        "statement_version": publication.statement_version,
        "requested_by_id": publication.requested_by_user_id,
        "requested_by": None if who is None else who["name"],
        "requested_at": publication.requested_at,
        "finished_at": publication.finished_at,
        "error_message": publication.error_message,
        "may_be_public": publication.may_be_public,
    }


def job_data(job, user, detail=True, visibilities=None):
    """A job as ``user`` sees it. Never the job key, the secret of the repository, internal record ids or the digests
    of its rows. ``visibilities`` remembers, over a list, what each repository is."""
    attestation = getattr(job, "attestation", None)
    consent = None
    if attestation is not None:
        who = _person(attestation.attested_by)
        consent = {
            "statement_version": attestation.text_version,
            "statement": attestation.text,
            "confirmed_by_id": attestation.attested_by_user_id,
            "confirmed_by": None if who is None else who["name"],
            "confirmed_at": attestation.attested_at,
        }
    data = {
        "id": job.pk,
        "state": job.state,
        "project_id": job.project_id,
        "repo_id": job.target.repo_id,
        "options": job.options_json,
        "consent": consent,
        "created_by": job.created_by_id,
        "created_at": job.created_at,
        "finished_at": job.finished_at,
        "error_message": job.error_message,
        "files_until": export_jobs.files_until(job),
        "tag": export_push.TAG % job.version if job.state == HubExportJob.PUSHED and job.version else None,
        "commit_sha": job.commit_sha or None,
        "pushed_at": job.pushed_at,
        "version": job.version,
    }
    visibilities = {} if visibilities is None else visibilities
    if job.target_id not in visibilities:
        visibilities[job.target_id] = export_publish.repository_visibility(job.target_id)
    publications = sorted(job.publications.all(), key=lambda each: each.pk, reverse=True)
    data.update(
        repository_visibility=visibilities[job.target_id],
        publications=[publication_data(each) for each in publications],
    )
    if not detail:
        return data
    changes = export_jobs.changes_since_published(job)
    stale = export_jobs.stale(job)
    report = job.report_json
    if report is not None:
        report = dict(report, warnings=report.get("warnings", []) + export_jobs.change_warnings(changes) + stale)
    data.update(
        report=report,
        manifest=job.manifest_json,
        changes_since_published=changes,
        stale=stale,
        has_private_copy=HubExportPrivateCopy.objects.filter(export_job_id=job.pk).exists(),
        scrub_acknowledged=job.scrub_acknowledged_by_id == user.pk,
        publish=export_publish.publish_block(job),
    )
    return data


def _target(project, repo_id, user):
    """The repository of this name for the project; raises ``_Refusal``. Call it in a transaction."""
    key = repo_id.lower()
    target = HubExportTarget.objects.select_for_update().filter(repo_key=key).first()
    if target is None:
        return HubExportTarget.objects.create(
            organization_id=project.organization_id_id,
            project=project,
            repo_id=repo_id,
            repo_key=key,
            pseudonym_secret=secrets.token_bytes(32),
            created_by=user,
        )
    if target.organization_id != project.organization_id_id:
        raise _Refusal(NAME_TAKEN)
    if target.project_id != project.pk:
        if target.jobs.filter(HubExportJob.on_hub()).exists():
            raise _Refusal(OTHER_PROJECT)
        # nothing of another project is in it: a build that failed or was never pushed holds no name
        target.project = project
        target.save(update_fields=["project"])
    return target


class _ExportRoutes(ScopedViewSetMixin, viewsets.GenericViewSet):
    parser_classes = [LimitedJSONParser]
    #: OPTIONS answers 405, as for the import routes
    metadata_class = None

    def _own(self, model):
        user = self.request.user
        if user.is_superuser:
            return model.objects.all()
        return model.objects.filter(organization_id=user.organization_id)


class HubExportViewSet(_ExportRoutes):
    def get_permissions(self):
        of_the_owner = self.action in ("create", "private_copy", "publish")
        return [IsAuthenticated(), IsExportOwner() if of_the_owner else IsExportReader()]

    def get_throttles(self):
        # each of these makes hub-io, now or later, call Hugging Face
        if self.action in ("create", "push", "publish"):
            return [GlobalUserThrottle(), HubJobThrottle()]
        return super().get_throttles()

    def scoped_objects(self):
        return (
            self._own(HubExportJob)
            .select_related("target", "attestation", "attestation__attested_by")
            .prefetch_related("publications__requested_by")
        )

    def create(self, request):
        body = request.data if isinstance(request.data, dict) else {}
        # 404 for a project the caller may not see, before anything about it is said
        project = _project(request.user, body.get("project_id"))
        if project is None:
            return _not_found()
        try:
            cleaned = export_payload.export_request(body)
            options = cleaned["options"]
            export_bundle.check_request(
                project, request.user, options["leave_out_fields"], options["credit_names"]
            )
        except (export_payload.Refused, export_bundle.ExportRefused) as error:
            return _refuse(str(error))
        namespaces = settings.HUB_EXPORT_NAMESPACES
        if not namespaces:
            return _refuse(NOT_SET_UP, status.HTTP_503_SERVICE_UNAVAILABLE)
        namespace = cleaned["namespace"] or namespaces[0]
        if namespace not in namespaces:
            return _refuse(NO_SUCH_NAMESPACE)
        try:
            with transaction.atomic():
                job = HubExportJob.objects.create(
                    organization_id=project.organization_id_id,
                    target=_target(project, "%s/%s" % (namespace, cleaned["repo_name"]), request.user),
                    project=project,
                    created_by=request.user,
                    options_json=options,
                )
                ConsentAttestation.objects.create(
                    export_job=job,
                    text_version=export_bundle.CONSENT_VERSION,
                    text=export_bundle.CONSENT_STATEMENT,
                    attested_by=request.user,
                    attested_by_user_id=request.user.pk,
                )
        except _Refusal as refusal:
            return _refuse(str(refusal), refusal.code)
        except IntegrityError as error:
            if "hub_one_active_export" in str(error):
                return _refuse(ALREADY_RUNNING, status.HTTP_409_CONFLICT)
            if "repo_key" in str(error):
                return _refuse(NAME_TAKEN, status.HTTP_409_CONFLICT)
            raise
        # the job is committed before the message leaves, so the worker finds it
        try:
            broker.send_to_worker(export_jobs.WAKE)
        except Exception as error:
            # not the text of the error: it can name the broker's address
            logger.error("hub export %s not started: %s", job.pk, type(error).__name__)
            export_jobs.fail(job, export_jobs.NOT_STARTED)
            return _refuse(export_jobs.NOT_STARTED, status.HTTP_503_SERVICE_UNAVAILABLE)
        return Response(job_data(job, request.user), status=status.HTTP_201_CREATED)

    def list(self, request):
        """The exports of one project, newest first."""
        project = _project(request.user, request.query_params.get("project_id"))
        if project is None:
            return _not_found()
        jobs = (
            self.get_queryset()
            .filter(project=project)
            .defer("report_json", "manifest_json", "record_ids", "row_digests")
            .order_by("-created_at", "-pk")
        )
        page = self.paginate_queryset(jobs)
        visibilities = {}
        return self.get_paginated_response(
            [job_data(job, request.user, detail=False, visibilities=visibilities) for job in page]
        )

    def retrieve(self, request, pk=None):
        job = self.get_object()
        if (
            request.query_params.get("acknowledge_scrub") == "1"
            and job.report_json is not None
            and export_publish.is_publisher(request.user, job)
        ):
            job.scrub_acknowledged_by, job.scrub_acknowledged_at = request.user, timezone.now()
            job.save(update_fields=["scrub_acknowledged_by", "scrub_acknowledged_at"])
        return Response(job_data(job, request.user))

    @action(detail=True, methods=["post"])
    def push(self, request, pk=None):
        """Ask for this built export to be pushed into its private repository."""
        job = self.get_object()
        if not isinstance(request.data, dict) or request.data:
            return _refuse("The request takes no values: send {}.")
        try:
            export_push.request_push(job.pk, request.user)
        except export_push.PushRefused as error:
            return _refuse(str(error), error.status)
        return Response(job_data(self.get_object(), request.user), status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=["post"])
    def publish(self, request, pk=None):
        """Ask for this pushed version to be made gated or public."""
        job = self.get_object()
        try:
            _, made = export_publish.request_publish(job.pk, request.user, request.data)
        except export_publish.PublishRefused as error:
            return _refuse(str(error), error.status)
        code = status.HTTP_202_ACCEPTED if made else status.HTTP_200_OK
        return Response(job_data(self.get_object(), request.user), status=code)

    @action(detail=False, methods=["get"], url_path="options", url_name="options")
    def before_a_build(self, request):
        """What the dialog needs before an export is asked for."""
        project = _project(request.user, request.query_params.get("project_id"))
        if project is None:
            return _not_found()
        if not is_custom_project_type(project.project_type):
            return _refuse(export_bundle.ONLY_CUSTOM)
        community = request.query_params.get("community_texts") == "true"
        try:
            data = export_bundle.preview(project, community)
        except export_bundle.ExportRefused as error:
            return _refuse(str(error))
        repositories = (
            self._own(HubExportTarget).filter(project=project).order_by("-created_at", "-pk")
        )
        data.update(
            project_id=project.pk,
            namespaces=list(settings.HUB_EXPORT_NAMESPACES),
            repositories=[target.repo_id for target in repositories],
            consent={
                "statement_version": export_bundle.CONSENT_VERSION,
                "statement": export_bundle.CONSENT_STATEMENT,
            },
        )
        return Response(data)

    @action(detail=True, methods=["get"])
    def private_copy(self, request, pk=None):
        """Who wrote what, with names: the owner's copy, as it was made with the build."""
        job = self.get_object()
        copy = HubExportPrivateCopy.objects.filter(export_job=job).first()
        if copy is None:
            return _not_found()
        logger.info("hub export %s: private copy downloaded by user %s", job.pk, request.user.pk)
        response = HttpResponse(bytes(copy.data), content_type="application/gzip")
        response["Content-Disposition"] = 'attachment; filename="export-%d-private.jsonl.gz"' % job.pk
        response["Cache-Control"] = "no-store"
        return response


def exclusion_data(entry):
    return {
        "id": entry.pk,
        "organization_id": entry.organization_id,
        "user": _person(entry.user),
        "reason": entry.reason,
        "created_by": entry.created_by_id,
        "created_at": entry.created_at,
    }


class ContributionExclusionViewSet(_ExportRoutes):
    """The people whose work never leaves in an export of the organisation (owner decision D3)."""

    permission_classes = [IsAuthenticated, IsExportReader]

    def scoped_objects(self):
        return self._own(ContributionExclusion).select_related("user")

    def list(self, request):
        page = self.paginate_queryset(self.get_queryset().order_by("-created_at", "-pk"))
        return self.get_paginated_response([exclusion_data(entry) for entry in page])

    def create(self, request):
        body = request.data if isinstance(request.data, dict) else {}
        try:
            cleaned = export_payload.exclusion_request(body)
            person, organization_id = self._who(request.user, cleaned)
        except export_payload.Refused as error:
            return _refuse(str(error))
        if person is None:
            return _not_found()
        entry, made = ContributionExclusion.objects.get_or_create(
            organization_id=organization_id,
            user=person,
            defaults={"reason": cleaned["reason"], "created_by": request.user},
        )
        return Response(
            exclusion_data(entry), status=status.HTTP_201_CREATED if made else status.HTTP_200_OK
        )

    def destroy(self, request, pk=None):
        entry = self.get_object()
        logger.info("hub exclusion %s removed by user %s", entry.pk, request.user.pk)
        entry.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    def _who(self, user, cleaned):
        """``(person, organisation whose list)``, or ``(None, None)``; raises ``Refused``.

        The list of an owner or Admin is their organisation's. A superuser names the organisation, or one of its
        projects, when the person has been in more than one."""
        named, project_id = cleaned["organization_id"], cleaned["project_id"]
        if not user.is_superuser:
            if named is not None or project_id is not None:
                raise export_payload.Refused(NAMED_BY_SUPERUSER)
            named = user.organization_id
        if project_id is not None:
            project = Project.objects.filter(pk=project_id).first()
            if project is None:
                return None, None
            if named not in (None, project.organization_id_id):
                raise export_payload.Refused("The project is not of that organisation.")
            named = project.organization_id_id
        person = User.objects.filter(pk=cleaned["user_id"]).first()
        if person is None:
            return None, None
        # where they are now, and where they worked before they left
        theirs = set(
            Annotation.objects.filter(completed_by=person)
            .values_list("task__project_id__organization_id", flat=True)
            .distinct()
        )
        theirs.add(person.organization_id)
        theirs.discard(None)
        if named is None:
            if len(theirs) > 1:
                raise export_payload.Refused(WHICH_ORGANIZATION)
            named = next(iter(theirs), None)
        if named is None or named not in theirs:
            return None, None
        return person, named
