"""The files of a Hugging Face export of a custom project (cards P5-1a and P5-1b; design spec D.1, D.5, D.7, D.8;
owner decisions D3, D4 and D5).

``build(project, folder, requested_by, consent_confirmed=True)`` writes into ``folder``, which must exist:

``rows.jsonl``
    One line per finished task with a final answer::

        {"record_id", "language", "schema_version", "stage", "fields": {name: value},
         "answers": {question: answer}, "shown_fields": {name: text}?,
         "source": {"kind", "repo_id"?, "revision"?, "config"?, "split"?, "row_index"?, "license"},
         "annotated_by"?, "reviewed_by"?, "super_checked_by"?}

    ``record_id`` is the source's own id for a row imported from Hugging Face, when the row already shows that id in
    one of its fields, else ``r_<32 hex digits>`` (an HMAC of the internal id). ``answers`` are as
    ``normalise.normalise_result`` gives them; span offsets are code points of ``shown_fields[target]`` when the row
    has it, else of ``fields[target]``. ``license`` is that of the source, or null when none is known. The last three
    keys exist only with ``annotator_codes=True``: ``annotator_01``, ... drawn anew for every export, or null.

``schema.json``
    The publishable part of the form. A follow-up question asked only after an answer that is not published is
    not published either. Marks and corrections made on a text that was changed since are left out.

``export_manifest.json``
    Counts of what is in it, the sha256 and size of the two other files, sources and licences, what contact removal
    did and cannot do, the licence and how far the export may be published (``hub.licenses``), that the owner
    confirmed consent and the names to credit. Written last: a folder without it is not an export. It is uploaded with
    the data, so it says nothing about what was left out (records, fields, people): that is only in the returned
    report.

What this module keeps out: it adds no name (but the credits the owner gives) and no e-mail address or internal id of
a user, task or project; it leaves out questions that are not publishable, columns the form does not show, withdrawn
records, records of private or gated sources (or of a source that cannot be shown to be public), and anything of a
task that a person on the exclusion list worked on.

What it cannot keep out: the record's texts, the written answers and the owner's words in the form go out as they are
written, apart from the e-mail addresses and phone numbers that ``contacts`` finds. A name, an address or a handle in
them stays. Read the rows, and ``report["form_text"]``, before publishing.

``private_copy``, a text file the caller opens **outside** ``folder``, gets one JSON line per exported row saying who
wrote what, with names and unchanged answers. It is for the organisation's owner and never goes to the Hub. When
``build`` raises, the folder is emptied again, but the caller throws away what the private copy got.

Only the organisation's owner (or a superuser) may build: the confirmation of consent is theirs.
"""

import hashlib
import hmac
import json
import os
import random
import secrets
import stat
import unicodedata

from django.utils import timezone

from dataset.models import DocumentRecord
from projects import custom_export
from projects.annotation_schema.normalise import normalise_result
from projects.annotation_schema.results import text_as_shown
from projects.annotation_schema.spec import canonical_dict
from projects.annotation_schema.task_data import TRUNCATION_MARKER, display_value
from projects.label_config_source import is_custom_project_type
from projects.models import ProjectSchemaVersion
from tasks.models import (
    ANNOTATOR_ANNOTATION,
    REVIEWER_ANNOTATION,
    SUPER_CHECKER_ANNOTATION,
    Annotation,
    Task,
)
from users.models import User

from . import contacts, findings, licenses
from .models import ContributionExclusion, HubImportJob

ROWS_FILE = "rows.jsonl"
SCHEMA_FILE = "schema.json"
MANIFEST_FILE = "export_manifest.json"

CONSENT_VERSION = 1
CONSENT_STATEMENT = (
    "The people whose answers are in this export agreed to it, and everyone who said no is on the exclusion list."
)

_SOURCE_KEYS = ("kind", "repo_id", "revision", "config", "split", "file", "row_index", "license")
_SOURCE_OF_A_ROW = ("repo_id", "revision", "config", "split", "license")
_PEOPLE = ("annotated_by", "reviewed_by", "super_checked_by")
_ROLES = {
    ANNOTATOR_ANNOTATION: "annotator",
    REVIEWER_ANNOTATION: "reviewer",
    SUPER_CHECKER_ANNOTATION: "super_checker",
}
ONLY_CUSTOM = "Only a project with custom questions can be exported."
MAX_CREDITS = 500
MAX_CREDIT_CHARS = 200
_RANDOM = random.SystemRandom()


