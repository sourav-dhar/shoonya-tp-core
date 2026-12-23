"""Dataset upload robustness.

1. The upload task is bound (it used ``self`` without ``bind=True``: a ``NameError`` replaced the list of bad rows)
   and a failed import answers a bounded, structured report: row number, column, message.
2. The same file content cannot be uploaded twice into one dataset instance (every row would be duplicated),
   unless the owner forces it; the history is readable by the organisation owner.
4. A JSON/YAML upload of a ``metadata_json`` column gets a clear message.
"""
import ast
import hashlib
import json
import pathlib
import threading
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TransactionTestCase
from django_celery_results.models import TaskResult

from dataset.models import DatasetInstance, SentenceText

from .helpers import TenantTestCase

TASK = "dataset.tasks.upload_data_to_data_instance"
GOOD = (
    "language,text,metadata_json\n"
    'English,first,"{""tier"": ""A""}"\n'
    'Bengali,second,"{""tier"": ""A""}"\n'
    "Hindi,third,\n"
)


def run_task(ds, content, content_type="csv", **extra):
    """The Celery task, called in-process like a worker would."""
    from dataset.tasks import upload_data_to_data_instance

    return upload_data_to_data_instance(
        pk=ds.pk,
        dataset_type=ds.dataset_type,
        dataset_string=content,
        content_type=content_type,
        deduplicate=False,
        **extra,
    )


def failure_of(ds, content, content_type="csv", **extra):
    """The exception a failed upload raises (the test fails if the task does not raise)."""
    try:
        run_task(ds, content, content_type, **extra)
    except Exception as error:  # noqa: BLE001 - the type is asserted by the caller
        return error
    raise AssertionError("the upload was expected to fail")


def sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


class TaskDefinitionTests(TenantTestCase):
    def test_no_unbound_celery_task_uses_self(self):
        """A task that uses ``self`` must be ``bind=True`` (the NameError that hid the failed rows)."""
        root = pathlib.Path(__file__).resolve().parents[2]
        offenders = []
        for path in sorted(root.glob("*/tasks.py")):
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
                if not isinstance(node, ast.FunctionDef):
                    continue
                bound = False
                is_task = False
                for deco in node.decorator_list:
                    text = ast.dump(deco)
                    if "shared_task" in text or "'task'" in text:
                        is_task = True
                        bound = bound or "bind" in text
                if not is_task or bound:
                    continue
                uses_self = any(
                    isinstance(n, ast.Name) and n.id == "self" for n in ast.walk(node)
                ) and "self" not in [a.arg for a in node.args.args]
                if uses_self:
                    offenders.append("%s:%s" % (path.name, node.name))
        self.assertEqual(offenders, [])

    def test_the_upload_task_is_bound(self):
        from dataset.tasks import upload_data_to_data_instance

        self.assertTrue(getattr(upload_data_to_data_instance, "bind", False))


