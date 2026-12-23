"""What the annotations of a custom project refer to, for publishing a new version of its form (card P1-5b).

Every annotation row counts: drafts, reviews and super checks too, because each of them is an answer that is kept.
"""

import time

from tasks.models import Annotation

#: how many annotations are read at a time
CHUNK = 500
#: how long ``usage_counts`` goes on before it gives what it has as lower bounds
BUDGET_SECONDS = 2.0


def _annotations(project):
    return Annotation.objects.filter(task__project_id=project)


def has_annotations(project):
    return _annotations(project).exists()


def _answers(result):
    """``(question name, value)`` of every item of a stored result that names a question."""
    for item in result if isinstance(result, list) else ():
        if not isinstance(item, dict):
            continue
        name, value = item.get("from_name"), item.get("value")
        if isinstance(name, str) and name.startswith("q_") and isinstance(value, dict):
            yield name[2:], value


def _codes_of(value, key):
    codes = value.get(key)
    return [c for c in codes if type(c) is str] if isinstance(codes, list) else []


def labels_in_use(project, schema):
    """``{(question name, label code)}`` of every mark of every annotation of the project (``evolution.diff``).
    Nothing is read when ``schema`` has no span question."""
    if not any(question.labels for question in schema.questions):
        return set()
    marked = _annotations(project).filter(result__contains=[{"type": "labels"}])
    used = set()
    for result in marked.values_list("result", flat=True).iterator(chunk_size=CHUNK):
        for name, value in _answers(result):
            used.update((name, code) for code in _codes_of(value, "labels"))
    return used


def _options(question):
    """The codes a usage count is given for."""
    if question.type == "rating":
        return [str(level) for level in range(question.min, question.max + 1)]
    return [option.code for option in question.options + question.labels]


def _chosen(value):
    """The codes an answer of a choice, rating or span question holds."""
    rating = value.get("rating")
    if type(rating) in (int, float) and rating:
        return [str(int(rating))]
    return _codes_of(value, "choices") + _codes_of(value, "labels")


def _says_something(value):
    return any(
        value.get(key) not in (None, "", [], {})
        for key in ("choices", "labels", "text", "number", "rating")
    )


def usage_counts(project, schema):
    """``(usage, answers, complete)``: how many annotations hold each code of each question of ``schema``
    (``{question: {code: count}}``), and how many hold an answer to each question (``{question: count}``). When the
    time is up before all are read, the counts are lower bounds and ``complete`` is False.
    """
    usage = {
        question.name: {code: 0 for code in _options(question)}
        for question in schema.questions
        if _options(question)
    }
    answers = {question.name: 0 for question in schema.questions}
    rows = _annotations(project).order_by("pk")
    deadline = time.monotonic() + BUDGET_SECONDS
    last = 0
    while True:
        chunk = list(rows.filter(pk__gt=last).values_list("pk", "result")[:CHUNK])
        if not chunk:
            return usage, answers, True
        for _, result in chunk:
            found = {}  # question name to the codes this annotation holds
            for name, value in _answers(result):
                if name in answers and _says_something(value):
                    found.setdefault(name, set()).update(_chosen(value))
            for name, codes in found.items():
                answers[name] += 1
                for code in codes:
                    if code in usage.get(name, ()):
                        usage[name][code] += 1
        last = chunk[-1][0]
        if time.monotonic() >= deadline:
            return usage, answers, not rows.filter(pk__gt=last).exists()
