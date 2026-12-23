"""The answers of a custom project on their way out: JSONL and CSV of the normalised rows, and the export into
the dataset (design spec B.7, B.10; cards P3-3a and P3-3b).

A row is a dict:

* ``record_id``, ``external_id``, ``project_id``, ``schema_version``, ``task_id``, ``stage``, ``language``;
* ``fields``: ``normalise.record_fields``; ``answers``: ``normalise.normalise_result``;
* ``shown_fields``: ``normalise.shown_fields`` (may be left out when empty);
* ``suggestions``: only when the form has a ``suggestion_field``, and then for every such question:
  ``{"value", "score", "matches_answer", "ignored"}`` (``annotation_schema/suggestions.py``). ``matches_answer`` is
  true or false when there are both a suggestion and a final answer, else null. It compares the two, and does not say
  that a screen showed the suggestion or that the annotator looked at it. The suggestion is not an answer: it
  is not written into the dataset (``export_in_place``) or into the files of a Hugging Face export;
* ``annotated_by``, ``reviewed_by``, ``super_checked_by``: user ids, never e-mails (internal downloads only);
* ``source``: the keys of the record's ``source_json`` that the server itself writes (``_SOURCE_KEYS``). The name
  of an uploaded file is not one of them: it is whatever the uploader typed, a person's name or address included.
  The import's ``revision_sha`` is ``revision`` here, and ``cleaned`` keeps only the columns the form reads.

JSONL writes the row as it is, so what may not leave the server must not be in it. CSV writes only the columns of
``csv_columns``: one per field and per question, named as the JSONL paths are.

CSV has four columns per question with a suggestion: ``suggestions.<q>``, ``suggestion_scores.<q>``,
``suggestion_matches.<q>`` and ``suggestions_ignored.<q>``.

CSV is UTF-8 with a byte order mark (without it Excel reads Bengali and emoji as mojibake). Text that starts like
a formula gets a leading apostrophe (``utils.csv_safe``), so in such a cell every span offset is one short of its
place in the cell. JSONL changes nothing: offsets are to be used with it.

Which tasks: see ``final_tasks``. A finished task without a final answer (two or more annotators at the annotation
stage, or an answer that never reached the project's stage) is counted in the report, not written.
"""

import codecs
import csv
import json

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from dataset.models import DatasetInstance, DocumentRecord
from tasks.models import (
    ANNOTATED,
    ANNOTATOR_ANNOTATION,
    EXPORTED,
    REVIEWED,
    REVIEWER_ANNOTATION,
    SUPER_CHECKED,
    SUPER_CHECKER_ANNOTATION,
    Annotation,
    Task,
)
from utils.csv_safe import escape_row

from .annotation_schema.normalise import normalise_result, record_fields, shown_fields
from .annotation_schema.suggestions import matches_answer, suggestion_of
from .models import REVIEW_STAGE, SUPERCHECK_STAGE, ProjectSchemaVersion

#: tasks read (and, on export, locked) at a time
BATCH = 500
#: characters of a download gathered before they are sent
PIECE = 64 * 1024

#: the key in ``source_json`` and the key it has in a row
_SOURCE_KEYS = (
    ("kind", "kind"),
    ("repo_id", "repo_id"),
    ("revision_sha", "revision"),
    ("config", "config"),
    ("split", "split"),
    ("file", "file"),
    ("row_index", "row_index"),
    ("license", "license"),
    ("cleaned", "cleaned"),
    ("from_instance", "from_instance"),
    ("from_item", "from_item"),
    ("uploaded_at", "uploaded_at"),
    ("preset", "preset"),
)
#: the status that finishes a task at each project stage, and the lowest annotation type that may be its answer
_STAGES = {
    REVIEW_STAGE: (REVIEWED, REVIEWER_ANNOTATION),
    SUPERCHECK_STAGE: (SUPER_CHECKED, SUPER_CHECKER_ANNOTATION),
}
_STAGE_NAMES = {
    ANNOTATOR_ANNOTATION: ANNOTATED,
    REVIEWER_ANNOTATION: REVIEWED,
    SUPER_CHECKER_ANNOTATION: SUPER_CHECKED,
}
_USER_KEYS = (
    ("annotated_by", ANNOTATOR_ANNOTATION),
    ("reviewed_by", REVIEWER_ANNOTATION),
    ("super_checked_by", SUPER_CHECKER_ANNOTATION),
)

_HEAD = (
    "record_id",
    "external_id",
    "project_id",
    "schema_version",
    "task_id",
    "stage",
    "language",
)
_TAIL = ("annotated_by", "reviewed_by", "super_checked_by", "source")

