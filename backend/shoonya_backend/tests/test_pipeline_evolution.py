"""P1-5a: what may change in the form of a running project (design spec B.5), as pure rules.

``diff`` says what differs and whether it is allowed, ``apply`` gives the schema to store. The promise they keep:
the latest version can normalise every earlier result.
"""

import copy
import random

from django.test import SimpleTestCase

from projects.annotation_schema.errors import SchemaError
from projects.annotation_schema.evolution import (
    Change,
    EvolutionRefused,
    apply,
    diff,
)
from projects.annotation_schema.generator import generate_label_config
from projects.annotation_schema.normalise import normalise_result
from projects.annotation_schema.results import ResultRefused, check_result
from projects.annotation_schema.spec import canonical_dict, parse_schema

from .test_pipeline_results import (
    FORM,
    TRANSLATION,
    choices,
    corrected,
    error_span,
    item,
    span,
    textarea,
    texts,
)

#: no span label is used by any stored mark
UNUSED = frozenset()

#: stored answers of a dropped and of a kept document, between them answering every question
DROPPED = [
    choices("decision", "drop"),
    choices("reasons", "spam", "adult"),
    choices("quality", "2"),
    item("fluency", "rating", {"rating": 4}),
    item("count", "number", {"number": 2.5}),
    item("whole", "number", {"number": 3}),
    textarea("note", "a note"),
    span("marks", 0, 5, "Karim", "person"),
    span("marks", 14, 19, "Dhaka", "place"),
]
KEPT = [
    choices("decision", "keep"),
    choices("quality", "5"),
    corrected("another text"),
    error_span(),
]


def base():
    return parse_schema(FORM)


def draft_of(previous):
    """What an owner gets to edit: the stored form without what the server marked."""
    data = canonical_dict(previous)
    data["questions"] = [q for q in data["questions"] if not q.pop("retired", False)]
    for question in data["questions"]:
        for key in ("options", "labels"):
            if key in question:
                question[key] = [o for o in question[key] if "deprecated" not in o]
    return data


def edit(change, previous=None):
    """The owner's proposal: ``change(fields by name, questions by name, the whole draft)``."""
    data = draft_of(previous or base())
    change(
        {f["name"]: f for f in data["fields"]},
        {q["name"]: q for q in data["questions"]},
        data,
    )
    return parse_schema(data)


def drop(data, *names):
    data["questions"] = [q for q in data["questions"] if q["name"] not in names]


def without(question, *codes, key="options"):
    question[key] = [o for o in question[key] if o["code"] not in codes]


def option(code, label=None, **extra):
    return dict(code=code, label=label or code.title(), **extra)


def by_name(schema):
    return {q.name: q for q in schema.questions}


def codes(question):
    return [(o.code, o.deprecated) for o in (question.options or question.labels or ())]


def seen(changes):
    return [(c.kind, c.path, c.allowed) for c in changes]


def normalise(schema, result):
    return normalise_result(schema, result, texts(form=base()))


class Base(SimpleTestCase):
    def check(self, proposed, previous=None, in_use=UNUSED):
        """``(changes before the first annotation, changes after it)``."""
        previous = previous or base()
        return (
            diff(previous, proposed, False),
            diff(previous, proposed, True, labels_in_use=in_use),
        )

    def evolve(self, proposed, previous=None, in_use=UNUSED, saves=True):
        """The schema to store after annotations, checked: it can be stored, it has a form, it keeps every answer
        of the version before and, unless a limit was made stricter (``saves``), those can still be saved.
        """
        previous = previous or base()
        stored = apply(previous, proposed, True, labels_in_use=in_use)
        self.assertEqual(
            parse_schema(canonical_dict(stored), server_managed=True), stored
        )
        generate_label_config(stored)
        for result in (DROPPED, KEPT):
            before = normalise(previous, result)
            after = normalise(stored, result)
            for name, answer in before.items():
                self.assert_same_answer(after[name], answer, name)
            if saves:
                check_result(stored, result, texts(form=base()), False)
        return stored

    def assert_same_answer(self, after, before, name):
        if isinstance(before, list) and before and isinstance(before[0], str):
            self.assertEqual(sorted(after or []), sorted(before), name)
        else:
            self.assertEqual(after, before, name)

    def allowed_both(self, proposed, previous=None, in_use=UNUSED):
        before, after = self.check(proposed, previous, in_use)
        for changes in (before, after):
            self.assertTrue(changes)
            self.assertEqual([c for c in changes if not c.allowed], [])
        self.assertEqual([c.warning for c in before if c.warning], [])
        self.assertEqual(
            apply(previous or base(), proposed, False),
            proposed,
            "before the first annotation the proposal is stored as it is",
        )
        return after

    def refused_after(self, proposed, *paths, previous=None, in_use=UNUSED):
        before, after = self.check(proposed, previous, in_use)
        self.assertEqual([c for c in before if not c.allowed], [])
        self.assertEqual(apply(previous or base(), proposed, False), proposed)
        self.assertEqual([c.path for c in after if not c.allowed], list(paths))
        for change in after:
            self.assertEqual(bool(change.reason), not change.allowed, change)
        with self.assertRaises(EvolutionRefused) as caught:
            apply(previous or base(), proposed, True, labels_in_use=in_use)
        self.assertEqual([c.path for c in caught.exception.changes], list(paths))
        return [c for c in after if not c.allowed]


