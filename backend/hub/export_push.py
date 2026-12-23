"""The push of a built export (card P5-3a), the Django side. Nothing here talks to Hugging Face and nothing here
holds a token: hub-io does both (``hubio/hubio/export.py``).

``request_push(job_id, user)`` checks that the export may go out and marks it as ``pushing`` (the push route of card
P5-3b and ``manage.py hub_push`` call it). ``celery-hub``, which has the job's folder, then checks again, writes the
dataset card and sends ``hubio.push``. hub-io answers ``export_pushed`` or ``export_failed``.

A push goes into a **private** repository and changes nothing about who may see it. Publishing is
``hub.export_publish``.

hub-io reads the volume and is treated as possibly taken over: what lies in the folder is used only when its sha256
is the one of the build, as the database has it, and its answers move a job only where the job's state allows.

A push whose outcome is not known leaves ``may_be_on_hub`` on the job: its rows count as published from then on.
"""

import datetime
import hashlib
import json
import logging

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from shoonya_backend.scope import is_org_wide

from . import broker, card, contract, export_bundle, export_jobs, jobfiles, licenses
from .models import HubExportJob, HubExportPublication, HubExportTarget

logger = logging.getLogger(__name__)

TASK = "hubio.push"
WAKE = "hub.tasks.push_exports"
CARD_FILE = "README.md"
TAG = "shoonya-export-%d"
#: hub-io commits nothing new for a message older than this: what was checked when it left may no longer hold
PUSH_WITHIN = datetime.timedelta(minutes=30)
#: longer than a message may wait behind an import and run (hub-io stops a job after 2 hours 10 minutes)
ANSWER_TIMEOUT = datetime.timedelta(hours=3)
#: a push that ``celery-hub`` never sent
SEND_TIMEOUT = datetime.timedelta(hours=1)
#: the schema and the manifest; rows are capped by the size the manifest gives them
MAX_FILE_BYTES = 16 * 1024**2

NOT_THERE = "Not found."
NOT_ALLOWED = "Only an organisation owner or Admin can push an export."
NOT_BUILT = "Only an export that is built and not yet pushed can be pushed."
FILES_GONE = "The files of this export are no longer there as they were built. Build it again."
BAD_NAMESPACE = "This server does not export into that namespace."
NEWER_ON_HUB = "A newer export of this repository has reached Hugging Face, or may have: push that one, or build again."
ALREADY_RUNNING = "Another export of your organisation is not finished yet."
NOT_STARTED = "The push could not be started. Try again later."
NOT_PREPARED = "The export could not be prepared for the push."
BEING_PUBLISHED = "This repository is being published: push once that has an answer."
GONE_USER = "The person who asked for this push can no longer do so."
NO_ANSWER = "No answer came about this push. Look at the repository before trying again."

#: what each code of ``push_failure`` (hub-contract.json) means
FAILURES = {
    "namespace_refused": "hub-io does not export into this namespace (HUB_EXPORT_NAMESPACES).",
    "no_token": "hub-io has no write token for Hugging Face.",
    "files_changed": FILES_GONE,
    "bad_rows": "The rows of this export could not be made into a table.",
    "expired": "The push waited too long. Ask for it again.",
    "repo_public": "The repository is public: nothing was pushed. Choose another name, or make it private.",
    "repo_not_ours": "The repository exists and was not made by this export: nothing was pushed.",
    "repo_changed": "The repository was changed on Hugging Face since the last push: nothing was overwritten.",
    "gate_failed": "Gated access could not be turned on for this repository: nothing was pushed.",
    "not_accessible": "Hugging Face did not accept the write token for this repository.",
    "network": "Hugging Face could not be reached.",
    "upload_host": "Hugging Face asked for an upload to a host hub-io does not allow. hub-io's log names the host.",
    "tag_taken": "The tag of this version already stands on another commit of the repository.",
    "storage": "The storage for Hugging Face jobs is full.",
    "timeout": "The push took too long.",
    "internal": "The push failed.",
}