class ImportReportTests(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.ds = DatasetInstance.objects.create(
            instance_name="target", organisation_id=self.org, dataset_type="SentenceText"
        )

    def count(self):
        return SentenceText.objects.filter(instance_id=self.ds).count()

    def assert_failed_cleanly(self, error, *needles):
        from dataset.tasks import DatasetUploadError

        self.assertIsInstance(error, DatasetUploadError, repr(error))
        text = str(error)
        for needle in needles:
            self.assertIn(needle, text)
        self.assertEqual(self.count(), 0, "a failed upload must leave the instance unchanged")
        return text

    def test_a_good_file_imports_every_row(self):
        message = run_task(self.ds, GOOD)
        self.assertEqual(self.count(), 3)
        self.assertEqual(message, "All 3 rows uploaded together.")

    def test_bad_language_names_row_and_column(self):
        bad = GOOD.replace("Bengali", "Klingon")
        text = self.assert_failed_cleanly(failure_of(self.ds, bad), "row 2", "language")
        self.assertNotIn("row 1,", text)
        self.assertNotIn("row 3,", text)

    def test_bad_json_cell_names_row_and_column(self):
        bad = GOOD.replace('"{""tier"": ""A""}"\nHindi', "{not json\nHindi")
        self.assert_failed_cleanly(failure_of(self.ds, bad), "row 2", "metadata_json")

    def test_missing_required_column_is_reported_once(self):
        bad = "language,metadata_json\n" + "English,\n" * 50
        text = self.assert_failed_cleanly(failure_of(self.ds, bad), "text")
        self.assertIn("missing", text.lower())
        self.assertLess(len(text.splitlines()), 6)

    def test_too_long_field_names_row_and_column_without_echoing_it(self):
        bad = GOOD.replace("Hindi", "H" * 5000)
        text = self.assert_failed_cleanly(failure_of(self.ds, bad), "row 3", "language")
        self.assertNotIn("H" * 250, text)
        self.assertLess(len(text), 2000)

    def test_a_long_message_is_cut(self):
        from dataset.tasks import MAX_CELL_ECHO

        bad = GOOD.replace("Bengali", "B" * 5000)
        error = failure_of(self.ds, bad)
        for line in str(error).splitlines():
            self.assertLessEqual(len(line), MAX_CELL_ECHO + 120, line[:60])

    def test_the_report_is_bounded_to_200_lines(self):
        from dataset.tasks import MAX_REPORTED_ROWS

        rows = "".join("Klingon,row %d,\n" % i for i in range(MAX_REPORTED_ROWS * 3))
        error = failure_of(self.ds, "language,text,metadata_json\n" + rows)
        lines = [l for l in str(error).splitlines() if l.startswith("row ")]
        self.assertEqual(len(lines), MAX_REPORTED_ROWS)
        self.assertEqual(MAX_REPORTED_ROWS, 200)
        self.assertIn("first 200", str(error))
        self.assertEqual(self.count(), 0)
        self.assertEqual(len(error.errors), MAX_REPORTED_ROWS)
        self.assertEqual(
            set(error.errors[0]), {"row", "column", "message"}
        )

    def test_a_header_only_file_is_a_clear_error(self):
        self.assert_failed_cleanly(failure_of(self.ds, "language,text\n"), "no data rows")

    def test_an_unreadable_file_is_a_clear_error(self):
        from dataset.tasks import DatasetUploadError

        error = failure_of(self.ds, "not a spreadsheet", content_type="xlsx")
        self.assertIsInstance(error, DatasetUploadError)

    def test_metadata_json_in_a_json_upload_gets_a_clear_message(self):
        payload = json.dumps(
            [{"language": "English", "text": "first", "metadata_json": {"tier": "A"}}]
        )
        text = self.assert_failed_cleanly(
            failure_of(self.ds, payload, content_type="json"), "row 1", "metadata_json"
        )
        self.assertIn("CSV", text)

    def test_the_failure_shows_in_the_task_history_route(self):
        bad = GOOD.replace("Bengali", "Klingon")
        error = failure_of(self.ds, bad)
        TaskResult.objects.create(
            task_id="t1",
            task_name=TASK,
            task_kwargs="{'pk': '%d', 'x': 1}" % self.ds.pk,
            status="FAILURE",
            task_args="()",
            result=json.dumps(
                {
                    "exc_type": type(error).__name__,
                    "exc_message": list(error.args),
                    "exc_module": type(error).__module__,
                }
            ),
        )
        response = self.client_for(self.owner).get(
            "/data/instances/%d/get_async_task_results/?task_name=%s" % (self.ds.pk, TASK)
        )
        self.assertEqual(response.status_code, 200, response.content[:200])
        result = response.json()[0]["result"]
        self.assertIn("row 2", result)
        self.assertIn("language", result)
        # and the "last upload" summary of the instance page
        detail = self.client_for(self.owner).get("/data/instances/%d/" % self.ds.pk).json()
        self.assertIn("row 2", json.dumps(detail["last_upload_result"]))


class DuplicateGuardTests(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.ds = DatasetInstance.objects.create(
            instance_name="target", organisation_id=self.org, dataset_type="SentenceText"
        )
        self.other_ds = DatasetInstance.objects.create(
            instance_name="other", organisation_id=self.org, dataset_type="SentenceText"
        )

    # -- helpers -----------------------------------------------------------------------------------------
    def inline(self, **kwargs):
        """``delay`` that runs the task at once; a failed import is swallowed like a failed Celery job."""
        from dataset.tasks import DatasetUploadError, upload_data_to_data_instance

        try:
            upload_data_to_data_instance(**kwargs)
        except DatasetUploadError:
            pass

    def post(self, ds_id, content=GOOD, name="data.csv", user=None, run=True, **fields):
        data = content if isinstance(content, bytes) else content.encode()
        body = {"dataset": SimpleUploadedFile(name, data, content_type="text/csv")}
        body.update(fields)
        patcher = mock.patch(
            "dataset.views.upload_data_to_data_instance.delay",
            side_effect=self.inline if run else None,
        )
        with patcher as delay:
            response = self.client_for(user or self.owner).post(
                "/data/instances/%s/upload/" % ds_id, body, format="multipart"
            )
        return response, delay

    def count(self, ds=None):
        return SentenceText.objects.filter(instance_id=ds or self.ds).count()

    def logs(self, ds=None):
        from dataset.models import DatasetUploadLog

        return DatasetUploadLog.objects.filter(instance=ds or self.ds)

    # -- the guard ---------------------------------------------------------------------------------------
    def test_the_first_upload_is_logged_with_its_hash(self):
        response, delay = self.post(self.ds.pk)
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(self.count(), 3)
        log = self.logs().get()
        self.assertEqual(log.sha256, sha(GOOD))
        self.assertEqual(log.rows_imported, 3)
        self.assertEqual(log.filename, "data.csv")
        self.assertEqual(log.uploaded_by_id, self.owner.pk)
        self.assertEqual(delay.call_args[1]["file_sha256"], sha(GOOD))

    def test_the_same_content_twice_is_refused_with_409_and_adds_nothing(self):
        self.post(self.ds.pk)
        response, delay = self.post(self.ds.pk, name="renamed.csv")
        self.assertEqual(response.status_code, 409, response.content)
        message = response.json()["message"]
        self.assertIn("already uploaded", message)
        self.assertIn("3 rows", message)
        self.assertIn(str(self.logs().get().created_at.date()), message)
        self.assertIn("force_duplicate", message)
        delay.assert_not_called()
        self.assertEqual(self.count(), 3)

    def test_the_owner_can_force_a_repeat(self):
        self.post(self.ds.pk)
        response, delay = self.post(self.ds.pk, force_duplicate="true")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(self.count(), 6)
        self.assertEqual(self.logs().count(), 1)
        self.assertEqual(self.logs().get().repeat_count, 1)

    def test_force_duplicate_other_values_do_not_force(self):
        self.post(self.ds.pk)
        for value in ("false", "1", "yes", ""):
            response, _ = self.post(self.ds.pk, force_duplicate=value)
            self.assertEqual(response.status_code, 409, value)
        self.assertEqual(self.count(), 3)

    def test_different_content_is_fine(self):
        self.post(self.ds.pk)
        response, _ = self.post(self.ds.pk, content=GOOD + "English,fourth,\n")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.count(), 7)
        self.assertEqual(self.logs().count(), 2)

    def test_another_instance_is_fine(self):
        self.post(self.ds.pk)
        response, _ = self.post(self.other_ds.pk)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.count(self.other_ds), 3)

    def test_a_failed_import_leaves_no_log_and_a_retry_is_not_blocked(self):
        bad = GOOD.replace("Bengali", "Klingon")
        response, _ = self.post(self.ds.pk, content=bad)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.logs().count(), 0)
        # the same bytes again (nothing was recorded) and then the corrected file
        self.assertEqual(self.post(self.ds.pk, content=bad)[0].status_code, 201)
        self.assertEqual(self.post(self.ds.pk, content=GOOD)[0].status_code, 201)
        self.assertEqual(self.count(), 3)
        self.assertEqual(self.logs().count(), 1)

    def test_two_identical_uploads_queued_together_second_fails_and_adds_nothing(self):
        from dataset.tasks import DatasetUploadError, upload_data_to_data_instance

        first, d1 = self.post(self.ds.pk, run=False)
        second, d2 = self.post(self.ds.pk, run=False)
        self.assertEqual((first.status_code, second.status_code), (201, 201))  # nothing logged yet
        upload_data_to_data_instance(**d1.call_args[1])
        with self.assertRaises(DatasetUploadError) as caught:
            upload_data_to_data_instance(**d2.call_args[1])
        self.assertIn("already uploaded", str(caught.exception))
        self.assertEqual(self.count(), 3)
        self.assertEqual(self.logs().count(), 1)

    def test_the_database_refuses_a_second_log_row(self):
        from django.db import IntegrityError, transaction
        from dataset.models import DatasetUploadLog

        DatasetUploadLog.objects.create(instance=self.ds, sha256="a" * 64, filename="x", rows_imported=1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            DatasetUploadLog.objects.create(instance=self.ds, sha256="a" * 64, filename="y", rows_imported=2)
        DatasetUploadLog.objects.create(instance=self.other_ds, sha256="a" * 64, filename="x", rows_imported=1)

    def test_an_old_queued_job_without_a_hash_still_runs(self):
        run_task(self.ds, GOOD)
        self.assertEqual(self.count(), 3)
        self.assertEqual(self.logs().count(), 0)

    def test_the_filename_is_sanitised_and_capped(self):
        from dataset.views import sanitize_upload_filename

        self.assertEqual(sanitize_upload_filename("../../etc/passwd"), "passwd")
        self.assertEqual(sanitize_upload_filename("a\nb\r\x00c<script>.csv"), "a_b__c_script_.csv")
        self.assertLessEqual(len(sanitize_upload_filename("n" * 900 + ".csv")), 100)
        self.assertEqual(sanitize_upload_filename(""), "upload")
        self.post(self.ds.pk, name="x" * 400 + ".csv")
        self.assertLessEqual(len(self.logs().get().filename), 100)

    # -- who may do it -----------------------------------------------------------------------------------
    def test_the_guard_does_not_open_the_route_to_anyone(self):
        self.ds.users.add(self.manager)
        self.post(self.ds.pk)
        for user, expected in (
            (self.annotator, 403),
            (self.reviewer, 403),
            (self.manager, 403),  # in the dataset's user list, still not an owner
            (self.other_manager, 404),  # not added to the dataset, not public: it does not exist for them
            (self.annotator_b, 403),
            (self.other_owner, 404),  # another organisation: the dataset does not exist
            (self.manager_b, 404),
        ):
            for fields in ({}, {"force_duplicate": "true"}):
                response, delay = self.post(self.ds.pk, user=user, **fields)
                self.assertEqual(response.status_code, expected, (user.email, fields))
                delay.assert_not_called()
        anonymous = self.client_for(None).post("/data/instances/%d/upload/" % self.ds.pk, {})
        self.assertIn(anonymous.status_code, (401, 403))
        self.assertEqual(self.count(), 3)

    def test_odd_id_forms_never_reach_the_upload(self):
        for form in ("%2B{id}", "%20{id}", "{id}.0", "%EF%BC%95", "0{id}x", "-{id}"):
            response, delay = self.post(form.format(id=self.ds.pk))
            self.assertEqual(response.status_code, 404, form)
            delay.assert_not_called()
        # an id of another organisation's dataset
        foreign = DatasetInstance.objects.create(
            instance_name="theirs", organisation_id=self.other_org, dataset_type="SentenceText"
        )
        response, delay = self.post(foreign.pk)
        self.assertEqual(response.status_code, 404)
        delay.assert_not_called()
        self.assertEqual(self.logs(foreign).count(), 0)


class UploadHistoryTests(TenantTestCase):
    def setUp(self):
        super().setUp()
        from dataset.models import DatasetUploadLog

        self.ds = DatasetInstance.objects.create(
            instance_name="target", organisation_id=self.org, dataset_type="SentenceText"
        )
        self.log = DatasetUploadLog.objects.create(
            instance=self.ds, sha256=sha("x"), filename="part-01.csv", rows_imported=7,
            uploaded_by=self.owner,
        )
        self.url = "/data/instances/%d/upload_history/" % self.ds.pk

    def get(self, user, url=None):
        return self.client_for(user).get(url or self.url)

    def test_the_owner_and_the_superuser_read_it(self):
        for user in (self.owner, self.superuser):
            response = self.get(user)
            self.assertEqual(response.status_code, 200, response.content)
            row = response.json()[0]
            self.assertEqual(row["sha256"], sha("x"))
            self.assertEqual(row["filename"], "part-01.csv")
            self.assertEqual(row["rows_imported"], 7)
            self.assertIn("created_at", row)

    def test_it_holds_no_personal_data(self):
        text = self.get(self.owner).content.decode()
        self.assertNotIn(self.owner.email, text)
        self.assertNotIn("uploaded_by", text)
        self.assertEqual(
            set(self.get(self.owner).json()[0]),
            {"sha256", "filename", "rows_imported", "repeat_count", "created_at"},
        )

    def test_an_admin_reads_it_like_the_rest_of_their_organisations_datasets(self):
        response = self.get(self.admin_a)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), self.get(self.owner).json())

    def test_everybody_else_gets_the_same_answers_as_the_other_instance_routes(self):
        self.ds.users.add(self.manager)
        for user, expected in (
            (self.annotator, 403),
            (self.reviewer, 403),
            (self.manager, 403),
            (self.other_manager, 404),
            (self.other_owner, 404),
            (self.annotator_b, 403),
        ):
            response = self.get(user)
            self.assertEqual(response.status_code, expected, user.email)
            self.assertNotIn("part-01", response.content.decode())
        self.assertIn(self.client_for(None).get(self.url).status_code, (401, 403))

    def test_odd_id_forms_and_other_organisation_ids(self):
        for form in ("%2B{id}", "%20{id}", "{id}.0", "%EF%BC%95", "-{id}"):
            response = self.get(self.owner, "/data/instances/%s/upload_history/" % form.format(id=self.ds.pk))
            self.assertEqual(response.status_code, 404, form)
        response = self.get(self.other_owner, self.url)
        self.assertEqual(response.status_code, 404)

    def test_it_is_read_only(self):
        for method in ("post", "put", "patch", "delete"):
            response = getattr(self.client_for(self.owner), method)(self.url, {}, format="json")
            self.assertEqual(response.status_code, 405, method)

    def test_it_is_capped(self):
        from dataset.models import DatasetUploadLog

        DatasetUploadLog.objects.bulk_create(
            [
                DatasetUploadLog(instance=self.ds, sha256="%064d" % i, filename="f", rows_imported=1)
                for i in range(260)
            ]
        )
        self.assertEqual(len(self.get(self.owner).json()), 200)


