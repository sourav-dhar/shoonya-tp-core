"""The Admin role and datasets (real import test, defect 2; owner decision D6).

The Admin of an organisation may import from Hugging Face, so they have to open the datasets of their organisation and
the items in them. That is reading: nothing here lets an Admin change a dataset, take its data out as a file, or reach
another organisation's. Every route of the two dataset ViewSets is called by every role, so a route that opens or
closes by accident shows here.
"""
from unittest import mock

from django.db import transaction

from dataset.models import DatasetInstance, DocumentRecord, SentenceText
from users.models import User

from .helpers import TenantTestCase

OK, CREATED, BAD, NO, DENIED, GONE = 200, 201, 400, 401, 403, 404

#: the callers, in the order of the columns below
WHO = (
    "annotator",
    "reviewer",
    "checker",
    "manager",  # manages a workspace, not added to the dataset
    "manager_added",  # added to the dataset
    "owner",
    "superuser",
    "other_owner",
    "admin",
    "admin_added",  # an Admin among the dataset's users gets no more than any other
    "other_admin",
    "nobody",
)


def row(manager, manager_added, owner, superuser, other_owner, admin, other_admin):
    """One line of the table: annotators, reviewers and super checkers are refused everywhere, anonymous is 401."""
    return (DENIED, DENIED, DENIED, manager, manager_added, owner, superuser, other_owner, admin, admin, other_admin, NO)


#: an Admin reads what their organisation has and gets 404 for another organisation's, like an owner
def read(manager, manager_added):
    return row(manager, manager_added, OK, OK, GONE, OK, GONE)


#: changing (or exporting) stays where it was: an Admin is refused, in their own organisation and in any other
def owner_only(manager=GONE, manager_added=DENIED, ok=OK):
    return row(manager, manager_added, ok, ok, GONE, DENIED, DENIED)


INSTANCE = "/data/instances/{ds}/"
TEXTS = "/data/instances/{texts}/"

#: (method, url, body, expected)
TABLE = (
    ("get", INSTANCE, None, read(GONE, DENIED)),
    ("head", INSTANCE, None, read(GONE, DENIED)),
    ("get", INSTANCE + "users/", None, read(GONE, OK)),
    ("get", INSTANCE + "columns/", None, read(GONE, OK)),
    ("get", INSTANCE + "projects/", None, read(GONE, DENIED)),
    ("get", INSTANCE + "upload_history/", None, read(GONE, DENIED)),
    (
        "get",
        INSTANCE + "get_async_task_results/?task_name=dataset.tasks.upload_data_to_data_instance",
        None,
        read(GONE, OK),
    ),
    ("post", INSTANCE + "project_analytics/", {"project_type": "x"}, read(GONE, OK)),
    ("put", INSTANCE, "whole", owner_only(manager_added=OK)),
    ("patch", INSTANCE, {"instance_name": "renamed"}, owner_only(manager_added=OK)),
    ("delete", INSTANCE, None, owner_only(manager_added=204, ok=204)),
    ("get", INSTANCE + "download/?export_type=csv", None, owner_only()),
    ("head", INSTANCE + "download/?export_type=csv", None, owner_only()),
    ("post", INSTANCE + "upload/", {}, owner_only(ok=BAD)),
    ("post", TEXTS + "copy_to_document_records/", {"instance_name": "copy"}, owner_only(ok=CREATED)),
    ("post", INSTANCE + "addworkspacemanagers/", {"ids": []}, owner_only()),
    ("post", INSTANCE + "removemanagers/", {"ids": []}, owner_only()),
    # a GET that changes the data: reading with GET is not what lets an Admin in
    ("get", INSTANCE + "remove_duplicates_from_dataset_instance/?deduplicate_fields_list=text", None, owner_only()),
    # routes without a dataset in the URL
    ("get", "/data/instances/", None, row(OK, OK, OK, OK, OK, OK, OK)),
    ("get", "/data/instances/dataset_types/", None, row(OK, OK, OK, OK, OK, OK, OK)),
    ("get", "/data/instances/accepted_filetypes/", None, row(OK, OK, OK, OK, OK, OK, OK)),
    ("post", "/data/instances/", "new", row(CREATED, CREATED, CREATED, CREATED, BAD, DENIED, DENIED)),
    # items
    ("get", "/data/dataitems/", None, row(DENIED, DENIED, OK, OK, OK, OK, OK)),
    ("get", "/data/dataitems/{item}/", None, read(GONE, OK)),
    ("post", "/data/dataitems/get_data_items/", "items", read(DENIED, DENIED)),
    ("post", "/data/dataitems/", "item", row(BAD, CREATED, CREATED, CREATED, BAD, DENIED, DENIED)),
    ("put", "/data/dataitems/{item}/", "item", owner_only(manager_added=OK)),
    ("patch", "/data/dataitems/{item}/", {}, owner_only(manager_added=OK)),
    ("delete", "/data/dataitems/{item}/", None, owner_only(manager_added=204, ok=204)),
    ("post", "/data/dataitems/{ds}/delete_data_items/", "delete", owner_only(manager_added=DENIED)),
)