#: JSON allows these inside a string, but some line readers (``str.splitlines`` among them) break a line at them
_LINE_ENDS = {code: "\\u%04x" % code for code in (0x85, 0x2028, 0x2029)}


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _jsonl_lines(rows):
    for row in rows:
        yield _json(row).translate(_LINE_ENDS) + "\n"


def write_jsonl(rows, fp):
    """One line per row into the text file ``fp`` (UTF-8). Returns the number of rows."""
    count = 0
    for line in _jsonl_lines(rows):
        fp.write(line)
        count += 1
    return count


def _span_targets(schema):
    targets = {q.target for q in schema.questions if q.type == "span_labels"}
    return [field.name for field in schema.fields if field.name in targets]


#: the columns of a suggestion and the key of the row's entry each one holds
_SUGGESTION_COLUMNS = (
    ("suggestions.", "value"),
    ("suggestion_scores.", "score"),
    ("suggestion_matches.", "matches_answer"),
    ("suggestions_ignored.", "ignored"),
)


def _suggested(schema):
    return [q for q in schema.questions if q.suggestion_field is not None]


def _suggestions(schema, texts, answers):
    """``row["suggestions"]``."""
    found = {}
    for question in _suggested(schema):
        suggestion = suggestion_of(question, texts)
        found[question.name] = {
            "value": suggestion.value,
            "score": suggestion.score,
            "matches_answer": matches_answer(
                question, answers.get(question.name), suggestion.value
            ),
            "ignored": suggestion.ignored,
        }
    return found


def csv_columns(schema):
    """The header: field and question names never clash with the row's own keys, being under a prefix."""
    return (
        list(_HEAD)
        + ["fields." + field.name for field in schema.fields]
        + ["shown_fields." + name for name in _span_targets(schema)]
        + ["answers." + question.name for question in schema.questions]
        + [
            column + question.name
            for question in _suggested(schema)
            for column, _ in _SUGGESTION_COLUMNS
        ]
        + list(_TAIL)
    )


def _cell(value):
    """A value as CSV holds it: text and numbers as they are, nothing for ``None``, anything else as JSON."""
    if value is None:
        return ""
    if isinstance(value, str) or type(value) in (int, float):
        return value
    return _json(value)


def _csv_row(row, schema, shown_names):
    fields, answers = row["fields"], row["answers"]
    shown = row.get("shown_fields") or {}
    values = [row.get(key) for key in _HEAD]
    values += [fields.get(field.name) for field in schema.fields]
    values += [shown.get(name) for name in shown_names]
    for question in schema.questions:
        answer = answers.get(question.name)
        if question.type == "multi_choice" and answer is not None:
            answer = ";".join(answer)
        values.append(answer)
    for question in _suggested(schema):
        entry = (row.get("suggestions") or {}).get(question.name) or {}
        for _, key in _SUGGESTION_COLUMNS:
            value = entry.get(key)
            values.append(";".join(value) if isinstance(value, list) else value)
    values += [row.get(key) for key in _TAIL]
    return escape_row([_cell(value) for value in values])


class _Line:
    """A "file" whose ``write`` gives the text back, so ``csv.writer.writerow`` returns the line."""

    def write(self, text):
        return text


def _csv_lines(rows, schema):
    """The header line, then one line per row."""
    writer = csv.writer(_Line())
    yield writer.writerow(escape_row(csv_columns(schema)))
    shown_names = _span_targets(schema)
    for row in rows:
        yield writer.writerow(_csv_row(row, schema, shown_names))


def write_csv(rows, fp, schema):
    """A header and one line per row into ``fp``, a text file opened with ``newline=""``. Text that a spreadsheet
    would run as a formula is escaped (``utils.csv_safe``). Returns the number of rows.
    """
    count = -1  # the header
    for line in _csv_lines(rows, schema):
        fp.write(line)
        count += 1
    return count


def file_pieces(rows, export_type, schema):
    """The bytes of a ``"JSONL"`` or ``"CSV"`` download, in pieces, as ``rows`` are read: nothing is kept in memory
    or on disk, so there is no size at which a download stops working."""
    is_csv = export_type == "CSV"
    lines = _csv_lines(rows, schema) if is_csv else _jsonl_lines(rows)
    held, size = [codecs.BOM_UTF8.decode("utf-8")] if is_csv else [], 0
    for line in lines:
        held.append(line)
        size += len(line)
        if size >= PIECE:
            yield "".join(held).encode("utf-8")
            held, size = [], 0
    if held:
        yield "".join(held).encode("utf-8")


# ---- what is finished ----