class GeneralTests(Base):
    def test_nothing_changed(self):
        self.assertEqual(self.check(base()), ((), ()))
        self.assertEqual(apply(base(), base(), True), base())

    def test_the_title_and_the_instructions(self):
        def change(fields, questions, data):
            data["title"] = "New"
            data["instructions"] = "Read well."

        after = self.allowed_both(edit(change))
        self.assertEqual([c.path for c in after], ["title", "instructions"])

    def test_only_parsed_schemas_and_no_server_marks_in_a_proposal(self):
        with self.assertRaises(TypeError):
            diff(FORM, base(), True)
        with self.assertRaises(TypeError):
            apply(base(), FORM, True)
        for mark in (
            lambda data: data["questions"][0]["options"][0].update(deprecated=True),
            lambda data: data["questions"][2].update(retired=True),
        ):
            data = canonical_dict(base())
            data["questions"][1].pop("visible_when")
            data["questions"][7].pop("visible_when")
            data["questions"][9].pop("visible_when")
            mark(data)
            marked = parse_schema(data, server_managed=True)
            with self.assertRaises(ValueError):
                diff(base(), marked, True)

    def test_a_change_names_parts_and_never_holds_an_owners_text(self):
        secret = "SECRET-TEXT"

        def change(fields, questions, data):
            data["title"] = secret
            fields["text"]["title"] = secret
            fields["url"]["source"] = "secret_column"
            questions["decision"]["title"] = secret
            questions["decision"]["options"][0]["label"] = secret
            drop(data, "note")

        for change in diff(base(), edit(change), True):
            self.assertIsInstance(change, Change)
            self.assertNotIn("secret", repr(change).lower())


class FieldTests(Base):
    def test_field_changes(self):
        def add(fields, questions, data):
            data["fields"].append({"name": "extra", "title": "E", "type": "text"})

        def remove(fields, questions, data):
            data["fields"].remove(fields["url"])

        def rename(fields, questions, data):
            fields["url"].update(name="address", source="url")

        def source(fields, questions, data):
            fields["url"]["source"] = "link"

        def kind(fields, questions, data):
            fields["text"]["type"] = "text"

        for change, paths in (
            (add, ["fields.extra"]),
            (remove, ["fields.url"]),
            (rename, ["fields.url", "fields.address"]),
            (source, ["fields.url.source"]),
            (kind, ["fields.text.type"]),
        ):
            with self.subTest(change.__name__):
                self.refused_after(edit(change), *paths)

    def test_field_display_changes(self):
        def change(fields, questions, data):
            fields["text"].update(
                title="Text", description="Read it.", span_granularity="word"
            )
            fields["translation"]["primary"] = True
            fields["text"]["primary"] = False
            data["fields"].reverse()

        proposed = edit(change)
        after = self.allowed_both(proposed)
        self.assertEqual([c.warning for c in after if c.warning], [])
        self.assertIn("fields_reordered", [c.kind for c in after])
        self.assertEqual(self.evolve(proposed), proposed)

        def shorter(fields, questions, data):
            fields["text"]["max_display_chars"] = 10

        (changed,) = self.allowed_both(edit(shorter))
        self.assertEqual(changed.path, "fields.text.max_display_chars")
        self.assertIn("created from now on", changed.warning)


