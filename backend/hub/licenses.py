"""Which licence an export may carry and how far it may be published (card P5-1b; design spec D.7, owner decision
D4). Cautious rules in code, not legal advice.

The licence of an export covers what this platform's people made: the labels and the written answers. It never gives
rights over the source texts; each source keeps its own terms, stated next to it in the manifest.

* Every export is private first. ``gated`` and ``public`` are later, separate steps (card P5-3).
* A source whose licence is unknown, "other", or forbids derived work: private only.
* A non-commercial source: a non-commercial licence. A share-alike source: that share-alike licence.
* Texts written by the community (written answers, and rows the owner says their community wrote): gated at most,
  under CC-BY-NC-4.0, until the contributors agree to more.
* Rows that are not from Hugging Face have no known licence: private only, unless the owner says their community
  wrote them.
"""

import re

PRIVATE = "private"
GATED = "gated"
PUBLIC = "public"
VISIBILITIES = (PRIVATE, GATED, PUBLIC)

CC_BY = "cc-by-4.0"
CC_BY_SA = "cc-by-sa-4.0"
CC_BY_NC = "cc-by-nc-4.0"
CC_BY_NC_SA = "cc-by-nc-sa-4.0"
#: what the owner may choose from, the default of decision D4 first
EXPORT_LICENSES = (CC_BY, CC_BY_SA, CC_BY_NC, CC_BY_NC_SA)
COMMUNITY_LICENSE = CC_BY_NC

COVERS = (
    "This licence covers the labels and the written answers only. It gives no rights over the source texts: "
    "each source keeps its own terms."
)

_NON_COMMERCIAL = re.compile(r"(?:^|[-, ])nc(?=$|[-, ])|non-?commercial")

#: source licences (ids of Hugging Face) that leave the choice free; attribution is kept with the source
_OPEN = frozenset(("cc0-1.0", "mit", "apache-2.0", "cc-by-4.0", "odc-by"))
_SHARE_ALIKE = frozenset(("cc-by-sa-4.0", "cc-by-sa-3.0"))


def _for_source(license_id):
    """The export licences one source licence allows."""
    if license_id in _OPEN:
        return EXPORT_LICENSES
    if license_id in _SHARE_ALIKE:
        return (CC_BY_SA,)
    if license_id.startswith("cc-by-nc") and "-nd" not in license_id:
        return (CC_BY_NC_SA,) if "-sa" in license_id else (CC_BY_NC, CC_BY_NC_SA)
    return ()


def terms(web_licenses, own_rows, community_texts, written_rows):
    """What an export of these rows may be: ``{"choices", "default", "visibility", "community_written", "reasons",
    "covers"}``.

    ``web_licenses``: the licences of the sources of the rows from Hugging Face, None where none is known.
    ``own_rows``: how many rows are not from Hugging Face. ``community_texts``: the owner says the community wrote
    those. ``written_rows``: how many rows hold a published written answer."""
    allowed = list(EXPORT_LICENSES)
    reasons = []
    highest = PUBLIC
    known = True

    def keep(only):
        allowed[:] = [license_id for license_id in allowed if license_id in only]

    # one source may name several licences ("a, b"): every one of them applies
    named = set()
    for value in web_licenses:
        parts = [part.strip().lower() for part in (value or "").split(",")]
        named.update(part or "unknown" for part in parts)
    for license_id in sorted(named):
        only = _for_source(license_id)
        if not only:
            known = False
            reasons.append("A source has the licence %s: private only." % license_id)
            continue
        if only != EXPORT_LICENSES:
            reasons.append("A source has the licence %s: only %s." % (license_id, ", ".join(only)))
        keep(only)
    if own_rows and not community_texts:
        known = False
        reasons.append(
            "%d rows are not from Hugging Face and their licence is not known: private only. If your community wrote "
            "these texts, say so." % own_rows
        )
    community_written = bool(written_rows or (own_rows and community_texts))
    if community_written:
        keep((COMMUNITY_LICENSE,))
        highest = GATED
        reasons.append(
            "Texts written by the community go out gated at most, under CC-BY-NC-4.0, until the contributors agree "
            "to more."
        )
    if known and not allowed:
        reasons.append("The licences of the sources and the texts do not allow one licence together: private only.")
    choices = allowed if known else []
    visibility = VISIBILITIES[: VISIBILITIES.index(highest) + 1] if choices else (PRIVATE,)
    return {
        "choices": list(choices),
        "default": choices[0] if choices else None,
        "visibility": list(visibility),
        "community_written": community_written,
        "reasons": reasons,
        "covers": COVERS,
    }


def check(found, license_id, visibility=PRIVATE):
    """``(ok, reasons)``: whether an export with the terms ``found`` may be ``visibility`` under ``license_id``.
    None as the licence means the export states none, which only a private one may."""
    reasons = []
    if visibility not in VISIBILITIES:
        reasons.append("The visibility must be private, gated or public.")
    elif visibility not in found["visibility"]:
        reasons.append("This export cannot be %s." % visibility)
    if license_id is None:
        if visibility != PRIVATE:
            reasons.append("Choose a licence before publishing.")
    elif license_id not in found["choices"]:
        reasons.append(
            "The licence %s cannot be given to this export. Possible: %s."
            % (license_id, ", ".join(found["choices"]) or "none")
        )
    if reasons:
        reasons += [reason for reason in found["reasons"] if reason not in reasons]
    return not reasons, reasons


def card_arguments(found, license_id, web_licenses, own_rows, community_texts):
    """``{"license", "community_texts"}`` for ``hub.card.render_card``. The card states a licence for what was added
    here even on an export that stays private, where ``license_id`` is None: then the one of decision D4.

    ``community_texts`` asks the card for the terms of a gated repository and for CC-BY-NC-4.0. It is so when
    something is community-written, unless some rows without a source were not vouched for: the card would call those
    texts the community's."""
    community = found["community_written"] and not (own_rows and not community_texts)
    if license_id is None:
        non_commercial = any(_NON_COMMERCIAL.search((value or "").lower()) for value in web_licenses)
        license_id = CC_BY_NC if found["community_written"] or non_commercial else CC_BY
    return {"license": COMMUNITY_LICENSE if community else license_id, "community_texts": community}
