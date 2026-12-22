"""Agreement between annotators and answer counts (design spec B.9, card P3-4a).

Written from the published definitions; no code is taken from another implementation.

``krippendorff_alpha`` and ``percent_agreement`` follow the coincidence-matrix form of K. Krippendorff, "Computing
Krippendorff's Alpha-Reliability" (2011, literature updated 2013), https://repository.upenn.edu/asc_papers/43. A
*unit* is the sequence of values the annotators gave one item, ``None`` for a missing one. A unit with fewer than two
values says nothing about agreement and is skipped.

``question_stats(schema, annotations_by_task)`` gives, for every question of the form:

=================  ================================================================================
``single_choice``  ``percent_agreement``, ``alpha`` (nominal)
``multi_choice``   ``jaccard`` (mean over pairs), ``alpha_by_option`` (chosen or not, per option)
``rating``         ``alpha_ordinal``, ``alpha_interval``, ``mean_absolute_difference`` (over pairs)
``text``           ``mean_edit_distance`` over pairs, only with ``prefill_field``
``number``, spans  no agreement measure
=================  ================================================================================

Its input is what ``normalise.normalise_result`` returns, one dict per annotator. Choosing the annotations (annotator
stage, submitted, projects with two or more annotators per task) is the caller's work.

Pure Python, no Django.
"""

import unicodedata
from collections import Counter
from itertools import combinations

from .spec import CHOICE_TYPES, Schema

LEVELS = ("nominal", "ordinal", "interval")
MIN_TASKS = 30  # agreement is not shown for fewer tasks with two or more answers
_TOO_FEW = f"fewer than {MIN_TASKS} tasks with two or more answers"
_NO_VARIATION = "no variation"


# ---- Krippendorff's alpha ----


def _pairable(units):
    """The values of every unit that has two or more."""
    for unit in units:
        values = [value for value in unit if value is not None]
        if len(values) > 1:
            yield values


def coincidence_matrix(units):
    """``{(c, k): o_ck}``, the non-zero cells: a unit with ``m`` values adds ``1 / (m - 1)`` for each ordered pair of
    two of its values."""
    matrix = Counter()
    for values in _pairable(units):
        counts = Counter(values)
        for c, n_c in counts.items():
            for k, n_k in counts.items():
                pairs = n_c * (n_k - 1 if c == k else n_k)
                if pairs:
                    matrix[c, k] += pairs / (len(values) - 1)
    return dict(matrix)


def _difference(level, frequencies):
    """The squared difference function of the level, for two different values."""
    if level == "nominal":
        return lambda c, k: 1
    if not all(isinstance(value, (int, float)) for value in frequencies):
        raise TypeError(f"{level} values must be numbers")
    if level == "interval":
        return lambda c, k: (c - k) ** 2
    # ordinal: (n_c + ... + n_k - (n_c + n_k) / 2) squared, which is the squared distance between the mid-ranks
    ranks, below = {}, 0
    for value in sorted(frequencies):
        ranks[value] = below + frequencies[value] / 2
        below += frequencies[value]
    return lambda c, k: (ranks[c] - ranks[k]) ** 2


def krippendorff_alpha(units, level="nominal"):
    """``1 - D_o / D_e`` for ``level`` in ``LEVELS``. ``None`` when there is no variation: no pairable values, or all
    of them equal. Ordinal and interval values must be numbers."""
    if level not in LEVELS:
        raise ValueError(f"level must be one of {', '.join(LEVELS)}")
    units = list(_pairable(units))
    frequencies = Counter(value for unit in units for value in unit)
    delta = _difference(level, frequencies)
    if len(frequencies) < 2:
        return None
    n = sum(frequencies.values())
    observed = sum(
        count * delta(c, k)
        for (c, k), count in coincidence_matrix(units).items()
        if c != k
    )
    expected = sum(
        frequencies[c] * frequencies[k] * delta(c, k)
        for c in frequencies
        for k in frequencies
        if c != k
    )
    return 1 - (observed / n) / (expected / (n * (n - 1)))


