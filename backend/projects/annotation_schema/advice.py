"""Advice on a handed-in answer of a custom project (card P8-3): copied source, wrong script, very short or long.

``advise(schema, result, task_data, project_language)`` returns ``[{question, code, message}]``. It is advice: the
caller stores the result whatever this says. A message never holds anything a client or a record sent.

Only **publishable text answers** are looked at: the text that becomes part of the dataset (a pre-filled box, or a
question the owner marked). A comment box can be in any language and of any length.

The rules, and when they stay silent:

* ``same_as_source``: the answer is a text of the record, spaces and composition aside, and has letters. A pre-filled
  box left as it was is ordinary and says nothing, unless the form asked for a change (the box is shown on a
  condition) or wants a rewrite of the text that is annotated (required, pre-filled from the primary field). A
  change of only spaces or capitals is a change.
* ``wrong_script``: more than half of the letters are outside the scripts of the language the answer is written in:
  what the record declares (``target_dialect``, ``target_language``), or else the project's target language. The
  record's own language describes its source, so it counts only for a correction of a text that is itself written in
  that language. A language that is not known says nothing, and so does an annotator who says they wrote in Roman or
  mixed script (the ``script`` question of the dialect presets).
* ``very_short``, ``very_long``: less than a third, or more than three times, the length of the text that was
  corrected (the pre-fill) or written from (a ``text`` field; a long document says nothing about an answer's length).

Pure Python, no Django.
"""

import unicodedata

from dataset.text_audit import EXPECTED_SCRIPTS

from .spec import Schema
from .task_data import TRUNCATION_MARKER

#: a text shorter than this (spaces not counted) says little about how long an answer to it should be
REFERENCE_MIN = 20
#: how many times shorter or longer than its reference an answer may be
LENGTH_RATIO = 3

# where advice is stricter or wider than the paragraph audit: Kokborok is written in Roman script (the dialect
# presets say so), and Sylheti also in Syloti Nagri
_SCRIPTS = {
    name.casefold(): (name, scripts) for name, scripts in EXPECTED_SCRIPTS.items()
}
_SCRIPTS["kokborok"] = ("Kokborok", {"LATIN"})
_SCRIPTS["sylheti"] = ("Sylheti", {"BENGALI", "SYLOTI"})

#: the columns of a record that name the language to write in, the more exact one first
_DECLARED = ("target_dialect", "target_language")
#: codes of the ``script`` question with which an annotator says the text is not (only) in the usual script
_OTHER_SCRIPT = ("romanised", "mixed")


def _squash(text):
    return "".join(unicodedata.normalize("NFC", text).split()).casefold()


def _spacing_aside(text):
    """As ``_squash``, but the places of the spaces and the capitals stay: putting them right is a correction."""
    return " ".join(unicodedata.normalize("NFC", text).split())


def _letter_scripts(text):
    """The script of every letter of ``text``: the first word of its Unicode name."""
    return [
        unicodedata.name(char, "UNKNOWN").split()[0]
        for char in text
        if unicodedata.category(char).startswith("L")
    ]


def _mostly_foreign(text, scripts):
    letters = _letter_scripts(text)
    return 2 * sum(letter not in scripts for letter in letters) > len(letters)


def _known(language):
    """``(name, scripts)`` of a language, or None."""
    if not isinstance(language, str):
        return None
    return _SCRIPTS.get(language.strip().casefold())


def _shown(task_data, field):
    value = task_data.get("f_" + field)
    return value if isinstance(value, str) else ""


def _answer_language(schema, question, task_data, project_language):
    """``(name, scripts)`` of the language the answer to ``question`` is written in, or None when nothing says."""
    for wanted in _DECLARED:
        for field in schema.fields:
            if field.type == "metadata" and wanted in (field.name, field.source):
                declared = _shown(task_data, field.name).strip()
                if declared:
                    # a declared language that is not known is not guessed around
                    return _known(declared)
    prefill = ""
    if question.prefill_field is not None:
        prefill = _shown(task_data, question.prefill_field)
    lettered = bool(_letter_scripts(prefill))
    if project_language:
        language = _known(project_language)
        # a corrected text that is itself in another script is not in the project's target language
        if not language or not lettered or not _mostly_foreign(prefill, language[1]):
            return language
    language = _known(task_data.get("language"))
    if language and lettered and not _mostly_foreign(prefill, language[1]):
        return language
    return None


