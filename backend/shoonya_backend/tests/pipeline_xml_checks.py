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


#: the attributes that carry owner text, in the form (tag, attribute)
TEXT_SLOTS = frozenset(
    [
        ("Header", "value"),
        ("Choice", "value"),
        ("Label", "value"),
        ("Label", "hint"),
        ("TextArea", "placeholder"),
        ("Choices", "requiredMessage"),
        ("Rating", "requiredMessage"),
        ("Number", "requiredMessage"),
        ("TextArea", "requiredMessage"),
    ]
)

REQUIRED = "Please answer: "


def expected_texts(schema):
    """Every owner-text attribute value the form should contain, in document order, written out from the schema
    without calling the generator (this is the oracle of the invariant tests)."""
    result = []
    for field in schema.fields:
        if field.type == "metadata":
            result.append(("Header", "value", field.title + " - $f_" + field.name))
        else:
            result.append(("Header", "value", field.title))
        if field.description:
            result.append(("Header", "value", field.description))
    for q in emitted_questions(schema):
        result.append(("Header", "value", q.title))
        if q.description:
            result.append(("Header", "value", q.description))
        message = [(None, "requiredMessage", REQUIRED + q.title)] if q.required else []
        if q.type in ("single_choice", "multi_choice"):
            result += [("Choices",) + message[0][1:]] if message else []
            current = active(q.options)
            result += [("Choice", "value", o.label) for o in current]
            result += [
                ("Header", "value", o.label + " - " + o.description)
                for o in current
                if o.description
            ]
        elif q.type == "rating":
            if q.widget == "stars":
                result += [("Rating",) + message[0][1:]] if message else []
            else:
                result += [("Choices",) + message[0][1:]] if message else []
                texts = dict(q.scale_labels)
                for level in range(int(q.min), int(q.max) + 1):
                    label = str(level)
                    if level in texts:
                        label += " - " + texts[level]
                    result.append(("Choice", "value", label))
        elif q.type == "number":
            result += [("Number",) + message[0][1:]] if message else []
        elif q.type == "text":
            if q.placeholder:
                result.append(("TextArea", "placeholder", q.placeholder))
            result += [("TextArea",) + message[0][1:]] if message else []
        elif q.type == "span_labels":
            for label in active(q.labels):
                result.append(("Label", "value", label.label))
                if label.description:
                    result.append(("Label", "hint", label.description))
    return result


def check_texts(test, schema, root):
    """The owner text in the XML is exactly the owner text of the schema: the same strings, in the same attributes,
    in the same order, and nowhere else."""
    found = []
    for node in root.iter():
        for key, value in node.attrib.items():
            if (node.tag, key) in TEXT_SLOTS:
                found.append((node.tag, key, value))
    test.assertEqual(found, expected_texts(schema))


def check_codes(test, schema, root):
    """Names, codes, hotkeys, colours and condition values are the schema's, nothing more; every choice and label
    has one key of its own (the owner's where given) as long as there are keys."""
    from projects.annotation_schema.generator import KEY_ORDER
    from projects.annotation_schema.palette import COLOURS

    test.assertLessEqual(
        {n.attrib["background"] for n in root.iter("Label")}, set(COLOURS.values())
    )
    wanted_names = {"f_" + f.name for f in schema.fields if f.type != "metadata"}
    wanted_names |= {"q_" + q.name for q in emitted_questions(schema)}
    test.assertEqual(
        {n.attrib["name"] for n in root.iter() if "name" in n.attrib}, wanted_names
    )
    codes, keys = [], {}
    for q in emitted_questions(schema):
        if q.type in ("single_choice", "multi_choice"):
            codes += [o.code for o in active(q.options)]
            keys.update(
                {
                    ("q_" + q.name, o.code): o.hotkey
                    for o in active(q.options)
                    if o.hotkey
                }
            )
        elif q.type == "rating" and q.widget == "scale":
            codes += [str(n) for n in range(int(q.min), int(q.max) + 1)]
        elif q.type == "span_labels":
            codes += [o.code for o in active(q.labels)]
            keys.update(
                {
                    ("q_" + q.name, o.code): o.hotkey
                    for o in active(q.labels)
                    if o.hotkey
                }
            )
    test.assertEqual(
        [n.attrib["alias"] for n in root.iter() if n.tag in ("Choice", "Label")], codes
    )
    keyed = {
        (block.attrib["name"], node.attrib["alias"]): node.attrib.get("hotkey")
        for block in root.iter()
        if block.tag in ("Choices", "Labels")
        for node in block
    }
    test.assertEqual({at: keyed[at] for at in keys}, keys)
    given = [key for key in keyed.values() if key is not None]
    test.assertEqual(len(given), len(set(given)), "no key twice")
    if len(given) < len(keyed):
        test.assertLessEqual(set(KEY_ORDER), set(given), "a key was left unused")
    conditions = [
        ("q_" + q.visible_when.question, ",".join(q.visible_when.any_of))
        for q in emitted_questions(schema)
        if q.visible_when
    ]
    test.assertEqual(
        [
            (v.attrib["whenTagName"], v.attrib["whenChoiceValue"])
            for v in root.iter("View")
            if "visibleWhen" in v.attrib
        ],
        conditions,
    )
