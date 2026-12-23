"""One request to the Hugging Face Hub and what came of it (card P4-1a, design spec C.5).

``hub-io`` does the network part and reports back by task message; this row is all Django knows about the work. The
message handlers that fill ``inspect_json``, ``preview_json``, ``progress_json`` and ``rows_accepted`` come with cards
P4-1b and P4-2a.
"""

import uuid

from django.conf import settings
from django.db import models


def new_job_key():
    """The name of the job's directory on the shared volume and part of its cancel key: a uuid4 as 32 hex digits."""
    return uuid.uuid4().hex


class HubImportJob(models.Model):
    INSPECT = "inspect"
    PREVIEW = "preview"
    IMPORT = "import"
    KINDS = (INSPECT, PREVIEW, IMPORT)

    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCEL_REQUESTED = "cancel_requested"
    CANCELLED = "cancelled"
    STATES = (QUEUED, RUNNING, DONE, FAILED, CANCEL_REQUESTED, CANCELLED)
    #: hub-io may still be working on the job
    ACTIVE_STATES = (QUEUED, RUNNING, CANCEL_REQUESTED)
    #: the states a job can be asked to stop from
    CANCELLABLE_STATES = (QUEUED, RUNNING)

    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.CASCADE, related_name="+"
    )
    #: empty when the dataset was deleted. The job stays: the limits of its organisation count it
    dataset_instance = models.ForeignKey(
        "dataset.DatasetInstance",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="hub_import_jobs",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    kind = models.CharField(max_length=10, choices=[(k, k) for k in KINDS])
    repo_id = models.CharField(max_length=200)
    revision_requested = models.CharField(max_length=100, blank=True, default="")
    #: the commit a preview or an import is pinned to (from the check of the repository)
    revision_sha = models.CharField(max_length=40, blank=True, default="")
    config = models.CharField(max_length=200, blank=True, default="")
    split = models.CharField(max_length=100, blank=True, default="")
    mapping_json = models.JSONField(default=dict, blank=True)
    options_json = models.JSONField(default=dict, blank=True)
    state = models.CharField(
        max_length=16, choices=[(s, s) for s in STATES], default=QUEUED
    )
    progress_json = models.JSONField(default=dict, blank=True)
    #: rows saved into the dataset; what the daily limit of an organisation counts
    rows_accepted = models.PositiveIntegerField(default=0)
    inspect_json = models.JSONField(null=True, blank=True)
    #: ``{"columns": [...], "rows": [...]}``, as ``hub.tasks.preview_ready`` carries it
    preview_json = models.JSONField(null=True, blank=True)
    source_license = models.CharField(max_length=100, blank=True, default="")
    gated = models.BooleanField(default=False)
    error_message = models.CharField(max_length=500, blank=True, default="")
    job_key = models.CharField(
        max_length=32, unique=True, default=new_job_key, editable=False
    )
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    #: set whenever a job ends (done, failed, cancelled): the daily limit counts its rows for a day from here
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Hub import job"
        verbose_name_plural = "Hub import jobs"
        constraints = [
            # one running import per organisation (decision D6), whatever two requests at the same moment do
            models.UniqueConstraint(
                fields=["organization"],
                condition=models.Q(
                    kind="import",
                    state__in=["queued", "running", "cancel_requested"],
                ),
                name="hub_one_active_import",
            )
        ]
        indexes = [
            models.Index(
                fields=["organization", "kind", "created_at"],
                name="hub_job_org_kind_created",
            ),
            models.Index(
                fields=["dataset_instance", "created_at"],
                name="hub_job_dataset_created",
            ),
        ]

    def __str__(self):
        return "%s %s #%s" % (self.kind, self.repo_id, self.pk)


class ContributionExclusion(models.Model):
    """A person who said no: nothing they worked on leaves in an export of this organisation (card P5-1a, owner
    decision D3, design spec D.8). Read by ``hub.export_bundle``."""

    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.CASCADE, related_name="+"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+"
    )
    reason = models.CharField(max_length=500, blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Export exclusion"
        verbose_name_plural = "Export exclusions"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "user"], name="hub_one_exclusion_per_person"
            )
        ]

    def __str__(self):
        return "user %s of organisation %s" % (self.user_id, self.organization_id)
