"""Authorization matrix: which routes anonymous visitors and each role may call."""
import re

from django.contrib.admindocs.views import simplify_regex
from django.urls import URLPattern, URLResolver, get_resolver

from organizations.models import Invite, Organization
from users.models import User

from .helpers import PASSWORD, SecurityTestCase

# Routes the frontend calls before anyone is logged in. They are checked individually below.
PUBLIC_PATHS = {
    "/users/auth/jwt/create",
    "/users/auth/reset_password",
    "/users/languages/fetch/",
}
PUBLIC_PATH_PATTERNS = (
    re.compile(r"^/users/auth/[^/]+/login/$"),
    re.compile(r"^/users/auth/[^/]+/reset_password/$"),
    re.compile(r"^/users/invite/[^/]+/accept/$"),
    re.compile(r"^/organizations/public/[^/]+/cumulative_tasks_count/$"),
)


def all_route_paths():
    """Every concrete URL path in the project, with parameters replaced by 1."""

    def walk(patterns, prefix):
        for pattern in patterns:
            if isinstance(pattern, URLResolver):
                yield from walk(pattern.url_patterns, prefix + str(pattern.pattern))
            elif isinstance(pattern, URLPattern):
                yield prefix + str(pattern.pattern)

    seen = set()
    for raw in walk(get_resolver().url_patterns, ""):
        path = simplify_regex(raw)
        path = re.sub(r"<[^>]+>", "1", path)
        if re.search(r"[\\^$()?*+]", path):  # format-suffix and other regex routes
            continue
        seen.add(path)
    return sorted(seen)


def is_public(path):
    return path in PUBLIC_PATHS or any(p.match(path) for p in PUBLIC_PATH_PATTERNS)


class AnonymousSweepTests(SecurityTestCase):
    """No route outside the public list answers an anonymous request with anything but 401/403."""

    METHODS = ("get", "post", "put", "patch", "delete")

    def test_every_non_public_route_rejects_anonymous_requests(self):
        client = self.client_for(None)
        paths = [p for p in all_route_paths() if not is_public(p)]
        self.assertGreater(len(paths), 100, "route discovery found too few routes")
        offenders = []
        for path in paths:
            # Django admin and the DRF browsable-API login pages are login forms by nature (the edge
            # proxy hides them); the API docs are checked separately below.
            if path.startswith(("/admin", "/session", "/swagger", "/redoc")):
                continue
            for method in self.METHODS:
                response = getattr(client, method)(path, data={}, format="json")
                if response.status_code not in (401, 403):
                    offenders.append((method.upper(), path, response.status_code))
        self.assertEqual(offenders, [], "anonymous access allowed")

    def test_api_docs_are_staff_only(self):
        for url in ("/swagger/", "/redoc/", "/swagger.json"):
            self.assertIn(self.client_for(None).get(url).status_code, (401, 403), url)
            self.assertIn(
                self.client_for(self.owner).get(url).status_code, (401, 403), url
            )

    def test_public_routes_exist_and_are_the_only_exceptions(self):
        paths = all_route_paths()
        self.assertTrue([p for p in paths if is_public(p)])
        # The dangerous ones from the security review are definitely not public.
        for dangerous in (
            "/users/invite/pending_users/",
            "/users/invite/request_user/",
            "/users/invite/generate/",
            "/organizations/",
        ):
            self.assertFalse(is_public(dangerous), dangerous)


