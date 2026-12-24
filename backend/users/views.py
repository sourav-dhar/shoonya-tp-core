import hmac
import json
import os
from http.client import responses
import secrets
import string
from azure.storage.blob import BlobClient
from io import BytesIO
import pathlib
from wsgiref.util import request_uri
import jwt
from jwt import DecodeError, InvalidSignatureError
from rest_framework import viewsets, status
import re
from rest_framework.response import Response
from rest_framework.fields import BooleanField
from rest_framework.permissions import AllowAny, IsAuthenticated
from django.db.models.functions import Lower
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth import password_validation
from django.core.validators import validate_email
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, connections, transaction
import threading
from shoonya_backend.access import ActionAccessMixin
from shoonya_backend.scope import (
    ScopedViewSetMixin,
    can_view_contact_details,
    can_view_user_activity,
    managed_workspaces,
    max_assignable_role,
    max_editable_role,
    may_change_standing,
    parse_plain_id,
    require_org_owner,
    same_organization,
    visible_users,
)
from shoonya_backend.throttling import (
    EmailChangeHourThrottle,
    EmailChangeMinuteThrottle,
    EmailVerifyHourThrottle,
    EmailVerifyMinuteThrottle,
    InviteHourThrottle,
    InviteMinuteThrottle,
    PasswordChangeHourThrottle,
    PasswordChangeMinuteThrottle,
    LoginHourThrottle,
    LoginMinuteThrottle,
    PasswordResetHourThrottle,
    PasswordResetMinuteThrottle,
    SignUpMinuteThrottle,
)
from drf_yasg.utils import swagger_auto_schema
from drf_yasg import openapi
from .serializers import (
    UserLoginSerializer,
    UserProfileSerializer,
    UserPublicProfileSerializer,
    UserSignUpSerializer,
    UsersPendingSerializer,
    UserUpdateSerializer,
    SelfProfileUpdateSerializer,
    LanguageSerializer,
    ChangePasswordSerializer,
    ChangePasswordWithoutOldPassword,
)
from organizations.models import Invite, Organization
from organizations.serializers import InviteGenerationSerializer
from organizations.decorators import is_organization_owner
from users.models import User, CustomPeriodicTask
from rest_framework.decorators import action
from utils.email_template import send_email_template
from tasks.models import (
    Task,
    ANNOTATOR_ANNOTATION,
    REVIEWER_ANNOTATION,
    SUPER_CHECKER_ANNOTATION,
)
from workspaces.models import Workspace
from projects.models import Project
from tasks.models import Annotation
from organizations.models import Organization
from django.db.models import Q
from django_celery_beat.models import PeriodicTask, CrontabSchedule
from projects.utils import (
    no_of_words,
    is_valid_date,
    convert_seconds_to_hours,
    get_audio_project_types,
    get_audio_transcription_duration,
    ocr_word_count,
)
from datetime import datetime
import calendar
from django.conf import settings
from django.core.mail import send_mail, EmailMultiAlternatives
from workspaces.views import freeze_workspace_member, unfreeze_workspace_member
from .utils import generate_random_string
from rest_framework_simplejwt.tokens import RefreshToken
from users.authentication import tokens_for
from dotenv import load_dotenv
import logging
from utils.constants import OFFERED_LANG_CHOICES

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)

regex = r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b"
load_dotenv()


def _clean_role(value, max_role):
    """Valid role number not above max_role (default: annotator), or None when it is not acceptable."""
    if value in (None, ""):
        return User.ANNOTATOR
    try:
        role = int(value)
    except (TypeError, ValueError):
        return None
    if role not in dict(User.ROLE_CHOICES) or role > max_role:
        return None
    return role


def _caller_may_manage(request, org):
    """Superusers manage any organisation; everyone else only their own."""
    return same_organization(request.user, org.id)


def _max_assignable_role(user):
    return max_assignable_role(user)


#: Most addresses one invite / request / re-invite call may carry.
MAX_EMAILS_PER_CALL = 200


def _distinct_emails(raw):
    """Distinct stripped strings of a JSON list, or None when it is not a non-empty list of at most
    MAX_EMAILS_PER_CALL strings (the views answer 400 instead of crashing)."""
    if not isinstance(raw, list) or not raw or len(raw) > MAX_EMAILS_PER_CALL:
        return None
    if not all(isinstance(item, str) for item in raw):
        return None
    return list(dict.fromkeys(item.strip() for item in raw))


BAD_EMAIL_LIST = {
    "message": "Please send a list of between 1 and %d email addresses." % MAX_EMAILS_PER_CALL
}


def _users_by_email(emails):
    """lower-cased address -> User row, for the addresses that already have an account of any kind."""
    return {
        user.email.lower(): user
        for user in User.objects.annotate(lowered=Lower("email")).filter(
            lowered__in=[e.lower() for e in emails]
        )
    }


def _is_pending_request(user):
    """A placeholder made by request_user: no invite, never accepted, not approved, not a superuser."""
    return (
        not user.is_superuser
        and not user.has_accepted_invite
        and not user.is_approved
        and not Invite.objects.filter(user=user).exists()
    )


PROFILE_IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp")
FORBIDDEN_ORG = {"message": "You do not belong to this organization!"}
FORBIDDEN_ROLE = {"message": "You cannot assign that role."}


def _is_ascii_id(value):
    """Positive integer written with plain ASCII digits (str.isdigit also accepts things like '2')."""
    text = str(value)
    return text.isascii() and text.isdigit() and len(text) < 19


