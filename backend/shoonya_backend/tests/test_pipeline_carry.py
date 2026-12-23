"""P1-5b: what the annotation screen cannot show, a save does not remove (``annotation_schema/carry.py``), as pure rules.

``for_screen`` is what a screen is given of a stored result; ``carry_over`` puts back into a checked result what a
stored one holds and the screen could not have shown.
"""

import copy
import random

from django.test import SimpleTestCase

from projects.annotation_schema.carry import carry_over, for_screen
from projects.annotation_schema.errors import SchemaError
from projects.annotation_schema.evolution import EvolutionRefused, apply
from projects.annotation_schema.normalise import normalise_result
from projects.annotation_schema.results import ResultRefused, check_result
from projects.annotation_schema.spec import parse_schema

# the module, not its test classes: an imported class would run a second time here
from . import test_pipeline_evolution as evolution_tests
from .test_pipeline_evolution import (
    DROPPED,
    KEPT,
    UNUSED,
    base,
    draft_of,
    drop,
    edit,
    without,
)
from .test_pipeline_results import (
    choices,
    item,
    span,
    textarea,
    texts,
)


def evolved(change, previous=None):
    """The stored schema after the owner's ``change``, on a project with annotations."""
    previous = previous or base()
    return apply(previous, edit(change, previous), True, labels_in_use=UNUSED)


def normalise(schema, result):
    return normalise_result(schema, result, texts(form=base()))


def resave(schema, stored):
    """What the row holds after somebody opens it and saves it without touching anything."""
    shown = for_screen(schema, stored)
    cleaned = check_result(schema, shown, texts(form=base()), False)
    return carry_over(schema, stored, cleaned)


def by_question(result):
    found = {}
    for entry in result:
        found.setdefault(entry["from_name"], []).append(entry["value"])
    return found


def no_note():
    return evolved(lambda f, q, data: drop(data, "note"))


def no_spam():
    return evolved(lambda f, q, data: without(q["reasons"], "spam"))


def no_keep():
    def change(fields, questions, data):
        questions["decision"]["options"].append({"code": "maybe", "label": "Maybe"})
        without(questions["decision"], "keep")
        questions["corrected"].pop("visible_when")
        questions["errors"].pop("visible_when")

    return evolved(change)


def no_place():
    """``marks.place`` deprecated (as when a tab that was open saves it afterwards)."""
    return evolved(lambda f, q, data: without(q["marks"], "place", key="labels"))


def no_grammar():
    return evolved(lambda f, q, data: without(q["errors"], "grammar", key="labels"))


class RetiredQuestionTests(SimpleTestCase):
    def test_every_retired_answer_is_put_back(self):
        names = ["note", "count", "quality", "fluency", "reasons", "marks"]
        schema = evolved(lambda f, q, data: drop(data, *names))
        sent = [choices("decision", "drop"), DROPPED[5]]
        kept = carry_over(schema, DROPPED, check_result(schema, sent, texts(), True))
        self.assertEqual(normalise(schema, kept), normalise(schema, DROPPED))
        for name in names:
            self.assertEqual(
                by_question(kept)["q_" + name], by_question(DROPPED)["q_" + name]
            )

    def test_a_tab_that_still_has_the_question_decides_its_answer(self):
        schema = no_note()
        sent = [choices("decision", "drop"), textarea("note", "newer")]
        kept = carry_over(schema, DROPPED, sent)
        self.assertEqual(by_question(kept)["q_note"], [{"text": ["newer"]}])

    def test_nothing_is_added_when_nothing_is_retired_or_deprecated(self):
        cleaned = [choices("decision", "keep")]
        self.assertEqual(carry_over(base(), DROPPED, cleaned), cleaned)

    def test_the_inputs_are_not_changed(self):
        schema = no_note()
        stored, cleaned = copy.deepcopy(DROPPED), [choices("decision", "drop")]
        carry_over(schema, stored, cleaned)
        for_screen(schema, stored)
        self.assertEqual(stored, DROPPED)
        self.assertEqual(cleaned, [choices("decision", "drop")])

    def test_what_is_not_a_result_adds_nothing(self):
        schema = no_note()
        for stored in (None, {}, "", [None, 1, "x", {"from_name": []}]):
            with self.subTest(stored=stored):
                self.assertEqual(carry_over(schema, stored, []), [])
        self.assertEqual(for_screen(schema, {}), {})
        self.assertIsNone(for_screen(schema, None))