class DatasetRoles(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.admin = self.admin_a
        self.manager_added = self.make_user("added@a.test", User.WORKSPACE_MANAGER)
        self.admin_added = self.make_user("admin2@a.test", User.ADMIN)
        self.other_admin = self.make_user("admin@b.test", User.ADMIN, org=self.other_org)
        self.ds = self.dataset("A records", "DocumentRecord")
        self.item = DocumentRecord.objects.create(
            instance_id=self.ds, language="Bengali", fields_json={"text": "org A record"}
        )
        self.texts = self.dataset("A texts", "SentenceText")
        SentenceText.objects.create(instance_id=self.texts, language="English", text="org A text")
        self.ds_b = DatasetInstance.objects.create(
            instance_name="B records", organisation_id=self.other_org, dataset_type="DocumentRecord"
        )
        self.item_b = DocumentRecord.objects.create(
            instance_id=self.ds_b, language="Bengali", fields_json={"text": "org B dataset secret"}
        )
        for name in (
            "dataset.views.deduplicate_dataset_instance_items.delay",
            "dataset.views.copy_instance_to_document_records.delay",
            "dataset.views.upload_data_to_data_instance.delay",
        ):
            patcher = mock.patch(name)
            patcher.start()
            self.addCleanup(patcher.stop)

    def dataset(self, name, kind):
        dataset = DatasetInstance.objects.create(
            instance_name=name, organisation_id=self.org, dataset_type=kind
        )
        dataset.users.add(self.manager_added, self.admin_added)
        return dataset

    def body(self, body):
        if body == "whole":
            return {
                "instance_name": "replaced",
                "organisation_id": self.org.pk,
                "dataset_type": "DocumentRecord",
                "users": [self.manager_added.pk],
            }
        if body == "new":
            return {
                "instance_name": "new",
                "organisation_id": self.org.pk,
                "dataset_type": "DocumentRecord",
                "users": [self.manager_added.pk],
            }
        if body == "items":
            return {"instance_ids": [self.ds.pk], "dataset_type": "DocumentRecord"}
        if body == "item":
            return {"instance_id": self.ds.pk}
        if body == "delete":
            return {"data_item_ids": [self.item.pk]}
        return body

    def call(self, who, method, url, body):
        """One request, undone afterwards: the next caller finds the same data."""
        user = None if who == "nobody" else getattr(self, who)
        url = url.format(ds=self.ds.pk, texts=self.texts.pk, item=self.item.pk)
        client = self.client_for(user)
        point = transaction.savepoint()
        try:
            if method in ("get", "head", "delete"):
                response = getattr(client, method)(url)
            else:
                response = getattr(client, method)(url, self.body(body), format="json")
            if response.streaming:
                b"".join(response.streaming_content)
            return response
        finally:
            transaction.savepoint_rollback(point)

    def test_every_role_on_every_dataset_route(self):
        wrong = []
        for method, url, body, expected in TABLE:
            for who, code in zip(WHO, expected):
                response = self.call(who, method, url, body)
                if response.status_code != code:
                    wrong.append(
                        "%s %s as %s: %s, expected %s" % (method.upper(), url, who, response.status_code, code)
                    )
        self.assertEqual(wrong, [], "\n" + "\n".join(wrong))

    def test_the_table_covers_every_route_of_both_viewsets(self):
        from dataset.views import DatasetInstanceViewSet, DatasetItemsViewSet

        routes = (
            ("/data/instances/", INSTANCE, DatasetInstanceViewSet),
            ("/data/dataitems/", "/data/dataitems/{item}/", DatasetItemsViewSet),
        )
        called = {(method, url.split("?")[0].replace(TEXTS, INSTANCE)) for method, url, _, _ in TABLE}
        for collection, detail, viewset in routes:
            for extra in viewset.get_extra_actions():
                base = detail if extra.detail else collection
                if extra.url_path == "delete_data_items":
                    base = "/data/dataitems/{ds}/"
                for method in extra.mapping:
                    self.assertIn((method, "%s%s/" % (base, extra.url_path)), called)

    def test_lists_hold_only_the_callers_organisation(self):
        for user, ours, theirs in (
            (self.admin, self.ds, self.ds_b),
            (self.other_admin, self.ds_b, self.ds),
        ):
            for url in ("/data/instances/", "/data/dataitems/"):
                response = self.client_for(user).get(url)
                self.assertEqual(response.status_code, 200, response.content[:200])
                ids = {entry["instance_id"] for entry in response.json()}
                self.assertIn(ours.pk, ids, (user.email, url))
                self.assertNotIn(theirs.pk, ids, (user.email, url))

    def test_an_admins_list_is_every_dataset_of_the_organisation(self):
        # not only those they were added to or that are public to managers
        response = self.client_for(self.admin).get("/data/instances/")
        self.assertEqual({entry["instance_id"] for entry in response.json()}, {self.ds.pk, self.texts.pk})
        response = self.client_for(self.admin).get("/data/instances/?dataset_visibility=my_datasets")
        self.assertEqual(response.json(), [])

    def test_another_organisations_items_never_reach_an_admin(self):
        client = self.client_for(self.admin)
        self.assertEqual(client.get("/data/dataitems/%d/" % self.item_b.pk).status_code, 404)
        for ids, code in (([self.ds_b.pk], 404), ([self.ds.pk, self.ds_b.pk], 200)):
            response = client.post(
                "/data/dataitems/get_data_items/",
                {"instance_ids": ids, "dataset_type": "DocumentRecord"},
                format="json",
            )
            self.assertEqual(response.status_code, code, response.content[:200])
            self.assertNotIn(b"org B dataset secret", response.content)

    def test_an_admin_without_an_organisation_sees_nothing(self):
        loner = self.make_user("loner@a.test", User.ADMIN)
        User.objects.filter(pk=loner.pk).update(organization=None)
        loner.refresh_from_db()
        client = self.client_for(loner)
        self.assertEqual(client.get("/data/instances/").json(), [])
        self.assertEqual(client.get("/data/instances/%d/" % self.ds.pk).status_code, 404)

    def test_an_admin_opens_a_dataset_imports_and_reads_the_items(self):
        client = self.client_for(self.admin)
        opened = client.get("/data/instances/%d/" % self.ds.pk)
        # the two things the page needs to show "Import from Hugging Face"
        self.assertEqual(opened.status_code, 200, opened.content)
        self.assertEqual(opened.json()["dataset_type"], "DocumentRecord")
        with mock.patch("hub.messages.send") as send:
            job = client.post(
                "/hub/imports/",
                {"dataset_instance_id": self.ds.pk, "kind": "inspect", "repo_id": "owner/name"},
                format="json",
            )
        self.assertEqual(job.status_code, 201, job.content)
        self.assertTrue(send.called)
        items = client.post(
            "/data/dataitems/get_data_items/",
            {"instance_ids": [self.ds.pk], "dataset_type": "DocumentRecord"},
            format="json",
        )
        self.assertEqual(items.status_code, 200)
        self.assertIn(b"org A record", items.content)
