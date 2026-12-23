"""Publishing a pushed version (card P5-3b; design spec D.4, D.6, D.8; owner decision D4), the Django side: making its
private repository gated or public. Nothing here talks to Hugging Face and nothing here holds a token.

``request_publish(job_id, user, body)`` (the publish route) checks who asks and what they confirmed, and stores a
``HubExportPublication``. ``celery-hub`` checks everything again and sends ``hubio.set_visibility``; hub-io asks the
sources again, sets the gate and reads it back, then opens the repository (``hubio/hubio/publish.py``) and answers
``visibility_changed`` or ``visibility_failed``.

**The history of the repository.** Hugging Face keeps every commit, and whoever may see a repository may see its
history. So a version is published only when every earlier version that reached the repository (or may have) holds
nothing that this one does not: the same rows as they were, no other credit, annotator code, form guidance or licence,
and no contact in the form's words that is removed now.
Nothing is ever rewritten or removed here; otherwise the export is built again into a **new repository name**, whose
history holds that one version.
"""

import datetime
import logging

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from users.models import User

from . import broker, contract, export_bundle, export_jobs, export_payload, licenses
from .models import HubExportJob, HubExportPublication, HubExportTarget
from .payload import Refused

logger = logging.getLogger(__name__)

TASK = "hubio.set_visibility"
WAKE = "hub.tasks.publish_exports"
#: hub-io changes nothing for a message older than this: what was checked when it left may no longer hold
PUBLISH_WITHIN = datetime.timedelta(minutes=10)
#: longer than a message may wait behind an import or a push
ANSWER_TIMEOUT = datetime.timedelta(hours=3)
#: a publication that ``celery-hub`` never sent
SEND_TIMEOUT = datetime.timedelta(hours=1)
#: of ``publish_spec`` in hub-contract.json
MAX_SOURCES = 200
VISIBILITIES = (licenses.GATED, licenses.PUBLIC)

STATEMENT_VERSION = 1
#: what the publisher confirms; a change to the words needs a new version
STATEMENT = (
    "I have read the dataset card and the report of what was removed as personal data. The people whose answers are "
    "in this version agreed to it being shared this way, and I have the right to publish it under this licence. What "
    "others have downloaded cannot be taken back."
)

NOT_THERE = "Not found."
NOT_ALLOWED = "Only the owner of the organisation can publish an export."
NOT_PUSHED = "Only a version that is pushed to its repository can be published."
NOT_LATEST = "A newer export of this repository has reached Hugging Face, or may have: publish that one."
NO_CONSENT = "There is no confirmation of the contributors' consent for this export."
NO_SCRUB = "Look at the scrub report of this export first (GET the export with acknowledge_scrub=1)."
WRONG_NAME = "confirm_repo_id must be the name of the repository, exactly."
CARD_LICENSE = "The dataset card of this version states the licence %s. Publish it under that one, or Build again."
ONLY_PRIVATE = "This export can only stay private."
BAD_NAMESPACE = "This server does not export into that namespace."
TOO_MANY_SOURCES = "This export has too many sources to be asked again. Build it from fewer."
ALREADY_PUBLISHING = "Another publication of this repository is waiting for an answer."
NOT_STARTED = "The publication could not be started. Try again later."
NOT_PREPARED = "The publication could not be prepared."
GONE_USER = "The person who asked for this publication can no longer do so."
NO_ANSWER = "No answer came about this publication. Look at the repository on Hugging Face: it may be open."
HISTORY = (
    "The history of this repository holds what this version does not: %s. Hugging Face keeps every earlier version, "
    "and publishing would publish them too. Build again into a new repository name and publish that one."
)

#: what each code of ``publish_failure`` (hub-contract.json) means
FAILURES = {
    "namespace_refused": "hub-io does not export into this namespace (HUB_EXPORT_NAMESPACES).",
    "no_token": "hub-io has no write token for Hugging Face.",
    "expired": "The publication waited too long. Ask for it again.",
    "repo_not_ours": "The repository was moved or disabled on Hugging Face: nothing was published.",
    "repo_changed": "The repository was changed on Hugging Face since the push: nothing was published.",
    "source_changed": "A source dataset is no longer public, or its licence changed since the build. Build again.",
    "source_unreachable": "A source dataset could not be asked. Try again later.",
    "gate_failed": "Gated access could not be set and read back: nothing was published.",
    "visibility_failed": "Hugging Face did not change the visibility of the repository.",
    "not_accessible": "Hugging Face did not accept the write token for this repository.",
    "network": "Hugging Face could not be reached.",
    "timeout": "The publication took too long.",
    "internal": "The publication failed.",
}

