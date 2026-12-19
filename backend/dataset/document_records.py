"""Rules for the generic document record (design spec B.1): column keys, cell cleaning, hashes.

Pure Python: nothing here imports Django (a test enforces it), so the same rules can run in the import worker and
be tested without a database. The model (``dataset.models.DocumentRecord``), the upload resource and the copy job
call these functions; they are the one place that says what a record may hold.

* ``fields_json`` is a flat object ``key -> string / number / bool / null``. Keys match ``KEY_PATTERN``, there are
  at most ``MAX_KEYS`` of them, a string has at most ``MAX_CELL_CHARS`` characters (code points) and the whole object
  at most ``MAX_ROW_BYTES`` bytes of UTF-8 JSON.
* ``content_hash`` finds exact duplicates (SHA-256 of the primary text after NFC and whitespace collapse).
* ``simhash64`` finds near duplicates (SimHash of character 5-grams); ``bands`` and ``hamming`` look them up.
"""

import datetime
import hashlib
import json
import math
import re
import unicodedata
from collections import Counter

MAX_KEYS = 64
MAX_KEY_LENGTH = 64
MAX_CELL_CHARS = 100000
MAX_ROW_BYTES = 512 * 1024
KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

#: only this many characters of a text go into its SimHash: it is what a person reads first, and the cost is
#: linear in the number of different 5-grams (about 20,000 at most)
SIMHASH_MAX_CHARS = 20000
SHINGLE = 5

_MASK = (1 << 64) - 1
_SURROGATES = re.compile("[\ud800-\udfff]")
#: bidirectional embeddings, overrides and isolates: noted, never removed (a joiner or a mark is not one of them)
_BIDI_CONTROLS = re.compile("[\\u202a-\\u202e\\u2066-\\u2069]")
REPLACEMENT = "\ufffd"


class RecordTooLarge(ValueError):
    """A row has too many columns or is too big. The message names numbers, never a cell's content."""


# ---- keys ----


def slug_key(name):
    """A valid ``fields_json`` key for a column title: ``Lang Score`` -> ``lang_score``, ``=cmd`` -> ``cmd``.

    Accents are folded, every other run of characters becomes one underscore; a title with nothing usable (for
    example one written in Bengali script) is ``col``, and a digit start gets ``c_`` in front.
    """
    text = unicodedata.normalize("NFKD", str(name)).lower()
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"[^a-z0-9]+", "_", text).strip("_")
    if not text:
        return "col"
    if not text[0].isalpha():
        text = "c_" + text
    return text[:MAX_KEY_LENGTH].rstrip("_") or "col"


def slug_keys(names):
    """``slug_key`` of every name, made unique within the list with ``_2``, ``_3``... in order."""
    used = set()
    keys = []
    for name in names:
        base = slug_key(name)
        key = base
        number = 2
        while key in used:
            suffix = "_%d" % number
            key = base[: MAX_KEY_LENGTH - len(suffix)].rstrip("_") + suffix
            number += 1
        used.add(key)
        keys.append(key)
    return keys


# ---- cells ----


def clean_cell(value):
    """``(value, flags)``: the value as it may be stored in ``fields_json`` and what was done to it.

    Numbers, booleans and ``None`` pass unchanged (a number JSON cannot hold, ``nan`` or ``inf``, becomes ``None``).
    Lists and objects become compact JSON text; dates, bytes and anything else become text. In every string NUL
    and lone surrogates become U+FFFD (one for one) and the text is cut at ``MAX_CELL_CHARS`` characters.
    ``flags`` is a sorted tuple of ``json``, ``converted``, ``nul``, ``surrogate``, ``truncated``, ``non_finite`` and
    ``bidi_control`` (a bidirectional control character is noted but kept: it can make text look different from what
    it is, and the owner may want to look at the cell; zero-width joiners stay unflagged, Bengali needs them).
    """
    flags = set()
    if value is None or isinstance(value, (bool, int)):
        return value, ()
    if isinstance(value, float):
        if not math.isfinite(value):
            return None, ("non_finite",)
        return value, ()
    if isinstance(value, str):
        text = value
    elif isinstance(value, (dict, list, tuple)):
        try:
            text = json.dumps(
                value,
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
                default=str,
            )
        except (TypeError, ValueError, RecursionError):
            text = str(value)
        flags.add("json")
    elif isinstance(value, (datetime.datetime, datetime.date)):
        text = value.isoformat()
        flags.add("converted")
    elif isinstance(value, (bytes, bytearray)):
        text = bytes(value).decode("utf-8", "replace")
        flags.add("converted")
    else:
        text = str(value)
        flags.add("converted")
    if "\x00" in text:
        text = text.replace("\x00", REPLACEMENT)
        flags.add("nul")
    if _SURROGATES.search(text):
        text = _SURROGATES.sub(REPLACEMENT, text)
        flags.add("surrogate")
    if _BIDI_CONTROLS.search(text):
        flags.add("bidi_control")
    if len(text) > MAX_CELL_CHARS:
        text = text[:MAX_CELL_CHARS]
        flags.add("truncated")
    return text, tuple(sorted(flags))


def row_bytes(fields):
    """Size of ``fields`` as UTF-8 JSON, the number the 512 KB limit counts."""
    return len(
        json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8", "surrogatepass"
        )
    )


