"""scripts/ci/check_known_failures.py, the check behind the `backend-tests` job's known-failures step: the failing
set of a run must equal the documented list (scripts/ci/known-failures.txt), in both directions.
"""

import importlib.util
from pathlib import Path

from django.test import SimpleTestCase

# <repo>/backend/shoonya_backend/tests/this file -> <repo>/scripts/ci (in the test container: /usr/src/scripts/ci)
CI_DIR = Path(__file__).resolve().parents[3] / "scripts" / "ci"
spec = importlib.util.spec_from_file_location(
    "check_known_failures", CI_DIR / "check_known_failures.py"
)
checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checker)

RUN = """\
.....E.F
======================================================================
ERROR: test_archive (workspaces.tests.UserTestcase)
Check workspace archive API.
----------------------------------------------------------------------
AttributeError: 'Workspace' object has no attribute 'users'

======================================================================
ERROR: test_archive (workspaces.tests.UserTestcase)
Check workspace archive API.
----------------------------------------------------------------------
psycopg2.errors.ForeignKeyViolation: insert or update on table "user" violates foreign key constraint

======================================================================
FAIL: test_sign_up_user (users.tests.UserTestcase)
----------------------------------------------------------------------
AssertionError: 404 != 201

----------------------------------------------------------------------
Ran 8 tests in 1.234s

FAILED (failures=1, errors=2)
"""


class KnownFailuresTests(SimpleTestCase):
    def test_a_test_reported_twice_counts_once(self):
        self.assertEqual(
            checker.failing_tests(RUN),
            {
                "workspaces.tests.UserTestcase.test_archive",
                "users.tests.UserTestcase.test_sign_up_user",
            },
        )

    def test_comments_and_blank_lines_are_ignored(self):
        text = "# why\n\nusers.tests.UserTestcase.test_sign_up_user  # trailing\n  \n"
        self.assertEqual(
            checker.known_failures(text), {"users.tests.UserTestcase.test_sign_up_user"}
        )

    def test_exactly_the_listed_failures_pass(self):
        known = "workspaces.tests.UserTestcase.test_archive\nusers.tests.UserTestcase.test_sign_up_user\n"
        status, report = checker.compare(RUN, known)
        self.assertEqual(status, 0, report)

    def test_a_new_failure_is_reported(self):
        status, report = checker.compare(
            RUN, "workspaces.tests.UserTestcase.test_archive\n"
        )
        self.assertEqual(status, 1)
        self.assertEqual(
            report,
            [
                "NEW FAILURE (not in known-failures.txt): users.tests.UserTestcase.test_sign_up_user"
            ],
        )

    def test_a_listed_test_that_now_passes_is_reported(self):
        known = "workspaces.tests.UserTestcase.test_archive\nusers.tests.UserTestcase.test_sign_up_user\nusers.tests.UserTestcase.test_invite_users\n"
        status, report = checker.compare(RUN, known)
        self.assertEqual(status, 1)
        self.assertEqual(
            report,
            [
                "NOW PASSING (delete it from known-failures.txt): users.tests.UserTestcase.test_invite_users"
            ],
        )

    def test_output_of_a_run_that_did_not_finish_is_refused(self):
        status, _ = checker.compare(
            "Traceback (most recent call last):\nImportError: boom\n", ""
        )
        self.assertEqual(status, 2)

    def test_the_shipped_list_names_the_four_inherited_tests(self):
        text = (CI_DIR / "known-failures.txt").read_text(encoding="utf-8")
        self.assertEqual(
            checker.known_failures(text),
            {
                "users.tests.UserTestcase.test_invite_users",
                "users.tests.UserTestcase.test_sign_up_user",
                "workspaces.tests.UserTestcase.test_archive",
                "workspaces.tests.UserTestcase.test_assign_manager",
            },
        )

    def test_a_test_module_that_fails_to_import_is_a_new_failure(self):
        # What unittest prints for `import tasks.tests` failing: the "test" is a _FailedTest named after the module.
        run = RUN.replace(
            "----------------------------------------------------------------------\nRan 8",
            "======================================================================\n"
            "ERROR: tasks.tests (unittest.loader._FailedTest)\n"
            "----------------------------------------------------------------------\n"
            "ImportError: Failed to import test module: tasks.tests\n\n"
            "----------------------------------------------------------------------\nRan 8",
        ).replace("errors=2", "errors=3")
        known = "workspaces.tests.UserTestcase.test_archive\nusers.tests.UserTestcase.test_sign_up_user\n"
        status, report = checker.compare(run, known)
        self.assertEqual(status, 1, report)
        self.assertEqual(
            report,
            [
                "NEW FAILURE (not in known-failures.txt): unittest.loader._FailedTest.tasks.tests"
            ],
        )

    def test_an_entry_that_cannot_be_parsed_is_refused(self):
        run = RUN.replace(
            "FAIL: test_sign_up_user (users.tests.UserTestcase)",
            "FAIL: something odd without a class",
        )
        status, report = checker.compare(run, "")
        self.assertEqual(status, 2, report)

    def test_a_summary_that_disagrees_with_the_entries_is_refused(self):
        status, report = checker.compare(RUN.replace("errors=2", "errors=3"), "")
        self.assertEqual(status, 2, report)

    def test_an_unexpected_success_is_a_failure(self):
        run = "Ran 3 tests in 0.1s\n\nFAILED (unexpected successes=1)\n"
        status, report = checker.compare(run, "")
        self.assertEqual(status, 1, report)
        self.assertEqual(
            report, ["UNEXPECTED SUCCESS: a test marked expectedFailure passed."]
        )