class ExportRefused(ValueError):
    """Nothing was written. The message is for the person who asked."""


def build(
    project,
    folder,
    requested_by,
    consent_confirmed=False,
    private_copy=None,
    annotator_codes=False,
    remove_contacts=True,
    leave_out_fields=(),
    credit_names=(),
    id_secret=None,
    leave_out_guidance=False,
    license_id=None,
    community_texts=False,
    consented_at=None,
):
    """Write the bundle of ``project`` into ``folder`` and return a report.

    ``leave_out_fields``: names of fields of the form that do not go out, with the span and correction questions
    that quote them, and every other field that reads the same column.
    ``credit_names``: the names of people who agreed to be credited, as they want them written.
    ``id_secret`` (bytes): the same secret gives the same ``record_id`` again; drawn anew when left out.
    ``leave_out_guidance``: the form's instructions, descriptions and placeholders do not go out.
    ``license_id``: the licence of the labels and written answers; the default for these rows when None. One that the
    rows do not allow is refused. ``community_texts``: the owner says that the community wrote the texts that are not
    from Hugging Face. ``consented_at``: when the consent was confirmed; now when left out.
    The report's ``form_text`` lists every word of the owner's form that does, as published. Its ``record_ids`` are
    internal ids, for the server to compare versions with: they go into no file. ``row_digests`` are kept for the same.
    """
    version = _checked_project(project, requested_by)
    if consent_confirmed is not True:
        raise ExportRefused("Confirm the consent of the contributors for this export first.")
    schema = version.parsed()
    fields, questions, hidden, follow_ups = _published(schema, leave_out_fields)
    excluded = _excluded(project)
    credits = _credits(credit_names, excluded)
    if private_copy is not None:
        _outside(private_copy, folder)

    run = _Run(project, version, fields, questions, hidden, excluded, remove_contacts, id_secret)
    codes = _Codes()
    if annotator_codes:
        codes.draw(run.people())

    written = []
    with _Folder(folder) as out:
        try:
            with out.create(ROWS_FILE, written) as rows_file:
                custom_export.write_jsonl(run.rows(codes, annotator_codes, private_copy), rows_file)
            if not run.count:
                raise ExportRefused(_nothing(run))
            licensing = _licensing(run, license_id, community_texts)
            with out.create(SCHEMA_FILE, written) as schema_file:
                form = _public_form(version, fields, questions, run.clean, leave_out_guidance)
                schema_file.write(_pretty(form))
            warnings = _warnings(run, credits, follow_ups, annotator_codes)
            manifest = _manifest(
                run,
                {ROWS_FILE: rows_file, SCHEMA_FILE: schema_file},
                credits,
                annotator_codes,
                leave_out_guidance,
                licensing,
                consented_at,
            )
            with out.create(MANIFEST_FILE, written) as manifest_file:
                manifest_file.write(_pretty(manifest))
        except BaseException:
            out.remove(written)
            raise
    return {
        "rows": run.count,
        "left_out": run.left_out(),
        "contacts": dict(run.contacts),
        "marks_dropped": run.marks_dropped,
        "corrections_dropped": run.corrections_dropped,
        "warnings": warnings,
        "form_text": _form_text(form),
        "left_out_fields": run.hidden,
        "licensing": licensing,
        "manifest": manifest,
        "record_ids": sorted(run.record_ids),
        "row_digests": sorted(run.row_digests),
    }


def check_request(project, user, leave_out_fields=(), credit_names=()):
    """What can be refused before anything is read: raises ExportRefused."""
    version = _checked_project(project, user)
    _published(version.parsed(), leave_out_fields)
    _credits(credit_names, _excluded(project))


def preview(project, community_texts=False):
    """What the export of ``project`` will probably be, without building it, for the dialog: the fields, how many
    tasks have a final answer, their sources and the licences to choose from. It reads the answers as a build does,
    but counts the rows that the exclusion list or a restricted source will still take out, so its choices are never
    wider than those of the build."""
    version = ProjectSchemaVersion.latest_for(project)
    if version is None:
        raise ExportRefused(ONLY_CUSTOM)
    schema = version.parsed()
    _, questions, _, _ = _published(schema, ())
    texts = [question.name for question in questions if question.type == "text"]
    web, sources = set(), {}
    total = own_rows = written_rows = 0
    for row in custom_export.iter_rows(project, internal=False, version=version):
        total += 1
        written_rows += any(row["answers"][name] for name in texts)
        source = row["source"]
        if source.get("kind") != "hf":
            own_rows += 1
            continue
        web.add(source.get("license") or None)
        key = (str(source.get("repo_id") or ""), str(source.get("license") or ""))
        sources[key] = sources.get(key, 0) + 1
    return {
        "fields": [{"name": field.name, "title": field.title} for field in schema.fields],
        "finished_tasks": total,
        "excluded_people": len(_excluded(project)),
        "own_texts": own_rows,
        "sources": [
            {"repo_id": repo_id, "license": license_id or None, "records": number}
            for (repo_id, license_id), number in sorted(sources.items())
        ],
        "licensing": licenses.terms(web, own_rows, community_texts, written_rows),
    }


