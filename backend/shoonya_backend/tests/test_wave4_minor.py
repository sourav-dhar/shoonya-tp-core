"""Wave 4: the cheap Minor items of the fourth review (each class names its item)."""
from tasks.models import Annotation
from users.models import User

from .helpers import TenantTestCase


class AnnotationReadTests(TenantTestCase):
    """GET /annotation/<id>/: own annotations, or those of a project the caller reviews / supervises / manages."""

    def setUp(self):
        super().setUp()
        # a second annotator's annotation on the same task
        self.colleague = self.make_user("colleague@a.test", User.ANNOTATOR)
        self.project_a.annotators.add(self.colleague)
        self.task_a.annotation_users.add(self.colleague)
        self.colleagues_annotation = Annotation.objects.create(
            task=self.task_a, result=[], completed_by=self.colleague
        )

    def get(self, user, annotation):
        return self.client_for(user).get(f"/annotation/{annotation.pk}/")

    def test_member_cannot_read_a_colleagues_annotation(self):
        self.assertEqual(self.get(self.annotator, self.colleagues_annotation).status_code, 404)
        self.assertEqual(self.get(self.colleague, self.annotation_a).status_code, 404)

    def test_own_annotation_is_readable(self):
        self.assertEqual(self.get(self.annotator, self.annotation_a).status_code, 200)
        self.assertEqual(self.get(self.colleague, self.colleagues_annotation).status_code, 200)

    def test_reviewer_super_checker_and_managers_can_read_it(self):
        for user in (self.reviewer, self.checker, self.manager, self.owner, self.admin_a, self.superuser):
            self.assertEqual(
                self.get(user, self.colleagues_annotation).status_code, 200, user.email
            )

    def test_non_members_and_other_organisations_cannot(self):
        for user in (self.outsider, self.outsider_reviewer, self.other_manager, self.annotator_b, self.other_owner):
            self.assertEqual(
                self.get(user, self.colleagues_annotation).status_code, 404, user.email
            )
