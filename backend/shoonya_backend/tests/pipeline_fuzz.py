"""Seeded random schema documents for the generator's invariant tests (P1-2).

``random_schema_dict(rng)`` returns a schema document of random structure whose strings come from three places:
the ``ALLOWED`` payloads (they must pass), the ``HOSTILE`` payloads (the validator must refuse them, so the
document never reaches the generator) and random text built from Bengali, Chakma, Latin, emoji, quotes, ampersands,
braces, percent signs and newlines. A document may be refused for another reason (a duplicate, a clash of label and
code): the tests count how many were accepted and require most of them to be.

No address, host name or secret is allowed in this file.
"""

import random
import unicodedata

from .pipeline_payloads import ALLOWED, HOSTILE


def _assigned(characters):
    """Only code points the server's Unicode data (Python 3.7, Unicode 11) knows: the validator refuses others."""
    return [
        c for c in characters if unicodedata.category(c) not in ("Cn", "Co", "Cs", "Cc")
    ]


_SPECIAL = list("&\"'{}%|`[]()=+-@*#!?;:,./\\^~_") + ["{{idx}}", "%s", "{0.x}", "&amp;"]
_BENGALI = _assigned(chr(c) for c in range(0x0985, 0x09CE))
_CHAKMA = _assigned(chr(c) for c in range(0x11103, 0x11135))
_LATIN = list("abcdefghijklmnopqrstuvwxyz ABCDEFGH 0123456789")
_EMOJI = ["\U0001f600", "\U0001f44d\U0001f3fd", "\u2764\ufe0f"]
_JOINERS = ["\u200d", "\u200c"]
#: words the label-config policy looks for; each is fine alone, but a generator that joins two owner strings (or an
#: owner string and its own punctuation) can make them meet: ``data`` + ``: `` + ``text/html``
HOSTILE_WORDS = [
    "javascript",
    "JavaScript",
    "vbscript",
    "data",
    "text/html",
    "url",
    "import",
    "expression",
    "Data",
    "DATA",
]
_POOLS = [
    _LATIN,
    _LATIN,
    _BENGALI,
    _CHAKMA,
    _SPECIAL,
    _EMOJI,
    HOSTILE_WORDS,
    HOSTILE_WORDS,
]

HOTKEYS = list("abcdefghijklmnopqrstvwxyz0123456789")
COLOURS = ["green", "red", "amber", "blue", "purple", "teal", "grey"]
WORDS = [
    "alpha",
    "beta",
    "gamma",
    "delta",
    "epsilon",
    "zeta",
    "eta",
    "theta",
    "iota",
    "kappa",
    "lambda_",
    "mu",
    "nu",
    "xi",
    "omicron",
    "pi",
    "rho",
    "sigma",
    "tau",
    "yes",
    "no",
    "other",
    "unsure",
    "text",
    "q_x",
    "f_x",
    "true_",
    "false_",
]


def random_text(rng, max_len, multiline=False, hostile_rate=0.003):
    roll = rng.random()
    if roll < hostile_rate:
        return rng.choice(sorted(HOSTILE.values()))
    if roll < 0.12:
        value = rng.choice(HOSTILE_WORDS)
    elif roll < 0.25:
        value = rng.choice(sorted(ALLOWED.values()))
    else:
        pieces = []
        for _ in range(rng.randint(1, 12)):
            pool = rng.choice(_POOLS)
            pieces.append("".join(rng.choice(pool) for _ in range(rng.randint(1, 6))))
            if rng.random() < 0.1:
                pieces.append(rng.choice(_JOINERS))
        value = " ".join(pieces)
        if multiline and rng.random() < 0.3:
            value = value.replace(" ", "\n", 1)
    value = value[:max_len].strip()
    return value or "x"


def _unique(rng, used, words=WORDS):
    for _ in range(50):
        candidate = rng.choice(words)
        if rng.random() < 0.5:
            candidate += str(rng.randint(0, 99))
        if candidate not in used:
            used.add(candidate)
            return candidate
    candidate = f"n{len(used)}"
    used.add(candidate)
    return candidate


def _options(rng, count, hotkeys, label_max=100, desc_rate=0.4):
    codes = set()
    labels = set()
    options = []
    for index in range(count):
        code = _unique(rng, codes)
        label = random_text(rng, label_max)
        if label.casefold() in labels or label in codes:
            label = f"{label} {index}"
        labels.add(label.casefold())
        option = {"code": code, "label": label}
        if rng.random() < desc_rate:
            option["description"] = random_text(rng, 300, multiline=True)
        if rng.random() < 0.3 and hotkeys:
            option["hotkey"] = hotkeys.pop()
        if rng.random() < 0.5:
            option["colour"] = rng.choice(COLOURS)
        options.append(option)
    return options


