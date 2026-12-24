"""P4-1a: the import job model, the ``/hub/imports/`` routes, who may use them and the limits (decision D6).

Who reaches what:

  route                                     who
  ----------------------------------------  ---------------------------------------------------------------------------
  POST /hub/imports/                        organisation owner and Admin of the dataset's organisation, superuser.
  GET  /hub/imports/?dataset_instance_id=   Manager, annotator, reviewer, super checker: 403. Owner or Admin of
  GET  /hub/imports/<id>/                   another organisation: 404. Not logged in: 401
  POST /hub/imports/<id>/cancel/

``hub-io`` is never called: ``hub.broker.send`` is patched, and no token exists anywhere. The cancel flag goes to the
test stack's hub Redis (``HUB_BROKER_URL``), which hub-io shares with Django and nothing else.
"""

import datetime
import json
import uuid
from unittest import mock

import redis
from django.conf import settings
from django.contrib import admin
from django.db import IntegrityError, transaction
from django.test import Client, override_settings
from django.utils import timezone

from dataset.models import DatasetInstance
from hub import broker, contract, limits
from hub.models import HubImportJob
from shoonya_backend import throttling

from .helpers import TenantTestCase
from .test_pipeline_migrations import sql_of, statements, target_table

URL = "/hub/imports/"
REPO = "HuggingFaceFW/fineweb-2"
SHA = "a" * 40
SPLITS = [
    {"config": "trp_Latn", "split": "train", "num_rows": 226},
    {"config": "trp_Latn", "split": "test", "num_rows": None},
]


def detail_url(job):
    return "%s%d/" % (URL, job.pk)


def cancel_url(job):
    return "%s%d/cancel/" % (URL, job.pk)


def mapping(**changes):
    value = {
        "columns": {"text": "text", "url": "source_url", "id": "doc_id"},
        "text_column": "text",
        "external_id_column": "id",
        "language": "Kokborok",
    }
    value.update(changes)
    return value


def flag_key(job):
    return "hubjob:%s:cancel" % job.job_key