class QuestionTests(Base):
    def test_add_question(self):
        def change(fields, questions, data):
            data["questions"].insert(
                1,
                {
                    "name": "again",
                    "title": "Again?",
                    "type": "single_choice",
                    "required": True,
                    "options": [option("a"), option("b")],
                },
            )

        proposed = edit(change)
        (added,) = self.allowed_both(proposed)
        self.assertEqual(seen([added]), [("question_added", "questions.again", True)])
        self.assertTrue(added.warning)
        stored = self.evolve(proposed)
        self.assertIsNone(normalise(stored, DROPPED)["again"])

    def test_remove_question_retires_it(self):
        def change(fields, questions, data):
            drop(data, "quality")

        proposed = edit(change)
        before, after = self.check(proposed)
        self.assertEqual(
            seen(before), [("question_removed", "questions.quality", True)]
        )
        self.assertEqual(seen(after), [("question_retired", "questions.quality", True)])
        self.assertIn("saved again", after[0].warning)
        self.assertEqual(apply(base(), proposed, False), proposed)
        stored = self.evolve(proposed)
        self.assertEqual(
            [q.name for q in stored.questions],
            [q.name for q in base().questions],
            "a retired question keeps its place",
        )
        self.assertTrue(by_name(stored)["quality"].retired)
        self.assertNotIn("q_quality", generate_label_config(stored))
        # an owner who edits again does not see it, and leaving it out changes nothing
        self.assertEqual(diff(stored, edit(lambda *_: None, stored), True), ())
        self.assertEqual(apply(stored, edit(lambda *_: None, stored), True), stored)

    def test_the_hotkeys_of_what_is_taken_out_are_free_again(self):
        def keys(fields, questions, data):
            questions["decision"]["options"][0]["hotkey"] = "k"
            questions["reasons"]["options"][0]["hotkey"] = "s"

        previous = edit(keys)

        def change(fields, questions, data):
            drop(data, "reasons")
            without(questions["decision"], "keep")
            questions["decision"]["options"] += [
                option("retain", hotkey="k"),
                option("skip", hotkey="s"),
            ]
            drop(data, "corrected", "errors")

        stored = self.evolve(edit(change, previous), previous)
        self.assertIsNone(by_name(stored)["reasons"].options[0].hotkey)
        self.assertIsNone(by_name(stored)["decision"].options[0].hotkey)

    def test_change_question_type_target_or_name(self):
        def kind(fields, questions, data):
            questions["decision"].update(type="multi_choice")
            del questions["decision"]["layout"]

        def target(fields, questions, data):
            questions["note"]["target"] = "translation"

        def prefill(fields, questions, data):
            questions["corrected"]["prefill_field"] = None

        def prefill_added(fields, questions, data):
            questions["note"]["prefill_field"] = "text"

        for change, path in (
            (kind, "questions.decision.type"),
            (target, "questions.note.target"),
            (prefill, "questions.corrected.prefill_field"),
            (prefill_added, "questions.note.prefill_field"),
        ):
            with self.subTest(change.__name__):
                self.refused_after(edit(change), path)

        # a new name is a new question: the old one is retired with its answers
        def name(fields, questions, data):
            questions["note"]["name"] = "comment"

        proposed = edit(name)
        self.assertEqual(
            seen(self.allowed_both(proposed)),
            [
                ("question_retired", "questions.note", True),
                ("question_added", "questions.comment", True),
            ],
        )
        self.assertEqual(
            normalise(self.evolve(proposed), DROPPED)["note"],
            "a note",
        )

    def test_a_retired_question_comes_back_as_what_it_was(self):
        retired = self.evolve(edit(lambda f, q, data: drop(data, "note")))

        def back(fields, questions, data):
            data["questions"].append(copy.deepcopy(FORM["questions"][6]))

        proposed = edit(back, retired)
        (restored,) = diff(retired, proposed, True)
        self.assertEqual(
            (restored.kind, restored.path, restored.allowed),
            ("question_restored", "questions.note", True),
        )
        self.assertFalse(by_name(self.evolve(proposed, retired))["note"].retired)

        def as_number(fields, questions, data):
            data["questions"].append({"name": "note", "title": "N", "type": "number"})

        self.refused_after(
            edit(as_number, retired), "questions.note.type", previous=retired
        )


