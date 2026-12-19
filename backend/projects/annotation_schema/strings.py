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
#: invisible or blank-looking code points that are not in a "format" category, so the category rules miss them
#: (the Default_Ignorable_Code_Point property of the Unicode database, and the Braille blank): combining grapheme
#: joiner, Hangul and Khmer fillers, Mongolian and variation selectors, the blank Braille pattern. The emoji and text
#: selectors U+FE0E and U+FE0F stay allowed (emoji need them); the joiners are in JOINERS.
DEFAULT_IGNORABLE_OTHER = frozenset(
    [0x34F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0]
    + list(range(0x180B, 0x180E))
    + list(range(0xFE00, 0xFE0E))
    + list(range(0xE0100, 0xE01F0))
)
#: letters assigned after Unicode 11.0 (the data of Python 3.7) that the project's languages need. Chakma letter VAA
#: (Unicode 13) is the only one in the Bengali and Chakma blocks; checked against the Unicode 17 data. Emoji and other
#: scripts newer than Unicode 11 stay refused as "not supported by this server".
LATER_LETTERS = frozenset([0x11147])
#: more combining marks in a row than any script needs is a flood (display trick), not text
MAX_COMBINING_RUN = 8
#: the same check on the text before it is normalised (NFC is slow on a flood of marks); NFD text of real scripts
#: has at most a few marks per letter
RAW_COMBINING_RUN = 4 * MAX_COMBINING_RUN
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
    "unassigned": "an unassigned code point or a noncharacter (as Unicode 11 knows them, plus LATER_LETTERS)",
    "bidi_control": "a bidi control (LRM, RLM, ALM, embeddings, overrides, isolates)",
    "format_character": "any other invisible format character, filler or selector (only ZWJ, ZWNJ, U+FE0E, U+FE0F are allowed)",
    "line_separator": "U+2028 or U+2029",
    "unusual_space": "a space other than the ordinary one",
    "dollar": "a dollar sign (Label Studio substitutes $name with task data)",
    "markup": "an angle bracket",
    "combining_flood": "a long run of combining marks (joiners do not end a run)",
    "no_visible_text": "nothing to see: only joiners, marks, selectors",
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
    "unassigned": (
        "This text contains a character that is not supported by this server "
        "(emoji and letters newer than Unicode 11 are not)."
    ),
    "bidi_control": "This text contains a text-direction control character, which is not allowed.",
    "format_character": (
        "This text contains an invisible formatting character that is not allowed "
        "(only the joiners that Bengali and similar scripts need, and the emoji selectors, are)."
    ),
    "line_separator": "This text contains a line or paragraph separator, which is not allowed.",
    "unusual_space": "This text contains a special space character; use an ordinary space.",
    "dollar": "The dollar sign is not allowed: Label Studio would replace it with data from the task.",
    "markup": "Angle brackets (the less-than and greater-than signs) are not allowed.",
    "combining_flood": "This text has too many combining marks in a row.",
    "no_visible_text": (
        "This text must contain at least one visible character (a letter, digit, punctuation mark or symbol)."
    ),
    "boolean_word": (
        "This text must not be only the word true or only the word false: Label Studio would read it as a "
        "switch and the form would not show. Add another word."
    ),
    "policy": "This text contains a pattern that is not allowed (a script or style address).",
}
#: what the wave 5 policy pattern can match, as the owner should see it (ordinary phrases such as "Short URL (link)"
#: or "@ import" are refused too: write them another way)
_POLICY_TOKENS = (
    "javascript:",
    "vbscript:",
    "data:text/html",
    "expression(",
    "url(",
    "@import",
)


def _policy_message(match):
    token = "".join(match.group(0).split()).lower()
    if token in _POLICY_TOKENS:
        return (
            f'This text contains "{token}", which is not allowed in annotation forms, '
            'even in an ordinary phrase; write it another way (for example "web address" instead of "URL (").'
        )
    return _MESSAGES["policy"]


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
    if ord(character) in DEFAULT_IGNORABLE_OTHER:
        return "format_character"
    category = _category(character)
    if category == "Cc":
        return "control_character"
    if category == "Cs":
        return "surrogate"
    if category == "Co":
        return "private_use"
    if category == "Cn":
        return None if ord(character) in LATER_LETTERS else "unassigned"
    if category == "Cf":
        if character in BIDI_CONTROLS:
            return "bidi_control"
        return None if character in JOINERS else "format_character"
    if category in ("Zl", "Zp"):
        return "line_separator"
    if category == "Zs":
        return "unusual_space"
    return None


def _has_combining_flood(value, limit):
    """Whether ``value`` has more than ``limit`` combining marks in a row. A joiner does not end a run (it is
    invisible, so a mark flood can be interleaved with joiners)."""
    marks = {character for character in set(value) if _category(character)[0] == "M"}
    if not marks:
        return False
    run = 0
    for character in value:
        if character in marks:
            run += 1
            if run > limit:
                return True
        elif character not in JOINERS:
            run = 0
    return False


def _is_visible(character):
    return ord(character) in LATER_LETTERS or _category(character)[0] in "LNPS"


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
    if _has_combining_flood(value, RAW_COMBINING_RUN):
        return None, "combining_flood", _MESSAGES["combining_flood"]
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
    if text and not any(_is_visible(character) for character in unique):
        return None, "no_visible_text", _MESSAGES["no_visible_text"]
    if _has_combining_flood(text, MAX_COMBINING_RUN):
        return None, "combining_flood", _MESSAGES["combining_flood"]
    if text in ("true", "false"):
        return None, "boolean_word", _MESSAGES["boolean_word"]
    # compatibility look-alikes (fullwidth and small forms) of what is forbidden: fold them and look again
    compatible = unicodedata.normalize("NFKC", text)
    folded = [] if compatible == text else [compatible]
    if "$" in compatible and compatible != text:
        return None, "dollar", _MESSAGES["dollar"]
    if ("<" in compatible or ">" in compatible) and compatible != text:
        return None, "markup", _MESSAGES["markup"]
    for candidate in [text, _squash(text)] + folded + [_squash(c) for c in folded]:
        match = POLICY_PATTERN.search(candidate)
        if match:
            return None, "policy", _policy_message(match)
    return text, None, None