def _source_restricted(organization_id, source, checked):
    """Whether a record may come from a private or gated source. A record from Hugging Face goes out only when the
    import and a check of the repository at that commit both say it is public, and nothing since says otherwise.
    ``checked`` keeps the answers: ``(job, repository)`` to restricted."""
    if not isinstance(source, dict) or source.get("kind") != "hf":
        return False
    job_id, repo_id = source.get("job_id"), source.get("repo_id")
    key = (str(job_id), str(repo_id))
    if key not in checked:
        jobs = HubImportJob.objects.filter(organization_id=organization_id, repo_id=str(repo_id))
        job = None
        if type(job_id) is int:
            job = jobs.filter(pk=job_id, kind=HubImportJob.IMPORT).first()
        # False: a finding was written onto the import (hub.findings)
        restricted = True
        if job is not None and not job.gated and job.source_public is not False:
            found = list(
                jobs.filter(
                    kind=HubImportJob.INSPECT, state=HubImportJob.DONE, revision_sha=job.revision_sha
                ).values_list("gated", "inspect_json")
            )
            # checks are pruned after a week: the import keeps what its own check had found
            restricted = (
                not (found or job.source_public)
                or any(gated or (inspect or {}).get("private") is not False for gated, inspect in found)
                # anything later, at whatever commit
                or findings.since(organization_id, str(repo_id), job.created_at).exists()
            )
        checked[key] = restricted
    return checked[key]


def any_restricted(organization_id, record_ids):
    """Whether any of these records may now come from a private or gated source."""
    checked = {}
    for start in range(0, len(record_ids), custom_export.BATCH):
        batch = record_ids[start : start + custom_export.BATCH]
        sources = DocumentRecord.objects.filter(pk__in=batch).values_list("source_json", flat=True)
        if any(_source_restricted(organization_id, source, checked) for source in sources):
            return True
    return False


def _excluded(project):
    """The people whose work never leaves in an export of the project's organisation."""
    return set(
        ContributionExclusion.objects.filter(organization_id=project.organization_id_id).values_list(
            "user_id", flat=True
        )
    )


def _licensing(run, license_id, community_texts):
    found = licenses.terms(run.web_licenses, run.own_rows, community_texts, run.written_rows)
    if license_id is None:
        license_id = found["default"]
    else:
        ok, reasons = licenses.check(found, license_id)
        if not ok:
            raise ExportRefused(" ".join(reasons))
    return dict(found, license=license_id, card=licenses.card_arguments(found, license_id))


def _row_digest(public):
    """A row as it goes out, in short. The codes of the annotators are left out: they are drawn anew for every build,
    so they would make every row differ."""
    row = {key: value for key, value in public.items() if key not in _PEOPLE}
    return hashlib.sha256(json.dumps(row, sort_keys=True).encode("ascii")).hexdigest()[:32]


# ---- what may be asked ----


def _checked_project(project, user):
    if not (
        user.is_superuser
        or (
            user.role == User.ORGANIZATION_OWNER
            and user.organization_id is not None
            and user.organization_id == project.organization_id_id
        )
    ):
        raise ExportRefused("Only the owner of the organisation can build an export.")
    version = None
    if is_custom_project_type(project.project_type):
        version = ProjectSchemaVersion.latest_for(project)
    if version is None:
        raise ExportRefused(ONLY_CUSTOM)
    return version


