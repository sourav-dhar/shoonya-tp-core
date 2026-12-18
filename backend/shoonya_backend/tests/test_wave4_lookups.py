"""Wave 4, I1: request keys must never become arbitrary database lookups.

Before: ``search_<anything>`` (``/task/``, ``/projects/<id>/next/``, ``get_project_tasks``) and ``filter_string`` /
``search_keys`` (``get_data_items``, project creation, the ``schedule_*`` jobs) were passed to the ORM as keyword
arguments. A key such as ``project_id__created_by__password`` let an annotator test password hashes, and an owner
extracted the superuser's hash character by character. The lookups now go through ``filters/lookups.py`` and
``utils/search.py``, which accept only plain columns (and keys of the task's own ``data`` / of a JSON column of the
item model), never relations.
"""
from unittest import mock

from django.http import QueryDict

from dataset.models import DatasetInstance, SentenceText
from projects.models import Project
from tasks.models import Task
from users.models import User
from utils.search import process_search_query

from .helpers import TenantTestCase


def total(response):
    return response.json().get("total_count")


class LookupWhitelistUnitTests(TenantTestCase):
    # the module under test does not exist before wave 4: imported lazily so that the other tests still load
    def setUp(self):
        super().setUp()
        from filters import lookups

        self.LookupRefused = lookups.LookupRefused
        self.clean_lookups = lookups.clean_lookups
        self.parse_filter_string = lookups.parse_filter_string

    def test_allowed_shapes(self):
        for key in (
            "language",
            "language__icontains",
            "text__istartswith",
            "id__gte",
            "metadata_json__source",
            "metadata_json__source__icontains",
            "metadata_json__a__b__c",
        ):
            self.assertEqual(self.clean_lookups({key: "x"}, SentenceText), {key: "x"}, key)

    def test_refused_shapes(self):
        bad = [
            "instance_id__organisation_id__user__password__startswith",  # relation traversal
            "instance_id",  # foreign key
            "instance_id__icontains",
            "task",  # reverse relation / unknown
            "text__regex",  # operator outside the list
            "text__search",
            "text__in",
            "text__unaccent__icontains",
            "language__nope__icontains",  # nested key on a non-JSON column
            "metadata_json__a__b__c__d",  # deeper than three levels
            "metadata_json__a b__" + "x" * 80,  # over-long JSON key
            "password",
            "__class__",
            "",
            "text " + "x" * 200,
        ]
        for key in bad:
            with self.assertRaises(self.LookupRefused, msg=key):
                self.clean_lookups({key: "x"}, SentenceText)

    def test_limits(self):
        with self.assertRaises(self.LookupRefused):
            self.clean_lookups({"text__icontains": "x" * 501}, SentenceText)
        with self.assertRaises(self.LookupRefused):
            self.clean_lookups({"id__gte%d" % i: "1" for i in range(11)}, SentenceText)
        with self.assertRaises(self.LookupRefused):
            self.parse_filter_string("a=b&" * 20, None)
        with self.assertRaises(self.LookupRefused):
            self.parse_filter_string("language=" + "x" * 5000, SentenceText)

    def test_filter_string_parsing(self):
        self.assertEqual(self.parse_filter_string("", SentenceText), {})
        self.assertEqual(self.parse_filter_string(None, SentenceText), {})
        self.assertEqual(
            self.parse_filter_string("language=Hindi&text__icontains=a%20b", SentenceText),
            {"language": "Hindi", "text__icontains": "a b"},
        )
        with self.assertRaises(self.LookupRefused):
            self.parse_filter_string("instance_id__organisation_id__user__is_superuser=true", SentenceText)
        # syntax-only check (no model yet): known dataset columns pass, user lookups do not
        self.assertEqual(self.parse_filter_string("language=Hindi", None), {"language": "Hindi"})
        with self.assertRaises(self.LookupRefused):
            self.parse_filter_string("user__password__startswith=p", None)

    def test_search_query_only_honours_task_data_keys_and_id(self):
        query = QueryDict(
            "search_text=hello&search_id=7&search_id__gt=1"
            "&search_project_id__created_by__password=pbkdf2&search_data__text=x"
            "&search_organization_id__user__password__startswith=p&search_unknown=1&search_=x"
        )
        self.assertEqual(
            process_search_query(query, "data", ["text"]),
            {"data__text__icontains": "hello", "id": 7},
        )
        self.assertEqual(process_search_query(QueryDict("search_text=" + "x" * 501), "data", ["text"]), {})


