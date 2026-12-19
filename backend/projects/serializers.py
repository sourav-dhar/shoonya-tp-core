from rest_framework import serializers

from .label_config_source import (
    is_custom_project_type,
    latest_versions,
    registry_template,
    served_label_config,
)
from .models import *
from users.serializers import (
    SLIM_PERSON_FIELDS,
    UserProfileSerializer,
    slim_person_unless_contactable,
)

#: What a person who does not run the project gets to see of the other members (review 5, I4): no phone,
#: e-mail, pending e-mail, role, activity flag or organisation.
SLIM_MEMBER_FIELDS = SLIM_PERSON_FIELDS
MEMBER_LIST_FIELDS = (
    "annotators",
    "annotation_reviewers",
    "review_supercheckers",
    "frozen_users",
)
MEMBER_FIELDS = ("created_by",)


class SlimMembersForNonEditorsMixin:
    """Serializers of a project that nest its people: for anybody who is not allowed to edit THAT project
    (workspace manager of it, owner/Admin of the organisation, superuser) every nested person is cut down
    to ``SLIM_MEMBER_FIELDS``. Without a request in the context (internal use, ids only) the slim form is
    used as well; a view that returns the data to a manager passes ``context={"request": request}``."""

    def _is_editor(self, instance):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return False
        root = self.root
        cache = getattr(root, "_editable_project_ids", None)
        if cache is None:
            from shoonya_backend.scope import editable_projects

            cache = set(editable_projects(user).values_list("pk", flat=True))
            root._editable_project_ids = cache
        return instance.pk in cache

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if self._is_editor(instance):
            # an editor sees the creator in full only when they may view that person's contact details (review 7, M-5:
            # a workspace manager got the phone number and pending e-mail of the organisation owner who made the project)
            if isinstance(data.get("created_by"), dict):
                root = self.root
                cache = getattr(root, "_contact_visible", None)
                if cache is None:
                    cache = root._contact_visible = {}
                request = self.context.get("request")
                data["created_by"] = slim_person_unless_contactable(
                    getattr(request, "user", None), instance.created_by, data["created_by"], cache
                )
            # the same rule for the frozen (removed) members: an editor gets the full record of the ones they may
            # view and the slim one of the others (review 8, C)
            if isinstance(data.get("frozen_users"), list):
                request = self.context.get("request")
                cache = getattr(self.root, "_contact_visible", None)
                if cache is None:
                    cache = self.root._contact_visible = {}
                people = {p.pk: p for p in instance.frozen_users.all()}
                data["frozen_users"] = [
                    slim_person_unless_contactable(
                        getattr(request, "user", None), people.get(row.get("id")), row, cache
                    )
                    if people.get(row.get("id")) is not None
                    else {k: row.get(k) for k in SLIM_MEMBER_FIELDS}
                    for row in data["frozen_users"]
                ]
            return data

        def slim(person):
            if not isinstance(person, dict):
                return person
            return {k: person.get(k) for k in SLIM_MEMBER_FIELDS}

        for field in MEMBER_LIST_FIELDS:
            if isinstance(data.get(field), list):
                data[field] = [slim(p) for p in data[field]]
        for field in MEMBER_FIELDS:
            if field in data:
                data[field] = slim(data[field])
        return data


class SafeLabelConfigMixin:
    """The label config reaches every annotator's browser: a stored value that breaks the policy (see
    ``label_config_policy``; it can only be a leftover from before wave 5) is replaced by the template of the
    project type in what is served."""

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # custom projects: the active schema version's form; fixed types: the stored form unless it breaks the policy
        data["label_config"] = served_label_config(instance, self._active_versions(instance))
        return data

    def _active_versions(self, instance):
        """On a list page: the active versions of every custom project of the page, read once (None elsewhere)."""
        if not is_custom_project_type(instance.project_type):
            return None
        root = self.root
        if not isinstance(root, serializers.ListSerializer):
            return None
        cache = getattr(root, "_active_schema_versions", None)
        if cache is None:
            page = root.instance if isinstance(root.instance, (list, tuple)) else list(root.instance or [])
            cache = latest_versions(
                [p.pk for p in page if is_custom_project_type(p.project_type)]
            )
            root._active_schema_versions = cache
        return cache


def registry_label_config(project_type):
    """The annotation screen of a project type, as shipped with the server (empty for types without one)."""
    return registry_template(project_type)