class PublicRouteTests(SecurityTestCase):
    """The frontend's pre-login calls keep working anonymously."""

    def test_languages_listed_anonymously_even_with_a_stale_token(self):
        client = self.client_for(None)
        self.assertEqual(client.get("/users/languages/fetch/").status_code, 200)
        client.credentials(HTTP_AUTHORIZATION="JWT not.a.token")
        self.assertEqual(client.get("/users/languages/fetch/").status_code, 200)

    def test_cumulative_tasks_count_is_public(self):
        response = self.client_for(None).get(
            f"/organizations/public/{self.org.id}/cumulative_tasks_count/"
        )
        self.assertEqual(response.status_code, 200, response.content[:200])

    def test_cumulative_tasks_count_unknown_org_is_404_not_a_crash(self):
        response = self.client_for(None).get(
            "/organizations/public/999999/cumulative_tasks_count/"
        )
        self.assertEqual(response.status_code, 404)

    def test_login_is_anonymous_and_ignores_a_stale_token(self):
        client = self.client_for(None)
        client.credentials(HTTP_AUTHORIZATION="JWT stale.token.value")
        for url in (
            "/users/auth/jwt/create",
            f"/users/auth/{self.annotator.id}/login/",
        ):
            response = client.post(
                url,
                {"email": self.annotator.email, "password": PASSWORD},
                format="json",
            )
            self.assertEqual(response.status_code, 200, url)
            self.assertIn("access", response.data)
            self.assertIn("refresh", response.data)

    def test_sign_up_through_an_invite_works_anonymously(self):
        invited = User.objects.create_user(
            email="new@a.test",
            password="x" * 20,
            username="new",
            role=User.ANNOTATOR,
            organization=self.org,
            is_approved=True,
            has_accepted_invite=False,
            invited_by=None,
        )
        Invite.objects.create(
            user=invited, organization=self.org, invite_code="ABCDE12345"
        )
        client = self.client_for(None)
        response = client.patch(
            "/users/invite/ABCDE12345/accept/",
            {"email": "new@a.test", "username": "newbie", "password": PASSWORD},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        invited.refresh_from_db()
        self.assertTrue(invited.has_accepted_invite)
        login = client.post(
            "/users/auth/jwt/create",
            {"email": "new@a.test", "password": PASSWORD},
            format="json",
        )
        self.assertEqual(login.status_code, 200)

    def test_sign_up_failures_do_not_reveal_which_part_was_wrong(self):
        client = self.client_for(None)
        body = {"username": "x", "password": PASSWORD}
        unknown_user = client.patch(
            "/users/invite/WHATEVER00/accept/",
            dict(body, email="ghost@a.test"),
            format="json",
        )
        known_user_wrong_code = client.patch(
            "/users/invite/WHATEVER00/accept/",
            dict(body, email=self.annotator.email),
            format="json",
        )
        self.assertEqual(unknown_user.status_code, known_user_wrong_code.status_code)
        self.assertEqual(unknown_user.data, known_user_wrong_code.data)


class OrganizationPublicRouteTests(SecurityTestCase):
    """C1: nobody can read, change or delete an organisation through the public routes."""

    def test_detail_routes_are_gone_for_every_caller(self):
        for user in (None, self.annotator, self.owner, self.superuser):
            client = self.client_for(user)
            for method in ("get", "put", "patch", "delete", "post"):
                for url in (
                    f"/organizations/public/{self.org.id}/",
                    "/organizations/public/",
                ):
                    response = getattr(client, method)(
                        url, {"title": "pwned"}, format="json"
                    )
                    self.assertNotIn(
                        response.status_code,
                        range(200, 300),
                        f"{method.upper()} {url} as {user}",
                    )
        org = Organization.objects.get(pk=self.org.pk)
        self.assertEqual(org.title, "Org A")

    def test_nothing_leaks_the_creator_email(self):
        self.org.created_by = self.owner
        self.org.save()
        response = self.client_for(None).get(
            f"/organizations/public/{self.org.id}/cumulative_tasks_count/"
        )
        self.assertNotIn(self.owner.email, response.content.decode())


class InviteRouteMatrixTests(SecurityTestCase):
    """C2: invite endpoints need a login and the right role in the right organisation."""

    PENDING = "/users/invite/pending_users/?organisation_id={}"

    def test_pending_users(self):
        pending = User.objects.create_user(
            email="pending@a.test",
            password="x" * 20,
            username="pending",
            organization=self.org,
            is_approved=False,
            invited_by=None,
        )
        url = self.PENDING.format(self.org.id)
        self.assertEqual(self.client_for(None).get(url).status_code, 401)
        for user in (self.annotator, self.reviewer, self.checker, self.manager):
            self.assertEqual(
                self.client_for(user).get(url).status_code, 403, user.email
            )
        response = self.client_for(self.owner).get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn(pending.email, response.content.decode())
        # an owner of another organisation sees nothing of this one
        self.assertEqual(self.client_for(self.other_owner).get(url).status_code, 403)
        self.assertEqual(self.client_for(self.superuser).get(url).status_code, 200)

    def request_user(self, user, **overrides):
        body = {
            "emails": ["candidate@x.test"],
            "organization_id": self.org.id,
            "role": User.ANNOTATOR,
        }
        body.update(overrides)
        return self.client_for(user).post(
            "/users/invite/request_user/", body, format="json"
        )

    def test_request_user_matrix(self):
        self.assertEqual(self.request_user(None).status_code, 401)
        for user in (self.annotator, self.reviewer, self.checker):
            self.assertEqual(self.request_user(user).status_code, 403, user.email)
        self.assertEqual(self.request_user(self.manager).status_code, 201)
        self.assertTrue(
            User.objects.filter(email="candidate@x.test", is_approved=False).exists()
        )

    def test_request_user_cannot_cross_organisations_or_escalate_roles(self):
        response = self.request_user(self.manager, organization_id=self.other_org.id)
        self.assertEqual(response.status_code, 403)
        for role in (User.ORGANIZATION_OWNER, User.ADMIN, 99, "abc"):
            response = self.request_user(self.manager, role=role)
            self.assertEqual(response.status_code, 403, role)
        self.assertFalse(User.objects.filter(email="candidate@x.test").exists())

    def invite(self, user, **overrides):
        body = {
            "emails": ["invitee@x.test"],
            "organization_id": self.org.id,
            "role": User.ANNOTATOR,
        }
        body.update(overrides)
        return self.client_for(user).post(
            "/users/invite/generate/", body, format="json"
        )

    def test_generate_invites_matrix(self):
        self.assertEqual(self.invite(None).status_code, 401)
        for user in (self.annotator, self.reviewer, self.checker, self.manager):
            self.assertEqual(self.invite(user).status_code, 403, user.email)
        self.assertEqual(self.invite(self.owner).status_code, 201)
        # another organisation's owner cannot invite into this organisation
        response = self.invite(self.other_owner, emails=["second@x.test"])
        self.assertEqual(response.status_code, 403)
        self.assertFalse(User.objects.filter(email="second@x.test").exists())
        # nobody below superuser can mint admins
        response = self.invite(self.owner, emails=["third@x.test"], role=User.ADMIN)
        self.assertEqual(response.status_code, 403)

    def test_approve_and_reject_need_the_organisation_owner(self):
        pending = User.objects.create_user(
            email="pending@a.test",
            password="x" * 20,
            username="pending",
            organization=self.org,
            is_approved=False,
            invited_by=None,
        )
        for url, method in (
            (f"/users/invite/approve_user/?userId={pending.id}", "post"),
            (f"/users/invite/reject_user/?userId={pending.id}", "delete"),
        ):
            self.assertEqual(
                getattr(self.client_for(None), method)(url).status_code, 401
            )
            self.assertEqual(
                getattr(self.client_for(self.annotator), method)(url).status_code, 403
            )
        self.assertTrue(User.objects.filter(pk=pending.pk).exists())


class AuthenticatedAreaTests(SecurityTestCase):
    """Logged-in basics still work after the default became IsAuthenticated."""

    def test_profile_and_lists_for_a_logged_in_owner(self):
        client = self.client_for(self.owner)
        self.assertEqual(client.get("/users/account/me/fetch/").status_code, 200)
        self.assertEqual(client.get("/projects/").status_code, 200)
        self.assertEqual(client.get("/workspaces/").status_code, 200)

    def test_analytics_routes_need_a_login(self):
        response = self.client_for(None).post(
            "/users/user_analytics/", {}, format="json"
        )
        self.assertEqual(response.status_code, 401)
