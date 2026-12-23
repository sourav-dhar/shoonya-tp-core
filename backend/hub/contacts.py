"""Finding and removing e-mail addresses and phone numbers in texts that are about to be published (card P5-1a,
design spec D.5).

The search runs on a folded copy of the text (full width forms made plain, digits of every script made 0-9, invisible
characters dropped), and the replacement is made in the text as it is, so nothing else in it changes.

Found:

* e-mail addresses, also with Bengali letters, and written as ``name [at] site [dot] com``, ``name(at)site.com``,
  ``name @ site . com``, ``name%40site.com``, or ``name at gmail dot com`` (without brackets only for the large mail
  providers);
* Indian mobile numbers and landlines with their area code, Bangladeshi numbers, and numbers of other countries
  written with ``+`` or ``00``; with spaces, dots, hyphens, brackets or underscores between the digits.

It is a filter, not a guarantee: ``CANNOT_CATCH`` says what stays. Where it cannot tell a phone number from another
long number it removes it.

Pure Python 3.7, no Django.
"""

import re
import unicodedata

EMAIL = "email"
PHONE = "phone"
MARKS = {EMAIL: "<EMAIL>", PHONE: "<PHONE>"}

#: what this filter does not find; written into the manifest of every export
CANNOT_CATCH = (
    "numbers or addresses spelled out in words, in any language",
    "digits replaced by look-alikes, such as the letter O for zero",
    "phone numbers without an area code (a local number of six to eight digits)",
    "a number of another country written without + or 00",
    "addresses written as 'name at site dot com' without brackets, unless the site is a large mail provider",
    "a person's name, a postal address, a date of birth, an identity or account number",
    "a social media handle or a web address that identifies a person",
    "anything inside a linked image, file or web page",
    "a contact split across two fields or two lines",
)

_INVISIBLE = frozenset(
    "\u00ad\u200b\u200c\u200d\u200e\u200f\u2060\ufeff"
    "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
)
_DASHES = frozenset("\u2010\u2011\u2012\u2013\u2014\u2212")

# ---- e-mail ----

_BENGALI = "\u0980-\u09ff"
_LOCAL = r"(?:[A-Za-z0-9._%+'\-\u00c0-\u024f]{1,64}|[" + _BENGALI + r"0-9._+\-]{1,64})"
_LABEL = r"(?:[A-Za-z0-9\-\u00c0-\u024f]{1,63}|[" + _BENGALI + r"0-9\-]{1,63})"
_TLD = r"(?:xn--[A-Za-z0-9\-]{2,59}|[A-Za-z]{2,24}|[" + _BENGALI + r"]{2,24})"
#: a top level domain that is accepted also where the address is written loosely (with spaces or words)
_KNOWN_TLD = (
    r"(?:com|in|org|net|bd|co|edu|gov|info|io|me|ai|biz|xyz|uk|us"
    "|\u09ac\u09be\u0982\u09b2\u09be|\u09ad\u09be\u09b0\u09a4)(?![A-Za-z0-9])"
)
_PROVIDERS = r"(?:gmail|yahoo|ymail|hotmail|outlook|live|rediffmail|icloud|proton|protonmail|aol)"
# "at" and "dot" as words, in English and as Bengali writes them
_AT_WORD = "(?:at|\u0985\u09cd\u09af\u09be\u099f|\u098f\u099f)"
_DOT_WORD = "(?:dot|\u09a1\u099f)"
_AT_BRACKETED = r"\s?[\[\(\{<]\s?(?:" + _AT_WORD + r"|@)\s?[\]\)\}>]\s?"
_DOT_BRACKETED = r"\s?[\[\(\{<]\s?(?:" + _DOT_WORD + r"|\.)\s?[\]\)\}>]\s?"
_DOT_LOOSE = r"(?:" + _DOT_BRACKETED + r"|\s{1,3}" + _DOT_WORD + r"\s{1,3}|\s{0,2}\.\s{0,2})"

