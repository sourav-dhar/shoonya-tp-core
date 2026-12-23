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
``text``           ``mean_edit_distance`` over pairs, only with ``prefill_field`` (limits below)
``number``, spans  no agreement measure
=================  ================================================================================

One ``question_stats`` call has a fixed allowance for comparing texts (``MAX_DISTANCE_WORK``), and two texts may
differ over at most ``MAX_DISTANCE_CHARS`` characters; past either, ``mean_edit_distance`` is ``None`` with the reason.
A ``deadline`` leaves out, with the reason ``OUT_OF_TIME``, every agreement value not yet started when it passes.

``disagreeing_questions(schema, annotations, field_texts, handed_in)`` names the questions of one task that its
annotators answered differently (card P8-4), with the same idea of an answer as the measures above.

Its input is what ``normalise.normalise_result`` returns, one dict per annotator. Choosing the annotations (annotator
stage, submitted, projects with two or more annotators per task) is the caller's work.

Pure Python, no Django.
"""

import time
import unicodedata
from collections import Counter
from itertools import combinations

from .generator import has_nothing_to_show
from .spec import CHOICE_TYPES, Schema

LEVELS = ("nominal", "ordinal", "interval")
MIN_TASKS = 30  # agreement is not shown for fewer tasks with two or more answers
_TOO_FEW = f"fewer than {MIN_TASKS} tasks with two or more answers"
_NO_VARIATION = "no variation"

# Limits of the edit distance. They count characters, not seconds, so the same answers always give the same result.
MAX_DISTANCE_CHARS = 10000  # the shorter of the two differing stretches; bounds the memory to about 12 MB
# one unit is about 0.35 ns on a developer's machine, so the allowance is one to two seconds there
MAX_DISTANCE_WORK = 4 * 10**9
_STEP_WORK = 2700  # the fixed part of one character of the bit-parallel loop
_READ_WORK = 100  # normalising and trimming one character
_TOO_LONG = "texts too long to compare"
_TOO_MUCH = "too much text to compare"
OUT_OF_TIME = "too much to compute in time"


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
        # in units of the range, which does not change alpha (the paper, page 6) and keeps tiny differences from
        # squaring to zero
        span = max(frequencies) - min(frequencies)
        return lambda c, k: ((c - k) / span) ** 2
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
    if len(frequencies) < 2:
        return None
    delta = _difference(level, frequencies)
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


def _alphas_of_choosing(units):
    """``{code: alpha}`` of "chose it or not" over units of selections, in one pass over what was selected: with two
    values only, ``observed`` of ``krippendorff_alpha`` is ``2 * sum(ones * others / (m - 1))`` over the units and
    ``expected`` is ``2 * ones * others`` over all. A code nobody or everybody chose has none."""
    total = 0
    chosen, apart = Counter(), Counter()
    for unit in units:
        size = len(unit)
        total += size
        for code, ones in Counter(code for codes in unit for code in codes).items():
            chosen[code] += ones
            apart[code] += ones * (size - ones) / (size - 1)
    return {
        code: 1 - apart[code] * (total - 1) / (ones * (total - ones))
        for code, ones in chosen.items()
        if ones < total
    }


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
    """Shared codes over all codes of two selections; 1 when both are empty, being the same selection."""
    a, b = set(a), set(b)
    union = a | b
    return len(a & b) / len(union) if union else 1.0


def _comparable(text):
    """The same text whatever the keyboard or the text box did: NFC, and LF line breaks."""
    return unicodedata.normalize("NFC", text.replace("\r\n", "\n"))


def _shared_start(a, b):
    """The length of the common prefix, by halving: each step is one comparison of slices."""
    low, high = 0, min(len(a), len(b))
    while low < high:
        middle = (low + high + 1) // 2
        if a[low:middle] == b[low:middle]:
            low = middle
        else:
            high = middle - 1
    return low


def _differing(a, b):
    """``a`` and ``b`` without their common start and end, the shorter first. Two annotators correcting the same text
    share most of it."""
    start = _shared_start(a, b)
    a, b = a[start:], b[start:]
    end = _shared_start(a[::-1], b[::-1])
    return sorted((a[: len(a) - end], b[: len(b) - end]), key=len)


def _levenshtein(a, b):
    """Edit distance in code points, by the bit-parallel method of G. Myers (JACM 46, 1999) in H. Hyyrö's form (2003):
    one column of the table is a pair of bit vectors, so one character of ``b`` costs a few big-integer operations.
    The vectors are as long as ``a``, which should be the shorter."""
    if not a:
        return len(b)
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


class _Skipped(Exception):
    """A metric that is not computed; the argument is the reason."""


class _Allowance:
    """What is left of one call's ``MAX_DISTANCE_WORK``."""

    def __init__(self):
        self.left = MAX_DISTANCE_WORK

    def spend(self, work):
        if work > self.left:
            raise _Skipped(_TOO_MUCH)
        self.left -= work


