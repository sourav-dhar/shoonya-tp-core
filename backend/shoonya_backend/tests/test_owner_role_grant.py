"""Only the organisation's owner or a superuser may make somebody an Organisation Owner.

Every route that writes ``User.role`` (or could: sign-up, own profile, approval of a requested user, the organisation
record) is called here by every role of the organisation, by the same roles of another organisation and anonymously.
The Admin role keeps everything else it could do, including editing the people who already are owners.
"""

from organizations.models import Invite
from users.models import User

from .helpers import TenantTestCase

OWNER = User.ORGANIZATION_OWNER
NOT_ALLOWED = {"message": "You cannot assign that role."}
ROLES_BELOW_OWNER = (
    User.ANNOTATOR,
    User.REVIEWER,
    User.SUPER_CHECKER,
    User.WORKSPACE_MANAGER,
)


def edit_url(user):
    return f"/users/account/{user.pk}/edit_user_details/"


class OwnerRoleTestCase(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.admin_b = self.make_user("admin@b.test", User.ADMIN, org=self.other_org)
        self.checker_b = self.make_user(
            "checker@b.test", User.SUPER_CHECKER, org=self.other_org
        )

    def people_of_a(self):
        return (
            self.annotator,
            self.reviewer,
            self.checker,
            self.manager,
            self.owner,
            self.admin_a,
        )

    def people_of_b(self):
        return (
            self.annotator_b,
            self.reviewer_b,
            self.checker_b,
            self.manager_b,
            self.other_owner,
            self.admin_b,
        )

    def role_of(self, user):
        return User.objects.values_list("role", flat=True).get(pk=user.pk)

    def set_role(self, user, role):
        User.objects.filter(pk=user.pk).update(role=role)
        user.refresh_from_db()

    def edit(self, caller, target, fmt="json", **body):
        return self.client_for(caller).patch(edit_url(target), body, format=fmt)


class EditUserDetailsGrantTests(OwnerRoleTestCase):
    def test_who_may_make_a_colleague_an_owner(self):
        expected = {
            self.annotator: 403,
            self.reviewer: 403,
            self.checker: 403,
            self.manager: 403,
            self.admin_a: 403,
            self.owner: 200,
            self.superuser: 200,
        }
        for caller, status in expected.items():
            with self.subTest(caller=caller.email):
                self.set_role(self.outsider, User.ANNOTATOR)
                response = self.edit(caller, self.outsider, role=OWNER, is_active=True)
                self.assertEqual(response.status_code, status, response.content)
                self.assertEqual(
                    self.role_of(self.outsider),
                    OWNER if status == 200 else User.ANNOTATOR,
                )
        self.set_role(self.outsider, User.ANNOTATOR)
        self.assertEqual(self.edit(None, self.outsider, role=OWNER).status_code, 401)
        self.assertEqual(self.role_of(self.outsider), User.ANNOTATOR)

    def test_an_admin_cannot_promote_anybody_of_any_lower_role(self):
        for before in ROLES_BELOW_OWNER:
            with self.subTest(before=before):
                self.set_role(self.outsider, before)
                response = self.edit(
                    self.admin_a, self.outsider, role=OWNER, is_active=True
                )
                self.assertEqual(response.status_code, 403, response.content)
                self.assertEqual(response.json(), NOT_ALLOWED)
                self.assertEqual(self.role_of(self.outsider), before)

    def test_a_refused_promotion_changes_nothing_else_either(self):
        response = self.edit(
            self.admin_a,
            self.outsider,
            role=OWNER,
            is_active=False,
            first_name="Changed",
        )
        self.assertEqual(response.status_code, 403, response.content)
        self.outsider.refresh_from_db()
        self.assertEqual(
            (self.outsider.role, self.outsider.is_active, self.outsider.first_name),
            (User.ANNOTATOR, True, ""),
        )

    def test_no_spelling_of_the_owner_role_gets_past_an_admin(self):
        for fmt in ("json", "multipart"):
            for value in ("5", " 5 ", "05", "+5", "５", "5.0", 5.0, 5.9, [5], [1, 5]):
                with self.subTest(fmt=fmt, value=value):
                    self.set_role(self.outsider, User.ANNOTATOR)
                    self.edit(self.admin_a, self.outsider, fmt=fmt, role=value)
                    self.assertEqual(self.role_of(self.outsider), User.ANNOTATOR)

    def test_nobody_of_another_organisation_can(self):
        for caller in self.people_of_b():
            with self.subTest(caller=caller.email):
                response = self.edit(caller, self.outsider, role=OWNER, is_active=True)
                self.assertIn(response.status_code, (403, 404))
                self.assertEqual(self.role_of(self.outsider), User.ANNOTATOR)
        for caller in self.people_of_a():
            with self.subTest(caller=caller.email):
                response = self.edit(
                    caller, self.annotator_b, role=OWNER, is_active=True
                )
                self.assertIn(response.status_code, (403, 404))
                self.assertEqual(self.role_of(self.annotator_b), User.ANNOTATOR)

    def test_in_the_other_organisation_the_same_rule_holds(self):
        response = self.edit(self.admin_b, self.annotator_b, role=OWNER, is_active=True)
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(self.role_of(self.annotator_b), User.ANNOTATOR)
        response = self.edit(
            self.other_owner, self.annotator_b, role=OWNER, is_active=True
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.role_of(self.annotator_b), OWNER)

    def test_an_admin_cannot_promote_themselves(self):
        response = self.edit(self.admin_a, self.admin_a, role=OWNER, is_active=True)
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(self.role_of(self.admin_a), User.ADMIN)

    def test_a_superuser_with_the_admin_role_may(self):
        self.set_role(self.superuser, User.ADMIN)
        response = self.edit(self.superuser, self.outsider, role=OWNER, is_active=True)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.role_of(self.outsider), OWNER)


