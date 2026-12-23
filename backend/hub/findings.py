"""What was seen of a repository being private or gated (card P5-1b). Checks are pruned after a week
(``hub.lifecycle.prune_jobs``) while an export can be asked for at any time, so a finding is also written onto the
organisation's imports of the repository: ``HubImportJob.source_public`` False, which ``hub.export_bundle`` reads."""

from django.db.models import Q

from .models import HubImportJob


def of(organization_id, repo_id):
    """The jobs of the organisation that found the repository private or gated, those not pruned yet. A failure for
    want of access is such a finding, and so is a check without a revision that finds nothing there: without a token,
    or with one that may not see it, this is all a private repository shows."""
    gone = Q(progress_json__error_code="not_found", kind=HubImportJob.INSPECT, revision_requested="")
    return HubImportJob.objects.filter(
        Q(gated=True)
        | Q(inspect_json__private=True)
        | Q(inspect_json__gated=True)
        | Q(progress_json__private=True)
        | Q(progress_json__error_code="not_accessible")
        | gone,
        organization_id=organization_id,
        repo_id__iexact=repo_id,
    )


def since(organization_id, repo_id, when):
    """The findings made after ``when``."""
    return of(organization_id, repo_id).filter(Q(created_at__gt=when) | Q(finished_at__gt=when))


def remember(job):
    """Write a finding of ``job`` onto its organisation's imports of the repository: rows of a repository once seen
    private or gated are not to be exported afterwards."""
    HubImportJob.objects.filter(
        organization_id=job.organization_id, kind=HubImportJob.IMPORT, repo_id__iexact=job.repo_id
    ).update(source_public=False)