def _published(schema, leave_out_fields):
    """What goes out: ``(fields, questions, names of the fields left out, names of the follow-ups withheld)``."""
    asked = set(leave_out_fields)
    if asked - {field.name for field in schema.fields}:
        raise ExportRefused("The form has no field of a name that was asked to be left out.")
    # by column: the same value must not go out under another name
    columns = {field.source for field in schema.fields if field.name in asked}
    fields = [field for field in schema.fields if field.source not in columns]
    left_out = {field.name for field in schema.fields if field.source in columns}
    questions, follow_ups, names = [], [], set()
    for question in schema.questions:
        if not question.publishable:
            continue
        # a mark and a correction of a pre-filled box quote their field
        if question.type == "span_labels" and question.target in left_out:
            continue
        if question.prefill_field in left_out:
            continue
        # asked only after an answer that stays here: that there is an answer would tell it
        if question.visible_when and question.visible_when.question not in names:
            follow_ups.append(question.name)
            continue
        names.add(question.name)
        questions.append(question)
    return fields, questions, sorted(left_out), follow_ups


def _name_words(name):
    """The words of a name, however it was typed: composed or not, with joiners or without, with any punctuation,
    in any order."""
    text = unicodedata.normalize("NFC", name)
    text = "".join(
        " " if unicodedata.category(c)[0] in "PS" else c for c in text if unicodedata.category(c) != "Cf"
    )
    return frozenset(text.casefold().split())


def _credits(names, excluded):
    """The names to credit, sorted, so that their order says nothing about who did what."""
    if isinstance(names, str) or len(names) > MAX_CREDITS:
        raise ExportRefused("Give the names to credit as a list of at most %d." % MAX_CREDITS)
    # a full name anywhere in a credit; a first name or username only when it is the whole credit
    full_names, short_names = [], set()
    for user in User.objects.filter(pk__in=excluded):
        full = _name_words("%s %s" % (user.first_name, user.last_name))
        if len(full) > 1:
            full_names.append(full)
        else:
            short_names.add(full)
        short_names.update(_name_words(n) for n in (user.first_name, user.username))
    short_names.discard(frozenset())
    kept = set()
    for name in names:
        name = " ".join(name.split()) if isinstance(name, str) else ""
        if not name or len(name) > MAX_CREDIT_CHARS:
            raise ExportRefused("Every credit must be a name of at most %d characters." % MAX_CREDIT_CHARS)
        if "@" in name or contacts.replacements(name):
            raise ExportRefused("A credit must be a name, not an e-mail address or a phone number.")
        words = _name_words(name)
        if words in short_names or any(full <= words for full in full_names):
            raise ExportRefused(
                "A name to credit belongs to a person on the exclusion list. If an earlier published version "
                "credits them, a new one without the name shows that they said no: look at it first."
            )
        kept.add(name)
    return sorted(kept, key=lambda n: (n.casefold(), n))


def _outside(private_copy, folder):
    path = getattr(private_copy, "name", None)
    if isinstance(path, str):
        inside = os.path.realpath(folder) + os.sep
        if os.path.realpath(path).startswith(inside):
            raise ExportRefused("The private copy cannot be written into the folder of the export.")


# ---- the rows ----


class _Codes(dict):
    """User id to ``annotator_NN``."""

    def draw(self, people):
        people = list(people)
        _RANDOM.shuffle(people)
        for user_id in people:
            self.of(user_id)

    def of(self, user_id):
        if user_id is None:
            return None
        if user_id not in self:
            # somebody whose task was finished while the export ran gets the next number
            self[user_id] = "annotator_%02d" % (len(self) + 1)
        return self[user_id]


class _Names(dict):
    """User id to the name of the private copy: never an address or an account id, and one name per person."""

    def __init__(self):
        super().__init__()
        self.taken = {}
        self.nameless = 0

    def learn(self, user_ids):
        new = [pk for pk in set(user_ids) - set(self) if pk is not None]
        users = User.objects.filter(pk__in=new).order_by("pk")
        for user in users.values("pk", "first_name", "last_name", "username"):
            full = ("%s %s" % (user["first_name"], user["last_name"])).strip()
            name = next(
                (
                    n
                    for n in (full, user["username"].strip())
                    if n and "@" not in n and not contacts.replacements(n)
                ),
                None,
            )
            if name is None:
                self.nameless += 1
                name = "person without a name %d" % self.nameless
            times = self.taken[name] = self.taken.get(name, 0) + 1
            self[user["pk"]] = name if times == 1 else "%s (%d)" % (name, times)


