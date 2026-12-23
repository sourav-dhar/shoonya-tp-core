"""How a job ends, and what keeps jobs and job folders from piling up (card P4-1b).

Every end goes through ``end``: it sets ``finished_at``, which the daily limit of an organisation counts from. An
unfinished import blocks the organisation's next one, so ``reap`` ends every job that nothing is heard of.
"""

import datetime
import logging
import re

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from redis import RedisError

from . import export_jobs, jobfiles, messages
from .models import HubExportJob, HubImportJob
from .worker import HubOff

logger = logging.getLogger(__name__)

#: hub-io sends a heartbeat every 30 seconds while it works on a job
STALE_AFTER = datetime.timedelta(minutes=10)
#: handing a message over can take this long, so jobs made closer together than this may have been sent either way round
SEND_ORDER_MARGIN = datetime.timedelta(minutes=1)
#: whatever hub-io says about it (it can be taken over): a job ends a day after it was asked for
MAX_AGE = datetime.timedelta(hours=24)
#: a job folder is kept this long after its job ended, or after its last change when there is no job
FOLDER_KEPT = datetime.timedelta(hours=24)
#: finished checks and previews are deleted after this; a new preview or import then needs a new check
CHECKS_KEPT = datetime.timedelta(days=7)
#: imports that saved no row; an import that saved rows stays (it says who started it, the rows name it)
EMPTY_IMPORTS_KEPT = datetime.timedelta(days=30)

#: hub-io names the entries of the volume: only one that looks like a job key is looked up
JOB_KEY = re.compile(r"[0-9a-f]{32}")
ENDED_STATES = (HubImportJob.DONE, HubImportJob.FAILED, HubImportJob.CANCELLED)

NO_DATASET = "The dataset of this job was deleted or moved."
NO_ANSWER = "The job was stopped: there was no answer about it."
NOT_SENT = "The job could not be started. Try again later."
UNREADABLE = "The fetched rows could not be read."
INCOMPLETE = "Some of the fetched rows could not be read."
VOLUME_FULL = "The job was stopped: the storage for imports is full."
FAILED_WITHOUT_TEXT = "The job failed."
#: the answer to a check, by anyone but a superuser, of a repository that is private or not there: the two must read the
#: same, or the server's read token would tell which private repositories exist
NOT_SEEN = (
    "Hugging Face has no such dataset or revision, or it is private. Private datasets can be imported by the server's "
    "administrator only."
)

MAX_MESSAGE = 500
# what a message of hub-io must not carry on to a person: addresses (signed ones hold a key), headers, tokens
_ADDRESS = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*:)?//\S+|\bwww\.\S+|\S*\?\S*=\S*")
_HEADER = re.compile(
    r"(?is)\b(proxy-authorization|authorization|set-cookie|cookie|x-[a-z0-9-]+|[a-z_]*token|api[-_]?key|password"
    r"|secret)\b[\"']?\s*[:=].*"
)
_CREDENTIAL = re.compile(r"(?i)\b(bearer|basic)\s+\S+|\bhf_[A-Za-z0-9]+")
_CONTROL = re.compile(r"[\x00-\x20\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069\ud800-\udfff]+")


def sanitise(message):
    """A message of hub-io as it may be stored and shown: one line, no address, header or token, at most 500
    characters. Everything from the first header-like word on is dropped."""
    text = _CONTROL.sub(" ", message)
    text = _CREDENTIAL.sub("[removed]", text)
    text = _HEADER.sub("[removed]", text)
    text = _ADDRESS.sub("[address removed]", text)
    return text.strip()[:MAX_MESSAGE]


def by_superuser(job):
    """Whether a superuser asked for the job. The server's read token reads whatever its account can, so what is private
    is for them alone (security review of pull request 48)."""
    return job.created_by_id is not None and job.created_by.is_superuser


def lock(job_id):
    """The unfinished job of this id, its row locked until the transaction ends, or None."""
    return (
        HubImportJob.objects.select_for_update()
        .filter(pk=job_id, state__in=HubImportJob.ACTIVE_STATES)
        .first()
    )


def end(job, state, error_message=""):
    """Call it with the job locked. The folder of the job is removed after the transaction (``drop_folder``)."""
    job.state = state
    job.error_message = error_message[:MAX_MESSAGE]
    job.finished_at = timezone.now()
    job.save(update_fields=["state", "error_message", "finished_at", "heartbeat_at", "progress_json", "rows_accepted"])


def stop_hubio(job):
    """Set the cancel flag of a job that Django ended on its own."""
    try:
        messages.set_cancel_flag(job)
    except (RedisError, HubOff) as error:
        logger.warning("hub job %s: no cancel flag: %s", job.pk, type(error).__name__)


def drop_folder(job):
    jobfiles.remove(job.job_key)


def lost_dataset(job):
    """Whether the job's dataset is gone (deleted, or now another organisation's): then nothing may be saved. Ends the
    job as cancelled. Call it with the job locked."""
    dataset = job.dataset_instance
    if dataset is not None and dataset.organisation_id_id == job.organization_id:
        return False
    end(job, HubImportJob.CANCELLED, NO_DATASET)
    stop_hubio(job)
    return True


def fail(job_id, message):
    """End an unfinished job that Django cannot go on with, and tell hub-io to stop."""
    with transaction.atomic():
        job = lock(job_id)
        if job is None:
            return
        if job.state == HubImportJob.CANCEL_REQUESTED:
            end(job, HubImportJob.CANCELLED)
        else:
            end(job, HubImportJob.FAILED, message)
    stop_hubio(job)
    drop_folder(job)