class OptionTests(Base):
    def test_change_option_code(self):
        # an option that keeps its label but gets another code is a change of code: refused
        def code_only(fields, questions, data):
            questions["reasons"]["options"][0]["code"] = "junk"

        self.refused_after(edit(code_only), "questions.reasons.options.junk.label")

        # with another label too it cannot be told from removing one option and adding another
        def change(fields, questions, data):
            questions["reasons"]["options"][0].update(code="junk", label="Junk")

        proposed = edit(change)
        self.assertEqual(
            seen(self.allowed_both(proposed)),
            [
                ("option_deprecated", "questions.reasons.options.spam", True),
                ("option_added", "questions.reasons.options.junk", True),
            ],
        )
        stored = self.evolve(proposed)
        self.assertIn(("spam", True), codes(by_name(stored)["reasons"]))

    def test_add_option(self):
        def change(fields, questions, data):
            questions["reasons"]["options"].append(option("short"))

        proposed = edit(change)
        (added,) = self.allowed_both(proposed)
        self.assertEqual(
            (added.kind, added.path, added.warning),
            ("option_added", "questions.reasons.options.short", ""),
        )
        self.assertEqual(self.evolve(proposed), proposed)

    def test_remove_option_deprecates_it_and_drops_it_from_the_xml(self):
        def change(fields, questions, data):
            without(questions["reasons"], "garbled")

        proposed = edit(change)
        before, after = self.check(proposed)
        self.assertEqual([c.kind for c in before], ["option_removed"])
        self.assertEqual(
            seen(after),
            [("option_deprecated", "questions.reasons.options.garbled", True)],
        )
        self.assertTrue(all(c.warning for c in after))
        stored = self.evolve(proposed)
        self.assertEqual(
            codes(by_name(stored)["reasons"]),
            [("spam", False), ("garbled", True), ("adult", False), ("other", False)],
        )
        xml = generate_label_config(stored)
        self.assertNotIn('alias="garbled"', xml)
        self.assertIn('alias="spam"', xml)
        self.assertEqual(diff(stored, edit(lambda *_: None, stored), True), ())
        self.assertEqual(apply(stored, edit(lambda *_: None, stored), True), stored)

        def back(fields, questions, data):
            questions["reasons"]["options"].append(option("garbled"))

        again = edit(back, stored)
        (restored,) = [
            c for c in diff(stored, again, True) if c.kind == "option_restored"
        ]
        self.assertEqual(restored.path, "questions.reasons.options.garbled")
        self.assertIn(
            ("garbled", False), codes(by_name(self.evolve(again, stored))["reasons"])
        )

    def test_a_deprecated_label_keeps_its_place_and_the_colours_do_not_move(self):
        three = edit(lambda f, q, data: q["marks"]["labels"].append(option("date")))
        xml = generate_label_config(three)
        colour = xml.split('alias="date" background="')[1].split('"')[0]
        fewer = edit(
            lambda f, q, data: without(q["marks"], "place", key="labels"), three
        )
        stored = self.evolve(fewer, three, in_use={("marks", "person")})
        self.assertEqual(
            codes(by_name(stored)["marks"]),
            [("person", False), ("place", True), ("date", False)],
        )
        self.assertIn(
            f'alias="date" background="{colour}"', generate_label_config(stored)
        )

    def test_label_edit_warns_and_refuses_duplicates(self):
        def change(fields, questions, data):
            questions["reasons"]["options"][0].update(
                label="Unwanted", description="Advertising."
            )

        after = self.allowed_both(edit(change))
        self.assertEqual(
            [c.path for c in after],
            [
                "questions.reasons.options.spam.label",
                "questions.reasons.options.spam.description",
            ],
        )
        self.assertTrue(all(c.warning for c in after))

        def twice(fields, questions, data):
            questions["reasons"]["options"][0]["label"] = "Garbled"

        with self.assertRaises(SchemaError):
            edit(twice)

        # nor may an option take the label of one that old answers still have
        def new_option(fields, questions, data):
            without(questions["reasons"], "spam")
            questions["reasons"]["options"].append(option("junk", "SPAM"))

        def renamed_option(fields, questions, data):
            without(questions["reasons"], "spam")
            questions["reasons"]["options"][0]["label"] = "Spam"

        self.assertEqual(
            [c.kind for c in diff(base(), edit(new_option), False)],
            ["option_removed", "option_added"],
        )
        self.refused_after(edit(new_option), "questions.reasons.options.junk.label")
        self.refused_after(
            edit(renamed_option), "questions.reasons.options.garbled.label"
        )

    def test_a_label_may_not_be_the_code_of_a_removed_option(self):
        previous = edit(
            lambda f, q, data: q["reasons"]["options"][0].update(label="Advert")
        )

        def change(fields, questions, data):
            without(questions["reasons"], "spam")
            questions["reasons"]["options"].append(option("junk", "spam"))

        proposed = edit(change, previous)
        for refused in (
            lambda: diff(previous, proposed, True, labels_in_use=UNUSED),
            lambda: apply(previous, proposed, True, labels_in_use=UNUSED),
        ):
            with self.assertRaises(SchemaError) as caught:
                refused()
            self.assertEqual(
                [p.code for p in caught.exception.problems], ["ambiguous_label"]
            )

    def test_cosmetic_changes(self):
        def change(fields, questions, data):
            questions["decision"].update(layout="inline", required=False)
            questions["decision"]["options"][0].update(hotkey="k", colour="green")
            questions["decision"]["options"].reverse()
            questions["reasons"]["options"].reverse()
            questions["note"].update(rows=8, placeholder="Why?")
            questions["count"]["step"] = 0.5
            questions["marks"]["labels"][0]["colour"] = "teal"
            questions["marks"]["labels"].reverse()
            data["questions"].insert(0, data["questions"].pop(4))

        proposed = edit(change)
        after = self.allowed_both(proposed)
        self.assertEqual([c.warning for c in after if c.warning], [])
        self.assertIn("questions_reordered", [c.kind for c in after])
        self.assertIn("options_reordered", [c.kind for c in after])
        self.assertEqual(self.evolve(proposed), proposed)

    def test_size_limits_count_what_is_kept(self):
        def fill(fields, questions, data):
            questions["reasons"]["options"] = [option("o%d" % i) for i in range(50)]

        full = edit(fill)

        def swap(fields, questions, data):
            without(questions["reasons"], "o0")
            questions["reasons"]["options"].append(option("late"))

        proposed = edit(swap, full)
        self.assertEqual([c for c in diff(full, proposed, False) if not c.allowed], [])
        for refused in (
            lambda: diff(full, proposed, True),
            lambda: apply(full, proposed, True),
        ):
            with self.assertRaises(SchemaError) as caught:
                refused()
            self.assertEqual([p.code for p in caught.exception.problems], ["too_many"])