def _distance(a, b, allowance=None):
    if a == b:
        return 0.0
    if allowance:
        allowance.spend((len(a) + len(b)) * _READ_WORK)
    a, b = _comparable(a), _comparable(b)
    longest = max(len(a), len(b))
    short, long = _differing(a, b)
    if allowance and short:
        if len(short) > MAX_DISTANCE_CHARS:
            raise _Skipped(_TOO_LONG)
        allowance.spend(len(long) * (len(short) + _STEP_WORK))
    return _levenshtein(short, long) / longest if longest else 0.0


def normalised_edit_distance(a, b):
    """Edit distance over the length of the longer text, from 0 (the same) to 1. It has no limit of its own."""
    return _distance(a, b)


# ---- per question ----


def _was_shown(question, answers):
    """Whether this annotator's form showed the question, going by their other answers. A retired question, and one
    with no option left, is taken as not shown: only what is stored counts for it."""
    if question.retired or has_nothing_to_show(question):
        return False
    condition = question.visible_when
    if condition is None:
        return True
    chosen = answers.get(condition.question)
    chosen = [chosen] if isinstance(chosen, str) else chosen or ()
    return not set(condition.any_of).isdisjoint(chosen)


def _answer_of(question, answers, field_texts):
    """One annotator's answer, ``None`` when missing.

    ``normalise_result`` also gives ``None`` in two cases where the annotator who was shown the question did answer:
    an optional multiple choice with nothing selected (``[]``), and a pre-filled box nobody changed (the pre-filled
    text, unless that is blank). It cannot tell these from an emptied box, or from an annotation saved before the
    question was added, so those read the same way."""
    answer = answers.get(question.name)
    if answer is not None or not _was_shown(question, answers):
        return answer
    if question.type == "multi_choice" and not question.required:
        return []
    if question.prefill_field:
        prefill = field_texts.get("f_" + question.prefill_field)
        if prefill and prefill.strip():
            return prefill
    return None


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


def within(window, at):
    """Whether ``at`` is inside ``(since, until)``, either of which may be None."""
    since, until = window
    return (since is None or at >= since) and (until is None or at < until)


