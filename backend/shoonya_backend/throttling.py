"""Per-client-IP rate limits for the anonymous authentication endpoints.

Counters live in Redis (db 1) so the limit holds across gunicorn workers; without REDIS_HOST (tests, local
runs without Redis) or if Redis is unreachable, Django's default cache is used instead.
Rates can be overridden through the environment, e.g. LOGIN_THROTTLE_MINUTE=20/min.
The client address comes from X-Forwarded-For as set by the reverse proxy (REST_FRAMEWORK NUM_PROXIES).
"""
import json
import logging
import os

import redis
from django.core.cache import cache as default_cache
from rest_framework.throttling import SimpleRateThrottle

logger = logging.getLogger(__name__)


class ThrottleStore:
    """Just enough of the cache API (get/set) for SimpleRateThrottle."""

    PREFIX = "throttle:"

    def __init__(self):
        self._client = None

    def _redis(self):
        host = os.getenv("REDIS_HOST")
        if not host:
            return None
        if self._client is None:
            self._client = redis.StrictRedis(
                host=host,
                port=int(os.getenv("REDIS_PORT") or 6379),
                db=1,
                socket_timeout=1,
                socket_connect_timeout=1,
            )
        return self._client

    def get(self, key, default=None):
        client = self._redis()
        if client is not None:
            try:
                raw = client.get(self.PREFIX + key)
                return json.loads(raw) if raw else default
            except Exception as exc:  # fall back rather than failing the request
                logger.warning("throttle store unavailable, using local cache: %s", exc)
        return default_cache.get(key, default)

    def set(self, key, value, timeout=None):
        client = self._redis()
        if client is not None:
            try:
                client.set(
                    self.PREFIX + key,
                    json.dumps(value),
                    ex=int(timeout) if timeout else None,
                )
                return
            except Exception as exc:
                logger.warning("throttle store unavailable, using local cache: %s", exc)
        default_cache.set(key, value, timeout)

    def clear(self):
        """Forget every counter (used by tests)."""
        default_cache.clear()
        client = self._redis()
        if client is not None:
            try:
                for key in client.scan_iter(self.PREFIX + "*"):
                    client.delete(key)
            except Exception:
                pass


store = ThrottleStore()


class _IPRateThrottle(SimpleRateThrottle):
    cache = store

    def get_cache_key(self, request, view):
        return self.cache_format % {
            "scope": self.scope,
            "ident": self.get_ident(request),
        }


class LoginMinuteThrottle(_IPRateThrottle):
    scope = "login_minute"
    rate = os.getenv("LOGIN_THROTTLE_MINUTE", "10/min")


class LoginHourThrottle(_IPRateThrottle):
    scope = "login_hour"
    rate = os.getenv("LOGIN_THROTTLE_HOUR", "100/hour")


class PasswordResetMinuteThrottle(_IPRateThrottle):
    scope = "reset_minute"
    rate = os.getenv("RESET_THROTTLE_MINUTE", "5/min")


class PasswordResetHourThrottle(_IPRateThrottle):
    scope = "reset_hour"
    rate = os.getenv("RESET_THROTTLE_HOUR", "20/hour")


class SignUpMinuteThrottle(_IPRateThrottle):
    scope = "signup_minute"
    rate = os.getenv("SIGNUP_THROTTLE_MINUTE", "10/min")


class _UserRateThrottle(SimpleRateThrottle):
    """Per logged-in user (not per address): password guessing must not get a fresh budget per IP."""

    cache = store

    def get_cache_key(self, request, view):
        ident = (
            request.user.pk
            if request.user and request.user.is_authenticated
            else self.get_ident(request)
        )
        return self.cache_format % {"scope": self.scope, "ident": ident}


class PasswordChangeMinuteThrottle(_UserRateThrottle):
    scope = "pwchange_minute"
    rate = os.getenv("PASSWORD_CHANGE_THROTTLE_MINUTE", "5/min")


