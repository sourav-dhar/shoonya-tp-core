"""The Admin role cannot demote, deactivate or reactivate an Organisation Owner; only an owner or a superuser can.

``edit_user_details`` is the one route that changes another person's role or active flag. It is called here by every
role of the organisation, by every role of another organisation and anonymously. The other routes that act on a person
(workspace removal, mail switch, rejecting a request) are called by the Admin role against an owner as well.
"""

from users.models import User

from .test_owner_role_grant import OwnerRoleTestCase

OWNER = User.ORGANIZATION_OWNER
ROLES_BELOW_OWNER = (
    User.ANNOTATOR,
    User.REVIEWER,
    User.SUPER_CHECKER,
    User.WORKSPACE_MANAGER,
)


class OwnerStandingTestCase(OwnerRoleTestCase):
    def setUp(self):
        super().setUp()
        self.target = self.make_user("owner2@a.test", OWNER)
        self.ws_a.managers.add(self.target)
        self.ws_a.members.add(self.target)

    def reset(self, is_active=True):
        User.objects.filter(pk=self.target.pk).update(
            role=OWNER, is_active=is_active, first_name=""
        )
        self.target.refresh_from_db()
        self.ws_a.managers.add(self.target)
        self.ws_a.members.add(self.target)
        self.ws_a.frozen_users.remove(self.target)

    def standing(self):
        user = User.objects.get(pk=self.target.pk)
        return (
            user.role,
            user.is_active,
            user.first_name,
            self.ws_a.managers.filter(pk=user.pk).exists(),
            self.ws_a.frozen_users.filter(pk=user.pk).exists(),
        )

    def changes(self):
        """(name, active before, request body)"""
        for role in ROLES_BELOW_OWNER:
            yield "demote to %d" % role, True, {"role": role, "is_active": True}
        yield "demote without is_active", True, {"role": User.ANNOTATOR}
        yield "deactivate", True, {"role": OWNER, "is_active": False}
        yield "deactivate without role", True, {"is_active": False}
        yield "reactivate", False, {"role": OWNER, "is_active": True}


class AdminAgainstOwnerTests(OwnerStandingTestCase):
    def test_an_admin_can_neither_demote_deactivate_nor_reactivate_an_owner(self):
        for name, active, body in self.changes():
            with self.subTest(change=name):
                self.reset(is_active=active)
                before = self.standing()
                response = self.edit(
                    self.admin_a, self.target, first_name="Changed", **body
                )
                self.assertEqual(response.status_code, 403, response.content)
                self.assertIn("Organisation Owner", response.json()["message"])
                self.assertEqual(self.standing(), before)

    def test_an_owner_and_a_superuser_still_can(self):
        for caller in (self.owner, self.superuser):
            for name, active, body in self.changes():
                with self.subTest(caller=caller.email, change=name):
                    self.reset(is_active=active)
                    response = self.edit(caller, self.target, **body)
                    self.assertEqual(response.status_code, 200, response.content)
                    user = User.objects.get(pk=self.target.pk)
                    self.assertEqual(user.role, body.get("role", OWNER))
                    self.assertEqual(user.is_active, body.get("is_active", active))

    def test_nobody_else_can(self):
        callers = (
            self.annotator,
            self.reviewer,
            self.checker,
            self.manager,
        ) + self.people_of_b()
        for name, active, body in self.changes():
            self.reset(is_active=active)
            before = self.standing()
            for caller in callers:
                with self.subTest(caller=caller.email, change=name):
                    response = self.edit(caller, self.target, **body)
                    self.assertIn(response.status_code, (403, 404))
                    self.assertEqual(self.standing(), before)
            with self.subTest(caller="anonymous", change=name):
                response = self.edit(None, self.target, **body)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(self.standing(), before)

    def test_no_spelling_of_inactive_gets_past_an_admin(self):
        values = ("false", "False", "FALSE", "f", "no", "off", "n", "0", 0, 0.0)
        odd = (None, "", "nope", [], {}, [False])
        for fmt in ("json", "multipart"):
            for value in values + (odd if fmt == "json" else ("", "nope")):
                with self.subTest(fmt=fmt, value=value):
                    self.reset()
                    before = self.standing()
                    response = self.edit(
                        self.admin_a, self.target, fmt=fmt, is_active=value
                    )
                    self.assertLess(response.status_code, 500, response.content)
                    self.assertEqual(self.standing(), before)

    def test_no_spelling_of_a_lower_role_gets_past_an_admin(self):
        for value in (
            "1",
            " 1 ",
            "01",
            "+1",
            "１",
            1.0,
            1.9,
            True,
            [1],
            [5, 1],
            "",
            None,
        ):
            with self.subTest(value=value):
                self.reset()
                response = self.edit(self.admin_a, self.target, role=value)
                self.assertLess(response.status_code, 500, response.content)
                self.assertEqual(self.role_of(self.target), OWNER)

    def test_an_admin_still_edits_the_rest_of_an_owners_record(self):
        for active in (True, False):
            for body in (
                {"role": OWNER, "is_active": active},
                {"role": str(OWNER)},
                {"is_active": active},
                {},
            ):
                with self.subTest(active=active, body=body):
                    self.reset(is_active=active)
                    response = self.edit(
                        self.admin_a, self.target, first_name="Changed", **body
                    )
                    self.assertEqual(response.status_code, 200, response.content)
                    self.assertEqual(
                        self.standing(), (OWNER, active, "Changed", True, False)
                    )

    def test_an_admin_still_demotes_deactivates_and_reactivates_everybody_below(self):
        for before in ROLES_BELOW_OWNER:
            with self.subTest(before=before):
                self.set_role(self.outsider, before)
                for body in ({"is_active": False}, {"is_active": True}, {"role": 1}):
                    response = self.edit(self.admin_a, self.outsider, **body)
                    self.assertEqual(response.status_code, 200, response.content)
                    self.outsider.refresh_from_db()
                    for field, value in body.items():
                        self.assertEqual(getattr(self.outsider, field), value)

    def test_the_other_routes_that_act_on_a_person_refuse_an_admin(self):
        self.reset()
        before = self.standing()
        base = f"/workspaces/{self.ws_a.id}"
        calls = (
            (f"{base}/unassign_manager/", {"ids": [self.target.id]}),
            (f"{base}/removemembers/", {"user_id": self.target.id}),
            (f"{base}/remove_frozen_user/", {"user_id": self.target.id}),
            (
                "/users/account/enable_email/",
                {"user_id": self.target.id, "enable_mail": False},
            ),
        )
        for url, body in calls:
            with self.subTest(url=url):
                response = self.client_for(self.admin_a).post(url, body, format="json")
                self.assertEqual(response.status_code, 403, response.content)
                self.assertEqual(self.standing(), before)
        User.objects.filter(pk=self.target.pk).update(is_approved=False)
        client = self.client_for(self.admin_a)
        response = client.delete(f"/users/invite/reject_user/?userId={self.target.id}")
        self.assertEqual(response.status_code, 403, response.content)
        self.assertTrue(User.objects.filter(pk=self.target.pk).exists())