def pack_fields(pairs):
    """``(fields, cleaned)`` for ``(column title, cell)`` pairs: slugged unique keys, cleaned values.

    ``cleaned`` maps a key to the list of flags ``clean_cell`` raised for it (empty when nothing was changed).
    Raises ``RecordTooLarge`` for more than ``MAX_KEYS`` columns or more than ``MAX_ROW_BYTES`` bytes.
    """
    pairs = list(pairs)
    if len(pairs) > MAX_KEYS:
        raise RecordTooLarge(
            "A record can have at most %d columns; this row has %d."
            % (MAX_KEYS, len(pairs))
        )
    keys = slug_keys(name for name, _ in pairs)
    fields = {}
    cleaned = {}
    for key, (_, value) in zip(keys, pairs):
        value, flags = clean_cell(value)
        fields[key] = value
        if flags:
            cleaned[key] = list(flags)
    size = row_bytes(fields)
    if size > MAX_ROW_BYTES:
        raise RecordTooLarge(
            "A record can hold at most %d KB of text in total; this row has %d KB."
            % (MAX_ROW_BYTES // 1024, (size + 1023) // 1024)
        )
    return fields, cleaned


def fields_problems(value):
    """Why ``value`` may not be stored as ``fields_json`` (a list of plain sentences, empty when it may)."""
    if not isinstance(value, dict):
        return ["fields_json must be an object of column names and values."]
    problems = []
    if len(value) > MAX_KEYS:
        problems.append(
            "fields_json can have at most %d keys; this one has %d."
            % (MAX_KEYS, len(value))
        )
    for key, cell in value.items():
        if not isinstance(key, str) or not KEY_PATTERN.match(key):
            problems.append(
                "A key of fields_json is not valid (a lower-case letter, then letters, digits or _; at most 64 characters)."
            )
            continue
        if cell is None or isinstance(cell, (bool, int)):
            continue
        if isinstance(cell, float):
            if not math.isfinite(cell):
                problems.append("The value of '%s' is not a finite number." % key)
            continue
        if not isinstance(cell, str):
            problems.append(
                "The value of '%s' must be text, a number, true, false or null." % key
            )
            continue
        if len(cell) > MAX_CELL_CHARS:
            problems.append(
                "The value of '%s' is longer than %d characters."
                % (key, MAX_CELL_CHARS)
            )
        if "\x00" in cell or _SURROGATES.search(cell):
            problems.append(
                "The value of '%s' holds a NUL or an unpaired surrogate." % key
            )
    if not problems and row_bytes(value) > MAX_ROW_BYTES:
        problems.append("fields_json is larger than %d KB." % (MAX_ROW_BYTES // 1024))
    return problems[:10]


# ---- hashes ----


def normalise_for_hash(text):
    """NFC, then every run of white space (also no-break and em spaces) becomes one space; no zero-width joiner or
    other format character is dropped, because they change what a Bengali or Chakma word is.
    """
    return " ".join(unicodedata.normalize("NFC", str(text)).split())


def primary_text(fields):
    """The record's main text: ``fields["text"]`` when that is a string, else ``None``."""
    text = fields.get("text") if isinstance(fields, dict) else None
    return text if isinstance(text, str) else None


def content_hash(fields):
    """SHA-256 (hex) of the normalised primary text; without one, of the canonical JSON of all fields."""
    text = primary_text(fields)
    if text is not None:
        data = normalise_for_hash(text)
    else:
        data = json.dumps(
            fields, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        )
    return hashlib.sha256(data.encode("utf-8", "surrogatepass")).hexdigest()


def copy_source_key(target_pk, source_pk, item_pk):
    """The ``source_key`` of a record made by the copy job: the same item copied into the same dataset twice has
    the same key, so a repeated job cannot duplicate it."""
    return hashlib.sha256(
        ("copy:%d:%d:%d" % (target_pk, source_pk, item_pk)).encode("ascii")
    ).hexdigest()


def simhash64(text):
    """64-bit SimHash of the character 5-grams of ``text`` as a signed integer (for a ``BigIntegerField``), or
    ``None`` when the text has no characters other than white space.

    Near-identical texts differ in few bits (``hamming``). A text shorter than five characters is one shingle.
    """
    import numpy as np

    text = normalise_for_hash(text)[:SIMHASH_MAX_CHARS]
    if not text:
        return None
    count = max(1, len(text) - SHINGLE + 1)
    grams = Counter(text[i : i + SHINGLE] for i in range(count))
    hashes = np.fromiter(
        (
            int.from_bytes(
                hashlib.blake2b(
                    gram.encode("utf-8", "surrogatepass"), digest_size=8
                ).digest(),
                "big",
            )
            for gram in grams
        ),
        dtype=np.uint64,
        count=len(grams),
    )
    weights = np.fromiter(grams.values(), dtype=np.int64, count=len(grams))
    bits = ((hashes[:, None] >> np.arange(64, dtype=np.uint64)) & np.uint64(1)).astype(
        np.int64
    )
    totals = ((bits * 2 - 1) * weights[:, None]).sum(axis=0)
    value = 0
    for bit in range(64):
        if totals[bit] > 0:
            value |= 1 << bit
    return value - (1 << 64) if value >= (1 << 63) else value


def hamming(first, second):
    """Number of bits in which two 64-bit values (signed or not) differ."""
    return bin((first ^ second) & _MASK).count("1")


def bands(value):
    """Four 16-bit bands of a 64-bit value, high to low. Two values at most three bits apart share at least one
    band (four bands, three differing bits), so a lookup by band finds every near duplicate.
    """
    unsigned = value & _MASK
    return tuple((unsigned >> shift) & 0xFFFF for shift in (48, 32, 16, 0))