class LimitTests(Base):
    def test_rating_and_number_bounds_widen_only(self):
        def bounds(name, **new):
            return edit(lambda f, q, data: q[name].update(new))

        for name, new in (
            ("quality", {"max": 7}),
            ("quality", {"min": 0}),
            ("count", {"min": -5, "max": 1000}),
            ("count", {"min": None, "max": None}),
            ("whole", {"integer": False}),
        ):
            with self.subTest(name=name, new=new):
                proposed = bounds(name, **new)
                self.allowed_both(proposed)
                self.evolve(proposed)
        for name, new, key in (
            ("quality", {"max": 4}, "max"),
            ("count", {"min": 1}, "min"),
            ("count", {"max": 99}, "max"),
            ("whole", {"min": 2}, "min"),
        ):
            with self.subTest(name=name, new=new):
                self.refused_after(bounds(name, **new), f"questions.{name}.{key}")

        def free(fields, questions, data):
            questions["count"].update(min=None, max=None)

        previous = edit(free)
        for key, value in (("min", 0), ("max", 100)):
            self.refused_after(
                edit(lambda f, q, data: q["count"].update({key: value}), previous),
                f"questions.count.{key}",
                previous=previous,
            )
        self.refused_after(
            edit(lambda f, q, data: q["count"].update(integer=True, min=0, max=100)),
            "questions.count.integer",
        )

    def test_narrower_limits_that_lose_nothing_warn(self):
        for name, new, saves in (
            ("reasons", {"min_selected": 3}, True),
            ("reasons", {"max_selected": 2}, True),
            ("marks", {"max_spans": 1}, False),
            ("note", {"max_chars": 5}, False),
            ("quality", {"required": True}, True),
            ("note", {"publishable": True}, True),
        ):
            with self.subTest(name=name, new=new):
                proposed = edit(lambda f, q, data: q[name].update(new))
                (changed,) = self.allowed_both(proposed)
                self.assertTrue(changed.warning)
                stored = self.evolve(proposed, saves=saves)
                if not saves:
                    # what the warning is about
                    with self.assertRaises(ResultRefused):
                        check_result(stored, DROPPED, texts(), False)
        for name, new in (
            ("reasons", {"min_selected": 0}),
            ("reasons", {"max_selected": None}),
            ("marks", {"max_spans": 500}),
            ("note", {"max_chars": 500}),
            ("decision", {"required": False}),
        ):
            with self.subTest(name=name, new=new):
                (changed,) = self.allowed_both(
                    edit(lambda f, q, data: q[name].update(new))
                )
                self.assertEqual(changed.warning, "")

    def test_wording_changes_warn(self):
        for name, new in (
            ("decision", {"title": "Use it?"}),
            ("decision", {"description": "For training."}),
            ("quality", {"scale_labels": {"1": "bad"}}),
        ):
            with self.subTest(name=name, new=new):
                (changed,) = self.allowed_both(
                    edit(lambda f, q, data: q[name].update(new))
                )
                self.assertTrue(changed.warning)

    def test_a_rating_cannot_change_between_scale_and_stars(self):
        # the two send another result type, so the save check would refuse every stored answer and draft
        for name, widget in (("quality", "stars"), ("fluency", "scale")):
            with self.subTest(name=name, widget=widget):
                proposed = edit(lambda f, q, data: q[name].update(widget=widget))
                with self.assertRaises(ResultRefused) as caught:
                    check_result(proposed, DROPPED, texts(), False)
                self.assertEqual(caught.exception.code, "wrong_type")
                (refused,) = self.refused_after(proposed, f"questions.{name}.widget")
                self.assertIn("stars", refused.reason)

        # nor by retiring the question and putting it back
        retired = self.evolve(edit(lambda f, q, data: drop(data, "fluency")))
        question = dict(FORM["questions"][3], widget="scale")
        self.refused_after(
            edit(lambda f, q, data: data["questions"].append(question), retired),
            "questions.fluency.widget",
            previous=retired,
        )

    def test_the_layouts_of_a_choice_keep_the_stored_answers_saveable(self):
        for layout in ("inline", "dropdown"):
            with self.subTest(layout=layout):
                self.evolve(
                    edit(lambda f, q, data: q["decision"].update(layout=layout))
                )

    def test_a_required_question_that_newly_applies_warns(self):
        wider = {"question": "decision", "any_of": ["drop", "keep"]}
        for name, value in (("reasons", None), ("reasons", wider), ("errors", None)):
            with self.subTest(name=name, value=value):
                proposed = edit(lambda f, q, data: q[name].update(visible_when=value))
                (changed,) = self.allowed_both(proposed)
                self.assertIn("required", changed.warning)

        # not required: nothing to warn about
        optional = edit(lambda f, q, data: q["reasons"].update(required=False))
        (changed,) = self.allowed_both(
            edit(lambda f, q, data: q["reasons"].pop("visible_when"), optional),
            previous=optional,
        )
        self.assertEqual(changed.warning, "")

        # a required question that comes back from retirement
        for required, check in ((True, self.assertIn), (False, self.assertNotIn)):
            with self.subTest(restored_required=required):
                retired = self.evolve(edit(lambda f, q, data: drop(data, "reasons")))
                question = dict(FORM["questions"][1], required=required)
                proposed = edit(
                    lambda f, q, data: data["questions"].append(question), retired
                )
                changes = diff(retired, proposed, True)
                (restored,) = [c for c in changes if c.kind == "question_restored"]
                check("required", restored.warning)
                self.assertEqual(
                    [c.warning for c in diff(retired, proposed, False) if c.warning],
                    [],
                )

    def test_one_label_per_mark_cannot_be_taken_back(self):
        def one(fields, questions, data):
            questions["errors"]["multiple_labels_per_span"] = False

        self.refused_after(edit(one), "questions.errors.multiple_labels_per_span")
        self.allowed_both(
            edit(lambda f, q, data: q["marks"].update(multiple_labels_per_span=True))
        )