def _stage(project):
    return _STAGES.get(project.project_stage, (ANNOTATED, ANNOTATOR_ANNOTATION))


def final_tasks(project):
    """The finished tasks of ``project``: the status of its stage (the rule of the in-place export of the other
    project types), and ``exported``."""
    return Task.objects.filter(
        project_id=project, task_status__in=[_stage(project)[0], EXPORTED]
    )


def _chunks(items):
    for start in range(0, len(items), BATCH):
        yield items[start : start + BATCH]


def _records(project, record_ids, columns, lock=False):
    """``{id: record}``. A record outside the project's organisation is not read, whatever a task says."""
    records = DocumentRecord.objects.filter(
        pk__in=record_ids,
        instance_id__in=DatasetInstance.objects.filter(
            organisation_id=project.organization_id_id
        ),
    ).order_by("pk")
    if lock:
        # "no key": rows that point here (a new task of another project) may still be inserted meanwhile
        records = records.select_for_update(no_key=True)
    return {r["id"]: r for r in records.values("id", "withdrawn_at", *columns)}


def _annotations(task_ids, columns):
    return {
        a["id"]: a
        for a in Annotation.objects.filter(task_id__in=task_ids).values(
            "id", "task_id", "annotation_type", *columns
        )
    }


def _final_answer(project, task, records, annotations):
    """``(annotation, record, None)`` of a finished task, or ``(None, None, why it is left out)``."""
    record = records.get(task["input_data_id"])
    if record is None:
        return None, None, "without_record"
    if record["withdrawn_at"] is not None:
        return None, None, "withdrawn"
    annotation = annotations.get(task["correct_annotation_id"])
    if (
        annotation is None
        or annotation["task_id"] != task["id"]
        # a change of the project's stage can leave an exported task with the answer of an earlier stage
        or annotation["annotation_type"] < _stage(project)[1]
    ):
        return None, None, "without_final_answer"
    return annotation, record, None


def _new_report(**counts):
    return dict(without_final_answer=0, withdrawn=0, without_record=0, **counts)


def describe(report):
    """The tasks a report left out, as sentences (empty when none were)."""
    sentences = []
    for key, one, many in (
        (
            "without_final_answer",
            "finished task has no final answer and is left out",
            "finished tasks have no final answer and are left out",
        ),
        (
            "withdrawn",
            "task of a withdrawn record is left out",
            "tasks of withdrawn records are left out",
        ),
        (
            "without_record",
            "task has no readable record and is left out",
            "tasks have no readable record and are left out",
        ),
    ):
        count = report[key]
        if count:
            sentences.append("%d %s." % (count, one if count == 1 else many))
    return " ".join(sentences)


def tally(project, statuses=None):
    """What ``export_in_place`` or a download would do now, without doing it: how many tasks it would write
    (``exported``) and leave out. ``statuses`` as in ``iter_rows``."""
    report = _new_report(exported=0)
    tasks = final_tasks(project)
    if statuses is not None:
        tasks = tasks.filter(task_status__in=statuses)
    for batch in _chunks(list(tasks.values_list("pk", flat=True))):
        chunk = list(
            tasks.filter(pk__in=batch).values(
                "id", "input_data_id", "correct_annotation_id"
            )
        )
        records = _records(project, [t["input_data_id"] for t in chunk], ())
        annotations = _annotations(batch, ())
        for task in chunk:
            _, _, reason = _final_answer(project, task, records, annotations)
            report[reason or "exported"] += 1
    return report


# ---- rows ----


def _people(annotation, annotations):
    """Who made the final answer: itself and the annotations it was built on."""
    by_type = {}
    while annotation is not None and annotation["annotation_type"] not in by_type:
        by_type[annotation["annotation_type"]] = annotation["completed_by_id"]
        annotation = annotations.get(annotation["parent_annotation_id"])
    return {key: by_type.get(kind) for key, kind in _USER_KEYS}


def _source(record, schema):
    """What of a record's ``source_json`` may leave the server."""
    source = record["source_json"]
    if not isinstance(source, dict):
        return {}
    kept = {outside: source[key] for key, outside in _SOURCE_KEYS if key in source}
    # its keys are columns of the uploaded or imported file: names the form does not read stay here
    cleaned = kept.pop("cleaned", None)
    if isinstance(cleaned, dict):
        read = {field.source for field in schema.fields}
        cleaned = {column: how for column, how in cleaned.items() if column in read}
        if cleaned:
            kept["cleaned"] = cleaned
    return kept


def _field_texts(task):
    return task["data"] if isinstance(task["data"], dict) else {}


