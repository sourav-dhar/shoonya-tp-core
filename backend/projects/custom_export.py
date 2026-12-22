"""The answers of a custom project on their way out: JSONL and CSV of the normalised rows, and the export into
the dataset (design spec B.7, B.10; cards P3-3a and P3-3b).

A row is a dict:

* ``record_id``, ``external_id``, ``project_id``, ``schema_version``, ``task_id``, ``stage``, ``language``;
* ``fields``: ``normalise.record_fields``; ``answers``: ``normalise.normalise_result``;
* ``shown_fields``: ``normalise.shown_fields`` (may be left out when empty);
* ``annotated_by``, ``reviewed_by``, ``super_checked_by``: user ids, never e-mails (internal downloads only);
* ``source``: the keys of the record's ``source_json`` that the server itself writes (``_SOURCE_KEYS``). The name
  of an uploaded file is not one of them: it is whatever the uploader typed, a person's name or address included.

JSONL writes the row as it is, so what may not leave the server must not be in it. CSV writes only the columns of
``csv_columns``: one per field and per question, named as the JSONL paths are.

CSV is UTF-8 with a byte order mark (without it Excel reads Bengali and emoji as mojibake). Text that starts like
a formula gets a leading apostrophe (``utils.csv_safe``), so in such a cell every span offset is one short of its
place in the cell. JSONL changes nothing: offsets are to be used with it.

Which tasks: see ``final_tasks``. A finished task without a final answer (two or more annotators at the annotation
stage, or an answer that never reached the project's stage) is counted in the report, not written.
"""

import csv
import io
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
from .models import REVIEW_STAGE, SUPERCHECK_STAGE, ProjectSchemaVersion

#: tasks read (and, on export, locked) at a time
BATCH = 500

_SOURCE_KEYS = (
    "kind",
    "repo_id",
    "revision",
    "config",
    "split",
    "row_index",
    "license",
    "cleaned",
    "from_instance",
    "from_item",
    "uploaded_at",
    "preset",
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


def write_jsonl(rows, fp):
    """One line per row into the text file ``fp`` (UTF-8). Returns the number of rows."""
    count = 0
    for row in rows:
        fp.write(_json(row).translate(_LINE_ENDS) + "\n")
        count += 1
    return count


def _span_targets(schema):
    targets = {q.target for q in schema.questions if q.type == "span_labels"}
    return [field.name for field in schema.fields if field.name in targets]


def csv_columns(schema):
    """The header: field and question names never clash with the row's own keys, being under a prefix."""
    return (
        list(_HEAD)
        + ["fields." + field.name for field in schema.fields]
        + ["shown_fields." + name for name in _span_targets(schema)]
        + ["answers." + question.name for question in schema.questions]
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
    values += [row.get(key) for key in _TAIL]
    return escape_row([_cell(value) for value in values])


def write_csv(rows, fp, schema):
    """A header and one line per row into ``fp``, a text file opened with ``newline=""``. Text that a spreadsheet
    would run as a formula is escaped (``utils.csv_safe``). Returns the number of rows.
    """
    writer = csv.writer(fp)
    writer.writerow(escape_row(csv_columns(schema)))
    shown_names = _span_targets(schema)
    count = 0
    for row in rows:
        writer.writerow(_csv_row(row, schema, shown_names))
        count += 1
    return count


def write_file(rows, fp, export_type, schema):
    """``rows`` as ``"JSONL"`` or ``"CSV"`` into the binary file ``fp``, which stays open."""
    is_csv = export_type == "CSV"
    text = io.TextIOWrapper(fp, encoding="utf-8-sig" if is_csv else "utf-8", newline="")
    if is_csv:
        write_csv(rows, text, schema)
    else:
        write_jsonl(rows, text)
    text.flush()
    text.detach()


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


def tally(project):
    """What ``export_in_place`` would do now, without doing it: how many tasks it would export and leave out."""
    report = _new_report(exported=0)
    tasks = final_tasks(project)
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
            source = record["source_json"]
            source = source if isinstance(source, dict) else {}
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
            if internal:
                row.update(_people(annotation, annotations))
            row["source"] = {k: source[k] for k in _SOURCE_KEYS if k in source}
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
