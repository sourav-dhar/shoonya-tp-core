"""Where a project's annotation form comes from (design spec B.6).

For the 25 fixed project types it is the template of the type (``project_registry.yaml``), as before. For a
``CustomAnnotation`` project it is the XML generated from the project's schema, and from nothing else: never a
string a client sent, never an XML file. The schema is stored as immutable ``ProjectSchemaVersion`` rows (the
project's active version is the highest one) and ``Project.label_config`` is a copy of the active version's XML that
only ``publish_schema_version`` writes.

``served_label_config(project)`` is what every annotation screen receives. It is checked every time: a stored form
that breaks the wave 5 policy (``label_config_policy``) is regenerated from the stored schema, and a project that has
no version yet shows a placeholder.
"""

from contextlib import contextmanager

from django.db import connection, transaction

from . import schema_usage
from .annotation_schema import evolution
from .annotation_schema.generator import generate_label_config, lacks_keys
from .annotation_schema.spec import Schema, canonical_dict, parse_schema
from .annotation_schema.task_data import task_data_for
from .label_config_policy import is_acceptable

#: the one project type whose form is generated from a schema
CUSTOM_PROJECT_TYPE = "CustomAnnotation"

#: a new version that changes what a task holds rewrites the tasks: this many records are read at a time (one may
#: hold 512 KB), and what has been built is written as soon as its texts add up to ``REBUILD_FLUSH_CHARS``
REBUILD_BATCH = 50
REBUILD_FLUSH_CHARS = 2000000


class PublishConflict(Exception):
    """A new version cannot be published as things are now (the schema itself may be fine)."""

    def __init__(self, message, current_version):
        super().__init__(message)
        self.message = message
        self.current_version = current_version


def is_custom_project_type(project_type):
    return project_type == CUSTOM_PROJECT_TYPE


def registry_template(project_type):
    """The form of a project type as shipped with the server (empty for a type without one)."""
    from .registry_helper import ProjectRegistry

    registry = ProjectRegistry.get_instance()
    return registry.project_types.get(project_type, {}).get(
        "label_studio_jsx_payload", ""
    )


_UNSET = object()


def _custom_label_config(project, version=_UNSET):
    from .models import ProjectSchemaVersion

    if version is _UNSET:
        version = ProjectSchemaVersion.latest_for(project)
    if version is None:
        return registry_template(CUSTOM_PROJECT_TYPE)
    stored = version.label_config
    if not (stored and is_acceptable(stored)):
        stored = None
    elif not lacks_keys(stored):
        return stored
    # also a form stored before every choice had a key: the version is never rewritten, its form is made again
    try:
        return generate_label_config(version.parsed())
    except Exception:
        # unreachable for a row that save() accepted; never serve anything else than a safe form
        return stored or registry_template(CUSTOM_PROJECT_TYPE)


def latest_versions(project_ids):
    """``{project id: active ProjectSchemaVersion}`` for the projects that have one, in one query (a list page
    otherwise asks once per custom project)."""
    from .models import ProjectSchemaVersion

    rows = (
        ProjectSchemaVersion.objects.filter(project_id__in=list(project_ids))
        .order_by("project_id", "-version")
        .distinct("project_id")
    )
    return {row.project_id: row for row in rows}


def served_label_config(project, versions=None):
    """The annotation form to show for ``project``.

    Custom projects: the active version's XML (regenerated from its schema when it no longer passes the policy or
    has a choice without a key; a placeholder if there is no version). ``versions`` is an optional ``latest_versions`` result for a list page.
    Fixed types: the stored form, replaced by the type's template when it does not pass the policy (a leftover
    from before wave 5)."""
    if is_custom_project_type(project.project_type):
        if versions is None:
            return _custom_label_config(project)
        return _custom_label_config(project, versions.get(project.pk))
    stored = project.label_config
    if stored and not is_acceptable(stored):
        return registry_template(project.project_type)
    return stored


