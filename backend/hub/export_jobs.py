"""The export jobs (card P5-1b): the build in ``celery-hub``, what changed around a version since other versions or
since it was built, and the clean-up.

The web app cannot build: the folder of an export is on the volume ``celery-hub`` shares with hub-io. So a request
saves a queued job and wakes that worker with a message without arguments; the worker reads everything from the
database. hub-io could send the same message: all it can do is build a job the owner had asked for.

hub-io reads that volume and is treated as possibly taken over, so the private copy (who wrote what) is kept in the
database instead, and nothing is read back from the folder.
"""

import datetime
import gzip
import io
import logging
import os

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from dataset.models import DocumentRecord
from users.models import User

from . import export_bundle, jobfiles
from .models import ContributionExclusion, HubExportJob, HubExportPrivateCopy

logger = logging.getLogger(__name__)

WAKE = "hub.tasks.build_exports"
#: the folder of a built export is kept this long, for it to be pushed
FILES_KEPT = datetime.timedelta(days=7)
#: longer than the worker lets a task run (``hub.worker``): a build older than this died
BUILD_TIMEOUT = datetime.timedelta(minutes=40)
QUEUE_TIMEOUT = datetime.timedelta(hours=24)

NOT_BUILT = "The export could not be built."
NOT_STARTED = "The export could not be started. Try again later."
DIED = "The build was stopped before it finished. Ask for it again."
GONE_PROJECT = "The project of this export was deleted or moved."
GONE_USER = "The person who asked for this export can no longer do so."
NO_CONSENT = "There is no confirmation of the contributors' consent for this export."
VOLUME_FULL = "The storage for Hugging Face jobs is full."

STALE_EXCLUSION = "Someone was added to the exclusion list after this export was built: build it again."
STALE_WITHDRAWN = "A record of this export was withdrawn or deleted after it was built: build it again."
STALE_SOURCE = "A source of this export is now private or gated, or cannot be shown to be public: build it again."
STALE_PROJECT = "The project of this export was deleted, or its repository now belongs to another one: build it again."


def folder(job):
    return os.path.join(settings.HUB_JOBS_DIR, job.job_key)


def files_until(job):
    """Until when the folder of a built export is kept, or None."""
    if job.state != HubExportJob.BUILT or job.finished_at is None:
        return None
    return job.finished_at + FILES_KEPT


# ---- the build ----


def _claim():
    """The oldest queued job, now marked as building, or None."""
    with transaction.atomic():
        job = (
            HubExportJob.objects.select_for_update(skip_locked=True)
            .filter(state=HubExportJob.QUEUED)
            .order_by("created_at", "pk")
            .first()
        )
        if job is None:
            return None
        job.state = HubExportJob.BUILDING
        job.started_at = timezone.now()
        job.save(update_fields=["state", "started_at"])
    return job


def fail(job, message):
    """End a job that is queued or building. Its folder goes."""
    HubExportJob.objects.filter(pk=job.pk, state__in=(HubExportJob.QUEUED, HubExportJob.BUILDING)).update(
        state=HubExportJob.FAILED, error_message=message, finished_at=timezone.now()
    )
    jobfiles.remove(job.job_key)


def _why_not(job):
    project, user = job.project, job.created_by
    if project is None or project.organization_id_id != job.organization_id:
        return GONE_PROJECT
    if user is None or not user.is_active:
        return GONE_USER
    if not hasattr(job, "attestation"):
        return NO_CONSENT
    if jobfiles.over_budget():
        return VOLUME_FULL
    return None


def _build(job):
    refused = _why_not(job)
    if refused:
        return fail(job, refused)
    options = job.options_json
    packed = io.BytesIO()
    path = folder(job)
    os.makedirs(settings.HUB_JOBS_DIR, exist_ok=True)
    # it must be a new folder: hub-io writes into the volume
    os.mkdir(path, 0o750)
    with gzip.GzipFile(fileobj=packed, mode="wb") as zipped:
        with io.TextIOWrapper(zipped, encoding="utf-8") as private_copy:
            report = export_bundle.build(
                job.project,
                path,
                User.objects.get(pk=job.created_by_id),
                consent_confirmed=True,
                private_copy=private_copy,
                annotator_codes=options["annotator_codes"],
                remove_contacts=options["remove_contacts"],
                leave_out_fields=options["leave_out_fields"],
                leave_out_guidance=options["leave_out_guidance"],
                credit_names=options["credit_names"],
                license_id=options["license"],
                community_texts=options["community_texts"],
                id_secret=bytes(job.target.pseudonym_secret),
                consented_at=job.attestation.attested_at,
            )
    record_ids = report.pop("record_ids")
    row_digests = report.pop("row_digests")
    manifest = report.pop("manifest")
    with transaction.atomic():
        saved = HubExportJob.objects.filter(pk=job.pk, state=HubExportJob.BUILDING).update(
            state=HubExportJob.BUILT,
            report_json=report,
            manifest_json=manifest,
            record_ids=record_ids,
            row_digests=row_digests,
            finished_at=timezone.now(),
        )
        if saved:
            HubExportPrivateCopy.objects.create(export_job_id=job.pk, data=packed.getvalue())
    if not saved:
        # ended meanwhile
        jobfiles.remove(job.job_key)