class InviteViewSet(ActionAccessMixin, ScopedViewSetMixin, viewsets.ViewSet):
    permission_classes = (IsAuthenticated,)
    # The only URL value is the invite code of the public sign-up call (checked against the Invite
    # table together with the invitee's email), not an object id.
    scoped_id_kwarg = None
    lookup_value_regex = "[A-Za-z0-9]{1,64}"
    # Accepting an invite happens before the user can log in.
    public_actions = ("sign_up_user",)
    throttles_by_action = {
        "sign_up_user": (SignUpMinuteThrottle,),
        # each of these mails invitation links or writes accounts for addresses the caller names
        "invite_users": (InviteMinuteThrottle, InviteHourThrottle),
        "re_invite": (InviteMinuteThrottle, InviteHourThrottle),
        "request_user": (InviteMinuteThrottle, InviteHourThrottle),
    }

    @swagger_auto_schema(request_body=InviteGenerationSerializer)
    @is_organization_owner
    @action(
        detail=False, methods=["post"], url_path="generate", url_name="invite_users"
    )
    def invite_users(self, request):
        """
        Invite users to join your organization. This generates a new invite
        with an invite code or adds users to an existing one.
        """
        distinct_emails = _distinct_emails(request.data.get("emails"))
        if distinct_emails is None:
            return Response(BAD_EMAIL_LIST, status=status.HTTP_400_BAD_REQUEST)
        organization_id = request.data.get("organization_id")
        users = []
        claimed = []
        try:
            org = Organization.objects.get(id=organization_id)
        except (Organization.DoesNotExist, ValueError, TypeError):
            return Response(
                {"message": "Organization not found"}, status=status.HTTP_404_NOT_FOUND
            )
        if not _caller_may_manage(request, org):
            return Response(FORBIDDEN_ORG, status=status.HTTP_403_FORBIDDEN)
        invite_role = _clean_role(
            request.data.get("role"), _max_assignable_role(request.user)
        )
        if invite_role is None:
            return Response(FORBIDDEN_ROLE, status=status.HTTP_403_FORBIDDEN)
        already_existing_emails = []
        valid_user_emails = []
        invalid_emails = []
        taken = _users_by_email(distinct_emails)
        for email in distinct_emails:
            # Checking if the email is in valid format.
            if not re.fullmatch(regex, email):
                invalid_emails.append(email)
                continue
            holder = taken.get(email.lower())
            if holder is not None:
                if holder.organization_id == org.id:
                    already_existing_emails.append(email)
                elif _is_pending_request(holder):
                    # Only a placeholder that another organisation's manager made with request_user: an
                    # address cannot be reserved that way, the inviting organisation takes it over.
                    holder.organization_id = org.id
                    holder.role = invite_role
                    holder.invited_by = request.user
                    holder.is_approved = True
                    claimed.append(holder)
                    valid_user_emails.append(email)
                else:
                    # Belongs to another organisation: look like any other unusable address.
                    invalid_emails.append(email)
                continue
            user = User(
                username=generate_random_string(12),
                email=email.lower(),
                organization_id=org.id,
                role=invite_role,
                invited_by=request.user,
            )
            user.is_approved = True
            user.set_password(generate_random_string(10))
            valid_user_emails.append(email)
            users.append(user)
        # setting error messages
        (
            additional_message_for_existing_emails,
            additional_message_for_invalid_emails,
        ) = ("", "")
        additional_message_for_valid_emails = ""
        if already_existing_emails:
            additional_message_for_existing_emails += (
                f", Invites already sent to: {','.join(already_existing_emails)}"
            )
        if invalid_emails:
            additional_message_for_invalid_emails += (
                f", Invalid emails: {','.join(invalid_emails)}"
            )
        if valid_user_emails:
            additional_message_for_valid_emails += (
                f", Invites sent to : {','.join(valid_user_emails)}"
            )
        if len(valid_user_emails) == 0:
            return Response(
                {
                    "message": "No invites sent"
                    + additional_message_for_invalid_emails
                    + additional_message_for_existing_emails
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        elif len(invalid_emails) == 0:
            ret_dict = {
                "message": "Invites sent"
                + additional_message_for_valid_emails
                + additional_message_for_existing_emails
            }
        else:
            ret_dict = {
                "message": f"Invites sent partially!"
                + additional_message_for_valid_emails
                + additional_message_for_invalid_emails
                + additional_message_for_existing_emails
            }
        try:
            with transaction.atomic():
                for holder in claimed:
                    holder.save(
                        update_fields=["organization", "role", "invited_by", "is_approved"]
                    )
                users = User.objects.bulk_create(users) + claimed
        except IntegrityError:  # somebody created one of the addresses a moment ago
            return Response(
                {"message": "No invites sent, please try again"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        Invite.create_invite(organization=org, users=users)
        return Response(ret_dict, status=status.HTTP_201_CREATED)

    @swagger_auto_schema(request_body=InviteGenerationSerializer)
    @is_organization_owner
    @action(detail=False, methods=["post"], url_path="regenerate", url_name="re_invite")
    def re_invite(self, request):
        """
        The invited user are again invited if they have not accepted the
        invitation previously.
        """
        distinct_emails = _distinct_emails(request.data.get("emails"))
        if distinct_emails is None:
            return Response(BAD_EMAIL_LIST, status=status.HTTP_400_BAD_REQUEST)
        # Only invites of the caller's own organisation exist for them.
        invites = Invite.objects.all()
        if not request.user.is_superuser:
            invites = invites.filter(user__organization_id=request.user.organization_id)
        existing_emails_set = set(invites.values_list("user__email", flat=True))
        # absent_users- for those who have never been invited
        # present_users- for those who have been invited earlier
        (
            absent_user_emails,
            present_users,
            present_user_emails,
            already_accepted_invite,
        ) = ([], [], [], [])
        for user_email in distinct_emails:
            if user_email in existing_emails_set:
                user = User.objects.filter(email=user_email).first()
                if user is None:
                    absent_user_emails.append(user_email)
                    continue
                if user.has_accepted_invite:
                    already_accepted_invite.append(user_email)
                    continue
                present_users.append(user)
                present_user_emails.append(user_email)
            else:
                absent_user_emails.append(user_email)
        if present_users:
            Invite.re_invite(users=present_users)
        # setting up error messages
        (
            message_for_already_invited,
            message_for_absent_users,
            message_for_present_users,
        ) = ("", "", "")
        if already_accepted_invite:
            message_for_already_invited = (
                f" {','.join(already_accepted_invite)} have already accepted invite"
            )
        if absent_user_emails:
            message_for_absent_users = (
                f"Kindly send a new invite to: {','.join(absent_user_emails)}"
            )
        if present_user_emails:
            message_for_present_users = f"{','.join(present_user_emails)} re-invited"
        extra_data = {
            "user_email": request.user.email,
            "request_path": "/regenerate",
        }
        if absent_user_emails and present_user_emails:
            logger.info("Re_invite sent successfully", extra=extra_data)
            return Response(
                {
                    "message": message_for_absent_users
                    + ", "
                    + message_for_present_users
                    + "."
                    + message_for_already_invited
                },
                status=status.HTTP_201_CREATED,
            )
        elif absent_user_emails:
            logger.info("Re_invite was not sent", extra=extra_data)
            return Response(
                {
                    "message": message_for_absent_users
                    + "."
                    + message_for_already_invited
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        elif present_user_emails:
            logger.info("Re_invite sent successfully", extra=extra_data)
            return Response(
                {
                    "message": message_for_present_users
                    + "."
                    + message_for_already_invited
                },
                status=status.HTTP_201_CREATED,
            )
        else:
            logger.info("Re_invite sent successfully", extra=extra_data)
            return Response(
                {"message": message_for_already_invited}, status=status.HTTP_201_CREATED
            )

    @swagger_auto_schema(request_body=UserSignUpSerializer)
    @action(detail=True, methods=["patch"], url_path="accept", url_name="sign_up_user")
    def sign_up_user(self, request, pk=None):
        """
        Users to sign up for the first time.
        """
        invalid = Response(
            {"message": "This invite is invalid or has already been used."},
            status=status.HTTP_400_BAD_REQUEST,
        )
        email = request.data.get("email")
        user = User.objects.filter(email=email).first() if email else None
        # Same answer whether the user, the invite or the code is wrong, so this cannot be used
        # to find out which addresses have accounts.
        if user is None or user.has_accepted_invite:
            return invalid
        if not Invite.objects.filter(user=user, invite_code=pk).exists():
            return invalid

        password = request.data.get("password")
        if password:
            try:
                password_validation.validate_password(password, user)
            except DjangoValidationError as e:
                return Response(
                    {"message": " ".join(e.messages)},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        serialized = UserSignUpSerializer(user, request.data, partial=True)
        if serialized.is_valid():
            serialized.save()
            return Response({"message": "User signed up"}, status=status.HTTP_200_OK)
        return Response(serialized.errors, status=status.HTTP_400_BAD_REQUEST)

    # 1 add users to workspace - workspace name
    # 2. Invite new users to {organisation name}
    # function to list the users whose user.is_approved is false
    @is_organization_owner
    @swagger_auto_schema(responses={200: UsersPendingSerializer})
    @action(detail=False, methods=["get"], url_path="pending_users")
    def pending_users(self, request):
        """
        List of users who have not accepted the invite yet in that organisation/workspace
        """
        organisation_id = request.query_params.get("organisation_id")
        if not request.user.is_superuser and str(request.user.organization_id) != str(
            organisation_id
        ):
            return Response(FORBIDDEN_ORG, status=status.HTTP_403_FORBIDDEN)
        users = User.objects.filter(organization_id=organisation_id, is_approved=False)

        # demo_user = User.objects.filter(id=1)
        # filtered_user = demo_user.values_list("email", flat=True)
        # # Convert QuerySet to list and get first element
        # email = list(filtered_user)[0]
        # print(email)
        # print(request.user)
        serialized = UsersPendingSerializer(users, many=True)

        if serialized.data:
            return Response(serialized.data, status=status.HTTP_200_OK)

        return Response({"message": "No pending users"}, status=status.HTTP_200_OK)

    # function to reject the user request to join the workspace by organiastion owner and delete the user from the table
    @is_organization_owner
    @swagger_auto_schema(request_body=UsersPendingSerializer)
    @action(detail=False, methods=["delete"], url_path="reject_user")
    def reject_user(self, request):
        """
        Reject the user request to join the workspace
        """
        try:
            user_id = request.query_params.get("userId", None)
            user = visible_users(request.user).get(id=user_id)

            if user.is_approved == True:
                return Response(
                    {"message": "User is already approved"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        except (User.DoesNotExist, ValueError):
            return Response(
                {"message": "User not found"}, status=status.HTTP_404_NOT_FOUND
            )
        user.delete()
        return Response({"message": "User rejected"}, status=status.HTTP_200_OK)

    # function to approve the user request to join the workspace by organiastion owner and update the user.is_approved to true
    @is_organization_owner
    @swagger_auto_schema(request_body=UsersPendingSerializer)
    @action(detail=False, methods=["post"], url_path="approve_user")
    def approve_user(self, request):
        """
        Approve the user request to join the workspace
        """
        try:
            user_id = request.query_params.get("userId", None)
            user = visible_users(request.user).get(id=user_id)
            organisation_id = user.organization_id

            try:
                organisation = Organization.objects.get(id=organisation_id)
            except Organization.DoesNotExist:
                return Response(
                    {"message": "Organization not found"},
                    status=status.HTTP_404_NOT_FOUND,
                )
            if user.is_approved == True:
                return Response(
                    {"message": "User is already approved"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            user.is_approved = True
            user.save()
            # invite the user via mail now
            try:
                users = []
                users.append(user)
                Invite.create_invite(organization=organisation, users=users)
            except Exception as e:
                return Response(
                    {"message": f"Error in sending invite: {str(e)}"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        except (User.DoesNotExist, ValueError):
            return Response(
                {"message": "User not found"}, status=status.HTTP_404_NOT_FOUND
            )
        return Response({"message": "User approved"}, status=status.HTTP_200_OK)

    # function to request workspace owner to add the users to the workspace by workspace manager
    @swagger_auto_schema(request_body=InviteGenerationSerializer)
    @action(detail=False, methods=["post"], url_path="request_user")
    def request_user(self, request):
        """
        Request the workspace owner to add the user to the workspace from manager
        """
        if not (
            request.user.is_superuser
            or request.user.role in (User.WORKSPACE_MANAGER, User.ORGANIZATION_OWNER)
        ):
            return Response(
                {"message": "You do not have enough permissions to access this view!"},
                status=status.HTTP_403_FORBIDDEN,
            )
        distinct_emails = _distinct_emails(request.data.get("emails"))
        if distinct_emails is None:
            return Response(BAD_EMAIL_LIST, status=status.HTTP_400_BAD_REQUEST)
        organization_id = request.data.get("organization_id")
        users = []

        try:
            org = Organization.objects.get(id=organization_id)
        except (Organization.DoesNotExist, ValueError, TypeError):
            return Response(
                {"message": "Organization not found"}, status=status.HTTP_404_NOT_FOUND
            )
        if not _caller_may_manage(request, org):
            return Response(FORBIDDEN_ORG, status=status.HTTP_403_FORBIDDEN)
        requested_role = _clean_role(
            request.data.get("role"), _max_assignable_role(request.user)
        )
        if requested_role is None:
            return Response(FORBIDDEN_ROLE, status=status.HTTP_403_FORBIDDEN)
        already_existing_emails = []
        valid_user_emails = []
        invalid_emails = []
        taken = _users_by_email(distinct_emails)

        for email in distinct_emails:
            # Checking if the email is in valid format.
            if not re.fullmatch(regex, email):
                invalid_emails.append(email)
                continue
            holder = taken.get(email.lower())
            if holder is not None:
                if holder.organization_id == org.id:
                    already_existing_emails.append(email)
                else:
                    invalid_emails.append(email)
                continue
            user = User(
                username=generate_random_string(12),
                email=email.lower(),
                organization_id=org.id,
                role=requested_role,
                invited_by=request.user,
                has_accepted_invite=False,
                is_approved=False,
            )
            user.set_password(generate_random_string(10))
            valid_user_emails.append(email)
            users.append(user)
        # setting error messages
        (
            additional_message_for_existing_emails,
            additional_message_for_invalid_emails,
        ) = ("", "")
        additional_message_for_valid_emails = ""
        if already_existing_emails:
            additional_message_for_existing_emails += (
                f", Invites already sent to: {','.join(already_existing_emails)}"
            )
        if invalid_emails:
            additional_message_for_invalid_emails += (
                f", Invalid emails: {','.join(invalid_emails)}"
            )
        if valid_user_emails:
            additional_message_for_valid_emails += (
                f", Requested users : {','.join(valid_user_emails)}"
            )
        if len(valid_user_emails) == 0:
            return Response(
                {
                    "message": "No Requests sent"
                    + additional_message_for_invalid_emails
                    + additional_message_for_existing_emails
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        elif len(invalid_emails) == 0:
            ret_dict = {
                "message": "The invites to this users will be sent after approval from the organization owner"
                + additional_message_for_valid_emails
                + additional_message_for_existing_emails
            }
        else:
            ret_dict = {
                "message": f"Request sent partially!"
                + additional_message_for_valid_emails
                + additional_message_for_invalid_emails
                + additional_message_for_existing_emails
            }
        try:
            users = User.objects.bulk_create(users)
        except IntegrityError:  # somebody created one of the addresses a moment ago
            return Response(
                {"message": "No requests sent, please try again"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(ret_dict, status=status.HTTP_201_CREATED)


# Hash used to spend the same time on unknown addresses as on real ones.
_DUMMY_PASSWORD_HASH = make_password("not-a-real-password")

LOGIN_FAILED = {"message": "Incorrect email or password."}
RESET_REQUESTED = {
    "message": "If that email is registered, a link to reset your password has been sent to it.",
}
RESET_LINK_INVALID = {
    "message": "This password reset link is invalid or has expired. Please request a new one."
}


def _mail_reset_link(user_id):
    """Send the reset mail; runs outside the request so the response time does not reveal
    whether the address exists. Failures are logged, never shown to the caller."""
    try:
        user = User.objects.filter(pk=user_id).first()
        if user:
            user.send_mail_to_change_password(user.email, user.pk)
    except Exception:
        logger.exception("could not send the password reset mail")


def _run_in_background(func, *args):
    def runner():
        try:
            func(*args)
        finally:
            connections.close_all()  # this thread's own database connection

    threading.Thread(target=runner, daemon=True).start()


class AuthViewSet(ActionAccessMixin, ScopedViewSetMixin, viewsets.ViewSet):
    permission_classes = (IsAuthenticated,)
    # Public actions only (login, reset password); the router's `auth/<pk>/login/` copies carry no
    # meaningful id.
    scoped_id_kwarg = None
    public_actions = ("login", "reset_password")
    throttles_by_action = {
        "login": (LoginMinuteThrottle, LoginHourThrottle),
        "reset_password": (PasswordResetMinuteThrottle, PasswordResetHourThrottle),
    }

    @swagger_auto_schema(request_body=UserLoginSerializer)
    @action(
        detail=True,
        methods=["post"],
        url_path="login",
        url_name="login",
    )
    def login(self, request, *args, **kwargs):
        """
        User login functionality
        """
        email = request.data.get("email")
        password = request.data.get("password")
        if email == "" and password == "":
            return Response(
                {"message": "Please Enter an Email and a Password"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        elif email == "":
            return Response(
                {"message": "Please Enter an Email"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        elif password == "":
            return Response(
                {"message": "Please Enter a Password"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not isinstance(email, str) or not isinstance(password, str):
            return Response(LOGIN_FAILED, status=status.HTTP_400_BAD_REQUEST)

        user = User.objects.filter(email__iexact=email.strip()).first()
        if user is None:
            check_password(password, _DUMMY_PASSWORD_HASH)
            return Response(LOGIN_FAILED, status=status.HTTP_400_BAD_REQUEST)
        if not user.check_password(password):
            return Response(LOGIN_FAILED, status=status.HTTP_400_BAD_REQUEST)

        # Only after the password is right do we say why a login is refused.
        if not user.is_active:
            return Response(
                {"message": "User is inactive."}, status=status.HTTP_400_BAD_REQUEST
            )
        if not user.is_approved and not user.is_superuser:
            return Response(
                {"message": "Your account is awaiting approval."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        refresh = tokens_for(user)
        access_token = str(refresh.access_token)
        refresh_token = str(refresh)

        return Response(
            {
                "message": "Logged in successfully.",
                "refresh": refresh_token,
                "access": access_token,
            },
            status=status.HTTP_200_OK,
        )

    @swagger_auto_schema(request_body=ChangePasswordWithoutOldPassword)
    @action(
        detail=True,
        methods=["post"],
        url_path="reset_password",
        url_name="reset_password",
    )
    def reset_password(self, request, *args, **kwargs):
        """
        Request a password reset link (email only), or set a new password (uid, token, new_password).
        """
        if not request.data.get("new_password"):
            email = request.data.get("email")
            user = (
                User.objects.filter(email__iexact=email.strip()).first()
                if isinstance(email, str) and email.strip()
                else None
            )
            # The answer is the same for every address; the mail only goes to real, usable accounts.
            if user and user.is_active and (user.is_approved or user.is_superuser):
                _run_in_background(_mail_reset_link, user.pk)
            return Response(RESET_REQUESTED, status=status.HTTP_200_OK)

        uid = request.data.get("uid")
        user = User.objects.filter(pk=int(uid)).first() if _is_ascii_id(uid) else None
        # The token must have been issued for this very account and not be used or expired yet.
        if (
            user is None
            or not user.is_active
            or not user.verify_reset_token(request.data.get("token"))
        ):
            return Response(RESET_LINK_INVALID, status=status.HTTP_400_BAD_REQUEST)

        serializer = ChangePasswordWithoutOldPassword(user, request.data)
        serializer.is_valid(raise_exception=True)

        validation_response = serializer.validation_checks(
            user, request.data
        )  # checks for min_length, whether password is similar to user details etc.
        if validation_response != "Validation successful":
            return Response(
                {"message": validation_response},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer.save(user, request.data)
        return Response({"message": "Password changed."}, status=status.HTTP_200_OK)


class UserViewSet(ActionAccessMixin, ScopedViewSetMixin, viewsets.ViewSet):
    permission_classes = (IsAuthenticated,)
    throttles_by_action = {
        "update_email": (EmailChangeMinuteThrottle, EmailChangeHourThrottle),
        "verify_email_updation": (EmailVerifyMinuteThrottle, EmailVerifyHourThrottle),
    }

    def scoped_objects(self):
        # people of the caller's own organisation (everybody for a superuser); the actions then say
        # what may be done to them (own account only for password and photo)
        return visible_users(self.request.user)

    @swagger_auto_schema(request_body=SelfProfileUpdateSerializer)
    @action(detail=False, methods=["patch"], url_path="update", url_name="edit_profile")
    def edit_profile(self, request):
        """
        Updating user profile (never the role, active flag or organisation).
        """
        user = request.user
        serialized = SelfProfileUpdateSerializer(user, request.data, partial=True)
        if serialized.is_valid():
            serialized.save()
            return Response(
                {"message": "User profile edited"}, status=status.HTTP_200_OK
            )
        return Response(serialized.errors, status=status.HTTP_400_BAD_REQUEST)

    @swagger_auto_schema(responses={200: UserProfileSerializer})
    @action(detail=False, methods=["get"], url_path="me/fetch")
    def fetch_profile(self, request):
        """
        Fetches profile for logged in user
        """
        serialized = UserProfileSerializer(request.user, context={"request": request})
        return Response(serialized.data, status=status.HTTP_200_OK)

    @swagger_auto_schema(responses={200: UserProfileSerializer})
    @action(detail=True, methods=["get"], url_path="fetch")
    def fetch_other_profile(self, request, pk=None):
        """
        Fetches the profile of a person of the caller's organisation: the full record for the person themselves,
        a superuser, the owner/Admin of the organisation and the workspace manager of the person; everybody else
        gets the name, photo, languages and participation type only.
        """
        try:
            user = User.objects.get(id=pk)
        except User.DoesNotExist:
            return Response(
                {"message": "User not found"}, status=status.HTTP_404_NOT_FOUND
            )
        if not same_organization(request.user, user.organization_id):
            return Response(
                {"message": "Not Authorized"}, status=status.HTTP_403_FORBIDDEN
            )
        if can_view_contact_details(request.user, user):
            serialized = UserProfileSerializer(user, context={"request": request})
        else:
            serialized = UserPublicProfileSerializer(user)
        return Response(serialized.data, status=status.HTTP_200_OK)

    @swagger_auto_schema(
        method="post",
        request_body=openapi.Schema(
            type=openapi.TYPE_OBJECT,
            properties={
                "email": openapi.Schema(
                    type=openapi.TYPE_STRING, format="email", description="New email"
                )
            },
            required=["email"],
        ),
        responses={
            200: "Verification email sent to both of your email ids.Please verify to update your email",
            403: "Please enter a valid email!",
        },
    )
    @action(
        detail=False, methods=["post"], url_path="update_email", url_name="update_email"
    )
    def update_email(self, request):
        """
        Updates the User Email
        """
        invalid = Response(
            {"message": "Please enter a valid email!"},
            status=status.HTTP_403_FORBIDDEN,
        )
        user = request.user
        unverified_email = request.data.get("email")
        # a real, new address: text, valid syntax, not the current one, not somebody else's
        if not isinstance(unverified_email, str) or len(unverified_email) > 254:
            return invalid
        unverified_email = User.objects.normalize_email(unverified_email.strip())
        try:
            validate_email(unverified_email)
        except DjangoValidationError:
            return invalid
        if unverified_email.lower() == user.email.lower() or (
            User.objects.filter(email__iexact=unverified_email)
            .exclude(pk=user.pk)
            .exists()
        ):
            return invalid

        old_email_update_code = generate_random_string(10)
        new_email_verification_code = generate_random_string(10)
        subject = "Email Verification"

        # each address receives only ITS OWN code (review 4, I3)
        def send_code(address, code):
            message = f"<p>Your email verification code is:{code}</p>"
            msg = EmailMultiAlternatives(
                subject,
                message,
                settings.DEFAULT_FROM_EMAIL,
                [address],
            )
            msg.attach_alternative(send_email_template(subject, message), "text/html")
            msg.send()

        user.unverified_email = unverified_email
        user.old_email_update_code = old_email_update_code
        user.new_email_verification_code = new_email_verification_code
        user.save()
        try:
            send_code(user.email, old_email_update_code)
            send_code(unverified_email, new_email_verification_code)
        except Exception:
            user.unverified_email = ""
            user.old_email_update_code = ""
            user.new_email_verification_code = ""
            user.save()
            return invalid

        return Response(
            {
                "message": "Verification email sent to both of your email ids.Please verify to update your email"
            },
            status=status.HTTP_200_OK,
        )

    @swagger_auto_schema(
        method="post",
        request_body=openapi.Schema(
            type=openapi.TYPE_OBJECT,
            properties={
                "old_email_update_code": openapi.Schema(type=openapi.TYPE_STRING),
                "new_email_verification_code": openapi.Schema(type=openapi.TYPE_STRING),
            },
            required=["old_email_update_code", "new_email_verification_code"],
        ),
        responses={
            200: "Email verification Successful!",
            403: "Invalid verification codes!",
        },
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="verify_email_updation",
        url_name="verify_email_updation",
    )
    def verify_email_updation(self, request):
        """
        Verify email updation
        """
        user = request.user
        if (user.unverified_email) != "" and (
            user.old_email_update_code and user.new_email_verification_code
        ):
            old_email_update_code = request.data.get("old_email_update_code")
            new_email_verification_code = request.data.get(
                "new_email_verification_code"
            )
            if (
                isinstance(old_email_update_code, str)
                and isinstance(new_email_verification_code, str)
                and hmac.compare_digest(
                    user.old_email_update_code.encode(), old_email_update_code.encode()
                )
                and hmac.compare_digest(
                    user.new_email_verification_code.encode(),
                    new_email_verification_code.encode(),
                )
                and not User.objects.filter(email__iexact=user.unverified_email)
                .exclude(pk=user.pk)
                .exists()
            ):
                user.email = user.unverified_email
                user.unverified_email = ""
                user.old_email_update_code = ""
                user.new_email_verification_code = ""
                user.save()
                ret_dict = {"message": "Email verification Successful!"}
                ret_status = status.HTTP_200_OK
            else:
                ret_dict = {"message": "Invalid verification codes!"}
                ret_status = status.HTTP_403_FORBIDDEN
        else:
            ret_dict = {"message": "Invalid verification codes!"}
            ret_status = status.HTTP_403_FORBIDDEN

        return Response(ret_dict, status=ret_status)

    @action(
        detail=False, methods=["post"], url_path="enable_email", url_name="enable_email"
    )
    def enable_email(self, request):
        """
        Update the mail enable service for  any user
        """
        requested_id = request.data.get("user_id")
        enable_mail = request.data.get("enable_mail")

        if enable_mail == True or enable_mail == False:
            pass
        else:
            return Response(
                {
                    "message": "please enter valid  input(True/False) for enable_mail field"
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        # only people of the caller's own organisation are looked up, so an id of another organisation
        # answers exactly like an id nobody has (it must not reveal who exists elsewhere)
        user = visible_users(request.user).filter(
            pk=parse_plain_id(requested_id) or -1
        ).first()
        if user is None:
            return Response(
                {"message": "User not found"}, status=status.HTTP_404_NOT_FOUND
            )

        if user.id == request.user.id or (
            request.user.role == User.ORGANIZATION_OWNER
            and request.user.organization == user.organization
        ):
            user.enable_mail = enable_mail
            user.save()
            return Response(
                {"message": "Daily e-mail service settings changed."},
                status=status.HTTP_200_OK,
            )
        else:
            return Response(
                {"message": "Not Authorized"}, status=status.HTTP_403_FORBIDDEN
            )

    @swagger_auto_schema(responses={200: UserProfileSerializer, 403: "Not Authorized"})
    @action(detail=False, methods=["get"], url_path="user_details")
    def user_details(self, request):
        if request.user.is_superuser or request.user.role in [
            User.ADMIN,
            User.ORGANIZATION_OWNER,
        ]:
            user_details = visible_users(request.user)
            serializer = UserProfileSerializer(
                user_details, many=True, context={"request": request}
            )
            return Response(serializer.data, status=status.HTTP_200_OK)
        else:
            return Response(
                {"message": "Not Authorized"}, status=status.HTTP_403_FORBIDDEN
            )

    @swagger_auto_schema(
        operation_description="Upload file...",
    )
    @action(detail=True, methods=["post"], url_path="edit_user_profile_image")
    def user_profile_image_update(self, request, pk=None):
        if str(pk) != str(request.user.id) and not request.user.is_superuser:
            return Response(
                {"message": "Not Authorized"}, status=status.HTTP_403_FORBIDDEN
            )
        try:
            user = User.objects.filter(id=pk)
            if len(user) == 0:
                return Response(
                    {"message": "Invalid User"}, status=status.HTTP_403_FORBIDDEN
                )
            user = user[0]
            file = request.FILES["image"]
            file_extension = pathlib.Path(file.name).suffix.lower()
            if file_extension not in PROFILE_IMAGE_EXTENSIONS:
                return Response(
                    {"message": "Please upload a png, jpg, gif or webp image."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            # Named by the id: a username is not unique-by-design for storage and the user can change it
            # (review 4, Minor), so one account could overwrite the picture of another.
            file_upload_name = "user-%d%s" % (user.id, file_extension)
            try:
                blob = BlobClient.from_connection_string(
                    conn_str=os.getenv("STORAGE_ACCOUNT_CONNECTION_STRING"),
                    container_name=os.getenv(
                        "STORAGE_ACCOUNT_PROFILE_IMAGE_CONTAINER_NAME"
                    ),
                    blob_name=file_upload_name,
                )
                blob.upload_blob(BytesIO(file.read()), overwrite=True)
            except:
                return Response(
                    {"message": "Could not connect to azure blob storage"},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )

            record = User.objects.get(id=user.id)
            record.profile_photo = blob.url
            record.save(update_fields=["profile_photo"])
            print(blob.url + " created in blob container")
            return Response(
                {"status": "profile photo uploaded successfully"}, status=201
            )
        except:
            return Response(
                {"message": "Could not upload image"}, status=status.HTTP_403_FORBIDDEN
            )

    @swagger_auto_schema(request_body=UserUpdateSerializer)
    @action(detail=True, methods=["patch"], url_path="edit_user_details")
    def user_details_update(self, request, pk=None):
        caller = request.user
        if not (
            caller.is_superuser or caller.role in [User.ADMIN, User.ORGANIZATION_OWNER]
        ):
            return Response(
                {"message": "Not Authorized"}, status=status.HTTP_403_FORBIDDEN
            )
        # Only users of the caller's own organisation exist for them (superusers see everyone).
        user = visible_users(caller).filter(pk=pk).first() if _is_ascii_id(pk) else None
        if user is None:
            return Response(
                {"message": "User not found"}, status=status.HTTP_404_NOT_FOUND
            )
        # Nobody edits a superuser or someone ranked above themselves, and nobody hands out a role above
        # their own: only a superuser can create Admins, only a superuser or an organisation owner can
        # create organisation owners. is_superuser is never derived from a role.
        if not caller.is_superuser and (
            user.is_superuser or user.role > max_editable_role(caller)
        ):
            return Response(
                {"message": "Not Authorized"}, status=status.HTTP_403_FORBIDDEN
            )
        try:
            requested_role = int(request.data.get("role", user.role))
        except (TypeError, ValueError):
            return Response(
                {"message": "Invalid role"}, status=status.HTTP_400_BAD_REQUEST
            )
        # Sending back the role the person already has gives nothing (the frontend sends the whole form).
        if requested_role not in dict(User.ROLE_CHOICES) or (
            requested_role != user.role
            and requested_role > max_assignable_role(caller)
        ):
            return Response(
                {"message": "You cannot assign that role."},
                status=status.HTTP_403_FORBIDDEN,
            )
        # Read the flag the way the serializer will store it: "false" or 0 must count as a deactivation.
        is_active = user.is_active
        if "is_active" in request.data:
            try:
                is_active = BooleanField().to_internal_value(request.data["is_active"])
            except Exception:  # ValidationError, or TypeError for a list or an object
                return Response(
                    {"message": "Invalid value for is_active"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        if not may_change_standing(caller, user) and (
            requested_role != user.role or is_active != user.is_active
        ):
            return Response(
                {
                    "message": "Only an organisation owner can change the role or the active status of an Organisation Owner."
                },
                status=status.HTTP_403_FORBIDDEN,
            )
        serializer = UserUpdateSerializer(
            user, request.data, partial=True, context={"request": request}
        )
        # The workspaces the caller runs (all of their organisation for an owner or the Admin role). The workspace
        # routes are not called here: they refuse the Admin role, which may still deactivate and demote.
        workspaces = managed_workspaces(caller)

        if user.is_active and not is_active:
            with transaction.atomic():
                # every workspace they are tied to: as member or manager, or through one of its projects
                in_projects = Project.objects.filter(
                    Q(annotators=user)
                    | Q(annotation_reviewers=user)
                    | Q(review_supercheckers=user)
                ).values("workspace_id")
                for workspace in workspaces.filter(
                    Q(members=user) | Q(managers=user) | Q(pk__in=in_projects)
                ).distinct():
                    workspace.managers.remove(user)
                    # also where they are frozen already: they may have been added to a project since
                    failure = freeze_workspace_member(caller, workspace, user)
                    if failure is not None:
                        transaction.set_rollback(True)
                        return Response(
                            {
                                "message": "The user was not deactivated and nothing was changed: removing them "
                                "from a project of workspace %s failed (%s)."
                                % (
                                    workspace.pk,
                                    failure.data.get("message", "unknown error"),
                                )
                            },
                            status=failure.status_code,
                        )
                user.enable_mail = False
                user.is_active = False
                user.save()
            return Response(
                {
                    "message": "User removed from all workspaces both as workspace member and workspace manager"
                },
                status=status.HTTP_200_OK,
            )

        # Checked before anything is changed, so a request that cannot be saved changes no workspace either.
        if not serializer.is_valid():
            return Response(
                {"message": "Error in updating user details"},
                status=status.HTTP_403_FORBIDDEN,
            )
        with transaction.atomic():
            if is_active and not user.is_active:
                for workspace in workspaces.filter(frozen_users=user):
                    unfreeze_workspace_member(workspace, user)
            # demoted below workspace manager: no longer listed as a manager anywhere
            if requested_role < User.WORKSPACE_MANAGER <= user.role:
                for workspace in workspaces.filter(managers=user):
                    workspace.managers.remove(user)
                    workspace.members.add(user)
            serializer.save()
        return Response({"message": "User details edited"}, status=status.HTTP_200_OK)

    @swagger_auto_schema(request_body=ChangePasswordSerializer)
    @action(
        detail=True,
        methods=["patch"],
        url_path="update_my_password",
        url_name="update_my_password",
        throttle_classes=[PasswordChangeMinuteThrottle, PasswordChangeHourThrottle],
    )
    def update_password(self, request, pk=None, *args, **kwargs):
        """
        Update the logged-in user's own password (the old password is required).
        """
        if str(pk) != str(request.user.id):
            return Response(
                {"message": "You can only change your own password."},
                status=status.HTTP_403_FORBIDDEN,
            )
        user = request.user

        serializer = ChangePasswordSerializer(user, request.data)
        serializer.is_valid(raise_exception=True)

        if not serializer.match_old_password(user, request.data):
            return Response(
                {
                    "message": "Your old password was entered incorrectly. Please enter it again."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        validation_response = serializer.validation_checks(
            user, request.data
        )  # checks for min_length, whether password is similar to user details etc.
        if validation_response != "Validation successful":
            return Response(
                {"message": validation_response},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = serializer.save(user, request.data)
        # the password changed, so every earlier token is dead: hand the caller fresh ones (same
        # fields as login) so the frontend can store them instead of ending up on the start page
        refresh = tokens_for(user)
        return Response(
            {
                "message": "User password changed.",
                "refresh": str(refresh),
                "access": str(refresh.access_token),
            },
            status=status.HTTP_200_OK,
        )

    @action(
        detail=False,
        methods=["post"],
        url_path="update_ui_prefs",
        url_name="update_ui_prefs",
    )
    def update_ui_prefs(self, request):
        """
        Update UI preferences for user
        """
        prefer_cl_ui = request.data.get("prefer_cl_ui")

        if prefer_cl_ui == True or prefer_cl_ui == False:
            pass
        else:
            return Response(
                {"message": "Please enter valid input(True/False)"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if request.user.is_authenticated:
            user = request.user
        else:
            return Response(
                {"message": "Not Authorized"}, status=status.HTTP_403_FORBIDDEN
            )

        user.prefer_cl_ui = prefer_cl_ui
        user.save()
        return Response(
            {"message": "Successfully updated UI preferences."},
            status=status.HTTP_200_OK,
        )


class AnalyticsViewSet(ScopedViewSetMixin, viewsets.ViewSet):
    permission_classes = (IsAuthenticated,)

    def scoped_objects(self):
        return visible_users(self.request.user)

    @action(
        detail=False,
        methods=["POST"],
        url_path="user_analytics",
        url_name="get_user_analytics",
    )
    def get_user_analytics(self, request):
        """
        Get Reports of a User
        """
        PERMISSION_ERROR = {
            "message": "You do not have enough permissions to access this view!"
        }
        emails = User.objects.all()
        emails_list = emails.values_list("email", flat=True)
        try:
            user_email = request.user.email
            if user_email not in emails_list:
                return Response(PERMISSION_ERROR, status=status.HTTP_400_BAD_REQUEST)
        except:
            if type(request) == dict:
                pass
            else:
                return Response(PERMISSION_ERROR, status=status.HTTP_400_BAD_REQUEST)

        try:
            start_date = request.data.get("start_date")
            end_date = request.data.get("end_date")
            user_id = request.data.get("user_id")
            reports_type = request.data.get("reports_type")
            project_type = request.data.get("project_type")
        except:
            start_date = request["start_date"]
            end_date = request["end_date"]
            user_id = request["user_id"]
            reports_type = request["reports_type"]
            project_type = request["project_type"]

        review_reports = False
        supercheck_reports = False
        if reports_type == "review":
            review_reports = True
        elif reports_type == "supercheck":
            supercheck_reports = True
        start_date = start_date + " 00:00"
        end_date = end_date + " 23:59"

        cond, invalid_message = is_valid_date(start_date)
        if not cond:
            return Response(
                {"message": invalid_message}, status=status.HTTP_400_BAD_REQUEST
            )

        cond, invalid_message = is_valid_date(end_date)
        if not cond:
            return Response(
                {"message": invalid_message}, status=status.HTTP_400_BAD_REQUEST
            )

        start_date = datetime.strptime(start_date, "%Y-%m-%d %H:%M")
        end_date = datetime.strptime(end_date, "%Y-%m-%d %H:%M")

        if start_date > end_date:
            return Response(
                {"message": "'To' Date should be after 'From' Date"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        project_type_lower = project_type.lower()
        is_textual_project = (
            False if project_type in get_audio_project_types() else True
        )  # flag for distinguishing between textual and audio projects

        try:
            user = User.objects.get(id=parse_plain_id(user_id))
        except User.DoesNotExist:
            return Response(
                {"message": "User not found"}, status=status.HTTP_404_NOT_FOUND
            )
        # `request` is a plain dict when the daily-report job calls this directly (no caller to check)
        if not isinstance(request, dict) and not can_view_user_activity(
            request.user, user
        ):
            return Response(
                {"message": "User not found"}, status=status.HTTP_404_NOT_FOUND
            )

        if review_reports:
            if project_type == "all":
                project_objs = Project.objects.filter(  # Not using the project_type filter if it is set to "all"
                    annotation_reviewers=user_id,
                )
            else:
                project_objs = Project.objects.filter(
                    annotation_reviewers=user_id,
                    project_type=project_type,
                )
        elif supercheck_reports:
            if project_type == "all":
                project_objs = Project.objects.filter(  # Not using the project_type filter if it is set to "all"
                    review_supercheckers=user_id,
                )
            else:
                project_objs = Project.objects.filter(
                    review_supercheckers=user_id,
                    project_type=project_type,
                )
        else:
            if project_type == "all":
                project_objs = Project.objects.filter(
                    annotators=user_id,
                )
            else:
                project_objs = Project.objects.filter(
                    annotators=user_id,
                    project_type=project_type,
                )

        all_annotated_lead_time_list = []
        all_annotated_lead_time_count = 0
        total_annotated_tasks_count = 0
        all_tasks_word_count = 0
        all_projects_total_duration = 0
        project_wise_summary = []
        for proj in project_objs:
            project_name = proj.title
            project_type = proj.project_type
            is_textual_project = (
                False if project_type in get_audio_project_types() else True
            )
            annotated_labeled_tasks = []
            if review_reports:
                labeld_tasks_objs = Task.objects.filter(
                    Q(project_id=proj.id)
                    & Q(review_user=user_id)
                    & Q(
                        task_status__in=[
                            "reviewed",
                            "exported",
                            "super_checked",
                        ]
                    )
                )

                annotated_task_ids = list(
                    labeld_tasks_objs.values_list("id", flat=True)
                )
                annotated_labeled_tasks = Annotation.objects.filter(
                    task_id__in=annotated_task_ids,
                    annotation_type=REVIEWER_ANNOTATION,
                    updated_at__range=[start_date, end_date],
                    completed_by=user_id,
                ).exclude(annotation_status__in=["to_be_revised", "draft", "skipped"])
            elif supercheck_reports:
                labeld_tasks_objs = Task.objects.filter(
                    Q(project_id=proj.id)
                    & Q(super_check_user=user_id)
                    & Q(
                        task_status__in=[
                            "exported",
                            "super_checked",
                        ]
                    )
                )

                annotated_task_ids = list(
                    labeld_tasks_objs.values_list("id", flat=True)
                )
                annotated_labeled_tasks = Annotation.objects.filter(
                    task_id__in=annotated_task_ids,
                    annotation_type=SUPER_CHECKER_ANNOTATION,
                    updated_at__range=[start_date, end_date],
                    completed_by=user_id,
                )
            else:
                labeld_tasks_objs = Task.objects.filter(
                    Q(project_id=proj.id)
                    & Q(annotation_users=user_id)
                    & Q(
                        task_status__in=[
                            "annotated",
                            "reviewed",
                            "exported",
                            "super_checked",
                        ]
                    )
                )
                annotated_task_ids = list(
                    labeld_tasks_objs.values_list("id", flat=True)
                )
                annotated_labeled_tasks = Annotation.objects.filter(
                    task_id__in=annotated_task_ids,
                    annotation_type=ANNOTATOR_ANNOTATION,
                    updated_at__range=[start_date, end_date],
                    completed_by=user_id,
                )

            annotated_tasks_count = annotated_labeled_tasks.count()
            total_annotated_tasks_count += annotated_tasks_count

            avg_lead_time = 0
            lead_time_annotated_tasks = [
                eachtask.lead_time for eachtask in annotated_labeled_tasks
            ]
            all_annotated_lead_time_list.extend(lead_time_annotated_tasks)
            if len(lead_time_annotated_tasks) > 0:
                avg_lead_time = sum(lead_time_annotated_tasks) / len(
                    lead_time_annotated_tasks
                )
                avg_lead_time = round(avg_lead_time, 2)

            total_word_count = 0
            if "OCRTranscription" in project_type:
                for each_anno in annotated_labeled_tasks:
                    total_word_count += ocr_word_count(each_anno.result)
            elif is_textual_project:
                total_word_count_list = []
                for each_task in annotated_labeled_tasks:
                    try:
                        total_word_count_list.append(each_task.task.data["word_count"])
                    except:
                        pass

                total_word_count = sum(total_word_count_list)
            all_tasks_word_count += total_word_count

            total_duration = "00:00:00"
            if project_type in get_audio_project_types():
                total_duration_list = []
                for each_task in annotated_labeled_tasks:
                    try:
                        total_duration_list.append(
                            get_audio_transcription_duration(each_task.result)
                        )
                    except:
                        pass
                total_duration = convert_seconds_to_hours(sum(total_duration_list))
                all_projects_total_duration += sum(total_duration_list)

            result = {
                "Project Name": project_name,
                (
                    "Reviewed Tasks"
                    if review_reports
                    else (
                        "SuperChecked Tasks"
                        if supercheck_reports
                        else "Annotated Tasks"
                    )
                ): annotated_tasks_count,
                "Word Count": total_word_count,
                "Total Segments Duration": total_duration,
                (
                    "Avg Review Time (sec)"
                    if review_reports
                    else (
                        "Avg SuperCheck Time (sec)"
                        if supercheck_reports
                        else "Avg Annotation Time (sec)"
                    )
                ): avg_lead_time,
            }

            if project_type in get_audio_project_types():
                del result["Word Count"]
            elif is_textual_project:
                del result["Total Segments Duration"]
            else:
                del result["Word Count"]
                del result["Total Segments Duration"]

            if (
                result[
                    (
                        "Reviewed Tasks"
                        if review_reports
                        else (
                            "SuperChecked Tasks"
                            if supercheck_reports
                            else "Annotated Tasks"
                        )
                    )
                ]
                > 0
            ):
                project_wise_summary.append(result)

        project_wise_summary = sorted(
            project_wise_summary,
            key=lambda x: x[
                (
                    "Reviewed Tasks"
                    if review_reports
                    else (
                        "SuperChecked Tasks"
                        if supercheck_reports
                        else "Annotated Tasks"
                    )
                )
            ],
            reverse=True,
        )

        if total_annotated_tasks_count > 0:
            all_annotated_lead_time_count = (
                sum(all_annotated_lead_time_list) / total_annotated_tasks_count
            )
            all_annotated_lead_time_count = round(all_annotated_lead_time_count, 2)

        # total_summary = {}
        # if is_translation_project or project_type == "SemanticTextualSimilarity_Scale5":

        total_result = {
            (
                "Reviewed Tasks"
                if review_reports
                else ("SuperChecked Tasks" if supercheck_reports else "Annotated Tasks")
            ): total_annotated_tasks_count,
            "Word Count": all_tasks_word_count,
            "Total Segments Duration": convert_seconds_to_hours(
                all_projects_total_duration
            ),
            (
                "Avg Review Time (sec)"
                if review_reports
                else (
                    "Avg SuperCheck Time (sec)"
                    if supercheck_reports
                    else "Avg Annotation Time (sec)"
                )
            ): round(all_annotated_lead_time_count, 2),
        }
        if project_type_lower != "all" and project_type in get_audio_project_types():
            del total_result["Word Count"]
        elif project_type_lower != "all" and is_textual_project:
            del total_result["Total Segments Duration"]
        elif project_type_lower != "all":
            del total_result["Word Count"]
            del total_result["Total Segments Duration"]

        total_summary = [total_result]

        final_result = {
            "total_summary": total_summary,
            "project_summary": project_wise_summary,
        }
        return Response(final_result)

    @action(
        detail=True,
        methods=["POST"],
        name="Schedule payment reports (e-mail)",
        url_path="schedule_mail",
        url_name="schedule_mail",
    )
    def schedule_mail(self, request, pk=None):
        user = request.user
        if not (
            user.is_authenticated
            and (
                user.role == User.ORGANIZATION_OWNER
                or user.role == User.WORKSPACE_MANAGER
                or user.is_superuser
            )
        ):
            final_response = {
                "message": "You do not have enough permissions to access this view!"
            }
            return Response(final_response, status=status.HTTP_401_UNAUTHORIZED)

        report_level = request.data.get("report_level")
        id = request.data.get("id")
        if report_level == 1:
            try:
                organization = Organization.objects.get(pk=id)
            except Organization.DoesNotExist:
                return Response(
                    {"message": "Organization not found"},
                    status=status.HTTP_404_NOT_FOUND,
                )
            if not (
                user.is_superuser
                or (
                    user.role == User.ORGANIZATION_OWNER
                    and user.organization == organization
                )
            ):
                return Response(
                    {"message": "Not Authorized"},
                    status=status.HTTP_403_FORBIDDEN,
                )
        elif report_level == 2:
            try:
                workspace = Workspace.objects.get(pk=id)
            except Workspace.DoesNotExist:
                return Response(
                    {"message": "Workspace not found"}, status=status.HTTP_404_NOT_FOUND
                )
            if not (
                request.user.is_superuser
                or (
                    user.role == User.ORGANIZATION_OWNER
                    and workspace.organization == user.organization
                )
                or user in workspace.managers.all()
            ):
                return Response(
                    {"message": "Not Authorized"},
                    status=status.HTTP_403_FORBIDDEN,
                )
        else:
            return Response(
                {"message": "Invalid report level"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        project_type = request.data.get("project_type")
        schedule = request.data.get("schedule")
        schedule_day = request.data.get("schedule_day")

        if schedule == "Daily":
            try:
                crontab_schedule = CrontabSchedule.objects.get(
                    minute="0",
                    hour="6",
                    day_of_week="*",
                    day_of_month="*",
                    month_of_year="*",
                )
            except CrontabSchedule.DoesNotExist:
                crontab_schedule = CrontabSchedule.objects.create(
                    minute="0",
                    hour="6",
                    day_of_week="*",
                    day_of_month="*",
                    month_of_year="*",
                )
        elif schedule == "Weekly":
            try:
                crontab_schedule = CrontabSchedule.objects.get(
                    minute="0",
                    hour="6",
                    day_of_week=schedule_day,
                    day_of_month="*",
                    month_of_year="*",
                )
            except CrontabSchedule.DoesNotExist:
                crontab_schedule = CrontabSchedule.objects.create(
                    minute="0",
                    hour="6",
                    day_of_week=schedule_day,
                    day_of_month="*",
                    month_of_year="*",
                )
        elif schedule == "Monthly":
            try:
                crontab_schedule = CrontabSchedule.objects.get(
                    minute="0",
                    hour="6",
                    day_of_week="*",
                    day_of_month=schedule_day,
                    month_of_year="*",
                )
            except CrontabSchedule.DoesNotExist:
                crontab_schedule = CrontabSchedule.objects.create(
                    minute="0",
                    hour="6",
                    day_of_week="*",
                    day_of_month=schedule_day,
                    month_of_year="*",
                )
        else:
            return Response(
                {"message": "Invalid schedule"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            task_obj = CustomPeriodicTask.objects.get(
                user__id=user.id,
                schedule=(
                    1 if schedule == "Daily" else 2 if schedule == "Weekly" else 3
                ),
                project_type=project_type,
                report_level=report_level,
                organization=organization if report_level == 1 else None,
                workspace=workspace if report_level == 2 else None,
            )
            return Response(
                {"message": "Schedule already exists"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except CustomPeriodicTask.DoesNotExist:
            try:
                celery_task = PeriodicTask.objects.create(
                    crontab=crontab_schedule,
                    name=f"Payment Report {user.email} {schedule} {datetime.now()}",
                    task=(
                        "organizations.tasks.send_user_reports_mail_org"
                        if report_level == 1
                        else "workspaces.tasks.send_user_reports_mail_ws"
                    ),
                    kwargs={
                        f'{"org_id" if report_level == 1 else "ws_id"}': id,
                        "user_id": user.id,
                        "project_type": project_type,
                        "period": schedule,
                    },
                )
                task_obj = CustomPeriodicTask.objects.create(
                    celery_task=celery_task,
                    user=user,
                    schedule=(
                        1 if schedule == "Daily" else 2 if schedule == "Weekly" else 3
                    ),
                    project_type=project_type,
                    report_level=report_level,
                    organization=organization if report_level == 1 else None,
                    workspace=workspace if report_level == 2 else None,
                )
            except:
                return Response(
                    {"message": "Error in scheduling email"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        return Response(
            {"message": "Email scheduled successfully"}, status=status.HTTP_200_OK
        )

    @action(
        detail=True,
        methods=["PATCH"],
        name="Enable/disable payment reports (e-mail)",
        url_name="update_scheduled_mail",
        url_path="update_scheduled_mail",
    )
    def update_scheduled_mail(self, request, pk=None):
        user = request.user
        if not (
            user.is_authenticated
            and (
                user.role == User.ORGANIZATION_OWNER
                or user.role == User.WORKSPACE_MANAGER
                or user.is_superuser
            )
        ):
            final_response = {
                "message": "You do not have enough permissions to access this view!"
            }
            return Response(final_response, status=status.HTTP_401_UNAUTHORIZED)

        task_id = request.data.get("task_id")

        try:
            task_obj = CustomPeriodicTask.objects.get(pk=task_id)
            if not user.is_superuser and task_obj.user != user:
                return Response(
                    {"message": "Not Authorized"},
                    status=status.HTTP_403_FORBIDDEN,
                )
            celery_task = task_obj.celery_task
            celery_task.enabled = True if celery_task.enabled == False else False
            celery_task.save()
        except:
            return Response(
                {"message": "Error in modifying email schedule"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        message = (
            "Email schedule disabled"
            if celery_task.enabled == False
            else "Email schedule enabled"
        )
        return Response({"message": message}, status=status.HTTP_200_OK)

    @action(
        detail=True,
        methods=["POST"],
        name="Delete payment reports schedule (e-mail)",
        url_name="delete_scheduled_mail",
        url_path="delete_scheduled_mail",
    )
    def delete_scheduled_mail(self, request, pk=None):
        user = request.user
        if not (
            user.is_authenticated
            and (
                user.role == User.ORGANIZATION_OWNER
                or user.role == User.WORKSPACE_MANAGER
                or user.is_superuser
            )
        ):
            final_response = {
                "message": "You do not have enough permissions to access this view!"
            }
            return Response(final_response, status=status.HTTP_401_UNAUTHORIZED)

        task_id = request.data.get("task_id")

        try:
            # task_obj is automatically deleted by models.CASCADE
            task_obj = CustomPeriodicTask.objects.get(pk=task_id)
            if not user.is_superuser and task_obj.user != user:
                return Response(
                    {"message": "Not Authorized"},
                    status=status.HTTP_403_FORBIDDEN,
                )
            celery_task = task_obj.celery_task
            celery_task.delete()
        except:
            return Response(
                {"message": "Error in deleting email schedule"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(
            {"message": "Email schedule deleted"}, status=status.HTTP_200_OK
        )

    @action(
        detail=True,
        methods=["GET"],
        name="Get currently scheduled payment reports for user",
        url_name="get_scheduled_mails",
        url_path="get_scheduled_mails",
    )
    def get_scheduled_mails(self, request, pk=None):
        user = request.user
        if not (
            user.is_authenticated
            and (
                user.role == User.ORGANIZATION_OWNER
                or user.role == User.WORKSPACE_MANAGER
                or user.is_superuser
            )
        ):
            final_response = {
                "message": "You do not have enough permissions to access this view!"
            }
            return Response(final_response, status=status.HTTP_401_UNAUTHORIZED)

        # the schedules a person has set up are theirs alone
        if not user.is_superuser and parse_plain_id(pk) != user.id:
            return Response(
                {"message": "Not Authorized"}, status=status.HTTP_403_FORBIDDEN
            )
        user_periodic_tasks = CustomPeriodicTask.objects.filter(
            user__id=pk,
        )
        result = []
        for task in user_periodic_tasks:
            report_level = "Organization" if task.report_level == 1 else "Workspace"
            organization = task.organization.title if task.organization else None
            workspace = task.workspace.workspace_name if task.workspace else None
            project_type = json.loads(task.celery_task.kwargs.replace("'", '"'))[
                "project_type"
            ]
            schedule = (
                "Daily"
                if task.schedule == 1
                else "Weekly"
                if task.schedule == 2
                else "Monthly"
            )
            scheduled_day = (
                calendar.day_name[int(task.celery_task.crontab.day_of_week) - 1]
                if task.schedule == 2
                else task.celery_task.crontab.day_of_month
                if task.schedule == 3
                else None
            )
            result.append(
                {
                    "id": task.id,
                    "Report Level": report_level,
                    "Organization": organization,
                    "Workspace": workspace,
                    "Project Type": project_type,
                    "Schedule": schedule,
                    "Scheduled Day": scheduled_day,
                    "Created At": task.created_at,
                    "Run Count": task.celery_task.total_run_count,
                    "Status": "Enabled"
                    if task.celery_task.enabled == True
                    else "Disabled",
                }
            )
        result = sorted(result, key=lambda x: x["Created At"], reverse=True)
        return Response(result, status=status.HTTP_200_OK)


class LanguageViewSet(ScopedViewSetMixin, viewsets.ViewSet):
    # Only logged-in pages (profile, progress) list languages; the sign-up page does not.
    permission_classes = (IsAuthenticated,)

    @swagger_auto_schema(responses={200: LanguageSerializer})
    @action(detail=False, methods=["get"], url_path="fetch")
    def fetch_language(self, request):
        """
        Fetches all language choices available to the user.
        """
        serialized = LanguageSerializer(
            data={"language": [lang[0] for lang in OFFERED_LANG_CHOICES]}
        )
        if serialized.is_valid():
            return Response(serialized.data, status=status.HTTP_200_OK)
        return Response(serialized.errors, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
