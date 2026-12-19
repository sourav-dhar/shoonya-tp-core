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

from django.db import transaction

from .annotation_schema.generator import generate_label_config
from .annotation_schema.spec import Schema, parse_schema
from .label_config_policy import is_acceptable

#: the one project type whose form is generated from a schema
CUSTOM_PROJECT_TYPE = "CustomAnnotation"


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
    if version.label_config and is_acceptable(version.label_config):
        return version.label_config
    try:
        return generate_label_config(version.parsed())
    except Exception:
        # unreachable for a row that save() accepted; never serve anything else than a safe form
        return registry_template(CUSTOM_PROJECT_TYPE)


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

    Custom projects: the active version's XML (regenerated from its schema when it no longer passes the policy;
    a placeholder if there is no version). ``versions`` is an optional ``latest_versions`` result for a list page.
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
    first version is published here: evolving a schema is a later card (P1-4b, P1-5) with its own rules, so a project
    that already has a version is refused (``ValueError``)."""
    from .models import Project, ProjectSchemaVersion

    if not is_custom_project_type(project.project_type):
        raise ValueError("Only a custom project has a schema.")
    parsed = schema if isinstance(schema, Schema) else parse_schema(schema)
    # ``generate_label_config`` re-parses the schema, builds the XML with lxml and runs the wave 5 policy on it
    xml = generate_label_config(parsed)
    locked = Project.objects.select_for_update().get(pk=project.pk)
    if ProjectSchemaVersion.objects.filter(project=locked).exists():
        raise ValueError("This project already has a schema version.")
    version = ProjectSchemaVersion.from_schema(
        locked,
        1,
        parsed,
        xml,
        created_by=user,
        preset_id=preset_id or "",
    )
    # save() checks the schema, its canonical form and its hash; bulk_create would skip all three
    version.save()
    locked.label_config = xml
    locked.save(update_fields=["label_config"])
    project.label_config = xml
    return version


def active_schema(project):
    """The parsed schema of a custom project's active version, or ``None`` when it has none."""
    from .models import ProjectSchemaVersion

    version = ProjectSchemaVersion.latest_for(project)
    return None if version is None else version.parsed()