class SearchQueryOracleTests(TenantTestCase):
    """The reviewer's SearchParamOracleProbe / SearchOracleOtherProjectProbe, now expecting no oracle."""

    def count(self, client, key, value, extra=""):
        r = client.get(
            f"/task/?project_id={self.project_a.id}&annotation_status=['unlabeled']&search_{key}={value}{extra}"
        )
        self.assertNotEqual(r.status_code, 500, r.content[:200])
        return r.status_code, total(r)

    def test_password_hash_of_a_colleague_cannot_be_tested(self):
        c = self.client_for(self.annotator)
        baseline = self.count(c, "nothing", "x")
        for key in (
            "project_id__created_by__password",
            "project_id__organization_id__user__password__startswith",
            "annotation_users__password",
        ):
            good = self.count(c, key, "pbkdf2_sha256")
            bad = self.count(c, key, "zz-not-a-hash")
            self.assertEqual(good, bad, key)
            self.assertEqual(good, baseline, key)

    def test_superuser_hash_cannot_be_extracted(self):
        from urllib.parse import quote

        c = self.client_for(self.annotator)
        key = "project_id__organization_id__user__password"
        su = "&search_project_id__organization_id__user__is_superuser=true"
        real = User.objects.get(pk=self.superuser.pk).password
        right = quote(real[:30], safe="")  # the genuine first 30 characters of the hash
        wrong = quote("zz" + real[2:30], safe="")
        self.assertEqual(self.count(c, key, right, su), self.count(c, key, wrong, su))

    def test_task_text_of_a_project_the_caller_is_not_in_cannot_be_tested(self):
        other = Project.objects.create(
            title="Hidden project", organization_id=self.org, workspace_id=self.ws_a2,
            created_by=self.owner, is_published=True,
        )
        Task.objects.create(project_id=other, data={"text": "confidential-salary-figures"})
        c = self.client_for(self.annotator)
        key = "project_id__organization_id__project__tasks__data__text"
        self.assertEqual(
            self.count(c, key, "confidential-salary"), self.count(c, key, "no-such-text-anywhere")
        )

    def test_search_on_a_data_column_still_works(self):
        Task.objects.filter(pk=self.task_a.pk).update(data={"text": "findable words"})
        c = self.client_for(self.annotator)
        self.assertEqual(self.count(c, "text", "findable")[1], 1)
        self.assertEqual(self.count(c, "text", "absent")[1], 0)
        self.assertEqual(self.count(c, "id", self.task_a.id)[1], 1)

    def test_other_task_listings_use_the_same_filter(self):
        """next / get_project_tasks / the review and super-check lists also refuse relation keys."""
        c = self.client_for(self.annotator)
        for url in (
            f"/projects/{self.project_a.id}/next/?search_project_id__created_by__password=pbkdf2",
            f"/projects/{self.project_a.id}/get_project_tasks/?search_project_id__created_by__password=pbkdf2",
            f"/task/?project_id={self.project_a.id}&annotation_status=['labeled']"
            "&search_project_id__created_by__password=pbkdf2",
            f"/task/?project_id={self.project_a.id}&review_status=['accepted']"
            "&search_project_id__created_by__password=pbkdf2",
        ):
            self.assertNotEqual(c.get(url).status_code, 500, url)


