"""Wave 7, I-3 and the second item of M-5.

I-3: the organisation record nests its creator (``created_by``) with e-mail address and role. It is part of every
profile (``/users/account/me/fetch/`` runs on every page load) and of ``/organizations/`` and ``/organizations/<id>/``,
so every member of the organisation got the e-mail address of whoever created it (the platform operator, on a
hosted installation). Everybody except the organisation's owner, an Admin and a superuser gets ``{id, username}`` now.

M-5 (second item): the ``created_by`` of a project or a workspace carried the creator's phone number, pending e-mail
address and role to a workspace manager who has nothing to do with the creator. It follows ``can_view_contact_details``
now (the person themselves, a superuser, owner/Admin, or a manager of a workspace the creator belongs to)."""
from users.models import User

from .helpers import TenantTestCase

OPERATOR_MAIL = "root@a.test"
OWNER_PHONE = "7777700000"
OWNER_PENDING = "pending-owner@a.test"
SLIM_CREATOR = {"id", "username"}
SLIM_PERSON = {"id", "username", "first_name", "last_name"}


def find_all(data, key):
    """Every value stored under ``key`` anywhere in a JSON structure."""
    found = []
    if isinstance(data, dict):
        for k, v in data.items():
            if k == key:
                found.append(v)
            found.extend(find_all(v, key))
    elif isinstance(data, list):
        for v in data:
            found.extend(find_all(v, key))
    return found


