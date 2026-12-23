"""Publishing a pushed version (card P5-3b; design spec D.4, D.6): its private dataset repository is made gated or
public. Django (`backend/hub/export_publish.py`) has checked who asked, what they confirmed, that the version is the
latest and not stale, and that the history of the repository holds nothing the version does not.

`set_visibility` does, with `HUB_WRITE_TOKEN` and only in a namespace of `HUB_EXPORT_NAMESPACES`:

* the head of the repository has to be the commit that was pushed, and carry the tag of the version;
* the source datasets are asked again, **without a token**: each has to be public, not gated and under the licence it
  had at the build (a source can change after the export was built, and the manifest only knows what was then);
* the gate comes first: `manual` (or off, for public) is set and **read back** while the repository is still private;
* then the repository is made public, and visibility, gate and head are read back. When that does not show what was
  asked for, or a call gets no answer, the repository is made private again, and the answer says whether that could be
  confirmed (`may_be_public`).

Nothing here rewrites or removes history. A repeated message finds the repository as asked for and changes nothing.
Every failure is one of `CODES`: nothing the library or the Hub said leaves this module.
"""

import logging
import time

from celery.exceptions import SoftTimeLimitExceeded
from huggingface_hub import HfApi

from hubio import egress, export, viewer

logger = logging.getLogger(__name__)

#: the failures of a publication, as `hub-contract.json` lists them; Django has the words for each
CODES = (
    "namespace_refused", "no_token", "expired", "repo_not_ours", "repo_changed", "source_changed",
    "source_unreachable", "gate_failed", "visibility_failed", "not_accessible", "network", "timeout", "internal",
)


class PublishFailed(Exception):
    """`may_be_public`: the repository was open when last looked at, or could not be seen closed again."""

    def __init__(self, code, may_be_public=False):
        super().__init__(code)
        self.code, self.may_be_public = code, may_be_public


def _licenses(value):
    return {part.strip().lower() for part in (value or "").split(",") if part.strip()}


def check_sources(http, sources):
    """Raise unless every source is still public, not gated and under the licence the build saw."""
    for source in sources:
        try:
            private, gated, license_id = viewer.public_source(http, source["repo_id"])
        except viewer.Failure as failure:
            gone = failure.code in ("not_found", "not_accessible")
            raise PublishFailed("source_changed" if gone else "source_unreachable") from None
        except egress.EgressError:
            raise PublishFailed("source_unreachable") from None
        if private is not False or gated not in (False, None) or _licenses(license_id) != _licenses(source["license"]):
            raise PublishFailed("source_changed")


def _setting_code(error, refused):
    """The code of a settings call that failed; `refused` when the Hub did not say anything about access."""
    if not isinstance(error, egress.HubCallError):
        return "network"
    if error.status in (401, 403, 404):
        return "not_accessible"
    return export._code(error) if error.status is None else refused


class _Publication:
    def __init__(self, api, spec):
        self.api, self.spec = api, spec
        self.repo_id, self.commit_sha = spec["repo_id"], spec["commit_sha"]
        #: the gate the repository is to have
        self.gate = "manual" if spec["visibility"] == "gated" else False
        #: whether others may be able to see the repository, as far as is known
        self.open = False

    def read(self):
        with egress.hub_errors():
            return self.api.repo_info(self.repo_id, repo_type="dataset")

    def settings(self, refused, **change):
        try:
            with egress.hub_errors():
                self.api.update_repo_settings(self.repo_id, repo_type="dataset", **change)
        except egress.EgressError as error:
            raise PublishFailed(_setting_code(error, refused)) from None

    def check_head(self, info):
        if info.sha != self.commit_sha:
            raise PublishFailed("repo_changed")

    def verify(self, info):
        """What the Hub says after a change has to be what was asked for."""
        if info.private is not False:
            raise PublishFailed("visibility_failed")
        if (info.gated or False) != self.gate:
            raise PublishFailed("gate_failed")
        self.check_head(info)

    def run(self, ask_sources):
        info = self.read()
        self.open = info.private is not True
        if str(info.id).lower() != self.repo_id.lower() or getattr(info, "disabled", False):
            raise PublishFailed("repo_not_ours")
        self.check_head(info)
        with egress.hub_errors():
            refs = self.api.list_repo_refs(self.repo_id, repo_type="dataset")
        tags = {tag.name: tag.target_commit for tag in refs.tags}
        if tags.get(export.TAG.format(self.spec["version"])) != self.commit_sha:
            raise PublishFailed("repo_changed")
        done = info.private is False and (info.gated or False) == self.gate
        # a message that comes again, old by now, still learns that its work is done
        if time.time() > self.spec["not_after"]:
            if done:
                return
            raise PublishFailed("expired")
        ask_sources()
        if done:
            return
        if (info.gated or False) != self.gate:
            self.settings("gate_failed", gated=self.gate)
            info = self.read()
            if (info.gated or False) != self.gate:
                raise PublishFailed("gate_failed")
        if info.private is not True:
            self.verify(info)
            return
        if time.time() > self.spec["not_after"]:
            raise PublishFailed("expired")
        self.open = True
        try:
            self.settings("visibility_failed", private=False)
            self.verify(self.read())
        except BaseException:
            self.open = not self.close()
            raise

    def close(self):
        """Make the repository private again; True when it is seen to be."""
        for _ in range(2):
            try:
                self.settings("visibility_failed", private=True)
            except PublishFailed:
                pass  # what counts is what is read back
            try:
                if self.read().private is True:
                    return True
            except egress.EgressError:
                pass
        logger.error("hub export: a repository could not be made private again: look at it on Hugging Face")
        return False


def set_visibility(spec, anonymous):
    """What `hubio.set_visibility` does with a message the contract allows, or `PublishFailed`. `anonymous()` gives an
    `egress.HubHttp` without a token, for the sources."""
    if spec["repo_id"].split("/")[0] not in export.namespaces():
        raise PublishFailed("namespace_refused")
    token = export.write_token()
    if not token:
        raise PublishFailed("no_token")
    # Django refuses this; texts of the community are given out on request only
    if spec["community"] and spec["visibility"] != "gated":
        raise PublishFailed("internal")

    def ask_sources():
        http = anonymous()
        try:
            check_sources(http, spec["sources"])
        finally:
            http.close()

    api = HfApi(endpoint=egress.HUB, token=token, library_name="shoonya-hubio")
    publication = _Publication(api, spec)
    try:
        publication.run(ask_sources)
    except Exception as error:  # SoftTimeLimitExceeded is one too
        if isinstance(error, PublishFailed):
            code = error.code
        elif isinstance(error, SoftTimeLimitExceeded):
            code = "timeout"
        elif isinstance(error, egress.EgressError):
            code = export._code(error)
        else:
            logger.warning("hub export: publication failed (%s)", type(error).__name__)
            code = "internal"
        raise PublishFailed(code, publication.open) from None
