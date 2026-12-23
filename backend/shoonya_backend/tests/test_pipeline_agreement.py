"""P3-4a: agreement between annotators and answer counts (design spec B.9), as pure functions.

The reference values are the worked examples of

    Klaus Krippendorff, "Computing Krippendorff's Alpha-Reliability" (2011.1.25, literature updated 2013.9.13),
    https://www.asc.upenn.edu/sites/default/files/2021-03/Computing%20Krippendorff%27s%20Alpha-Reliability.pdf
    (also https://repository.upenn.edu/asc_papers/43)

sections A (binary, two observers), B (nominal, two observers) and C/D (four observers, twelve units, missing data,
with the coincidence matrix and the nominal, ordinal and interval values as printed there). The other properties are
checked against the plain definition over all pairs of values, written here a second time on purpose.
"""

import json
import random
import time
import tracemalloc
import unicodedata
from itertools import permutations

from django.test import SimpleTestCase

from projects.annotation_schema.agreement import (
    MIN_TASKS,
    coincidence_matrix,
    jaccard,
    krippendorff_alpha,
    normalised_edit_distance,
    percent_agreement,
    question_stats,
    reviewer_change_rates,
)
from projects.annotation_schema.normalise import normalise_result
from projects.annotation_schema.spec import parse_schema
from projects.annotation_schema.task_data import task_data_for


def units(*rows):
    """Reliability data written as the paper prints it (one row per observer, ``.`` for missing) to units."""
    split = [row.split() for row in rows]
    return [
        [None if value == "." else int(value) for value in column]
        for column in zip(*split)
    ]


# section A: Meg and Owen, ten items
BINARY = units("0 1 0 0 0 0 0 0 1 0", "1 1 1 0 0 1 0 0 0 0")

# section B: Ben and Gerry, twelve items
TWO_OBSERVERS = [
    list(pair) for pair in zip("a a b b d c c c e d d a".split(), "babbbcccedddd")
]

# section C: observers A to D, twelve units
FOUR_OBSERVERS = units(
    "1 2 3 3 2 1 4 1 2 . . .",
    "1 2 3 3 2 2 4 1 2 5 . 3",
    ". 3 3 3 2 3 4 2 2 5 1 .",
    "1 2 3 3 2 4 4 1 2 5 1 .",
)


def alpha_by_definition(data, delta):
    """1 - D_o / D_e over every ordered pair of pairable values (the paper's section E without the matrix)."""
    pairable = [[v for v in unit if v is not None] for unit in data]
    pairable = [unit for unit in pairable if len(unit) > 1]
    values = [v for unit in pairable for v in unit]
    n = len(values)
    observed = sum(
        sum(delta(c, k) for c, k in permutations(unit, 2)) / (len(unit) - 1)
        for unit in pairable
    )
    expected = sum(delta(c, k) for c, k in permutations(values, 2))
    if not expected:
        return None
    return 1 - (observed / n) / (expected / (n * (n - 1)))


class PublishedExampleTests(SimpleTestCase):
    def test_alpha_matches_published_examples(self):
        for data, level, printed in (
            (BINARY, "nominal", 0.095),  # section A, page 3
            (TWO_OBSERVERS, "nominal", 0.692),  # section B, page 4
            (FOUR_OBSERVERS, "nominal", 0.743),  # sections C and D, pages 5 and 8
            (FOUR_OBSERVERS, "ordinal", 0.815),  # section D, page 8
            (FOUR_OBSERVERS, "interval", 0.849),  # section D, page 8
        ):
            with self.subTest(level=level, printed=printed):
                self.assertEqual(round(krippendorff_alpha(data, level), 3), printed)

    def test_coincidence_matrix_is_the_printed_one(self):
        # section C, page 4: rows and columns are the values 1 to 5
        third = 1 / 3
        printed = (
            (7, 4 * third, third, third, 0),
            (4 * third, 10, 4 * third, third, 0),
            (third, 4 * third, 8, third, 0),
            (third, third, third, 4, 0),
            (0, 0, 0, 0, 3),
        )
        matrix = coincidence_matrix(FOUR_OBSERVERS)
        for c in range(1, 6):
            for k in range(1, 6):
                with self.subTest(c=c, k=k):
                    self.assertAlmostEqual(matrix.get((c, k), 0), printed[c - 1][k - 1])
        margins = [sum(matrix.get((c, k), 0) for k in range(1, 6)) for c in range(1, 6)]
        for margin, expected in zip(margins, (9, 13, 10, 5, 3)):
            self.assertAlmostEqual(margin, expected)
        self.assertAlmostEqual(sum(matrix.values()), 40)  # n, the pairable values

    def test_percent_agreement_is_the_observed_agreement_of_the_examples(self):
        # section B: the diagonal of the coincidence matrix holds 18 of 24; section C: 32 of 40
        self.assertAlmostEqual(percent_agreement(TWO_OBSERVERS), 18 / 24)
        self.assertAlmostEqual(percent_agreement(FOUR_OBSERVERS), 32 / 40)

    def test_an_unused_rank_does_not_matter(self):
        # section D, page 6: the ordinal difference depends only on the values used
        spread = [[None if v is None else v * 10 for v in u] for u in FOUR_OBSERVERS]
        self.assertAlmostEqual(
            krippendorff_alpha(spread, "ordinal"),
            krippendorff_alpha(FOUR_OBSERVERS, "ordinal"),
        )