def _agreement(question, units, times, windows, allowance, deadline):
    """Metric name to ``{"value", "reason"}``; ``alpha_by_option`` holds one such pair per option code. ``windows``
    maps an option code to when it could be chosen, for the codes that not every annotator could choose; ``times``
    then says, unit for unit, when each value was handed in."""

    def late():
        return deadline is not None and time.monotonic() >= deadline

    def metric(compute):
        if len(units) < MIN_TASKS:
            return {"value": None, "reason": _TOO_FEW}
        if late():
            return {"value": None, "reason": OUT_OF_TIME}
        try:
            found = compute()
        except _Skipped as skipped:
            return {"value": None, "reason": skipped.args[0]}
        return {"value": found, "reason": _NO_VARIATION if found is None else None}

    if question.type == "single_choice":
        return {
            "percent_agreement": metric(lambda: percent_agreement(units)),
            "alpha": metric(lambda: krippendorff_alpha(units)),
        }
    if question.type == "multi_choice":
        jaccard_mean = metric(lambda: _mean_over_pairs(units, jaccard))
        shared = {}

        def of_option(code):
            window = windows.get(code)
            if window is None:
                if not shared and len(units) >= MIN_TASKS and not late():
                    shared["alphas"] = _alphas_of_choosing(units)
                return metric(lambda: shared["alphas"].get(code))
            if late():
                return metric(lambda: None)
            # only who could choose it, or did all the same
            kept = [
                [v for v, at in zip(unit, ats) if code in v or within(window, at)]
                for unit, ats in zip(units, times)
            ]
            kept = [unit for unit in kept if len(unit) > 1]
            if len(kept) < MIN_TASKS:
                return {"value": None, "reason": _TOO_FEW}
            return metric(lambda: _alphas_of_choosing(kept).get(code))

        return {
            "jaccard": jaccard_mean,
            "alpha_by_option": {o.code: of_option(o.code) for o in question.options},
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
                lambda: _mean_over_pairs(units, lambda a, b: _distance(a, b, allowance))
            )
        }
    return {}