class _Run:
    """One pass over the finished tasks of a project, and what it counted."""

    def __init__(self, project, version, fields, questions, hidden, excluded, remove_contacts, id_secret):
        self.project = project
        self.version = version
        self.schema = version.parsed()
        self.fields = fields
        self.questions = questions
        #: names of the fields left out
        self.hidden = hidden
        self.excluded = excluded
        self.remove_contacts = remove_contacts
        self.id_secret = id_secret or secrets.token_bytes(32)
        self.report = {}
        self.count = 0
        self.excluded_tasks = 0
        self.restricted_rows = 0
        #: (job, repository) to whether its rows may not be published
        self.sources_checked = {}
        self.marks_dropped = 0
        self.corrections_dropped = 0
        self.contacts = {contacts.EMAIL: 0, contacts.PHONE: 0}
        self.ids = set()
        self.contributors = set()
        self.sources = {}
        self.licenses = {}
        #: what decides the licence: those of the rows from Hugging Face, the other rows, rows with written answers
        self.web_licenses = set()
        self.own_rows = 0
        self.written_rows = 0
        #: internal ids of the records that go out
        self.record_ids = set()
        self.row_digests = set()

    def left_out(self):
        return {
            "without_final_answer": self.report.get("without_final_answer", 0),
            "withdrawn": self.report.get("withdrawn", 0),
            "without_record": self.report.get("without_record", 0),
            "excluded": self.excluded_tasks,
            "restricted_source": self.restricted_rows,
        }

    # ---- reading ----

    def _finished(self):
        """``(row, task, annotations)`` of every finished task that may go out. The counts start again."""
        self.excluded_tasks = 0
        self.restricted_rows = 0
        rows = custom_export.iter_rows(
            self.project, internal=True, report=self.report, version=self.version
        )
        batch = []
        for row in rows:
            batch.append(row)
            if len(batch) == custom_export.BATCH:
                yield from self._allowed(batch)
                batch = []
        yield from self._allowed(batch)

    def _allowed(self, batch):
        by_task = {}
        for annotation in (
            Annotation.objects.filter(task_id__in=[row["task_id"] for row in batch])
            .order_by("annotation_type", "pk")
            .values(
                "id", "task_id", "completed_by_id", "annotation_type", "annotation_status", "result"
            )
        ):
            by_task.setdefault(annotation["task_id"], []).append(annotation)
        tasks = {
            task["id"]: task
            for task in Task.objects.filter(pk__in=[row["task_id"] for row in batch]).values(
                "id", "data", "correct_annotation_id"
            )
        }
        origins = dict(
            DocumentRecord.objects.filter(pk__in=[row["record_id"] for row in batch]).values_list(
                "pk", "source_json"
            )
        )
        for row in batch:
            annotations = by_task.get(row["task_id"], [])
            worked = {a["completed_by_id"] for a in annotations}
            worked.update(row[key] for key in _PEOPLE)
            if worked & self.excluded:
                self.excluded_tasks += 1
                continue
            if self._restricted(origins.get(row["record_id"])):
                self.restricted_rows += 1
                continue
            yield row, tasks[row["task_id"]], annotations

    def _restricted(self, source):
        return _source_restricted(self.project.organization_id_id, source, self.sources_checked)

    def people(self):
        """The users who made the final answers that go out."""
        found = set()
        for row, _, _ in self._finished():
            found.update(row[key] for key in _PEOPLE)
        found.discard(None)
        return sorted(found)

    # ---- writing ----

    def clean(self, value, count=True):
        """A value as it may be published."""
        if not self.remove_contacts:
            return value
        if isinstance(value, str):
            text = value
        elif type(value) is int or (type(value) is float and value.is_integer()):
            text = str(int(value))
        else:
            return value
        replaced = contacts.replacements(text)
        if not replaced:
            return value
        if count:
            self._count(replaced)
        return contacts.apply(text, replaced)

    def _count(self, replaced):
        for kind, number in contacts.counts(replaced).items():
            self.contacts[kind] += number

    def rows(self, codes, annotator_codes, private_copy):
        """The public rows; the line of the private copy is written as each one is made."""
        names = _Names()
        for row, task, annotations in self._finished():
            public = self._public_row(row, task["data"] if isinstance(task["data"], dict) else {})
            if annotator_codes:
                for key in _PEOPLE:
                    public[key] = codes.of(row[key])
            self.contributors.update(row[key] for key in _PEOPLE if row[key] is not None)
            if private_copy is not None:
                private_copy.write(self._private_line(row, task, annotations, public["record_id"], names, codes))
            self.count += 1
            self.record_ids.add(row["record_id"])
            self.row_digests.add(_row_digest(public))
            yield public

    def _record_id(self, row):
        source = row["source"]
        external = row["external_id"]
        # an id is published only when the row shows it anyway: it may come from a column the form does not show
        shown = {display_value(row["fields"][field.name], 10 ** 9) for field in self.fields}
        if (
            source.get("kind") == "hf"
            and external
            and external in shown
            and external not in self.ids
            and not external.startswith("r_")
            and not contacts.replacements(external)
        ):
            self.ids.add(external)
            return external
        # an internal id would tell the size of the tables, and an uploader's id can be anything, a name included
        made = self._code(b"record:%d" % row["record_id"])
        if made in self.ids:
            # a second task of the same record
            made = self._code(b"task:%d" % row["task_id"])
        self.ids.add(made)
        return made

    def _code(self, message):
        return "r_" + hmac.new(self.id_secret, message, hashlib.sha256).hexdigest()[:32]

    def _source(self, row):
        source = {key: row["source"][key] for key in _SOURCE_KEYS if key in row["source"]}
        source["license"] = source.get("license") or None
        license_id = source["license"] or "unknown"
        self.licenses[license_id] = self.licenses.get(license_id, 0) + 1
        if source.get("kind") == "hf":
            self.web_licenses.add(source["license"])
        else:
            self.own_rows += 1
        if source.get("repo_id"):
            key = tuple(source.get(name) for name in _SOURCE_OF_A_ROW)
            self.sources[key] = self.sources.get(key, 0) + 1
        return source

    def _check_corrections(self, row, texts, answers):
        """A corrected text starts as a copy of what the annotator saw. It is dropped when that is no longer what the
        record shows (something was taken out of it since), and when the display limit cut a contact in two: half a
        number cannot be found in the answer."""
        for question in self.questions:
            if question.prefill_field is None or answers[question.name] is None:
                continue
            shown = texts.get("f_" + question.prefill_field) or ""
            whole = display_value(row["fields"][question.prefill_field], 10 ** 9)
            if shown == whole:
                continue
            body = shown[: -len(TRUNCATION_MARKER)]
            current = shown.endswith(TRUNCATION_MARKER) and whole.startswith(body)
            if current and not (
                self.remove_contacts
                and any(start < len(body) < end for start, end, _ in contacts.replacements(whole))
            ):
                continue
            answers[question.name] = None
            self.corrections_dropped += 1

    def _public_row(self, row, texts):
        answers = {q.name: row["answers"][q.name] for q in self.questions}
        fields = {f.name: row["fields"][f.name] for f in self.fields}
        shown = self._marked_fields(row, answers)
        self._check_corrections(row, texts, answers)
        # a written or corrected text is its writer's; a pre-filled box left as it was holds no answer (normalise)
        if any(question.type == "text" and answers[question.name] for question in self.questions):
            self.written_rows += 1
        for question in self.questions:
            if question.type == "text" and answers[question.name] is not None:
                answers[question.name] = self.clean(answers[question.name])
        public = {
            "record_id": self._record_id(row),
            "language": row["language"],
            "schema_version": row["schema_version"],
            "stage": row["stage"],
            "fields": {name: self.clean(value) for name, value in fields.items()},
            "answers": answers,
        }
        if shown:
            public["shown_fields"] = shown
        public["source"] = self._source(row)
        return public

    def _marked_fields(self, row, answers):
        """Clean the marks of ``answers`` along with the texts they are on; returns the ``shown_fields`` of the row.

        A mark counts code points of the text the annotator saw, so it moves when a contact before it is replaced.
        When that text is no longer what the record would show (it was edited after the task was made), the marks and
        the old text stay here: what was taken out of a record must not come back through them."""
        shown_fields = {}
        for field in self.fields:
            asked = [
                q.name
                for q in self.questions
                if q.type == "span_labels" and q.target == field.name and answers[q.name]
            ]
            if not asked:
                continue
            value = row["fields"][field.name]
            # the whole value as Label Studio would show it
            whole = text_as_shown(display_value(value, 10 ** 9))
            text = (row.get("shown_fields") or {}).get(field.name)
            # without a shown text, the marks are on the value as it is now
            own = text is None
            current = True
            if own:
                text = value
            elif text.endswith(TRUNCATION_MARKER):
                current = whole.startswith(text[: -len(TRUNCATION_MARKER)])
            else:
                current = whole == text
            if not current:
                for name in asked:
                    self.marks_dropped += len(answers[name])
                    answers[name] = None
                continue
            replaced = []
            if self.remove_contacts:
                replaced = contacts.replacements(text)
                if not own:
                    # a contact cut in two by the display limit is found in the whole value
                    common = len(os.path.commonprefix([text, whole]))
                    cut = [
                        (start, common, kind)
                        for start, end, kind in contacts.replacements(whole)
                        if start < common < end
                    ]
                    replaced = contacts.joined(replaced + cut)
            cleaned = contacts.apply(text, replaced)
            for name in asked:
                marks = []
                for mark in answers[name]:
                    start, end = contacts.moved(mark["start"], mark["end"], replaced)
                    marks.append(
                        {"start": start, "end": end, "text": cleaned[start:end], "labels": mark["labels"]}
                    )
                answers[name] = marks
            if not own:
                self._count(replaced)
                shown_fields[field.name] = cleaned
        return shown_fields

    def _private_line(self, row, task, annotations, record_id, names, codes):
        names.learn([a["completed_by_id"] for a in annotations] + [row[key] for key in _PEOPLE])
        texts = task["data"] if isinstance(task["data"], dict) else {}
        line = {
            "record_id": record_id,
            "task_id": row["task_id"],
            "dataset_record_id": row["record_id"],
            "external_id": row["external_id"],
        }
        for key in _PEOPLE:
            line[key] = names.get(row[key])
        line["final_answers"] = row["answers"]
        line["versions"] = [
            {
                "role": _ROLES[a["annotation_type"]],
                "name": names[a["completed_by_id"]],
                "code": codes.get(a["completed_by_id"]),
                "status": a["annotation_status"],
                "final": a["id"] == task["correct_annotation_id"],
                "answers": normalise_result(self.schema, a["result"], texts),
            }
            for a in annotations
        ]
        return json.dumps(line, ensure_ascii=False, separators=(",", ":")) + "\n"


