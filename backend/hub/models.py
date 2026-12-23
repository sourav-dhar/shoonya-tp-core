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
    #: whether the check this import was made from found the repository public and not gated. Kept here because
    #: checks are pruned after a week and an export asks later (``hub.export_bundle``)
    source_public = models.BooleanField(null=True, blank=True)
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


class HubExportTarget(models.Model):
    """A repository an organisation exports into (card P5-1b). It belongs to one organisation for good, and to one
    project once a version of it has reached the Hub."""

    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.CASCADE, related_name="+"
    )
    project = models.ForeignKey(
        "projects.Project", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    repo_id = models.CharField(max_length=200)
    #: ``repo_id`` in small letters: Hugging Face does not tell names apart by case
    repo_key = models.CharField(max_length=200, unique=True)
    #: keys the ``record_id``s, so that they stay the same from one version to the next. Never exported or shown
    pseudonym_secret = models.BinaryField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.repo_id


class HubExportJob(models.Model):
    """One version of an export: asked for by the owner, built by ``celery-hub`` (``hub.export_jobs``), pushed to a
    private repository by hub-io (``hub.export_push``)."""

    QUEUED = "queued"
    BUILDING = "building"
    BUILT = "built"
    FAILED = "failed"
    PUSHING = "pushing"
    PUSHED = "pushed"
    STATES = (QUEUED, BUILDING, BUILT, FAILED, PUSHING, PUSHED)
    ACTIVE_STATES = (QUEUED, BUILDING, PUSHING)
    #: its rows are, or may be, in the history of the repository
    PUBLISHED_STATES = (PUSHING, PUSHED)

    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.CASCADE, related_name="+"
    )
    target = models.ForeignKey(HubExportTarget, on_delete=models.CASCADE, related_name="jobs")
    project = models.ForeignKey(
        "projects.Project", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    options_json = models.JSONField(default=dict, blank=True)
    state = models.CharField(max_length=10, choices=[(s, s) for s in STATES], default=QUEUED)
    #: what the build reported, ``form_text`` and warnings included
    report_json = models.JSONField(null=True, blank=True)
    #: ``export_manifest.json`` as it was written: the volume it lies on is not to be trusted later
    manifest_json = models.JSONField(null=True, blank=True)
    #: internal ids of the records in this version, to compare a later one with. Never shown or exported
    record_ids = models.JSONField(default=list, blank=True)
    #: a digest of every row as it went into the files, without the codes of the annotators: whether a later version
    #: still holds what this one put into the history of the repository (``hub.export_publish``). Never shown
    row_digests = models.JSONField(default=list, blank=True)
    #: who last read the report of what was removed as personal data: publishing asks for that person's own look
    scrub_acknowledged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    scrub_acknowledged_at = models.DateTimeField(null=True, blank=True)
    error_message = models.TextField(blank=True, default="")
    #: the name of the job's folder on the volume shared with hub-io
    job_key = models.CharField(max_length=32, unique=True, default=new_job_key, editable=False)
    #: the number in its tag, ``shoonya-export-<version>``, counted per repository; kept when a push is tried again
    version = models.PositiveIntegerField(null=True, blank=True)
    push_requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    push_requested_at = models.DateTimeField(null=True, blank=True)
    #: how often its push was asked for: hub-io's failure names the attempt it answers
    push_attempt = models.PositiveIntegerField(default=0)
    #: the git blob id of the manifest that was last sent, to know our own commit when its answer was lost
    manifest_blob_id = models.CharField(max_length=40, blank=True, default="")
    #: when ``celery-hub`` took it to send it to hub-io
    push_sent_at = models.DateTimeField(null=True, blank=True)
    #: hub-io's last sign of life while it pushes
    push_heartbeat_at = models.DateTimeField(null=True, blank=True)
    commit_sha = models.CharField(max_length=40, blank=True, default="")
    #: ``[{"path", "sha256", "bytes"}]`` as hub-io put them into the repository
    pushed_files = models.JSONField(null=True, blank=True)
    pushed_at = models.DateTimeField(null=True, blank=True)
    #: a push failed and may have committed all the same: its rows count as published (``on_hub``)
    may_be_on_hub = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Hub export job"
        verbose_name_plural = "Hub export jobs"
        constraints = [
            models.UniqueConstraint(
                fields=["organization"],
                condition=models.Q(state__in=["queued", "building", "pushing"]),
                name="hub_one_active_export",
            )
        ]

    @classmethod
    def on_hub(cls):
        """The condition for jobs whose rows are, or may be, in the history of the repository."""
        return models.Q(state__in=cls.PUBLISHED_STATES) | models.Q(may_be_on_hub=True)

    def __str__(self):
        return "export #%s" % self.pk


class HubExportPublication(models.Model):
    """One request to make the repository of a pushed version gated or public (card P5-3b): who asked, what they
    confirmed, and what came of it (``hub.export_publish``)."""

    PENDING = "pending"
    DONE = "done"
    FAILED = "failed"
    STATES = (PENDING, DONE, FAILED)

    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.CASCADE, related_name="+"
    )
    target = models.ForeignKey(HubExportTarget, on_delete=models.CASCADE, related_name="publications")
    job = models.ForeignKey(HubExportJob, on_delete=models.CASCADE, related_name="publications")
    visibility = models.CharField(max_length=10)
    license = models.CharField(max_length=40)
    #: the words that were confirmed, and their version
    statement_version = models.PositiveSmallIntegerField()
    statement = models.TextField()
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    #: stays when the account is deleted
    requested_by_user_id = models.PositiveIntegerField()
    requested_at = models.DateTimeField(auto_now_add=True)
    #: when ``celery-hub`` took it to send it to hub-io
    sent_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    state = models.CharField(max_length=10, choices=[(s, s) for s in STATES], default=PENDING)
    error_message = models.TextField(blank=True, default="")
    #: it failed and the repository may be open all the same
    may_be_public = models.BooleanField(default=False)

    class Meta:
        verbose_name = "Hub export publication"
        verbose_name_plural = "Hub export publications"
        constraints = [
            models.UniqueConstraint(
                fields=["target"], condition=models.Q(state="pending"), name="hub_one_pending_publication"
            )
        ]

    def __str__(self):
        return "publication #%s" % self.pk


class HubExportPrivateCopy(models.Model):
    """Who wrote what in one version, with names (owner decision D5): gzipped JSON lines, for the organisation's
    owner only. In the database and not in the job's folder, which hub-io can read."""

    export_job = models.OneToOneField(
        HubExportJob, on_delete=models.CASCADE, primary_key=True, related_name="private_copy"
    )
    data = models.BinaryField()


class ConsentAttestation(models.Model):
    """The owner's confirmation of the contributors' consent for one export: the text shown, who and when (owner
    decision D3)."""

    export_job = models.OneToOneField(HubExportJob, on_delete=models.CASCADE, related_name="attestation")
    text_version = models.PositiveSmallIntegerField()
    text = models.TextField()
    attested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    #: stays when the account is deleted
    attested_by_user_id = models.PositiveIntegerField()
    attested_at = models.DateTimeField(auto_now_add=True)
