from rest_framework import serializers


# Imported user model here coz circular import errors popped up when we tried defining UserReadSerializer in users.serializers and importing it here
from users.models import User
from .models import *


class InviteGenerationSerializer(serializers.Serializer):
    emails = serializers.ListField(child=serializers.EmailField())
    organization_id = serializers.IntegerField()
    role = serializers.IntegerField()


class UserReadSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ["id", "username", "email", "first_name", "last_name", "role"]
        read_only_fields = fields


class OrganizationSerializer(serializers.ModelSerializer):
    """The organisation record. Its creator (on a hosted installation the platform operator) is nested with e-mail
    address and role for the organisation's owner, the Admin role and a superuser only; everybody else, and every
    serializer that runs without a request, gets ``{id, username}`` (review 7, I-3)."""

    created_by = serializers.SerializerMethodField()

    class Meta:
        model = Organization
        fields = ["id", "title", "email_domain_name", "created_by", "created_at"]
        read_only_fields = ["id", "created_by", "created_at"]

    def _caller_sees_the_creator_in_full(self, organization):
        from shoonya_backend.scope import ORG_WIDE_ROLES

        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return False
        if user.is_superuser:
            return True
        return user.role in ORG_WIDE_ROLES and user.organization_id == organization.pk

    def get_created_by(self, organization):
        creator = organization.created_by
        if creator is None:
            return None
        if self._caller_sees_the_creator_in_full(organization):
            return UserReadSerializer(creator).data
        return {"id": creator.id, "username": creator.username}
