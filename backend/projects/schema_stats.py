"""The statistics of a custom project's answers (design spec B.9, card P3-4b): ``GET /projects/<id>/schema/stats/``.

The maths is ``annotation_schema/agreement.py``; this module chooses what goes into it.

* **Answers, counts, agreement, time**: the annotations of the annotation stage that are handed in (``labeled``). A
  draft, a skipped one and one sent back and not yet handed in again are not answers. An answer that was sent back and
  handed in again is one, though it is no longer independent of the reviewer.
* **Reviewer changes**: every accepted review against the annotation it is of. A review that sends work back writes
  onto that annotation, so what changed before it was handed in again cannot be seen; a review that a super checker
  sent back is not compared.
* **A form that changed**: retired questions and deprecated options stay, with what was answered. A retired question
  has no review rate (``None``): a reviewer is no longer shown it, so "unchanged" would say nothing. An annotation
  handed in before a question was added, holding nothing for it, is left out of that question altogether: otherwise
  "nothing selected" or "pre-filled box not changed" would be read into it, and a reviewer who was shown the new
  question would count as having changed an answer.

The answer is aggregate: no user, task, record or text is in it.

**Bounds.** Tasks are read ``BATCH`` at a time, in task order, with three queries a batch. Reading stops after
``MAX_ANNOTATIONS`` annotator answers, ``MAX_KEPT_CHARS`` characters of answers held in memory or ``BUDGET_SECONDS``;
``complete`` is then False and everything is of the first ``tasks`` tasks. A task is never read in part.
"""

import dataclasses
import math
import statistics
import time

from django.db.models import Q
from django.utils import timezone

from tasks.models import (
    ACCEPTED,
    ACCEPTED_WITH_MAJOR_CHANGES,
    ACCEPTED_WITH_MINOR_CHANGES,
    ANNOTATOR_ANNOTATION,
    LABELED,
    REVIEWER_ANNOTATION,
    Annotation,
    Task,
)

from .annotation_schema.agreement import (
    MIN_TASKS,
    question_stats,
    reviewer_change_rates,
)
from .annotation_schema.normalise import normalise_result
from .annotation_schema.spec import CHOICE_TYPES
from .models import ProjectSchemaVersion

CACHE_SECONDS = 300
#: tasks read at a time
BATCH = 500
MAX_ANNOTATIONS = 120000
MAX_KEPT_CHARS = 30 * 10**6
BUDGET_SECONDS = 20.0

_ACCEPTED_REVIEWS = (
    ACCEPTED,
    ACCEPTED_WITH_MINOR_CHANGES,
    ACCEPTED_WITH_MAJOR_CHANGES,
)


def _submitted():
    return Q(
        annotation_type=ANNOTATOR_ANNOTATION,
        parent_annotation__isnull=True,
        annotation_status=LABELED,
    )


def _size(answers):
    """The characters of free text an annotation's answers hold."""
    size = 0
    for answer in answers.values():
        if isinstance(answer, str):
            size += len(answer)
        elif isinstance(answer, list):
            size += sum(len(m["text"]) for m in answer if isinstance(m, dict))
    return size


class _Read:
    """What the project's tasks hold, up to the limits."""

    def __init__(self):
        #: task id to one ``normalise_result`` dict per annotator
        self.answers = {}
        #: task id to the texts that pre-filled boxes started with
        self.prefills = {}
        #: ``(task id, position in answers[task], final answers)``
        self.reviews = []
        #: task id to when each annotator handed in, in the order of ``answers``
        self.handed_in = {}
        self.seconds = []
        self.annotations = 0
        self.chars = 0
        self.complete = True