class ConditionTests(Base):
    def test_visible_when_widen_only(self):
        def condition(name, value, previous=None):
            return edit(lambda f, q, data: q[name].update(visible_when=value), previous)

        for name, value in (
            ("reasons", None),
            ("reasons", {"question": "decision", "any_of": ["drop", "keep"]}),
        ):
            with self.subTest(value=value):
                proposed = condition(name, value)
                self.allowed_both(proposed)
                self.evolve(proposed)
        for name, value in (
            ("note", {"question": "decision", "any_of": ["keep"]}),
            ("reasons", {"question": "decision", "any_of": ["keep"]}),
        ):
            with self.subTest(value=value):
                (refused,) = self.refused_after(
                    condition(name, value), f"questions.{name}.visible_when"
                )
                # no option was removed, and the reason does not say one was
                self.assertIn("can only get wider", refused.reason)

        def second(fields, questions, data):
            data["questions"].insert(
                1,
                {
                    "name": "other",
                    "title": "Other?",
                    "type": "single_choice",
                    "options": [option("drop"), option("keep")],
                },
            )
            questions["reasons"]["visible_when"]["question"] = "other"

        self.refused_after(edit(second), "questions.reasons.visible_when")

    # ---- the review finding: an option a condition names ----

    def replace_drop(self, then=lambda fields, questions, data: None):
        """Take out the option ``drop``, which the condition of ``reasons`` names."""

        def change(fields, questions, data):
            without(questions["decision"], "drop")
            questions["decision"]["options"].append(option("discard"))
            then(fields, questions, data)

        return change

    def test_an_option_a_condition_names_cannot_be_removed(self):
        # keeping the condition as it was: the validator refuses the proposal itself
        with self.assertRaises(SchemaError):
            edit(self.replace_drop())

        # naming the new option instead would export every old answer of ``reasons`` as null
        def moved(fields, questions, data):
            questions["reasons"]["visible_when"]["any_of"] = ["discard"]

        proposed = edit(self.replace_drop(moved))
        self.assertIsNone(normalise(proposed, DROPPED)["reasons"])
        (refused,) = self.refused_after(proposed, "questions.reasons.visible_when")
        self.assertIn("remove the whole condition", refused.reason)

        # the same where only one of two named options goes
        previous = edit(
            lambda f, q, data: (
                q["decision"]["options"].append(option("discard")),
                q["reasons"]["visible_when"]["any_of"].append("discard"),
            )
        )

        def shorter(fields, questions, data):
            without(questions["decision"], "discard")
            questions["reasons"]["visible_when"]["any_of"] = ["drop"]

        self.refused_after(
            edit(shorter, previous),
            "questions.reasons.visible_when",
            previous=previous,
        )

    def test_removing_the_whole_condition_frees_the_option(self):
        def freed(fields, questions, data):
            questions["reasons"].pop("visible_when")

        stored = self.evolve(edit(self.replace_drop(freed)))
        self.assertIn(("drop", True), codes(by_name(stored)["decision"]))
        self.assertEqual(normalise(stored, DROPPED)["reasons"], ["spam", "adult"])

    def test_retiring_the_dependent_question_keeps_its_condition_and_its_answers(self):
        def retired(fields, questions, data):
            drop(data, "reasons")

        stored = self.evolve(edit(self.replace_drop(retired)))
        reasons = by_name(stored)["reasons"]
        self.assertTrue(reasons.retired)
        self.assertEqual(reasons.visible_when.any_of, ("drop",))
        self.assertEqual(normalise(stored, DROPPED)["reasons"], ["spam", "adult"])
        self.assertIsNone(normalise(stored, KEPT)["reasons"])

    def test_an_option_that_only_a_retired_question_names_can_be_removed(self):
        previous = self.evolve(edit(lambda f, q, data: drop(data, "reasons")))
        stored = self.evolve(edit(self.replace_drop(), previous), previous)
        self.assertEqual(normalise(stored, DROPPED)["reasons"], ["spam", "adult"])

        # it cannot come back with a condition that would hide the old answers, only without one
        def back(condition):
            question = copy.deepcopy(FORM["questions"][1])
            question["visible_when"] = condition
            return edit(lambda f, q, data: data["questions"].append(question), stored)

        self.refused_after(
            back({"question": "decision", "any_of": ["discard"]}),
            "questions.reasons.visible_when",
            previous=stored,
        )
        self.evolve(back(None), stored)

    def test_a_source_question_is_retired_with_its_dependants(self):
        proposed = edit(
            lambda f, q, data: drop(data, "decision", "reasons", "corrected", "errors")
        )
        stored = self.evolve(proposed)
        self.assertEqual(
            [q.name for q in stored.questions if q.retired],
            ["decision", "reasons", "corrected", "errors"],
        )
        self.assertEqual(normalise(stored, DROPPED)["reasons"], ["spam", "adult"])
        self.assertNotIn("visibleWhen", generate_label_config(stored))

    def test_a_source_question_cannot_be_retired_under_a_live_condition(self):
        with self.assertRaises(SchemaError):
            edit(lambda f, q, data: drop(data, "decision"))

        def freed(fields, questions, data):
            drop(data, "decision")
            for name in ("reasons", "corrected", "errors"):
                questions[name].pop("visible_when")

        self.evolve(edit(freed))

    def test_a_retired_question_may_end_up_before_its_source(self):
        previous = self.evolve(edit(lambda f, q, data: drop(data, "reasons")))

        def moved(fields, questions, data):
            data["questions"].append(data["questions"].pop(0))
            for name in ("corrected", "errors"):
                questions[name].pop("visible_when")

        stored = self.evolve(edit(moved, previous), previous)
        self.assertEqual(normalise(stored, DROPPED)["reasons"], ["spam", "adult"])