_EMAILS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        # as addresses are written
        _LOCAL + r"(?:@|%40|&#64;)(?:" + _LABEL + r"\.){1,8}" + _TLD,
        # with spaces around the at sign or the dots: only before a known ending
        _LOCAL + r"\s{0,3}@\s{1,3}(?:" + _LABEL + _DOT_LOOSE + r"){1,4}" + _KNOWN_TLD,
        _LOCAL + r"\s{1,3}@(?:" + _LABEL + r"\.){1,4}" + _KNOWN_TLD + r"(?<!\.me)",
        _LOCAL + r"@(?:" + _LABEL + _DOT_LOOSE + r"){1,4}" + _KNOWN_TLD,
        # (at) and [dot]
        _LOCAL + _AT_BRACKETED + r"(?:" + _LABEL + _DOT_LOOSE + r"){1,4}" + _TLD,
        # in words, for the large providers only: "look at the dot com boom" is not an address
        _LOCAL + r"\s{1,3}" + _AT_WORD + r"\s{1,3}" + _PROVIDERS + r"(?:" + _DOT_LOOSE + _KNOWN_TLD + r"){1,3}",
    )
)
#: every address holds one of these: a text without them is not searched
_EMAIL_HINT = re.compile("@|%40|&#64;|" + _AT_WORD, re.IGNORECASE)

# ---- phone numbers ----

_DIGITS = re.compile("[0-9]+")
#: what may stand between the groups of digits of one number
_SEPARATOR = re.compile(r"[ \t\u00a0.\-()_*\u00b7\u2022]{1,3}")
_LONGEST = 17  # digits: "00" and the fifteen of E.164
#: dates and decimal fractions below one: not searched, so that neighbouring ones do not add up to a number
_NOT_PHONES = re.compile(
    r"(?<![0-9])(?:(?:19|20)[0-9]{2}([\-./])[0-9]{1,2}\1[0-9]{1,2}|[0-9]{1,2}([\-./])[0-9]{1,2}\2(?:19|20)[0-9]{2})(?![0-9])"
    r"|(?<![0-9.])0\.[0-9]+(?!\.?[0-9])"
)


def _is_phone(groups, plus):
    """Whether consecutive groups of digits are a phone number. ``plus``: ``+`` stands before them."""
    digits = "".join(groups)
    length = len(digits)
    if plus:
        # the two home countries have one length each, so that a following number is not taken in
        if digits.startswith("91"):
            return length == 12
        if digits.startswith("880"):
            return 11 <= length <= 13
        return 8 <= length <= 15 and digits[0] != "0"
    if digits.startswith("00"):
        return 11 <= length <= _LONGEST
    if length == 10 and digits[0] in "6789":
        return True  # India, mobile
    if length == 11 and digits[0] == "0" and digits[1] != "0":
        return True  # India with the trunk 0 (mobile or area code and number); Bangladesh mobile
    if length == 12 and digits.startswith("91") and digits[2] in "6789":
        return True
    if length == 13 and digits.startswith("8801"):
        return True
    # Bangladesh landline: an area code written apart from the number
    return (
        9 <= length <= 10
        and len(groups) in (2, 3)
        and 2 <= len(groups[0]) <= 5
        and len(groups[-1]) >= 4
        and digits[0] == "0"
        and digits[1] != "0"
    )


def _chains(folded):
    """Runs of digit groups that may belong to one number, as lists of ``(start, end)``."""
    chain = []
    for match in _DIGITS.finditer(folded):
        if chain and not _SEPARATOR.fullmatch(folded, chain[-1][1], match.start()):
            yield chain
            chain = []
        chain.append(match.span())
    if chain:
        yield chain


def _prefix(folded, start):
    """``(where the number starts, whether it has a +)`` for the digit group at ``start``: a ``+`` and an opening
    bracket belong to the number."""
    at = start
    if at and folded[at - 1] == "(":
        at -= 1
    before = folded[max(at - 2, 0) : at].rstrip(" ")
    if before.endswith("+"):
        at = folded.rindex("+", 0, at)
        plus = True
    else:
        plus = False
    if at and folded[at - 1] == "(":
        at -= 1
    return at, plus