class AdminKeepsTheRestTests(OwnerRoleTestCase):
    """What the Admin role could do before and still can."""

    def test_an_admin_still_gives_every_role_below_owner(self):
        for role in ROLES_BELOW_OWNER:
            with self.subTest(role=role):
                response = self.edit(
                    self.admin_a, self.outsider, role=role, is_active=True
                )
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(self.role_of(self.outsider), role)

    def test_an_admin_still_edits_an_owner_when_the_form_sends_the_role_back(self):
        # the frontend sends the whole form, with the role the person already has, on every save
        for body in ({"role": OWNER}, {"role": str(OWNER)}, {}):
            with self.subTest(body=body):
                User.objects.filter(pk=self.owner.pk).update(first_name="")
                response = self.edit(
                    self.admin_a,
                    self.owner,
                    first_name="Renamed",
                    is_active=True,
                    **body,
                )
                self.assertEqual(response.status_code, 200, response.content)
                self.owner.refresh_from_db()
                self.assertEqual(
                    (self.owner.role, self.owner.first_name), (OWNER, "Renamed")
                )

    def test_unchanged_an_admin_may_still_demote_and_deactivate_an_owner(self):
        # reported to the owner of the fork, deliberately not changed here
        response = self.edit(
            self.admin_a, self.owner, role=User.ANNOTATOR, is_active=True
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.role_of(self.owner), User.ANNOTATOR)
        # but cannot hand the role back
        response = self.edit(self.admin_a, self.owner, role=OWNER, is_active=True)
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(self.role_of(self.owner), User.ANNOTATOR)

        response = self.edit(self.admin_a, self.other_manager, is_active=False)
        self.assertEqual(response.status_code, 200, response.content)
        self.set_role(self.owner, OWNER)
        response = self.edit(self.admin_a, self.owner, is_active=False)
        self.assertEqual(response.status_code, 200, response.content)
        self.owner.refresh_from_db()
        self.assertEqual((self.owner.role, self.owner.is_active), (OWNER, False))

    def test_unchanged_admins_and_superusers_stay_out_of_an_admins_reach(self):
        second_admin = self.make_user("admin2@a.test", User.ADMIN)
        for target in (second_admin, self.admin_a):
            with self.subTest(target=target.email):
                response = self.edit(
                    self.admin_a, target, role=User.ANNOTATOR, is_active=True
                )
                self.assertEqual(response.status_code, 403, response.content)
                self.assertEqual(self.role_of(target), User.ADMIN)
        response = self.edit(
            self.admin_a, self.superuser, role=User.ANNOTATOR, is_active=True
        )
        self.assertEqual(response.status_code, 403, response.content)