# ---- the other two files ----


def _without_guidance(form):
    """The form with its titles and labels only."""
    form["instructions"] = ""
    for entry in form["fields"] + form["questions"]:
        entry["description"] = ""
    for question in form["questions"]:
        question.pop("placeholder", None)
        for option in question.get("options", []) + question.get("labels", []):
            option.pop("description", None)


def _form_text(form):
    """Every word of the owner's that the published form holds, with where it stands: for the owner to read."""
    found = []

    def add(where, text):
        if text:
            found.append({"where": where, "text": text})

    add("title", form["title"])
    add("instructions", form["instructions"])
    for field in form["fields"]:
        for key in ("title", "description"):
            add("fields.%s.%s" % (field["name"], key), field.get(key))
    for question in form["questions"]:
        at = "questions." + question["name"]
        for key in ("title", "description", "placeholder"):
            add(at + "." + key, question.get(key))
        for group in ("options", "labels"):
            for option in question.get(group, ()):
                for key in ("label", "description"):
                    add("%s.%s.%s.%s" % (at, group, option["code"], key), option.get(key))
        for level, text in (question.get("scale_labels") or {}).items():
            add("%s.scale_labels.%s" % (at, level), text)
    return found


def _public_form(version, fields, questions, clean, leave_out_guidance):
    """The fields and questions that go out, as the card and a reader of the rows need them."""

    def cleaned(value):
        if isinstance(value, dict):
            return {key: cleaned(item) for key, item in value.items()}
        if isinstance(value, list):
            return [cleaned(item) for item in value]
        return clean(value) if isinstance(value, str) else value

    form = canonical_dict(version.parsed())
    field_names = {field.name for field in fields}
    question_names = {question.name for question in questions}
    if leave_out_guidance:
        _without_guidance(form)
    # a field that stays here is not named either
    for question in form["questions"]:
        if question.get("suggestion_field") not in field_names:
            question.pop("suggestion_field", None)
            question.pop("suggestion_score_field", None)
        elif question.get("suggestion_score_field") not in field_names:
            question.pop("suggestion_score_field", None)
    return cleaned(
        {
            "format": form["format"],
            "schema_version": version.version,
            "title": form["title"],
            "instructions": form["instructions"],
            "fields": [
                {
                    key: field[key]
                    for key in ("name", "title", "type", "primary", "description")
                    if key in field
                }
                for field in form["fields"]
                if field["name"] in field_names
            ],
            "questions": [q for q in form["questions"] if q["name"] in question_names],
        }
    )


