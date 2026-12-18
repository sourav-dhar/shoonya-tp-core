"""Wave 7, M-9 and the page size mutants m34 / m35 of the review of wave 6.

M-9: ``page=abc`` (or an empty, negative or huge ``page``) answered 500 in the dataset task-history route
(``int(page)``), and an empty ``page`` switched the pagination off in the shared helper. A page that is not plain ASCII
digits is page 1 now (``clamp_page``).

m34 / m35: nothing failed when the ``page_size`` clamp of the dataset task-history route and of the superuser's Celery
task listing was removed; both are tested at route level now."""
from unittest import mock

from django_celery_results.models import TaskResult

from dataset.models import DatasetInstance
from shoonya_backend.pagination import MAX_PAGE_SIZE, clamp_page

from .helpers import TenantTestCase

TASK_NAME = "dataset.tasks.upload_data_to_data_instance"


class ClampPage(TenantTestCase):
    def test_values(self):
        self.assertEqual(
            [clamp_page(v) for v in ("1", "2", "40", "0", "-1", "+5", " 5", "5.5", "abc", "", None, "５", "٥",
                                     "9" * 30, 7, True)],
            [1, 2, 40, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 7, 1],
        )


class DatasetTaskHistory(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.ds = DatasetInstance.objects.create(
            instance_name="A data", organisation_id=self.org, dataset_type="SentenceText")
        TaskResult.objects.bulk_create([
            TaskResult(task_id=f"t{i}", task_name=TASK_NAME, task_kwargs="{'pk': '%d', 'x': 1}" % self.ds.pk,
                       status="SUCCESS", result='"ok"', task_args="()")
            for i in range(300)
        ])

    def get(self, query, user=None):
        return self.client_for(user or self.owner).get(
            f"/data/instances/{self.ds.pk}/get_async_task_results/?task_name={TASK_NAME}{query}")

    def test_a_page_that_is_not_a_number_is_page_one_not_a_server_error(self):
        for page in ("abc", "", "-1", "0", "5.5", "%2B5", "%EF%BC%95", "%D9%A5", "1e3", "0x10",
                     "99999999999999999999999"):
            r = self.get(f"&page={page}&page_size=5")
            self.assertEqual(r.status_code, 200, (page, r.content[:100]))
            self.assertEqual(len(r.json()), 5, page)

    def test_page_two_exists(self):
        a = [row["task_id"] if "task_id" in row else row["id"] for row in self.get("&page=1&page_size=100").json()]
        b = [row["task_id"] if "task_id" in row else row["id"] for row in self.get("&page=2&page_size=100").json()]
        self.assertEqual((len(a), len(b)), (100, 100))
        self.assertFalse(set(a) & set(b))

    def test_page_size_is_capped_at_200_whatever_is_asked(self):
        # m34: the clamp of ``page_size`` removed
        for size in ("100000", "201", "999999999999"):
            r = self.get(f"&page=1&page_size={size}")
            self.assertEqual(r.status_code, 200, size)
            self.assertEqual(len(r.json()), MAX_PAGE_SIZE, size)

    def test_odd_page_sizes_are_the_default_page_of_10(self):
        # (a number of more than 18 digits is "not a number" for ``clamp_records``: the default page too)
        for size in ("abc", "-1", "0", "5.5", "%EF%BC%95", "", "99999999999999999999"):
            r = self.get(f"&page=1&page_size={size}")
            self.assertEqual(r.status_code, 200, size)
            self.assertEqual(len(r.json()), 10, size)

    def test_a_missing_page_is_page_one_with_the_cap(self):
        r = self.get("&page_size=100000")
        self.assertEqual(len(r.json()), MAX_PAGE_SIZE)
        self.assertEqual(len(self.get("").json()), 10)

    def test_an_annotator_still_cannot_read_it(self):
        self.assertIn(self.get("&page=1", self.annotator).status_code, (403, 404))


class CeleryTaskListing(TenantTestCase):
    """``GET /tasks/get_celery_tasks/`` (superuser only)."""

    def listing(self, query, user=None, count=500):
        fake = {
            str(i): {"name": "x", "succeeded": None, "failed": None, "started": None, "received": None}
            for i in range(count)
        }
        with mock.patch("tasks.views.query_flower", lambda filters: dict(fake)):
            return self.client_for(user or self.superuser).get(f"/tasks/get_celery_tasks/{query}")

    def test_page_size_is_capped_at_200(self):
        # m35: the clamp of ``page_size`` removed
        for size in ("100000", "201", "999999999999"):
            r = self.listing(f"?page=1&page_size={size}")
            self.assertEqual(r.status_code, 200, size)
            self.assertEqual(len(r.json()), MAX_PAGE_SIZE, size)

    def test_odd_sizes_and_pages_do_not_fail_or_open_the_list(self):
        for size in ("abc", "-1", "0", "5.5", "%EF%BC%95", "", "99999999999999999999"):
            r = self.listing(f"?page=1&page_size={size}")
            self.assertEqual(r.status_code, 200, size)
            self.assertEqual(len(r.json()), 10, size)
        for page in ("abc", "", "-1", "0", "5.5", "99999999999999999999999"):
            r = self.listing(f"?page={page}&page_size=7")
            self.assertEqual(r.status_code, 200, page)
            self.assertEqual(len(r.json()), 7, page)

    def test_the_listing_of_the_admin_screen_without_a_page_is_unchanged(self):
        # the queue screen of the superuser asks for the whole queue (no ``page``): not part of the cap, superuser only
        self.assertEqual(len(self.listing("", count=250).json()), 250)

    def test_nobody_else_gets_it(self):
        for user in (self.owner, self.admin_a, self.manager, self.annotator):
            self.assertEqual(self.listing("?page=1", user).status_code, 403, user.email)
