"""Wave 5, I6 and I7: scheduled reports re-check their recipient; a per-account throttle, a page size cap and a
bounded id range."""
from unittest import mock

from django.core import mail
from django_celery_beat.models import CrontabSchedule, PeriodicTask
from rest_framework.test import APIRequestFactory
from rest_framework.request import Request

from organizations.tasks import send_user_reports_mail_org
from shoonya_backend import throttling
from shoonya_backend.pagination import CustomPagination
from users.models import CustomPeriodicTask, User
from workspaces.tasks import send_user_reports_mail_ws

from .helpers import TenantTestCase


def schedule_for(user, org=None, ws=None):
    cron = CrontabSchedule.objects.create(minute="0", hour="6")
    periodic = PeriodicTask.objects.create(
        crontab=cron, name=f"Payment Report {user.email} {org or ws}", task="x.y"
    )
    return CustomPeriodicTask.objects.create(
        celery_task=periodic,
        user=user,
        schedule=CustomPeriodicTask.DAILY,
        project_type="MonolingualTranslation",
        report_level=1 if org else 2,
        organization=org,
        workspace=ws,
    )


class ScheduledReportRecipientTests(TenantTestCase):
    def run_org(self, user):
        mail.outbox = []
        send_user_reports_mail_org(
            self.org.pk, user.pk, "MonolingualTranslation",
            start_date="2026-01-01", end_date="2026-01-02",
        )

    def run_ws(self, user):
        mail.outbox = []
        send_user_reports_mail_ws(
            self.ws_a.pk, user.pk, "MonolingualTranslation", [1, 2, 4],
            start_date="2026-01-01", end_date="2026-01-02",
        )

    def test_a_demoted_owner_gets_no_org_report_and_the_schedule_goes(self):
        sched = schedule_for(self.owner, org=self.org)
        User.objects.filter(pk=self.owner.pk).update(role=User.ANNOTATOR)  # no signal: the task must check
        self.run_org(self.owner)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(CustomPeriodicTask.objects.filter(pk=sched.pk).exists())
        self.assertFalse(PeriodicTask.objects.filter(pk=sched.celery_task_id).exists())

    def test_a_deactivated_owner_gets_nothing(self):
        sched = schedule_for(self.owner, org=self.org)
        User.objects.filter(pk=self.owner.pk).update(is_active=False)
        self.run_org(self.owner)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(CustomPeriodicTask.objects.filter(pk=sched.pk).exists())

    def test_a_manager_is_not_an_org_report_recipient(self):
        sched = schedule_for(self.manager, org=self.org)
        self.run_org(self.manager)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(CustomPeriodicTask.objects.filter(pk=sched.pk).exists())

    def test_a_user_moved_to_another_organisation_gets_nothing(self):
        sched = schedule_for(self.owner, org=self.org)
        User.objects.filter(pk=self.owner.pk).update(organization=self.other_org)
        self.run_org(self.owner)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(CustomPeriodicTask.objects.filter(pk=sched.pk).exists())

    def test_workspace_report_needs_a_manager_of_that_workspace(self):
        sched = schedule_for(self.other_manager, ws=self.ws_a)  # manages another workspace
        self.run_ws(self.other_manager)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(CustomPeriodicTask.objects.filter(pk=sched.pk).exists())
        sched = schedule_for(self.manager, ws=self.ws_a)
        self.ws_a.managers.remove(self.manager)  # removed from the workspace
        self.run_ws(self.manager)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(CustomPeriodicTask.objects.filter(pk=sched.pk).exists())

    def test_the_real_recipients_still_get_their_reports(self):
        schedule_for(self.owner, org=self.org)
        self.run_org(self.owner)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.owner.email])
        sched = schedule_for(self.manager, ws=self.ws_a)
        self.run_ws(self.manager)
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(CustomPeriodicTask.objects.filter(pk=sched.pk).exists())

    def test_demotion_and_deactivation_delete_the_schedules_at_once(self):
        a = schedule_for(self.owner, org=self.org)
        b = schedule_for(self.manager, ws=self.ws_a)
        self.owner.role = User.ANNOTATOR
        self.owner.save()
        self.manager.is_active = False
        self.manager.save()
        self.assertFalse(CustomPeriodicTask.objects.filter(pk__in=[a.pk, b.pk]).exists())

    def test_saving_a_manager_without_a_change_keeps_the_schedule(self):
        a = schedule_for(self.owner, org=self.org)
        self.owner.first_name = "Olga"
        self.owner.save()
        self.owner.save(update_fields=["last_login"])
        self.assertTrue(CustomPeriodicTask.objects.filter(pk=a.pk).exists())


class AvailabilityLimitsTests(TenantTestCase):
    def test_one_account_cannot_use_up_the_server(self):
        with mock.patch.object(throttling.GlobalUserThrottle, "rate", "5/min"):
            c = self.client_for(self.annotator)
            codes = [c.get("/users/account/me/fetch/").status_code for _ in range(8)]
            self.assertEqual(codes[:5], [200] * 5)
            self.assertEqual(set(codes[5:]), {429})
            # somebody else is not affected
            self.assertEqual(self.client_for(self.manager).get("/users/account/me/fetch/").status_code, 200)

    def test_the_default_rate_leaves_room_for_the_annotation_screens(self):
        self.assertEqual(throttling.os.getenv("USER_THROTTLE_RATE", "600/min"), "600/min")
        from shoonya_backend import settings

        self.assertIn(
            "shoonya_backend.throttling.GlobalUserThrottle",
            settings.REST_FRAMEWORK["DEFAULT_THROTTLE_CLASSES"],
        )

    def test_page_size_is_capped(self):
        request = Request(APIRequestFactory().get("/x/?records=100000"))
        self.assertEqual(CustomPagination().get_page_size(request), 200)
        request = Request(APIRequestFactory().get("/x/?records=25"))
        self.assertEqual(CustomPagination().get_page_size(request), 25)

    def test_confirmation_route_does_not_expand_a_huge_range(self):
        c = self.client_for(self.owner)
        url = f"/projects/{self.project_a.id}/get_all_tasks_for_confirmation_before_deletion/"
        r = c.post(url, {"project_task_start_id": 1, "project_task_end_id": 3000000}, format="json")
        self.assertEqual(r.status_code, 400)
        r = c.post(url, {"project_task_start_id": 1, "project_task_end_id": 10**12}, format="json")
        self.assertEqual(r.status_code, 400)
        r = c.post(url, {"project_task_ids": list(range(1, 100002))}, format="json")
        self.assertEqual(r.status_code, 400)
        for body in ({"project_task_start_id": "a", "project_task_end_id": 5}, {"project_task_start_id": 5, "project_task_end_id": 1}):
            self.assertEqual(c.post(url, body, format="json").status_code, 400)

    def test_confirmation_route_still_works_for_ranges_and_lists(self):
        c = self.client_for(self.owner)
        url = f"/projects/{self.project_a.id}/get_all_tasks_for_confirmation_before_deletion/"
        tid = self.task_a.pk
        for body in (
            {"project_task_start_id": tid, "project_task_end_id": tid},
            {"project_task_ids": [tid]},
        ):
            r = c.post(url, body, format="json")
            self.assertEqual(r.status_code, 200, body)
            self.assertIn("Project tasks retrieved", r.content.decode(), body)
