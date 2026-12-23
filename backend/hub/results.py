"""What hub-io found out about a repository, written to the job that asked (card P4-2a).

hub-io is treated as possibly taken over. The hub worker has checked the shape of a message against the contract;
here a result only ever ends an active job of its own kind, and whatever Postgres cannot store (NUL, lone surrogates,
NaN) is replaced or left out rather than left to fail the task and leave the job queued.
"""

import re

from django.db import transaction
from django.utils import timezone

from dataset.document_records import clean_cell

from . import findings, lifecycle
from .models import HubImportJob

#: the longest cell of a preview, and the longest id Postgres can be asked for
PREVIEW_CHARS = 1000
MAX_ID = 2**31 - 1

OTHER_COMMIT = "Hugging Face answered with another commit than the one asked for."

_COMMIT = re.compile("[0-9a-f]{40}")


def _text(value):
    return clean_cell(value)[0]


def _end(job_id, kind, apply):
    """``apply(job)`` on the active job of this kind, then end it. A job whose cancellation was asked for, or whose
    dataset is gone, is cancelled instead and keeps nothing. Any other message is ignored.
    """
    if job_id > MAX_ID:
        return
    with transaction.atomic():
        job = (
            HubImportJob.objects.select_for_update()
            .filter(pk=job_id, kind=kind, state__in=HubImportJob.ACTIVE_STATES)
            .first()
        )
        # a dataset that was deleted or moved ends the job as cancelled
        if job is None or lifecycle.lost_dataset(job):
            return
        if job.state == HubImportJob.CANCEL_REQUESTED:
            job.state = HubImportJob.CANCELLED
        else:
            job.state = HubImportJob.DONE
            apply(job)
        job.finished_at = job.heartbeat_at = timezone.now()
        job.save()


def save_inspect(job_id, inspect):
    def apply(job):
        if inspect["private"] or inspect["gated"]:
            findings.remember(job)
        if inspect["private"] and not lifecycle.by_superuser(job):
            # nothing of it is kept: no commit, no splits, no file names
            job.state = HubImportJob.FAILED
            job.error_message = lifecycle.NOT_SEEN
            job.progress_json = {"private": True}
            return
        sha = inspect["revision_sha"]
        if _COMMIT.fullmatch(job.revision_requested) and job.revision_requested != sha:
            job.state = HubImportJob.FAILED
            job.error_message = OTHER_COMMIT
            return
        license = _text(inspect["license"] or "")
        if "files" in inspect:
            # as with splits: a path that would have to be changed could never be asked for
            inspect["files"] = [entry for entry in inspect["files"] if _text(entry["path"]) == entry["path"]]
        job.inspect_json = dict(
            inspect,
            license=license or None,
            # a name that would have to be changed could never be asked for
            splits=[
                split
                for split in inspect["splits"]
                if all(_text(split[key]) == split[key] for key in ("config", "split"))
            ],
        )
        job.revision_sha = sha
        job.source_license = license
        job.gated = inspect["gated"]

    _end(job_id, HubImportJob.INSPECT, apply)


def save_preview(job_id, preview):
    def apply(job):
        names = {column["name"] for column in preview["columns"]}
        job.preview_json = {
            "columns": [
                {key: _text(value) for key, value in column.items()}
                for column in preview["columns"]
            ],
            "rows": [
                {
                    _text(name): _cell(value)
                    for name, value in row.items()
                    if name in names
                }
                for row in preview["rows"]
            ],
        }

    _end(job_id, HubImportJob.PREVIEW, apply)


def _cell(value):
    value = _text(value)
    return value[:PREVIEW_CHARS] if isinstance(value, str) else value