def _phones(folded):
    folded = _NOT_PHONES.sub(lambda m: "x" * len(m.group()), folded)
    for chain in _chains(folded):
        first = 0
        while first < len(chain):
            start = chain[first][0]
            # the middle of a dotted number (0.9876543210, 1.2.3.4) is not the start of a phone number
            if first and folded[chain[first - 1][1] : start] == ".":
                first += 1
                continue
            at, plus = _prefix(folded, start)
            groups, length, best = [], 0, None
            for last in range(first, len(chain)):
                groups.append(folded[chain[last][0] : chain[last][1]])
                length += len(groups[-1])
                if length > _LONGEST:
                    break
                if _is_phone(groups, plus):
                    best = last
            if best is None:
                first += 1
                continue
            yield at, chain[best][1]
            first = best + 1


# ---- the folded copy ----


def _fold(text):
    """``(folded, origin)``: the text as it is searched, and for each of its characters the index in ``text``."""
    if text.isdigit() and all("0" <= c <= "9" for c in text):
        return text, range(len(text))
    folded, origin = [], []
    for index, char in enumerate(text):
        if char in _INVISIBLE:
            continue
        for piece in unicodedata.normalize("NFKC", char) if char > "\x7f" else char:
            if piece > "\x7f":
                digit = unicodedata.decimal(piece, None)
                if digit is not None:
                    piece = str(digit)
                elif piece in _DASHES:
                    piece = "-"
            folded.append(piece)
            origin.append(index)
    return "".join(folded), origin


def replacements(text):
    """``[(start, end, kind)]``: what is to be replaced in ``text``, in order, none overlapping another."""
    folded, origin = _fold(text)
    found = []
    if _EMAIL_HINT.search(folded):
        for pattern in _EMAILS:
            found.extend((m.start(), m.end(), EMAIL) for m in pattern.finditer(folded))
    found.extend((start, end, PHONE) for start, end in _phones(folded))
    return joined([(origin[start], origin[end - 1] + 1, kind) for start, end, kind in found])


def joined(spans):
    """The spans in order, those that overlap made one (an e-mail address wins over a number inside it)."""
    result = []
    for start, end, kind in sorted(spans):
        if result and start < result[-1][1]:
            last_start, last_end, last_kind = result[-1]
            kind = EMAIL if EMAIL in (kind, last_kind) else kind
            result[-1] = (last_start, max(end, last_end), kind)
        else:
            result.append((start, end, kind))
    return result


def apply(text, replaced):
    """``text`` with every span of ``replaced`` (from ``replacements``) written as its mark."""
    pieces, at = [], 0
    for start, end, kind in replaced:
        pieces.append(text[at:start])
        pieces.append(MARKS[kind])
        at = end
    pieces.append(text[at:])
    return "".join(pieces)


def moved(start, end, replaced):
    """Where the piece ``[start, end)`` of a text is after ``apply``. A piece that begins or ends inside something
    replaced takes in the whole mark."""
    new_start, new_end = start, end
    shift = 0
    for low, high, kind in replaced:
        length = len(MARKS[kind])
        if low <= start < high:
            new_start = low + shift
        elif high <= start:
            new_start = start + shift + length - (high - low)
        if low < end <= high:
            new_end = low + shift + length
        elif high < end:
            new_end = end + shift + length - (high - low)
        shift += length - (high - low)
    return new_start, new_end


def counts(replaced):
    found = {EMAIL: 0, PHONE: 0}
    for _, _, kind in replaced:
        found[kind] += 1
    return found


def scrub(text):
    """``(text without the contacts, {"email": n, "phone": n})``."""
    replaced = replacements(text)
    return apply(text, replaced), counts(replaced)