def iter_rows(project, internal=True, statuses=None, report=None, version=None):
    """The rows of the finished tasks in task order. ``internal`` rows say who did the work (user ids).
    ``statuses`` narrows ``final_tasks`` (it never widens it). The counts of ``report``, a dict, are filled in as
    the rows are read: ``rows``, and the tasks left out. ``version`` is the form to read the answers with (the
    latest when left out)."""
    version = version or ProjectSchemaVersion.latest_for(project)
    schema = version.parsed()
    report = {} if report is None else report
    report.update(_new_report(rows=0))
    tasks = final_tasks(project)
    if statuses is not None:
        tasks = tasks.filter(task_status__in=statuses)
    for batch in _chunks(list(tasks.order_by("pk").values_list("pk", flat=True))):
        chunk = list(
            tasks.filter(pk__in=batch)
            .order_by("pk")
            .values("id", "input_data_id", "data", "correct_annotation_id")
        )
        records = _records(
            project,
            [t["input_data_id"] for t in chunk],
            ("language", "external_id", "fields_json", "source_json"),
        )
        annotations = _annotations(
            batch, ("completed_by_id", "parent_annotation_id", "result")
        )
        for task in chunk:
            annotation, record, reason = _final_answer(
                project, task, records, annotations
            )
            if reason:
                report[reason] += 1
                continue
            texts = _field_texts(task)
            fields = record_fields(schema, record["fields_json"])
            answers = normalise_result(schema, annotation["result"], texts)
            row = {
                "record_id": record["id"],
                "external_id": record["external_id"],
                "project_id": project.pk,
                "schema_version": version.version,
                "task_id": task["id"],
                "stage": _STAGE_NAMES[annotation["annotation_type"]],
                "language": record["language"],
                "fields": fields,
                "answers": answers,
            }
            shown = shown_fields(schema, answers, fields, texts)
            if shown:
                row["shown_fields"] = shown
            suggestions = _suggestions(schema, texts, answers)
            if suggestions:
                row["suggestions"] = suggestions
            if internal:
                row.update(_people(annotation, annotations))
            row["source"] = _source(record, schema)
            report["rows"] += 1
            yield row


# ---- into the dataset ----


def export_in_place(project):
    """Write the answers of the finished tasks into ``DocumentRecord.answers_json["p<id>"]`` and set those tasks to
    ``exported``. An entry that already says the same is not written again (its ``exported_at`` stays), so a second
    export changes nothing. Entries are never removed. Returns the report."""
    version = ProjectSchemaVersion.latest_for(project)
    schema = version.parsed()
    report = _new_report(exported=0, changed=0)
    key = "p%d" % project.pk
    exported_at = timezone.now().strftime("%Y-%m-%dT%H:%M:%SZ")
    tasks = final_tasks(project)
    # by record, so that two exports of projects that share records lock them in one order
    order = ("input_data_id", "pk")
    for batch in _chunks(list(tasks.order_by(*order).values_list("pk", flat=True))):
        with transaction.atomic():
            # read again under a lock: a task that was sent back in the meantime is not marked exported
            chunk = list(
                tasks.select_for_update(no_key=True)
                .filter(pk__in=batch)
                .order_by(*order)
                .values("id", "input_data_id", "data", "correct_annotation_id")
            )
            records = _records(
                project,
                [t["input_data_id"] for t in chunk],
                ("answers_json",),
                lock=True,
            )
            annotations = _annotations(batch, ("result",))
            entries, done = {}, []
            for task in chunk:
                annotation, record, reason = _final_answer(
                    project, task, records, annotations
                )
                if reason:
                    report[reason] += 1
                    continue
                entries[record["id"]] = {
                    "schema_version": version.version,
                    "stage": _STAGE_NAMES[annotation["annotation_type"]],
                    "answers": normalise_result(
                        schema, annotation["result"], _field_texts(task)
                    ),
                }
                done.append(task["id"])
            changed = []
            for record_id, entry in entries.items():
                stored = records[record_id]["answers_json"]
                stored = dict(stored) if isinstance(stored, dict) else {}
                old = stored.get(key)
                if isinstance(old, dict) and old == dict(
                    entry, exported_at=old.get("exported_at")
                ):
                    continue
                stored[key] = dict(entry, exported_at=exported_at)
                changed.append(DocumentRecord(pk=record_id, answers_json=stored))
            DocumentRecord.objects.bulk_update(changed, ["answers_json"])
            Task.objects.filter(pk__in=done).exclude(task_status=EXPORTED).update(
                task_status=EXPORTED, output_data=F("input_data")
            )
            report["exported"] += len(done)
            report["changed"] += len(changed)
    return report
