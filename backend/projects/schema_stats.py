"""The statistics of a custom project's answers (design spec B.9, card P3-4b): ``GET /projects/<id>/schema/stats/``.

The maths is ``annotation_schema/agreement.py``; this module chooses what goes into it. It also lists the tasks
whose annotators answered differently (``disagreements``, at the end).

* **Answers, counts, agreement, time**: the annotations of the annotation stage that are handed in (``labeled``). A
  draft, a skipped one and one sent back and not yet handed in again are not answers. An answer that was sent back and
  handed in again is one, though it is no longer independent of the reviewer.
* **Reviewer changes**: every accepted review against the annotation it is of. A review that sends work back writes
  onto that annotation, so what changed before it was handed in again cannot be seen; a review that a super checker
  sent back is not compared.
* **A form that changed**: retired questions and deprecated options stay, with what was answered. When each was
  added and retired (deprecated) is read from the version history, and an annotation counts for a question if it
  was handed in while the question was in the form, or holds an answer to it. So "nothing selected" and "pre-filled
  box not changed" are kept for a question retired later, and are not read into an annotation that never had the
  question; nor does a reviewer who was shown a new question count as having changed it. The alpha of one option of
  a multiple choice goes by the option in the same way. A retired question has no review rate (``None``): a reviewer
  is no longer shown it, so "unchanged" would say nothing.
* **When handed in** is ``annotated_at``, the first time: work sent back and handed in again keeps it, so it counts
  for the form of the first time and not for a question added in between, unless it holds an answer to it.

* **Suggestions**: for a question with a ``suggestion_field``, over every task, answered or not: ``tasks``, how many
  show a suggestion, and ``ignored``, how many values of the column are not an answer of the question (card P8-1).

The answer is aggregate: no user, task, record or text is in it.

**Bounds.** Tasks are read ``BATCH`` at a time, in task order, with three queries a batch. Reading stops after
``MAX_ANNOTATIONS`` annotator answers, ``MAX_KEPT_CHARS`` characters of answers held in memory or ``BUDGET_SECONDS``;
``complete`` is then False and everything is of the first ``tasks`` tasks. A task is never read in part. Agreement
values not started ``COMPARE_SECONDS`` after the reading are left out with their reason, and ``complete`` is False too.
"""

import dataclasses
import statistics
import time

from django.db.models import Count, F, Func, Q, TextField, Value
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
    OUT_OF_TIME,
    compared_questions,
    disagreeing_questions,
    question_stats,
    reviewer_change_rates,
    within,
)
from .annotation_schema.normalise import normalise_result
from .annotation_schema.spec import CHOICE_TYPES
from .annotation_schema.suggestions import suggestion_of
from .models import ProjectSchemaVersion

CACHE_SECONDS = 300
#: tasks read at a time
BATCH = 500
MAX_ANNOTATIONS = 120000
MAX_KEPT_CHARS = 30 * 10**6
BUDGET_SECONDS = 20.0
COMPARE_SECONDS = 10.0
#: a longer recorded time is a fault of the client, not work
MAX_SECONDS = 30 * 24 * 3600
#: the list of disagreements: tasks read at a time, at most per request, and after how long no more are started
DISAGREEMENT_BATCH = 200
MAX_SCANNED = 5000
DISAGREEMENT_SECONDS = 10.0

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


def _needs_data(schema):
    """The task data holds whole documents: read only when an answer cannot be read without it."""
    return any(q.prefill_field or q.labels for q in schema.questions)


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
    needs_data = _needs_data(schema)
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
                if 0 < seconds <= MAX_SECONDS:  # false for NaN too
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


def _windows(project, version):
    """When a question, ``(name, None)``, or an option or span label, ``(name, code)``, was in the form: ``{key: (since, until)}``
    for those that were not from the first version to this one. ``since`` is its latest appearance (one taken out
    before the first annotation may have been put back), ``until`` when it was retired or deprecated."""
    since, until, before = {}, {}, None
    for created_at, schema in (
        ProjectSchemaVersion.objects.filter(
            project=project, version__lte=version.version
        )
        .order_by("version")
        .values_list("created_at", "schema_json")
    ):
        now = {}
        for question in schema["questions"]:
            now[question["name"], None] = question.get("retired")
            for option in question.get("options") or question.get("labels") or ():
                now[question["name"], option["code"]] = option.get("deprecated")
        for key, gone in now.items():
            if before is not None and key not in before:
                since[key] = created_at
                until.pop(key, None)
            if gone:
                until.setdefault(key, created_at)
            else:
                until.pop(key, None)
        before = now
    return {key: (since.get(key), until.get(key)) for key in {*since, *until}}