def random_schema_dict(rng):
    hotkeys = list(HOTKEYS)
    rng.shuffle(hotkeys)
    field_names = set()
    fields = []
    for index in range(rng.randint(1, 5)):
        name = _unique(rng, field_names)
        ftype = "text" if index == 0 else rng.choice(["text", "long_text", "metadata"])
        field = {
            "name": name,
            "title": random_text(rng, 120),
            "type": ftype,
            "source": rng.choice([name, "col_" + name]),
        }
        if ftype != "metadata" and rng.random() < 0.3:
            field["span_granularity"] = rng.choice(["symbol", "word"])
        if rng.random() < 0.3:
            field["max_display_chars"] = rng.randint(1, 100000)
        if rng.random() < 0.3:
            field["description"] = random_text(rng, 500, multiline=True)
        fields.append(field)
    text_fields = [f["name"] for f in fields if f["type"] != "metadata"]
    questions = []
    names = set()
    gates = []  # (question name, codes) of unconditional choice questions
    for _ in range(rng.randint(1, 8)):
        qtype = rng.choice(
            ["single_choice", "multi_choice", "rating", "number", "text", "span_labels"]
        )
        question = {
            "name": _unique(rng, names),
            "title": random_text(rng, 200),
            "type": qtype,
        }
        if rng.random() < 0.3:
            question["description"] = random_text(rng, 500, multiline=True)
        if rng.random() < 0.5:
            question["required"] = rng.random() < 0.7
        if rng.random() < 0.3:
            question["target"] = rng.choice(text_fields)
        if gates and qtype != "span_labels" and rng.random() < 0.4:
            source, codes = rng.choice(gates)
            question["visible_when"] = {
                "question": source,
                "any_of": rng.sample(codes, rng.randint(1, min(3, len(codes)))),
            }
        if qtype in ("single_choice", "multi_choice"):
            options = _options(rng, rng.randint(2, 12), hotkeys)
            question["options"] = options
            if qtype == "single_choice":
                question["layout"] = rng.choice(["radio", "inline", "dropdown"])
            elif rng.random() < 0.5:
                question["min_selected"] = rng.randint(0, 1)
                question["max_selected"] = rng.randint(1, len(options))
            if "visible_when" not in question:
                gates.append((question["name"], [o["code"] for o in options]))
        elif qtype == "rating":
            low = rng.choice([0, 1])
            high = rng.randint(max(2, low + 1), 10)
            widget = "stars" if low == 1 and rng.random() < 0.4 else "scale"
            question.update({"min": low, "max": high, "widget": widget})
            if widget == "scale" and rng.random() < 0.7:
                question["scale_labels"] = {
                    str(level): random_text(rng, 100)
                    for level in rng.sample(
                        range(low, high + 1), rng.randint(1, high - low + 1)
                    )
                }
        elif qtype == "number":
            integer = rng.random() < 0.4
            low = rng.choice([None, 0, -5, 1])
            high = rng.choice([None, 10, 100, 1000000000])
            if low is not None and high is not None and low > high:
                low, high = high, low
            question.update({"integer": integer})
            if low is not None:
                question["min"] = low
            if high is not None:
                question["max"] = high
            if rng.random() < 0.5:
                question["step"] = 1 if integer else rng.choice([0.5, 0.25, 1, 0.001])
        elif qtype == "text":
            question["rows"] = rng.randint(1, 20)
            question["max_chars"] = rng.randint(1, 20000)
            if rng.random() < 0.4:
                question["prefill_field"] = rng.choice(text_fields)
            if rng.random() < 0.4:
                question["placeholder"] = random_text(rng, 100)
        else:
            question["labels"] = _options(
                rng, rng.randint(1, 10), hotkeys, desc_rate=0.5
            )
            question["multiple_labels_per_span"] = rng.random() < 0.5
            question["max_spans"] = rng.randint(1, 500)
            question["target"] = rng.choice(text_fields)
        questions.append(question)
    return {
        "format": 1,
        "title": random_text(rng, 120),
        "instructions": random_text(rng, 4000, multiline=True),
        "fields": fields,
        "questions": questions,
    }


def seeded_rng(seed):
    return random.Random(seed)
