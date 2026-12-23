"""Import a sample of a Hugging Face dataset from the command line: a check of the repository, then the import.

    python manage.py hub_import --as-user 1 --dataset 5 --repo HuggingFaceFW/fineweb-2 --config trp_Latn \\
        --split train --rows 50 --seed 7 --language Kokborok --external-id-column id --accept-license

It asks the same route as the screens (``POST /hub/imports/``), as the given account: who may import, the datasets
they may see and every limit of decision D6 hold here too. Without ``--accept-license`` it stops after the check and
prints the licence. The hub worker (``celery-hub``) and hub-io must be running.

A dataset the viewer cannot show (a private one of a free account, or one without a viewer) is imported from its data
files: the check lists them, and ``--files data/train.jsonl ...`` takes the place of ``--config`` and ``--split``. They
are read from their start. A private or gated dataset needs the read token in hub-io's settings.
"""

import json
import math
import time

from django.core.management.base import BaseCommand, CommandError
from rest_framework.test import APIRequestFactory, force_authenticate

from hub.models import HubImportJob
from hub.views import HubImportJobViewSet
from users.models import User

POLL_SECONDS = 1
#: the progress counts of an import, as they are printed
COUNTS = (
    ("fetched", "read"),
    ("accepted", "saved"),
    ("filtered", "filtered out"),
    ("already_imported", "imported before"),
    ("duplicates_exact", "exact duplicates"),
    ("duplicates_near", "near duplicates"),
    ("cut_long", "cells cut"),
    ("errors", "rows with errors"),
)


def _filter(text):
    """``column:op:value``; the value of a numeric operation is a number. For ``equals`` a number is sent as one, as
    it is compared with numbers only; in quotes (``code:equals:"2024"``) it stays a text."""
    parts = text.split(":", 2)
    if len(parts) != 3:
        raise CommandError("--filter is written column:op:value")
    column, op, value = parts
    try:
        parsed = json.loads(value)
    except ValueError:
        parsed = None
        if op != "equals":
            raise CommandError("--filter %s needs a number" % op)
    number = type(parsed) in (int, float) and math.isfinite(parsed)
    if op != "equals" or number or isinstance(parsed, str):
        value = parsed
    return {"column": column, "op": op, "value": value}


