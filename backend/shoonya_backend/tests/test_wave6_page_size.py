"""Wave 6, I-C: every list page holds at most 200 rows. Wave 5 capped the generic paginator (``CustomPagination``);
the task list ``GET /task/?records=`` built its own pages and took any number. The data items table of the frontend
offered 500 to 8000 rows per page, which the backend never served (the table then lost most rows), so the options
now stop at 200."""
from dataset.models import DatasetInstance, SentenceText
from shoonya_backend.pagination import MAX_PAGE_SIZE
from tasks.models import Annotation, Task

from .helpers import TenantTestCase


class TaskListPageSize(TenantTestCase):
    def setUp(self):
        super().setUp()
        Task.objects.bulk_create(
            [Task(project_id=self.project_a, data={"text": f"t{i}"}) for i in range(250)]
        )
        for t in Task.objects.filter(project_id=self.project_a).exclude(pk=self.task_a.pk):
            t.annotation_users.add(self.annotator)
            Annotation.objects.create(task=t, result=[], completed_by=self.annotator)

    def rows(self, user, records, extra=""):
        r = self.client_for(user).get(
            f"/task/?project_id={self.project_a.id}&records={records}&page=1&annotation_status=['unlabeled']{extra}")
        self.assertEqual(r.status_code, 200, r.content[:200])
        return r.json()["result"]

    def test_an_annotator_cannot_ask_for_the_whole_table(self):
        for records in ("100000", "201", "999999999999", "200"):
            self.assertEqual(len(self.rows(self.annotator, records)), 200, records)

    def test_the_sizes_the_frontend_offers_are_served_as_asked(self):
        for records in (10, 25, 50, 100):
            self.assertEqual(len(self.rows(self.annotator, records)), records)

    def test_owners_and_managers_are_capped_too(self):
        for user in (self.owner, self.manager):
            self.assertEqual(len(self.rows(user, "100000")), 200, user.email)

    def test_odd_values_fall_back_to_the_default_page(self):
        for records in ("abc", "-5", "0", "+5", "5.5", "%EF%BC%95", ""):
            self.assertEqual(len(self.rows(self.annotator, records)), 10, records)

    def test_the_cap_is_the_one_of_the_paginator(self):
        self.assertEqual(MAX_PAGE_SIZE, 200)


class DataItemsPageSize(TenantTestCase):
    def test_the_data_items_table_reaches_every_row_in_pages_of_at_most_200(self):
        ds = DatasetInstance.objects.create(instance_name="A data", organisation_id=self.org,
                                            dataset_type="SentenceText")
        for i in range(450):  # multi-table model: no bulk_create
            SentenceText.objects.create(instance_id=ds, language="English", text=f"s{i}")
        c = self.client_for(self.owner)
        seen = set()
        for page in (1, 2, 3):
            r = c.post(f"/data/dataitems/get_data_items/?page={page}&records=500",
                       {"instance_ids": [ds.pk], "dataset_type": "SentenceText"}, format="json")
            self.assertEqual(r.status_code, 200, r.content[:200])
            rows = r.json()["results"]
            self.assertLessEqual(len(rows), 200)
            seen |= {x["id"] for x in rows}
        self.assertEqual(len(seen), 450)


class ClampRecords(TenantTestCase):
    def test_values(self):
        from shoonya_backend.pagination import clamp_records

        self.assertEqual(
            [clamp_records(v) for v in ("1", "10", "200", "201", 5000, 25, "abc", "", "0", "-1", "+5", " 5", "5.0",
                                        "\uff15", "9" * 30, None, True)],
            [1, 10, 200, 200, 200, 25, 10, 10, 10, 10, 10, 10, 10, 10, 10, 10, 10],
        )
        self.assertEqual(clamp_records("x", default=50), 50)
