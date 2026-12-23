"""Tasks of the hub worker for imports and for the end of any job (card P4-1b): hub-io's messages ``ingest_chunk``,
``fetch_finished``, ``job_failed`` and ``heartbeat``, and the periodic tasks. The answers to checks and previews are
in ``hub.tasks``.

Every handler reads the job again with its row locked, and does nothing for a job that is unknown or has ended. A job
whose dataset is gone ends as cancelled. What arrives is hub-io's word only: states, limits and keys come from the
database.
"""

import logging

from django.db import transaction
from django.utils import timezone

from hub import worker

from . import export_jobs, export_publish, export_push, findings, ingest, jobfiles, lifecycle
from .models import HubImportJob

logger = logging.getLogger(__name__)

#: no import has this many chunks (500 rows in each, 20,000 rows at most)
MAX_CHUNKS = 10000
#: the counts of a chunk that only hub-io knows are capped here, so that they stay plain numbers
MAX_COUNT = 10 ** 9


def _add(progress, **counts):
    for key, value in counts.items():
        progress[key] = progress.get(key, 0) + value


def _load_chunk(job, number, counts):
    """Load the chunk into the locked job and count it. False when there is no file."""
    handle = jobfiles.open_chunk(job.job_key, number)
    if handle is None:
        return False
    with handle:
        done = ingest.load(job, handle)
    progress = dict(job.progress_json)
    numbers = progress.get("chunk_numbers", [])
    # accepted is the rows saved; the rest is counted the first time a chunk is loaded
    if number not in numbers:
        first_time = ("already_imported", "duplicates_exact", "duplicates_near", "errors")
        _add(progress, **{key: done[key] for key in first_time})
        if counts is None:
            # the message was lost: what hub-io filtered out or left out is not known, the lines are what was fetched
            _add(progress, fetched=done["lines"])
        else:
            _add(
                progress,
                fetched=min(counts["fetched"], MAX_COUNT),
                filtered=min(counts["filtered_out"], MAX_COUNT),
                # what hub-io could not put into a line, and the characters it replaced before writing
                errors=min(counts.get("errors", 0), MAX_COUNT),
                replaced_characters=min(counts.get("replaced_characters", 0), MAX_COUNT),
            )
        numbers = numbers + [number]
    _add(progress, cut_long=done["cut_long"], replaced_characters=done["replaced_characters"])
    progress.update(accepted=job.rows_accepted, chunk_numbers=numbers, chunks_done=len(numbers))
    job.progress_json = progress
    return True


def _take_chunk(job_id, number, counts=None):
    """Load one chunk of a running import; True when its file was there and was loaded. ``counts`` are those of its
    message; without one (the message was lost) they are not known.

    The rows, the progress and the list of chunks done are saved in one transaction, so after a crash the chunk is
    loaded as a whole or not at all. The file is deleted after that; a chunk that comes again saves only rows that are
    not saved yet and is not counted twice."""
    loaded = False
    with transaction.atomic():
        job = lifecycle.lock(job_id)
        if job is None or job.kind != HubImportJob.IMPORT:
            return False
        if not lifecycle.lost_dataset(job):
            if job.state == HubImportJob.CANCEL_REQUESTED:
                jobfiles.remove_chunk(job.job_key, number)
                return False
            if jobfiles.over_budget():
                lifecycle.end(job, HubImportJob.FAILED, lifecycle.VOLUME_FULL)
                lifecycle.stop_hubio(job)
            else:
                try:
                    loaded = _load_chunk(job, number, counts)
                except jobfiles.Unreadable as error:
                    logger.error("hub job %s: chunk %s: %s", job.pk, number, error)
                    lifecycle.end(job, HubImportJob.FAILED, lifecycle.UNREADABLE)
                    lifecycle.stop_hubio(job)
                else:
                    job.state = HubImportJob.RUNNING
                    job.heartbeat_at = timezone.now()
                    job.save(update_fields=["state", "progress_json", "rows_accepted", "heartbeat_at"])
    if job.state in lifecycle.ENDED_STATES:
        lifecycle.drop_folder(job)
    elif loaded:
        jobfiles.remove_chunk(job.job_key, number)
    return loaded


# late acknowledgement: a message whose worker died is given out again, and loading it twice is harmless
@worker.task("hub.tasks.ingest_chunk", acks_late=True)
def ingest_chunk(job_id, chunk_no, counts):
    # int(): the contract calls 1.0 an integer
    if chunk_no < MAX_CHUNKS:
        _take_chunk(job_id, int(chunk_no), {key: int(value) for key, value in counts.items()})