class DefinitionTests(SimpleTestCase):
    def test_alpha_equals_the_definition_on_random_data(self):
        rng = random.Random(20261223)
        for trial in range(200):
            data = [
                [rng.choice((None, 1, 2, 3, 5, 8)) for _ in range(rng.randint(1, 5))]
                for _ in range(rng.randint(1, 12))
            ]
            counts = {}
            for unit in data:
                given = [v for v in unit if v is not None]
                if len(given) > 1:
                    for v in given:
                        counts[v] = counts.get(v, 0) + 1

            def ordinal(c, k):
                low, high = min(c, k), max(c, k)
                between = sum(n for v, n in counts.items() if low <= v <= high)
                return (between - (counts[c] + counts[k]) / 2) ** 2

            for level, delta in (
                ("nominal", lambda c, k: int(c != k)),
                ("ordinal", ordinal),
                ("interval", lambda c, k: (c - k) ** 2),
            ):
                with self.subTest(trial=trial, level=level):
                    expected = alpha_by_definition(data, delta)
                    got = krippendorff_alpha(data, level)
                    if expected is None:
                        self.assertIsNone(got)
                    else:
                        self.assertAlmostEqual(got, expected)

    def test_perfect_agreement_is_one_and_no_variation_is_none(self):
        perfect = [[1, 1, 1], [2, 2], [3, 3, None]]
        for level in ("nominal", "ordinal", "interval"):
            self.assertEqual(krippendorff_alpha(perfect, level), 1.0)
            self.assertIsNone(krippendorff_alpha([[4, 4], [4, 4, 4]], level))
        self.assertEqual(percent_agreement(perfect), 1.0)
        self.assertEqual(percent_agreement([["a", "a"]]), 1.0)

    def test_units_with_fewer_than_two_values_are_skipped(self):
        lone = [[9], [None, 7], [None, None], []]
        self.assertEqual(
            krippendorff_alpha(FOUR_OBSERVERS + lone, "interval"),
            krippendorff_alpha(FOUR_OBSERVERS, "interval"),
        )
        self.assertEqual(
            percent_agreement(FOUR_OBSERVERS + lone), percent_agreement(FOUR_OBSERVERS)
        )
        self.assertIsNone(krippendorff_alpha(lone, "nominal"))
        self.assertIsNone(percent_agreement(lone))
        self.assertEqual(coincidence_matrix(lone), {})

    def test_tiny_differences_are_still_differences(self):
        # their squares underflow to zero; alpha does not depend on the unit (section D, page 6)
        for level in ("ordinal", "interval"):
            with self.subTest(level=level):
                self.assertEqual(
                    krippendorff_alpha([[0, 0], [1e-200, 1e-200]], level), 1.0
                )
                self.assertAlmostEqual(
                    krippendorff_alpha([[0, 1e-200], [0, 1e-200]], level),
                    krippendorff_alpha([[0, 1], [0, 1]], level),
                )

    def test_an_unknown_level_and_text_as_a_number_are_refused(self):
        with self.assertRaises(ValueError):
            krippendorff_alpha(FOUR_OBSERVERS, "ratio")
        for level in ("ordinal", "interval"):
            with self.assertRaises(TypeError):
                krippendorff_alpha([["low", "high"]], level)

    def test_jaccard(self):
        self.assertEqual(jaccard(["a", "b", "c"], ["b", "c", "d"]), 0.5)
        self.assertEqual(jaccard(["a"], ["a"]), 1.0)
        self.assertEqual(jaccard(["a"], ["b"]), 0.0)
        self.assertEqual(jaccard(["a"], []), 0.0)
        self.assertEqual(jaccard([], []), 1.0)  # the same selection


