"""Checks on a generated label config that do not trust the generator (P1-2).

``TAGS``, ``ATTRIBUTES`` and ``CHILDREN`` below are the test's own copy of what the generator may emit (design spec
B.4): the tests compare the generator's constants against these literals, so loosening the generator's whitelist
fails a test. ``check_structure`` walks the parsed tree of any generated config and compares it with what the
schema says should be there, computed here from the parsed ``Schema`` and not by calling the generator.

No address, host name or secret is allowed in this file.
"""

from lxml import etree

TAGS = frozenset(
    [
        "View",
        "Header",
        "Text",
        "Choices",
        "Choice",
        "Rating",
        "Number",
        "TextArea",
        "Labels",
        "Label",
        "Style",
    ]
)

ATTRIBUTES = {
    "View": frozenset(["visibleWhen", "whenTagName", "whenChoiceValue"]),
    "Header": frozenset(["value", "size"]),
    "Text": frozenset(["name", "value", "granularity"]),
    "Choices": frozenset(
        [
            "name",
            "toName",
            "choice",
            "showInline",
            "layout",
            "required",
            "requiredMessage",
        ]
    ),
    "Choice": frozenset(["value", "alias", "hotkey"]),
    "Rating": frozenset(
        ["name", "toName", "maxRating", "icon", "size", "required", "requiredMessage"]
    ),
    "Number": frozenset(
        ["name", "toName", "min", "max", "step", "required", "requiredMessage"]
    ),
    "TextArea": frozenset(
        [
            "name",
            "toName",
            "value",
            "rows",
            "placeholder",
            "transcription",
            "showSubmitButton",
            "maxSubmissions",
            "editable",
            "required",
            "requiredMessage",
        ]
    ),
    "Labels": frozenset(["name", "toName", "choice"]),
    "Label": frozenset(["value", "alias", "background", "hotkey", "hint"]),
    "Style": frozenset(),
}

CHILDREN = {
    "View": frozenset(
        ["Style", "View", "Header", "Text", "Choices", "Rating", "Number", "TextArea"]
        + ["Labels"]
    ),
    "Choices": frozenset(["Choice"]),
    "Labels": frozenset(["Label"]),
}

#: attributes the generator writes as the literal ``true`` (Label Studio reads them as booleans on purpose)
BOOLEAN_ATTRIBUTES = frozenset(
    ["required", "showInline", "transcription", "showSubmitButton", "editable"]
)

STYLE_RULE = ".ant-input { font-size: large; }"


def parse(xml):
    return etree.fromstring(xml.encode("utf-8"))


def active(options):
    return [o for o in options if not o.deprecated]


def emitted_questions(schema):
    """The questions that should have a control: not retired, and for the list types with at least one current
    option."""
    result = []
    for question in schema.questions:
        if question.retired:
            continue
        if question.type in ("single_choice", "multi_choice"):
            if not active(question.options):
                continue
        if question.type == "span_labels" and not active(question.labels):
            continue
        result.append(question)
    return result


def expected_counts(schema):
    counts = {tag: 0 for tag in TAGS}
    counts["View"] = 2  # the root and the block of fields
    counts["Style"] = 1
    for field in schema.fields:
        counts["Header"] += 1 + (1 if field.description else 0)
        if field.type != "metadata":
            counts["Text"] += 1
    for q in emitted_questions(schema):
        counts["View"] += 1
        counts["Header"] += 1 + (1 if q.description else 0)
        if q.type in ("single_choice", "multi_choice"):
            counts["Choices"] += 1
            counts["Choice"] += len(active(q.options))
            counts["Header"] += sum(1 for o in active(q.options) if o.description)
        elif q.type == "rating":
            if q.widget == "stars":
                counts["Rating"] += 1
            else:
                counts["Choices"] += 1
                counts["Choice"] += int(q.max) - int(q.min) + 1
        elif q.type == "number":
            counts["Number"] += 1
        elif q.type == "text":
            counts["TextArea"] += 1
        elif q.type == "span_labels":
            counts["Labels"] += 1
            counts["Label"] += len(active(q.labels))
    return {tag: n for tag, n in counts.items() if n}


def check_structure(test, schema, xml):
    """Everything about the shape of ``xml`` that must hold for every schema the validator accepts."""
    root = parse(xml)
    test.assertEqual(root.tag, "View")
    names = []
    seen = {}
    for node in root.iter():
        test.assertIsInstance(node.tag, str, "no comments or processing instructions")
        test.assertIn(node.tag, TAGS)
        test.assertLessEqual(set(node.attrib), ATTRIBUTES[node.tag], node.tag)
        seen[node.tag] = seen.get(node.tag, 0) + 1
        if node.tag == "Style":
            test.assertEqual(node.text, STYLE_RULE)
        else:
            test.assertIsNone(node.text and node.text.strip() or None, "text node")
        test.assertIsNone(node.tail and node.tail.strip() or None, "tail text")
        for child in node:
            test.assertIn(child.tag, CHILDREN.get(node.tag, frozenset()), node.tag)
        for key, value in node.attrib.items():
            if value in ("true", "false"):
                test.assertIn(key, BOOLEAN_ATTRIBUTES, f"{node.tag} {key}={value}")
                if (
                    key != "editable"
                ):  # a pre-filled box is written editable="false" on purpose
                    test.assertEqual(value, "true", f"{node.tag} {key}")
        if "name" in node.attrib:
            names.append(node.attrib["name"])
    test.assertEqual(len(names), len(set(names)), "names are unique")
    test.assertEqual(seen, expected_counts(schema))
    return root


def check_choice_values(test, schema, root):
    """Each Choices block lists exactly the current options of its question, label and code as written, and no
    label is the code of a different option of the same block (a condition would match it by accident).
    """
    by_name = {c.attrib["name"]: c for c in root.iter("Choices")}
    for q in emitted_questions(schema):
        if q.type not in ("single_choice", "multi_choice"):
            continue
        block = by_name["q_" + q.name]
        pairs = [(c.attrib["value"], c.attrib["alias"]) for c in block]
        test.assertEqual(pairs, [(o.label, o.code) for o in active(q.options)])
        codes = [alias for _, alias in pairs]
        test.assertEqual(len(codes), len(set(codes)))
        for index, (label, code) in enumerate(pairs):
            others = set(codes) - {code}
            test.assertNotIn(label, others)
            test.assertNotIn(code, ("true", "false"))