def question_stats(
    schema,
    annotations_by_task,
    field_texts_by_task=None,
    handed_in_by_task=None,
    option_windows=None,
    deadline=None,
):
    """Question name to ``{type, answers, tasks, pairs, counts, agreement}``, in schema order, retired ones included.

    ``annotations_by_task`` maps a task id to one ``normalise_result`` dict per annotator. ``field_texts_by_task`` maps
    it to the task data (``Task.data``); it is needed for a pre-filled question, to know what an unchanged box held.

    ``option_windows`` maps ``(question name, option code)`` of a multiple choice to ``(since, until)``, for an option
    added or deprecated while the project ran: its alpha covers only the annotations handed in while it could be
    chosen, and those that hold it. ``handed_in_by_task`` then maps a task id to one time per annotation.
    ``deadline`` is a ``time.monotonic()`` value, see the module docstring.

    ``answers`` and ``counts`` cover every annotation given; ``tasks`` and ``pairs`` only the tasks where two or more
    annotators answered the question, which is what ``agreement`` is computed from.
    """
    if not isinstance(schema, Schema):
        raise TypeError("question_stats takes a parsed Schema, not raw owner JSON")
    field_texts_by_task = field_texts_by_task or {}
    option_windows = option_windows or {}
    allowance = _Allowance()
    stats = {}
    for question in schema.questions:
        windows = {
            o.code: option_windows[question.name, o.code]
            for o in question.options
            if (question.name, o.code) in option_windows
        }
        timed = question.type == "multi_choice" and bool(windows)
        values, units, times = [], [], []
        for task, annotations in annotations_by_task.items():
            texts = field_texts_by_task.get(task) or {}
            found = [_answer_of(question, answers, texts) for answers in annotations]
            unit = [value for value in found if value is not None]
            values.extend(unit)
            if len(unit) > 1:
                units.append(unit)
                if timed:
                    both = zip(found, handed_in_by_task[task])
                    times.append([at for value, at in both if value is not None])
        stats[question.name] = {
            "type": question.type,
            "answers": len(values),
            "tasks": len(units),
            "pairs": sum(len(unit) * (len(unit) - 1) // 2 for unit in units),
            "counts": _counts(question, values),
            "agreement": _agreement(
                question, units, times, windows, allowance, deadline
            ),
        }
    return stats


def _changed(question, before, after):
    if before == after:
        return False
    if question.type == "text" and before is not None and after is not None:
        return _comparable(before) != _comparable(after)
    return True


def _offered(windows, name, code, at):
    """Whether an annotation handed in ``at`` could choose ``code``."""
    window = windows.get((name, code))
    return window is None or within(window, at)


def _places(question, value):
    """Code to where it was given: the marked stretches of a label, or just "ticked" for an option."""
    if question.type == "multi_choice":
        return {code: {True} for code in value}
    places = {}
    for span in value:
        for code in span["labels"]:
            places.setdefault(code, set()).add((span["start"], span["end"]))
    return places


def _differ(question, values, windows):
    """Whether ``values``, ``(answer, handed in at)`` of two or more annotators, are not all one answer, leaving out
    what somebody was not offered."""
    name = question.name
    if question.type == "single_choice":
        # two picks differ when at least one of the two people could have made the other's: not so when one choice
        # was replaced by another in between
        return any(
            first != second
            and (
                _offered(windows, name, second, first_at)
                or _offered(windows, name, first, second_at)
            )
            for (first, first_at), (second, second_at) in combinations(values, 2)
        )
    if question.type not in ("multi_choice", "span_labels"):
        first = values[0][0]
        return any(_changed(question, first, value) for value, _ in values[1:])
    held = [(_places(question, value), at) for value, at in values]
    for code in {code for places, _ in held for code in places}:
        # those who gave it, and those who could have and did not
        compared = [
            places.get(code, set())
            for places, at in held
            if code in places or _offered(windows, name, code, at)
        ]
        if any(other != compared[0] for other in compared[1:]):
            return True
    return False


def disagreeing_questions(schema, annotations, field_texts, handed_in, windows=None):
    """The names, in form order, of the questions of one task that two annotators answered differently.

    ``annotations`` holds one ``normalise_result`` dict per annotator, ``handed_in`` when each was handed in, and
    ``field_texts`` is the task data. ``windows`` maps ``(question name, None)``, or ``(question name, code)`` of an
    option or a span label, to ``(since, until)`` for what was not offered all along: whoever was not offered a
    question is not read as having left it empty, and whoever was not offered a choice or a label is not said to
    differ from someone who gave it.

    As in ``question_stats``, only those who answered are compared (nothing ticked in an optional multiple choice and
    an unchanged pre-filled box are answers). A removed question is not compared, and neither is free text without a
    pre-fill: two people are not expected to write the same comment.
    """
    if not isinstance(schema, Schema):
        raise TypeError("disagreeing_questions takes a parsed Schema")
    windows = windows or {}
    names = []
    for question in compared_questions(schema):
        window = windows.get((question.name, None))
        values = []
        for answers, at in zip(annotations, handed_in):
            stored = answers.get(question.name) is not None
            if window is None or stored or within(window, at):
                value = _answer_of(question, answers, field_texts or {})
                if value is not None:
                    values.append((value, at))
        if len(values) > 1 and _differ(question, values, windows):
            names.append(question.name)
    return names


def compared_questions(schema):
    """The questions ``disagreeing_questions`` looks at."""
    return [
        question
        for question in schema.questions
        if not question.retired and (question.type != "text" or question.prefill_field)
    ]


def reviewer_change_rates(schema, pairs):
    """Question name to ``{type, compared, changed, rate}``: how often the final answer differs from the annotator's.

    ``pairs`` holds ``(annotator_answers, final_answers, field_texts)``: the first two from ``normalise_result``, the
    third the task data, as for ``question_stats``. It may be left out; an unchanged pre-filled box is then missing.
    A question is compared when either side answered it, by the same rule as ``question_stats``: nothing selected in a
    shown optional multiple choice and a pre-filled box left alone are answers. ``rate`` is ``None`` when none was.
    """
    if not isinstance(schema, Schema):
        raise TypeError("reviewer_change_rates takes a parsed Schema")
    pairs = [
        (before, after, (texts[0] if texts else None) or {})
        for before, after, *texts in pairs
    ]
    rates = {}
    for question in schema.questions:
        compared = changed = 0
        for before, after, texts in pairs:
            first = _answer_of(question, before, texts)
            last = _answer_of(question, after, texts)
            if first is None and last is None:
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
