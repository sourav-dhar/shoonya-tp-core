"""JWT authentication that dies with the password (review 4, Minor).

Tokens carry ``pwd``, a keyed fingerprint of the password hash current at login (``User._password_fingerprint``,
which reveals nothing about the hash). A password change, a reset or an admin-set password changes the hash, so every
token issued before it stops working at once instead of living on for the rest of its day (access) or week (refresh).
A token without the claim (issued before this change) is refused as well. A deactivated user still answers 401, as
before (simplejwt checks ``is_active`` first).
"""
import hmac

from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.tokens import RefreshToken

PASSWORD_CLAIM = "pwd"


def tokens_for(user):
    """Refresh token (its ``access_token`` carries the claim too) bound to the user's current password."""
    refresh = RefreshToken.for_user(user)
    refresh[PASSWORD_CLAIM] = user._password_fingerprint()
    return refresh


class PasswordBoundJWTAuthentication(JWTAuthentication):
    def get_user(self, validated_token):
        user = super().get_user(validated_token)
        claim = str(validated_token.get(PASSWORD_CLAIM, ""))
        if not hmac.compare_digest(claim, user._password_fingerprint()):
            raise AuthenticationFailed(
                "The password changed since this token was issued. Please log in again.",
                code="token_not_valid",
            )
        return user