class DeprecatedChoiceTests(SimpleTestCase):
    def test_multi_choice_keeps_the_hidden_code_beside_the_new_answer(self):
        sent = [choices("decision", "drop"), choices("reasons", "adult", "other")]
        kept = carry_over(no_spam(), DROPPED, sent)
        self.assertEqual(
            by_question(kept)["q_reasons"], [{"choices": ["adult", "other", "spam"]}]
        )

    def test_multi_choice_keeps_the_hidden_code_when_the_rest_is_unchecked(self):
        kept = carry_over(no_spam(), DROPPED, [choices("decision", "drop")])
        self.assertEqual(by_question(kept)["q_reasons"], [{"choices": ["spam"]}])

    def test_single_choice_keeps_the_hidden_code_until_another_is_chosen(self):
        schema = no_keep()
        untouched = carry_over(schema, KEPT, [])
        self.assertEqual(by_question(untouched)["q_decision"], [{"choices": ["keep"]}])
        replaced = carry_over(schema, KEPT, [choices("decision", "drop")])
        self.assertEqual(by_question(replaced)["q_decision"], [{"choices": ["drop"]}])

    def test_a_question_the_new_answers_hide_keeps_nothing(self):
        # choosing "keep" hides the reasons: the screen's answers to a hidden question are never stored
        kept = carry_over(no_spam(), DROPPED, [choices("decision", "keep")])
        self.assertNotIn("q_reasons", by_question(kept))

    def test_the_screen_is_not_given_the_hidden_code(self):
        shown = for_screen(no_spam(), DROPPED)
        self.assertEqual(by_question(shown)["q_reasons"], [{"choices": ["adult"]}])
        only = [choices("decision", "drop"), choices("reasons", "spam")]
        self.assertEqual(for_screen(no_spam(), only), only[:1])


class DeprecatedLabelTests(SimpleTestCase):
    def dhaka(self, *labels):
        return span("marks", 14, 19, "Dhaka", *labels or ["place"], id="id_marks_dhaka")

    def stored(self):
        return [choices("decision", "drop"), self.dhaka()]

    def test_a_tab_that_was_open_can_still_save_the_label(self):
        schema = no_place()
        sent = self.stored()
        cleaned = check_result(schema, sent, texts(), False)
        self.assertEqual(by_question(cleaned)["q_marks"][0]["labels"], ["place"])
        self.assertEqual(carry_over(schema, [], cleaned), cleaned)

    def test_a_mark_the_screen_cannot_show_is_kept(self):
        schema = no_place()
        self.assertEqual(for_screen(schema, self.stored()), self.stored()[:1])
        kept = carry_over(schema, self.stored(), self.stored()[:1])
        self.assertEqual(by_question(kept), by_question(self.stored()))

    def test_it_is_not_doubled_when_it_is_sent_again(self):
        schema = no_place()
        kept = carry_over(schema, self.stored(), self.stored())
        self.assertEqual(kept, self.stored())

    def test_a_mark_without_an_id_is_not_doubled_either(self):
        schema = no_place()
        stored = self.stored()
        del stored[1]["id"]
        self.assertEqual(carry_over(schema, stored, stored), stored)

    def test_a_one_label_mark_given_another_label_keeps_only_that(self):
        # an old tab changes the label of a mark whose label has been deprecated meanwhile
        schema = no_place()
        relabelled = [self.stored()[0], self.dhaka("person")]
        cleaned = check_result(schema, relabelled, texts(), False)
        self.assertEqual(carry_over(schema, self.stored(), cleaned), cleaned)

    def two_labels(self):
        return [
            choices("decision", "keep"),
            span(
                "errors",
                0,
                5,
                texts()["f_translation"][:5],
                "grammar",
                "spelling",
                target="translation",
            ),
        ]

    def test_the_hidden_label_goes_back_onto_the_same_mark(self):
        stored = self.two_labels()
        schema = no_grammar()
        shown = for_screen(schema, stored)
        self.assertEqual(shown[1]["value"]["labels"], ["spelling"])
        kept = carry_over(schema, stored, check_result(schema, shown, texts(), False))
        self.assertEqual(kept[1]["value"]["labels"], ["grammar", "spelling"])

    def test_deleting_a_mark_that_is_shown_deletes_it(self):
        stored = self.two_labels()
        kept = carry_over(no_grammar(), stored, stored[:1])
        self.assertNotIn("q_errors", by_question(kept))