@transaction.atomic
def publish_schema_version(project, schema, user, preset_id=""):
    """Validate ``schema`` (decoded JSON as an owner sent it, or a parsed ``Schema``), generate its form and store
    version 1 of a custom project, together with the project's copy of the form, in one transaction.

    Raises ``SchemaError`` for a schema the validator refuses. Nothing is stored unless every step passes. Only the
    first version is published here (``publish_next_schema_version`` publishes later ones), so a project that already
    has a version is refused (``ValueError``)."""
    from .models import Project, ProjectSchemaVersion

    if not is_custom_project_type(project.project_type):
        raise ValueError("Only a custom project has a schema.")
    parsed = schema if isinstance(schema, Schema) else parse_schema(schema)
    # ``generate_label_config`` re-parses the schema, builds the XML with lxml and runs the wave 5 policy on it
    xml = generate_label_config(parsed)
    locked = Project.objects.select_for_update().get(pk=project.pk)
    if ProjectSchemaVersion.objects.filter(project=locked).exists():
        raise ValueError("This project already has a schema version.")
    version = _store_version(locked, 1, parsed, xml, user, preset_id=preset_id)
    project.label_config = xml
    return version


def _store_version(locked, number, parsed, xml, user, preset_id="", changes_json=None):
    """Store one version and the project's copy of its form (the caller holds the project row's lock)."""
    from .models import ProjectSchemaVersion

    version = ProjectSchemaVersion.from_schema(
        locked,
        number,
        parsed,
        xml,
        created_by=user,
        preset_id=preset_id or "",
        changes_json=changes_json,
    )
    # save() checks the schema, its canonical form and its hash; bulk_create would skip all three
    version.save()
    locked.label_config = xml
    locked.save(update_fields=["label_config"])
    return version


def _task_shape(schema_json):
    """What of a stored schema decides the data of a task."""
    return {
        field["name"]: (field["source"], field["max_display_chars"])
        for field in schema_json["fields"]
    }


@contextmanager
def schema_write_lock(project):
    """Hold a custom project's row for a transaction, so that a publish and whatever reads or writes the project's
    tasks under this lock run one after the other. Nothing is done for another project type."""
    if not is_custom_project_type(project.project_type):
        yield
        return
    from .models import Project

    with transaction.atomic():
        Project.objects.select_for_update().get(pk=project.pk)
        yield


def lock_answers(project, task_id):
    """In a transaction, before an annotation of a task of a custom project is written: hold the project row against
    a publish (shared: saves of other tasks go on) and the task's annotations against another save (in the order of
    their ids, so that two saves cannot deadlock). What is read after this is what the write is made from."""
    from tasks.models import Annotation

    from .models import Project

    quote = connection.ops.quote_name
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT 1 FROM %s WHERE %s = %%s FOR SHARE"
            % (quote(Project._meta.db_table), quote(Project._meta.pk.column)),
            [project.pk],
        )
    list(
        Annotation.objects.select_for_update(no_key=True)
        .filter(task_id=task_id)
        .order_by("pk")
        .values_list("pk", flat=True)
    )


@contextmanager
def answers_write_lock(project, task_id):
    """``lock_answers`` in a transaction of its own. Nothing is done for another project type."""
    if not is_custom_project_type(project.project_type):
        yield
        return
    with transaction.atomic():
        lock_answers(project, task_id)
        yield


def _readable_records(project, record_ids):
    """The records a task of ``project`` may be built from: records of the project's own datasets that are not
    withdrawn. A task may name another record (added by hand, or an old row): that one is not read."""
    from dataset.models import DocumentRecord

    return {
        record["id"]: record
        for record in DocumentRecord.objects.filter(
            pk__in=record_ids,
            instance_id__in=project.dataset_id.all(),
            withdrawn_at__isnull=True,
        ).values("id", "language", "fields_json")
    }


def _sources(schema_json):
    """``{field name: the record column it reads}`` of a stored schema."""
    return {field["name"]: field["source"] for field in schema_json["fields"]}


def _kept_data(data, schema, unchanged):
    """The data of a task that cannot be built from its record again: of the old values only those of the fields
    that still read the same column (``unchanged``), and an empty text for every other field."""
    data = data if isinstance(data, dict) else {}
    keys = {"record_id", "language"} | {"f_" + name for name in unchanged}
    kept = {key: value for key, value in data.items() if key in keys}
    for field in schema.fields:
        kept.setdefault("f_" + field.name, "")
    return kept