class PushRefused(ValueError):
    """Nothing was changed. The message is for the person who asked; ``status`` is the answer of the route."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _may_push(user, job):
    return (
        user is not None
        and user.is_active
        and is_org_wide(user)
        and (user.is_superuser or user.organization_id == job.organization_id)
    )


def check(job):
    """Why this built export may not be pushed now; an empty list when it may."""
    if job.project is None or job.project.organization_id_id != job.organization_id:
        return [export_jobs.STALE_PROJECT]
    manifest = job.manifest_json
    if manifest is None or job.finished_at is None or job.finished_at + export_jobs.FILES_KEPT < timezone.now():
        return [FILES_GONE]
    if job.target.repo_id.split("/")[0] not in settings.HUB_EXPORT_NAMESPACES:
        return [BAD_NAMESPACE]
    # an older build would put back what a newer one left out: a person who said no since, a withdrawn record
    newer = HubExportJob.objects.filter(HubExportJob.on_hub(), target_id=job.target_id, pk__gt=job.pk)
    if newer.exists():
        return [NEWER_ON_HUB]
    waiting = HubExportPublication.objects.filter(target_id=job.target_id, state=HubExportPublication.PENDING)
    if waiting.exists():
        return [BEING_PUBLISHED]
    reasons = export_jobs.stale(job)
    licensing = manifest["licensing"]
    # every push goes to a private repository
    reasons += licenses.check(licensing, licensing["license"], licenses.PRIVATE)[1]
    return reasons


def request_push(job_id, user):
    """Mark the export as to be pushed and wake ``celery-hub``. Raises ``PushRefused``."""
    try:
        with transaction.atomic():
            job = HubExportJob.objects.select_for_update().filter(pk=job_id).first()
            if job is None or not (user.is_superuser or user.organization_id == job.organization_id):
                raise PushRefused(NOT_THERE, 404)
            if not _may_push(user, job):
                raise PushRefused(NOT_ALLOWED, 403)
            # a publication of the same repository takes the same lock: one of the two sees the other
            HubExportTarget.objects.select_for_update().get(pk=job.target_id)
            if job.state != HubExportJob.BUILT:
                raise PushRefused(NOT_BUILT)
            reasons = check(job)
            if reasons:
                raise PushRefused(" ".join(reasons))
            if job.version is None:
                latest = (
                    HubExportJob.objects.filter(target_id=job.target_id, version__isnull=False)
                    .order_by("-version")
                    .values_list("version", flat=True)
                    .first()
                )
                job.version = (latest or 0) + 1
            job.state = HubExportJob.PUSHING
            job.push_requested_by = user
            job.push_requested_at = timezone.now()
            job.push_attempt += 1
            job.push_sent_at = None
            job.push_heartbeat_at = None
            job.error_message = ""
            job.save(
                update_fields=[
                    "version", "state", "push_requested_by", "push_requested_at", "push_attempt", "push_sent_at",
                    "push_heartbeat_at", "error_message",
                ]
            )
    except IntegrityError as error:
        if "hub_one_active_export" in str(error):
            raise PushRefused(ALREADY_RUNNING, 409) from None
        raise
    try:
        broker.send_to_worker(WAKE)
    except Exception as error:
        # not the text of the error: it can name the broker's address
        logger.error("hub export %s: push not started: %s", job.pk, type(error).__name__)
        _give_back(job.pk, NOT_STARTED)
        raise PushRefused(NOT_STARTED, 503) from None
    return job


def _give_back(job_id, message, on_hub=False):
    """A push that did not happen: the export is built again, with why."""
    changes = {"state": HubExportJob.BUILT, "error_message": message}
    if on_hub:
        changes["may_be_on_hub"] = True
    return HubExportJob.objects.filter(pk=job_id, state=HubExportJob.PUSHING).update(**changes)


# ---- in celery-hub: check again, write the card, send ----


def _claim():
    with transaction.atomic():
        job = (
            HubExportJob.objects.select_for_update(skip_locked=True)
            .filter(state=HubExportJob.PUSHING, push_sent_at__isnull=True)
            .order_by("push_requested_at", "pk")
            .first()
        )
        if job is None:
            return None
        job.push_sent_at = timezone.now()
        job.save(update_fields=["push_sent_at"])
    return job


def _open(job_key, name, limit):
    """A file of the job folder of at most ``limit`` bytes; raises ``PushRefused``."""
    try:
        handle = jobfiles.open_file(job_key, name, limit)
    except jobfiles.Unreadable:
        handle = None
    if handle is None:
        raise PushRefused(FILES_GONE)
    return handle


def _check_rows(handle, expected):
    """The file is the one of the build. Read in pieces: it can be larger than this worker's memory."""
    digest, size = hashlib.sha256(), 0
    while size <= expected["bytes"]:
        piece = handle.read(1024**2)
        if not piece:
            break
        digest.update(piece)
        size += len(piece)
    if {"sha256": digest.hexdigest(), "bytes": size} != expected:
        raise PushRefused(FILES_GONE)
    handle.seek(0)


