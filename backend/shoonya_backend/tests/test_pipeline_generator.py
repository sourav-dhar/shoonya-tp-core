"""P1-2: the label-config generator (design spec B.3, B.4, B.14).

Pure tests (no database): the generator takes a parsed ``Schema`` and returns the Label Studio 1.4.0 XML. The exact
shapes in ``ExactShapeTests`` are the ones the P0-1 spike rendered in the real annotation screens (the frontend repo's
``e2e/support/customSchemaFixtures.js``); a change in them needs a new browser check.

Everything an owner can write ends up in an attribute value, so the tests put markers and hostile-looking strings into
every slot and look at where they come out.
"""

import copy
import time

from django.test import SimpleTestCase
from lxml import etree

from label_studio.core.label_config import validate_label_config
from projects.annotation_schema import generator
from projects.annotation_schema.generator import generate_label_config
from projects.annotation_schema.spec import (
    Schema,
    canonical_dict,
    parse_schema,
)
from projects.label_config_policy import check_label_config

from . import pipeline_xml_checks as checks
from .pipeline_fuzz import random_schema_dict, seeded_rng
from .pipeline_payloads import ALLOWED, HOSTILE, MULTILINE_ONLY, SPEC_EXAMPLE


def gen(data, **kwargs):
    return generate_label_config(parse_schema(data, **kwargs))


def doc(questions, fields=None):
    return {
        "format": 1,
        "title": "T",
        "fields": fields
        or [
            {"name": "text", "title": "Document", "type": "long_text"},
            {"name": "url", "title": "Source", "type": "metadata"},
        ],
        "questions": questions,
    }


def two(name="pick", **extra):
    question = {
        "name": name,
        "title": "Pick one",
        "type": "single_choice",
        "options": [
            {"code": "yes", "label": "Yes"},
            {"code": "no", "label": "No"},
        ],
    }
    question.update(extra)
    return question


def find(xml, tag):
    return list(checks.parse(xml).iter(tag))


class ExactShapeTests(SimpleTestCase):
    """The configs the P0-1 spike rendered in Label Studio 1.4.0, regenerated from schemas."""

    def test_keep_drop_is_the_shape_p0_1_rendered(self):
        data = doc(
            [
                {
                    "name": "decision",
                    "title": "Keep this document?",
                    "type": "single_choice",
                    "required": True,
                    "layout": "inline",
                    "options": [
                        {"code": "keep", "label": "Keep", "hotkey": "k"},
                        {"code": "drop", "label": "Drop", "hotkey": "d"},
                    ],
                },
                {
                    "name": "drop_reasons",
                    "title": "Why drop it?",
                    "type": "multi_choice",
                    "required": True,
                    "min_selected": 1,
                    "visible_when": {"question": "decision", "any_of": ["drop"]},
                    "options": [
                        {"code": "spam_ads", "label": "Spam or advertising"},
                        {"code": "wrong_language", "label": "Wrong language"},
                    ],
                },
                {
                    "name": "quality",
                    "title": "Content quality",
                    "type": "rating",
                    "min": 1,
                    "max": 5,
                    "scale_labels": {
                        "1": "Very poor",
                        "3": "Acceptable",
                        "5": "Excellent",
                    },
                },
                {
                    "name": "note",
                    "title": "Comment (optional)",
                    "type": "text",
                    "rows": 2,
                },
            ],
            fields=[
                {"name": "text", "title": "Document", "type": "long_text"},
                {"name": "url", "title": "Source address", "type": "metadata"},
            ],
        )
        expected = """<View>
  <Style>.ant-input { font-size: large; }</Style>
  <View>
    <Header value="Document" size="4"/>
    <Text name="f_text" value="$f_text"/>
    <Header value="Source address - $f_url" size="6"/>
  </View>
  <View>
    <Header value="Keep this document?" size="4"/>
    <Choices name="q_decision" toName="f_text" choice="single-radio" showInline="true" required="true" requiredMessage="Please answer: Keep this document?">
      <Choice value="Keep" alias="keep" hotkey="k"/>
      <Choice value="Drop" alias="drop" hotkey="d"/>
    </Choices>
  </View>
  <View visibleWhen="choice-selected" whenTagName="q_decision" whenChoiceValue="drop">
    <Header value="Why drop it?" size="4"/>
    <Choices name="q_drop_reasons" toName="f_text" choice="multiple" required="true" requiredMessage="Please answer: Why drop it?">
      <Choice value="Spam or advertising" alias="spam_ads" hotkey="6"/>
      <Choice value="Wrong language" alias="wrong_language" hotkey="7"/>
    </Choices>
  </View>
  <View>
    <Header value="Content quality" size="4"/>
    <Choices name="q_quality" toName="f_text" choice="single-radio" showInline="true">
      <Choice value="1 - Very poor" alias="1" hotkey="1"/>
      <Choice value="2" alias="2" hotkey="2"/>
      <Choice value="3 - Acceptable" alias="3" hotkey="3"/>
      <Choice value="4" alias="4" hotkey="4"/>
      <Choice value="5 - Excellent" alias="5" hotkey="5"/>
    </Choices>
  </View>
  <View>
    <Header value="Comment (optional)" size="4"/>
    <TextArea name="q_note" toName="f_text" rows="2" maxSubmissions="1" editable="true" transcription="true"/>
  </View>
</View>
"""
        self.assertEqual(gen(data), expected)

    def test_translation_with_a_prefilled_box_and_stars_is_the_shape_p0_1_rendered(
        self,
    ):
        data = {
            "format": 1,
            "title": "T",
            "fields": [
                {"name": "source", "title": "Source sentence", "type": "text"},
                {"name": "translation", "title": "Translation", "type": "text"},
                {
                    "name": "target_language",
                    "title": "Target language",
                    "type": "metadata",
                },
            ],
            "questions": [
                {
                    "name": "is_correct",
                    "title": "Is the translation correct?",
                    "type": "single_choice",
                    "required": True,
                    "target": "translation",
                    "options": [
                        {"code": "correct", "label": "Correct", "hotkey": "c"},
                        {"code": "has_errors", "label": "Has errors", "hotkey": "e"},
                        {"code": "wrong", "label": "Wrong", "hotkey": "w"},
                    ],
                },
                {
                    "name": "fluency",
                    "title": "Fluency",
                    "type": "rating",
                    "widget": "stars",
                    "target": "translation",
                },
                {
                    "name": "corrected",
                    "title": "Corrected translation",
                    "type": "text",
                    "required": True,
                    "rows": 4,
                    "target": "translation",
                    "prefill_field": "translation",
                    "visible_when": {
                        "question": "is_correct",
                        "any_of": ["has_errors", "wrong"],
                    },
                },
            ],
        }
        expected = """<View>
  <Style>.ant-input { font-size: large; }</Style>
  <View>
    <Header value="Source sentence" size="4"/>
    <Text name="f_source" value="$f_source"/>
    <Header value="Translation" size="4"/>
    <Text name="f_translation" value="$f_translation"/>
    <Header value="Target language - $f_target_language" size="6"/>
  </View>
  <View>
    <Header value="Is the translation correct?" size="4"/>
    <Choices name="q_is_correct" toName="f_translation" choice="single-radio" required="true" requiredMessage="Please answer: Is the translation correct?">
      <Choice value="Correct" alias="correct" hotkey="c"/>
      <Choice value="Has errors" alias="has_errors" hotkey="e"/>
      <Choice value="Wrong" alias="wrong" hotkey="w"/>
    </Choices>
  </View>
  <View>
    <Header value="Fluency" size="4"/>
    <Rating name="q_fluency" toName="f_translation" maxRating="5" icon="star" size="medium"/>
  </View>
  <View visibleWhen="choice-selected" whenTagName="q_is_correct" whenChoiceValue="has_errors,wrong">
    <Header value="Corrected translation" size="4"/>
    <TextArea name="q_corrected" toName="f_translation" value="$f_translation" rows="4" transcription="true" showSubmitButton="true" maxSubmissions="1" editable="false" required="true" requiredMessage="Please answer: Corrected translation"/>
  </View>
</View>
"""
        self.assertEqual(gen(data), expected)

    def test_span_labels_and_a_number_are_the_shape_p0_1_rendered(self):
        data = doc(
            [
                {
                    "name": "entities",
                    "title": "Mark names",
                    "type": "span_labels",
                    "labels": [
                        {
                            "code": "person",
                            "label": "Person",
                            "colour": "green",
                            "hotkey": "p",
                            "description": "A named person",
                        },
                        {
                            "code": "place",
                            "label": "Place",
                            "colour": "red",
                            "hotkey": "l",
                        },
                        {"code": "org", "label": "Organisation", "colour": "blue"},
                    ],
                },
                {
                    "name": "count",
                    "title": "How many names?",
                    "type": "number",
                    "min": 0,
                    "max": 100,
                },
            ],
            fields=[{"name": "text", "title": "Document", "type": "long_text"}],
        )
        expected = """<View>
  <Style>.ant-input { font-size: large; }</Style>
  <View>
    <Header value="Document" size="4"/>
    <Text name="f_text" value="$f_text"/>
  </View>
  <View>
    <Header value="Mark names" size="4"/>
    <Labels name="q_entities" toName="f_text">
      <Label value="Person" alias="person" background="#1b7f3b" hotkey="p" hint="A named person"/>
      <Label value="Place" alias="place" background="#a8232b" hotkey="l"/>
      <Label value="Organisation" alias="org" background="#1f5fa8" hotkey="1"/>
    </Labels>
  </View>
  <View>
    <Header value="How many names?" size="4"/>
    <Number name="q_count" toName="f_text" min="0" max="100"/>
  </View>
</View>
"""
        self.assertEqual(gen(data), expected)


