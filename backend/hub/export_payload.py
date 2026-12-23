"""What ``POST /hub/exports/``, ``POST /hub/exports/<id>/publish/`` and ``POST /hub/exclusions/`` accept (cards P5-1b, P5-3b). Every key is known, every value is
checked; a refusal names the place, never what was sent."""

import re

from . import export_bundle, licenses
from .payload import Refused, _need, _only_keys, _storable

#: a name of a repository under the namespaces of ``HUB_EXPORT_NAMESPACES``: Hugging Face's own rules, a little
#: narrower (no leading ``.`` or ``_``)
_REPO_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,94}[A-Za-z0-9_])?")
MAX_REASON = 500

#: option -> its default; the type of the default is the type that is accepted
_FLAGS = {
    "annotator_codes": False,
    "remove_contacts": True,
    "leave_out_guidance": False,
    "community_texts": False,
}
_LISTS = ("leave_out_fields", "credit_names")


def export_request(data):
    """The accepted body as ``{repo_name, namespace, options}`` (``namespace`` None for the server's first). The
    project is checked by the view, before this."""
    _need(_storable(data), "The request has a character that cannot be stored.")
    _only_keys(data, ("project_id", "repo_name", "namespace", "consent", "options"), "The request")
    name = data.get("repo_name")
    _need(
        isinstance(name, str)
        and _REPO_NAME.fullmatch(name) is not None
        and "--" not in name
        and ".." not in name
        and not name.lower().endswith(".git"),
        "repo_name may hold letters, digits, '.', '_' and '-', at most 96 characters, without '..' or '--', and "
        "starts and ends with a letter or a digit.",
    )
    namespace = data.get("namespace")
    _need(namespace is None or isinstance(namespace, str), "namespace must be text.")
    _consent(data.get("consent"))
    return {"repo_name": name, "namespace": namespace, "options": _options(data.get("options", {}))}


def _consent(value):
    """Owner decision D3: confirmed for this export, and for the words that were shown."""
    _need(value is not None, "Confirm the consent of the contributors for this export first.")
    _only_keys(value, ("confirmed", "statement_version"), "consent")
    _need(value.get("confirmed") is True, "Confirm the consent of the contributors for this export first.")
    version = value.get("statement_version")
    _need(
        type(version) is int and version == export_bundle.CONSENT_VERSION,
        "The statement to confirm has changed: read it again.",
    )


def _options(value):
    _only_keys(value, tuple(_FLAGS) + _LISTS + ("license",), "options")
    options = {}
    for key, default in _FLAGS.items():
        options[key] = value.get(key, default)
        _need(type(options[key]) is bool, "options.%s must be true or false." % key)
    for key in _LISTS:
        options[key] = value.get(key, [])
        _need(
            isinstance(options[key], list) and all(isinstance(entry, str) for entry in options[key]),
            "options.%s must be a list of texts." % key,
        )
    license_id = value.get("license")
    _need(
        license_id is None or (isinstance(license_id, str) and license_id in licenses.EXPORT_LICENSES),
        "options.license must be one of: %s." % ", ".join(licenses.EXPORT_LICENSES),
    )
    options["license"] = license_id
    return options


def publish_request(data, version, statement):
    """``{confirm_repo_id, visibility, license, attestation}`` of a publication; ``attestation`` is the statement that
    was shown (``version``, ``statement``), as it was shown. Whether the name is the repository's, and whether the
    rows allow the licence, the caller checks."""
    _need(_storable(data), "The request has a character that cannot be stored.")
    _only_keys(data, ("confirm_repo_id", "visibility", "license", "attestation"), "The request")
    name = data.get("confirm_repo_id")
    _need(isinstance(name, str), "confirm_repo_id must be the name of the repository, exactly.")
    visibility = data.get("visibility")
    _need(visibility in (licenses.GATED, licenses.PUBLIC), "visibility must be gated or public.")
    license_id = data.get("license")
    _need(
        isinstance(license_id, str) and license_id in licenses.EXPORT_LICENSES,
        "license must be one of: %s." % ", ".join(licenses.EXPORT_LICENSES),
    )
    confirmed = data.get("attestation")
    _need(confirmed is not None, "attestation: confirm the statement as it is shown.")
    _only_keys(confirmed, ("text_version", "text"), "attestation")
    _need(
        type(confirmed.get("text_version")) is int
        and confirmed["text_version"] == version
        and confirmed.get("text") == statement,
        "attestation: the statement to confirm is not the current one: read it again.",
    )
    return {"confirm_repo_id": name, "visibility": visibility, "license": license_id}


def _id(data, key):
    value = data.get(key)
    _need(value is None or (type(value) is int and 0 < value < 2 ** 31), "%s must be an id." % key)
    return value


def exclusion_request(data):
    """``{user_id, reason, organization_id, project_id}``; the view checks who and what the ids may be, and that only a
    superuser names an organisation or a project."""
    _need(_storable(data), "The request has a character that cannot be stored.")
    _only_keys(data, ("user_id", "reason", "organization_id", "project_id"), "The request")
    cleaned = {key: _id(data, key) for key in ("user_id", "organization_id", "project_id")}
    _need(cleaned["user_id"] is not None, "user_id must be the id of a user.")
    reason = data.get("reason", "")
    _need(
        isinstance(reason, str) and len(reason) <= MAX_REASON,
        "reason must be text of at most %d characters." % MAX_REASON,
    )
    return dict(cleaned, reason=reason)