def _option_windows(windows):
    """The windows of the options that have one of their own."""
    options = {}
    for (name, code), (since, until) in windows.items():
        if code is None:
            continue
        if since == windows.get((name, None), (None, None))[0]:
            since = None  # it came with its question: the question's window covers that
        if since or until:
            options[name, code] = (since, until)
    return options


def _compare(schema, read, windows):
    """``(question_stats, reviewer_change_rates)`` for every question of ``schema``. A question added or retired
    on the way is measured by itself, over the annotations it was asked of or that answer it."""
    deadline = time.monotonic() + COMPARE_SECONDS
    options = _option_windows(windows)

    def measure(questions, keep):
        part = dataclasses.replace(schema, questions=tuple(questions))
        answers, handed_in = {}, {}
        for task, unit in read.answers.items():
            kept = [(a, at) for a, at in zip(unit, read.handed_in[task]) if keep(a, at)]
            answers[task] = [a for a, _ in kept]
            handed_in[task] = [at for _, at in kept]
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
            question_stats(
                part, answers, read.prefills, handed_in, options, deadline=deadline
            ),
            reviewer_change_rates(part, pairs),
        )

    changed = [q for q in schema.questions if (q.name, None) in windows]
    stats, rates = measure(
        (q for q in schema.questions if q not in changed), lambda a, at: True
    )
    for question in changed:
        name, window = question.name, windows[question.name, None]
        # not retired: it was in the form for the annotations of its window
        one, rate = measure(
            [dataclasses.replace(question, retired=False)],
            lambda answers, at: answers.get(name) is not None or within(window, at),
        )
        stats.update(one)
        rates.update(rate)
    return stats, rates


def _out_of_time(agreement):
    """Whether a value of one question's ``agreement`` was left out for time."""
    values = [*agreement.values(), *agreement.get("alpha_by_option", {}).values()]
    return any(value.get("reason") == OUT_OF_TIME for value in values)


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


def _suggestion_counts(project, schema):
    """``({question name: {"tasks", "ignored"}}, whether every task was read)`` for the questions that take a
    suggestion. Only the values named are taken out of the task data, which holds whole documents."""
    questions = [
        q for q in schema.questions if q.suggestion_field is not None and not q.retired
    ]
    counts = {q.name: {"tasks": 0, "ignored": 0} for q in questions}
    if not questions:
        return counts, True
    keys = ["f_" + q.suggestion_field for q in questions]
    columns = {
        "value_%d" % index: Func(
            F("data"),
            Value(key),
            template="(%(expressions)s)",
            arg_joiner=" ->> ",
            output_field=TextField(),
        )
        for index, key in enumerate(keys)
    }
    rows = (
        Task.objects.filter(project_id=project)
        .order_by("pk")
        .annotate(**columns)
        .values_list(*columns)
    )
    deadline = time.monotonic() + BUDGET_SECONDS
    for number, row in enumerate(rows.iterator(chunk_size=BATCH)):
        # every task: one bad column can take milliseconds to read
        if number and time.monotonic() >= deadline:
            return counts, False
        data = dict(zip(keys, row))
        for question in questions:
            found = suggestion_of(question, data, offered_only=True)
            counts[question.name]["tasks"] += found.value is not None
            counts[question.name]["ignored"] += found.ignored
    return counts, True


def project_stats(project, version):
    """The answer of the route, for the form in ``version``."""
    schema = version.parsed()
    read = _read(project, schema)
    stats, rates = _compare(schema, read, _windows(project, version))
    suggestions, all_counted = _suggestion_counts(project, schema)
    complete = (
        read.complete
        and all_counted
        and not any(_out_of_time(found["agreement"]) for found in stats.values())
    )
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
        if question.name in suggestions:
            questions[-1]["suggestions"] = suggestions[question.name]
    return {
        "schema_version": version.version,
        "generated_at": timezone.now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "required_annotators_per_task": project.required_annotators_per_task,
        "min_tasks_for_agreement": MIN_TASKS,
        "complete": complete,
        "tasks": len(read.answers),
        "annotations": read.annotations,
        "reviews": len(read.reviews),
        "median_seconds_per_task": (
            round(statistics.median(read.seconds), 1) if read.seconds else None
        ),
        "questions": questions,
    }


