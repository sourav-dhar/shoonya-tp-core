"""Wave 5, I3: ``remove_annotator`` / ``remove_reviewer`` / ``remove_superchecker`` / ``remove_frozen_user``
resolve the ids through the caller's organisation AND the project's members of that role; a mixed list of
ids no longer breaks the notification code."""
from notifications.models import Notification
from notifications.tasks import clean_user_ids, notification_aggregated

from .helpers import TenantTestCase

ROUTES = (
    ("remove_annotator", "annotators"),
    ("remove_reviewer", "annotation_reviewers"),
    ("remove_superchecker", "review_supercheckers"),
)


class RemoveMembersTests(TenantTestCase):
    def post(self, user, route, ids):
        return self.client_for(user).post(
            f"/projects/{self.project_a.id}/{route}/", {"ids": ids}, format="json"
        )

    def frozen(self):
        return sorted(self.project_a.frozen_users.values_list("pk", flat=True))

    def test_user_of_another_organisation_is_not_found_frozen_or_notified(self):
        for route, _ in ROUTES:
            before = Notification.objects.count()
            r = self.post(self.manager, route, [self.annotator_b.id])
            self.assertEqual(r.status_code, 404, route)
            self.assertEqual(self.frozen(), [], route)
            self.assertEqual(Notification.objects.count(), before, route)
        self.assertFalse(
            Notification.objects.filter(reciever_user_id=self.annotator_b).exists()
        )

    def test_user_who_is_not_a_member_of_the_project_is_not_found(self):
        for route, _ in ROUTES:
            r = self.post(self.manager, route, [self.outsider.id])
            self.assertEqual(r.status_code, 404, route)
        self.assertEqual(self.frozen(), [])

    def test_a_list_with_one_bad_id_changes_nothing(self):
        for route, _ in ROUTES:
            r = self.post(self.manager, route, [self.annotator.id, self.annotator_b.id])
            self.assertEqual(r.status_code, 404, route)
        self.assertEqual(self.frozen(), [])

    def test_member_of_another_role_is_not_found(self):
        # the annotator is not a reviewer or a super checker of the project
        for route in ("remove_reviewer", "remove_superchecker"):
            r = self.post(self.manager, route, [self.annotator.id])
            self.assertEqual(r.status_code, 404, route)
        self.assertEqual(self.frozen(), [])

    def test_odd_id_shapes_are_400_or_404_never_500(self):
        for route, _ in ROUTES + (("remove_frozen_user", None),):
            for ids in ("5", 5, {"a": 1}, [{"a": 1}], [[1]], [None], ["x"], [1.5], [True], [self.annotator.id, "abc"], "", None):
                r = self.post(self.owner, route, ids)
                self.assertIn(r.status_code, (400, 404), (route, ids, r.status_code))
        self.assertEqual(self.frozen(), [])

    def test_legitimate_removal_still_works(self):
        for (route, _), user in zip(ROUTES, (self.annotator, self.reviewer, self.checker)):
            r = self.post(self.manager, route, [user.id])
            self.assertIn(r.status_code, (200, 201), route)
        self.assertEqual(
            self.frozen(), sorted([self.annotator.id, self.reviewer.id, self.checker.id])
        )
        self.assertTrue(
            Notification.objects.filter(
                reciever_user_id=self.annotator, notification_type="remove_member"
            ).exists()
        )

    def test_ids_written_as_text_are_accepted_for_members(self):
        r = self.post(self.manager, "remove_annotator", [str(self.annotator.id)])
        self.assertEqual(r.status_code, 201)
        self.assertEqual(self.frozen(), [self.annotator.id])

    def test_already_frozen_is_refused(self):
        self.project_a.frozen_users.add(self.annotator)
        r = self.post(self.manager, "remove_annotator", [self.annotator.id])
        self.assertEqual(r.status_code, 400)

    def test_remove_frozen_user_resolves_through_the_project(self):
        self.project_a.frozen_users.add(self.annotator)
        r = self.post(self.manager, "remove_frozen_user", [self.annotator_b.id])
        self.assertEqual(r.status_code, 404)
        self.assertEqual(self.frozen(), [self.annotator.id])
        r = self.post(self.manager, "remove_frozen_user", [self.annotator.id])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.frozen(), [])

    def test_a_removed_person_of_another_organisation_does_not_appear_in_the_project(self):
        self.post(self.manager, "remove_annotator", [self.annotator_b.id])
        data = self.client_for(self.manager).get(f"/projects/{self.project_a.id}/").json()
        self.assertNotIn("annotator@b.test", str(data))


class NotificationIdsTests(TenantTestCase):
    def test_mixed_ids_do_not_break_the_aggregation(self):
        self.assertEqual(clean_user_ids([3, "2", 3, "x", None, 1.5, True, -4]), [2, 3])
        self.assertEqual(clean_user_ids("nope"), [])
        # used to raise TypeError: '<' not supported between 'str' and 'int'
        self.assertFalse(notification_aggregated("t", "x", [1, "2", 3]))

    def test_notification_created_for_text_ids_once(self):
        from notifications.tasks import create_notification_handler

        create_notification_handler("title", "remove_member", [self.annotator.id, str(self.annotator.id)], None)
        n = Notification.objects.get(title="title")
        self.assertEqual(list(n.reciever_user_id.values_list("pk", flat=True)), [self.annotator.id])