def _sent_at(created_at, progress):
    """When the job's latest message to hub-io was sent."""
    again = progress.get("requeued_at")
    return parse_datetime(again) if again else created_at


def _last_sign(job):
    """When the job was last heard of, or sent."""
    sent = _sent_at(job.created_at, job.progress_json)
    return max(sent, job.heartbeat_at) if job.heartbeat_at else sent


def _heard_from_hubio(now):
    """``(alive, latest)``: whether hub-io said anything about any job in the last ten minutes, and when the job sent
    last among those it has said anything about was sent (None without one). Every message of hub-io about a job sets
    its ``heartbeat_at``."""
    alive, latest = False, None
    heard = HubImportJob.objects.filter(heartbeat_at__gt=now - MAX_AGE)
    for created_at, progress, heartbeat_at in heard.values_list("created_at", "progress_json", "heartbeat_at"):
        alive = alive or heartbeat_at > now - STALE_AFTER
        sent = _sent_at(created_at, progress)
        # a sign from before the job was sent again is not about that message
        if heartbeat_at > sent and (latest is None or sent > latest):
            latest = sent
    # busy pushing an export is alive too
    alive = alive or HubExportJob.objects.filter(push_heartbeat_at__gt=now - STALE_AFTER).exists()
    return alive, latest


def _waits_its_turn(job, alive, latest):
    """hub-io does one job at a time, in the order they were sent. So a queued job may simply wait while hub-io shows
    life, unless hub-io has been heard about a job sent after this one: then this one's message is lost."""
    if job.state != HubImportJob.QUEUED or not alive:
        return False
    return latest is None or latest <= _sent_at(job.created_at, job.progress_json) + SEND_ORDER_MARGIN


def _reap_one(job_id, now, heard):
    again = False
    with transaction.atomic():
        job = lock(job_id)
        if job is None:
            return
        if not lost_dataset(job):
            too_old = now - job.created_at > MAX_AGE
            if not too_old and now - _last_sign(job) <= STALE_AFTER:
                return
            if job.state == HubImportJob.CANCEL_REQUESTED:
                end(job, HubImportJob.CANCELLED)
            elif not too_old and _waits_its_turn(job, *heard):
                return
            elif too_old or job.progress_json.get("requeued"):
                end(job, HubImportJob.FAILED, NO_ANSWER)
                stop_hubio(job)
            else:
                again = True
                job.state = HubImportJob.QUEUED
                job.progress_json = dict(job.progress_json, requeued=1, requeued_at=now.isoformat())
                job.save(update_fields=["state", "progress_json"])
    if not again:
        drop_folder(job)
        return
    # after the commit: hub-io's answer finds the job queued
    try:
        messages.send(job)
    except Exception as error:
        # not the text of the error: it can name the broker's address
        logger.error("hub job %s not sent again: %s", job.pk, type(error).__name__)
        fail(job.pk, NOT_SENT)


def reap():
    """Every ten minutes. A job nothing is heard of for ten minutes is sent to hub-io once more and then failed; one
    that was asked to stop is cancelled; one without its dataset too."""
    now = timezone.now()
    active = HubImportJob.objects.filter(state__in=HubImportJob.ACTIVE_STATES)
    heard = _heard_from_hubio(now)
    for job_id in list(active.order_by("created_at", "pk").values_list("pk", flat=True)):
        try:
            _reap_one(job_id, now, heard)
        except Exception as error:
            logger.error("hub job %s not reaped: %s", job_id, type(error).__name__)
    _keep_volume_in_budget()


def _keep_volume_in_budget():
    """hub-io's own budgets hold only while it behaves."""
    if not jobfiles.over_budget():
        return
    active = dict(HubImportJob.objects.filter(state__in=HubImportJob.ACTIVE_STATES).values_list("job_key", "pk"))
    building = export_jobs.folders_in_use()
    for name, _ in list(jobfiles.entries()):
        if name not in active and name not in building:
            jobfiles.remove(name)
    if not jobfiles.over_budget():
        return
    logger.error("hub job folders over budget: stopping %d jobs", len(active))
    for job_id in active.values():
        fail(job_id, VOLUME_FULL)


def clean_folders():
    """Remove the folders of jobs that ended a day ago, and whatever else in the volume has not changed for a day."""
    now = timezone.now()
    found = list(jobfiles.entries())
    jobs = {
        key: (state, finished_at)
        for key, state, finished_at in HubImportJob.objects.filter(
            job_key__in=[name for name, _ in found if JOB_KEY.fullmatch(name)]
        ).values_list("job_key", "state", "finished_at")
    }
    age = FOLDER_KEPT.total_seconds()
    exports = export_jobs.folders_to_keep([name for name, _ in found if JOB_KEY.fullmatch(name)])
    for name, changed_at in found:
        if name in exports:
            continue
        if name in jobs:
            state, finished_at = jobs[name]
            old = state in ENDED_STATES and finished_at is not None and now - finished_at > FOLDER_KEPT
        else:
            # a time in the future is as wrong as an old one
            old = abs(now.timestamp() - changed_at) > age
        if old:
            jobfiles.remove(name)


def prune_jobs():
    now = timezone.now()
    ended = HubImportJob.objects.filter(state__in=ENDED_STATES)
    ended.filter(
        kind__in=(HubImportJob.INSPECT, HubImportJob.PREVIEW), finished_at__lt=now - CHECKS_KEPT
    ).delete()
    ended.filter(
        kind=HubImportJob.IMPORT, rows_accepted=0, finished_at__lt=now - EMPTY_IMPORTS_KEPT
    ).delete()