class WhitelistTests(SimpleTestCase):
    def test_the_generators_constants_are_the_tests_own_literals(self):
        self.assertEqual(generator.ALLOWED_TAGS, checks.TAGS)
        self.assertEqual(
            {
                tag: frozenset(attrs)
                for tag, attrs in generator.ALLOWED_ATTRIBUTES.items()
            },
            checks.ATTRIBUTES,
        )
        self.assertEqual(generator.STYLE_RULE, checks.STYLE_RULE)

    def test_the_tags_the_spec_forbids_are_not_whitelisted(self):
        for tag in (
            "HyperText",
            "Paragraphs",
            "Table",
            "Image",
            "Audio",
            "List",
            "Ranker",
            "Filter",
            "Collapse",
            "Dialog",
            "Repeater",
            "Script",
        ):
            self.assertNotIn(tag, generator.ALLOWED_TAGS)

    def test_only_whitelisted_tags_and_attributes_and_no_text_nodes(self):
        schemas = [
            parse_schema(copy.deepcopy(SPEC_EXAMPLE)),
            parse_schema(full_schema()),
        ]
        for schema in schemas:
            xml = generate_label_config(schema)
            checks.check_structure(self, schema, xml)

    def test_the_only_element_with_text_is_style_and_it_holds_the_one_allowed_rule(
        self,
    ):
        xml = gen(doc([two()]))
        root = checks.parse(xml)
        with_text = [n for n in root.iter() if (n.text or "").strip()]
        self.assertEqual([n.tag for n in with_text], ["Style"])
        self.assertEqual(with_text[0].text, ".ant-input { font-size: large; }")

    def test_every_text_tag_shows_a_field_and_nothing_an_owner_wrote(self):
        data = doc([two()])
        data["fields"][0]["title"] = "Shown title"
        data["fields"][0]["description"] = "Shown description"
        for node in find(gen(data), "Text"):
            self.assertRegex(node.attrib["value"], r"^\$f_[a-z][a-z0-9_]*$")
            self.assertEqual("f_" + node.attrib["name"][2:], node.attrib["value"][1:])

    def test_option_descriptions_are_never_put_in_a_text_tag(self):
        marker = "ZZDESC1"
        data = doc(
            [
                two(
                    options=[
                        {"code": "yes", "label": "Yes", "description": marker},
                        {"code": "no", "label": "No"},
                    ]
                )
            ]
        )
        xml = gen(data)
        self.assertEqual(xml.count(marker), 1)
        for node in checks.parse(xml).iter():
            if marker in "".join(node.attrib.values()):
                self.assertEqual(node.tag, "Header")
                self.assertEqual(node.attrib["value"], f"Yes - {marker}")
                self.assertEqual(node.attrib["size"], "6")