#: the longest id Postgres can be asked for
_MAX_ID = 2**31 - 1


class PublishRefused(ValueError):
    """Nothing was changed. The message is for the person who asked; ``status`` is the answer of the route."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def is_publisher(user, job):
    """The organisation's owner, or a superuser."""
    return (
        user is not None
        and user.is_active
        and (user.is_superuser or (user.role == User.ORGANIZATION_OWNER and user.organization_id == job.organization_id))
    )


# ---- what stands in the way ----


def _newer_on_hub(job):
    newer = Q(version__gt=job.version)
    if job.pushed_at:
        newer |= Q(pushed_at__gt=job.pushed_at)
    jobs = HubExportJob.objects.filter(HubExportJob.on_hub(), newer, target_id=job.target_id)
    return jobs.exclude(pk=job.pk).exists()


def history_concerns(job):
    """Why the history of the repository holds more than this version; an empty list when it does not."""
    others = HubExportJob.objects.filter(HubExportJob.on_hub(), target_id=job.target_id).exclude(pk=job.pk)
    earlier = list(others.values_list("manifest_json", "row_digests"))
    if not earlier:
        return []
    mine, manifest = set(job.row_digests), job.manifest_json
    gone, credited, found = set(), set(), set()
    for other, digests in earlier:
        if not mine or other is None or not digests:
            found.add("a version that cannot be compared with this one")
            continue
        gone.update(set(digests) - mine)
        credited.update(set(other.get("credits", [])) - set(manifest.get("credits", [])))
        if other["options"]["annotator_codes"] and not manifest["options"]["annotator_codes"]:
            found.add("codes of annotators, which this one does not show")
        if not other["options"]["guidance_left_out"] and manifest["options"]["guidance_left_out"]:
            found.add("the form's guidance, which this one leaves out")
        # contacts in the form's own words are in schema.json, which the digests of the rows do not see
        if (
            manifest["contact_removal"]["on"]
            and not other["contact_removal"]["on"]
            and other["files"][export_bundle.SCHEMA_FILE] != manifest["files"][export_bundle.SCHEMA_FILE]
        ):
            found.add("a form that may hold the contacts this one removes")
        if other["licensing"]["license"] != manifest["licensing"]["license"]:
            found.add("a card that states another licence")
    concerns = sorted(found)
    if credited:
        concerns.insert(0, "a name in the credits that this one does not give")
    if gone:
        concerns.insert(0, "%d row(s) that are not in this one as they are" % len(gone))
    return [HISTORY % "; ".join(concerns)] if concerns else []


def _sources(manifest):
    found = {(source["repo_id"], source["license"]) for source in manifest["sources"]}
    return [
        {"repo_id": repo_id, "license": license_id}
        for repo_id, license_id in sorted(found, key=str)
    ]


def blockers(job):
    """Why this version may not be published now, whatever is asked for; an empty list when it may."""
    if job.state != HubExportJob.PUSHED or job.manifest_json is None:
        return [NOT_PUSHED]
    if job.project is None or job.project.organization_id_id != job.organization_id:
        return [export_jobs.STALE_PROJECT]
    reasons = []
    if job.target.repo_id.split("/")[0] not in settings.HUB_EXPORT_NAMESPACES:
        reasons.append(BAD_NAMESPACE)
    if not hasattr(job, "attestation"):
        reasons.append(NO_CONSENT)
    if _newer_on_hub(job):
        reasons.append(NOT_LATEST)
    reasons += export_jobs.stale(job)
    reasons += history_concerns(job)
    if len(_sources(job.manifest_json)) > MAX_SOURCES:
        reasons.append(TOO_MANY_SOURCES)
    return reasons


def licence_reasons(job, license_id, visibility):
    """Why this pushed version may not be ``visibility`` under ``license_id``."""
    licensing = job.manifest_json["licensing"]
    reasons = licenses.check(licensing, license_id, visibility)[1]
    # the card in the repository states a licence: what is published goes out under that one
    if licensing["license"] is not None and license_id != licensing["license"]:
        reasons.insert(0, CARD_LICENSE % licensing["license"])
    elif licensing["license"] is None:
        reasons.insert(0, ONLY_PRIVATE)
    return reasons


