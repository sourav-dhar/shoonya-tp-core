"""Wave 7, I-1 and M-4.

I-1: the review list (``review_status``) and the super check list (``supercheck_status``) of ``GET /task/`` carried the
e-mail of the annotator (and, for the super checker, of the reviewer) of every task. Whoever does not edit the project
now gets the user name instead (``annotator_username`` / ``reviewer_username``); project editors who work in the
project keep the e-mails.

M-4: ``GET /task/`` without ``page`` returned the whole list; a missing page is page 1 now, with the 200 row cap."""
from projects.models import Project
from tasks.models import Annotation, Task
from users.models import User

from .helpers import TenantTestCase

ANNOTATOR_MAIL = "annotator@a.test"
REVIEWER_MAIL = "reviewer@a.test"
CHECKER_MAIL = "checker@a.test"


class ListFixture(TenantTestCase):
    def setUp(self):
        super().setUp()
        Project.objects.filter(pk=self.project_a.pk).update(project_stage=3)
        self.project_a.refresh_from_db()
        self.annotation_a.annotation_status = "labeled"
        self.annotation_a.save()
        self.review = Annotation.objects.create(
            task=self.task_a, result=[], completed_by=self.reviewer, annotation_type=2,
            annotation_status="unreviewed", parent_annotation=self.annotation_a,
        )
        self.check = Annotation.objects.create(
            task=self.task_a, result=[], completed_by=self.checker, annotation_type=3,
            annotation_status="unvalidated", parent_annotation=self.review,
        )

    def review_list(self, user, extra=""):
        r = self.client_for(user).get(
            f"/task/?project_id={self.project_a.id}&review_status=['unreviewed']&page=1&records=50{extra}"
        )
        self.assertEqual(r.status_code, 200, r.content[:300])
        return r

    def check_list(self, user, extra=""):
        r = self.client_for(user).get(
            f"/task/?project_id={self.project_a.id}&supercheck_status=['unvalidated']&page=1&records=50{extra}"
        )
        self.assertEqual(r.status_code, 200, r.content[:300])
        return r


class ReviewListNamesOnlyForNonEditors(ListFixture):
    def test_the_reviewer_gets_the_user_name_of_the_annotator_not_the_e_mail(self):
        r = self.review_list(self.reviewer)
        row = r.json()["result"][0]
        self.assertEqual(row["annotator_username"], "annotator")
        self.assertNotIn("annotator_mail", row)
        self.assertNotIn(ANNOTATOR_MAIL, r.content.decode())

    def test_the_reviewers_own_address_stays(self):
        row = self.review_list(self.reviewer).json()["result"][0]
        self.assertEqual(row["user_mail"], REVIEWER_MAIL)

    def test_a_manager_of_another_workspace_who_reviews_here_gets_the_user_name_only(self):
        # same role as the workspace manager but no right to edit this project
        self.project_a.annotation_reviewers.add(self.other_manager)
        Annotation.objects.filter(pk=self.review.pk).update(completed_by=self.other_manager)
        Task.objects.filter(pk=self.task_a.pk).update(review_user=self.other_manager)
        r = self.review_list(self.other_manager)
        self.assertEqual(r.json()["result"][0]["annotator_username"], "annotator")
        self.assertNotIn(ANNOTATOR_MAIL, r.content.decode())

    def test_a_demoted_manager_who_reviews_gets_the_user_name_only(self):
        # still listed as a manager of the workspace, but the role is gone
        demoted = self.make_user("demoted@a.test", User.REVIEWER)
        self.ws_a.managers.add(demoted)
        self.project_a.annotation_reviewers.add(demoted)
        Annotation.objects.filter(pk=self.review.pk).update(completed_by=demoted)
        r = self.review_list(demoted)
        self.assertNotIn(ANNOTATOR_MAIL, r.content.decode())
        self.assertEqual(r.json()["result"][0]["annotator_username"], "annotator")

    def test_editors_who_work_in_the_project_keep_the_e_mail_and_get_the_name_too(self):
        for editor in (self.manager, self.owner, self.admin_a, self.superuser):
            self.project_a.annotation_reviewers.add(editor)
            Annotation.objects.filter(pk=self.review.pk).update(completed_by=editor)
            r = self.review_list(editor)
            row = r.json()["result"][0]
            self.assertEqual(row.get("annotator_mail"), ANNOTATOR_MAIL, editor.email)
            self.assertEqual(row["annotator_username"], "annotator", editor.email)

    def test_an_annotator_has_no_review_list_but_the_annotation_list_names_nobody_else(self):
        r = self.client_for(self.annotator).get(
            f"/task/?project_id={self.project_a.id}&annotation_status=['labeled']&page=1&records=50"
        )
        self.assertEqual(r.status_code, 200)
        text = r.content.decode()
        for mail in (REVIEWER_MAIL, CHECKER_MAIL):
            self.assertNotIn(mail, text)