def full_schema():
    """Every question type, every optional key, descriptions and a condition, for structure checks."""
    return {
        "format": 1,
        "title": "Everything",
        "instructions": "Not in the XML.",
        "fields": [
            {
                "name": "text",
                "title": "Document",
                "type": "long_text",
                "span_granularity": "word",
                "description": "The document",
            },
            {
                "name": "other",
                "title": "Other text",
                "type": "text",
                "max_display_chars": 10,
            },
            {
                "name": "url",
                "title": "Address",
                "type": "metadata",
                "source": "page_url",
            },
        ],
        "questions": [
            {
                "name": "gate",
                "title": "Gate",
                "description": "Choose",
                "type": "single_choice",
                "layout": "dropdown",
                "required": True,
                "options": [
                    {"code": "a", "label": "A", "hotkey": "1", "description": "First"},
                    {"code": "b", "label": "B", "hotkey": "2"},
                ],
            },
            {
                "name": "many",
                "title": "Many",
                "type": "multi_choice",
                "min_selected": 1,
                "max_selected": 2,
                "visible_when": {"question": "gate", "any_of": ["a", "b"]},
                "options": [{"code": "x", "label": "X"}, {"code": "y", "label": "Y"}],
            },
            {"name": "scale", "title": "Scale", "type": "rating", "min": 0, "max": 3},
            {
                "name": "stars",
                "title": "Stars",
                "type": "rating",
                "widget": "stars",
                "max": 4,
            },
            {
                "name": "amount",
                "title": "Amount",
                "type": "number",
                "min": -2.5,
                "max": 10,
                "step": 0.5,
                "required": True,
            },
            {
                "name": "free",
                "title": "Free",
                "type": "text",
                "placeholder": "Type here",
                "target": "other",
            },
            {
                "name": "fixed",
                "title": "Fix it",
                "type": "text",
                "prefill_field": "other",
                "target": "other",
            },
            {
                "name": "spans",
                "title": "Spans",
                "type": "span_labels",
                "multiple_labels_per_span": True,
                "labels": [
                    {
                        "code": "p",
                        "label": "P",
                        "colour": "teal",
                        "description": "Hint",
                    },
                    {"code": "q", "label": "Q"},
                ],
            },
        ],
    }


class OwnerStringTests(SimpleTestCase):
    def marked(self):
        """A schema with a unique marker in every string slot, and where each marker may appear."""
        data = full_schema()
        expected = {}

        def mark(node, key, tag, attr, composite=None, extra=None):
            marker = f"MK{len(expected):03d}"
            node[key] = marker
            places = {(tag, attr)}
            if extra:
                places |= extra
            expected[marker] = places
            return marker

        data["title"] = "MKTITLE"
        data["instructions"] = "MKINSTR"
        expected["MKTITLE"] = set()
        expected["MKINSTR"] = set()
        for field in data["fields"]:
            mark(field, "title", "Header", "value")
            if "description" in field:
                mark(field, "description", "Header", "value")
        for q in data["questions"]:
            extra = {("Choices", "requiredMessage")} | {("Rating", "requiredMessage")}
            extra |= {("Number", "requiredMessage"), ("TextArea", "requiredMessage")}
            mark(q, "title", "Header", "value", extra=extra)
            if "description" in q:
                mark(q, "description", "Header", "value")
            if "placeholder" in q:
                mark(q, "placeholder", "TextArea", "placeholder")
            for key in ("options", "labels"):
                for option in q.get(key, []):
                    if q["type"] == "span_labels":
                        mark(option, "label", "Label", "value")
                        if "description" in option:
                            mark(option, "description", "Label", "hint")
                    else:
                        mark(
                            option,
                            "label",
                            "Choice",
                            "value",
                            extra={("Header", "value")},
                        )
                        if "description" in option:
                            mark(option, "description", "Header", "value")
        data["questions"][2]["scale_labels"] = {"1": "MKSCALE1", "3": "MKSCALE3"}
        expected["MKSCALE1"] = {("Choice", "value")}
        expected["MKSCALE3"] = {("Choice", "value")}
        return data, expected

    def test_owner_strings_only_in_attribute_values(self):
        data, expected = self.marked()
        xml = gen(data)
        root = checks.parse(xml)
        for marker, places in expected.items():
            where = set()
            for node in root.iter():
                self.assertNotIn(marker, node.tag)
                self.assertNotIn(marker, node.text or "")
                self.assertNotIn(marker, node.tail or "")
                for key, value in node.attrib.items():
                    self.assertNotIn(marker, key)
                    if marker in value:
                        where.add((node.tag, key))
            self.assertTrue(where <= places, f"{marker}: {where} not in {places}")
            self.assertEqual(bool(where), bool(places), f"{marker}: {where}")

    def test_special_characters_round_trip(self):
        # every single-line string in every slot that takes one
        for name, text in ALLOWED.items():
            data = doc(
                [
                    two(
                        title=text,
                        required=True,
                        options=[
                            {"code": "yes", "label": text},
                            {"code": "no", "label": "No"},
                        ],
                    ),
                    {
                        "name": "spans",
                        "title": "S",
                        "type": "span_labels",
                        "labels": [{"code": "p", "label": text}],
                    },
                    {"name": "t", "title": "T", "type": "text", "placeholder": text},
                ],
                fields=[
                    {"name": "text", "title": text, "type": "long_text"},
                    {"name": "meta", "title": text, "type": "metadata"},
                ],
            )
            xml = gen(data)
            root = checks.parse(xml)
            headers = [h.attrib["value"] for h in root.iter("Header")]
            self.assertEqual(headers[0], text, name)
            self.assertIn(text + " - $f_meta", headers, name)
            choice = next(root.iter("Choice"))
            self.assertEqual(
                (choice.attrib["value"], choice.attrib["alias"]), (text, "yes")
            )
            self.assertEqual(next(root.iter("Label")).attrib["value"], text, name)
            self.assertEqual(next(root.iter("TextArea")).attrib["placeholder"], text)
            self.assertEqual(
                next(root.iter("Choices")).attrib["requiredMessage"],
                "Please answer: " + text,
            )
        # line breaks and tabs, where the schema allows them (descriptions)
        for name, text in MULTILINE_ONLY.items():
            data = doc(
                [
                    two(
                        description=text,
                        options=[
                            {"code": "yes", "label": "Yes", "description": text},
                            {"code": "no", "label": "No"},
                        ],
                    ),
                    {
                        "name": "spans",
                        "title": "S",
                        "type": "span_labels",
                        "labels": [{"code": "p", "label": "P", "description": text}],
                    },
                ],
                fields=[
                    {
                        "name": "text",
                        "title": "Doc",
                        "type": "long_text",
                        "description": text,
                    }
                ],
            )
            xml = gen(data)
            root = checks.parse(xml)
            values = [h.attrib["value"] for h in root.iter("Header")]
            self.assertEqual(values.count(text), 2, name)  # field and question
            self.assertIn("Yes - " + text, values, name)
            self.assertEqual(next(root.iter("Label")).attrib["hint"], text, name)
            # the line break survives writing and reading the XML again
            again = etree.tostring(root, encoding="unicode")
            self.assertEqual(
                etree.fromstring(again.encode("utf-8"))
                .find("View/Header[2]")
                .get("value"),
                text,
            )

    def test_text_that_looks_like_markup_or_a_template_stays_text(self):
        for text in (
            "{0.__class__}",
            "%s %d",
            "{{idx}}",
            "&lt;b&gt;",
            "&#60;b&#62;",
            "a & b",
            '"quoted"',
            "it's",
        ):
            xml = gen(doc([two(title=text)]))
            self.assertEqual(find(xml, "Header")[2].attrib["value"], text)
            self.assertNotIn("<b>", xml)
            check_label_config(xml)

    def test_a_label_is_never_formatted_or_expanded(self):
        data = doc(
            [
                two(
                    title="{0.__class__} %(x)s {{idx}}",
                    description="{x} {x}",
                )
            ]
        )
        xml = gen(data)
        self.assertIn('value="{0.__class__} %(x)s {{idx}}"', xml)
        self.assertIn('value="{x} {x}"', xml)

    def test_every_allowed_string_in_every_slot_generates_clean_xml(self):
        for name, text in ALLOWED.items():
            data = doc(
                [
                    two(
                        title=text,
                        options=[
                            {"code": "yes", "label": text},
                            {"code": "no", "label": "No"},
                        ],
                    ),
                    {"name": "t", "title": text, "type": "text", "placeholder": text},
                    {
                        "name": "r",
                        "title": text,
                        "type": "rating",
                        "scale_labels": {"1": text, "5": text},
                    },
                    {
                        "name": "s",
                        "title": text,
                        "type": "span_labels",
                        "labels": [{"code": "a", "label": text, "description": text}],
                    },
                ],
                fields=[
                    {
                        "name": "text",
                        "title": text,
                        "type": "text",
                        "description": text,
                    },
                    {"name": "m", "title": text, "type": "metadata"},
                ],
            )
            schema = parse_schema(data)
            xml = generate_label_config(schema)
            check_label_config(xml)
            validate_label_config(xml)
            checks.check_structure(self, schema, xml)

    def test_a_hostile_string_never_reaches_the_generator(self):
        # every slot refuses every hostile string (P1-1); the generator is not the first line of defence
        for name, text in HOSTILE.items():
            for builder in (
                lambda t: doc([two(title=t)]),
                lambda t: doc(
                    [
                        two(
                            options=[
                                {"code": "a", "label": t},
                                {"code": "b", "label": "B"},
                            ]
                        )
                    ]
                ),
                lambda t: doc(
                    [{"name": "t", "title": "T", "type": "text", "placeholder": t}]
                ),
                lambda t: doc(
                    [two()], fields=[{"name": "text", "title": t, "type": "text"}]
                ),
            ):
                with self.assertRaises(Exception, msg=name):
                    gen(builder(text))


