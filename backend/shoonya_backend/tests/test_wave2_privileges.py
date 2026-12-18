"""K1: nobody can raise their own or anyone's role, or become a superuser, through the API."""
from users.models import User

from .helpers import TenantTestCase

SELF_UPDATE = "/users/account/update/"


def edit_url(user):
    return f"/users/account/{user.id}/edit_user_details/"


class SelfServiceCannotEscalateTests(TenantTestCase):
    def test_self_update_ignores_role_active_and_organization(self):
        client = self.client_for(self.annotator)
        response = client.patch(
            SELF_UPDATE,
            {
                "role": User.ADMIN,
                "is_active": False,
                "organization": self.other_org.id,
                "is_superuser": True,
                "is_staff": True,
                "is_approved": False,
                "first_name": "Renamed",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.annotator.refresh_from_db()
        self.assertEqual(self.annotator.role, User.ANNOTATOR)
        self.assertTrue(self.annotator.is_active)
        self.assertEqual(self.annotator.organization_id, self.org.id)
        self.assertFalse(self.annotator.is_superuser or self.annotator.is_staff)
        self.assertTrue(self.annotator.is_approved)
        self.assertEqual(
            self.annotator.first_name, "Renamed"
        )  # normal fields still work

    def test_the_two_step_chain_from_the_review_is_closed(self):
        client = self.client_for(self.annotator)
        client.patch(SELF_UPDATE, {"role": User.ORGANIZATION_OWNER}, format="json")
        response = client.patch(
            edit_url(self.annotator),
            {"role": User.ADMIN, "is_active": True},
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        self.annotator.refresh_from_db()
        self.assertEqual(self.annotator.role, User.ANNOTATOR)
        self.assertFalse(self.annotator.is_superuser)

    def test_normal_profile_fields_the_frontend_sends_still_save(self):
        body = {
            "username": "newname",
            "first_name": "A",
            "last_name": "B",
            "languages": ["Bengali"],
            "phone": "123",
            "availability_status": 1,
            "participation_type": 1,
        }
        for user in (self.annotator, self.reviewer, self.manager, self.owner):
            response = self.client_for(user).patch(SELF_UPDATE, body, format="json")
            self.assertEqual(response.status_code, 200, user.email)
            user.refresh_from_db()
            self.assertEqual(user.username, "newname")


class EditUserDetailsTests(TenantTestCase):
    def edit(self, caller, target, **body):
        return self.client_for(caller).patch(edit_url(target), body, format="json")

    def test_only_owners_and_admins_may_edit_anyone(self):
        for caller in (self.annotator, self.reviewer, self.checker, self.manager):
            response = self.edit(
                caller, self.outsider, role=User.REVIEWER, is_active=True
            )
            self.assertEqual(response.status_code, 403, caller.email)
        self.assertEqual(
            self.client_for(None).patch(edit_url(self.outsider), {}).status_code, 401
        )
        self.outsider.refresh_from_db()
        self.assertEqual(self.outsider.role, User.ANNOTATOR)

    def test_owner_can_change_a_role_up_to_owner_in_their_own_organisation(self):
        response = self.edit(
            self.owner, self.outsider, role=User.REVIEWER, is_active=True
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.outsider.refresh_from_db()
        self.assertEqual(self.outsider.role, User.REVIEWER)
        response = self.edit(
            self.owner, self.outsider, role=User.ORGANIZATION_OWNER, is_active=True
        )
        self.assertEqual(response.status_code, 200)
        self.outsider.refresh_from_db()
        self.assertEqual(self.outsider.role, User.ORGANIZATION_OWNER)
        self.assertFalse(self.outsider.is_superuser)

    def test_nobody_below_a_superuser_can_grant_admin(self):
        for caller in (self.owner, self.admin_a):
            response = self.edit(caller, self.outsider, role=User.ADMIN, is_active=True)
            self.assertEqual(response.status_code, 403, caller.email)
        self.outsider.refresh_from_db()
        self.assertEqual(self.outsider.role, User.ANNOTATOR)
        self.assertFalse(self.outsider.is_superuser)

    def test_an_owner_cannot_touch_people_above_them_or_in_other_organisations(self):
        # an Admin-role user and a superuser in the same organisation
        for target in (self.admin_a, self.superuser):
            before = (target.role, target.is_active, target.is_superuser)
            response = self.edit(
                self.owner, target, role=User.ANNOTATOR, is_active=False
            )
            self.assertEqual(response.status_code, 403, target.email)
            target.refresh_from_db()
            self.assertEqual(
                (target.role, target.is_active, target.is_superuser), before
            )
        # another organisation: the user does not exist for this owner
        response = self.edit(
            self.other_owner, self.outsider, role=User.ADMIN, is_active=True
        )
        self.assertEqual(response.status_code, 404)
        self.outsider.refresh_from_db()
        self.assertEqual(
            (self.outsider.role, self.outsider.is_superuser), (User.ANNOTATOR, False)
        )

    def test_a_superuser_may_grant_admin_but_that_does_not_make_a_superuser(self):
        response = self.edit(
            self.superuser, self.outsider, role=User.ADMIN, is_active=True
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.outsider.refresh_from_db()
        self.assertEqual(self.outsider.role, User.ADMIN)
        self.assertFalse(self.outsider.is_superuser)
        self.assertFalse(self.outsider.is_staff)

    def test_invalid_roles_and_missing_fields_do_not_crash(self):
        for role in ("abc", 0, 99, None):
            response = self.edit(self.owner, self.outsider, role=role, is_active=True)
            self.assertIn(response.status_code, (400, 403), role)
        # no role in the body at all used to be a KeyError (500)
        response = self.edit(self.owner, self.outsider, first_name="x")
        self.assertEqual(response.status_code, 200)

    def test_user_cannot_change_own_organisation_through_the_edit_route(self):
        """The body names the other organisation by id (the old test sent a dict, which fails validation
        whatever the code does); the user must stay where they are and the request must not move them."""
        for value in (self.other_org.id, str(self.other_org.id), {"id": self.other_org.id}):
            response = self.edit(
                self.owner,
                self.outsider,
                role=User.ANNOTATOR,
                is_active=True,
                organization=value,
                first_name="renamed",
            )
            self.assertEqual(response.status_code, 200, (value, response.content))
            self.outsider.refresh_from_db()
            self.assertEqual(self.outsider.organization_id, self.org.id)
            self.assertEqual(self.outsider.first_name, "renamed")  # the allowed fields did save


class AdminRoleIsNotGlobalTests(TenantTestCase):
    def test_admin_role_cannot_reach_another_organisations_project(self):
        admin = self.client_for(self.admin_a)
        for method, url in (
            ("get", f"/projects/{self.project_b.id}/"),
            ("post", f"/projects/{self.project_b.id}/archive/"),
            ("patch", f"/projects/{self.project_b.id}/"),
            ("delete", f"/projects/{self.project_b.id}/"),
        ):
            response = getattr(admin, method)(url, {}, format="json")
            self.assertIn(response.status_code, (403, 404), f"{method} {url}")
        self.project_b.refresh_from_db()
        self.assertFalse(self.project_b.is_archived)

    def test_admin_role_works_inside_its_own_organisation(self):
        response = self.client_for(self.admin_a).get(f"/projects/{self.project_a.id}/")
        self.assertEqual(response.status_code, 200)

    def test_user_listing_is_limited_to_the_callers_organisation(self):
        for caller in (self.owner, self.admin_a):
            response = self.client_for(caller).get("/users/account/user_details/")
            self.assertEqual(response.status_code, 200)
            emails = {u["email"] for u in response.json()}
            self.assertIn(self.annotator.email, emails)
            self.assertNotIn(self.annotator_b.email, emails)
            self.assertNotIn(self.other_owner.email, emails)
        self.assertEqual(
            self.client_for(self.annotator)
            .get("/users/account/user_details/")
            .status_code,
            403,
        )