def publish_block(job):
    """What the screen needs before it can ask: the words to confirm, the licence and what stands in the way."""
    licensing = (job.manifest_json or {}).get("licensing") or {}
    license_id = licensing.get("license")
    choices = []
    if license_id is not None:
        choices = [visibility for visibility in VISIBILITIES if not licence_reasons(job, license_id, visibility)]
    reasons = blockers(job)
    if job.state == HubExportJob.PUSHED and job.manifest_json is not None and not choices:
        reasons += [ONLY_PRIVATE] + licensing.get("reasons", [])
    return {
        "statement": {"text_version": STATEMENT_VERSION, "text": STATEMENT},
        "license": license_id,
        "visibility_choices": choices,
        "blockers": reasons,
    }


def repository_visibility(target_id):
    """``private``, ``gated``, ``public`` or ``unknown``: as last set from here. The owner can change it on Hugging
    Face at any time."""
    asked = (
        HubExportPublication.objects.filter(target_id=target_id, sent_at__isnull=False)
        .exclude(state=HubExportPublication.PENDING)
        .order_by("-requested_at", "-pk")
    )
    for publication in asked:
        if publication.state == HubExportPublication.DONE:
            found = publication.visibility
        elif publication.may_be_public:
            found = "unknown"
        else:
            continue
        # a push goes into private repositories only
        pushed_since = HubExportJob.objects.filter(target_id=target_id, pushed_at__gt=publication.finished_at)
        return licenses.PRIVATE if pushed_since.exists() else found
    return licenses.PRIVATE


# ---- the request ----


def request_publish(job_id, user, data):
    """Store the publication that is asked for and wake ``celery-hub``: ``(publication, made)``; ``made`` is False
    when the same one is waiting already. Raises ``PublishRefused``."""
    with transaction.atomic():
        job = HubExportJob.objects.select_for_update().filter(pk=job_id).first()
        if job is None or not (user.is_superuser or user.organization_id == job.organization_id):
            raise PublishRefused(NOT_THERE, 404)
        if not is_publisher(user, job):
            raise PublishRefused(NOT_ALLOWED, 403)
        try:
            cleaned = export_payload.publish_request(data, STATEMENT_VERSION, STATEMENT)
        except Refused as error:
            raise PublishRefused(str(error)) from None
        visibility, license_id = cleaned["visibility"], cleaned["license"]
        target = HubExportTarget.objects.select_for_update().get(pk=job.target_id)
        if cleaned["confirm_repo_id"] != target.repo_id:
            raise PublishRefused(WRONG_NAME)
        waiting = HubExportPublication.objects.filter(target=target, state=HubExportPublication.PENDING).first()
        if waiting is not None:
            if (waiting.job_id, waiting.visibility, waiting.license) == (job.pk, visibility, license_id):
                return waiting, False
            raise PublishRefused(ALREADY_PUBLISHING, 409)
        reasons = blockers(job)
        if job.state == HubExportJob.PUSHED and job.manifest_json is not None:
            reasons += licence_reasons(job, license_id, visibility)
        if job.scrub_acknowledged_by_id != user.pk:
            reasons.insert(0, NO_SCRUB)
        if reasons:
            raise PublishRefused(" ".join(reasons))
        publication = HubExportPublication.objects.create(
            organization_id=job.organization_id,
            target=target,
            job=job,
            visibility=visibility,
            license=license_id,
            statement_version=STATEMENT_VERSION,
            statement=STATEMENT,
            requested_by=user,
            requested_by_user_id=user.pk,
        )
    logger.info(
        "hub export %s: publication %s (%s) asked for by user %s", job.pk, publication.pk, visibility, user.pk
    )
    try:
        broker.send_to_worker(WAKE)
    except Exception as error:
        # not the text of the error: it can name the broker's address
        logger.error("hub publication %s not started: %s", publication.pk, type(error).__name__)
        _end(publication.pk, NOT_STARTED)
        raise PublishRefused(NOT_STARTED, 503) from None
    return publication, True