class InputTests(SimpleTestCase):
    def test_only_a_parsed_schema_is_accepted(self):
        for value in (SPEC_EXAMPLE, copy.deepcopy(SPEC_EXAMPLE), "{}", None, [], 7):
            with self.assertRaises(TypeError):
                generate_label_config(value)

    def test_a_hand_built_schema_with_hostile_text_is_refused(self):
        import dataclasses

        schema = parse_schema(doc([two()]))
        q = schema.questions[0]
        option = dataclasses.replace(
            q.options[0], label='"/><HyperText name="x" value="'
        )
        bad_q = dataclasses.replace(q, options=(option,) + q.options[1:])
        bad = dataclasses.replace(schema, questions=(bad_q,))
        with self.assertRaises(ValueError):
            generate_label_config(bad)

    def test_a_schema_with_a_true_alias_built_by_hand_is_refused(self):
        import dataclasses

        schema = parse_schema(doc([two()]))
        q = schema.questions[0]
        option = dataclasses.replace(q.options[0], code="true")
        bad = dataclasses.replace(
            schema,
            questions=(dataclasses.replace(q, options=(option,) + q.options[1:]),),
        )
        with self.assertRaises(ValueError):
            generate_label_config(bad)

    def test_a_hand_built_schema_with_text_that_is_not_normalised_is_refused(self):
        import dataclasses

        schema = parse_schema(doc([two()]))
        q = schema.questions[0]
        option = dataclasses.replace(q.options[0], label="Cafe\u0301")  # not NFC
        bad_q = dataclasses.replace(q, options=(option,) + q.options[1:])
        with self.assertRaises(ValueError):
            generate_label_config(dataclasses.replace(schema, questions=(bad_q,)))

    def test_the_policy_still_runs_on_the_output_when_the_schema_check_is_bypassed(
        self,
    ):
        import dataclasses
        from unittest import mock

        from projects.annotation_schema.errors import SchemaError

        schema = parse_schema(doc([two()]))
        q = schema.questions[0]
        option = dataclasses.replace(q.options[0], label="a < b")
        bad_q = dataclasses.replace(q, options=(option,) + q.options[1:])
        bad = dataclasses.replace(schema, questions=(bad_q,))
        with mock.patch.object(generator, "_require_parsed", lambda schema: None):
            with self.assertRaises(SchemaError):
                generate_label_config(bad)

    def test_the_builder_refuses_a_tag_or_attribute_off_the_whitelist(self):
        root = etree.Element("View")
        for tag in ("HyperText", "Script", "Style2", "view"):
            with self.assertRaises(ValueError):
                generator._add(root, tag)
        for tag, attribute in (
            ("Header", "onclick"),
            ("Choice", "style"),
            ("Text", "valueType"),
            ("Text", "clickableLinks"),
            ("TextArea", "maxlength"),
            ("View", "style"),
            ("Labels", "required"),
        ):
            with self.assertRaises(ValueError, msg=(tag, attribute)):
                generator._add(root, tag, **{attribute: "x"})
        with self.assertRaises(TypeError):
            generator._add(root, "Header", value=5)
        self.assertEqual(len(root), 0)

    def test_an_owner_string_cannot_close_an_attribute_or_open_an_element(self):
        # not reachable through the validator (it refuses angle brackets), but the builder must not depend on that:
        # whatever text it is handed stays one attribute value
        root = etree.Element("View")
        text = 'x"/><HyperText name="p" value="&lt;img onerror=1&gt;'
        generator._add(root, "Header", value=text, size="4")
        again = etree.fromstring(etree.tostring(root))
        self.assertEqual(len(again), 1)
        self.assertEqual(again[0].tag, "Header")
        self.assertEqual(again[0].attrib["value"], text)

    def test_the_input_is_not_changed(self):
        schema = parse_schema(full_schema())
        before = canonical_dict(schema)
        generate_label_config(schema)
        self.assertEqual(canonical_dict(schema), before)

    def test_the_same_schema_gives_the_same_bytes(self):
        first = gen(full_schema()).encode("utf-8")
        for _ in range(5):
            self.assertEqual(gen(copy.deepcopy(full_schema())).encode("utf-8"), first)
        schema = parse_schema(full_schema())
        self.assertEqual(
            generate_label_config(parse_schema(canonical_dict(schema))).encode("utf-8"),
            first,
        )

    def test_the_result_is_text_with_one_trailing_line_break_and_no_declaration(self):
        xml = gen(doc([two()]))
        self.assertIsInstance(xml, str)
        self.assertTrue(xml.startswith("<View>\n"))
        self.assertTrue(xml.endswith("</View>\n"))
        self.assertNotIn("<?xml", xml)
        self.assertNotIn("<!", xml)