def run_next():
    """Build one queued job, if there is one."""
    job = _claim()
    if job is None:
        return
    try:
        _build(job)
    except export_bundle.ExportRefused as error:
        fail(job, str(error))
    except Exception as error:
        # not the text of the error: it can hold what a record says
        logger.error("hub export %s not built: %s", job.pk, type(error).__name__)
        fail(job, NOT_BUILT)


# ---- what changed around a version ----


def changes_since_published(job):
    """What versions that reached the Hub hold and this one does not: ``{"rows_dropped", "credits_dropped"}``, or
    None when there is nothing to compare with. The Hub keeps every version in the history of the repository, so
    every published one counts, not only the last: for a version that is itself published, those asked for before
    it."""
    if job.manifest_json is None:
        return None
    published = HubExportJob.objects.filter(HubExportJob.on_hub(), target_id=job.target_id).exclude(pk=job.pk)
    if job.state in HubExportJob.PUBLISHED_STATES:
        published = published.filter(created_at__lt=job.created_at)
    earlier = list(published.values_list("record_ids", "manifest_json"))
    if not earlier:
        return None
    rows, credits = set(), set()
    for record_ids, manifest in earlier:
        rows.update(record_ids)
        credits.update((manifest or {}).get("credits", []))
    return {
        "rows_dropped": len(rows - set(job.record_ids)),
        "credits_dropped": sorted(credits - set(job.manifest_json.get("credits", []))),
    }


def change_warnings(changes):
    warnings = []
    if not changes:
        return warnings
    if changes["rows_dropped"]:
        warnings.append(
            "%d row(s) of an earlier published version are not in this one. The Hub keeps earlier versions in its "
            "history, so comparing them shows which rows went: decide what happens to the history before publishing."
            % changes["rows_dropped"]
        )
    if changes["credits_dropped"]:
        warnings.append(
            "Credited in an earlier published version and not in this one: %s. The earlier version stays in the "
            "history of the repository." % ", ".join(changes["credits_dropped"])
        )
    return warnings


def stale(job):
    """Why a built export may no longer go out: since it was built someone said no, a record was withdrawn, a source
    turned private or gated, or the repository went to another project. Asked before a push (``hub.export_push``),
    and to be asked again before a pushed version is made gated or public (card P5-3b)."""
    if job.state not in (HubExportJob.BUILT, HubExportJob.PUSHING, HubExportJob.PUSHED):
        return []
    reasons = []
    if ContributionExclusion.objects.filter(
        organization_id=job.organization_id, created_at__gte=job.started_at or job.created_at
    ).exists():
        reasons.append(STALE_EXCLUSION)
    still_there = DocumentRecord.objects.filter(pk__in=job.record_ids, withdrawn_at__isnull=True).count()
    if still_there < len(job.record_ids):
        reasons.append(STALE_WITHDRAWN)
    if export_bundle.any_restricted(job.organization_id, job.record_ids):
        reasons.append(STALE_SOURCE)
    if job.project_id is None or job.target.project_id != job.project_id:
        reasons.append(STALE_PROJECT)
    return reasons


# ---- clean-up ----


def reap():
    """Fail what a dead worker or a lost message left behind: one unfinished export blocks the organisation's next."""
    now = timezone.now()
    died = list(HubExportJob.objects.filter(state=HubExportJob.BUILDING, started_at__lt=now - BUILD_TIMEOUT))
    for job in died:
        fail(job, DIED)
    for job in list(HubExportJob.objects.filter(state=HubExportJob.QUEUED, created_at__lt=now - QUEUE_TIMEOUT)):
        fail(job, DIED)


def folders_to_keep(names):
    """Of the folder names in the volume, those of exports that are waiting, building or still to be pushed."""
    jobs = HubExportJob.objects.filter(job_key__in=names)
    waiting = jobs.filter(state__in=HubExportJob.ACTIVE_STATES)
    built = jobs.filter(state=HubExportJob.BUILT, finished_at__gt=timezone.now() - FILES_KEPT)
    return set(waiting.values_list("job_key", flat=True)) | set(built.values_list("job_key", flat=True))


def folders_in_use():
    """The folders that must not be taken away when the volume is full: of builds that are running."""
    return set(HubExportJob.objects.filter(state__in=HubExportJob.ACTIVE_STATES).values_list("job_key", flat=True))