class HubCase(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.admin_b = self.make_user(
            "admin@b.test", self.admin_a.role, org=self.other_org
        )
        self.ds = self.make_dataset("Docs A", self.org)
        # a manager who may read the dataset still may not import into it
        self.ds.users.add(self.manager)
        self.ds_text = self.make_dataset(
            "Sentences A", self.org, dataset_type="SentenceText"
        )
        self.ds_b = self.make_dataset("B data", self.other_org)

        self.real_send = broker.send
        sender = mock.patch.object(broker, "send")
        self.send = sender.start()
        self.addCleanup(sender.stop)

        self.redis = redis.Redis.from_url(settings.HUB_BROKER_URL)
        self.platform_redis = redis.Redis.from_url(settings.CELERY_BROKER_URL)
        self.addCleanup(self.drop_flags)

    def drop_flags(self):
        for key in self.redis.scan_iter("hubjob:*"):
            self.redis.delete(key)

    def make_dataset(self, name, organization, dataset_type="DocumentRecord", **extra):
        return DatasetInstance.objects.create(
            instance_name=name,
            organisation_id=organization,
            dataset_type=dataset_type,
            **extra
        )

    def make_job(self, kind="import", state="queued", ds=None, age_hours=0, **extra):
        ds = ds or self.ds
        values = dict(
            organization=ds.organisation_id,
            dataset_instance=ds,
            created_by=self.owner,
            kind=kind,
            repo_id=REPO,
            state=state,
            job_key=uuid.uuid4().hex,
        )
        values.update(extra)
        job = HubImportJob.objects.create(**values)
        then = timezone.now() - datetime.timedelta(hours=age_hours)
        changes = {"created_at": then} if age_hours else {}
        if state not in HubImportJob.ACTIVE_STATES and "finished_at" not in extra:
            changes["finished_at"] = then
        if changes:
            HubImportJob.objects.filter(pk=job.pk).update(**changes)
            job.refresh_from_db()
        return job

    def done_inspect(self, ds=None, **extra):
        values = dict(
            revision_sha=SHA,
            inspect_json={
                "revision_sha": SHA,
                "private": False,
                "gated": False,
                "license": "odc-by",
                "viewer": True,
                "splits": SPLITS,
            },
            source_license="odc-by",
        )
        values.update(extra)
        return self.make_job(kind="inspect", state="done", ds=ds, **values)

    def inspect_body(self, **changes):
        body = {"dataset_instance_id": self.ds.pk, "kind": "inspect", "repo_id": REPO}
        body.update(changes)
        return body

    def preview_body(self, **changes):
        body = self.inspect_body(kind="preview", config="trp_Latn", split="train")
        body.update(changes)
        return body

    def import_body(self, **changes):
        body = self.preview_body(
            kind="import", mapping=mapping(), options={"license_acknowledged": True}
        )
        body.update(changes)
        return body

    def post(self, user, body, url=URL):
        return self.client_for(user).post(url, body, format="json")

    def get(self, user, url):
        return self.client_for(user).get(url)

    def assert_refused(self, body, status=400, user=None):
        before = HubImportJob.objects.count()
        response = self.post(user or self.owner, body)
        self.assertEqual(response.status_code, status, response.content)
        self.assertEqual(HubImportJob.objects.count(), before)
        self.send.assert_not_called()
        return response

    def refused_actors(self):
        return {
            "manager": self.manager,
            "other manager": self.other_manager,
            "annotator": self.annotator,
            "reviewer": self.reviewer,
            "super checker": self.checker,
            "outsider": self.outsider,
        }


class RoleTests(HubCase):
    def test_owner_admin_and_superuser_may_create_an_import_job(self):
        for label, actor in (
            ("owner", self.owner),
            ("admin", self.admin_a),
            ("superuser", self.superuser),
        ):
            with self.subTest(label):
                HubImportJob.objects.all().delete()
                response = self.post(actor, self.inspect_body())
                self.assertEqual(response.status_code, 201, response.content)
                job = HubImportJob.objects.get(pk=response.data["id"])
                self.assertEqual(job.created_by, actor)
                self.assertEqual(job.organization, self.org)
                self.assertEqual(job.dataset_instance, self.ds)

    def test_no_other_role_may_create(self):
        for label, actor in self.refused_actors().items():
            for body in (self.inspect_body(), self.import_body()):
                with self.subTest(label, kind=body["kind"]):
                    self.assert_refused(body, status=403, user=actor)

    def test_a_manager_is_refused_before_the_dataset_is_looked_at(self):
        # 403 for every id, so a manager learns nothing about which datasets exist
        for dataset_id in (self.ds.pk, self.ds_b.pk, 999999):
            self.assert_refused(
                self.inspect_body(dataset_instance_id=dataset_id),
                status=403,
                user=self.manager,
            )

    def test_not_logged_in(self):
        job = self.make_job()
        client = self.client_for(None)
        for response in (
            client.post(URL, self.inspect_body(), format="json"),
            client.get(URL + "?dataset_instance_id=%d" % self.ds.pk),
            client.get(detail_url(job)),
            client.post(cancel_url(job)),
        ):
            self.assertEqual(response.status_code, 401)

    def test_another_organisation_does_not_see_the_dataset_or_its_jobs(self):
        job = self.make_job()
        for label, actor in (("owner B", self.other_owner), ("admin B", self.admin_b)):
            with self.subTest(label):
                self.assert_refused(self.inspect_body(), status=404, user=actor)
                for response in (
                    self.get(actor, URL + "?dataset_instance_id=%d" % self.ds.pk),
                    self.get(actor, detail_url(job)),
                    self.post(actor, {}, url=cancel_url(job)),
                ):
                    self.assertEqual(response.status_code, 404, response.content)
                    self.assertNotIn(REPO, response.content.decode())
        job.refresh_from_db()
        self.assertEqual(job.state, "queued")
        self.assertFalse(self.redis.exists(flag_key(job)))

    def test_read_and_cancel_routes_by_role(self):
        for label, actor in self.refused_actors().items():
            job = self.make_job(kind="preview")
            with self.subTest(label):
                for response in (
                    self.get(actor, URL + "?dataset_instance_id=%d" % self.ds.pk),
                    self.get(actor, detail_url(job)),
                    self.post(actor, {}, url=cancel_url(job)),
                ):
                    self.assertEqual(response.status_code, 403, response.content)
                    self.assertNotIn(REPO, response.content.decode())
                job.refresh_from_db()
                self.assertEqual(job.state, "queued")
        for label, actor in (
            ("owner", self.owner),
            ("admin", self.admin_a),
            ("superuser", self.superuser),
        ):
            job = self.make_job(kind="preview")
            with self.subTest(label):
                self.assertEqual(
                    self.get(
                        actor, URL + "?dataset_instance_id=%d" % self.ds.pk
                    ).status_code,
                    200,
                )
                self.assertEqual(self.get(actor, detail_url(job)).status_code, 200)
                self.assertEqual(
                    self.post(actor, {}, url=cancel_url(job)).status_code, 200
                )

    def test_a_job_whose_dataset_moved_to_another_organisation_is_seen_by_neither(self):
        job = self.make_job()
        DatasetInstance.objects.filter(pk=self.ds.pk).update(
            organisation_id=self.other_org
        )
        self.assertEqual(self.get(self.owner, detail_url(job)).status_code, 404)
        self.assertEqual(self.get(self.other_owner, detail_url(job)).status_code, 404)
        self.assertEqual(self.get(self.superuser, detail_url(job)).status_code, 200)

    def test_the_superuser_may_import_for_another_organisation_and_it_counts_there(
        self,
    ):
        response = self.post(
            self.superuser, self.inspect_body(dataset_instance_id=self.ds_b.pk)
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(
            HubImportJob.objects.get(pk=response.data["id"]).organization,
            self.other_org,
        )

    def test_a_dataset_of_another_type_or_none(self):
        self.assert_refused(self.inspect_body(dataset_instance_id=self.ds_text.pk))
        self.assert_refused(self.inspect_body(dataset_instance_id=999999), status=404)
        self.assert_refused(
            self.inspect_body(dataset_instance_id=self.ds_b.pk), status=404
        )
        for bad in (
            True,
            1.5,
            "%d " % self.ds.pk,
            "abc",
            -1,
            [self.ds.pk],
            {"id": self.ds.pk},
            None,
        ):
            with self.subTest(bad=bad):
                self.assert_refused(
                    self.inspect_body(dataset_instance_id=bad), status=404
                )

    def test_no_other_methods(self):
        job = self.make_job()
        client = self.client_for(self.owner)
        for method in ("put", "patch", "delete"):
            response = getattr(client, method)(detail_url(job), {}, format="json")
            self.assertEqual(response.status_code, 405, method)
        self.assertEqual(client.get(cancel_url(job)).status_code, 405)


class ValidationTests(HubCase):
    def test_repo_ids(self):
        for good in ("a/b", REPO, "A.b_c-d/e.f_g-h", "a" * 96 + "/" + "b" * 96):
            with self.subTest(good=good):
                self.assertEqual(
                    self.post(self.owner, self.inspect_body(repo_id=good)).status_code,
                    201,
                )
        self.send.reset_mock()
        for bad in (
            "../x",
            "a/..",
            "a/b/c",
            "a",
            "",
            "https://huggingface.co/a/b",
            "a/" + "b" * 97,
            "a" * 97 + "/b",
            "a/b\n",
            " a/b",
            "a/b?x=1",
            7,
            None,
            ["a/b"],
        ):
            with self.subTest(bad=bad):
                self.assert_refused(self.inspect_body(repo_id=bad))

    def test_revisions(self):
        for good in ("main", "v1.0", "refs/convert/parquet", SHA):
            with self.subTest(good=good):
                response = self.post(self.owner, self.inspect_body(revision=good))
                self.assertEqual(response.status_code, 201, response.content)
                self.assertEqual(response.data["revision"], good)
        self.send.reset_mock()
        for bad in (
            "a/../b",
            "a..b",
            "..",
            "-x",
            "a b",
            "main?x=1",
            "x" * 101,
            "",
            None,
            3,
        ):
            with self.subTest(bad=bad):
                self.assert_refused(self.inspect_body(revision=bad))

    def test_unknown_keys_are_refused_everywhere(self):
        self.done_inspect()
        self.assert_refused(self.inspect_body(token="hf_x"))
        self.assert_refused(self.inspect_body(url="https://example.test"))
        self.assert_refused(self.import_body(job_key="0" * 32))
        self.assert_refused(self.import_body(mapping=mapping(extra=1)))
        self.assert_refused(
            self.import_body(options={"license_acknowledged": True, "extra": 1})
        )
        self.assert_refused(
            self.import_body(
                options={"license_acknowledged": True, "dedupe": {"fuzzy": True}}
            )
        )
        filters = [{"column": "n", "op": "min", "value": 1, "extra": 1}]
        self.assert_refused(
            self.import_body(options={"license_acknowledged": True, "filters": filters})
        )

    def test_keys_that_belong_to_another_kind_are_refused(self):
        self.done_inspect()
        for key, value in (
            ("config", "trp_Latn"),
            ("split", "train"),
            ("mapping", mapping()),
            ("options", {}),
        ):
            with self.subTest(inspect_with=key):
                self.assert_refused(self.inspect_body(**{key: value}))
        for key, value in (("mapping", mapping()), ("options", {})):
            with self.subTest(preview_with=key):
                self.assert_refused(self.preview_body(**{key: value}))
        for missing in ("config", "split"):
            body = self.preview_body()
            del body[missing]
            with self.subTest(preview_without=missing):
                self.assert_refused(body)
        for missing in ("config", "split", "mapping", "options"):
            body = self.import_body()
            del body[missing]
            with self.subTest(import_without=missing):
                self.assert_refused(body)
        for missing in ("dataset_instance_id", "kind", "repo_id"):
            body = self.inspect_body()
            del body[missing]
            with self.subTest(without=missing):
                self.assert_refused(
                    body, status=404 if missing == "dataset_instance_id" else 400
                )
        for kind in ("export", "", None, 1, ["import"]):
            with self.subTest(kind=kind):
                self.assert_refused(self.inspect_body(kind=kind))

    def test_preview_and_import_need_a_checked_repository(self):
        for body in (self.preview_body(), self.import_body()):
            with self.subTest(body["kind"]):
                response = self.assert_refused(body)
                self.assertIn("Check", response.data["message"])
        # none of these is a finished check of this repository for this dataset
        self.done_inspect(ds=self.ds_b)
        self.done_inspect(ds=self.make_dataset("Docs A 2", self.org))
        self.done_inspect(repo_id="other/repo")
        self.done_inspect(revision_requested="v1")
        self.make_job(kind="inspect", state="failed", revision_sha=SHA)
        self.make_job(kind="inspect", state="running")
        self.assert_refused(self.preview_body())

    def test_the_commit_comes_from_the_latest_check(self):
        self.done_inspect(revision_sha="b" * 40, age_hours=2)
        self.done_inspect()
        response = self.post(self.owner, self.preview_body())
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.data["revision_sha"], SHA)
        self.assertEqual(response.data["source_license"], "odc-by")

    def test_a_revision_picks_its_check(self):
        self.done_inspect(revision_requested="v1", revision_sha="c" * 40)
        for revision in ("v1", "c" * 40):
            with self.subTest(revision=revision):
                response = self.post(self.owner, self.preview_body(revision=revision))
                self.assertEqual(response.status_code, 201, response.content)
                self.assertEqual(response.data["revision_sha"], "c" * 40)
        self.send.reset_mock()
        self.assert_refused(self.preview_body(revision="v2"))

    def test_config_and_split_must_be_ones_the_check_found(self):
        self.done_inspect()
        self.assert_refused(self.preview_body(config="ben_Beng"))
        self.assert_refused(self.preview_body(split="validation"))
        for key, bad in (
            ("config", "a/b"),
            ("config", ".."),
            ("split", "train-1"),
            ("config", 1),
            ("split", None),
        ):
            with self.subTest(key=key, bad=bad):
                self.assert_refused(self.preview_body(**{key: bad}))

    def test_import_needs_the_licence_acknowledged(self):
        self.done_inspect()
        for options in (
            {},
            {"license_acknowledged": False},
            {"license_acknowledged": "true"},
            {"license_acknowledged": 1},
        ):
            with self.subTest(options=options):
                self.assert_refused(self.import_body(options=options))

    def test_default_options_are_stored(self):
        self.done_inspect()
        response = self.post(self.owner, self.import_body())
        self.assertEqual(response.status_code, 201, response.content)
        options = response.data["options"]
        seed = options.pop("seed")
        self.assertTrue(0 <= seed <= 2**53 - 1)
        self.assertEqual(
            options,
            {
                "row_cap": 1000,
                "mode": "spread",
                "block_size": 100,
                "filters": [],
                "dedupe": {"exact": True, "near": False, "near_distance": 3},
                "license_acknowledged": True,
            },
        )

    def test_a_small_sample_is_still_spread_over_several_blocks(self):
        # the screen says "Blocks of neighbouring rows from all over the split": with blocks of 100 rows, a sample of
        # 100 rows or fewer was one block
        self.done_inspect()
        base = {"license_acknowledged": True}
        filters = [{"column": "n", "op": "min", "value": 1}]
        for extra, block_size in (
            ({"row_cap": 1}, 1),
            ({"row_cap": 50}, 5),
            ({"row_cap": 100}, 10),
            ({"row_cap": 101}, 11),
            ({"row_cap": 991}, 100),
            ({"row_cap": 20000}, 100),
            ({"row_cap": 50, "block_size": 100}, 100),  # what is asked for is kept
            # a filter leaves rows out, and the calls of one job are limited: small blocks would cover less of the split
            ({"row_cap": 50, "filters": filters}, 100),
        ):
            with self.subTest(options=extra):
                response = self.post(self.owner, self.import_body(options=dict(base, **extra)))
                self.assertEqual(response.status_code, 201, response.content)
                # the organisation's next import starts when this one is gone
                HubImportJob.objects.filter(pk=response.data["id"]).delete()
                self.assertEqual(response.data["options"]["block_size"], block_size)

    def test_row_cap(self):
        self.done_inspect()
        for bad in (20001, 10**12, 0, -1, 1.5, 10.0, True, "100", None):
            with self.subTest(row_cap=bad):
                self.assert_refused(
                    self.import_body(
                        options={"license_acknowledged": True, "row_cap": bad}
                    )
                )
        response = self.post(
            self.owner,
            self.import_body(options={"license_acknowledged": True, "row_cap": 20000}),
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.data["options"]["row_cap"], 20000)

    @override_settings(HUB_IMPORT_MAX_ROWS=500)
    def test_a_server_may_lower_the_row_cap(self):
        self.done_inspect()
        self.assert_refused(
            self.import_body(options={"license_acknowledged": True, "row_cap": 501})
        )
        response = self.post(self.owner, self.import_body())
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.data["options"]["row_cap"], 500)

    @override_settings(HUB_IMPORT_MAX_ROWS=10**9)
    def test_a_server_may_not_raise_the_row_cap_past_20000(self):
        self.done_inspect()
        self.assert_refused(
            self.import_body(options={"license_acknowledged": True, "row_cap": 20001})
        )

    def test_other_options(self):
        self.done_inspect()
        base = {"license_acknowledged": True}
        bad = [
            {"mode": "all"},
            {"mode": None},
            {"seed": -1},
            {"seed": 2**53},
            {"seed": "7"},
            {"seed": 1.0},
            {"block_size": 0},
            {"block_size": 1001},
            {"block_size": True},
            {"dedupe": []},
            {"dedupe": {"exact": "yes"}},
            {"dedupe": {"near": 1}},
            {"dedupe": {"near_distance": 7}},
            {"dedupe": {"near_distance": -1}},
            {"dedupe": {"near_distance": 1.0}},
            {"filters": {}},
            {"filters": [{"column": "n", "op": "min", "value": 1}] * 11},
            {"filters": [{"column": "n", "op": "regex", "value": "x"}]},
            {"filters": [{"column": "n", "op": "min", "value": "1"}]},
            {"filters": [{"column": "n", "op": "max", "value": True}]},
            {"filters": [{"column": "n", "op": "max", "value": 10**30}]},
            {"filters": [{"column": "n", "op": "len_min", "value": -1}]},
            {"filters": [{"column": "n", "op": "len_max", "value": 1.5}]},
            {"filters": [{"column": "n", "op": "equals", "value": None}]},
            {"filters": [{"column": "n", "op": "equals", "value": "x" * 1001}]},
            {"filters": [{"column": "", "op": "equals", "value": "x"}]},
            {"filters": [{"op": "equals", "value": "x"}]},
            {"filters": ["n>1"]},
        ]
        for extra in bad:
            with self.subTest(options=extra):
                self.assert_refused(self.import_body(options=dict(base, **extra)))
        self.assert_refused(self.import_body(options=[]))
        good = {
            "mode": "random",
            "seed": 7,
            "block_size": 1000,
            "dedupe": {"near": True, "near_distance": 6},
            "filters": [
                {"column": "language_score", "op": "min", "value": 0.9},
                {"column": "token_count", "op": "max", "value": 5000},
                {"column": "text", "op": "len_min", "value": 10},
                {"column": "text", "op": "len_max", "value": 100000},
                {"column": "dump", "op": "equals", "value": "CC-MAIN"},
            ],
        }
        response = self.post(self.owner, self.import_body(options=dict(base, **good)))
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.data["options"]["filters"], good["filters"])
        self.assertEqual(
            response.data["options"]["dedupe"],
            {"exact": True, "near": True, "near_distance": 6},
        )

    def test_mapping(self):
        self.done_inspect()
        many = {"c%d" % i: "k%d" % i for i in range(64)}
        many["c0"] = "text"
        for bad in (
            [],
            mapping(columns={}),
            mapping(columns=["text"]),
            mapping(columns={"text": "Text Key"}),
            mapping(columns={"text": "text", "a": "1a"}),
            mapping(columns={"text": "text", "a": 1}),
            mapping(columns={"text": "text", "a": "same", "b": "same"}),
            mapping(columns={"text": "text", "x" * 201: "a"}),
            mapping(columns={"text": "text", "a\nb": "a"}),
            mapping(columns=dict(many, one_more="one_more"), text_column="c0"),
            mapping(text_column="missing"),
            mapping(text_column="url"),
            mapping(text_column=None),
            mapping(external_id_column=""),
            mapping(external_id_column=1),
            mapping(language="Klingon"),
            mapping(language="Dhakaiya"),  # no longer offered
            mapping(language=None),
            mapping(language=["Bengali"]),
        ):
            with self.subTest(mapping=str(bad)[:80]):
                self.assert_refused(self.import_body(mapping=bad))
        for missing in ("columns", "text_column", "language"):
            value = mapping()
            del value[missing]
            with self.subTest(missing=missing):
                self.assert_refused(self.import_body(mapping=value))
        response = self.post(
            self.owner,
            self.import_body(
                mapping={"columns": many, "text_column": "c0", "language": "Bengali"}
            ),
        )
        self.assertEqual(response.status_code, 201, response.content)

    def test_text_the_database_cannot_hold_is_a_400_not_a_500(self):
        self.done_inspect()
        for bad in ("a\x00b", "a\ud800b"):
            bodies = (
                self.import_body(mapping=mapping(columns={"text": "text", bad: "a"})),
                self.import_body(mapping=mapping(external_id_column=bad)),
                self.import_body(
                    options={
                        "license_acknowledged": True,
                        "filters": [{"column": "n", "op": "equals", "value": bad}],
                    }
                ),
                self.inspect_body(repo_id=bad),
            )
            for body in bodies:
                with self.subTest(body=str(body)[:80]):
                    raw = json.dumps(body).encode("ascii")
                    response = self.client_for(self.owner).generic(
                        "POST", URL, raw, content_type="application/json"
                    )
                    self.assertEqual(response.status_code, 400, response.content)
        self.send.assert_not_called()

    def test_the_body_is_read_with_the_limited_parser(self):
        client = self.client_for(self.owner)
        big = json.dumps(self.inspect_body(repo_id="a" * 70000)).encode()
        deep = b'{"mapping":' + b"[" * 30 + b"]" * 30 + b"}"
        twice = b'{"kind":"inspect","kind":"import"}'
        for raw, content_type, status in (
            (big, "application/json", 413),
            (deep, "application/json", 400),
            (twice, "application/json", 400),
            (b"[1]", "application/json", 400),
            (b"kind=inspect", "application/x-www-form-urlencoded", 415),
        ):
            with self.subTest(status=status, raw=raw[:30]):
                response = client.generic("POST", URL, raw, content_type=content_type)
                self.assertEqual(response.status_code, status, response.content)
        self.assertEqual(HubImportJob.objects.count(), 0)

    def test_errors_do_not_quote_what_was_sent(self):
        response = self.assert_refused(self.inspect_body(repo_id="SECRET VALUE"))
        self.assertNotIn("SECRET", response.content.decode())


