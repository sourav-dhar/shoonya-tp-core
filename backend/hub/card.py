"""The dataset card (``README.md``) of a Hugging Face export (card P5-2; design spec D.3, D.7, D.8; owner decision D4).

``render_card(manifest, form, rows, license=..., community_texts=..., split=..., data_path=...)`` takes what
``export_bundle.build`` wrote, parsed: ``export_manifest.json``, ``schema.json`` and the lines of ``rows.jsonl``. It
reads and writes nothing else.

``license``
    The licence of what was added here (labels and written answers) and, for community texts, of the texts too. Which
    licence is allowed for which sources is the caller's to decide; the card only refuses what it could not state
    truthfully (an open licence over a non-commercial source or over community texts). None when the export may only
    stay private: the card then grants nothing and says so.
``community_texts``
    True when the text of the rows that have no source dataset was written by community contributors. The licence must
    then be ``cc-by-nc-4.0``. The card
    carries the terms of a gated repository; turning the gate on is the caller's job, the metadata alone does not.
``split`` and ``data_path``
    Where the data files are in the repository.

Every string that an owner or a source wrote is hostile. The front matter holds allow-listed keys only, and the one
owner string in it, the title, is a quoted scalar of one line. In the body every such string is one line without
invisible or direction characters, with Markdown punctuation escaped, ``<``, ``>``, ``&``, ``$`` and the backslash
written as character references, and web and e-mail addresses broken so that no renderer links them.

The card never says who or what was left out of an export: it does not read those parts of the manifest.

Pure Python 3.7 and PyYAML, no Django.
"""

import collections
import re
import unicodedata

import yaml

#: the platform's language names (``utils.constants.LANG_CHOICES``) to ISO 639-3 codes, checked against the registration
#: authority's table. A name that is not here fails the card: Halam, Kuki and Orang have no single code that is
#: certainly theirs (each covers speech with different codes), and a wrong code is worse than no card. A variety without
#: a code of its own is tagged with its language's (Glottolog lists Jamatia and Noatia as dialects of Kok Borok, ``trp``;
#: the dialects of Bengali are ``ben``) and named in the body. ``Reang`` is ISO 639-3 "Riang (India)", ``ria``; ``Uchai``
#: is filed by Glottolog under Usui, ``usi``. Mymensingh and Dhakaiya are no longer offered but stay here, so that what
#: was stored with them still exports.
LANGUAGE_CODES = {
    "English": "eng",
    "Assamese": "asm",
    "Bengali": "ben",
    "Bodo": "brx",
    "Dogri": "doi",
    "Gujarati": "guj",
    "Hindi": "hin",
    "Kannada": "kan",
    "Kashmiri": "kas",
    "Kokborok": "trp",
    "Chakma": "ccp",
    "Mog": "rmz",
    "Mizo": "lus",
    "Garo": "grt",
    "Bishnupriya": "bpy",
    "Darlong": "dln",
    "Reang": "ria",
    "Uchai": "usi",
    "Jamatia": "trp",
    "Noatia": "trp",
    "Khas Bangla": "ben",
    "Sylheti": "syl",
    "Noakhali": "oak",
    "Chittagonian": "ctg",
    "Cumilla": "ben",
    "Mymensingh": "ben",
    "Dhakaiya": "ben",
    "Konkani": "kok",
    "Maithili": "mai",
    "Malayalam": "mal",
    "Manipuri": "mni",
    "Marathi": "mar",
    "Nepali": "nep",
    "Odia": "ory",
    "Punjabi": "pan",
    "Sanskrit": "san",
    "Santali": "sat",
    "Sindhi": "snd",
    "Sinhala": "sin",
    "Tamil": "tam",
    "Telugu": "tel",
    "Urdu": "urd",
}
_DIALECTS_OF_BENGALI = ("Khas Bangla", "Cumilla", "Mymensingh", "Dhakaiya")
_DIALECTS_OF_KOKBOROK = ("Jamatia", "Noatia")