def _built(job, name, data):
    """``data`` when it is what the build wrote, by the manifest in the database."""
    if {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)} != job.manifest_json["files"][name]:
        raise PushRefused(FILES_GONE)
    return data


def _card(job, form):
    """The dataset card of this export, as bytes."""
    expected = job.manifest_json["files"][export_bundle.ROWS_FILE]
    with _open(job.job_key, export_bundle.ROWS_FILE, expected["bytes"]) as handle:
        _check_rows(handle, expected)
        try:
            text = card.render_card(
                job.manifest_json,
                form,
                (json.loads(line) for line in handle),
                **job.manifest_json["licensing"]["card"],
            )
        except card.CardError as error:
            raise PushRefused(str(error)) from None
    return text.encode("utf-8")


def _prepare(job):
    """Check the files of the build, write the card beside them and say what the folder holds."""
    name = export_bundle.SCHEMA_FILE
    with _open(job.job_key, name, job.manifest_json["files"][name]["bytes"]) as handle:
        schema = _built(job, name, handle.read())
    # the manifest names the other two files; it is the database's copy of itself that it has to agree with
    with _open(job.job_key, export_bundle.MANIFEST_FILE, MAX_FILE_BYTES) as handle:
        manifest = handle.read(MAX_FILE_BYTES)
    try:
        same = json.loads(manifest) == job.manifest_json
    except ValueError:
        same = False
    if not same:
        raise PushRefused(FILES_GONE)
    readme = _card(job, json.loads(schema))
    jobfiles.write_new(job.job_key, CARD_FILE, readme)
    # kept before the message leaves: without the answer, this is how the commit is known again
    job.manifest_blob_id = hashlib.sha1(b"blob %d\x00" % len(manifest) + manifest).hexdigest()
    HubExportJob.objects.filter(pk=job.pk).update(manifest_blob_id=job.manifest_blob_id)
    written = {export_bundle.MANIFEST_FILE: manifest, CARD_FILE: readme}
    return dict(
        {name: job.manifest_json["files"][name] for name in (export_bundle.ROWS_FILE, export_bundle.SCHEMA_FILE)},
        **{name: {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)} for name, data in written.items()},
    )


def _spec(job, files):
    earlier = HubExportJob.objects.filter(target_id=job.target_id)
    spec = {
        "job_id": job.pk,
        "job_key": job.job_key,
        "repo_id": job.target.repo_id,
        "version": job.version,
        "attempt": job.push_attempt,
        # texts of the community: the repository is gated as well as private
        "community": bool(job.manifest_json["licensing"]["community_written"]),
        "unconfirmed": [
            {"version": version, "manifest_blob": blob}
            for version, blob in earlier.filter(may_be_on_hub=True, version__isnull=False)
            .exclude(state=HubExportJob.PUSHED)
            .exclude(manifest_blob_id="")
            .order_by("version")
            .values_list("version", "manifest_blob_id")
        ],
        "not_after": int((timezone.now() + PUSH_WITHIN).timestamp()),
        "files": files,
    }
    parent = (
        earlier.filter(state=HubExportJob.PUSHED)
        .order_by("-pushed_at", "-pk")
        .values_list("commit_sha", flat=True)
        .first()
    )
    if parent:
        spec["parent"] = parent
    return spec