class SpanLabelTests(Base):
    """Label Studio drops the label it no longer knows from a mark it loads, and ``check_result`` then drops the
    mark: a label that marks use stays in the form."""

    def removal(self):
        return edit(lambda f, q, data: without(q["marks"], "place", key="labels"))

    def test_a_label_that_marks_use_cannot_be_removed(self):
        (refused,) = self.refused_after(
            self.removal(),
            "questions.marks.labels.place",
            in_use={("marks", "place")},
        )
        self.assertIn("Rename", refused.reason)

    def test_not_knowing_the_marks_counts_as_in_use(self):
        self.refused_after(self.removal(), "questions.marks.labels.place", in_use=None)
        with self.assertRaises(EvolutionRefused):
            apply(base(), self.removal(), True)

    def test_an_unused_label_is_deprecated(self):
        stored = self.evolve(
            self.removal(), in_use={("marks", "person"), ("errors", "place")}
        )
        self.assertEqual(
            codes(by_name(stored)["marks"]), [("person", False), ("place", True)]
        )
        self.assertNotIn('alias="place"', generate_label_config(stored))

    def test_another_code_for_a_used_label_is_a_removal(self):
        def change(fields, questions, data):
            questions["marks"]["labels"][1]["code"] = "town"

        self.refused_after(
            edit(change),
            "questions.marks.labels.place",
            "questions.marks.labels.town.label",
            in_use={("marks", "place")},
        )

    def test_a_used_label_can_be_renamed(self):
        def change(fields, questions, data):
            questions["marks"]["labels"][1]["label"] = "Town"

        proposed = edit(change)
        self.allowed_both(proposed, in_use={("marks", "place")})
        stored = self.evolve(proposed, in_use={("marks", "place")})
        sent = [choices("decision", "drop"), DROPPED[-1]]
        kept = check_result(stored, sent, texts(), False)
        self.assertEqual(kept[1]["value"]["labels"], ["place"])

    def test_retiring_the_whole_span_question_is_allowed_with_a_warning(self):
        proposed = edit(lambda f, q, data: drop(data, "marks"))
        (retired,) = diff(base(), proposed, True, labels_in_use={("marks", "place")})
        self.assertTrue(retired.allowed)
        self.assertIn("saved again", retired.warning)
        stored = self.evolve(proposed, in_use={("marks", "place")})
        self.assertEqual(codes(by_name(stored)["marks"])[1], ("place", False))


