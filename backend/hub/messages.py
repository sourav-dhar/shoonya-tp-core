"""What Django tells hub-io: a task message with ids and a small spec, and the cancel flag. Never a token, an
address or anything about a user (``hub-contract.json``). Both go over hub-io's own Redis (``hub.broker``), never the
platform's."""

from . import broker, contract
from .models import HubImportJob

TASKS = {
    HubImportJob.INSPECT: "hubio.inspect",
    HubImportJob.PREVIEW: "hubio.preview",
    HubImportJob.IMPORT: "hubio.fetch",
}
#: the options of an import that hub-io needs; the others are Django's
FETCH_OPTIONS = ("row_cap", "mode", "seed", "block_size", "filters")
FETCH_MAPPING = ("columns", "text_column", "external_id_column")
#: longer than any job may wait and run
CANCEL_FLAG_SECONDS = 7 * 24 * 3600


def spec_for(job):
    spec = {"job_id": job.pk, "job_key": job.job_key, "repo_id": job.repo_id}
    if job.kind == HubImportJob.INSPECT:
        if job.revision_requested:
            spec["revision"] = job.revision_requested
        return spec
    spec["revision_sha"] = job.revision_sha
    files = job.options_json.get("files") if job.kind == HubImportJob.IMPORT else None
    if files:
        spec["files"] = files
    else:
        spec.update(config=job.config, split=job.split)
    if job.kind == HubImportJob.IMPORT:
        spec["mapping"] = {
            key: job.mapping_json[key]
            for key in FETCH_MAPPING
            if key in job.mapping_json
        }
        spec["options"] = {key: job.options_json[key] for key in FETCH_OPTIONS}
    return spec


def send(job):
    """Raises when the message cannot leave, also when hub-io is switched off (``hub.worker.HubOff``)."""
    broker.send(TASKS[job.kind], [spec_for(job)])


def set_cancel_flag(job):
    key = contract.REDIS_KEYS["cancel"].format(job_key=job.job_key)
    broker.redis_client().set(key, "1", ex=CANCEL_FLAG_SECONDS)