class ConcurrentUploadTests(TransactionTestCase):
    """Two identical uploads reaching the workers at the same moment: one wins, one fails, no duplicates."""

    def test_the_second_of_two_racing_imports_fails(self):
        from dataset.tasks import DatasetUploadError, upload_data_to_data_instance
        from dataset.models import DatasetUploadLog
        from organizations.models import Organization

        org = Organization.objects.create(title="Race Org")
        ds = DatasetInstance.objects.create(
            instance_name="race", organisation_id=org, dataset_type="SentenceText"
        )
        content = "language,text\n" + "".join("English,line %d\n" % i for i in range(300))
        barrier = threading.Barrier(2)
        outcomes = []

        def worker():
            try:
                barrier.wait(timeout=10)
                outcomes.append(
                    upload_data_to_data_instance(
                        pk=ds.pk,
                        dataset_type="SentenceText",
                        dataset_string=content,
                        content_type="csv",
                        deduplicate=False,
                        file_sha256=sha(content),
                        filename="race.csv",
                    )
                )
            except DatasetUploadError as error:
                outcomes.append(error)
            finally:
                connection.close()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(len(outcomes), 2, outcomes)
        self.assertEqual(
            sorted(type(o).__name__ for o in outcomes), ["DatasetUploadError", "str"], outcomes
        )
        self.assertEqual(SentenceText.objects.filter(instance_id=ds).count(), 300)
        self.assertEqual(DatasetUploadLog.objects.filter(instance=ds).count(), 1)