class InviteAndRequestGrantTests(OwnerRoleTestCase):
    def invite(self, caller, organization, email, role=OWNER, route="generate"):
        return self.client_for(caller).post(
            f"/users/invite/{route}/",
            {"emails": [email], "organization_id": organization.pk, "role": role},
            format="json",
        )

    def test_who_may_invite_or_request_an_owner(self):
        # (route, caller) -> allowed
        allowed = {
            "generate": (self.owner, self.superuser),
            "request_user": (self.owner, self.superuser),
        }
        n = 0
        for route, may in allowed.items():
            for caller in self.people_of_a() + (self.superuser,):
                with self.subTest(route=route, caller=caller.email):
                    n += 1
                    email = f"new{n}@a.test"
                    response = self.invite(caller, self.org, email, route=route)
                    created = User.objects.filter(email=email)
                    if caller in may:
                        self.assertEqual(response.status_code, 201, response.content)
                        self.assertEqual(created.get().role, OWNER)
                    else:
                        self.assertEqual(response.status_code, 403, response.content)
                        self.assertFalse(created.exists())
            with self.subTest(route=route, caller="anonymous"):
                self.assertEqual(
                    self.invite(None, self.org, "anon@a.test", route=route).status_code,
                    401,
                )
                self.assertFalse(User.objects.filter(email="anon@a.test").exists())

    def test_nobody_of_another_organisation_can_invite_or_request_an_owner(self):
        for route in ("generate", "request_user"):
            for caller in self.people_of_b():
                with self.subTest(route=route, caller=caller.email):
                    response = self.invite(
                        caller, self.org, "cross@a.test", route=route
                    )
                    self.assertEqual(response.status_code, 403, response.content)
                    self.assertFalse(User.objects.filter(email="cross@a.test").exists())

    def test_an_admin_cannot_promote_a_requested_user_before_the_owner_approves_them(
        self,
    ):
        response = self.invite(
            self.manager, self.org, "asked@a.test", User.ANNOTATOR, route="request_user"
        )
        self.assertEqual(response.status_code, 201, response.content)
        asked = User.objects.get(email="asked@a.test")
        response = self.edit(self.admin_a, asked, role=OWNER)
        self.assertEqual(response.status_code, 403, response.content)
        response = self.client_for(self.admin_a).post(
            f"/users/invite/approve_user/?userId={asked.pk}"
        )
        self.assertEqual(response.status_code, 403, response.content)
        response = self.client_for(self.owner).post(
            f"/users/invite/approve_user/?userId={asked.pk}",
            {"role": OWNER},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.role_of(asked), User.ANNOTATOR)

    def test_signing_up_takes_no_role_from_the_invitee(self):
        response = self.invite(self.owner, self.org, "invitee@a.test", User.ANNOTATOR)
        self.assertEqual(response.status_code, 201, response.content)
        invitee = User.objects.get(email="invitee@a.test")
        code = Invite.objects.get(user=invitee).invite_code
        response = self.client_for(None).patch(
            f"/users/invite/{code}/accept/",
            {
                "email": invitee.email,
                "username": "invitee",
                "password": "Another-Horse-9!",
                "role": OWNER,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.role_of(invitee), User.ANNOTATOR)


class OtherWritesTests(OwnerRoleTestCase):
    def test_nobody_gives_themselves_the_role_through_their_own_profile(self):
        for caller in self.people_of_a() + self.people_of_b():
            with self.subTest(caller=caller.email):
                before = self.role_of(caller)
                self.client_for(caller).patch(
                    "/users/account/update/", {"role": OWNER}, format="json"
                )
                self.assertEqual(self.role_of(caller), before)

    def test_the_owner_field_of_the_organisation_cannot_be_written(self):
        self.org.created_by = self.owner
        self.org.save()
        url = f"/organizations/{self.org.pk}/"
        for caller in self.people_of_a() + (self.superuser,) + self.people_of_b():
            for method in ("patch", "put"):
                with self.subTest(caller=caller.email, method=method):
                    getattr(self.client_for(caller), method)(
                        url,
                        {"title": "Org A", "created_by": self.admin_a.pk},
                        format="json",
                    )
                    self.org.refresh_from_db()
                    self.assertEqual(self.org.created_by_id, self.owner.pk)
        response = self.client_for(self.admin_a).patch(
            url, {"created_by": self.admin_a.pk}, format="json"
        )
        self.assertEqual(response.status_code, 403, response.content)