def _rebuild_task_data(project, schema, unchanged):
    """Write the data of every task of ``project`` again from its record (a new version changed the fields).

    A task whose record may not or cannot be read is not built again: see ``_kept_data``."""
    from tasks.models import Task

    pairs = list(
        Task.objects.filter(project_id=project)
        .order_by("pk")
        .values_list("pk", "input_data_id")
    )
    changed, pending = [], 0

    def write():
        Task.objects.bulk_update(changed, ["data"])
        changed.clear()

    for start in range(0, len(pairs), REBUILD_BATCH):
        chunk = pairs[start : start + REBUILD_BATCH]
        records = _readable_records(project, [record_id for _, record_id in chunk])
        built, kept = [], []
        for task_id, record_id in chunk:
            record = records.get(record_id)
            if record is None:
                kept.append(task_id)
                continue
            try:
                data = task_data_for(
                    schema, record["fields_json"], record["language"], record_id
                )
            except (TypeError, ValueError):
                kept.append(task_id)
                continue
            built.append((task_id, data))
        if kept:
            for task_id, data in Task.objects.filter(pk__in=kept).values_list(
                "pk", "data"
            ):
                built.append((task_id, _kept_data(data, schema, unchanged)))
        for task_id, data in built:
            changed.append(Task(pk=task_id, data=data))
            pending += sum(len(v) for v in data.values() if isinstance(v, str))
            if pending >= REBUILD_FLUSH_CHARS:
                write()
                pending = 0
    write()


@transaction.atomic
def publish_next_schema_version(
    project, schema, user, expected_version, require_new_columns
):
    """Publish ``schema`` as the version after ``expected_version`` of a custom project (design spec B.5).

    Raises ``SchemaError`` for a schema the validator refuses (the server's own marks are refused too),
    ``PublishConflict`` when ``expected_version`` is not the active version and ``evolution.EvolutionRefused`` for a
    change that the project's annotations do not allow. Before the first annotation every change is allowed, and the
    data of the existing tasks is written again when the fields changed. After it what is removed is kept in the stored
    schema as retired or deprecated, and the tasks are not touched: stored marks index their texts.

    ``require_new_columns()`` is called when the new version reads a record column the active one does not; it
    raises if the publisher may not read the records, and nothing is stored."""
    from tasks.models import Task

    from .models import Project, ProjectSchemaVersion

    if not is_custom_project_type(project.project_type):
        raise ValueError("Only a custom project has a schema.")
    parsed = parse_schema(schema)
    # the draft on its own, before anything is locked
    generate_label_config(parsed)
    # One publish, task creation or save of an answer at a time for this project (``lock_answers``). "no key": what
    # only refers to the project row (a foreign key check in a pull) is not held up, so it cannot deadlock with the
    # task locks below.
    locked = Project.objects.select_for_update(no_key=True).get(pk=project.pk)
    previous = ProjectSchemaVersion.latest_for(locked)
    current = 0 if previous is None else previous.version
    if expected_version != current:
        raise PublishConflict(
            "The questions were changed in the meantime. Load them again, then publish.",
            current,
        )
    proposed = canonical_dict(parsed)
    old_sources = {} if previous is None else _sources(previous.schema_json)
    new_sources = _sources(proposed)
    # asked under the project lock, so ``previous`` is the version that is really being replaced
    if set(new_sources.values()) - set(old_sources.values()):
        require_new_columns()
    list(
        Task.objects.select_for_update()
        .filter(project_id=locked)
        .values_list("pk", flat=True)
    )
    annotated = schema_usage.has_annotations(locked)
    stored, changes = parsed, None
    if previous is not None:
        before = previous.parsed()
        # read under the locks: no save can add a mark between this and the commit
        used = schema_usage.labels_in_use(locked, before) if annotated else set()
        stored = evolution.apply(before, parsed, annotated, used)
        changes = [
            {"kind": change.kind, "path": change.path}
            for change in evolution.diff(before, parsed, annotated, used)
        ]
    elif annotated:
        raise PublishConflict(
            "This project has annotations and no questions: it cannot be given any.",
            current,
        )
    xml = generate_label_config(stored)
    version = _store_version(
        locked, current + 1, stored, xml, user, changes_json=changes
    )
    if not annotated and (
        previous is None or _task_shape(previous.schema_json) != _task_shape(proposed)
    ):
        unchanged = [
            name
            for name, source in new_sources.items()
            if old_sources.get(name) == source
        ]
        _rebuild_task_data(locked, stored, unchanged)
    project.label_config = xml
    return version


def active_schema(project):
    """The parsed schema of a custom project's active version, or ``None`` when it has none."""
    from .models import ProjectSchemaVersion

    version = ProjectSchemaVersion.latest_for(project)
    return None if version is None else version.parsed()