class RandomEvolutionTests(Base):
    """Many proposals at random: whatever is allowed can be stored and keeps every old answer."""

    def mutate(self, rng, data):
        questions = data["questions"]
        question = rng.choice(questions)
        key = "labels" if "labels" in question else "options"
        steps = [
            lambda: questions.remove(question),
            lambda: questions.insert(
                rng.randrange(len(questions)),
                questions.pop(rng.randrange(len(questions))),
            ),
            lambda: question.update(required=not question["required"]),
            lambda: question.pop("visible_when", None),
            lambda: question.update(
                visible_when={
                    "question": "decision",
                    "any_of": rng.sample(["keep", "drop", "new"], rng.randint(1, 3)),
                }
            ),
            lambda: question.update(max=rng.randint(2, 10)),
            lambda: question.update(min_selected=rng.randint(0, 2)),
            lambda: question.update(widget=rng.choice(["scale", "stars"])),
            lambda: question.update(layout=rng.choice(["inline", "dropdown"])),
        ]
        if key in question:
            steps += [
                lambda: question[key].pop(rng.randrange(len(question[key]))),
                lambda: question[key].append(
                    option(rng.choice(["new", "spam", "keep"]))
                ),
                lambda: question[key].reverse(),
            ]
        rng.choice(steps)()

    def test_whatever_is_allowed_keeps_every_old_answer(self):
        rng = random.Random(15)
        stored, allowed, deprecated, retired = base(), 0, 0, 0
        for round_number in range(4000):
            if round_number % 40 == 0:
                stored = base()
            data = draft_of(stored)
            for _ in range(rng.randint(1, 3)):
                if data["questions"]:
                    self.mutate(rng, data)
            try:
                proposed = parse_schema(data)
                stored = self.evolve(proposed, stored, in_use=UNUSED)
            except (SchemaError, EvolutionRefused):
                continue
            allowed += 1
            retired += any(q.retired for q in stored.questions)
            deprecated += any(o.deprecated for q in stored.questions for o in q.options)
        # the run is only worth something if it got somewhere
        self.assertGreater(min(allowed, deprecated, retired), 100)

    def test_the_answers_checked_above_are_real(self):
        before = normalise(base(), DROPPED), normalise(base(), KEPT)
        for question in base().questions:
            self.assertTrue(
                any(answers[question.name] is not None for answers in before),
                question.name,
            )
        self.assertEqual(normalise(base(), KEPT)["errors"][0]["text"], TRANSLATION[0:5])