class SuperCheckListNamesOnlyForNonEditors(ListFixture):
    def test_the_super_checker_gets_the_user_names_not_the_e_mails(self):
        r = self.check_list(self.checker)
        row = r.json()["result"][0]
        self.assertEqual(row["annotator_username"], "annotator")
        self.assertEqual(row["reviewer_username"], "reviewer")
        self.assertNotIn("annotator_mail", row)
        self.assertNotIn("reviewer_mail", row)
        text = r.content.decode()
        for mail in (ANNOTATOR_MAIL, REVIEWER_MAIL):
            self.assertNotIn(mail, text)
        self.assertEqual(row["user_mail"], CHECKER_MAIL)

    def test_a_manager_of_another_workspace_who_checks_here_gets_the_user_names_only(self):
        self.project_a.review_supercheckers.add(self.other_manager)
        Annotation.objects.filter(pk=self.check.pk).update(completed_by=self.other_manager)
        r = self.check_list(self.other_manager)
        text = r.content.decode()
        for mail in (ANNOTATOR_MAIL, REVIEWER_MAIL):
            self.assertNotIn(mail, text)
        self.assertEqual(r.json()["result"][0]["reviewer_username"], "reviewer")

    def test_editors_who_check_keep_the_e_mails(self):
        for editor in (self.manager, self.owner, self.admin_a, self.superuser):
            self.project_a.review_supercheckers.add(editor)
            Annotation.objects.filter(pk=self.check.pk).update(completed_by=editor)
            row = self.check_list(editor).json()["result"][0]
            self.assertEqual(row.get("annotator_mail"), ANNOTATOR_MAIL, editor.email)
            self.assertEqual(row.get("reviewer_mail"), REVIEWER_MAIL, editor.email)
            self.assertEqual(row["annotator_username"], "annotator")
            self.assertEqual(row["reviewer_username"], "reviewer")

    def test_the_review_list_of_a_reviewer_does_not_leak_through_the_check_chain(self):
        # the review list of a person who is both reviewer and super checker
        self.project_a.annotation_reviewers.add(self.checker)
        r = self.review_list(self.reviewer)
        self.assertNotIn(CHECKER_MAIL, r.content.decode())


class MissingPageIsPageOne(TenantTestCase):
    """``/task/`` served the whole list when ``page`` was missing (the ``records`` cap only applied to paged
    requests). Every branch of the list answers page 1 now."""

    def setUp(self):
        super().setUp()
        Task.objects.bulk_create(
            [Task(project_id=self.project_a, data={"text": f"t{i}"}, task_status="incomplete") for i in range(230)]
        )
        for t in Task.objects.filter(project_id=self.project_a).exclude(pk=self.task_a.pk):
            t.annotation_users.add(self.annotator)
            Annotation.objects.create(task=t, result=[], completed_by=self.annotator)

    def get(self, user, query):
        r = self.client_for(user).get(f"/task/?project_id={self.project_a.id}&{query}")
        self.assertEqual(r.status_code, 200, r.content[:300])
        return r.json()

    def test_annotation_list_without_page_is_the_first_page(self):
        for query in ("annotation_status=['unlabeled']", "annotation_status=['unlabeled']&records=5"):
            body = self.get(self.annotator, query)
            expected = 5 if "records=5" in query else 10
            self.assertEqual(len(body["result"]), expected, query)
            self.assertEqual(body["total_count"], 231)

    def test_a_huge_records_value_without_page_is_capped_at_200(self):
        body = self.get(self.annotator, "annotation_status=['unlabeled']&records=100000")
        self.assertEqual(len(body["result"]), 200)

    def test_the_task_status_list_of_members_and_editors_is_paged_too(self):
        for user in (self.annotator, self.manager, self.owner):
            body = self.get(user, "task_status=['incomplete']&records=100000")
            self.assertLessEqual(len(body["result"]), 200, user.email)
            body = self.get(user, "task_status=['incomplete']")
            self.assertLessEqual(len(body["result"]), 10, user.email)

    def test_editors_without_page_get_page_one_of_the_managerial_lists(self):
        for status_query in ("annotation_status=['unlabeled']", "review_status=['unreviewed']",
                             "supercheck_status=['unvalidated']"):
            body = self.get(self.manager, status_query)
            self.assertLessEqual(len(body["result"]), 10, status_query)

    def test_page_two_exists_and_a_bad_page_is_refused(self):
        body = self.get(self.annotator, "annotation_status=['unlabeled']&page=2&records=100")
        self.assertEqual(len(body["result"]), 100)
        for page in ("abc", "999", "0", "-1"):
            r = self.client_for(self.annotator).get(
                f"/task/?project_id={self.project_a.id}&annotation_status=['unlabeled']&page={page}")
            self.assertEqual(r.status_code, 400, page)

    def test_the_audio_and_image_urls_are_left_out_of_every_list(self):
        # they were only left out of paged requests
        Project.objects.filter(pk=self.project_a.pk).update(project_type="AudioTranscription")
        Task.objects.filter(pk=self.task_a.pk).update(data={"audio_url": "https://x.test/a.wav", "text": "x"})
        body = self.get(self.annotator, "task_status=['incomplete']")
        for row in body["result"]:
            self.assertNotIn("audio_url", row["data"])
