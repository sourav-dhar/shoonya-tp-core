from typing_extensions import Required
from rest_framework import serializers

from .models import *
from users.models import User
from users.serializers import UserProfileSerializer, slim_person_unless_contactable


class WorkspaceSerializer(serializers.ModelSerializer):
    managers = UserProfileSerializer(read_only=True, many=True)
    created_by = UserProfileSerializer(read_only=True)
    users = UserProfileSerializer(read_only=True, many=True)
    frozen_users = UserProfileSerializer(read_only=True, many=True)

    class Meta:
        model = Workspace
        fields = [
            "organization",
            "workspace_name",
            "managers",
            "users",
            "is_archived",
            "created_by",
            "id",
            "created_at",
            "frozen_users",
            "public_analytics",
        ]

    def to_representation(self, instance):
        """The creator is shown in full only to somebody who may view that person's contact details (review 7, M-5);
        without a request in the context the slim form is used."""
        data = super().to_representation(instance)
        if isinstance(data.get("created_by"), dict):
            root = self.root
            cache = getattr(root, "_contact_visible", None)
            if cache is None:
                cache = root._contact_visible = {}
            request = self.context.get("request")
            data["created_by"] = slim_person_unless_contactable(
                getattr(request, "user", None), instance.created_by, data["created_by"], cache
            )
        return data


class WorkspaceUpdateSerializer(WorkspaceSerializer):
    """Used for PUT/PATCH: a workspace never moves to another organisation and keeps its creator."""

    class Meta(WorkspaceSerializer.Meta):
        read_only_fields = ["organization", "created_by", "id", "created_at"]


class WorkspaceManagerSerializer(serializers.ModelSerializer):
    managers = UserProfileSerializer(required=True)

    class Meta:
        model = Workspace
        fields = ["id", "workspace_name", "managers"]


class UnAssignManagerSerializer(serializers.Serializer):
    ids = serializers.IntegerField(required=True)

    def validate_user_id(self, value):
        try:
            user = User.objects.get(id=value)
        except User.DoesNotExist:
            raise serializers.ValidationError("User does not exist")
        return user

    def update(self, workspace, validated_data):
        users = validated_data.get("ids")
        workspace.managers.remove(users)
        workspace.save()
        return workspace


class WorkspaceNameSerializer(serializers.ModelSerializer):
    class Meta:
        model = Workspace
        fields = ["id", "workspace_name"]