# ---------------------------------------------------------------------------------------------------------------
# Review of PR 16
# ---------------------------------------------------------------------------------------------------------------
CHAKMA = "\U00011107\U0001112c"  # U+11100 block: outside the BMP, JSON stores it as a surrogate pair
EMOJI = "\U0001F600"


def stored_failure(ds, exc_message, task_id="t-nonbmp"):
    """A TaskResult row like django-celery-results writes it for a failed upload (JSON, non-BMP as \\ud8xx pairs)."""
    return TaskResult.objects.create(
        task_id=task_id,
        task_name=TASK,
        task_kwargs="{'pk': '%d', 'x': 1}" % ds.pk,
        status="FAILURE",
        task_args="()",
        result=json.dumps(
            {"exc_type": "DatasetUploadError", "exc_message": [exc_message], "exc_module": "dataset.tasks"}
        ),
    )


class NonBmpFailureTests(TenantTestCase):
    """C1: a failure whose message holds a character above U+FFFF must not break the instance pages."""

    def setUp(self):
        super().setUp()
        self.ds = DatasetInstance.objects.create(
            instance_name="target", organisation_id=self.org, dataset_type="SentenceText"
        )

    def assert_pages_work(self):
        client = self.client_for(self.owner)
        for url in (
            "/data/instances/%d/" % self.ds.pk,
            "/data/instances/",
            "/data/instances/%d/get_async_task_results/?task_name=%s" % (self.ds.pk, TASK),
        ):
            response = client.get(url)
            self.assertEqual(response.status_code, 200, (url, response.content[:200]))

    def test_a_stored_failure_with_surrogate_pairs_does_not_break_the_pages(self):
        stored_failure(self.ds, "row 2, column language: Value '%s' is not a valid choice." % CHAKMA)
        self.assert_pages_work()
        detail = self.client_for(self.owner).get("/data/instances/%d/" % self.ds.pk).json()
        self.assertIn(CHAKMA, json.dumps(detail["last_upload_result"], ensure_ascii=False))

    def test_a_failed_upload_with_chakma_and_emoji_values_is_clean_everywhere(self):
        from dataset.tasks import DatasetUploadError

        for bad in (
            GOOD.replace("Bengali", CHAKMA),
            "language,text,domain\nEnglish,x,%s\n" % EMOJI,
        ):
            error = failure_of(self.ds, bad)
            self.assertIsInstance(error, DatasetUploadError)
            text = str(error)
            self.assertTrue(all(ord(c) <= 0xFFFF for c in text), text)
            text.encode("utf-8")  # no lone surrogate
            stored_failure(self.ds, text, task_id="t-%d" % len(text))
        self.assert_pages_work()

    def test_chakma_digits_in_a_numeric_field(self):
        from dataset.models import TranslationPair

        ds = DatasetInstance.objects.create(
            instance_name="pairs", organisation_id=self.org, dataset_type="TranslationPair"
        )
        bad = (
            "input_language,output_language,input_text,rating\n"
            "English,Hindi,hello,%s\n" % (CHAKMA + "x")
        )
        error = failure_of(ds, bad)
        self.assertTrue(all(ord(c) <= 0xFFFF for c in str(error)), str(error))
        self.assertEqual(TranslationPair.objects.filter(instance_id=ds).count(), 0)
        stored_failure(ds, str(error))
        client = self.client_for(self.owner)
        self.assertEqual(client.get("/data/instances/%d/" % ds.pk).status_code, 200)
        self.assertEqual(client.get("/data/instances/").status_code, 200)

    def test_clip_replaces_non_bmp_and_lone_surrogates(self):
        from dataset.tasks import _clip

        self.assertEqual(_clip("a%sb\ud83dc" % CHAKMA), "a??b?c")


