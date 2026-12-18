from rest_framework import serializers

from tasks.models import Task, Annotation, Prediction


class TaskSerializer(serializers.ModelSerializer):
    """Reads, and creates tasks (project editors only; the view checks the project). Every person and
    dataset item named in a create request must belong to the project's own organisation."""

    class Meta:
        model = Task
        fields = "__all__"

    def validate(self, attrs):
        project = attrs.get("project_id")
        if project is not None:
            org_id = project.organization_id_id
            people = list(attrs.get("annotation_users") or [])
            for field in ("review_user", "super_check_user"):
                if attrs.get(field) is not None:
                    people.append(attrs[field])
            if any(person.organization_id != org_id for person in people):
                raise serializers.ValidationError(
                    "People of another organisation cannot be assigned to this task."
                )
            for field in ("input_data", "output_data"):
                item = attrs.get(field)
                if item is not None and item.instance_id.organisation_id_id != org_id:
                    raise serializers.ValidationError(
                        {field: "This data item belongs to another organisation."}
                    )
            if attrs.get("correct_annotation") is not None:
                raise serializers.ValidationError(
                    {"correct_annotation": "Cannot be set when creating a task."}
                )
        return attrs


class TaskUpdateSerializer(TaskSerializer):
    """PATCH of a task by a project editor: the content and status only. Which project a task belongs
    to, who is assigned to it and where its data came from are changed through the assign / unassign
    routes (which check the organisation), never through a plain field write."""

    class Meta(TaskSerializer.Meta):
        read_only_fields = [
            "id",
            "project_id",
            "input_data",
            "output_data",
            "correct_annotation",
            "annotation_users",
            "review_user",
            "super_check_user",
        ]


class AnnotationSerializer(serializers.ModelSerializer):
    """Reads, and creates annotations. What the server decides (type, source, annotated time) cannot
    be written by the client."""

    class Meta:
        model = Annotation
        fields = "__all__"
        read_only_fields = [
            "annotation_type",
            "annotation_source",
            "annotated_at",
            "created_at",
            "updated_at",
        ]


class AnnotationUpdateSerializer(AnnotationSerializer):
    """PATCH of an annotation: its content, status, notes and lead time. An annotation never moves to
    another task, changes author, type or parent."""

    class Meta(AnnotationSerializer.Meta):
        read_only_fields = [
            "id",
            "task",
            "completed_by",
            "parent_annotation",
            "annotation_type",
            "annotation_source",
            "annotated_at",
            "created_at",
            "updated_at",
        ]


class PredictionSerializer(serializers.ModelSerializer):
    class Meta:
        model = Prediction
        fields = "__all__"


class PredictionUpdateSerializer(PredictionSerializer):
    """PATCH of a prediction: its result only, never the task it belongs to."""

    class Meta(PredictionSerializer.Meta):
        read_only_fields = ["id", "task"]


class NestedAnnotationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Annotation
        fields = ("id", "result")


class TaskAnnotationSerializer(serializers.ModelSerializer):
    correct_annotation = NestedAnnotationSerializer()

    class Meta:
        model = Task
        fields = "__all__"
