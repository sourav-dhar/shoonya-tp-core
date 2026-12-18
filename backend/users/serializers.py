from rest_framework import serializers

from organizations.serializers import OrganizationSerializer
from .models import User
from django.contrib.auth import authenticate, password_validation


#: What anybody gets of a person they may not view in full (name, no phone, e-mail, role or organisation).
SLIM_PERSON_FIELDS = ("id", "username", "first_name", "last_name")


def slim_person_unless_contactable(request_user, person, data, cache=None):
    """``data`` (the serialized profile of ``person``) as it is for ``request_user``: unchanged when they may view
    the contact details of that person (``can_view_contact_details``), cut down to ``SLIM_PERSON_FIELDS`` otherwise,
    and always cut down without a request user (internal use). ``cache`` is a dict that remembers the answer per person
    for the lifetime of one response."""
    if person is None or not isinstance(data, dict):
        return data
    if request_user is not None and getattr(request_user, "is_authenticated", False):
        key = person.pk
        if cache is not None and key in cache:
            allowed = cache[key]
        else:
            from shoonya_backend.scope import can_view_contact_details

            allowed = can_view_contact_details(request_user, person)
            if cache is not None:
                cache[key] = allowed
        if allowed:
            return data
    return {k: data.get(k) for k in SLIM_PERSON_FIELDS}


class UserLoginSerializer(serializers.Serializer):
    email = serializers.CharField()
    password = serializers.CharField()

    def validate_login(self, data):
        user = authenticate(username=data["email"], password=data["password"])
        if not user:
            return "Incorrect password."
        return "Correct password"


class UserSignUpSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ["username", "password", "email"]

    def update(self, instance, validated_data):
        instance.username = validated_data.get("username")
        instance.has_accepted_invite = True
        instance.set_password(validated_data.get("password"))
        instance.save()
        return instance


class UsersPendingSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "first_name",
            "last_name",
            "email",
            "role",
            "invited_by",
            "has_accepted_invite",
        ]

    def update(self, instance, validated_data):
        instance.id = validated_data.get("id", instance.id)
        instance.username = validated_data.get("username", instance.username)
        instance.first_name(validated_data.get("first_name", instance.first_name))
        instance.last_name(validated_data.get("last_name", instance.last_name))
        instance.email(validated_data.get("email", instance.email))
        instance.role(validated_data.get("role", instance.role))
        instance.invited_by(validated_data.get("invited_by", instance.invited_by))
        instance.has_accepted_invite(
            validated_data.get("has_accepted_invite", instance.has_accepted_invite)
        )
        instance.save()
        return instance


class SelfProfileUpdateSerializer(serializers.ModelSerializer):
    """What a user may change about their own profile. Never role, is_active or organization."""

    class Meta:
        model = User
        fields = [
            "username",
            "first_name",
            "last_name",
            "languages",
            "availability_status",
            "phone",
            "enable_mail",
            "participation_type",
        ]


class UserUpdateSerializer(serializers.ModelSerializer):
    """Fields an organisation owner may change on someone else (views check who and for whom).
    The organisation is read only: nobody moves users between organisations through the API.
    """

    organization = OrganizationSerializer(read_only=True)

    class Meta:
        model = User
        fields = [
            "username",
            "email",
            "first_name",
            "last_name",
            "languages",
            "availability_status",
            "phone",
            "enable_mail",
            "participation_type",
            "organization",
            "role",
            "is_active",
        ]
        read_only_fields = ["email", "organization"]


class UserProfileSerializer(serializers.ModelSerializer):
    organization = OrganizationSerializer(read_only=True)

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "email",
            "languages",
            "availability_status",
            "enable_mail",
            "first_name",
            "last_name",
            "phone",
            "profile_photo",
            "role",
            "organization",
            "unverified_email",
            "date_joined",
            "participation_type",
            "prefer_cl_ui",
            "is_active",
        ]
        read_only_fields = [
            "id",
            "email",
            "role",
            "organization",
            "unverified_email",
            "date_joined",
        ]


class UserPublicProfileSerializer(serializers.ModelSerializer):
    """What a colleague who is not the person, an owner/Admin or the person's workspace manager gets of a profile
    (review 6, I-A): the name, photo, languages and participation type the profile page shows, and the title of the
    organisation, which is the caller's own. No phone, e-mail, pending e-mail, role, active flag or mail settings."""

    organization = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "first_name",
            "last_name",
            "profile_photo",
            "languages",
            "participation_type",
            "organization",
        ]
        read_only_fields = fields

    def get_organization(self, obj):
        org = obj.organization
        return None if org is None else {"id": org.id, "title": org.title}


class UserFetchSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "email",
            "first_name",
            "last_name",
            "role",
            "has_accepted_invite",
        ]
        read_only_fields = [
            "id",
            "email",
            "role",
            "has_accepted_invite",
        ]


class ChangePasswordSerializer(serializers.Serializer):
    current_password = serializers.CharField(
        max_length=128, write_only=True, required=True
    )
    new_password = serializers.CharField(max_length=128, write_only=True, required=True)

    def match_old_password(self, instance, value):
        if not instance.check_password(value["current_password"]):
            return False
        return True

    def validation_checks(self, instance, data):
        try:
            password_validation.validate_password(data["new_password"], instance)
        except password_validation.ValidationError as e:
            return " ".join(e.messages)
        return "Validation successful"

    def save(self, instance, validated_data):
        instance.set_password(validated_data.get("new_password"))
        instance.save()
        return instance


class LanguageSerializer(serializers.Serializer):
    language = serializers.ListField(child=serializers.CharField())


class UserEmailSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ["email"]


class ChangePasswordWithoutOldPassword(serializers.Serializer):
    new_password = serializers.CharField(max_length=128, write_only=True, required=True)

    def validation_checks(self, instance, data):
        try:
            password_validation.validate_password(data["new_password"], instance)
        except password_validation.ValidationError as e:
            return " ".join(e.messages)
        return "Validation successful"

    def save(self, instance, validated_data):
        instance.set_password(validated_data.get("new_password"))
        instance.save()
        return instance