class NothingIsLostTests(SimpleTestCase):
    """Opening any stored answer on any form the rules allow, and saving it untouched, changes nothing an export
    says."""

    STORED = (DROPPED, KEPT)

    def test_after_random_changes_of_the_form(self):
        rng = random.Random(1505)
        mutate = evolution_tests.RandomEvolutionTests().mutate
        stored_schema, allowed, hidden = base(), 0, 0
        for round_number in range(3000):
            if round_number % 40 == 0:
                stored_schema = base()
            data = draft_of(stored_schema)
            for _ in range(rng.randint(1, 3)):
                if data["questions"]:
                    mutate(rng, data)
            try:
                stored_schema = apply(
                    stored_schema, parse_schema(data), True, labels_in_use=UNUSED
                )
            except (SchemaError, EvolutionRefused):
                continue
            allowed += 1
            for result in self.STORED:
                try:
                    once = resave(stored_schema, result)
                except ResultRefused:
                    continue  # a stricter limit, which the change warned about
                hidden += for_screen(stored_schema, result) != result
                self.assertEqual(
                    normalise(stored_schema, once),
                    normalise(stored_schema, result),
                    (round_number, data),
                )
                self.assertEqual(resave(stored_schema, once), once)
        # the run has to have met what it is about
        self.assertGreater(allowed, 500)
        self.assertGreater(hidden, 500)

    def test_every_single_removal_at_once(self):
        """Each question retired and each option deprecated one after another."""
        data = draft_of(base())
        changes = []
        for question in data["questions"]:
            name = question["name"]
            changes.append(lambda f, q, d, name=name: drop(d, name))
            for key in ("options", "labels"):
                for option in question.get(key, []):
                    changes.append(
                        lambda f, q, d, name=name, key=key, code=option[
                            "code"
                        ]: without(q[name], code, key=key)
                    )
        met = 0
        for change in changes:
            try:
                schema = evolved(change)
            except (SchemaError, EvolutionRefused):
                continue
            for result in self.STORED:
                met += 1
                self.assertEqual(
                    normalise(schema, resave(schema, result)),
                    normalise(schema, result),
                )
        self.assertGreater(met, 20)


class StaleFormTests(SimpleTestCase):
    def test_the_rest_of_a_stale_save_is_not_refused(self):
        schema = evolved(
            lambda f, q, data: (drop(data, "note"), without(q["reasons"], "spam"))
        )
        sent = [
            choices("decision", "drop"),
            choices("reasons", "spam", "adult"),
            textarea("note", "typed in the old tab"),
            item("count", "number", {"number": 4}),
        ]
        cleaned = check_result(schema, sent, texts(), True)
        self.assertEqual(carry_over(schema, DROPPED[:1], cleaned), cleaned)
        self.assertEqual(
            sorted(by_question(cleaned)),
            ["q_count", "q_decision", "q_note", "q_reasons"],
        )


class LimitsTests(SimpleTestCase):
    """What a row holds after a save can be checked and handed in again: the hidden answers do not count towards a
    largest number the screen cannot see them in."""

    def test_a_hidden_code_does_not_count_towards_max_selected(self):
        schema = no_spam()
        sent = [
            choices("decision", "drop"),
            choices("reasons", "adult", "other", "garbled"),
        ]
        stored = carry_over(schema, DROPPED, check_result(schema, sent, texts(), True))
        self.assertEqual(len(by_question(stored)["q_reasons"][0]["choices"]), 4)
        self.assertEqual(check_result(schema, stored, texts(), True), stored)
        # the codes the screen shows still count
        over = [choices("decision", "drop"), choices("reasons", "adult", "other")]
        stricter = evolved(
            lambda f, q, data: q["reasons"].update(min_selected=1, max_selected=1),
            schema,
        )
        with self.assertRaises(ResultRefused) as caught:
            check_result(stricter, over, texts(), True)
        self.assertEqual(caught.exception.code, "too_many_choices")

    def test_a_hidden_mark_does_not_count_towards_max_spans(self):
        schema = no_place()
        marks = [span("marks", 0, 5, "Karim", "person", id="a")] * 1 + [
            span("marks", 6, 10, "went", "person", id="b"),
            span("marks", 11, 13, "to", "person", id="c"),
        ]
        hidden = span("marks", 14, 19, "Dhaka", "place", id="d")
        sent = [choices("decision", "drop"), choices("reasons", "spam", "adult")]
        stored = carry_over(
            schema, [hidden], check_result(schema, sent + marks, texts(), True)
        )
        self.assertEqual(len(by_question(stored)["q_marks"]), 4)
        self.assertEqual(check_result(schema, stored, texts(), True), stored)