class DatasetFilterTests(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.ds = DatasetInstance.objects.create(
            instance_name="A data", organisation_id=self.org, dataset_type="SentenceText"
        )
        self.item1 = SentenceText.objects.create(
            instance_id=self.ds, language="Hindi", text="alpha beta", metadata_json={"source": "web"}
        )
        self.item2 = SentenceText.objects.create(
            instance_id=self.ds, language="English", text="gamma", metadata_json={"source": "book"}
        )

    def get_items(self, user=None, **body):
        body.setdefault("instance_ids", [self.ds.pk])
        return self.client_for(user or self.owner).post(
            "/data/dataitems/get_data_items/", body, format="json"
        )

    def count(self, response):
        return response.json().get("count")

    def test_legitimate_filters_still_work(self):
        self.assertEqual(self.count(self.get_items()), 2)
        self.assertEqual(self.count(self.get_items(filter_string="language=Hindi")), 1)
        self.assertEqual(self.count(self.get_items(filter_string="text__icontains=GAMMA")), 1)
        self.assertEqual(self.count(self.get_items(filter_string="text__startswith=alpha&language=Hindi")), 1)
        self.assertEqual(self.count(self.get_items(filter_string="metadata_json__source=book")), 1)
        self.assertEqual(self.count(self.get_items(search_keys={"text": "beta"})), 1)
        self.assertEqual(self.count(self.get_items(search_keys={"language": "eng"})), 1)

    def test_password_hash_and_superuser_extraction_are_refused(self):
        real = User.objects.get(pk=self.superuser.pk).password
        for fs in (
            "instance_id__organisation_id__user__is_superuser=true"
            "&instance_id__organisation_id__user__password__startswith=pbkdf2_sha256",
            "instance_id__created_by__password__startswith=pbkdf2",
            "instance_id__organisation_id__user__password__regex=.*",
            "text__unaccent__icontains=x",
        ):
            r = self.get_items(filter_string=fs)
            self.assertEqual(r.status_code, 400, fs)
            self.assertNotIn(real[:20], r.content.decode())
            self.assertIsNone(r.json().get("count"), fs)

    def test_char_by_char_probe_gets_no_signal(self):
        known = "pbkdf2_sha256$"
        answers = set()
        for ch in "$pz":
            fs = (
                "instance_id__organisation_id__user__is_superuser=true"
                "&instance_id__organisation_id__user__password__startswith=" + (known + ch).replace("$", "%24")
            )
            r = self.get_items(filter_string=fs)
            answers.add((r.status_code, r.json().get("count")))
        self.assertEqual(answers, {(400, None)})

    def test_search_keys_cannot_name_relations(self):
        for key in ("instance_id", "instance_id__organisation_id__user__password", "nope", "text__regex"):
            r = self.get_items(search_keys={key: "x"})
            self.assertEqual(r.status_code, 400, key)
        r = self.get_items(search_keys=["text"])
        self.assertEqual(r.status_code, 400)

    def test_download_filters_only_use_plain_columns(self):
        c = self.client_for(self.owner)
        ok = c.get(f"/data/instances/{self.ds.pk}/download/?language=Hindi")
        self.assertEqual(ok.status_code, 200)
        for key in ("instance_id", "task", "instance_id__organisation_id__user__password"):
            r = c.get(f"/data/instances/{self.ds.pk}/download/?{key}=x")
            self.assertEqual(r.status_code, 400, key)


class StoredAndScheduledFilterTests(TenantTestCase):
    BAD = "instance_id__organisation_id__user__password__startswith=pbkdf2"

    def create(self, **fields):
        ds = DatasetInstance.objects.create(
            instance_name="A data", organisation_id=self.org, dataset_type="SentenceText"
        )
        body = {
            "title": "New", "description": "d", "organization_id": self.org.id, "workspace_id": self.ws_a.id,
            "project_type": "MonolingualTranslation", "project_mode": "Annotation", "dataset_id": [ds.pk],
            "sampling_mode": "f",
        }
        body.update(fields)
        return self.client_for(self.owner).post("/projects/", body, format="json")

    def test_project_creation_refuses_a_bad_filter_string_and_queues_nothing(self):
        before = Project.objects.count()
        with mock.patch("projects.views.create_parameters_for_task_creation.delay") as job:
            r = self.create(filter_string=self.BAD)
            self.assertEqual(r.status_code, 400, r.content)
            self.assertFalse(job.called)
        self.assertEqual(Project.objects.count(), before)

    def test_project_creation_with_a_normal_filter_string_still_works(self):
        with mock.patch("projects.views.create_parameters_for_task_creation.delay") as job:
            r = self.create(filter_string="language=Hindi&text__icontains=a")
            self.assertIn(r.status_code, (200, 201), r.content)
            self.assertTrue(job.called)

    def test_patching_a_project_with_a_bad_filter_string_is_refused(self):
        r = self.client_for(self.owner).patch(
            f"/projects/{self.project_a.id}/", {"filter_string": self.BAD}, format="json"
        )
        self.assertEqual(r.status_code, 400, r.content)
        self.project_a.refresh_from_db()
        self.assertNotIn("password", self.project_a.filter_string or "")

    def test_a_bad_stored_filter_string_is_never_executed(self):
        from projects.tasks import filter_data_items

        ds = DatasetInstance.objects.create(
            instance_name="A data", organisation_id=self.org, dataset_type="SentenceText"
        )
        SentenceText.objects.create(instance_id=ds, language="Hindi", text="x")
        from filters.lookups import LookupRefused

        with self.assertRaises(LookupRefused):
            filter_data_items("MonolingualTranslation", [ds.pk], self.BAD)
        self.assertEqual(len(filter_data_items("MonolingualTranslation", [ds.pk], "language=Hindi")), 1)

    def test_schedule_jobs_refuse_a_bad_filter_string(self):
        ds = DatasetInstance.objects.create(
            instance_name="A data", organisation_id=self.org, dataset_type="SentenceText"
        )
        org = {"organization_id": self.org.id}
        bodies = {
            "/functions/schedule_ocr_prediction_json_population": dict(org, dataset_instance_id=ds.pk),
            "/functions/schedule_draft_data_json_population": dict(org, dataset_instance_id=ds.pk, fields_list="text"),
            "/functions/schedule_asr_prediction_json_population": dict(org, dataset_instance_id=ds.pk),
            "/functions/automated_sentence_text_translation_job": dict(
                org, input_dataset_instance_id=ds.pk, output_dataset_instance_id=ds.pk, languages="['Hindi']"
            ),
        }
        with mock.patch("celery.app.task.Task.apply_async") as queued:
            for url, body in bodies.items():
                r = self.client_for(self.owner).post(url, dict(body, filter_string=self.BAD), format="json")
                self.assertEqual(r.status_code, 400, (url, r.content[:200]))
            self.assertFalse(queued.called)