class ProjectSerializer(
    SafeLabelConfigMixin, SlimMembersForNonEditorsMixin, serializers.ModelSerializer
):
    annotators = UserProfileSerializer(read_only=True, many=True)
    annotation_reviewers = UserProfileSerializer(read_only=True, many=True)
    review_supercheckers = UserProfileSerializer(read_only=True, many=True)
    created_by = UserProfileSerializer(read_only=True)
    frozen_users = UserProfileSerializer(read_only=True, many=True)

    class Meta:
        model = Project

        # sampling_mode = serializers.ChoiceField(choices=SAMPLING_MODE_CHOICES, default='friendly')
        # project_type = serializers.ChoiceField(choices=PROJECT_TYPE_CHOICES, default='friendly')
        fields = [
            "id",
            "title",
            "description",
            "created_by",
            "is_archived",
            "is_published",
            "annotators",
            "annotation_reviewers",
            "review_supercheckers",
            "frozen_users",
            "workspace_id",
            "organization_id",
            "filter_string",
            "sampling_mode",
            "sampling_parameters_json",
            "project_type",
            "dataset_id",
            "label_config",
            "variable_parameters",
            "project_mode",
            "required_annotators_per_task",
            "tasks_pull_count_per_batch",
            "max_pending_tasks_per_user",
            "src_language",
            "tgt_language",
            "created_at",
            "project_stage",
            "revision_loop_count",
            "k_value",
            "metadata_json",
        ]
        # never taken from a request: derived from the project type (see create())
        extra_kwargs = {"label_config": {"read_only": True}}

    def create(self, validated_data):
        validated_data["label_config"] = registry_label_config(
            validated_data.get("project_type")
        )
        return super().create(validated_data)

    def validate(self, attrs):
        """A new project is created inside one organisation: its workspace and the datasets it draws
        from must belong to that same organisation. A stored ``filter_string`` is later turned into a
        database filter, so it must only use whitelisted lookups (filters/lookups.py)."""
        if attrs.get("filter_string"):
            from filters.lookups import LookupRefused

            from .tasks import check_filter_string

            project_type = attrs.get("project_type") or getattr(
                self.instance, "project_type", None
            )
            try:
                check_filter_string(project_type, attrs["filter_string"])
            except LookupRefused as e:
                raise serializers.ValidationError({"filter_string": str(e)})
        # a project is a custom one from its creation (a schema is stored with it) and stays one: changing the
        # type would give a fixed project a form nobody defined, or strand a schema
        if self.instance is not None and attrs.get("project_type") is not None:
            if attrs["project_type"] != self.instance.project_type and (
                is_custom_project_type(attrs["project_type"])
                or is_custom_project_type(self.instance.project_type)
            ):
                raise serializers.ValidationError(
                    {
                        "project_type": "The project type of a custom project cannot be changed, "
                        "and no other project can become a custom one."
                    }
                )
        # a custom project: no automatic annotations (they index a registry that has no custom entry), and it stays an
        # annotation project (its form and task data only exist for that mode)
        effective_type = attrs.get("project_type") or getattr(self.instance, "project_type", None)
        if is_custom_project_type(effective_type):
            metadata = attrs.get("metadata_json")
            if isinstance(metadata, dict) and any(
                str(key).startswith("automatic_annotation") for key in metadata
            ):
                raise serializers.ValidationError(
                    {
                        "metadata_json": "Automatic annotations are not available for a project with custom questions."
                    }
                )
            if (
                self.instance is not None
                and attrs.get("project_mode") not in (None, "Annotation")
            ):
                raise serializers.ValidationError(
                    {"project_mode": "A project with custom questions is an Annotation project."}
                )
        if self.instance is None:
            org = attrs.get("organization_id")
            workspace = attrs.get("workspace_id")
            if org is not None and workspace is not None and workspace.organization_id != org.pk:
                raise serializers.ValidationError(
                    {"workspace_id": "This workspace belongs to another organisation."}
                )
            request = self.context.get("request")
            for dataset in attrs.get("dataset_id") or []:
                if org is not None and dataset.organisation_id_id != org.pk:
                    raise serializers.ValidationError(
                        {"dataset_id": "This dataset belongs to another organisation."}
                    )
                # inside the organisation a manager may use only the datasets shared with them
                if request is not None and getattr(request, "user", None) is not None:
                    from shoonya_backend.scope import visible_datasets

                    if not visible_datasets(request.user).filter(pk=dataset.pk).exists():
                        raise serializers.ValidationError(
                            {"dataset_id": "This dataset is not available to you."}
                        )
        return attrs


class ProjectUpdateSerializer(ProjectSerializer):
    """PUT / PATCH of a project. The organisation, the workspace and the datasets a project belongs
    to are fixed when it is created (a project never moves to another organisation); the people are
    changed through the add / remove routes, which check the organisation."""

    class Meta(ProjectSerializer.Meta):
        read_only_fields = [
            "id",
            "created_by",
            "created_at",
            "organization_id",
            "workspace_id",
            "dataset_id",
        ]


class ProjectUsersSerializer(SlimMembersForNonEditorsMixin, serializers.ModelSerializer):
    annotators = UserProfileSerializer(required=True, many=True)
    annotation_reviewers = UserProfileSerializer(required=True, many=True)
    review_supercheckers = UserProfileSerializer(required=True, many=True)

    class Meta:
        model = Project
        fields = [
            "title",
            "description",
            "is_archived",
            "is_published",
            "annotators",
            "annotation_reviewers",
            "review_supercheckers",
        ]


class ProjectSerializerOptimized(
    SafeLabelConfigMixin, SlimMembersForNonEditorsMixin, serializers.ModelSerializer
):
    created_by = UserProfileSerializer(read_only=True)

    class Meta:
        model = Project

        # sampling_mode = serializers.ChoiceField(choices=SAMPLING_MODE_CHOICES, default='friendly')
        # project_type = serializers.ChoiceField(choices=PROJECT_TYPE_CHOICES, default='friendly')
        fields = [
            "id",
            "title",
            "description",
            "created_by",
            "is_archived",
            "is_published",
            "workspace_id",
            "organization_id",
            "filter_string",
            "sampling_mode",
            "sampling_parameters_json",
            "project_type",
            "dataset_id",
            "label_config",
            "variable_parameters",
            "project_mode",
            "required_annotators_per_task",
            "tasks_pull_count_per_batch",
            "max_pending_tasks_per_user",
            "src_language",
            "tgt_language",
            "created_at",
            "project_stage",
        ]