#: the licences an export may be given: id to (name, address of its text)
LICENSES = {
    "cc0-1.0": ("CC0 1.0", "https://creativecommons.org/publicdomain/zero/1.0/"),
    "cc-by-4.0": ("CC BY 4.0", "https://creativecommons.org/licenses/by/4.0/"),
    "cc-by-sa-4.0": ("CC BY-SA 4.0", "https://creativecommons.org/licenses/by-sa/4.0/"),
    "cc-by-nc-4.0": ("CC BY-NC 4.0", "https://creativecommons.org/licenses/by-nc/4.0/"),
    "cc-by-nc-sa-4.0": ("CC BY-NC-SA 4.0", "https://creativecommons.org/licenses/by-nc-sa/4.0/"),
    "odc-by": ("ODC-BY 1.0", "https://opendatacommons.org/licenses/by/1-0/"),
}
#: licence ids of sources that the Hub's metadata knows; any other id is "other" there
_HUB_LICENSES = frozenset(LICENSES) | frozenset(
    "apache-2.0 mit cc-by-2.0 cc-by-3.0 cc-by-sa-3.0 cc-by-nd-4.0 cc-by-nc-2.0 cc-by-nc-3.0 cc-by-nc-nd-4.0 "
    "cc-by-nc-sa-3.0 odbl pddl cdla-permissive-2.0 cdla-sharing-1.0".split()
)
_NON_COMMERCIAL = re.compile(r"(?:^|-)nc(?:-|$)|non-?commercial")
#: what community texts go out under; the terms of the gate name it
_COMMUNITY_LICENSE = "cc-by-nc-4.0"
#: sources whose own card says that more than their licence applies: repository to (name of the terms, address)
_FURTHER_TERMS = {
    "HuggingFaceFW/fineweb-2": ("CommonCrawl's Terms of Use", "https://commoncrawl.org/terms-of-use"),
}

_GATED_PROMPT = (
    "This data holds text written by members of language communities. It is shared under CC BY-NC 4.0, for "
    "non-commercial use only. By asking for access you agree to those terms and not to try to identify the people who "
    "wrote or labelled the data."
)
_GATED_FIELDS = {
    "I will use this data for non-commercial purposes only": "checkbox",
    "I will not try to identify the people who wrote or labelled the data": "checkbox",
}