class QuestionShapeTests(SimpleTestCase):
    def test_a_single_choice_layouts(self):
        radio = find(gen(doc([two()])), "Choices")[0].attrib
        self.assertEqual(
            dict(radio),
            {"name": "q_pick", "toName": "f_text", "choice": "single-radio"},
        )
        inline = find(gen(doc([two(layout="inline")])), "Choices")[0].attrib
        self.assertEqual(inline["showInline"], "true")
        self.assertNotIn("layout", inline)
        select = find(gen(doc([two(layout="dropdown")])), "Choices")[0].attrib
        self.assertEqual(select["layout"], "select")
        self.assertEqual(select["choice"], "single-radio")
        self.assertNotIn("showInline", select)

    def test_required_adds_the_message_with_the_title_and_only_then(self):
        plain = find(gen(doc([two()])), "Choices")[0].attrib
        self.assertNotIn("required", plain)
        self.assertNotIn("requiredMessage", plain)
        needed = find(gen(doc([two(required=True)])), "Choices")[0].attrib
        self.assertEqual(needed["required"], "true")
        self.assertEqual(needed["requiredMessage"], "Please answer: Pick one")
        explicit_false = find(gen(doc([two(required=False)])), "Choices")[0].attrib
        self.assertNotIn("required", explicit_false)

    def test_the_target_is_the_primary_field_unless_given(self):
        data = doc(
            [two(), two("second", target="other")],
            fields=[
                {"name": "text", "title": "A", "type": "text"},
                {"name": "other", "title": "B", "type": "long_text", "primary": True},
            ],
        )
        choices = find(gen(data), "Choices")
        self.assertEqual([c.attrib["toName"] for c in choices], ["f_other", "f_other"])
        data["questions"][1]["target"] = "text"
        self.assertEqual(
            [c.attrib["toName"] for c in find(gen(data), "Choices")],
            ["f_other", "f_text"],
        )

    def test_a_multi_choice(self):
        data = doc(
            [
                two(
                    "many",
                    type="multi_choice",
                    min_selected=1,
                    max_selected=2,
                    required=True,
                )
            ]
        )
        attrs = find(gen(data), "Choices")[0].attrib
        self.assertEqual(attrs["choice"], "multiple")
        self.assertEqual(attrs["required"], "true")
        for forbidden in (
            "min",
            "max",
            "min_selected",
            "max_selected",
            "maxSubmissions",
        ):
            self.assertNotIn(forbidden, attrs)

    def test_visible_when_wraps_the_question(self):
        data = doc(
            [
                two("gate"),
                two(
                    "later", visible_when={"question": "gate", "any_of": ["yes", "no"]}
                ),
                two("single", visible_when={"question": "gate", "any_of": ["no"]}),
            ]
        )
        views = [
            v for v in checks.parse(gen(data)).iter("View") if "visibleWhen" in v.attrib
        ]
        self.assertEqual(len(views), 2)
        self.assertEqual(
            [dict(v.attrib) for v in views],
            [
                {
                    "visibleWhen": "choice-selected",
                    "whenTagName": "q_gate",
                    "whenChoiceValue": "yes,no",
                },
                {
                    "visibleWhen": "choice-selected",
                    "whenTagName": "q_gate",
                    "whenChoiceValue": "no",
                },
            ],
        )
        # the control is a direct child of the conditional view (Label Studio checks the grandparent for `required`)
        for view in views:
            self.assertEqual(
                [child.tag for child in view], ["Header", "Choices"], view.attrib
            )
        # the source question itself is not wrapped
        gate = find(gen(data), "Choices")[0]
        self.assertEqual(gate.getparent().get("visibleWhen"), None)

    def test_conditions_use_codes_even_when_a_label_is_longer(self):
        data = doc(
            [
                two(
                    "gate",
                    options=[
                        {"code": "yes", "label": "Yes, certainly"},
                        {"code": "no", "label": "Never"},
                    ],
                ),
                two("later", visible_when={"question": "gate", "any_of": ["yes"]}),
            ]
        )
        view = [
            v for v in checks.parse(gen(data)).iter("View") if "visibleWhen" in v.attrib
        ][0]
        self.assertEqual(view.attrib["whenChoiceValue"], "yes")

    def test_rating_scale_and_stars(self):
        scale = doc(
            [
                {
                    "name": "r",
                    "title": "R",
                    "type": "rating",
                    "min": 0,
                    "max": 4,
                    "required": True,
                }
            ]
        )
        choices = find(gen(scale), "Choices")[0]
        self.assertEqual(
            dict(choices.attrib),
            {
                "name": "q_r",
                "toName": "f_text",
                "choice": "single-radio",
                "showInline": "true",
                "required": "true",
                "requiredMessage": "Please answer: R",
            },
        )
        self.assertEqual(
            [(c.attrib["value"], c.attrib["alias"]) for c in choices],
            [(str(n), str(n)) for n in range(0, 5)],
        )
        stars = doc(
            [{"name": "r", "title": "R", "type": "rating", "widget": "stars", "max": 7}]
        )
        rating = find(gen(stars), "Rating")[0]
        self.assertEqual(
            dict(rating.attrib),
            {
                "name": "q_r",
                "toName": "f_text",
                "maxRating": "7",
                "icon": "star",
                "size": "medium",
            },
        )
        self.assertEqual(find(gen(stars), "Choice"), [])
        starred = doc(
            [
                {
                    "name": "r",
                    "title": "R",
                    "type": "rating",
                    "widget": "stars",
                    "required": True,
                }
            ]
        )
        self.assertEqual(find(gen(starred), "Rating")[0].attrib["required"], "true")

    def test_rating_levels_have_codes_that_are_not_labels_of_a_sibling(self):
        data = doc(
            [
                {
                    "name": "r",
                    "title": "R",
                    "type": "rating",
                    "min": 1,
                    "max": 3,
                    "scale_labels": {"1": "3", "2": "1", "3": "2"},
                }
            ]
        )
        xml = gen(data)
        pairs = [(c.attrib["value"], c.attrib["alias"]) for c in find(xml, "Choice")]
        self.assertEqual(pairs, [("1 - 3", "1"), ("2 - 1", "2"), ("3 - 2", "3")])

    def test_number_attributes(self):
        def number(**extra):
            question = {"name": "n", "title": "N", "type": "number"}
            question.update(extra)
            return dict(find(gen(doc([question])), "Number")[0].attrib)

        base = {"name": "q_n", "toName": "f_text"}
        self.assertEqual(number(), base)
        self.assertEqual(
            number(min=0, max=100, step=5, required=True),
            dict(
                base,
                min="0",
                max="100",
                step="5",
                required="true",
                requiredMessage="Please answer: N",
            ),
        )
        self.assertEqual(
            number(min=-2.5, max=0.125, step=0.5),
            dict(base, min="-2.5", max="0.125", step="0.5"),
        )
        self.assertEqual(
            number(min=0.001, max=1000000000), dict(base, min="0.001", max="1000000000")
        )
        self.assertEqual(
            number(min=1.0, max=2.0, integer=True), dict(base, min="1", max="2")
        )
        self.assertEqual(number(integer=True), base)

    def test_text_prefill_pattern(self):
        data = doc(
            [
                {
                    "name": "fix",
                    "title": "Fix",
                    "type": "text",
                    "prefill_field": "text",
                    "rows": 6,
                    "required": True,
                    "placeholder": "shown if the box is emptied",
                }
            ]
        )
        attrs = find(gen(data), "TextArea")[0].attrib
        self.assertEqual(
            list(attrs.items()),
            [
                ("name", "q_fix"),
                ("toName", "f_text"),
                ("value", "$f_text"),
                ("rows", "6"),
                ("transcription", "true"),
                ("showSubmitButton", "true"),
                ("maxSubmissions", "1"),
                ("editable", "false"),
                ("placeholder", "shown if the box is emptied"),
                ("required", "true"),
                ("requiredMessage", "Please answer: Fix"),
            ],
        )

    def test_text_without_prefill(self):
        plain = find(
            gen(doc([{"name": "t", "title": "T", "type": "text"}])), "TextArea"
        )[0].attrib
        self.assertEqual(
            list(plain.items()),
            [
                ("name", "q_t"),
                ("toName", "f_text"),
                ("rows", "3"),
                ("maxSubmissions", "1"),
                ("editable", "true"),
                ("transcription", "true"),
            ],
        )
        hinted = find(
            gen(
                doc(
                    [
                        {
                            "name": "t",
                            "title": "T",
                            "type": "text",
                            "placeholder": "Say it",
                            "required": True,
                        }
                    ]
                )
            ),
            "TextArea",
        )[0].attrib
        self.assertEqual(hinted["placeholder"], "Say it")
        self.assertEqual(hinted["required"], "true")
        for forbidden in ("maxlength", "maxLength", "max_chars"):
            self.assertNotIn(forbidden, hinted)

    def test_span_labels_attributes(self):
        data = doc(
            [
                {
                    "name": "sp",
                    "title": "Spans",
                    "type": "span_labels",
                    "multiple_labels_per_span": True,
                    "required": True,
                    "labels": [
                        {
                            "code": "a",
                            "label": "A",
                            "colour": "amber",
                            "hotkey": "a",
                            "description": "Alpha",
                        },
                        {"code": "b", "label": "B"},
                    ],
                }
            ]
        )
        labels = find(gen(data), "Labels")[0]
        self.assertEqual(
            dict(labels.attrib),
            {"name": "q_sp", "toName": "f_text", "choice": "multiple"},
        )
        first, second = list(labels)
        self.assertEqual(
            list(first.attrib.items()),
            [
                ("value", "A"),
                ("alias", "a"),
                ("background", "#946000"),
                ("hotkey", "a"),
                ("hint", "Alpha"),
            ],
        )
        self.assertEqual(
            list(second.attrib), ["value", "alias", "background", "hotkey"]
        )
        # every label has a colour: the one from the palette, or one picked by position
        self.assertRegex(second.attrib["background"], r"^#[0-9a-f]{6}$")
        single = doc(
            [
                {
                    "name": "sp",
                    "title": "S",
                    "type": "span_labels",
                    "labels": [{"code": "a", "label": "A"}],
                }
            ]
        )
        self.assertNotIn("choice", find(gen(single), "Labels")[0].attrib)

    def test_unset_label_colours_cycle_through_the_palette_by_position(self):
        from projects.annotation_schema.palette import COLOURS

        labels = [{"code": f"c{i}", "label": f"L{i}"} for i in range(9)]
        data = doc(
            [{"name": "sp", "title": "S", "type": "span_labels", "labels": labels}]
        )
        colours = [l.attrib["background"] for l in find(gen(data), "Label")]
        order = list(COLOURS.values())
        self.assertEqual(colours, [order[i % len(order)] for i in range(9)])

    def test_text_granularity_word(self):
        data = doc(
            [two()],
            fields=[
                {
                    "name": "text",
                    "title": "T",
                    "type": "text",
                    "span_granularity": "word",
                }
            ],
        )
        text = find(gen(data), "Text")[0]
        self.assertEqual(
            list(text.attrib.items()),
            [("name", "f_text"), ("value", "$f_text"), ("granularity", "word")],
        )
        symbol = find(gen(doc([two()])), "Text")[0]
        self.assertNotIn("granularity", symbol.attrib)

    def test_metadata_and_field_descriptions(self):
        data = doc(
            [two()],
            fields=[
                {
                    "name": "text",
                    "title": "Doc",
                    "type": "text",
                    "description": "The text",
                },
                {
                    "name": "url",
                    "title": "Source",
                    "type": "metadata",
                    "description": "Where from",
                },
            ],
        )
        values = [h.attrib["value"] for h in find(gen(data), "Header")]
        self.assertEqual(
            values,
            ["Doc", "The text", "Source - $f_url", "Where from", "Pick one"],
        )

    def test_question_description_and_option_legend_are_headers(self):
        data = doc(
            [
                two(
                    description="Be careful",
                    options=[
                        {"code": "yes", "label": "Yes", "description": "It is so"},
                        {"code": "no", "label": "No"},
                    ],
                )
            ]
        )
        view = checks.parse(gen(data)).findall("View")[1]
        self.assertEqual(
            [(c.tag, c.attrib.get("value"), c.attrib.get("size")) for c in view],
            [
                ("Header", "Pick one", "4"),
                ("Header", "Be careful", "6"),
                ("Choices", None, None),
                ("Header", "Yes - It is so", "6"),
            ],
        )

    def test_every_choice_and_label_has_a_key_the_owner_s_first(self):
        data = doc(
            [
                two(
                    options=[
                        {"code": "yes", "label": "Yes", "hotkey": "y"},
                        {"code": "no", "label": "No"},
                    ]
                ),
                {"name": "r", "title": "R", "type": "rating"},
                {
                    "name": "s",
                    "title": "S",
                    "type": "span_labels",
                    "labels": [
                        {"code": "a", "label": "A", "hotkey": "9"},
                        {"code": "b", "label": "B"},
                    ],
                },
            ]
        )
        xml = gen(data)
        keyed = [
            (n.tag, n.attrib["alias"], n.attrib["hotkey"])
            for n in checks.parse(xml).iter()
            if "hotkey" in n.attrib
        ]
        levels = [("Choice", level, level) for level in "12345"]
        self.assertEqual(
            keyed,
            [("Choice", "yes", "y"), ("Choice", "no", "6")]
            + levels
            + [("Label", "a", "9"), ("Label", "b", "7")],
        )

    def test_instructions_and_titles_of_the_schema_are_not_in_the_xml(self):
        data = doc([two()])
        data["title"] = "SCHEMA-TITLE-MARKER"
        data["instructions"] = "INSTRUCTIONS-MARKER"
        xml = gen(data)
        self.assertNotIn("MARKER", xml)

    def test_unused_hotkeys_colours_and_descriptions_of_choices_do_not_leak_style(self):
        data = doc(
            [
                two(
                    options=[
                        {"code": "yes", "label": "Yes", "colour": "green"},
                        {"code": "no", "label": "No"},
                    ]
                )
            ]
        )
        for node in checks.parse(gen(data)).iter():
            self.assertNotIn("style", node.attrib)
        self.assertNotIn("#", gen(data))