def _manifest(run, files, credits, annotator_codes, leave_out_guidance, licensing, consented_at):
    today = timezone.now()
    return {
        "format": 1,
        "created_at": today.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "schema_version": run.version.version,
        "rows": run.count,
        "files": {
            name: {"sha256": out.sha256.hexdigest(), "bytes": out.size} for name, out in files.items()
        },
        # nothing here says what was left out, not even how many records or which fields: the file goes out with the
        # data, and a reader could tell from it that somebody said no. The owner reads that in the report
        "options": {"annotator_codes": annotator_codes, "guidance_left_out": bool(leave_out_guidance)},
        "marks_dropped": run.marks_dropped,
        "corrections_dropped": run.corrections_dropped,
        "contact_removal": {
            "on": run.remove_contacts,
            "emails": run.contacts[contacts.EMAIL],
            "phones": run.contacts[contacts.PHONE],
            "cannot_catch": list(contacts.CANNOT_CATCH),
        },
        "sources": [
            dict(zip(_SOURCE_OF_A_ROW, key), rows=rows)
            for key, rows in sorted(run.sources.items(), key=lambda item: str(item[0]))
        ],
        "licenses": dict(sorted(run.licenses.items())),
        "licensing": licensing,
        # not the words the owner confirmed, which speak of the exclusion list: their version names them
        "consent": {
            "confirmed": True,
            "statement_version": CONSENT_VERSION,
            "confirmed_on": (consented_at or today).strftime("%Y-%m-%d"),
        },
        "credits": credits,
    }