class FileReadingTests(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.ds = DatasetInstance.objects.create(
            instance_name="target", organisation_id=self.org, dataset_type="SentenceText"
        )

    def post_bytes(self, data, **fields):
        body = {"dataset": SimpleUploadedFile("data.csv", data, content_type="text/csv")}
        body.update(fields)
        seen = {}

        def inline(**kwargs):
            from dataset.tasks import upload_data_to_data_instance

            seen["result"] = upload_data_to_data_instance(**kwargs)

        with mock.patch("dataset.views.upload_data_to_data_instance.delay", side_effect=inline):
            response = self.client_for(self.owner).post(
                "/data/instances/%d/upload/" % self.ds.pk, body, format="multipart"
            )
        return response, seen

    def count(self):
        return SentenceText.objects.filter(instance_id=self.ds).count()

    def test_a_utf8_bom_csv_imports(self):
        # I1: Excel's "CSV UTF-8"
        response, seen = self.post_bytes(b"\xef\xbb\xbf" + GOOD.encode())
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(seen["result"], "All 3 rows uploaded together.")
        self.assertEqual(self.count(), 3)
        self.assertEqual(SentenceText.objects.filter(instance_id=self.ds, language="English").count(), 1)

    def test_a_leading_bom_in_the_task_is_stripped_too(self):
        run_task(self.ds, "﻿" + GOOD)
        self.assertEqual(self.count(), 3)

    def test_deduplicate_keeps_the_original_row_numbers(self):
        # I2
        rows = "language,text\nEnglish,dup\nEnglish,dup\nEnglish,dup\nEnglish,ok\nKlingon,bad\n"
        reports = {}
        for flag in (False, True):
            ds = DatasetInstance.objects.create(
                instance_name="d%s" % flag, organisation_id=self.org, dataset_type="SentenceText"
            )
            try:
                from dataset.tasks import upload_data_to_data_instance

                upload_data_to_data_instance(
                    pk=ds.pk, dataset_type="SentenceText", dataset_string=rows, content_type="csv",
                    deduplicate=flag,
                )
            except Exception as error:  # noqa: BLE001
                reports[flag] = error
        for flag in (False, True):
            self.assertIn("row 5, column language", str(reports[flag]), flag)
        self.assertEqual(reports[True].errors[0]["row"], 5)

    def test_deduplicate_still_removes_identical_rows(self):
        run_task_dedupe = None
        from dataset.tasks import upload_data_to_data_instance

        upload_data_to_data_instance(
            pk=self.ds.pk, dataset_type="SentenceText",
            dataset_string="language,text\nEnglish,dup\nEnglish,dup\nEnglish,ok\n",
            content_type="csv", deduplicate=True,
        )
        self.assertEqual(self.count(), 2)

    def test_an_extra_cell_in_a_row_says_what_is_wrong(self):
        # M1
        error = failure_of(self.ds, "language,text\nEnglish,a\nEnglish,b,extra\n")
        self.assertIn("InvalidDimensions", str(error))

    def test_emptying_the_instance_forgets_the_upload_log(self):
        # M3
        from dataset.models import DatasetUploadLog

        run_task(self.ds, GOOD, file_sha256=sha(GOOD), filename="f.csv")
        self.assertEqual(DatasetUploadLog.objects.filter(instance=self.ds).count(), 1)
        ids = list(SentenceText.objects.filter(instance_id=self.ds).values_list("pk", flat=True))
        client = self.client_for(self.owner)
        url = "/data/dataitems/%d/delete_data_items/" % self.ds.pk
        client.post(url, {"data_item_ids": ids[:1]}, format="json")
        self.assertEqual(DatasetUploadLog.objects.filter(instance=self.ds).count(), 1)  # not empty yet
        client.post(url, {"data_item_ids": ids[1:]}, format="json")
        self.assertEqual(self.count(), 0)
        self.assertEqual(DatasetUploadLog.objects.filter(instance=self.ds).count(), 0)
        response, _ = self.post_bytes(GOOD.encode())
        self.assertEqual(response.status_code, 201)  # the same file is accepted again
        self.assertEqual(self.count(), 3)


class AdvisoryLockKeyTests(TransactionTestCase):
    def test_two_instances_do_not_serialise_but_one_instance_does(self):
        from django.db import transaction
        from dataset.tasks import UPLOAD_LOCK_NAMESPACE, _lock_instance_uploads

        results = {}

        def other(pk, name):
            try:
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT pg_try_advisory_xact_lock(%s, %s)", [UPLOAD_LOCK_NAMESPACE, pk]
                    )
                    results[name] = cursor.fetchone()[0]
            finally:
                connection.close()

        with transaction.atomic():
            _lock_instance_uploads(41)
            for pk, name in ((42, "different"), (41, "same")):
                t = threading.Thread(target=other, args=(pk, name))
                t.start()
                t.join(30)
        self.assertEqual(results, {"different": True, "same": False})