class ServerManagedTests(SimpleTestCase):
    def evolved(self):
        data = doc(
            [
                two("old", retired=True),
                two(
                    "kept",
                    options=[
                        {"code": "yes", "label": "Yes"},
                        {
                            "code": "no",
                            "label": "No",
                            "deprecated": True,
                            "hotkey": "n",
                        },
                        {"code": "maybe", "label": "Maybe"},
                    ],
                ),
            ]
        )
        return parse_schema(data, server_managed=True)

    def test_retired_questions_and_deprecated_options_are_left_out(self):
        xml = generate_label_config(self.evolved())
        self.assertNotIn("q_old", xml)
        self.assertNotIn('alias="no"', xml)
        self.assertNotIn('hotkey="n"', xml)
        self.assertEqual(
            [c.attrib["alias"] for c in find(xml, "Choice")], ["yes", "maybe"]
        )
        checks.check_structure(self, self.evolved(), xml)

    def test_a_deprecated_span_label_is_left_out_and_the_others_keep_their_colour(self):
        from projects.annotation_schema.palette import COLOURS

        labels = [{"code": f"c{i}", "label": f"L{i}"} for i in range(4)]
        labels[1]["deprecated"] = True
        data = doc(
            [{"name": "sp", "title": "S", "type": "span_labels", "labels": labels}]
        )
        schema = parse_schema(data, server_managed=True)
        xml = generate_label_config(schema)
        self.assertEqual(
            [l.attrib["alias"] for l in find(xml, "Label")], ["c0", "c2", "c3"]
        )
        order = list(COLOURS.values())
        self.assertEqual(
            [l.attrib["background"] for l in find(xml, "Label")],
            [order[0], order[2], order[3]],
        )
        checks.check_structure(self, schema, xml)

    def test_a_question_whose_labels_are_all_deprecated_has_no_control(self):
        labels = [{"code": "a", "label": "A", "deprecated": True}]
        data = doc(
            [
                {"name": "sp", "title": "S", "type": "span_labels", "labels": labels},
                two("here"),
            ]
        )
        schema = parse_schema(data, server_managed=True)
        xml = generate_label_config(schema)
        self.assertEqual(find(xml, "Labels"), [])
        checks.check_structure(self, schema, xml)

    def test_a_question_with_no_current_option_has_no_control(self):
        data = doc(
            [
                two(
                    "gone",
                    options=[
                        {"code": "yes", "label": "Yes", "deprecated": True},
                        {"code": "no", "label": "No", "deprecated": True},
                    ],
                ),
                two("here"),
            ]
        )
        schema = parse_schema(data, server_managed=True)
        xml = generate_label_config(schema)
        self.assertEqual([c.attrib["name"] for c in find(xml, "Choices")], ["q_here"])
        checks.check_structure(self, schema, xml)

    def test_a_schema_with_every_question_retired_still_generates(self):
        schema = parse_schema(
            doc([two("a", retired=True), two("b", retired=True)]), server_managed=True
        )
        xml = generate_label_config(schema)
        check_label_config(xml)
        validate_label_config(xml)
        checks.check_structure(self, schema, xml)


