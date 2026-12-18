"""Automatic text checks used to pre-screen paragraphs before a human audit.

`audit_text(text, language)` returns a short human-readable summary ("OK" when nothing is suspicious)
that is stored on `TextAudit.auto_flags` and shown to the auditor. It looks for:

* letters from a script that the language is not expected to use (e.g. Latin or Devanagari inside Bengali),
* digits (ASCII, Bengali and other scripts' digits),
* junk: replacement characters, control/private-use/unassigned code points, byte-order marks,
  zero-width spaces, long runs of one symbol, and typical mojibake such as "à¦¬".

Which scripts are acceptable per language is configured in `EXPECTED_SCRIPTS`. The Bengali dialects (Khas Bangla,
Sylheti, ...) are written in Bengali script only. Kokborok is written in both Bengali and Latin script, so both
are allowed; tighten the entry once you standardise on one script.
Languages missing from the table are checked for junk and digits only.
"""
import re
import unicodedata
from collections import Counter

# Unicode script names (the first word of the character name) that are acceptable for each language.
EXPECTED_SCRIPTS = {
    "Bengali": {"BENGALI"},
    "Assamese": {"BENGALI"},
    "Bishnupriya": {"BENGALI"},
    "Khas Bangla": {"BENGALI"},
    "Sylheti": {"BENGALI"},
    "Noakhali": {"BENGALI"},
    "Chittagonian": {"BENGALI"},
    "Cumilla": {"BENGALI"},
    "Mymensingh": {"BENGALI"},
    "Dhakaiya": {"BENGALI"},
    "Kokborok": {"BENGALI", "LATIN"},
    "Chakma": {"CHAKMA"},
    "Mog": {"BENGALI", "MYANMAR"},
    "Mizo": {"LATIN"},
    "Garo": {"LATIN"},
    "Halam": {"LATIN"},
    "Reang": {"LATIN", "BENGALI"},
    "Jamatia": {"LATIN", "BENGALI"},
    "Noatia": {"LATIN", "BENGALI"},
    "Darlong": {"LATIN"},
    "Kuki": {"LATIN"},
    "Orang": {"LATIN", "BENGALI"},
    "Uchai": {"LATIN", "BENGALI"},
    "Manipuri": {"BENGALI", "MEETEI"},
    "Hindi": {"DEVANAGARI"},
    "English": {"LATIN"},
}

# Zero-width joiner/non-joiner are legitimate in Bengali conjuncts (e.g. ক্‌ষ), so they are not junk.
ALLOWED_INVISIBLE = {"‌", "‍"}
SUSPICIOUS_INVISIBLE = {"​", "﻿", "⁠", "­", "‎", "‏"}
MOJIBAKE = re.compile(r"(Ã.|Â.|à¦.|à§.|â€.|ï¿½)")
SYMBOL_RUN = re.compile(r"([^\w\sঀ-৿])\1{3,}")


def _script(ch):
    try:
        return unicodedata.name(ch).split()[0]
    except ValueError:
        return "UNKNOWN"


def audit_text(text, language=None):
    """Return a one-line summary of suspicious content in `text`, or "OK"."""
    if not text or not text.strip():
        return "Empty text"

    findings = []
    expected = EXPECTED_SCRIPTS.get(language)
    foreign, digits, junk = Counter(), Counter(), Counter()

    for ch in text:
        category = unicodedata.category(ch)
        if ch in ALLOWED_INVISIBLE or ch in "\n\t\r ":
            continue
        if ch == "�":
            junk["replacement character (U+FFFD)"] += 1
        elif ch in SUSPICIOUS_INVISIBLE:
            junk[f"invisible character (U+{ord(ch):04X})"] += 1
        elif category == "Cc":
            junk["control character"] += 1
        elif category == "Co":
            junk["private-use glyph"] += 1
        elif category == "Cn":
            junk["unassigned code point"] += 1
        elif category == "Nd":
            digits[_script(ch)] += 1
        elif category.startswith("L") or category.startswith("M"):
            script = _script(ch)
            if expected and script not in expected:
                foreign[script] += 1

    if foreign:
        parts = ", ".join(f"{name.title()} x{n}" for name, n in foreign.most_common(4))
        findings.append(f"Other script: {parts}")
    if digits:
        findings.append(f"Digits: {sum(digits.values())}")
    if junk:
        findings.append("Junk: " + ", ".join(f"{name} x{n}" for name, n in junk.most_common(4)))
    if MOJIBAKE.search(text):
        findings.append("Possible garbled encoding (mojibake)")
    if SYMBOL_RUN.search(text):
        findings.append("Repeated symbol run")

    return "; ".join(findings) if findings else "OK"