def percent_agreement(units):
    """The observed agreement of the same paper (``A_o``), from 0 to 1: the diagonal of the coincidence matrix over
    the number of pairable values. ``None`` when there are none."""
    matched = total = 0
    for values in _pairable(units):
        matched += sum(n * (n - 1) for n in Counter(values).values()) / (
            len(values) - 1
        )
        total += len(values)
    return matched / total if total else None


# ---- distances between two answers ----


def jaccard(a, b):
    """Shared codes over all codes of two selections; ``None`` when both are empty."""
    a, b = set(a), set(b)
    union = a | b
    return len(a & b) / len(union) if union else None


def _comparable(text):
    """The same text whatever the keyboard or the text box did: NFC, and LF line breaks."""
    return unicodedata.normalize("NFC", text.replace("\r\n", "\n"))


def _levenshtein(a, b):
    """Edit distance in code points, by the bit-parallel method of G. Myers (JACM 46, 1999) in H. Hyyrö's form (2003):
    one column of the table is a pair of bit vectors, so one character of ``b`` costs a few big-integer operations.
    """
    # two annotators correcting the same text share most of its start and end
    start, shortest = 0, min(len(a), len(b))
    while start < shortest and a[start] == b[start]:
        start += 1
    end = 0
    while end < shortest - start and a[-1 - end] == b[-1 - end]:
        end += 1
    a, b = a[start : len(a) - end], b[start : len(b) - end]
    if not a or not b:
        return len(a) or len(b)
    positions = {}
    for index, char in enumerate(a):
        positions[char] = positions.get(char, 0) | (1 << index)
    mask, last = (1 << len(a)) - 1, 1 << (len(a) - 1)
    plus, minus, distance = mask, 0, len(a)
    for char in b:
        equal = positions.get(char, 0)
        vertical = equal | minus
        horizontal = (((equal & plus) + plus) ^ plus) | equal
        up = minus | (mask & ~(horizontal | plus))
        down = plus & horizontal
        if up & last:
            distance += 1
        elif down & last:
            distance -= 1
        up = (up << 1) | 1
        plus = ((down << 1) | ~(vertical | up)) & mask
        minus = up & vertical
    return distance


def normalised_edit_distance(a, b):
    """Edit distance over the length of the longer text, from 0 (the same) to 1."""
    a, b = _comparable(a), _comparable(b)
    longest = max(len(a), len(b))
    return _levenshtein(a, b) / longest if longest else 0.0


# ---- per question ----


def _shows_prefill(question, answers):
    """Whether this annotator saw a pre-filled box for the question, going by their other answers."""
    if not question.prefill_field or question.retired:
        return False
    condition = question.visible_when
    if condition is None:
        return True
    chosen = answers.get(condition.question)
    chosen = [chosen] if isinstance(chosen, str) else chosen or ()
    return not set(condition.any_of).isdisjoint(chosen)


def _answer_of(question, answers, field_texts):
    """One annotator's answer, ``None`` when missing. ``normalise_result`` gives ``None`` for a pre-filled box nobody
    changed, but that annotator did answer: with the pre-filled text. It gives ``None`` for an emptied box too, and for
    an annotation saved before the question was added, so both also count as the pre-filled text. A retired question
    is read as answered only where a changed text is stored."""
    answer = answers.get(question.name)
    if answer is None and _shows_prefill(question, answers):
        prefill = field_texts.get("f_" + question.prefill_field)
        if prefill and prefill.strip():
            return prefill
    return answer


def _counts(question, values):
    """Option code (or rating level, as a string) to the number of answers holding it, unused and deprecated ones
    included. ``None`` for the other types."""
    if question.type in CHOICE_TYPES:
        counts = {option.code: 0 for option in question.options}
    elif question.type == "rating":
        counts = {str(level): 0 for level in range(question.min, question.max + 1)}
    else:
        return None
    for value in values:
        for chosen in value if question.type == "multi_choice" else (value,):
            if str(chosen) in counts:
                counts[str(chosen)] += 1
    return counts


def _mean_over_pairs(units, distance):
    found = [distance(a, b) for unit in units for a, b in combinations(unit, 2)]
    return sum(found) / len(found) if found else None