class Command(BaseCommand):
    help = "Import a sample of a Hugging Face dataset into a DocumentRecord dataset."

    def add_arguments(self, parser):
        parser.add_argument("--as-user", type=int, required=True, help="id of an organisation owner or Admin")
        parser.add_argument("--dataset", type=int, required=True, help="id of a DocumentRecord dataset")
        parser.add_argument("--repo", required=True, help="owner/name of the Hugging Face dataset")
        parser.add_argument("--config")
        parser.add_argument("--split")
        parser.add_argument("--files", nargs="+", help="data files to read instead of a config and split")
        parser.add_argument("--language", required=True, help="language of the records, e.g. Kokborok")
        parser.add_argument("--rows", type=int, default=1000)
        parser.add_argument("--seed", type=int, help="the same seed gives the same sample")
        parser.add_argument(
            "--mode",
            choices=("head", "random", "spread"),
            help="default: spread, for files head (from their start); spread and random need Parquet files only",
        )
        parser.add_argument("--block-size", type=int, help="rows of one block (spread)")
        parser.add_argument("--text-column", default="text", help="the primary text column (default: text)")
        parser.add_argument("--external-id-column")
        parser.add_argument(
            "--column", action="append", default=[], metavar="SOURCE=KEY", help="another column to keep"
        )
        parser.add_argument("--filter", action="append", default=[], metavar="COLUMN:OP:VALUE")
        parser.add_argument("--near-dedupe", action="store_true")
        parser.add_argument("--accept-license", action="store_true", help="import under the licence shown")
        parser.add_argument("--timeout", type=float, default=8000, help="seconds to wait for each job")

    def handle(self, *args, **options):
        user = User.objects.filter(pk=options["as_user"], is_active=True).first()
        if user is None:
            raise CommandError("There is no active user with this id.")
        self.user, self.timeout = user, options["timeout"]
        if options["files"]:
            if options["config"] or options["split"]:
                raise CommandError("Give --files, or --config and --split, not both.")
        elif options["accept_license"] and not (options["config"] and options["split"]):
            raise CommandError("Give --config and --split, or --files.")
        repository = {"dataset_instance_id": options["dataset"], "repo_id": options["repo"]}
        body = dict(repository, kind="import", mapping=self._mapping(options), options=self._options(options))
        if not options["files"]:
            body.update(config=options["config"], split=options["split"])

        check = self._run(dict(repository, kind="inspect"))
        found = check.inspect_json or {}
        self.stdout.write("commit %s" % check.revision_sha)
        self.stdout.write("licence of the source: %s" % (check.source_license or "not stated"))
        for split in found.get("splits", []):
            if split["config"] == options["config"] and split["split"] == options["split"]:
                if split["num_rows"] is not None:
                    self.stdout.write("%s %s: %d rows" % (split["config"], split["split"], split["num_rows"]))
                if split.get("partial"):
                    self.stdout.write(
                        "Hugging Face can read only the first %s rows of this split: the sample is from those."
                        % split["num_rows"]
                    )
        if "files" in found:
            self.stdout.write("the dataset viewer cannot show this dataset; data files that can be read (--files):")
            for entry in found["files"]:
                self.stdout.write("  %s (%d bytes)" % (entry["path"], entry["size"]))
            if found.get("files_truncated"):
                self.stdout.write("  ... and more, which are not listed")
        if not options["accept_license"]:
            raise CommandError("Run again with --accept-license to import under this licence.")

        job = self._run(body)
        progress = job.progress_json
        self.stdout.write("found %s of %s rows" % (progress.get("found", 0), progress.get("requested", 0)))
        self.stdout.write(self._counts(progress))

    def _mapping(self, options):
        columns = {options["text_column"]: "text"}
        for entry in options["column"]:
            source, separator, key = entry.rpartition("=")
            if not separator:
                raise CommandError("--column is written source=key")
            columns[source] = key
        mapping = {"columns": columns, "text_column": options["text_column"], "language": options["language"]}
        if options["external_id_column"]:
            mapping["external_id_column"] = options["external_id_column"]
        return mapping

    def _options(self, options):
        made = {
            "row_cap": options["rows"],
            "mode": options["mode"] or ("head" if options["files"] else "spread"),
            "filters": [_filter(text) for text in options["filter"]],
            "dedupe": {"near": options["near_dedupe"]},
            "license_acknowledged": options["accept_license"],
        }
        if options["files"]:
            made.update(source="files", files=options["files"])
        for key in ("seed", "block_size"):
            if options[key] is not None:
                made[key] = options[key]
        return made

    def _ask(self, actions, body, **kwargs):
        request = APIRequestFactory().post("/hub/imports/", body, format="json")
        force_authenticate(request, user=self.user)
        return HubImportJobViewSet.as_view(actions)(request, **kwargs)

    def _run(self, body):
        """Ask for the job and wait until it is done; its row."""
        response = self._ask({"post": "create"}, body)
        if response.status_code != 201:
            data = response.data
            raise CommandError(data.get("message") or data.get("detail") or "refused (%d)" % response.status_code)
        job_id, kind = response.data["id"], response.data["kind"]
        self.stdout.write("%s job %d" % (kind, job_id))
        try:
            return self._wait(job_id)
        except KeyboardInterrupt:
            self._ask({"post": "cancel"}, {}, pk=job_id)
            raise CommandError("Cancelled job %d." % job_id)

    def _wait(self, job_id):
        end = time.monotonic() + self.timeout
        said = None
        while True:
            job = HubImportJob.objects.get(pk=job_id)
            if job.kind == HubImportJob.IMPORT and job.progress_json.get("chunks_done"):
                counts = self._counts(job.progress_json)
                if counts != said:
                    self.stdout.write(counts)
                    said = counts
            if job.state == HubImportJob.DONE:
                return job
            if job.state in (HubImportJob.FAILED, HubImportJob.CANCELLED):
                raise CommandError("Job %d %s: %s" % (job_id, job.state, job.error_message))
            if time.monotonic() >= end:
                raise CommandError(
                    "Job %d is still %s. It goes on; is celery-hub running and hub-io healthy?" % (job_id, job.state)
                )
            time.sleep(POLL_SECONDS)

    def _counts(self, progress):
        return ", ".join("%d %s" % (progress.get(key, 0), label) for key, label in COUNTS)