def _open_import(job_id):
    """For ``fetch_finished``: the running import and the numbers of the chunks it has loaded. Ends an import that was
    asked to stop or has lost its dataset."""
    with transaction.atomic():
        job = lifecycle.lock(job_id)
        if job is None or job.kind != HubImportJob.IMPORT:
            return None, set()
        if not lifecycle.lost_dataset(job):
            if job.state != HubImportJob.CANCEL_REQUESTED:
                return job, set(job.progress_json.get("chunk_numbers", []))
            job.heartbeat_at = timezone.now()
            lifecycle.end(job, HubImportJob.CANCELLED)
    lifecycle.drop_folder(job)
    return None, set()


@worker.task("hub.tasks.fetch_finished", acks_late=True)
def fetch_finished(job_id, summary):
    if summary["chunks"] > MAX_CHUNKS:
        lifecycle.fail(job_id, lifecycle.UNREADABLE)
        return
    chunks = int(summary["chunks"])
    job, loaded = _open_import(job_id)
    if job is None:
        return
    # messages of chunks come before this one, so a file still there belongs to a message that was lost; also under a
    # number loaded before, when a job sent again wrote other rows there
    try:
        for number in range(chunks):
            # a chunk that is nowhere fails the job anyway: no need to ask for the others
            if not _take_chunk(job_id, number) and number not in loaded:
                break
    except Exception as error:
        # not the text of the error: it can quote a row
        logger.error("hub job %s: chunk not loaded: %s", job_id, type(error).__name__)
        lifecycle.fail(job_id, lifecycle.INCOMPLETE)
        return
    with transaction.atomic():
        job = lifecycle.lock(job_id)
        if job is None:
            return
        if not lifecycle.lost_dataset(job):
            progress = dict(job.progress_json)
            progress.setdefault("accepted", job.rows_accepted)
            progress.update(
                requested=int(min(summary["requested"], MAX_COUNT)), found=int(min(summary["found"], MAX_COUNT))
            )
            if summary.get("partial"):
                # the viewer could read only a part of the split, and the sample is from that part
                progress["partial"] = True
            job.progress_json = progress
            job.heartbeat_at = timezone.now()
            done = set(progress.get("chunk_numbers", []))
            if job.state == HubImportJob.CANCEL_REQUESTED:
                lifecycle.end(job, HubImportJob.CANCELLED)
            elif all(number in done for number in range(chunks)):
                lifecycle.end(job, HubImportJob.DONE)
            else:
                lifecycle.end(job, HubImportJob.FAILED, lifecycle.INCOMPLETE)
    lifecycle.drop_folder(job)


@worker.task("hub.tasks.job_failed")
def job_failed(job_id, code, message):
    with transaction.atomic():
        job = lifecycle.lock(job_id)
        if job is None:
            return
        if not lifecycle.lost_dataset(job):
            job.progress_json = dict(job.progress_json, error_code=code)
            job.heartbeat_at = timezone.now()
            checked_head = job.kind == HubImportJob.INSPECT and not job.revision_requested
            if code == "not_accessible" or (code == "not_found" and checked_head):
                findings.remember(job)
            if job.state == HubImportJob.CANCEL_REQUESTED or code == "cancelled":
                lifecycle.end(job, HubImportJob.CANCELLED)
            else:
                unseen = job.kind == HubImportJob.INSPECT and code in ("not_found", "not_accessible")
                if unseen and not lifecycle.by_superuser(job):
                    message = lifecycle.NOT_SEEN
                lifecycle.end(
                    job, HubImportJob.FAILED, lifecycle.sanitise(message) or lifecycle.FAILED_WITHOUT_TEXT
                )
    lifecycle.drop_folder(job)


@worker.task("hub.tasks.heartbeat")
def heartbeat(job_id):
    with transaction.atomic():
        job = lifecycle.lock(job_id)
        if job is None:
            return
        gone = lifecycle.lost_dataset(job)
        if not gone:
            if job.state == HubImportJob.QUEUED:
                job.state = HubImportJob.RUNNING
            job.heartbeat_at = timezone.now()
            job.save(update_fields=["state", "heartbeat_at"])
    if gone:
        lifecycle.drop_folder(job)


@worker.task("hub.tasks.reap_stale_jobs")
def reap_stale_jobs():
    export_jobs.reap()
    export_push.reap()
    export_publish.reap()
    lifecycle.reap()


@worker.task("hub.tasks.cleanup_job_dirs")
def cleanup_job_dirs():
    lifecycle.clean_folders()
    lifecycle.prune_jobs()