def _read(project, schema):
    """Every handed-in annotation and accepted review, in task order, until a limit is reached."""
    read = _Read()
    deadline = time.monotonic() + BUDGET_SECONDS
    mine = Annotation.objects.filter(task__project_id=project)
    task_ids = list(
        mine.filter(_submitted())
        .order_by("task_id")
        .values_list("task_id", flat=True)
        .distinct()
    )
    # the task data holds whole documents: read only when an answer cannot be read without it
    needs_data = any(q.prefill_field or q.labels for q in schema.questions)
    prefill_keys = ["f_" + q.prefill_field for q in schema.questions if q.prefill_field]
    for start in range(0, len(task_ids), BATCH):
        if start and time.monotonic() >= deadline:
            read.complete = False
            return read
        batch = task_ids[start : start + BATCH]
        rows = {}
        reviews = Q(
            annotation_type=REVIEWER_ANNOTATION,
            annotation_status__in=_ACCEPTED_REVIEWS,
        )
        for row in (
            mine.filter(_submitted() | reviews, task_id__in=batch)
            .order_by("task_id", "pk")
            .values(
                "pk",
                "task_id",
                "annotation_type",
                "parent_annotation_id",
                "result",
                "lead_time",
                "annotated_at",
                "created_at",
            )
        ):
            rows.setdefault(row["task_id"], []).append(row)
        data = {}
        if needs_data:
            data = dict(Task.objects.filter(pk__in=batch).values_list("pk", "data"))
        for task_id in batch:
            found = rows.get(task_id, [])
            submitted = [
                r for r in found if r["annotation_type"] == ANNOTATOR_ANNOTATION
            ]
            if not submitted:
                continue  # sent back while we were reading
            if read.annotations and (
                read.annotations + len(submitted) > MAX_ANNOTATIONS
                or read.chars >= MAX_KEPT_CHARS
            ):
                read.complete = False
                return read
            texts = data.get(task_id)
            texts = texts if isinstance(texts, dict) else {}
            position = {}
            unit = []
            for row in submitted:
                answers = normalise_result(schema, row["result"], texts)
                position[row["pk"]] = len(unit)
                unit.append(answers)
                read.chars += _size(answers)
                seconds = row["lead_time"]
                if seconds and seconds > 0 and math.isfinite(seconds):
                    read.seconds.append(seconds)
            read.answers[task_id] = unit
            read.handed_in[task_id] = [
                row["annotated_at"] or row["created_at"] for row in submitted
            ]
            read.annotations += len(unit)
            kept = {k: texts[k] for k in prefill_keys if isinstance(texts.get(k), str)}
            if kept:
                read.prefills[task_id] = kept
                read.chars += sum(map(len, kept.values()))
            for row in found:
                parent = position.get(row["parent_annotation_id"])
                if row["annotation_type"] != REVIEWER_ANNOTATION or parent is None:
                    continue
                final = normalise_result(schema, row["result"], texts)
                read.reviews.append((task_id, parent, final))
                read.chars += _size(final)
    return read


def _added_at(project, version):
    """Question name to when it was added, for the questions that the first version of the form did not have."""
    added, first = {}, None
    for number, created_at, schema in (
        ProjectSchemaVersion.objects.filter(
            project=project, version__lte=version.version
        )
        .order_by("version")
        .values_list("version", "created_at", "schema_json")
    ):
        names = {question["name"] for question in schema["questions"]}
        if first is None:
            first = names
            continue
        for name in names - first:
            added.setdefault(name, created_at)
    return added


def _compare(schema, read, added):
    """``(question_stats, reviewer_change_rates)`` for every question of ``schema``. A question added later is
    measured by itself, without the annotations that could not have answered it."""

    def measure(questions, keep):
        part = dataclasses.replace(schema, questions=tuple(questions))
        answers = {
            task: [a for a, at in zip(unit, read.handed_in[task]) if keep(a, at)]
            for task, unit in read.answers.items()
        }
        pairs = [
            (
                read.answers[task][index],
                final,
                read.prefills.get(task),
            )
            for task, index, final in read.reviews
            if keep(read.answers[task][index], read.handed_in[task][index])
        ]
        return (
            question_stats(part, answers, read.prefills),
            reviewer_change_rates(part, pairs),
        )

    stats, rates = measure(
        (q for q in schema.questions if q.name not in added), lambda a, at: True
    )
    for question in schema.questions:
        if question.name in added:
            name, since = question.name, added[question.name]
            one, rate = measure(
                [question],
                lambda answers, at: answers.get(name) is not None or at >= since,
            )
            stats.update(one)
            rates.update(rate)
    return stats, rates


def _options(question, counts):
    """The options of a choice question, or the levels of a rating, with their counts; None for the other types."""
    if question.type in CHOICE_TYPES:
        rows = [(o.code, o.label, o.deprecated) for o in question.options]
    elif question.type == "rating":
        labels = dict(question.scale_labels)
        rows = [
            (str(level), labels.get(level, str(level)), False)
            for level in range(question.min, question.max + 1)
        ]
    else:
        return None
    return [
        {"code": code, "label": label, "deprecated": gone, "count": counts[code]}
        for code, label, gone in rows
    ]


def project_stats(project, version):
    """The answer of the route, for the form in ``version``."""
    schema = version.parsed()
    read = _read(project, schema)
    stats, rates = _compare(schema, read, _added_at(project, version))
    questions = []
    for question in schema.questions:
        found = stats[question.name]
        review = None
        if not question.retired:
            review = {
                key: rates[question.name][key]
                for key in ("compared", "changed", "rate")
            }
        questions.append(
            {
                "name": question.name,
                "title": question.title,
                "type": question.type,
                "retired": question.retired,
                "answers": found["answers"],
                "tasks_with_two_or_more": found["tasks"],
                "pairs": found["pairs"],
                "options": _options(question, found["counts"]),
                "agreement": found["agreement"],
                "review": review,
            }
        )
    return {
        "schema_version": version.version,
        "generated_at": timezone.now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "required_annotators_per_task": project.required_annotators_per_task,
        "min_tasks_for_agreement": MIN_TASKS,
        "complete": read.complete,
        "tasks": len(read.answers),
        "annotations": read.annotations,
        "reviews": len(read.reviews),
        "median_seconds_per_task": (
            round(statistics.median(read.seconds), 1) if read.seconds else None
        ),
        "questions": questions,
    }
