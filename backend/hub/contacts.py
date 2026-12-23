"""Finding and removing e-mail addresses and phone numbers in texts that are about to be published (card P5-1a,
design spec D.5).

The search runs on a folded copy of the text (full width forms made plain, digits of every script made 0-9, invisible
characters dropped), and the replacement is made in the text as it is, so nothing else in it changes.

Found:

* e-mail addresses (also with Bengali or Devanagari letters, or a quoted name), UPI payment ids, and addresses
  written as ``name [at] site [dot] com``, ``name(at)site.com``,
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
    "phone numbers written in unusual groups, such as 98 765 43210",
    "payment ids whose handle is not one of the common ones",
    "addresses in a script other than Latin, Bengali and Devanagari",
    "encoded forms other than %40, %20, %2B and &#64;",
    "numbers with words or unexpected characters between the digits, or with a comma and a space",
)

#: characters that show nothing and are not "format" characters, and the mark that makes a digit an emoji "key"
_INVISIBLE = frozenset("\u034f\u115f\u1160\u180e\u20e3\u2800\u3164\uffa0")
_DASHES = frozenset("\u2010\u2011\u2012\u2013\u2014\u2212")

# ---- e-mail ----

_BENGALI = "\u0980-\u09ff"
# without the danda (U+0964, U+0965), which ends Bengali and Hindi sentences
_DEVANAGARI = "\u0900-\u0963\u0966-\u097f"
_INDIC = _BENGALI + _DEVANAGARI
# one class for both scripts: a name written half in each is taken whole
_LOCAL = r"[A-Za-z0-9._%+'\-\u00c0-\u024f" + _INDIC + r"]{1,64}"
_LABEL = r"(?:[A-Za-z0-9\-\u00c0-\u024f]{1,63}|[" + _INDIC + r"0-9\-]{1,63})"
_TLD = r"(?:xn--[A-Za-z0-9\-]{2,59}|[A-Za-z]{2,24}|[" + _INDIC + r"]{2,24})"
#: a top level domain that is accepted also where the address is written loosely (with spaces or words)
_KNOWN_TLD = (
    r"(?:com|in|org|net|bd|co|edu|gov|info|io|me|ai|biz|xyz|uk|us"
    "|\u09ac\u09be\u0982\u09b2\u09be|\u09ad\u09be\u09b0\u09a4|\u092d\u093e\u0930\u0924)(?![A-Za-z0-9])"
)
_PROVIDERS = r"(?:gmail|yahoo|ymail|hotmail|outlook|live|rediffmail|icloud|proton|protonmail|aol)"
#: the common handles of UPI payment ids (name@okaxis), which hold a name or a phone number
_UPI = (
    r"(?:ok(?:axis|hdfcbank|icici|sbi)|ybl|ibl|axl|paytm|pt(?:yes|axis|hdfc|sbi)|upi|apl|yapl|rapl"
    r"|wa(?:axis|hdfcbank|icici|sbi)|axisbank|icici|sbi|hdfcbank|kotak|indus|pnb|cnrb|boi|barodampay|aubank"
    r"|freecharge|airtel|jio|fbl|idfcbank|idbi|federal|rbl|yesbank|unionbank)"
)
# "at" and "dot" as words, in English and as Bengali writes them
_AT_THE_RATE = r"at\s{1,3}the\s{1,3}rate(?:\s{1,3}of)?"
_AT_WORD = "(?:" + _AT_THE_RATE + "|at|\u0985\u09cd\u09af\u09be\u099f|\u098f\u099f)"
_DOT_WORD = "(?:dot|\u09a1\u099f)"
# in brackets or in quotes
_OPEN = r"\s?[\[\(\{<\"']\s?"
_CLOSE = r"\s?[\]\)\}>\"']\s?"
_AT_BRACKETED = _OPEN + r"(?:" + _AT_WORD + r"|@)" + _CLOSE
_DOT_BRACKETED = _OPEN + r"(?:" + _DOT_WORD + r"|\.)" + _CLOSE
# a full stop with a space on one side only ends a sentence: "@ Taj. In the morning"
_DOT_LOOSE = r"(?:" + _DOT_BRACKETED + r"|\s{1,3}" + _DOT_WORD + r"\s{1,3}|\.|\s{1,2}\.\s{1,2})"

_EMAILS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        # as addresses are written
        _LOCAL + r"(?:@|%40|&#64;)(?:" + _LABEL + r"\.){1,8}" + _TLD,
        r"\"[^\"\n@]{1,64}\"@(?:" + _LABEL + r"\.){1,8}" + _TLD,
        _LOCAL + r"@" + _UPI + r"(?![A-Za-z0-9\-])",
        # underscores for the spaces
        _LOCAL + r"_" + _AT_WORD + r"_" + _PROVIDERS + r"(?:(?:_" + _DOT_WORD + r"_|\.)" + _KNOWN_TLD + r"){1,3}",
        # with spaces around the at sign or the dots: only before a known ending
        _LOCAL + r"\s{0,3}@\s{1,3}(?:" + _LABEL + _DOT_LOOSE + r"){1,4}" + _KNOWN_TLD,
        _LOCAL + r"\s{1,3}@(?:" + _LABEL + r"\.){1,4}" + _KNOWN_TLD + r"(?<!\.me)",
        _LOCAL + r"@(?:" + _LABEL + _DOT_LOOSE + r"){1,4}" + _KNOWN_TLD,
        # (at) and [dot]
        _LOCAL + _AT_BRACKETED + r"(?:" + _LABEL + _DOT_LOOSE + r"){1,4}" + _TLD,
        # a large provider without its ending, or with a comma for the dot
        _LOCAL + r"@" + _PROVIDERS + r"(?:,\s?" + _KNOWN_TLD + r")?(?![A-Za-z0-9\-])",
        # "at the rate" is how the sign is said in India
        _LOCAL + r"\s{1,3}" + _AT_THE_RATE + r"\s{1,3}(?:" + _LABEL + _DOT_LOOSE + r"){1,4}" + _KNOWN_TLD,
        # in words, for the large providers only: "look at the dot com boom" is not an address
        _LOCAL + r"\s{1,3}" + _AT_WORD + r"\s{1,3}" + _PROVIDERS + r"(?:" + _DOT_LOOSE + _KNOWN_TLD + r"){1,3}",
    )
)
#: "logo@2x.png" is a file, not an address
_FILE_NAME = re.compile(r"\.(?:png|jpe?g|gif|svg|webp|bmp|ico|pdf|css|js)$", re.IGNORECASE)
#: every address holds one of these: a text without them is not searched
_EMAIL_HINT = re.compile("@|%40|&#64;|" + _AT_WORD, re.IGNORECASE)

# ---- phone numbers ----

_DIGITS = re.compile("[0-9]+")
#: what may stand between the groups of digits of one number
# a comma only alone: "70000, 80000" is a list
_SEPARATOR = re.compile(r"[ \t\u00a0.\-()_*/~\u00b7\u2022]{1,5}|,")
_LONGEST = 17  # digits: "00" and the fifteen of E.164
#: dates and decimal fractions below one: not searched, so that neighbouring ones do not add up to a number
_NOT_PHONES = re.compile(
    r"(?<![0-9])(?:(?:19|20)[0-9]{2}([\-./])[0-9]{1,2}\1[0-9]{1,2}|[0-9]{1,2}([\-./])[0-9]{1,2}\2(?:19|20)[0-9]{2})(?![0-9])"
    r"|(?<![0-9.])0\.[0-9]+(?!\.?[0-9])"
    # marks and measures (7.5 8.0 8.5)
    r"|(?<![0-9.])[0-9]{1,3}\.[0-9]{1,2}(?!\.?[0-9])"
)
#: how the ten digits of an Indian mobile number are grouped when it is written
_MOBILE_GROUPS = frozenset(
    [(10,), (5, 5), (3, 3, 4), (4, 3, 3), (4, 6), (6, 4), (3, 7), (1,) * 10]
)


def _is_mobile(groups):
    """Ten digits of an Indian mobile number, grouped as one."""
    return tuple(map(len, groups)) in _MOBILE_GROUPS and groups[0][0] in "6789"


def _is_phone(groups, plus):
    """Whether consecutive groups of digits are a phone number. ``plus``: ``+`` stands before them."""
    digits = "".join(groups)
    length = len(digits)
    # three or more groups of two digits are a row of numbers (marks, pages), not one number
    if len(groups) >= 3 and {len(group) for group in groups} == {2}:
        return False
    if plus:
        # the two home countries have one length each, so that a following number is not taken in
        if digits.startswith("91"):
            return length == 12
        if digits.startswith("880"):
            return 11 <= length <= 13
        return 8 <= length <= 15 and digits[0] != "0"
    if digits.startswith("00"):
        return 11 <= length <= _LONGEST
    if _is_mobile(groups):
        return True
    # 91 or the trunk 0 written apart from the mobile number
    if groups[0] in ("91", "0") and len(groups) > 1 and _is_mobile(groups[1:]):
        return True
    if length == 11 and digits[0] == "0" and digits[1] != "0":
        return True  # India with the trunk 0 (mobile or area code and number); Bangladesh mobile
    if length == 12 and len(groups[0]) > 2 and digits.startswith("91") and digits[2] in "6789":
        return True
    if digits.startswith("880"):
        return (length == 13 and digits[3] == "1") or (groups[0] == "880" and 11 <= length <= 13)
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
    before = folded[max(at - 3, 0) : at].rstrip(" ")
    plus = before.endswith("+")
    if plus:
        sign = folded.rindex("+", 0, at)
        # "C++ 11" is a name, not a country code
        plus = not (sign and folded[sign - 1] == "+")
        if plus:
            at = sign
    if at and folded[at - 1] == "(":
        at -= 1
    return at, plus


def _phones(folded):
    """``(start, end)`` of every number. They may overlap: the caller joins them, so that a number which follows
    another is never left half."""
    # a space and a plus as a web address writes them, at the same length
    folded = folded.replace("%20", "   ").replace("%2B", "+  ").replace("%2b", "+  ")
    folded = _NOT_PHONES.sub(lambda m: "x" * len(m.group()), folded)
    for chain in _chains(folded):
        covered = -1  # the last group of a number found
        for first, (start, stop) in enumerate(chain):
            # the middle of a dotted number is not the start of a phone number, unless the group is one by itself
            if (
                first
                and folded[chain[first - 1][1] : start] == "."
                and not _is_phone([folded[start:stop]], False)
            ):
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
            if best is not None and best > covered:
                covered = best
                yield at, chain[best][1]


# ---- the folded copy ----


def _fold(text):
    """``(folded, origin)``: the text as it is searched, and for each of its characters the index in ``text``."""
    if text.isdigit() and all("0" <= c <= "9" for c in text):
        return text, range(len(text))
    folded, origin = [], []
    for index, char in enumerate(text):
        if char > "\x7f" and (
            char in _INVISIBLE
            # format characters (zero width, soft hyphen, direction marks, tags) and variation selectors
            or unicodedata.category(char) == "Cf"
            or "\ufe00" <= char <= "\ufe0f"
            or "\U000e0100" <= char <= "\U000e01ef"
        ):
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
            found.extend(
                (m.start(), m.end(), EMAIL)
                for m in pattern.finditer(folded)
                if not _FILE_NAME.search(m.group())
            )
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