class ValidatorInteractionTests(SimpleTestCase):
    def test_the_full_schema_passes_label_studio_and_the_policy(self):
        xml = gen(full_schema())
        check_label_config(xml)
        validate_label_config(xml)

    def test_parse_config_gives_question_and_field_names(self):
        from label_studio_tools.core.label_config import parse_config

        schema = parse_schema(full_schema())
        parsed = parse_config(gen(full_schema()))
        expected_types = {
            "gate": "Choices",
            "many": "Choices",
            "scale": "Choices",
            "stars": "Rating",
            "amount": "Number",
            "free": "TextArea",
            "fixed": "TextArea",
            "spans": "Labels",
        }
        self.assertEqual(set(parsed), {"q_" + name for name in expected_types})
        for question in schema.questions:
            info = parsed["q_" + question.name]
            self.assertEqual(info["type"], expected_types[question.name])
            self.assertEqual(info["to_name"], ["f_" + question.target])
            self.assertEqual([i["type"] for i in info["inputs"]], ["Text"])
            self.assertEqual(info["inputs"][0]["value"], "f_" + question.target)
        self.assertEqual(parsed["q_gate"]["labels"], ["a", "b"])
        self.assertEqual(parsed["q_scale"]["labels"], ["0", "1", "2", "3"])
        self.assertEqual(parsed["q_spans"]["labels"], ["p", "q"])
        self.assertNotIn("conditionals", parsed["q_many"])

    def test_a_label_equal_to_a_sibling_code_is_stopped_before_the_generator(self):
        data = doc(
            [
                two(
                    options=[
                        {"code": "yes", "label": "no"},
                        {"code": "no", "label": "Maybe"},
                    ]
                )
            ]
        )
        with self.assertRaises(Exception):
            gen(data)


