"""Wave 7b: tests that kill the wave-7 mutants which survived the wave-7 test modules (review 8): the creator cache is per person, the creator rule is contact details and not activity, a creator is slim without a request."""
from projects.models import Project
from users.models import User

from .helpers import TenantTestCase


class CreatorCacheIsPerPerson(TenantTestCase):
    """w8_20: the per-response cache of slim_person_unless_contactable keyed by a constant reuses the first creator's
    answer for every creator of the list."""

    def test_two_creators_in_one_list(self):
        from shoonya_backend.scope import can_view_contact_details

        # P1 made by a member of the manager's workspace (contactable), P2 by the owner (not contactable)
        p1 = Project.objects.create(title="P1", organization_id=self.org, workspace_id=self.ws_a,
                                    created_by=self.annotator, is_published=True)
        p2 = Project.objects.create(title="P2", organization_id=self.org, workspace_id=self.ws_a,
                                    created_by=self.owner, is_published=True)
        self.assertTrue(can_view_contact_details(self.manager, self.annotator))
        self.assertFalse(can_view_contact_details(self.manager, self.owner))
        r = self.client_for(self.manager).get(f"/workspaces/{self.ws_a.id}/projects/")
        self.assertEqual(r.status_code, 200)
        rows = {p["id"]: p["created_by"] for p in r.json()}
        self.assertIn("email", rows[p1.id])
        self.assertNotIn("email", rows[p2.id])
        r = self.client_for(self.manager).get("/projects/projects_list/optimized/")
        rows = {p["id"]: p["created_by"] for p in r.json()}
        self.assertIn("email", rows[p1.id])
        self.assertNotIn("email", rows[p2.id])


class CreatorRuleIsContactNotActivity(TenantTestCase):
    """w8_22: can_view_user_activity instead of can_view_contact_details. A manager who is a plain member of another
    workspace's project may see the ACTIVITY of the people there, not their contact details."""

    def test_creator_seen_only_through_a_visible_project(self):
        from shoonya_backend.scope import can_view_contact_details, can_view_user_activity

        self.project_a.annotators.add(self.other_manager)  # other_manager works in project A as a plain member
        p3 = Project.objects.create(title="P3", organization_id=self.org, workspace_id=self.ws_a2,
                                    created_by=self.annotator, is_published=True)
        self.assertTrue(can_view_user_activity(self.other_manager, self.annotator))
        self.assertFalse(can_view_contact_details(self.other_manager, self.annotator))
        r = self.client_for(self.other_manager).get(f"/projects/{p3.id}/")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("email", r.json()["created_by"])
        self.assertNotIn("phone", r.json()["created_by"])


class CreatorSlimWithoutRequest(TenantTestCase):
    """w8_19: without a request user the helper must return the slim form."""

    def test_serializers_without_request(self):
        from users.serializers import slim_person_unless_contactable
        from workspaces.serializers import WorkspaceSerializer

        data = {"id": 1, "username": "u", "email": "x@y.test", "phone": "1"}
        self.assertNotIn("email", slim_person_unless_contactable(None, self.owner, dict(data)))
        self.ws_a2.created_by = self.owner
        self.ws_a2.save()
        out = WorkspaceSerializer(self.ws_a2).data
        self.assertNotIn("email", out["created_by"])