class LimitTests(HubCase):
    def setUp(self):
        super().setUp()
        self.done_inspect()

    def test_one_import_at_a_time_per_organisation(self):
        second = self.make_dataset("Docs A 2", self.org)
        self.done_inspect(ds=second)
        for state in ("queued", "running", "cancel_requested"):
            with self.subTest(state=state):
                job = self.make_job(state=state)
                self.assert_refused(self.import_body(), status=409)
                # also into another dataset of the same organisation, and for every importer
                self.assert_refused(
                    self.import_body(dataset_instance_id=second.pk),
                    status=409,
                    user=self.admin_a,
                )
                self.assert_refused(self.import_body(), status=409, user=self.superuser)
                job.delete()
        for state in ("done", "failed", "cancelled"):
            self.make_job(state=state)
        response = self.post(self.owner, self.import_body())
        self.assertEqual(response.status_code, 201, response.content)

    def test_checks_and_previews_are_not_imports(self):
        self.make_job(state="running")
        self.assertEqual(self.post(self.owner, self.inspect_body()).status_code, 201)
        self.assertEqual(self.post(self.owner, self.preview_body()).status_code, 201)
        HubImportJob.objects.all().delete()
        self.done_inspect()
        self.make_job(kind="preview", state="running")
        self.make_job(kind="inspect", state="queued")
        self.assertEqual(self.post(self.owner, self.import_body()).status_code, 201)

    def test_another_organisation_is_not_blocked(self):
        self.make_job(state="running")
        self.done_inspect(ds=self.ds_b)
        response = self.post(
            self.other_owner, self.import_body(dataset_instance_id=self.ds_b.pk)
        )
        self.assertEqual(response.status_code, 201, response.content)

    def test_the_database_itself_holds_one_active_import(self):
        self.make_job(state="running")
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make_job(state="queued")

    def test_two_requests_at_once_leave_one_import(self):
        """The check before the insert passes for both; the unique index refuses the second."""
        self.make_job(state="queued")
        with mock.patch.object(limits, "has_active_import", return_value=False):
            self.assert_refused(self.import_body(), status=409)

    def capped(self, rows):
        return self.import_body(options={"license_acknowledged": True, "row_cap": rows})

    def test_rows_per_day(self):
        self.assertEqual(settings.HUB_IMPORT_DAILY_ROWS, 100000)
        oldest = self.make_job(state="done", rows_accepted=40000, age_hours=20)
        self.make_job(state="failed", rows_accepted=39000, age_hours=2)
        self.make_job(state="cancelled", rows_accepted=20000, age_hours=1)
        # not counted: older than a day, another organisation, not an import
        self.make_job(state="done", rows_accepted=90000, age_hours=25)
        self.make_job(state="done", rows_accepted=90000, ds=self.ds_b)
        self.make_job(kind="preview", state="done", rows_accepted=90000)

        response = self.assert_refused(self.capped(1001), status=429)
        expected = oldest.finished_at + datetime.timedelta(hours=24)
        self.assertEqual(
            response.data["retry_at"], expected.strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        self.assertAlmostEqual(int(response["Retry-After"]), 4 * 3600, delta=60)
        self.assertEqual(response.data["rows_left"], 1000)

        response = self.post(self.owner, self.capped(1000))
        self.assertEqual(response.status_code, 201, response.content)

    def test_the_reset_time_is_when_enough_rows_are_free(self):
        self.make_job(state="done", rows_accepted=1000, age_hours=20)
        second = self.make_job(state="done", rows_accepted=99000, age_hours=10)
        response = self.assert_refused(self.capped(20000), status=429)
        expected = second.finished_at + datetime.timedelta(hours=24)
        self.assertEqual(
            response.data["retry_at"], expected.strftime("%Y-%m-%dT%H:%M:%SZ")
        )

    def test_the_day_counts_from_when_the_rows_were_saved_not_from_when_the_job_was_asked_for(
        self,
    ):
        """Security review L3: rows of a job created over a day ago were not counted."""
        hour_ago = timezone.now() - datetime.timedelta(hours=1)
        job = self.make_job(
            state="done", rows_accepted=100000, age_hours=30, finished_at=hour_ago
        )
        response = self.assert_refused(self.capped(1), status=429)
        expected = hour_ago + datetime.timedelta(hours=24)
        self.assertEqual(
            response.data["retry_at"], expected.strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        HubImportJob.objects.filter(pk=job.pk).update(
            finished_at=hour_ago - datetime.timedelta(hours=24)
        )
        self.assertEqual(self.post(self.owner, self.capped(1)).status_code, 201)

    def test_rows_of_a_job_that_has_not_ended_always_count(self):
        # it blocks the next import anyway; the daily limit must not depend on that
        self.make_job(state="running", rows_accepted=100000, age_hours=30)
        rows_left, retry_at = limits.over_daily_limit(self.org.pk, 1, timezone.now())
        self.assertEqual(rows_left, 0)
        self.assertGreater(retry_at, timezone.now() + datetime.timedelta(hours=23))

    def test_the_daily_limit_holds_for_the_superuser_too(self):
        self.make_job(state="done", rows_accepted=100000)
        self.assert_refused(self.capped(1), status=429, user=self.superuser)
        self.assertEqual(self.post(self.owner, self.inspect_body()).status_code, 201)

    def test_creating_jobs_is_throttled_per_user(self):
        throttling.store.clear()
        with mock.patch.object(throttling.HubJobThrottle, "rate", "3/min"):
            codes = [
                self.post(self.owner, self.inspect_body()).status_code for _ in range(4)
            ]
            self.assertEqual(codes, [201, 201, 201, 429])
            self.assertEqual(
                self.post(self.admin_a, self.inspect_body()).status_code, 201
            )
            # reading is not counted
            self.assertEqual(
                self.get(
                    self.owner, URL + "?dataset_instance_id=%d" % self.ds.pk
                ).status_code,
                200,
            )


class MessageTests(HubCase):
    def sent(self):
        self.send.assert_called_once()
        name, arguments = self.send.call_args[0]
        contract.validate(name, arguments)
        return name, arguments[0]

    def test_inspect(self):
        response = self.post(self.owner, self.inspect_body())
        job = HubImportJob.objects.get(pk=response.data["id"])
        self.assertRegex(job.job_key, r"^[0-9a-f]{32}$")
        self.assertEqual(
            self.sent(),
            (
                "hubio.inspect",
                {"job_id": job.pk, "job_key": job.job_key, "repo_id": REPO},
            ),
        )

    def test_inspect_of_a_revision(self):
        self.post(self.owner, self.inspect_body(revision="v1"))
        self.assertEqual(self.sent()[1]["revision"], "v1")

    def test_preview(self):
        self.done_inspect()
        response = self.post(self.owner, self.preview_body())
        job = HubImportJob.objects.get(pk=response.data["id"])
        self.assertEqual(
            self.sent(),
            (
                "hubio.preview",
                {
                    "job_id": job.pk,
                    "job_key": job.job_key,
                    "repo_id": REPO,
                    "revision_sha": SHA,
                    "config": "trp_Latn",
                    "split": "train",
                },
            ),
        )

    def test_import_has_only_the_spec(self):
        self.done_inspect()
        options = {
            "license_acknowledged": True,
            "seed": 7,
            "mode": "head",
            "dedupe": {"near": True},
        }
        response = self.post(self.owner, self.import_body(options=options))
        job = HubImportJob.objects.get(pk=response.data["id"])
        self.assertEqual(
            self.sent(),
            (
                "hubio.fetch",
                {
                    "job_id": job.pk,
                    "job_key": job.job_key,
                    "repo_id": REPO,
                    "revision_sha": SHA,
                    "config": "trp_Latn",
                    "split": "train",
                    "mapping": {
                        "columns": {
                            "text": "text",
                            "url": "source_url",
                            "id": "doc_id",
                        },
                        "text_column": "text",
                        "external_id_column": "id",
                    },
                    "options": {
                        "row_cap": 1000,
                        "mode": "head",
                        "seed": 7,
                        "block_size": 100,
                        "filters": [],
                    },
                },
            ),
        )
        # what Django keeps and hub-io is not told
        self.assertEqual(job.mapping_json["language"], "Kokborok")
        self.assertTrue(job.options_json["dedupe"]["near"])
        # no user, address or token travels
        wire = json.dumps(self.send.call_args[0][1])
        for secret in (self.owner.email, "token", "hf_", "Kokborok", "dataset"):
            self.assertNotIn(secret, wire)

    def test_the_message_and_the_flag_go_to_hub_ios_redis(self):
        """Not to the platform's broker, which hub-io cannot reach."""
        self.send.side_effect = self.real_send
        queue = contract.QUEUES["to_hubio"]
        for client in (self.redis, self.platform_redis):
            client.delete(queue)
            self.addCleanup(client.delete, queue)
        response = self.post(self.owner, self.inspect_body())
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(self.redis.llen(queue), 1)
        message = json.loads(self.redis.lindex(queue, 0))
        self.assertEqual(message["headers"]["task"], "hubio.inspect")
        self.assertEqual(self.platform_redis.llen(queue), 0)

        job = HubImportJob.objects.get(pk=response.data["id"])
        self.assertEqual(
            self.post(self.owner, {}, url=cancel_url(job)).status_code, 200
        )
        self.assertTrue(self.redis.exists(flag_key(job)))
        self.assertFalse(self.platform_redis.exists(flag_key(job)))

    @override_settings(HUB_BROKER_URL="")
    def test_with_hub_io_switched_off_a_new_job_fails_at_once(self):
        self.send.side_effect = self.real_send
        response = self.post(self.owner, self.inspect_body())
        self.assertEqual(response.status_code, 503, response.content)
        self.assertEqual(HubImportJob.objects.get().state, "failed")

    def test_a_broker_failure_fails_the_job_and_does_not_block(self):
        self.done_inspect()
        self.send.side_effect = ConnectionError("redis://secret-host:6379 refused")
        response = self.post(self.owner, self.import_body())
        self.assertEqual(response.status_code, 503, response.content)
        self.assertNotIn("secret-host", response.content.decode())
        job = HubImportJob.objects.get(kind="import")
        self.assertEqual(job.state, "failed")
        self.assertIsNotNone(job.finished_at)
        self.assertNotIn("secret-host", job.error_message)
        self.send.side_effect = None
        self.assertEqual(self.post(self.owner, self.import_body()).status_code, 201)


class CancelTests(HubCase):
    def test_cancel_sets_flag_and_state(self):
        for state in ("queued", "running"):
            job = self.make_job(state=state, kind="preview")
            with self.subTest(state=state):
                response = self.post(self.owner, {}, url=cancel_url(job))
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(response.data["state"], "cancel_requested")
                job.refresh_from_db()
                self.assertEqual(job.state, "cancel_requested")
                self.assertTrue(self.redis.exists(flag_key(job)))
                self.assertGreater(self.redis.ttl(flag_key(job)), 3 * 3600)
                # a second press is not an error
                self.assertEqual(
                    self.post(self.owner, {}, url=cancel_url(job)).status_code, 200
                )

    def test_a_finished_job_cannot_be_cancelled(self):
        for state in ("done", "failed", "cancelled"):
            job = self.make_job(state=state)
            with self.subTest(state=state):
                self.assertEqual(
                    self.post(self.owner, {}, url=cancel_url(job)).status_code, 409
                )
                job.refresh_from_db()
                self.assertEqual(job.state, state)
                self.assertFalse(self.redis.exists(flag_key(job)))

    def test_with_hub_io_switched_off_cancel_answers_503(self):
        job = self.make_job(state="running")
        with self.settings(HUB_BROKER_URL=""):
            response = self.post(self.owner, {}, url=cancel_url(job))
        self.assertEqual(response.status_code, 503, response.content)
        job.refresh_from_db()
        self.assertEqual(job.state, "running")

    def test_without_redis_nothing_changes(self):
        job = self.make_job(state="running")
        with mock.patch(
            "hub.broker.redis_client",
            side_effect=redis.ConnectionError("secret-host"),
        ):
            response = self.post(self.owner, {}, url=cancel_url(job))
        self.assertEqual(response.status_code, 503, response.content)
        self.assertNotIn("secret-host", response.content.decode())
        job.refresh_from_db()
        self.assertEqual(job.state, "running")


class ReadTests(HubCase):
    def test_detail(self):
        preview = {
            "columns": [{"name": "text", "type": "string"}],
            "rows": [{"text": "<script>x</script>"}],
        }
        job = self.make_job(
            kind="preview",
            state="done",
            preview_json=preview,
            revision_sha=SHA,
            config="trp_Latn",
            split="train",
        )
        response = self.get(self.owner, detail_url(job))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(
            sorted(data),
            sorted(
                [
                    "id",
                    "kind",
                    "state",
                    "dataset_instance_id",
                    "repo_id",
                    "revision",
                    "revision_sha",
                    "config",
                    "split",
                    "mapping",
                    "options",
                    "progress",
                    "inspect",
                    "preview",
                    "source_license",
                    "gated",
                    "error_message",
                    "created_by",
                    "created_at",
                    "finished_at",
                ]
            ),
        )
        self.assertEqual(data["preview"], preview)
        self.assertIsNone(data["inspect"])
        self.assertEqual(data["created_by"], self.owner.pk)
        self.assertNotIn(job.job_key, response.content.decode())
        self.assertNotIn(self.owner.email, response.content.decode())

    def test_list_is_of_one_dataset_newest_first_and_paginated(self):
        old = self.make_job(state="done", age_hours=3)
        new = self.make_job(
            kind="inspect", state="done", inspect_json={"splits": SPLITS}
        )
        middle = self.make_job(state="failed", age_hours=1)
        self.make_job(state="done", ds=self.make_dataset("Docs A 2", self.org))
        self.make_job(state="done", ds=self.ds_b)
        response = self.get(self.owner, URL + "?dataset_instance_id=%d" % self.ds.pk)
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data["count"], 3)
        self.assertEqual(
            [row["id"] for row in data["results"]], [new.pk, middle.pk, old.pk]
        )
        # the long results are on the job's own page only
        self.assertNotIn("inspect", data["results"][0])
        self.assertNotIn("preview", data["results"][0])
        page = self.get(
            self.owner, URL + "?dataset_instance_id=%d&records=2&page=2" % self.ds.pk
        ).json()
        self.assertEqual([row["id"] for row in page["results"]], [old.pk])

    def test_list_needs_the_dataset(self):
        self.make_job()
        for query, status in (
            ("", 404),
            ("?dataset_instance_id=abc", 404),
            ("?dataset_instance_id=999999", 404),
            ("?dataset_instance_id=%d" % self.ds_b.pk, 404),
        ):
            with self.subTest(query=query):
                self.assertEqual(self.get(self.owner, URL + query).status_code, status)

    def test_django_admin_lists_the_jobs_read_only(self):
        model_admin = admin.site._registry[HubImportJob]
        request = mock.Mock(user=self.superuser)
        self.assertFalse(model_admin.has_add_permission(request))
        self.assertFalse(model_admin.has_change_permission(request))
        self.assertEqual(str(HubImportJob._meta.verbose_name_plural), "Hub import jobs")


class DeletedDatasetTests(HubCase):
    """A job outlives its dataset: the limits count rows and running imports by organisation (security review M2)."""

    def delete_dataset(self, ds):
        response = self.client_for(self.owner).delete("/data/instances/%d/" % ds.pk)
        self.assertEqual(response.status_code, 204, response.content)

    def test_deleting_a_dataset_frees_neither_the_daily_limit_nor_the_running_import(
        self,
    ):
        spent = self.make_job(state="done", rows_accepted=100000)
        running = self.make_job(state="running")
        self.delete_dataset(self.ds)
        for job in (spent, running):
            job = HubImportJob.objects.get(pk=job.pk)
            self.assertIsNone(job.dataset_instance_id)
            self.assertEqual(job.organization, self.org)

        second = self.make_dataset("Docs A 2", self.org)
        self.done_inspect(ds=second)
        body = self.import_body(dataset_instance_id=second.pk)
        self.assert_refused(body, status=409)
        HubImportJob.objects.filter(pk=running.pk).update(
            state="done", finished_at=timezone.now()
        )
        self.assert_refused(body, status=429)

    def test_its_owner_and_admin_may_still_read_and_cancel_the_job(self):
        job = self.make_job(state="running")
        self.delete_dataset(self.ds)
        for label, actor in (
            ("owner", self.owner),
            ("admin", self.admin_a),
            ("superuser", self.superuser),
        ):
            with self.subTest(label):
                response = self.get(actor, detail_url(job))
                self.assertEqual(response.status_code, 200, response.content)
                self.assertIsNone(response.data["dataset_instance_id"])
        for label, actor, status in (
            ("owner B", self.other_owner, 404),
            ("admin B", self.admin_b, 404),
            ("manager", self.manager, 403),
            ("annotator", self.annotator, 403),
        ):
            with self.subTest(label):
                self.assertEqual(self.get(actor, detail_url(job)).status_code, status)
                self.assertEqual(
                    self.post(actor, {}, url=cancel_url(job)).status_code, status
                )
        response = self.post(self.owner, {}, url=cancel_url(job))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.data["state"], "cancel_requested")

    def test_django_admin_shows_a_job_without_a_dataset(self):
        job = self.make_job(state="done")
        self.delete_dataset(self.ds)
        client = Client()
        client.force_login(self.superuser)
        for url in (
            "/admin/hub/hubimportjob/",
            "/admin/hub/hubimportjob/%d/change/" % job.pk,
        ):
            with self.subTest(url=url):
                self.assertEqual(client.get(url).status_code, 200)