class PasswordChangeHourThrottle(_UserRateThrottle):
    scope = "pwchange_hour"
    rate = os.getenv("PASSWORD_CHANGE_THROTTLE_HOUR", "20/hour")


class EmailChangeMinuteThrottle(_UserRateThrottle):
    """update_email mails a code to the current address and to any address the caller names."""

    scope = "emailchange_minute"
    rate = os.getenv("EMAIL_CHANGE_THROTTLE_MINUTE", "3/min")


class EmailChangeHourThrottle(_UserRateThrottle):
    scope = "emailchange_hour"
    rate = os.getenv("EMAIL_CHANGE_THROTTLE_HOUR", "10/hour")


class EmailVerifyMinuteThrottle(_UserRateThrottle):
    """verify_email_updation compares two secret codes: guessing them must not be free."""

    scope = "emailverify_minute"
    rate = os.getenv("EMAIL_VERIFY_THROTTLE_MINUTE", "10/min")


class EmailVerifyHourThrottle(_UserRateThrottle):
    scope = "emailverify_hour"
    rate = os.getenv("EMAIL_VERIFY_THROTTLE_HOUR", "30/hour")


class InviteMinuteThrottle(_UserRateThrottle):
    """invite_users / re_invite / request_user create accounts and mail invitation links to addresses the caller
    names: one call may carry up to 200 addresses, so the number of calls is what is limited."""

    scope = "invite_minute"
    rate = os.getenv("INVITE_THROTTLE_MINUTE", "6/min")


class InviteHourThrottle(_UserRateThrottle):
    scope = "invite_hour"
    rate = os.getenv("INVITE_THROTTLE_HOUR", "40/hour")


class SchemaPreviewThrottle(_UserRateThrottle):
    """The question builder generates a form from the draft on every pause in typing."""

    scope = "schema_preview"
    rate = os.getenv("SCHEMA_PREVIEW_THROTTLE", "30/min")


class SchemaPublishThrottle(_UserRateThrottle):
    """A new schema version rewrites the project's form (and its tasks). Reading the schema shares the URL with
    publishing and is not counted here."""

    scope = "schema_publish"
    rate = os.getenv("SCHEMA_PUBLISH_THROTTLE", "10/min")

    def get_cache_key(self, request, view):
        if request.method != "POST":
            return None
        return super().get_cache_key(request, view)


class SchemaDiffThrottle(_UserRateThrottle):
    """The dry run of a publish reads the annotations of the project to count what a change touches."""

    scope = "schema_diff"
    rate = os.getenv("SCHEMA_DIFF_THROTTLE", "30/min")


class SchemaStatsThrottle(_UserRateThrottle):
    """The statistics of a custom project read all its annotations when they are not cached."""

    scope = "schema_stats"
    rate = os.getenv("SCHEMA_STATS_THROTTLE", "30/min")


class SchemaDisagreementsThrottle(_UserRateThrottle):
    """A page of the disagreement list may read thousands of tasks, and is not cached."""

    scope = "schema_disagreements"
    rate = os.getenv("SCHEMA_DISAGREEMENTS_THROTTLE", "30/min")


class HubJobThrottle(_UserRateThrottle):
    """Each new hub job makes hub-io call Hugging Face, whose limits the whole server shares."""

    scope = "hub_job"
    rate = os.getenv("HUB_JOB_THROTTLE", "30/min")


class GlobalUserThrottle(_UserRateThrottle):
    """Default for every API route (``DEFAULT_THROTTLE_CLASSES``): one logged-in account may not use up the three
    gunicorn workers on its own (review 5, I7). The limit is per account, high enough for the annotation screens
    (they poll and autosave), low enough that a script in a loop is stopped. Anonymous requests are limited by the
    per-address throttles of the login routes; a route with its own throttles keeps them as well."""

    scope = "user_global"
    rate = os.getenv("USER_THROTTLE_RATE", "600/min")

    def get_cache_key(self, request, view):
        if not (request.user and request.user.is_authenticated):
            return None  # anonymous: see the per-address throttles of the public routes
        return super().get_cache_key(request, view)