def levenshtein_by_table(a, b):
    previous = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        row = [i]
        for j, y in enumerate(b, 1):
            row.append(min(previous[j] + 1, row[-1] + 1, previous[j - 1] + (x != y)))
        previous = row
    return previous[-1]


class EditDistanceTests(SimpleTestCase):
    def test_known_distances(self):
        self.assertAlmostEqual(normalised_edit_distance("kitten", "sitting"), 3 / 7)
        self.assertEqual(normalised_edit_distance("", ""), 0.0)
        self.assertEqual(normalised_edit_distance("", "abc"), 1.0)
        self.assertEqual(normalised_edit_distance("same", "same"), 0.0)

    def test_it_equals_the_table_method_on_random_strings(self):
        rng = random.Random(7)
        alphabet = "abকখ \U00011103"
        for trial in range(600):
            a, b = (
                "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 90)))
                for _ in range(2)
            )
            if trial % 3 == 0:  # a small correction of a, as between two annotators
                b = a[: len(a) // 2] + b[:3] + a[len(a) // 2 :]
            longest = max(len(a), len(b))
            expected = levenshtein_by_table(a, b) / longest if longest else 0.0
            self.assertAlmostEqual(
                normalised_edit_distance(a, b), expected, msg=repr((a, b))
            )

    def test_the_same_text_in_another_encoding_is_not_a_difference(self):
        # U+09CB against its two parts U+09C7 U+09BE, and CRLF against LF
        self.assertEqual(normalised_edit_distance("ক\u09cb", "ক\u09c7\u09be"), 0.0)
        self.assertEqual(normalised_edit_distance("a\r\nb", "a\nb"), 0.0)

    def test_long_texts_are_fast(self):
        a = "abcdefghij" * 2000
        b = "jihgfedcba" * 2000
        started = time.perf_counter()
        self.assertGreater(normalised_edit_distance(a, b), 0.5)
        self.assertLess(time.perf_counter() - started, 10)


def options(*codes, deprecated=()):
    return [
        dict({"code": code, "label": code.title()}, deprecated=code in deprecated)
        for code in codes
    ]


FORM = {
    "format": 1,
    "title": "Agreement",
    "fields": [
        {"name": "text", "title": "Document", "type": "long_text", "primary": True},
        {"name": "draft", "title": "Draft", "type": "text"},
    ],
    "questions": [
        {
            "name": "decision",
            "title": "Keep it?",
            "type": "single_choice",
            "options": options("keep", "drop", "unsure", deprecated=("unsure",)),
        },
        {
            "name": "reasons",
            "title": "Why?",
            "type": "multi_choice",
            "options": options("spam", "adult", "garbled"),
        },
        {"name": "quality", "title": "Quality", "type": "rating", "min": 1, "max": 5},
        {"name": "count", "title": "Errors", "type": "number", "min": 0, "max": 100},
        {"name": "note", "title": "Comment", "type": "text"},
        {
            "name": "corrected",
            "title": "Corrected",
            "type": "text",
            "target": "draft",
            "prefill_field": "draft",
            "visible_when": {"question": "decision", "any_of": ["keep"]},
        },
        {
            "name": "marks",
            "title": "Names",
            "type": "span_labels",
            "labels": options("person", "place"),
        },
        {
            "name": "old",
            "title": "Old question",
            "type": "single_choice",
            "retired": True,
            "options": options("yes", "no"),
        },
    ],
}
NAMES = [question["name"] for question in FORM["questions"]]
FEW = "fewer than 30 tasks with two or more answers"


def schema():
    return parse_schema(FORM, server_managed=True)


def answers(**given):
    """An answer dict as ``normalise_result`` returns it."""
    return dict(dict.fromkeys(NAMES), **given)


def by_task(*groups):
    """``by_task((n, [answers, answers]), ...)``: ``n`` tasks with those annotators each."""
    tasks = {}
    for count, annotators in groups:
        for _ in range(count):
            tasks[len(tasks) + 1] = list(annotators)
    return tasks


def stats(tasks, **kwargs):
    return question_stats(schema(), tasks, **kwargs)


def value(metric):
    assert metric["reason"] is None, metric
    return metric["value"]


class QuestionStatsTests(SimpleTestCase):
    def test_single_choice(self):
        keep, drop = answers(decision="keep"), answers(decision="drop")
        found = stats(by_task((20, [keep, keep]), (5, [drop, drop]), (5, [keep, drop])))
        self.assertEqual(list(found), NAMES, "every question, retired ones too")
        decision = found["decision"]
        self.assertEqual(decision["type"], "single_choice")
        self.assertEqual(
            (decision["answers"], decision["tasks"], decision["pairs"]), (60, 30, 30)
        )
        self.assertAlmostEqual(
            value(decision["agreement"]["percent_agreement"]), 25 / 30
        )
        # n 60, 45 keep, 15 drop, 5 disagreeing tasks: 1 - (10 / 60) / (2 * 45 * 15 / (60 * 59))
        self.assertAlmostEqual(value(decision["agreement"]["alpha"]), 76 / 135)
        json.dumps(found)

    def test_stats_counts_per_option_with_deprecated_codes(self):
        found = stats(
            by_task(
                (2, [answers(decision="unsure", reasons=["spam", "adult"], quality=2)]),
                (1, [answers(decision="keep", reasons=["spam"], old="no", count=7)]),
                (1, [answers()]),
            )
        )
        self.assertEqual(
            found["decision"]["counts"], {"keep": 1, "drop": 0, "unsure": 2}
        )
        self.assertEqual(
            found["reasons"]["counts"], {"spam": 3, "adult": 2, "garbled": 0}
        )
        self.assertEqual(
            found["quality"]["counts"], {"1": 0, "2": 2, "3": 0, "4": 0, "5": 0}
        )
        self.assertEqual(found["old"]["counts"], {"yes": 0, "no": 1})
        self.assertEqual(found["count"]["answers"], 1)
        for name in ("count", "note", "corrected", "marks"):
            self.assertIsNone(found[name]["counts"], name)

    def test_alpha_by_option_equals_alpha_of_each_option_alone(self):
        codes = ["spam", "adult", "garbled"]
        rng = random.Random(7)
        for trial in range(20):
            data = {
                task: [
                    answers(
                        reasons=sorted(rng.sample(codes, rng.randint(0, trial % 4)))
                    )
                    for _ in range(rng.randint(2, 4))
                ]
                for task in range(40)
            }
            found = stats(data)["reasons"]["agreement"]["alpha_by_option"]
            for code in codes:
                expected = krippendorff_alpha(
                    [
                        [code in (one["reasons"] or []) for one in u]
                        for u in data.values()
                    ]
                )
                if expected is None:
                    self.assertIsNone(found[code]["value"])
                else:
                    self.assertAlmostEqual(found[code]["value"], expected, msg=code)

    def test_multi_choice_per_option_alpha_and_jaccard(self):
        one = answers(reasons=["spam", "adult"])
        other = answers(reasons=["spam"])
        reasons = stats(by_task((30, [one, other])))["reasons"]
        self.assertAlmostEqual(value(reasons["agreement"]["jaccard"]), 0.5)
        per_option = reasons["agreement"]["alpha_by_option"]
        # every task: one says adult, the other does not: 1 - 1 / (2 * 30 * 30 / (60 * 59))
        self.assertAlmostEqual(value(per_option["adult"]), -29 / 30)
        for code in ("spam", "garbled"):  # everybody, and nobody
            self.assertEqual(
                per_option[code], {"value": None, "reason": "no variation"}
            )

    def test_nothing_selected_in_a_shown_optional_question_is_an_answer(self):
        one, none = answers(reasons=["spam"]), answers()
        reasons = stats(by_task((15, [one, none]), (15, [none, none])))["reasons"]
        self.assertEqual(
            (reasons["answers"], reasons["tasks"], reasons["pairs"]), (60, 30, 30)
        )
        self.assertEqual(reasons["counts"]["spam"], 15)
        # two empty selections are the same selection
        self.assertAlmostEqual(value(reasons["agreement"]["jaccard"]), 0.5)
        # 60 values, 15 yes, 15 disagreeing tasks: 1 - (30 / 60) / (2 * 15 * 45 / (60 * 59))
        self.assertAlmostEqual(
            value(reasons["agreement"]["alpha_by_option"]["spam"]), -14 / 45
        )
        rates = reviewer_change_rates(schema(), [(none, none), (none, one)])["reasons"]
        self.assertEqual((rates["compared"], rates["changed"]), (2, 1))

    def test_nothing_selected_is_missing_when_required_hidden_or_retired(self):
        for change in (
            {"required": True},
            {"visible_when": {"question": "decision", "any_of": ["drop"]}},
            {"retired": True},
        ):
            with self.subTest(change=change):
                form = dict(FORM, questions=[dict(q) for q in FORM["questions"]])
                form["questions"][1].update(change)
                data = parse_schema(form, server_managed=True)
                none = answers(decision="keep")
                found = question_stats(data, by_task((30, [none, none])))["reasons"]
                self.assertEqual((found["answers"], found["tasks"]), (0, 0))
                rates = reviewer_change_rates(data, [(none, none)])["reasons"]
                self.assertEqual(rates["compared"], 0)

    def test_rating(self):
        def q(level):
            return answers(quality=level)

        quality = stats(
            by_task((10, [q(1), q(1)]), (10, [q(2), q(4)]), (10, [q(5), q(4)]))
        )["quality"]
        data = [[1, 1]] * 10 + [[2, 4]] * 10 + [[5, 4]] * 10
        agreement = quality["agreement"]
        self.assertAlmostEqual(value(agreement["mean_absolute_difference"]), 1.0)
        for level in ("ordinal", "interval"):
            self.assertAlmostEqual(
                value(agreement["alpha_" + level]), krippendorff_alpha(data, level)
            )

    def test_three_annotators_make_three_pairs(self):
        def q(level):
            return answers(quality=level)

        quality = stats(by_task((30, [q(1), q(2), q(4)])))["quality"]
        self.assertEqual(
            (quality["answers"], quality["tasks"], quality["pairs"]), (90, 30, 90)
        )
        self.assertAlmostEqual(
            value(quality["agreement"]["mean_absolute_difference"]), 2.0
        )

    def test_edit_distance_of_corrected_text(self):
        data = schema()
        texts = {
            task: task_data_for(data, {"text": "T", "draft": "abcd"}, "Bengali", task)
            for task in range(1, 41)
        }
        unchanged = answers(decision="keep")
        corrected = answers(decision="keep", corrected="abXd")
        dropped = answers(decision="drop")  # the box is hidden: no answer
        tasks = by_task((30, [unchanged, corrected]), (10, [corrected, dropped]))
        found = question_stats(data, tasks, field_texts_by_task=texts)["corrected"]
        self.assertEqual(
            (found["answers"], found["tasks"], found["pairs"]), (70, 30, 30)
        )
        self.assertAlmostEqual(value(found["agreement"]["mean_edit_distance"]), 0.25)
        # without the task texts an unchanged box cannot be compared
        blind = question_stats(data, tasks)["corrected"]
        self.assertEqual((blind["answers"], blind["tasks"]), (40, 0))
        self.assertIsNone(blind["agreement"]["mean_edit_distance"]["value"])

    def test_a_retired_prefilled_box_is_not_read_as_unchanged(self):
        form = dict(FORM, questions=[dict(q) for q in FORM["questions"]])
        form["questions"][5]["retired"] = True
        data = parse_schema(form, server_managed=True)
        texts = {
            task: task_data_for(data, {"text": "T", "draft": "abcd"}, "Bengali", task)
            for task in range(1, 31)
        }
        one = answers(decision="keep")
        found = question_stats(data, by_task((30, [one, one])), texts)["corrected"]
        self.assertEqual((found["answers"], found["tasks"]), (0, 0))
        rates = reviewer_change_rates(data, [(one, one)])["corrected"]
        self.assertEqual(rates["compared"], 0)

    def test_no_agreement_for_number_free_text_and_spans(self):
        one = answers(count=1, note="x", marks=[])
        found = stats(by_task((30, [one, one])))
        for name in ("count", "note", "marks"):
            self.assertEqual(found[name]["agreement"], {}, name)

    def test_agreement_hidden_below_30_tasks(self):
        self.assertEqual(MIN_TASKS, 30)
        keep, drop = answers(decision="keep"), answers(decision="drop")
        lone = by_task((29, [keep, drop]), (50, [keep]))
        decision = stats(lone)["decision"]
        self.assertEqual(decision["tasks"], 29)
        self.assertEqual(
            decision["agreement"],
            {
                "percent_agreement": {"value": None, "reason": FEW},
                "alpha": {"value": None, "reason": FEW},
            },
        )
        self.assertEqual(decision["counts"]["keep"], 79, "counts are always shown")
        shown = stats(by_task((30, [keep, drop])))["decision"]["agreement"]
        self.assertEqual(value(shown["percent_agreement"]), 0.0)

    def test_no_variation_has_a_reason(self):
        keep = answers(decision="keep")
        agreement = stats(by_task((30, [keep, keep])))["decision"]["agreement"]
        self.assertEqual(value(agreement["percent_agreement"]), 1.0)
        self.assertEqual(agreement["alpha"], {"value": None, "reason": "no variation"})

    def test_no_tasks(self):
        found = stats({})
        self.assertEqual(found["decision"]["answers"], 0)
        self.assertEqual(found["decision"]["agreement"]["alpha"]["reason"], FEW)

    def test_raw_owner_json_is_refused(self):
        with self.assertRaises(TypeError):
            question_stats(FORM, {})
        with self.assertRaises(TypeError):
            reviewer_change_rates(FORM, [])

    def test_from_stored_results_through_the_normaliser(self):
        data = schema()
        texts = task_data_for(data, {"text": "T", "draft": "abcd"}, "Bengali", 1)

        def stored(code):
            item = {
                "from_name": "q_decision",
                "to_name": "f_text",
                "type": "choices",
                "value": {"choices": [code]},
            }
            return normalise_result(data, [item], texts)

        tasks = by_task((30, [stored("keep"), stored("keep")]))
        decision = question_stats(data, tasks)["decision"]
        self.assertEqual(decision["counts"]["keep"], 60)
        self.assertEqual(value(decision["agreement"]["percent_agreement"]), 1.0)

    def test_large_project_is_fast(self):
        rng = random.Random(1)

        def one():
            return answers(
                decision=rng.choice(("keep", "drop")),
                reasons=rng.sample(("spam", "adult", "garbled"), 2),
                quality=rng.randint(1, 5),
            )

        tasks = {task: [one() for _ in range(2)] for task in range(5000)}
        data = schema()
        started = time.perf_counter()
        question_stats(data, tasks)
        self.assertLess(time.perf_counter() - started, 5)


def corrections(tasks, length):
    """``tasks`` tasks, two annotators who each changed something near both ends of the same text of ``length``."""
    rng = random.Random(2)
    body = "".join(rng.choice("abcdefgh ") for _ in range(2 * length))
    made = {}
    for task in range(tasks):
        start = rng.randrange(length)
        middle = body[start + 4 : start + length - 4]
        made[task] = [
            answers(
                decision="keep",
                corrected="%s%05d %s %05d%s" % (end, task, middle, task, end),
            )
            for end in "XY"
        ]
    return made


def distance_of(tasks):
    return question_stats(schema(), tasks)["corrected"]["agreement"][
        "mean_edit_distance"
    ]


class EditDistanceLimitTests(SimpleTestCase):
    """One ``question_stats`` call has a fixed allowance for comparing texts."""

    def test_a_large_project_of_sentences_is_compared(self):
        tasks = corrections(5000, 120)
        started = time.perf_counter()
        found = distance_of(tasks)
        self.assertLess(time.perf_counter() - started, 10)
        self.assertGreater(value(found), 0)

    def test_a_large_project_of_long_texts_is_skipped_with_a_reason(self):
        tasks = corrections(5000, 2000)
        self.assertEqual(
            len({a["corrected"] for t in tasks.values() for a in t}), 10000
        )
        started = time.perf_counter()
        found = question_stats(schema(), tasks)
        self.assertLess(time.perf_counter() - started, 10)
        self.assertEqual(
            found["corrected"]["agreement"]["mean_edit_distance"],
            {"value": None, "reason": "too much text to compare"},
        )
        self.assertEqual(found["corrected"]["tasks"], 5000)
        self.assertEqual(
            value(found["decision"]["agreement"]["percent_agreement"]), 1.0
        )

    def test_very_long_texts_are_skipped_with_a_reason(self):
        found = distance_of(corrections(30, 10100))
        self.assertEqual(found, {"value": None, "reason": "texts too long to compare"})

    def test_a_small_change_to_a_very_long_text_is_compared(self):
        text = "abcdefghij" * 5000
        one, other = (
            answers(corrected=text),
            answers(corrected=text[:700] + "Z" + text[701:]),
        )
        found = distance_of(by_task((30, [one, other])))
        self.assertAlmostEqual(value(found), 1 / 50000)

    def test_memory_stays_small(self):
        # every character different: the worst case for the table of positions
        a = "".join(map(chr, range(0x4E00, 0x4E00 + 9990)))
        tasks = by_task((30, [answers(corrected=a), answers(corrected=a[::-1])]))
        tracemalloc.start()
        try:
            value(distance_of(tasks))
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 30 * 1024 * 1024)


