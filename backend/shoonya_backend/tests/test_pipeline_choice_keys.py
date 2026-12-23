"""Every choice and span label of a generated form has a key of its own, and a rating level its own number.

Label Studio 1.4.0 numbers what has no ``hotkey`` in the order of the form, hidden questions included: on a form with
a conditional question before a rating, the rating "1" got the key 3 and the keys 1 and 2 ticked hidden options.
"""

from lxml import etree

from django.db import models

from projects.annotation_schema.generator import (
    KEY_ORDER,
    generate_label_config,
    lacks_keys,
)
from projects.annotation_schema.spec import parse_schema
from projects.label_config_source import served_label_config
from projects.models import Project, ProjectSchemaVersion

from .test_pipeline_custom_project import CustomProjectCase
from .test_pipeline_generator import doc, two


def rating(name="quality", **extra):
    return dict({"name": name, "title": name, "type": "rating"}, **extra)


def options(*codes, **hotkeys):
    return [
        dict(
            {"code": c, "label": c}, **({"hotkey": hotkeys[c]} if c in hotkeys else {})
        )
        for c in codes
    ]


def keys(xml, name):
    """``{alias: hotkey}`` of the control of that name."""
    block = etree.fromstring(xml).find(".//*[@name='%s']" % name)
    return {node.get("alias"): node.get("hotkey") for node in block}


def all_keys(xml):
    return [
        node.get("hotkey") for node in etree.fromstring(xml).iter("Choice", "Label")
    ]


def gen(questions):
    return generate_label_config(parse_schema(doc(questions)))


#: the form of the release gate of the frontend
GATE = [
    two("keep", options=options("keep", "drop", keep="k", drop="d")),
    {
        "name": "reason",
        "title": "Why drop it?",
        "type": "multi_choice",
        "options": options("dirty", "duplicate"),
        "visible_when": {"question": "keep", "any_of": ["drop"]},
    },
    rating(),
]


class ChoiceKeyTests(CustomProjectCase):
    def test_the_key_order_is_the_one_label_studio_gives_out(self):
        self.assertEqual(KEY_ORDER, "1234567890qwetasdfgzxcvbyiopjklnm")

    def test_a_rating_level_has_its_own_number_and_no_hidden_option_takes_one(self):
        xml = gen(GATE)
        self.assertEqual(keys(xml, "q_quality"), {c: c for c in "12345"})
        self.assertEqual(keys(xml, "q_keep"), {"keep": "k", "drop": "d"})
        self.assertEqual(keys(xml, "q_reason"), {"dirty": "6", "duplicate": "7"})
        self.assertEqual(len(all_keys(xml)), len(set(all_keys(xml))))

    def test_without_a_rating_the_keys_are_those_label_studio_gave(self):
        xml = gen(
            [
                two("pick"),
                {
                    "name": "marks",
                    "title": "Marks",
                    "type": "span_labels",
                    "labels": options("person", "place"),
                },
            ]
        )
        self.assertEqual(all_keys(xml), list("1234"))

    def test_the_owner_s_keys_come_first(self):
        xml = gen([two("pick", options=options("a", "b", a="2")), rating()])
        quality = keys(xml, "q_quality")
        self.assertEqual({k: quality[k] for k in "1345"}, {c: c for c in "1345"})
        self.assertNotEqual(quality["2"], "2")
        self.assertEqual(keys(xml, "q_pick")["a"], "2")
        self.assertEqual(len(all_keys(xml)), len(set(all_keys(xml))))

    def test_two_scales_and_a_scale_from_zero_to_ten_do_not_collide(self):
        xml = gen([rating("first"), rating("second"), rating("third", min=0, max=10)])
        self.assertEqual(keys(xml, "q_first"), {c: c for c in "12345"})
        self.assertEqual(len(all_keys(xml)), 21)
        self.assertEqual(len(all_keys(xml)), len(set(all_keys(xml))))
        self.assertNotIn(None, all_keys(xml))

    def test_a_scale_to_ten_has_its_numbers_and_zero_for_ten(self):
        xml = gen([two("pick"), rating(max=10)])
        expected = dict({c: c for c in "123456789"}, **{"10": "0"})
        self.assertEqual(keys(xml, "q_quality"), expected)

    def test_past_the_last_key_choices_have_none_and_none_is_used_twice(self):
        codes = ["c%d" % n for n in range(40)]
        xml = gen(
            [
                {
                    "name": "m",
                    "title": "M",
                    "type": "multi_choice",
                    "options": options(*codes),
                }
            ]
        )
        given = all_keys(xml)
        self.assertEqual(given[: len(KEY_ORDER)], list(KEY_ORDER))
        self.assertEqual(given[len(KEY_ORDER) :], [None] * (40 - len(KEY_ORDER)))
        # such a form is as complete as it gets: it is not made again each time it is served
        self.assertFalse(lacks_keys(xml))


class SavedProjectKeyTests(CustomProjectCase):
    """A project published before this change stores its form without keys; it is served with them."""

    def old_project(self):
        project = self.made(self.create(self.manager, self.body(schema=doc(GATE))))
        current = project.label_config
        root = etree.fromstring(current)
        for node in root.iter("Choice"):
            if node.get("alias") not in ("keep", "drop"):
                del node.attrib["hotkey"]
        old = etree.tostring(root, encoding="unicode", pretty_print=True)
        # as an earlier server stored it: versions refuse an update through their own manager
        models.QuerySet(ProjectSchemaVersion).filter(project=project).update(
            label_config=old
        )
        Project.objects.filter(pk=project.pk).update(label_config=old)
        project.refresh_from_db()
        return project, current, old

    def test_the_form_is_served_with_keys_and_nothing_stored_changes(self):
        project, current, old = self.old_project()
        self.assertEqual(served_label_config(project), current)
        response = self.client_for(self.manager).get("/projects/%d/" % project.pk)
        self.assertEqual(response.json()["label_config"], current)
        version = ProjectSchemaVersion.latest_for(project)
        self.assertEqual(version.label_config, old)