def _warnings(run, credits, follow_ups, annotator_codes):
    warnings = []
    if credits and annotator_codes:
        warnings.append(
            "Codes and credits together: with few contributors a reader can match a credited name to a code."
        )
    if run.excluded_tasks:
        warnings.append(
            "The exclusion list left out %d tasks. If an earlier published version holds them, comparing the two "
            "shows which rows went, and the Hub keeps earlier versions in its history: compare before publishing."
            % run.excluded_tasks
        )
    if run.restricted_rows:
        warnings.append(
            "%d rows were left out: their source is private or gated, or cannot be shown to be public."
            % run.restricted_rows
        )
    if credits and len(run.contributors) < 2:
        warnings.append(
            "All answers are by one person: a reader can tell that a credited name wrote them."
        )
    if run.marks_dropped:
        warnings.append("%d marks were left out: their text changed after the task was made." % run.marks_dropped)
    if run.corrections_dropped:
        warnings.append(
            "%d corrected texts were left out: their text changed after the task was made, or the display limit "
            "cut a contact in them." % run.corrections_dropped
        )
    if follow_ups:
        warnings.append(
            "Left out, being asked only after an answer that is not published: %s." % ", ".join(follow_ups)
        )
    return warnings


def _nothing(run):
    message = "No finished task with a final answer to export. " + custom_export.describe(run.report)
    if run.excluded_tasks:
        message += " %d left out by the exclusion list." % run.excluded_tasks
    if run.restricted_rows:
        message += " %d left out as of a private or gated source." % run.restricted_rows
    return message.strip()


def _pretty(value):
    return json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"


# ---- the folder ----


class _File:
    """A new UTF-8 file that knows the sha256 and size of what was written into it."""

    def __init__(self, handle):
        self.handle = handle
        self.sha256 = hashlib.sha256()
        self.size = 0

    def write(self, text):
        data = text.encode("utf-8")
        self.handle.write(data)
        self.sha256.update(data)
        self.size += len(data)

    def __enter__(self):
        return self

    def __exit__(self, *error):
        self.handle.close()


class _Folder:
    """The folder of the export. It may be on a volume that hub-io can write to, so no link is followed and no file
    that is there already is touched."""

    def __init__(self, path):
        self.path = path

    def __enter__(self):
        try:
            self.fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            raise ExportRefused("The folder for the export is not there.") from None
        # empty, so that nothing but the export is in what is uploaded later
        if os.listdir(self.fd):
            os.close(self.fd)
            raise ExportRefused("The folder already holds files.")
        return self

    def __exit__(self, *error):
        os.close(self.fd)

    def create(self, name, written):
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        handle = os.open(name, flags, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH, dir_fd=self.fd)
        written.append(name)
        return _File(os.fdopen(handle, "wb"))

    def remove(self, names):
        for name in names:
            try:
                os.unlink(name, dir_fd=self.fd)
            except FileNotFoundError:
                pass