def _condition_changes(project, version):
    """``{question name: when its display condition last changed}``. Whoever answered before that may not have been
    shown a question that today's condition would show them."""
    changed, before = {}, {}
    for created_at, schema in (
        ProjectSchemaVersion.objects.filter(
            project=project, version__lte=version.version
        )
        .order_by("version")
        .values_list("created_at", "schema_json")
    ):
        for question in schema["questions"]:
            name, condition = question["name"], question.get("visible_when")
            if name in before and before[name] != condition:
                changed[name] = created_at
            before[name] = condition
    return changed


def _task_disagreements(schema, mine, task_ids, windows):
    """``(task id, number of annotators, question names)`` for each of ``task_ids``, in order; two queries."""
    rows = {}
    for row in (
        mine.filter(task_id__in=task_ids)
        .order_by("task_id", "pk")
        .values("task_id", "result", "annotated_at", "created_at")
    ):
        rows.setdefault(row["task_id"], []).append(row)
    data = {}
    if _needs_data(schema):
        data = dict(Task.objects.filter(pk__in=task_ids).values_list("pk", "data"))
    for task_id in task_ids:
        found = rows.get(task_id, [])
        texts = data.get(task_id)
        texts = texts if isinstance(texts, dict) else {}
        names = disagreeing_questions(
            schema,
            [normalise_result(schema, row["result"], texts) for row in found],
            texts,
            [row["annotated_at"] or row["created_at"] for row in found],
            windows,
        )
        yield task_id, len(found), names


def disagreements(project, version, after, page_size):
    """The answer of ``GET /projects/<id>/schema/disagreements/`` (card P8-4): up to ``page_size`` tasks with an id
    above ``after`` whose annotators (answers as for the statistics) differ on a question of the form in ``version``.

    Which tasks disagree is not stored, so the tasks with two or more answers are read in id order, at most
    ``MAX_SCANNED`` of them and no new batch after ``DISAGREEMENT_SECONDS``. ``next`` is the id to ask after for the
    rest, ``None`` when there is none; a page may therefore hold fewer tasks, or none, and still have a ``next``.
    ``checked`` is how many tasks this answer read."""
    schema = version.parsed()
    windows = _windows(project, version)
    windows = {
        **{key: window for key, window in windows.items() if key[1] is None},
        **_option_windows(windows),
    }
    for name, at in _condition_changes(project, version).items():
        since, until = windows.get((name, None), (None, None))
        windows[name, None] = (max(since or at, at), until)
    deadline = time.monotonic() + DISAGREEMENT_SECONDS
    mine = Annotation.objects.filter(_submitted(), task__project_id=project)
    # looked up once; one more than may be read, to know whether another follows
    ids = list(
        mine.filter(task_id__gt=after)
        .values("task_id")
        .annotate(answers=Count("pk"))
        .filter(answers__gte=2)
        .order_by("task_id")
        .values_list("task_id", flat=True)[: MAX_SCANNED + 1]
    )
    tasks, checked, cursor = [], 0, after
    for start in range(0, min(len(ids), MAX_SCANNED), DISAGREEMENT_BATCH):
        if start and time.monotonic() >= deadline:
            break
        batch = ids[start : min(start + DISAGREEMENT_BATCH, MAX_SCANNED)]
        for task_id, count, names in _task_disagreements(schema, mine, batch, windows):
            cursor = task_id
            checked += 1
            if names:
                tasks.append(
                    {"task_id": task_id, "annotations": count, "questions": names}
                )
            if len(tasks) >= page_size:
                break
        if len(tasks) >= page_size:
            break
    more = bool(ids) and cursor < ids[-1]
    return {
        "schema_version": version.version,
        "questions": [
            {"name": q.name, "title": q.title} for q in compared_questions(schema)
        ],
        "tasks": tasks,
        "checked": checked,
        "next": cursor if more else None,
    }