def _end(publication_id, message, may_be_public=False):
    """A publication that is waiting and did not happen."""
    return HubExportPublication.objects.filter(pk=publication_id, state=HubExportPublication.PENDING).update(
        state=HubExportPublication.FAILED,
        error_message=message,
        may_be_public=may_be_public,
        finished_at=timezone.now(),
    )


# ---- in celery-hub: check again, send ----


def _claim():
    with transaction.atomic():
        publication = (
            HubExportPublication.objects.select_for_update(skip_locked=True)
            .filter(state=HubExportPublication.PENDING, sent_at__isnull=True)
            .order_by("requested_at", "pk")
            .first()
        )
        if publication is None:
            return None
        publication.sent_at = timezone.now()
        publication.save(update_fields=["sent_at"])
    return publication


def _spec(publication):
    job = HubExportJob.objects.select_related("target", "project").get(pk=publication.job_id)
    if not is_publisher(publication.requested_by, job):
        raise PublishRefused(GONE_USER)
    # immediately before it leaves: someone may have said no since it was asked for
    reasons = blockers(job)
    if not reasons:
        reasons = licence_reasons(job, publication.license, publication.visibility)
    if reasons:
        raise PublishRefused(" ".join(reasons))
    return {
        "publication_id": publication.pk,
        "repo_id": job.target.repo_id,
        "version": job.version,
        "commit_sha": job.commit_sha,
        "visibility": publication.visibility,
        "community": bool(job.manifest_json["licensing"]["community_written"]),
        "sources": _sources(job.manifest_json),
        "not_after": int((timezone.now() + PUBLISH_WITHIN).timestamp()),
    }


def send_next():
    """Send one publication that is waiting to hub-io, if there is one."""
    publication = _claim()
    if publication is None:
        return
    try:
        spec = _spec(publication)
    except PublishRefused as error:
        _end(publication.pk, str(error))
        return
    except Exception as error:
        # not the text of the error: it can hold what a record says
        logger.error("hub publication %s not prepared: %s", publication.pk, type(error).__name__)
        _end(publication.pk, NOT_PREPARED)
        return
    try:
        broker.send(TASK, [spec])
    except Exception as error:
        logger.error("hub publication %s not sent: %s", publication.pk, type(error).__name__)
        _end(publication.pk, NOT_STARTED)


# ---- hub-io's answers ----


def _awaited(publication_id):
    """The publication an answer is about, locked: one that was sent and is not done."""
    if publication_id > _MAX_ID:
        return None
    publication = HubExportPublication.objects.select_for_update().filter(pk=int(publication_id)).first()
    if publication is None or publication.sent_at is None or publication.state == HubExportPublication.DONE:
        return None
    return publication


def changed(publication_id):
    with transaction.atomic():
        publication = _awaited(publication_id)
        if publication is None:
            return
        publication.state = HubExportPublication.DONE
        publication.error_message = ""
        publication.may_be_public = False
        publication.finished_at = timezone.now()
        publication.save(update_fields=["state", "error_message", "may_be_public", "finished_at"])
    logger.info("hub publication %s: the repository is %s", publication.pk, publication.visibility)


def failed(publication_id, code, may_be_public):
    if code not in contract.load()["$defs"]["publish_failure"]["enum"]:
        return
    with transaction.atomic():
        publication = _awaited(publication_id)
        if publication is None:
            return
        logger.warning("hub publication %s failed: %s", publication.pk, code)
        if publication.state == HubExportPublication.PENDING:
            _end(publication.pk, FAILURES[code], may_be_public)
        elif may_be_public:
            # given up on already: only what speaks for caution is taken from a late answer
            HubExportPublication.objects.filter(pk=publication.pk).update(may_be_public=True)


def reap():
    """Give up on what a dead worker or a lost message left waiting."""
    now = timezone.now()
    waiting = HubExportPublication.objects.filter(state=HubExportPublication.PENDING)
    for publication_id in list(waiting.filter(sent_at__lt=now - ANSWER_TIMEOUT).values_list("pk", flat=True)):
        _end(publication_id, NO_ANSWER, may_be_public=True)
    never = waiting.filter(sent_at__isnull=True, requested_at__lt=now - SEND_TIMEOUT)
    for publication_id in list(never.values_list("pk", flat=True)):
        _end(publication_id, NOT_STARTED)