def _copied_field(schema, question, answer, task_data):
    """The title of the record's text that ``answer`` repeats, or None. The pre-fill is judged apart."""
    squashed = _squash(answer)
    for field in schema.fields:
        if (
            field.type != "metadata"
            and field.name != question.prefill_field
            and _squash(_shown(task_data, field.name)) == squashed
        ):
            return field.title
    return None


def _asks_for_a_change(schema, question):
    if question.visible_when is not None:
        return True
    primary = {field.name for field in schema.fields if field.primary}
    return question.required and question.prefill_field in primary


def _reference(schema, question, task_data):
    """The squashed text whose length the answer's is compared with, or ""."""
    name = question.prefill_field
    if name is None:
        name = next(
            (
                f.name
                for f in schema.fields
                if f.name == question.target and f.type == "text"
            ),
            None,
        )
    if name is None:
        return ""
    text = _shown(task_data, name)
    # a cut text has lost its length
    return "" if text.endswith(TRUNCATION_MARKER) else _squash(text)


def _about(schema, question, answer, task_data, project_language, other_script):
    """``(code, reason)`` for one answer."""
    if question.prefill_field is not None:
        prefill = _shown(task_data, question.prefill_field)
        if _spacing_aside(answer) == _spacing_aside(prefill):
            if _asks_for_a_change(schema, question):
                yield "same_as_source", "the text was not changed."
            return
    if _letter_scripts(answer):
        copied = _copied_field(schema, question, answer, task_data)
        if copied is not None:
            yield "same_as_source", f"this is the same as “{copied}”."
            return
    language = _answer_language(schema, question, task_data, project_language)
    if language and not other_script and _mostly_foreign(answer, language[1]):
        yield "wrong_script", (
            f"most of the text is not in the script usual for {language[0]}."
        )
    reference = len(_reference(schema, question, task_data))
    length = len(_squash(answer))
    if reference >= REFERENCE_MIN and length * LENGTH_RATIO < reference:
        yield "very_short", "the text is much shorter than the text it is about."
    elif reference and length > LENGTH_RATIO * max(reference, REFERENCE_MIN):
        yield "very_long", "the text is much longer than the text it is about."


def _text_of(item):
    value = item.get("value")
    lines = value.get("text") if isinstance(value, dict) else None
    if isinstance(lines, str):
        return lines
    if isinstance(lines, list) and all(isinstance(line, str) for line in lines):
        return "\n".join(lines)
    return ""


def _says_other_script(items):
    value = items.get("q_script", {}).get("value")
    codes = value.get("choices") if isinstance(value, dict) else None
    return isinstance(codes, list) and any(code in _OTHER_SCRIPT for code in codes)


def advise(schema, result, task_data, project_language):
    """The advice on ``result``, the cleaned list ``check_result`` returns. See the module docstring."""
    if not isinstance(schema, Schema):
        raise TypeError("advise takes a parsed Schema, not raw owner JSON")
    items = {
        item["from_name"]: item
        for item in (result if isinstance(result, list) else ())
        if isinstance(item, dict) and isinstance(item.get("from_name"), str)
    }
    other_script = _says_other_script(items)
    advice = []
    for question in schema.questions:
        if question.type != "text" or not question.publishable or question.retired:
            continue
        answer = _text_of(items.get("q_" + question.name, {}))
        if not answer.strip():
            continue
        for code, reason in _about(
            schema, question, answer, task_data, project_language, other_script
        ):
            advice.append(
                {
                    "question": question.name,
                    "code": code,
                    "message": f"{question.title}: {reason}",
                }
            )
    return advice