_REPO_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}/[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_PLAIN_CODE = re.compile(r"[A-Za-z0-9_./-]{1,200}")
_SPLIT = re.compile(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*")
_DATA_PATH = re.compile(r"[A-Za-z0-9_*-][A-Za-z0-9_.*-]*(?:/[A-Za-z0-9_*-][A-Za-z0-9_.*-]*)*")
#: where a renderer would see an address and link it: "://", "www." and "@"
_ADDRESS = re.compile(r"(?i)(?<=:)(?=//)|(?<=www)(?=\.)|(?=@)")
_REFERENCES = {"&": "&amp;", "<": "&lt;", ">": "&gt;", "\\": "&#92;", "$": "&#36;"}
_PUNCTUATION = frozenset("`*_{}[]()#+-.!|~=")

_TYPES = {
    "single_choice": "One choice",
    "multi_choice": "Any number of choices",
    "rating": "Rating",
    "number": "Number",
    "text": "Written text",
    "span_labels": "Labelled stretches of text",
}
_STAGES = {"annotated": "annotation", "reviewed": "review", "super_checked": "super check"}
_PEOPLE = ("annotated_by", "reviewed_by", "super_checked_by")


class CardError(ValueError):
    """No card can be written. The message is for the person who asked."""


# ---- strings from outside ----


def _one_line(value):
    """``value`` as one line, without control, direction or invisible characters. The joiners stay: Bengali needs
    them."""
    kept = []
    for character in str(value):
        category = unicodedata.category(character)
        if category in ("Cc", "Zl", "Zp", "Zs"):
            kept.append(" ")
        elif character in "\u200c\u200d" or category not in ("Cf", "Cs"):
            kept.append(character)
    return " ".join("".join(kept).split())


def escape_markdown(value):
    """A string from outside as inert Markdown, in a line, a table cell, a heading or a quotation."""
    text = _ADDRESS.sub("\u2060", _one_line(value))
    return "".join(_REFERENCES.get(c) or ("\\" + c if c in _PUNCTUATION else c) for c in text)


def _code(value):
    """A code or name in a code span, when it cannot break out of one."""
    if isinstance(value, str) and _PLAIN_CODE.fullmatch(value):
        return "`%s`" % value
    return escape_markdown(value)


# ---- what the rows hold ----


class _Rows:
    def __init__(self, rows, form, community_texts):
        self.count = 0
        self.languages = collections.Counter()
        self.stages = collections.Counter()
        #: question name to the number of rows that answer it
        self.answered = collections.Counter()
        #: (question name, code or level) to the number of rows or marks
        self.chosen = collections.Counter()
        #: (repository, config, split, revision, licence) to rows
        self.sources = collections.Counter()
        #: rows without a source dataset
        self.own = 0
        self.unknown_license = 0
        #: licence ids of the sources
        self.licenses = set()
        self.codes = False
        self.shown = False
        questions = [(q["name"], q["type"]) for q in form["questions"]]
        for row in rows:
            self.count += 1
            language = row.get("language")
            if language not in LANGUAGE_CODES:
                raise CardError(
                    "There is no language code for %r: the card cannot name the language of every row." % language
                )
            self.languages[language] += 1
            self.stages[str(row.get("stage"))] += 1
            self.codes = self.codes or any(key in row for key in _PEOPLE)
            self.shown = self.shown or "shown_fields" in row
            self._source(row.get("source") or {}, community_texts)
            for name, kind in questions:
                self._answer(name, kind, row["answers"].get(name))

    def _source(self, source, community_texts):
        repo = source.get("repo_id")
        # the import joins the list of licences on a source's card with commas
        parts = [part.strip() for part in str(source.get("license") or "").lower().split(",")]
        ids = sorted({part for part in parts if part not in ("", "unknown", "other")})
        self.licenses.update(ids)
        # "other" next to a known licence is still terms that nobody here has read
        if any(part in ("unknown", "other") for part in parts) or (not ids and (repo or not community_texts)):
            self.unknown_license += 1
        if not repo:
            self.own += 1
            return
        key = (repo, source.get("config"), source.get("split"), source.get("revision"), ", ".join(ids))
        self.sources[tuple("" if part is None else str(part) for part in key)] += 1

    def _answer(self, name, kind, answer):
        if answer is None:
            return
        self.answered[name] += 1
        if kind in ("single_choice", "rating"):
            self.chosen[name, str(answer)] += 1
        elif kind == "multi_choice":
            self.chosen.update((name, str(code)) for code in answer)
        elif kind == "span_labels":
            self.chosen.update((name, str(label)) for mark in answer for label in mark["labels"])


# ---- the front matter ----


def size_category(number):
    """The Hub's name for a number of records."""
    for limit, name in (
        (10**3, "n<1K"),
        (10**4, "1K<n<10K"),
        (10**5, "10K<n<100K"),
        (10**6, "100K<n<1M"),
        (10**7, "1M<n<10M"),
    ):
        if number < limit:
            return name
    return "10M<n<100M"


def _task_categories(questions):
    kinds = {q["type"] for q in questions}
    found = []
    if kinds & {"single_choice", "multi_choice", "rating"}:
        found.append("text-classification")
    if "span_labels" in kinds:
        found.append("token-classification")
    if "text" in kinds:
        found.append("text-generation")
    return found or ["other"]


class _Quoted(str):
    """A string that is written in double quotes, so that no reader takes it for a number or a date."""


class _Dumper(yaml.SafeDumper):
    pass


_Dumper.add_representer(
    _Quoted, lambda dumper, value: dumper.represent_scalar("tag:yaml.org,2002:str", str(value), style='"')
)


def _front_matter(title, form, found, license_id, community_texts, split, data_path):
    if license_id is None:
        # no licence of ours, and none of a source's either, which the Hub would show as the repository's
        front = {"license": "other", "license_name": "see-the-dataset-card"}
    else:
        licenses = [license_id]
        others = found.licenses - {license_id}
        licenses += sorted(others & _HUB_LICENSES)
        other = bool(found.unknown_license or others - _HUB_LICENSES)
        if other:
            licenses.append("other")
        front = {"license": licenses if len(licenses) > 1 else license_id}
        if other:
            front["license_name"] = "see-the-dataset-card"
    front["language"] = sorted({LANGUAGE_CODES[name] for name in found.languages})
    front["pretty_name"] = _Quoted(title)
    front["task_categories"] = _task_categories(form["questions"])
    front["size_categories"] = [size_category(found.count)]
    repos = sorted({key[0] for key in found.sources if _REPO_ID.fullmatch(key[0])})
    front["source_datasets"] = repos or ["original"]
    front["tags"] = ["shoonya"]
    front["configs"] = [{"config_name": "default", "data_files": [{"split": split, "path": data_path}]}]
    if community_texts:
        front["extra_gated_prompt"] = _GATED_PROMPT
        front["extra_gated_fields"] = dict(_GATED_FIELDS)
    return yaml.dump(
        front, Dumper=_Dumper, sort_keys=False, allow_unicode=True, default_flow_style=False, width=4096
    )


# ---- the body ----


def _table(head, rows):
    lines = ["| %s |" % " | ".join(head), "|%s" % ("---|" * len(head))]
    lines += ["| %s |" % " | ".join(cells) for cells in rows]
    return "\n".join(lines)


def _records(number):
    return "%s record%s" % (format(number, ","), "" if number == 1 else "s")


def _languages(found):
    table = _table(
        ("Language", "Code", "Records"),
        [
            (name, "`%s`" % LANGUAGE_CODES[name], format(found.languages[name], ","))
            for name in LANGUAGE_CODES
            if name in found.languages
        ],
    )
    text = ["## Languages", table, "The `language` column of each row holds the name in the first column."]
    if set(found.languages) & set(_DIALECTS_OF_BENGALI):
        text.append(
            "Dialects of Bengali that have no ISO 639-3 code of their own are tagged `ben`; the `language` column "
            "tells them apart."
        )
    if set(found.languages) & set(_DIALECTS_OF_KOKBOROK):
        text.append(
            "Varieties of Kokborok that have no ISO 639-3 code of their own are tagged `trp`; the `language` column "
            "tells them apart."
        )
    return text


def _columns(form, found):
    names = ["record_id", "language", "schema_version", "stage", "fields", "answers"]
    if found.shown:
        names.append("shown_fields")
    names.append("source")
    if found.codes:
        names += _PEOPLE
    fields = _table(
        ("Field", "Title", "Description"),
        [
            (_code(f["name"]), escape_markdown(f.get("title", "")), escape_markdown(f.get("description", "")))
            for f in form["fields"]
        ],
    )
    return [
        "## What a row holds",
        "Columns: %s." % ", ".join("`%s`" % name for name in names),
        "`fields` holds the values of the record at the time of the export. They may differ from what the labeller saw, "
        "if the record was changed after the task was made.",
        fields,
        "`answers` holds one entry per question below, empty when the question was not answered.",
    ]


def _options(question, found):
    """The table of a question's choices, labels or ratings, with their counts; ``None`` when it has none."""
    name, kind = question["name"], question["type"]
    if kind == "rating":
        meanings = {str(level): text for level, text in (question.get("scale_labels") or {}).items()}
        return _table(
            ("Rating", "Meaning", "Records"),
            [
                (str(level), escape_markdown(meanings.get(str(level), "")), format(found.chosen[name, str(level)], ","))
                for level in range(int(question["min"]), int(question["max"]) + 1)
            ],
        )
    options = question.get("options") or question.get("labels")
    if not options:
        return None
    return _table(
        ("Code", "Label", "Marks" if kind == "span_labels" else "Records"),
        [
            (_code(o["code"]), escape_markdown(o["label"]), format(found.chosen[name, str(o["code"])], ","))
            for o in options
        ],
    )


def _question(question, found):
    name = question["name"]
    text = ["### %s (%s)" % (escape_markdown(question["title"]), _code(name))]
    if question.get("description"):
        text.append(escape_markdown(question["description"]))
    about = "%s. Answered in %s of %s." % (
        _TYPES.get(question["type"], "Question"),
        format(found.answered[name], ","),
        _records(found.count),
    )
    condition = question.get("visible_when")
    if condition:
        about += " Asked only when %s is %s." % (
            _code(condition["question"]),
            " or ".join(_code(code) for code in condition["any_of"]),
        )
    if question.get("prefill_field"):
        about += " It starts as a copy of the field %s; there is an answer only when that was changed." % _code(
            question["prefill_field"]
        )
    if question.get("retired"):
        about += " It is no longer asked."
    text.append(about)
    table = _options(question, found)
    if table:
        text.append(table)
    meanings = [
        "- %s: %s" % (_code(o["code"]), escape_markdown(o["description"]))
        for o in question.get("options") or question.get("labels") or ()
        if o.get("description")
    ]
    if meanings:
        text.append("\n".join(meanings))
    return text


def _guidelines(form):
    lines = [escape_markdown(line) for line in str(form.get("instructions") or "").splitlines()]
    quoted = "\n>\n".join("> " + line for line in lines if line)
    return ["## Guidelines given to annotators", quoted] if quoted else []


def _process(found):
    stages = ", ".join(
        "%s from %s" % (format(number, ","), _STAGES.get(stage) or escape_markdown(stage))
        for stage, number in sorted(found.stages.items())
    )
    return [
        "## How the data was made",
        "People labelled the records in Shoonya with the questions above. Each row holds one final answer to each "
        "question, taken from the last stage the record passed: %s." % stages,
        "Agreement between annotators is not reported for this export.",
    ]


def _repo(repo):
    if _REPO_ID.fullmatch(repo):
        return "[%s](https://huggingface.co/datasets/%s)" % (escape_markdown(repo), repo)
    return escape_markdown(repo)


def _sources(found, community_texts):
    text = ["## Sources"]
    rows = []
    for (repo, config, split, revision, license_id), number in sorted(found.sources.items()):
        # a row of an imported file has neither a subset nor a split
        where = [escape_markdown(part) for part in (config, split) if part]
        if _COMMIT.fullmatch(revision) and _REPO_ID.fullmatch(repo):
            where.append("commit [%s](https://huggingface.co/datasets/%s/tree/%s)" % (revision[:12], repo, revision))
        elif revision:
            where.append("commit " + escape_markdown(revision))
        license_text = escape_markdown(license_id) if license_id else "not known"
        rows.append((_repo(repo), ", ".join(where), "%s, %s" % (license_text, _records(number))))
    if rows:
        text.append(_table(("Source dataset", "Subset, split, commit", "Licence, records"), rows))
    if found.own:
        if community_texts:
            text.append("Text written by community contributors: %s." % _records(found.own))
        else:
            text.append(
                "Uploaded to the project, with no source dataset recorded: %s." % _records(found.own)
            )
    return text


def _personal_data(found, contact_removal, credited):
    added = "The export adds no name, e-mail address or account id of the people who labelled the records."
    if credited:
        added = "Apart from the names under Credits, t" + added[1:]
    text = ["## Personal data", added]
    if found.codes:
        text.append(
            "The columns `annotated_by`, `reviewed_by` and `super_checked_by` hold codes in place of people. The codes "
            "are drawn anew for each version, so they do not match across versions."
        )
    if not contact_removal.get("on"):
        text.append("No contact removal was applied: e-mail addresses and phone numbers in the text are as written.")
    else:
        emails, phones = int(contact_removal["emails"]), int(contact_removal["phones"])
        text.append(
            "Before the export a filter looked for e-mail addresses and phone numbers and put &lt;EMAIL&gt; and "
            "&lt;PHONE&gt; in their place: %s e-mail address%s and %s phone number%s were replaced."
            % (format(emails, ","), "" if emails == 1 else "es", format(phones, ","), "" if phones == 1 else "s")
        )
        text.append("It is a filter, not a guarantee. It does not find:")
        text.append("\n".join("- " + escape_markdown(limit) for limit in contact_removal["cannot_catch"]))
    text.append(
        "%s texts, the written answers and the words of the form are as they were written. A name, a postal address "
        "or a social media handle in them is still there." % ("Apart from that, the" if contact_removal.get("on") else "The")
    )
    return text


def _licence(found, license_id, community_texts):
    if license_id is not None:
        name, address = LICENSES[license_id]
        named = "[%s](%s)" % (name, address)
    text = ["## Licence and attribution"]
    if license_id is None:
        text.append(
            "**No licence is granted** on this data: the labels, the written answers and the texts. This repository "
            "must stay private."
        )
    elif community_texts:
        text.append(
            "**Text written by community contributors, and the labels and written answers** added in Shoonya: %s. "
            "Use them for non-commercial purposes only, and give credit." % named
        )
        if found.sources:
            text.append(
                "**Text from a source dataset** is not relicensed: it keeps the terms of its source, listed under "
                "Sources."
            )
    else:
        text.append("**Labels and written answers** added in Shoonya: %s." % named)
        text.append(
            "**Source text** is not relicensed. What stands in `fields` and `shown_fields`, and the words that marks "
            "and corrected texts copy from it, keeps the terms of its source; the licence above does not cover it."
        )
    repos = sorted({key[0] for key in found.sources})
    if repos:
        text.append("A source's own dataset card can set further terms of use: read it before you use that text.")
    for repo in repos:
        if repo in _FURTHER_TERMS:
            terms, where = _FURTHER_TERMS[repo]
            text.append(
                "The card of %s says that the use of its data is also subject to [%s](%s)."
                % (_repo(repo), terms, where)
            )
    if any(_NON_COMMERCIAL.search(source) for source in found.licenses):
        text.append(
            "Some source text is under a non-commercial licence: use it, and this dataset, for non-commercial "
            "purposes only."
        )
    for repo in sorted({key[0] for key in found.sources if "odc-by" in key[4].split(", ")}):
        text.append(
            "The text from %s is published there under the [Open Data Commons Attribution licence (ODC-BY 1.0)](%s). "
            "If you share it, or a database made from it, keep the attribution: say that it comes from %s."
            % (_repo(repo), LICENSES["odc-by"][1], _repo(repo))
        )
    if found.unknown_license:
        whose = _records(found.unknown_license)
        text.append(
            "**The licence of %s text is not known.** This repository must stay private until it is."
            % (whose + ("'s" if found.unknown_license == 1 else "'"))
        )
    return text


def _body(title, manifest, form, found, license_id, community_texts):
    text = [
        "# " + escape_markdown(title),
        "%s with labels and answers added by people in Shoonya, an annotation tool. Exported on %s, with version %d "
        "of the form."
        % (
            _records(found.count),
            escape_markdown(str(manifest["created_at"])[:10]),
            int(manifest["schema_version"]),
        ),
        "## Access",
        "This repository is created private, and its owner decides who else may open it.",
    ]
    if community_texts:
        text.append(
            "Text written by community contributors is to be shared by request only (a gated repository, each request "
            "approved by a person), not openly."
        )
    text += _languages(found)
    text += _columns(form, found)
    text.append("## Questions and answer counts")
    for question in form["questions"]:
        text += _question(question, found)
    text += _guidelines(form)
    text += _process(found)
    text += _sources(found, community_texts)
    text += _personal_data(found, manifest["contact_removal"], bool(manifest.get("credits")))
    consent = manifest["consent"]
    text += [
        "## Consent",
        "The person who made this export, the owner of the organisation or an administrator of the platform, "
        "confirmed on %s that the people whose answers are in it agreed to its release (statement version %s)."
        % (escape_markdown(consent["confirmed_on"]), escape_markdown(consent["statement_version"])),
    ]
    if manifest.get("credits"):
        text += [
            "## Credits",
            "People who agreed to be named. The list is in alphabetical order and does not say who wrote which answer.",
            "\n".join("- " + escape_markdown(name) for name in manifest["credits"]),
        ]
    text += _licence(found, license_id, community_texts)
    limitations = [
        "- The labels and answers are the judgements of people and can be wrong. No agreement figure comes with them.",
        "- The language of a row is that of its record. A written answer can be in another dialect or script.",
    ]
    if manifest["contact_removal"].get("on"):
        limitations.append("- Contact removal is a filter and misses things: see Personal data.")
    else:
        limitations.append("- No contact removal was applied: see Personal data.")
    text += [
        "## Known limitations",
        "\n".join(limitations),
        "## Asking for something to be removed",
        "To ask for that, open a discussion on this repository, without putting personal details in it, or ask the "
        "organisation that made the data. Later versions can leave it out. Earlier versions stay in the history of the repository until "
        "its owner removes them there, and copies already downloaded cannot be called back.",
        "## Citation",
        "Give the title above, the address of this repository and the commit you used, and credit the source datasets.",
    ]
    return "\n\n".join(text) + "\n"


# ---- the card ----


def render_card(manifest, form, rows, *, license, community_texts=False, split="train", data_path=None):
    """The text of ``README.md``. ``rows`` is read once. Raises ``CardError``."""
    if license is not None and license not in LICENSES:
        raise CardError("The card knows no such licence for an export: %r." % license)
    non_commercial = bool(_NON_COMMERCIAL.search(license or ""))
    if community_texts and license != _COMMUNITY_LICENSE:
        raise CardError("Texts written by the community go out under CC BY-NC 4.0, which is non-commercial.")
    if data_path is None:
        data_path = "data/%s-*.parquet" % split
    if not _SPLIT.fullmatch(split) or not _DATA_PATH.fullmatch(data_path):
        raise CardError("The split or the path of the data files is not one a repository can hold.")
    if manifest["consent"].get("confirmed") is not True:
        raise CardError("The export does not say that consent was confirmed.")
    found = _Rows(rows, form, community_texts)
    if found.count != manifest["rows"]:
        raise CardError("The rows given are not the rows of this export.")
    if license is not None and not non_commercial and any(_NON_COMMERCIAL.search(s) for s in found.licenses):
        raise CardError("A source is under a non-commercial licence, so the export must be non-commercial too.")
    title = _one_line(form.get("title") or "")[:150].strip() or "Shoonya export"
    front = _front_matter(title, form, found, license, community_texts, split, data_path)
    return "---\n%s---\n\n%s" % (front, _body(title, manifest, form, found, license, community_texts))