class OptionsTests(HubCase):
    """OPTIONS answered 500 on the list and cancel routes (security review L1)."""

    def urls(self):
        job = self.make_job(kind="preview")
        return (URL, detail_url(job), cancel_url(job))

    def test_options_is_not_allowed(self):
        for url in self.urls():
            for actor, status in (
                (self.owner, 405),
                (self.superuser, 405),
                (self.manager, 403),
                (None, 401),
            ):
                with self.subTest(url=url, status=status):
                    self.assertEqual(
                        self.client_for(actor).options(url).status_code, status
                    )

    def test_the_browsers_preflight_still_passes(self):
        for url in self.urls():
            with self.subTest(url=url):
                response = self.client_for(None).options(
                    url,
                    HTTP_ORIGIN="https://app.example.test",
                    HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
                )
                self.assertEqual(response.status_code, 200)
                self.assertIn("POST", response["Access-Control-Allow-Methods"])


class MigrationTests(TenantTestCase):
    def test_the_first_hub_migration_only_adds_its_own_table(self):
        listing = statements(sql_of("hub", "0001_initial"))
        self.assertTrue(listing)
        for statement in listing:
            with self.subTest(statement=statement[:90]):
                self.assertEqual(
                    target_table(statement), "hub_hubimportjob", statement[:200]
                )
                self.assertRegex(
                    statement,
                    r"^(CREATE TABLE|CREATE (UNIQUE )?INDEX|ALTER TABLE \"hub_hubimportjob\" ADD CONSTRAINT)",
                )