class RandomSchemaTests(SimpleTestCase):
    SEED = 20261219

    def run_seeded(self, count, seed=SEED):
        rng = seeded_rng(seed)
        accepted = refused = 0
        for index in range(count):
            data = random_schema_dict(rng)
            try:
                schema = parse_schema(data)
            except Exception as error:
                self.assertEqual(type(error).__name__, "SchemaError", index)
                refused += 1
                continue
            xml = generate_label_config(schema)  # never raises for an accepted schema
            check_label_config(xml)
            validate_label_config(xml)
            root = checks.check_structure(self, schema, xml)
            checks.check_choice_values(self, schema, root)
            checks.check_texts(self, schema, root)
            checks.check_codes(self, schema, root)
            self.assertEqual(xml, generate_label_config(schema), index)
            self.assertEqual(
                generate_label_config(parse_schema(canonical_dict(schema))), xml, index
            )
            accepted += 1
        return accepted, refused

    def test_seeded_random_schemas_are_refused_or_policy_clean(self):
        accepted, refused = self.run_seeded(500)
        self.assertEqual(accepted + refused, 500)
        self.assertGreater(
            accepted, 300, f"only {accepted} accepted; the fuzzer lost its teeth"
        )
        self.assertGreater(refused, 0, "the fuzzer never produced a hostile string")


class SpeedTests(SimpleTestCase):
    def test_largest_schema_generates_fast(self):
        data = largest_schema()
        schema = parse_schema(data)
        self.assertEqual(len(schema.questions), 25)
        self.assertEqual(len(schema.fields), 20)
        start = time.perf_counter()
        xml = generate_label_config(schema)
        elapsed = time.perf_counter() - start
        self.assertLess(
            elapsed, 0.5, f"{elapsed * 1000:.0f} ms (local aim: under 50 ms)"
        )
        check_label_config(xml)
        validate_label_config(xml)
        checks.check_structure(self, schema, xml)


def largest_schema():
    """The spec's maximums: 20 fields, 25 questions, 300 options in all, long texts, as large as 64 KiB allows."""
    fields = [
        {"name": f"f{i}", "title": "T" * 100, "type": "text" if i < 10 else "metadata"}
        for i in range(20)
    ]
    questions = []
    keys = list("abcdefghijklmnopqrstvwxyz0123456789")
    for index in range(25):
        question = {
            "name": f"q{index}",
            "title": "Q" * 100,
            "description": "D" * 200,
            "type": "single_choice",
        }
        question["options"] = [
            {
                "code": f"c{j}",
                "label": f"Label {index} {j}",
                "description": "d" * 20,
                "colour": "green",
            }
            for j in range(12)
        ]
        if index == 0 and keys:
            question["options"][0]["hotkey"] = keys.pop()
        questions.append(question)
    return {
        "format": 1,
        "title": "Largest",
        "instructions": "i" * 100,
        "fields": fields,
        "questions": questions,
    }


class NoDjangoTests(SimpleTestCase):
    def test_the_generator_modules_run_with_django_made_unimportable(self):
        import os
        import subprocess
        import sys

        backend = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
        code = (
            "import sys\n"
            "for m in ('django', 'rest_framework', 'celery'):\n"
            "    sys.modules[m] = None\n"
            "from projects.annotation_schema import presets, palette, task_data\n"
            "from projects.annotation_schema.generator import generate_label_config\n"
            "schema = presets.preset_schema('web_text_keep_drop')\n"
            "xml = generate_label_config(schema)\n"
            "data = task_data.task_data_for(schema, {'text': 'x'}, 'Bengali', 1)\n"
            "print('OK', xml.count('<Choice '), sorted(data))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=backend,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr.decode()[-500:])
        self.assertIn(b"OK 17", result.stdout)