def send_next():
    """Send one export that is to be pushed to hub-io, if there is one."""
    job = _claim()
    if job is None:
        return
    try:
        if not _may_push(job.push_requested_by, job):
            raise PushRefused(GONE_USER)
        # immediately before it leaves (card P5-1b): someone may have said no since it was asked for
        reasons = check(job)
        if reasons:
            raise PushRefused(" ".join(reasons))
        spec = _spec(job, _prepare(job))
    except PushRefused as error:
        _give_back(job.pk, str(error))
        return
    except Exception as error:
        # not the text of the error: it can hold what a record says
        logger.error("hub export %s not prepared for a push: %s", job.pk, type(error).__name__)
        _give_back(job.pk, NOT_PREPARED)
        return
    try:
        broker.send(TASK, [spec])
    except Exception as error:
        logger.error("hub export %s: push not sent: %s", job.pk, type(error).__name__)
        _give_back(job.pk, NOT_STARTED)


# ---- hub-io's answers ----

#: the longest id Postgres can be asked for
_MAX_ID = 2**31 - 1


def _awaited(job_id):
    """The job an answer is about, locked: one that is pushing, or one given up on whose answer comes late."""
    if job_id > _MAX_ID:
        return None
    job = HubExportJob.objects.select_for_update().filter(pk=int(job_id)).first()
    if job is None:
        return None
    given_up = job.state == HubExportJob.BUILT and job.may_be_on_hub
    return job if job.state == HubExportJob.PUSHING or given_up else None


def heartbeat(job_id):
    if job_id <= _MAX_ID:
        HubExportJob.objects.filter(pk=int(job_id), state=HubExportJob.PUSHING).update(
            push_heartbeat_at=timezone.now()
        )


def pushed(job_id, result):
    with transaction.atomic():
        job = _awaited(job_id)
        if job is None or job.version is None or result["tag"] != TAG % job.version:
            return
        job.state = HubExportJob.PUSHED
        job.commit_sha = result["commit_sha"]
        job.pushed_files = result["files"]
        job.pushed_at = timezone.now()
        job.may_be_on_hub = False
        job.error_message = ""
        job.save(
            update_fields=["state", "commit_sha", "pushed_files", "pushed_at", "may_be_on_hub", "error_message"]
        )
    # the Hub has them now
    jobfiles.remove(job.job_key)


def failed(job_id, attempt, code, on_hub):
    if code not in contract.load()["$defs"]["push_failure"]["enum"] or job_id > _MAX_ID:
        return
    with transaction.atomic():
        job = HubExportJob.objects.select_for_update().filter(pk=int(job_id)).first()
        if job is None or job.version is None or job.state == HubExportJob.PUSHED:
            return
        if attempt != job.push_attempt or job.state != HubExportJob.PUSHING:
            # an answer nobody waits for ends nothing; what it says about the Hub is kept
            if on_hub:
                HubExportJob.objects.filter(pk=job.pk).update(may_be_on_hub=True)
            return
        logger.warning("hub export %s: push failed: %s", job.pk, code)
        _give_back(job.pk, FAILURES[code], on_hub)


def reap():
    """Give back what a dead worker or a lost message left as ``pushing``: it would block the organisation."""
    now = timezone.now()
    pushing = HubExportJob.objects.filter(state=HubExportJob.PUSHING)
    for job_id in list(pushing.filter(push_sent_at__lt=now - ANSWER_TIMEOUT).values_list("pk", flat=True)):
        _give_back(job_id, NO_ANSWER, on_hub=True)
    never = pushing.filter(push_sent_at__isnull=True, push_requested_at__lt=now - SEND_TIMEOUT)
    for job_id in list(never.values_list("pk", flat=True)):
        _give_back(job_id, NOT_STARTED)
