"""P1-2 review round: the generated XML is longer than the schema (``&`` becomes 5 characters, ``"`` 6, a line break
5, and a description is written twice), and the wave 5 policy refuses a label config over ``MAX_LENGTH``.

The validator therefore refuses a schema whose form could not be generated: ``size.estimated_xml_length`` is an upper
bound of the length of the generated text, computed from the parsed schema, and ``parse_schema`` refuses with the code
``form_too_large`` when it is over the policy's cap. So "the validator accepts" implies "the generator succeeds".
"""

import copy
from unittest import mock

from django.test import SimpleTestCase

from label_studio.core.label_config import validate_label_config
from projects.annotation_schema import generator, size
from projects.annotation_schema.errors import SchemaError
from projects.annotation_schema.generator import generate_label_config
from projects.annotation_schema.presets import preset_ids, preset_schema
from projects.annotation_schema.spec import canonical_json, parse_schema
from projects.label_config_policy import MAX_LENGTH, check_label_config

from . import pipeline_xml_checks as checks
from .pipeline_fuzz import random_schema_dict, seeded_rng


def fit(text, limit, single=False):
    """``text`` repeated to ``limit`` characters, with no space or line break at either end; one line when ``single``."""
    text = (text * (limit // max(len(text), 1) + 1))[:limit]
    if single:
        text = " ".join(text.split()) or "x"
    return text.strip() or "x"


def variant(text, index):
    """The same worst characters, different from its siblings (a label may not repeat another label)."""
    return text[: len(text) - 3] + f"{index:03d}"


def question(
    name,
    qtype="multi_choice",
    count=50,
    label="&" * 100,
    description="&" * 300,
    **extra,
):
    q = {
        "name": name,
        "title": "T",
        "type": qtype,
        "options": [
            {"code": f"c{i}", "label": variant(label, i), "description": description}
            for i in range(count)
        ],
    }
    q.update(extra)
    return q


def schema_of(questions, fields=None):
    return {
        "format": 1,
        "title": "T",
        "fields": fields or [{"name": "text", "title": "D", "type": "long_text"}],
        "questions": questions,
    }


def refusal_codes(data):
    try:
        parse_schema(data)
    except SchemaError as error:
        return [p.code for p in error.problems]
    return []


class ReproductionTests(SimpleTestCase):
    def test_two_multi_choice_questions_of_fifty_ampersand_options_are_refused_by_the_validator(
        self,
    ):
        data = schema_of([question("a"), question("b")])
        # the review's reproduction: the canonical JSON is far below 64 KiB and the validator used to accept it,
        # after which generate_label_config raised LabelConfigRefused ("reasonable size")
        self.assertIn("form_too_large", refusal_codes(data))

    def test_the_cap_is_the_policys(self):
        self.assertEqual(size.MAX_XML_CHARS, MAX_LENGTH)

    def test_the_message_names_no_owner_text_and_says_what_to_do(self):
        try:
            parse_schema(schema_of([question("a"), question("b")]))
        except SchemaError as error:
            problem = [p for p in error.problems if p.code == "form_too_large"][0]
        self.assertEqual(problem.path, "")
        self.assertNotIn("&", problem.message)
        self.assertIn("shorter", problem.message)


class WorstCaseTests(SimpleTestCase):
    """Maximum counts (25 questions, 300 options) with the three characters that grow most."""

    TEXTS = {
        "ampersand": "&" * 100,
        "quote": '"' * 100,
        "newline": "\n".join("x" * 9 for _ in range(10))[:100],
        "mixed": ('&"\nx' * 25)[:100],
    }

    def worst(self, text):
        one = fit(text, 100, single=True)
        questions = []
        for index in range(25):
            q = question(
                f"q{index}",
                "multi_choice" if index % 2 else "single_choice",
                12,
                one,
                fit(text, 300),
            )
            q["description"] = fit(text, 500)
            q["title"] = fit(text, 200, single=True)
            questions.append(q)
        fields = [
            {
                "name": f"f{i}",
                "title": fit(text, 120, single=True),
                "type": "text" if i == 0 else "metadata",
                "description": fit(text, 500),
            }
            for i in range(20)
        ]
        return schema_of(questions, fields)

    def dense(self, text):
        """25 questions and 300 options at the maximum counts, with texts sized to stay under the 64 KiB of the
        validator while the escaped XML is as long as it can get."""
        one = fit(text, 30, single=True)
        questions = []
        for index in range(25):
            q = question(
                f"q{index}",
                "multi_choice" if index % 2 else "single_choice",
                12,
                one,
                fit(text, 80),
            )
            q["title"] = fit(text, 20, single=True)
            questions.append(q)
        return schema_of(questions)

    def test_every_worst_case_is_refused_or_generated_under_the_cap(self):
        accepted = refused = 0
        for name, text in self.TEXTS.items():
            for build in (self.worst, self.dense):
                data = build(text)
                try:
                    schema = parse_schema(data)
                except SchemaError as error:
                    # too large as JSON (64 KiB) or too large as XML: both are the validator's refusals
                    self.assertLessEqual(
                        {p.code for p in error.problems},
                        {"form_too_large", "too_large"},
                        name,
                    )
                    refused += 1
                    continue
                xml = generate_label_config(schema)  # must not raise
                self.assertLessEqual(len(xml), MAX_LENGTH, name)
                self.assertLessEqual(len(xml), size.estimated_xml_length(schema), name)
                check_label_config(xml)
                validate_label_config(xml)
                accepted += 1
        self.assertGreater(refused, 0)
        self.assertGreater(accepted, 0)

    def test_the_dense_ampersand_schema_is_refused_by_size_of_form_not_json(self):
        data = self.dense(self.TEXTS["ampersand"])
        self.assertEqual(refusal_codes(data), ["form_too_large"])

    def test_the_ampersand_reproduction_is_a_real_overflow(self):
        data = schema_of([question("a"), question("b")])
        self.assertIn("form_too_large", refusal_codes(data))
        # it really would not have been generated: lift the cap and measure
        with mock.patch.object(size, "MAX_XML_CHARS", 10**9), mock.patch.object(
            generator, "check_label_config", lambda xml: xml
        ):
            xml = generate_label_config(parse_schema(data))
        self.assertGreater(len(xml), MAX_LENGTH)
        with self.assertRaises(Exception):
            check_label_config(xml)

    def test_the_canonical_json_of_the_reproduction_is_small(self):
        with mock.patch.object(size, "MAX_XML_CHARS", 10**9):
            schema = parse_schema(schema_of([question("a"), question("b")]))
        self.assertLess(len(canonical_json(schema).encode("utf-8")), 64 * 1024)


class EstimateTests(SimpleTestCase):
    def real_length(self, schema):
        with mock.patch.object(generator, "check_label_config", lambda xml: xml):
            return len(generate_label_config(schema))

    def test_the_estimate_is_an_upper_bound_for_every_preset_and_not_wildly_loose(self):
        for preset_id in preset_ids():
            schema = preset_schema(preset_id)
            real = self.real_length(schema)
            estimate = size.estimated_xml_length(schema)
            self.assertGreaterEqual(estimate, real, preset_id)
            self.assertLess(estimate, 2 * real + 2000, preset_id)

    def test_the_estimate_is_an_upper_bound_for_random_schemas(self):
        rng = seeded_rng(77)
        checked = 0
        with mock.patch.object(size, "MAX_XML_CHARS", 10**9):
            for _ in range(600):
                try:
                    schema = parse_schema(random_schema_dict(rng))
                except SchemaError:
                    continue
                self.assertGreaterEqual(
                    size.estimated_xml_length(schema), self.real_length(schema)
                )
                checked += 1
        self.assertGreater(checked, 400)

    def test_the_estimate_is_an_upper_bound_for_texts_made_of_the_worst_characters(
        self,
    ):
        for text in ("&", '"', "a\nb\tc", "&\"'\n\t<>"[:5], "\n"):
            one = fit(text, 100, single=True)
            many = fit(text, 300)
            data = schema_of(
                [
                    question("a", "single_choice", 4, one, many),
                    {
                        "name": "r",
                        "title": one,
                        "type": "rating",
                        "scale_labels": {"1": one, "5": one},
                        "required": True,
                    },
                    {
                        "name": "t",
                        "title": "T",
                        "type": "text",
                        "placeholder": one,
                        "required": True,
                        "prefill_field": "text",
                    },
                    {
                        "name": "s",
                        "title": "S",
                        "type": "span_labels",
                        "labels": [{"code": "p", "label": one, "description": many}],
                    },
                    {
                        "name": "n",
                        "title": "N",
                        "type": "number",
                        "min": 0.001,
                        "max": 999999999.999,
                        "step": 0.001,
                        "required": True,
                    },
                ],
                [
                    {
                        "name": "text",
                        "title": one,
                        "type": "long_text",
                        "description": many,
                    },
                    {"name": "m", "title": one, "type": "metadata"},
                ],
            )
            with mock.patch.object(size, "MAX_XML_CHARS", 10**9):
                schema = parse_schema(data)
            self.assertGreaterEqual(
                size.estimated_xml_length(schema), self.real_length(schema), repr(text)
            )

    def test_a_normal_large_schema_is_not_refused(self):
        from .test_pipeline_generator import largest_schema

        schema = parse_schema(largest_schema())
        real = self.real_length(schema)
        self.assertLess(size.estimated_xml_length(schema), MAX_LENGTH)
        self.assertLess(real, 60000)

    def test_a_schema_the_validator_accepts_always_generates(self):
        rng = seeded_rng(79)
        count = 0
        for _ in range(400):
            try:
                schema = parse_schema(random_schema_dict(rng))
            except SchemaError:
                continue
            self.assertLessEqual(len(generate_label_config(schema)), MAX_LENGTH)
            count += 1
        self.assertGreater(count, 250)


class EachTermTests(SimpleTestCase):
    """One schema per term of the estimate, built so that the term is most of the length. The estimate is a sum of
    generous parts; a part that is dropped must make the estimate fall below the real length for one of these.
    """

    def real_and_estimate(self, data):
        with mock.patch.object(size, "MAX_XML_CHARS", 10**9):
            schema = parse_schema(data)
            with mock.patch.object(generator, "check_label_config", lambda xml: xml):
                real = len(
                    generate_label_config(schema)
                )  # the re-check inside needs the lifted cap too
        return real, size.estimated_xml_length(schema)

    def assert_bound(self, data, minimum_real):
        real, estimate = self.real_and_estimate(data)
        self.assertGreater(real, minimum_real)
        self.assertGreaterEqual(estimate, real)
        self.assertLess(
            estimate, real * 2 + 3000
        )  # and the term is not counted twice over

    def single(self, name, **extra):
        q = {
            "name": name,
            "title": "T",
            "type": "single_choice",
            "options": [{"code": "a", "label": "A"}, {"code": "b", "label": "B"}],
        }
        q.update(extra)
        return q

    def test_line_breaks_in_descriptions(self):
        text = "a\n" * 249 + "a"  # 250 line breaks, each five characters in the XML
        questions = [self.single(f"q{i}", description=text) for i in range(25)]
        fields = [
            {"name": "text", "title": "D", "type": "long_text", "description": text}
        ]
        self.assert_bound(schema_of(questions, fields), 25 * 1000)

    def test_a_legend_repeats_the_label(self):
        label = "&" * 97
        options = [
            {"code": f"c{i}", "label": variant(label, i), "description": "x"}
            for i in range(50)
        ]
        questions = [self.single(f"q{i}", options=list(options)) for i in range(6)]
        self.assert_bound(schema_of(questions), 6 * 50 * 480)

    def test_many_small_options(self):
        options = [{"code": f"c{i}", "label": f"L{i}"} for i in range(50)]
        questions = [self.single(f"q{i}", options=list(options)) for i in range(6)]
        self.assert_bound(schema_of(questions), 6 * 50 * 40)

    def test_a_required_message_repeats_the_title(self):
        title = "&" * 200
        questions = [
            self.single(f"q{i}", title=title, required=True) for i in range(25)
        ]
        self.assert_bound(schema_of(questions), 25 * 2000)

    def test_question_descriptions(self):
        questions = [self.single(f"q{i}", description="&" * 500) for i in range(25)]
        self.assert_bound(schema_of(questions), 25 * 2500)

    def test_long_scale_labels_and_a_placeholder(self):
        questions = [
            {
                "name": "r",
                "title": "R",
                "type": "rating",
                "min": 0,
                "max": 10,
                "scale_labels": {str(i): "&" * 100 for i in range(11)},
            },
            {"name": "t", "title": "T", "type": "text", "placeholder": "&" * 100},
        ]
        self.assert_bound(schema_of(questions), 5000)

    def test_span_labels_and_their_hints(self):
        labels = [
            {"code": f"s{i}", "label": variant("&" * 100, i), "description": "&" * 300}
            for i in range(30)
        ]
        questions = [
            {"name": "sp", "title": "S", "type": "span_labels", "labels": labels}
        ]
        self.assert_bound(schema_of(questions), 30 * 1500)

    def test_a_condition_with_ten_codes(self):
        options = [{"code": "c" * 38 + f"{i:02d}", "label": f"L{i}"} for i in range(10)]
        questions = [self.single("gate", options=options)] + [
            self.single(
                f"q{i}",
                visible_when={
                    "question": "gate",
                    "any_of": [o["code"] for o in options],
                },
            )
            for i in range(24)
        ]
        self.assert_bound(schema_of(questions), 24 * 400)
