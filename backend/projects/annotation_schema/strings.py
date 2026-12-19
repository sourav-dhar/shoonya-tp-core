"""The rules every owner-written text must pass (design spec B.3).

Owner strings only ever become XML attribute values in the generated label config. Label Studio 1.4.0 then
(a) substitutes ``$name`` with task data inside labels, (b) turns an attribute that is exactly ``true`` or ``false``
into a boolean, which blanks the whole form, (c) displays whatever is left, so look-alike and invisible characters
spoof labels. The rules below refuse all of that early, with a message that names the JSON path, before anything
is generated. The wave 5 policy (``projects/label_config_policy.py``) stays the second line: its pattern is imported,
not copied, so the two cannot drift.

Pure Python 3.7 (``unicodedata`` there is Unicode 11: a character assigned later counts as unassigned and is refused
with the message "not supported by this server").
"""

import unicodedata
from functools import lru_cache

from projects.label_config_policy import _DANGEROUS_VALUE as POLICY_PATTERN

from .errors import ProblemCollector

#: bidi controls (label spoofing): LRM, RLM, ALM, the embeddings and overrides, the isolates
BIDI_CONTROLS = frozenset(
    ["\u200e", "\u200f", "\u061c"]
    + [chr(code) for code in range(0x202A, 0x202F)]
    + [chr(code) for code in range(0x2066, 0x206A)]
)
#: the only invisible format characters allowed: Bengali-script conjuncts and Indic shaping need them
JOINERS = frozenset(["\u200c", "\u200d"])
#: more combining marks in a row than any script needs is a flood (display trick), not text
MAX_COMBINING_RUN = 8
#: a string longer than this many times the limit is refused before it is normalised (NFC never makes a string
#: longer, and a canonical decomposition has at most four code points)
RAW_LENGTH_FACTOR = 4

#: the refusal codes and what each one means (``check_owner_string`` returns the first one that applies)
REFUSALS = {
    "wrong_type": "the value is not text",
    "too_long": "more characters than the slot allows (counted in code points after NFC)",
    "too_short": "fewer characters than the slot needs",
    "edge_space": "starts or ends with a space or a line break",
    "line_break": "a line break or tab in a slot that is one line",
    "control_character": "C0 or C1 control characters (including carriage return)",
    "surrogate": "a lone surrogate",
    "private_use": "a private-use code point",
    "unassigned": "an unassigned code point or a noncharacter",
    "bidi_control": "a bidi control (LRM, RLM, ALM, embeddings, overrides, isolates)",
    "format_character": "any other invisible format character (only ZWJ and ZWNJ are allowed)",
    "line_separator": "U+2028 or U+2029",
    "unusual_space": "a space other than the ordinary one",
    "dollar": "a dollar sign (Label Studio substitutes $name with task data)",
    "markup": "an angle bracket",
    "combining_flood": "a long run of combining marks",
    "boolean_word": "exactly true or false (Label Studio turns the attribute into a boolean)",
    "policy": "a pattern the label-config policy refuses (script and style addresses)",
}

_MESSAGES = {
    "wrong_type": "This must be text.",
    "edge_space": "This text must not start or end with a space or a line break.",
    "line_break": "This text must be on one line: line breaks and tabs are not allowed here.",
    "control_character": "This text contains a control character, which is not allowed.",
    "surrogate": "This text contains a broken character (a lone surrogate).",
    "private_use": "This text contains a private-use character, which is not allowed.",
    "unassigned": "This text contains a character that is not supported by this server.",
    "bidi_control": "This text contains a text-direction control character, which is not allowed.",
    "format_character": (
        "This text contains an invisible formatting character that is not allowed "
        "(only the joiners that Bengali and similar scripts need are)."
    ),
    "line_separator": "This text contains a line or paragraph separator, which is not allowed.",
    "unusual_space": "This text contains a special space character; use an ordinary space.",
    "dollar": "The dollar sign is not allowed: Label Studio would replace it with data from the task.",
    "markup": "Angle brackets (the less-than and greater-than signs) are not allowed.",
    "combining_flood": "This text has too many combining marks in a row.",
    "boolean_word": (
        "This text must not be only the word true or only the word false: Label Studio would read it as a "
        "switch and the form would not show. Add another word."
    ),
    "policy": "This text contains a pattern that is not allowed (a script or style address).",
}