def _agreement(question, units):
    """Metric name to ``{"value", "reason"}``; ``alpha_by_option`` holds one such pair per option code."""

    def metric(compute):
        if len(units) < MIN_TASKS:
            return {"value": None, "reason": _TOO_FEW}
        found = compute()
        return {"value": found, "reason": _NO_VARIATION if found is None else None}

    if question.type == "single_choice":
        return {
            "percent_agreement": metric(lambda: percent_agreement(units)),
            "alpha": metric(lambda: krippendorff_alpha(units)),
        }
    if question.type == "multi_choice":
        return {
            "jaccard": metric(lambda: _mean_over_pairs(units, jaccard)),
            "alpha_by_option": {
                option.code: metric(
                    lambda: krippendorff_alpha(
                        [[option.code in chosen for chosen in unit] for unit in units]
                    )
                )
                for option in question.options
            },
        }
    if question.type == "rating":
        return {
            "alpha_ordinal": metric(lambda: krippendorff_alpha(units, "ordinal")),
            "alpha_interval": metric(lambda: krippendorff_alpha(units, "interval")),
            "mean_absolute_difference": metric(
                lambda: _mean_over_pairs(units, lambda a, b: abs(a - b))
            ),
        }
    if question.type == "text" and question.prefill_field:
        return {
            "mean_edit_distance": metric(
                lambda: _mean_over_pairs(units, normalised_edit_distance)
            )
        }
    return {}


def question_stats(schema, annotations_by_task, field_texts_by_task=None):
    """Question name to ``{type, answers, tasks, pairs, counts, agreement}``, in schema order, retired ones included.

    ``annotations_by_task`` maps a task id to one ``normalise_result`` dict per annotator. ``field_texts_by_task`` maps
    it to the task data (``Task.data``); it is needed for a pre-filled question, to know what an unchanged box held.

    ``answers`` and ``counts`` cover every annotation given; ``tasks`` and ``pairs`` only the tasks where two or more
    annotators answered the question, which is what ``agreement`` is computed from.
    """
    if not isinstance(schema, Schema):
        raise TypeError("question_stats takes a parsed Schema, not raw owner JSON")
    field_texts_by_task = field_texts_by_task or {}
    stats = {}
    for question in schema.questions:
        values, units = [], []
        for task, annotations in annotations_by_task.items():
            texts = field_texts_by_task.get(task) or {}
            unit = [_answer_of(question, answers, texts) for answers in annotations]
            unit = [value for value in unit if value is not None]
            values.extend(unit)
            if len(unit) > 1:
                units.append(unit)
        stats[question.name] = {
            "type": question.type,
            "answers": len(values),
            "tasks": len(units),
            "pairs": sum(len(unit) * (len(unit) - 1) // 2 for unit in units),
            "counts": _counts(question, values),
            "agreement": _agreement(question, units),
        }
    return stats


def _changed(question, before, after):
    if question.type == "text" and before is not None and after is not None:
        return _comparable(before) != _comparable(after)
    return before != after


def reviewer_change_rates(schema, pairs):
    """Question name to ``{type, compared, changed, rate}``: how often the final answer differs from the annotator's.

    ``pairs`` holds ``(annotator_answers, final_answers)``, both from ``normalise_result``. A question is compared when
    either of the two answered it (a pre-filled box also when it was shown to either, so that leaving it as it was
    counts as agreement); ``rate`` is ``None`` when none was.
    """
    if not isinstance(schema, Schema):
        raise TypeError("reviewer_change_rates takes a parsed Schema")
    pairs = list(pairs)
    rates = {}
    for question in schema.questions:
        compared = changed = 0
        for before, after in pairs:
            first, last = before.get(question.name), after.get(question.name)
            saw_prefill = _shows_prefill(question, before) or _shows_prefill(
                question, after
            )
            if first is None and last is None and not saw_prefill:
                continue
            compared += 1
            changed += _changed(question, first, last)
        rates[question.name] = {
            "type": question.type,
            "compared": compared,
            "changed": changed,
            "rate": changed / compared if compared else None,
        }
    return rates