class OrgCreatorBase(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.org.created_by = self.superuser  # the platform operator created the organisation
        self.org.save()
        self.other_org.created_by = self.other_owner
        self.other_org.save()


class OrganisationCreatorIsSlimForMembers(OrgCreatorBase):
    def creators(self, response):
        self.assertEqual(response.status_code, 200, response.content[:200])
        return find_all(response.json(), "created_by")

    def test_me_fetch_nests_only_id_and_user_name_for_members(self):
        for user in (self.annotator, self.reviewer, self.checker, self.manager, self.outsider, self.other_manager):
            r = self.client_for(user).get("/users/account/me/fetch/")
            creators = self.creators(r)
            self.assertEqual(creators, [{"id": self.superuser.id, "username": "root"}], user.email)
            self.assertNotIn(OPERATOR_MAIL, r.content.decode(), user.email)

    def test_the_organisation_routes_give_members_the_slim_creator(self):
        for user in (self.annotator, self.reviewer, self.checker, self.manager):
            c = self.client_for(user)
            for url in (f"/organizations/{self.org.id}/", "/organizations/"):
                r = c.get(url)
                self.assertEqual(r.status_code, 200, url)
                creators = self.creators(r)
                self.assertTrue(creators, url)
                for creator in creators:
                    self.assertEqual(set(creator), SLIM_CREATOR, f"{user.email} {url}")
                self.assertNotIn(OPERATOR_MAIL, r.content.decode(), f"{user.email} {url}")

    def test_full_profiles_of_other_people_do_not_carry_the_creator_either(self):
        # the manager reads a member's full profile (allowed), the organisation inside it is slim
        r = self.client_for(self.manager).get(f"/users/account/{self.annotator.id}/fetch/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["email"], "annotator@a.test")
        self.assertEqual(self.creators(r), [{"id": self.superuser.id, "username": "root"}])
        # and the organisation nested in a project's member records
        r = self.client_for(self.manager).get(f"/projects/{self.project_a.id}/")
        for creator in [c for c in find_all(r.json(), "created_by") if isinstance(c, dict) and "organization" in c]:
            self.assertEqual(set(creator["organization"]["created_by"]), SLIM_CREATOR)

    def test_the_frontend_still_finds_the_name(self):
        data = self.client_for(self.annotator).get("/users/account/me/fetch/").json()
        self.assertEqual(data["organization"]["created_by"]["username"], "root")
        self.assertEqual(data["organization"]["title"], "Org A")

    def test_an_organisation_without_a_creator_gives_null(self):
        self.org.created_by = None
        self.org.save()
        data = self.client_for(self.annotator).get("/users/account/me/fetch/").json()
        self.assertIsNone(data["organization"]["created_by"])

    def test_other_organisations_creator_never_appears(self):
        r = self.client_for(self.annotator).get("/organizations/")
        self.assertNotIn("owner@b.test", r.content.decode())
        self.assertEqual(self.client_for(self.annotator).get(f"/organizations/{self.other_org.id}/").status_code, 404)


class OrganisationCreatorIsFullForTheOwnerAdminAndSuperuser(OrgCreatorBase):
    def test_owner_admin_and_superuser_keep_the_full_record(self):
        for user in (self.owner, self.admin_a, self.superuser):
            r = self.client_for(user).get("/users/account/me/fetch/")
            self.assertEqual(r.status_code, 200, user.email)
            creator = r.json()["organization"]["created_by"]
            self.assertEqual(creator["email"], OPERATOR_MAIL, user.email)
            self.assertIn("role", creator, user.email)
            r = self.client_for(user).get(f"/organizations/{self.org.id}/")
            self.assertEqual(r.json()["created_by"]["email"], OPERATOR_MAIL, user.email)

    def test_the_owner_of_another_organisation_sees_their_own_creator_only(self):
        r = self.client_for(self.other_owner).get(f"/organizations/{self.other_org.id}/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["created_by"]["email"], "owner@b.test")
        self.assertEqual(self.client_for(self.other_owner).get(f"/organizations/{self.org.id}/").status_code, 404)

    def test_the_serializer_itself_checks_the_organisation(self):
        # defence in depth: no route puts another organisation's record in front of an owner, but a serializer that is
        # handed one must not give its creator away (the owner role alone is not enough)
        from types import SimpleNamespace

        from organizations.serializers import OrganizationSerializer

        for who, expected in ((self.other_owner, SLIM_CREATOR), (self.owner, {"id", "username", "email", "first_name",
                                                                              "last_name", "role"})):
            data = OrganizationSerializer(self.org, context={"request": SimpleNamespace(user=who)}).data
            self.assertEqual(set(data["created_by"]), expected, who.email)
        self.assertEqual(set(OrganizationSerializer(self.org).data["created_by"]), SLIM_CREATOR)  # no request

    def test_a_demoted_owner_gets_the_slim_record(self):
        demoted = self.make_user("demoted@a.test", User.ANNOTATOR)
        r = self.client_for(demoted).get("/users/account/me/fetch/")
        self.assertEqual(set(r.json()["organization"]["created_by"]), SLIM_CREATOR)


class ProjectAndWorkspaceCreator(TenantTestCase):
    """The creator of project A and workspace A is the owner; the manager of workspace A is unrelated to them."""

    def setUp(self):
        super().setUp()
        self.owner.phone = OWNER_PHONE
        self.owner.unverified_email = OWNER_PENDING
        self.owner.save()

    def creator_texts(self, response):
        self.assertEqual(response.status_code, 200, response.content[:200])
        return response.content.decode()

    def assertCreatorSlim(self, response, who, key="created_by"):
        data = response.json()
        creators = [c for c in find_all(data, key) if isinstance(c, dict) and c.get("id") == self.owner.id]
        self.assertTrue(creators, who)
        for creator in creators:
            self.assertEqual(set(creator), SLIM_PERSON, who)
        text = response.content.decode()
        for secret in (OWNER_PHONE, OWNER_PENDING, "owner@a.test"):
            self.assertNotIn(secret, text, f"{who}: {secret}")

    def test_an_unrelated_workspace_manager_gets_the_slim_creator_on_every_project_route(self):
        c = self.client_for(self.manager)
        for url in (
            f"/projects/{self.project_a.id}/",
            "/projects/",
            "/projects/projects_list/optimized/",
            f"/workspaces/{self.ws_a.id}/projects/",
        ):
            r = c.get(url)
            self.assertEqual(r.status_code, 200, url)
            text = r.content.decode()
            for secret in (OWNER_PHONE, OWNER_PENDING, "owner@a.test"):
                self.assertNotIn(secret, text, f"{url}: {secret}")

    def test_the_project_record_still_names_the_creator(self):
        data = self.client_for(self.manager).get(f"/projects/{self.project_a.id}/").json()
        self.assertEqual(set(data["created_by"]), SLIM_PERSON)
        self.assertEqual(data["created_by"]["username"], "owner")

    def test_the_manager_who_created_the_project_sees_themselves_in_full(self):
        self.project_a.created_by = self.manager
        self.project_a.save()
        data = self.client_for(self.manager).get(f"/projects/{self.project_a.id}/").json()
        self.assertEqual(data["created_by"]["email"], "manager@a.test")

    def test_a_creator_who_works_in_the_managers_workspace_is_shown_in_full(self):
        self.project_a.created_by = self.annotator  # a member of workspace A
        self.project_a.save()
        data = self.client_for(self.manager).get(f"/projects/{self.project_a.id}/").json()
        self.assertEqual(data["created_by"]["email"], "annotator@a.test")

    def test_owner_admin_and_superuser_get_the_full_creator(self):
        for user in (self.owner, self.admin_a, self.superuser):
            data = self.client_for(user).get(f"/projects/{self.project_a.id}/").json()
            self.assertEqual(data["created_by"]["email"], "owner@a.test", user.email)
            self.assertEqual(data["created_by"]["phone"], OWNER_PHONE, user.email)

    def test_members_get_the_slim_creator_as_before(self):
        for user in (self.annotator, self.reviewer, self.checker):
            self.assertCreatorSlim(self.client_for(user).get(f"/projects/{self.project_a.id}/"), user.email)

    def test_the_workspace_creator_is_slim_for_an_unrelated_manager(self):
        c = self.client_for(self.manager)
        for url in (f"/workspaces/{self.ws_a.id}/", "/workspaces/"):
            r = c.get(url)
            self.assertEqual(r.status_code, 200, url)
            self.assertCreatorSlim(r, url)

    def test_the_workspace_creator_is_full_for_owner_and_superuser(self):
        # (the Admin role does not reach /workspaces/<id>/ at all: 403, as before)
        for user in (self.owner, self.superuser):
            r = self.client_for(user).get(f"/workspaces/{self.ws_a.id}/")
            self.assertEqual(r.status_code, 200, user.email)
            self.assertEqual(r.json()["created_by"]["phone"], OWNER_PHONE, user.email)

    def test_the_managers_and_members_of_the_workspace_stay_full_for_its_manager(self):
        data = self.client_for(self.manager).get(f"/workspaces/{self.ws_a.id}/").json()
        self.assertEqual(data["managers"][0]["email"], "manager@a.test")

    def test_a_workspace_the_manager_created_shows_them_in_full(self):
        self.ws_a.created_by = self.manager
        self.ws_a.save()
        data = self.client_for(self.manager).get(f"/workspaces/{self.ws_a.id}/").json()
        self.assertEqual(data["created_by"]["email"], "manager@a.test")

    def test_a_manager_of_another_workspace_does_not_see_the_workspace(self):
        self.assertEqual(self.client_for(self.other_manager).get(f"/workspaces/{self.ws_a.id}/").status_code, 403)


class OrganisationUserListIsDocumented(TenantTestCase):
    """M-5, first item: ``GET /organizations/<id>/users/`` gives every workspace manager of the organisation the e-mail
    address and role of every person in it (also people of workspaces they do not manage). The add-member dialogs, the
    Members tab and the Invites tab of the frontend need exactly these fields (e-mail to pick a person, role to offer only
    people who may be a reviewer or super checker, the accepted-invite flag), so the route stays and what it returns is
    pinned here, and documented in the runbook. No phone number, pending e-mail or active flag."""

    FIELDS = {"id", "username", "email", "first_name", "last_name", "role", "has_accepted_invite"}

    def setUp(self):
        super().setUp()
        self.annotator.phone = "9999900001"
        self.annotator.unverified_email = "pending-annotator@a.test"
        self.annotator.save()

    def fetch(self, user, org=None):
        return self.client_for(user).get(f"/organizations/{(org or self.org).id}/users/")

    def test_owner_admin_superuser_and_every_workspace_manager_get_the_list(self):
        for user in (self.owner, self.admin_a, self.superuser, self.manager, self.other_manager):
            r = self.fetch(user)
            self.assertEqual(r.status_code, 200, user.email)
            rows = r.json()
            self.assertEqual({row["email"] for row in rows} >= {"annotator@a.test", "reviewer@a.test"}, True)
            for row in rows:
                self.assertEqual(set(row), self.FIELDS, user.email)
            text = r.content.decode()
            self.assertNotIn("9999900001", text)
            self.assertNotIn("pending-annotator@a.test", text)

    def test_the_people_of_the_organisation_only(self):
        text = self.fetch(self.manager).content.decode()
        for other in ("owner@b.test", "annotator@b.test", "manager@b.test"):
            self.assertNotIn(other, text)

    def test_annotators_reviewers_and_super_checkers_get_nothing(self):
        for user in (self.annotator, self.reviewer, self.checker, self.outsider):
            self.assertEqual(self.fetch(user).status_code, 403, user.email)

    def test_other_organisations_are_404(self):
        for user in (self.other_owner, self.manager_b, self.annotator_b):
            self.assertEqual(self.fetch(user, self.org).status_code, 404, user.email)

    def test_a_demoted_manager_gets_nothing(self):
        demoted = self.make_user("demoted@a.test", User.ANNOTATOR)
        self.ws_a.managers.add(demoted)
        self.assertEqual(self.fetch(demoted).status_code, 403)