class ReviewerChangeTests(SimpleTestCase):
    def test_reviewer_change_rate_per_question(self):
        mark = {"start": 0, "end": 1, "text": "T", "labels": ["person"]}
        first = answers(decision="keep", reasons=["spam"], quality=2, marks=[mark])
        pairs = [
            (first, dict(first)),
            (first, dict(first, quality=3, marks=[dict(mark, labels=["place"])])),
            (first, dict(first, reasons=None)),  # removed by the reviewer
            (answers(decision="keep"), answers(decision="drop", quality=4)),  # added
        ]
        found = reviewer_change_rates(schema(), pairs)
        self.assertEqual(list(found), NAMES)
        self.assertEqual(
            found["decision"],
            {"type": "single_choice", "compared": 4, "changed": 1, "rate": 0.25},
        )
        self.assertEqual(
            (found["quality"]["compared"], found["quality"]["changed"]), (4, 2)
        )
        self.assertEqual(
            (found["reasons"]["compared"], found["reasons"]["changed"]), (4, 1)
        )
        self.assertEqual(
            (found["marks"]["compared"], found["marks"]["changed"]), (3, 1)
        )
        self.assertEqual(
            found["count"],
            {"type": "number", "compared": 0, "changed": 0, "rate": None},
        )
        json.dumps(found)

    def test_an_untouched_prefill_counts_when_the_box_was_shown(self):
        texts = task_data_for(schema(), {"text": "T", "draft": "abcd"}, "Bengali", 1)
        keep = answers(decision="keep")
        fixed = answers(decision="keep", corrected="new\r\ntext")
        same = answers(decision="keep", corrected="new\ntext")
        drop = answers(decision="drop")
        pairs = [(keep, keep), (keep, fixed), (fixed, same), (drop, drop)]
        found = reviewer_change_rates(schema(), [pair + (texts,) for pair in pairs])
        self.assertEqual(
            (found["corrected"]["compared"], found["corrected"]["changed"]), (3, 1)
        )

    def test_an_untouched_box_equals_the_same_text_in_another_encoding(self):
        composed = "\u0995\u09cb"
        parts = unicodedata.normalize("NFD", composed)
        self.assertNotEqual(composed, parts)
        data = schema()
        texts = task_data_for(data, {"text": "T", "draft": composed}, "Bengali", 1)
        untouched = answers(decision="keep")
        retyped = answers(decision="keep", corrected=parts)
        found = reviewer_change_rates(
            data, [(untouched, retyped, texts), (retyped, untouched, texts)]
        )["corrected"]
        self.assertEqual((found["compared"], found["changed"]), (2, 0))
        stats_found = question_stats(
            data,
            by_task((30, [untouched, retyped])),
            {task: texts for task in range(1, 31)},
        )["corrected"]
        self.assertEqual(value(stats_found["agreement"]["mean_edit_distance"]), 0.0)

    def test_an_empty_prefill_left_empty_is_no_answer_in_both_functions(self):
        data = schema()
        for draft in ("", "  \n"):
            with self.subTest(draft=draft):
                texts = task_data_for(data, {"text": "T", "draft": draft}, "Bengali", 1)
                keep = answers(decision="keep")
                counted = question_stats(data, {1: [keep, keep]}, {1: texts})
                self.assertEqual(counted["corrected"]["answers"], 0)
                rates = reviewer_change_rates(data, [(keep, keep, texts)])
                self.assertEqual(rates["corrected"]["compared"], 0)