@lru_cache(maxsize=8192)
def _category(character):
    return unicodedata.category(character)


def _classify(character, allow_newlines):
    """The refusal code of one character, or None when it is allowed."""
    if character == " ":
        return None
    if character in "\n\t":
        return None if allow_newlines else "line_break"
    if character == "$":
        return "dollar"
    if character in "<>":
        return "markup"
    if character < "\x80":
        return "control_character" if character < " " or character == "\x7f" else None
    category = _category(character)
    if category == "Cc":
        return "control_character"
    if category == "Cs":
        return "surrogate"
    if category == "Co":
        return "private_use"
    if category == "Cn":
        return "unassigned"
    if category == "Cf":
        if character in BIDI_CONTROLS:
            return "bidi_control"
        return None if character in JOINERS else "format_character"
    if category in ("Zl", "Zp"):
        return "line_separator"
    if category == "Zs":
        return "unusual_space"
    return None


def _has_combining_flood(value, unique):
    marks = {character for character in unique if _category(character)[0] == "M"}
    if not marks:
        return False
    run = 0
    for character in value:
        if character in marks:
            run += 1
            if run > MAX_COMBINING_RUN:
                return True
        else:
            run = 0
    return False


def _squash(value):
    """The string with everything a URL parser or a reader ignores inside a scheme taken out."""
    return "".join(value.split()).replace("\u200c", "").replace("\u200d", "")


def check_owner_string(
    value, path, max_len, allow_newlines=False, min_len=0, problems=None
):
    """Returns ``value`` in NFC when every rule of design spec B.3 holds.

    Without ``problems`` a failure raises ``SchemaError`` (one problem). With a ``ProblemCollector`` the problem is
    recorded under ``path`` and None is returned, so a caller can go on and collect the other problems of a schema.
    One problem per value: the first rule that applies, in this order: type, length, edge spaces, characters (in
    reading order), true/false, script and style patterns. Messages never contain the value.
    """
    collector = problems if problems is not None else ProblemCollector()
    text, code, message = _check(value, max_len, allow_newlines, min_len)
    if code is None:
        return text
    collector.add(path, code, message)
    if problems is None:
        collector.raise_if_any()
    return None


def _check(value, max_len, allow_newlines, min_len):
    """``(nfc_text, None, None)`` when the value is fine, else ``(None, code, message)``."""
    if type(value) is not str:
        return None, "wrong_type", _MESSAGES["wrong_type"]
    too_long = (
        None,
        "too_long",
        f"This text is too long: at most {max_len} characters are allowed.",
    )
    if len(value) > RAW_LENGTH_FACTOR * max_len:
        return too_long
    text = unicodedata.normalize("NFC", value)
    if len(text) > max_len:
        return too_long
    if len(text) < min_len:
        if min_len == 1:
            return None, "too_short", "This text must not be empty."
        return None, "too_short", f"This text needs at least {min_len} characters."
    if text != text.strip():
        return None, "edge_space", _MESSAGES["edge_space"]
    unique = set(text)
    bad = {}
    for character in unique:
        code = _classify(character, allow_newlines)
        if code is not None:
            bad[character] = code
    if bad:
        code = bad[min(bad, key=text.index)]
        return None, code, _MESSAGES[code]
    if _has_combining_flood(text, unique):
        return None, "combining_flood", _MESSAGES["combining_flood"]
    if text in ("true", "false"):
        return None, "boolean_word", _MESSAGES["boolean_word"]
    if POLICY_PATTERN.search(text) or POLICY_PATTERN.search(_squash(text)):
        return None, "policy", _MESSAGES["policy"]
    return text, None, None
