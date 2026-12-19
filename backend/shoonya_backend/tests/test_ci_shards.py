"""scripts/ci/ci_runner.py and scripts/ci/check_shards.py, the sharding of the `backend-tests` job: every test belongs to
exactly one shard, a failing, missing or duplicated shard fails the check, and a new test module is never dropped.
"""

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

# <repo>/backend/shoonya_backend/tests/this file -> <repo>/scripts/ci (in the test container: /usr/src/scripts/ci)
CI_DIR = Path(__file__).resolve().parents[3] / "scripts" / "ci"


def load(name):
    spec = importlib.util.spec_from_file_location(name, CI_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ci_runner = load("ci_runner")
check_shards = load("check_shards")


def report(index, count, discovered, selected=None, outcomes=None, **extra):
    selected = discovered if selected is None else selected
    data = {
        "shard_index": index,
        "shard_count": count,
        "discovered": sorted(discovered),
        "selected": sorted(selected),
        "outcomes": {t: "ok" for t in selected} if outcomes is None else outcomes,
        "tests_run": len(selected),
        "was_successful": True,
    }
    data.update(extra)
    return data


def write_reports(directory, reports):
    for index, data in reports.items():
        with open(os.path.join(directory, f"shard-{index}.json"), "w") as handle:
            json.dump(data, handle)


class AssignModulesTests(SimpleTestCase):
    def test_every_module_lands_in_exactly_one_shard(self):
        weights = {f"m{i}": float(i % 7 + 1) for i in range(30)}
        assigned = ci_runner.assign_modules(weights, 4)
        self.assertEqual(set(assigned), set(weights))
        self.assertTrue(all(0 <= shard < 4 for shard in assigned.values()))

    def test_the_assignment_is_deterministic(self):
        weights = {"b": 5.0, "a": 5.0, "c": 1.0, "d": 9.0}
        self.assertEqual(
            ci_runner.assign_modules(weights, 3),
            ci_runner.assign_modules(dict(reversed(list(weights.items()))), 3),
        )

    def test_the_shards_are_balanced(self):
        weights = {f"m{i}": float(w) for i, w in enumerate([100, 90, 80, 30, 30, 20, 10, 10, 5, 5])}
        loads = [0.0] * 3
        for module, shard in ci_runner.assign_modules(weights, 3).items():
            loads[shard] += weights[module]
        self.assertLessEqual(max(loads) - min(loads), 20.0)

    def test_one_shard_takes_everything(self):
        self.assertEqual(set(ci_runner.assign_modules({"a": 1.0, "b": 2.0}, 1).values()), {0})


class RunnerSuiteTests(SimpleTestCase):
    """The runner on a throwaway package of tests: the shards partition the suite."""

    PACKAGE = "ci_shards_dummy_pkg"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name) / self.PACKAGE
        root.mkdir()
        (root / "__init__.py").write_text("")
        for name, count in (("test_a", 3), ("test_b", 2), ("test_c", 4), ("test_d", 1), ("test_e", 2)):
            body = "\n".join(f"    def test_{i}(self):\n        pass" for i in range(count))
            (root / f"{name}.py").write_text(
                "import unittest\n\nclass T(unittest.TestCase):\n" + body + "\n"
            )
        (root / "test_broken.py").write_text("import module_that_does_not_exist\n")
        sys.path.insert(0, self.tmp.name)
        self.addCleanup(self.cleanup)

    def cleanup(self):
        sys.path.remove(self.tmp.name)
        for name in [n for n in sys.modules if n.split(".")[0] == self.PACKAGE]:
            del sys.modules[name]
        self.tmp.cleanup()

    def build(self, index, count):
        runner = ci_runner.ShardRunner(shard_index=index, shard_count=count, verbosity=0)
        weights = os.path.join(self.tmp.name, "weights.txt")
        with open(weights, "w") as handle:
            handle.write(f"# comment\n{self.PACKAGE}.test_a 30  # inline\n\n{self.PACKAGE}.test_c 40\n")
        runner.shard_weights = weights
        runner.build_suite([self.PACKAGE])
        return runner

    def test_the_shards_partition_the_discovered_suite(self):
        whole = self.build(0, 1)
        self.assertEqual(len(whole.discovered), 13)  # 12 tests + the import error
        for count in (2, 3, 4, 7):
            runners = [self.build(i, count) for i in range(count)]
            selected = [t for r in runners for t in r.selected]
            self.assertEqual(sorted(selected), whole.discovered, f"count={count}")
            self.assertEqual(len(selected), len(set(selected)), f"count={count}")
            for runner in runners:
                self.assertEqual(runner.discovered, whole.discovered)

    def test_an_import_error_is_selected_by_exactly_one_shard(self):
        owners = [i for i in range(3) if any("test_broken" in t for t in self.build(i, 3).selected)]
        self.assertEqual(len(owners), 1)

    def test_a_module_without_a_weight_is_still_run(self):
        # test_b, test_d, test_e and test_broken have no weight in the file
        selected = [t for i in range(4) for t in self.build(i, 4).selected]
        for module in ("test_b", "test_d", "test_e"):
            self.assertTrue(any(module in t for t in selected), module)

    def test_a_bad_shard_index_is_refused(self):
        with self.assertRaises(ValueError):
            ci_runner.ShardRunner(shard_index=3, shard_count=3)
        with self.assertRaises(ValueError):
            ci_runner.ShardRunner(shard_index=0, shard_count=0)

    def test_parallel_with_shards_is_refused(self):
        with self.assertRaises(ValueError):
            ci_runner.ShardRunner(shard_index=0, shard_count=2, parallel=2)


class RecordingTests(SimpleTestCase):
    def test_outcomes_are_recorded_per_test_id(self):
        class Sample(unittest.TestCase):
            def test_ok(self):
                pass

            def test_fail(self):
                self.fail("x")

            def test_error(self):
                raise RuntimeError("x")

            @unittest.skip("x")
            def test_skip(self):
                pass

            @unittest.expectedFailure
            def test_xfail(self):
                self.fail("x")

            @unittest.expectedFailure
            def test_xpass(self):
                pass

            def test_subtest(self):
                with self.subTest(i=1):
                    self.fail("sub")

        result_class = type("R", (ci_runner.RecordingMixin, unittest.TextTestResult), {})
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(Sample)
        result = unittest.TextTestRunner(stream=io.StringIO(), resultclass=result_class).run(suite)
        by_name = {key.rsplit(".", 1)[1]: value for key, value in result.recorded.items()}
        self.assertEqual(
            by_name,
            {
                "test_ok": "ok",
                "test_fail": "fail",
                "test_error": "error",
                "test_skip": "skip",
                "test_xfail": "xfail",
                "test_xpass": "xpass",
                "test_subtest": "fail",
            },
        )
        self.assertFalse(result.wasSuccessful())


class DefaultWeightTests(SimpleTestCase):
    def test_one_default_weight_everywhere(self):
        import argparse

        parser = argparse.ArgumentParser()
        ci_runner.ShardRunner.add_arguments(parser)
        self.assertEqual(parser.get_default("shard_default_weight"), ci_runner.DEFAULT_WEIGHT)
        self.assertEqual(ci_runner.ShardRunner().shard_default_weight, ci_runner.DEFAULT_WEIGHT)
        header = (CI_DIR / "shard-weights.txt").read_text(encoding="utf-8")
        self.assertIn("(%d s)" % ci_runner.DEFAULT_WEIGHT, header.split("shoonya_backend.tests.", 1)[0])


class SkippedClassTests(SimpleTestCase):
    """A class whose setUpClass raises SkipTest is skipped in the stock runner and the gate stays green; so it does here."""

    def run_sample(self):
        class Skipped(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                raise unittest.SkipTest("no database feature")

            def test_a(self):
                pass

            def test_b(self):
                pass

        class Other(unittest.TestCase):
            def test_c(self):
                pass

        result_class = type("R", (ci_runner.RecordingMixin, unittest.TextTestResult), {})
        suite = unittest.TestSuite(
            [unittest.defaultTestLoader.loadTestsFromTestCase(Skipped), unittest.defaultTestLoader.loadTestsFromTestCase(Other)]
        )
        ids = sorted(t.id() for t in ci_runner.flatten(suite))  # a suite empties itself while it runs
        result = unittest.TextTestRunner(stream=io.StringIO(), resultclass=result_class).run(suite)
        return result, ids

    def test_the_skip_is_recorded_under_the_class_holder(self):
        result, ids = self.run_sample()
        self.assertTrue(result.wasSuccessful())
        skips = {k: v for k, v in result.recorded.items() if k.startswith("setUpClass")}
        self.assertEqual(list(skips.values()), ["skip"])
        self.assertEqual(result.testsRun, 1)  # only test_c ran

    def test_the_checker_accepts_a_skipped_class(self):
        result, ids = self.run_sample()
        data = report(0, 1, ids, ids, outcomes=result.recorded, tests_run=result.testsRun)
        with tempfile.TemporaryDirectory() as directory:
            write_reports(directory, {0: data})
            found, problems = check_shards.load(directory, 1)
        more, table = check_shards.check(found, 1)
        self.assertEqual(problems + more, [])
        self.assertIn("2 in a skipped class", " ".join(table))

    def test_the_checker_still_wants_an_outcome_of_every_other_test(self):
        result, ids = self.run_sample()
        outcomes = {k: v for k, v in result.recorded.items() if not k.endswith("test_c")}
        data = report(0, 1, ids, ids, outcomes=outcomes, tests_run=result.testsRun - 1)
        with tempfile.TemporaryDirectory() as directory:
            write_reports(directory, {0: data})
            found, _ = check_shards.load(directory, 1)
        more, _ = check_shards.check(found, 1)
        self.assertTrue(any("no outcome recorded for" in p and ".Other.test_c" in p for p in more), more)

    def test_a_skip_holder_of_a_class_the_shard_did_not_select_is_harmless(self):
        data = report(0, 1, ["m.T.test_a"], ["m.T.test_a"], outcomes={"m.T.test_a": "ok", "setUpClass (other.X)": "skip"})
        with tempfile.TemporaryDirectory() as directory:
            write_reports(directory, {0: data})
            found, _ = check_shards.load(directory, 1)
        more, _ = check_shards.check(found, 1)
        self.assertEqual(more, [])  # a skip holder is harmless: it hides no selected test

    def test_a_class_imported_into_a_second_module_fails_closed(self):
        ids = ["a.T.test_x", "a.T.test_x"]  # the same class, discovered through two modules, has one id twice
        data = report(0, 1, ids, ids)
        with tempfile.TemporaryDirectory() as directory:
            write_reports(directory, {0: data})
            found, _ = check_shards.load(directory, 1)
        more, _ = check_shards.check(found, 1)
        self.assertTrue(any("duplicate test ids" in p for p in more), more)


class DefenceInDepthTests(SimpleTestCase):
    def check(self, **change):
        ids = [f"m.T.test_{i}" for i in range(4)]
        data = report(0, 1, ids, ids)
        data.update(change)
        with tempfile.TemporaryDirectory() as directory:
            write_reports(directory, {0: data})
            found, _ = check_shards.load(directory, 1)
        return check_shards.check(found, 1)[0]

    def test_a_run_count_that_differs_from_the_selection_fails(self):
        self.assertTrue(any("ran 3 tests but selected 4" in p for p in self.check(tests_run=3)))

    def test_a_run_that_says_it_was_not_successful_fails_even_without_a_bad_outcome(self):
        self.assertTrue(any("the run was not successful" in p for p in self.check(was_successful=False)))

    def test_a_clean_report_passes_both(self):
        self.assertEqual(self.check(), [])


class StallWatchdogTests(SimpleTestCase):
    def test_a_test_arms_the_stack_dump_and_finishing_it_cancels_it(self):
        class Sample(unittest.TestCase):
            def test_ok(self):
                pass

        result_class = type("R", (ci_runner.RecordingMixin, unittest.TextTestResult), {})
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(Sample)
        with mock.patch.object(ci_runner.faulthandler, "dump_traceback_later") as arm, mock.patch.object(
            ci_runner.faulthandler, "cancel_dump_traceback_later"
        ) as cancel:
            unittest.TextTestRunner(stream=io.StringIO(), resultclass=result_class).run(suite)
        arm.assert_called_once_with(ci_runner.STALL_SECONDS, exit=False)
        cancel.assert_called_once_with()


class CheckShardsTests(SimpleTestCase):
    IDS = [f"m{i}.T.test_{j}" for i in range(3) for j in range(2)]

    def run_check(self, reports, count=2, extra_files=()):
        with tempfile.TemporaryDirectory() as directory:
            write_reports(directory, reports)
            for name in extra_files:
                Path(directory, name).write_text("{}")
            found, problems = check_shards.load(directory, count)
        more, table = check_shards.check(found, count)
        return problems + more

    def good(self):
        return {
            0: report(0, 2, self.IDS, self.IDS[:3]),
            1: report(1, 2, self.IDS, self.IDS[3:]),
        }

    def test_a_complete_clean_run_passes(self):
        self.assertEqual(self.run_check(self.good()), [])

    def test_a_missing_shard_fails(self):
        reports = self.good()
        del reports[1]
        self.assertTrue(any("MISSING report shard-1.json" in p for p in self.run_check(reports)))

    def test_an_unexpected_extra_report_fails(self):
        self.assertTrue(self.run_check(self.good(), extra_files=["shard-2.json"]))

    def test_a_failing_test_in_any_shard_fails(self):
        for index in (0, 1):
            reports = self.good()
            victim = reports[index]["selected"][0]
            reports[index]["outcomes"][victim] = "fail"
            reports[index]["was_successful"] = False
            self.assertTrue(
                any(f"shard {index}: FAIL {victim}" in p for p in self.run_check(reports)), index
            )

    def test_an_error_in_setup_class_fails(self):
        reports = self.good()
        reports[1]["outcomes"]["setUpClass (m2.T)"] = "error"
        reports[1]["was_successful"] = False
        self.assertTrue(any("ERROR setUpClass (m2.T)" in p for p in self.run_check(reports)))

    def test_an_unexpected_success_fails(self):
        reports = self.good()
        reports[0]["outcomes"][reports[0]["selected"][0]] = "xpass"
        self.assertTrue(any("XPASS" in p for p in self.run_check(reports)))

    def test_a_dropped_test_fails(self):
        reports = {
            0: report(0, 2, self.IDS, self.IDS[:3]),
            1: report(1, 2, self.IDS, self.IDS[3:5]),
        }
        self.assertTrue(
            any(f"{self.IDS[5]} was discovered but no shard selected it" in p for p in self.run_check(reports))
        )

    def test_a_test_run_twice_fails(self):
        reports = {
            0: report(0, 2, self.IDS, self.IDS[:4]),
            1: report(1, 2, self.IDS, self.IDS[3:]),
        }
        self.assertTrue(any("is selected by shard 0 and shard 1" in p for p in self.run_check(reports)))

    def test_a_selected_test_that_did_not_run_fails(self):
        reports = self.good()
        victim = reports[0]["selected"][0]
        del reports[0]["outcomes"][victim]
        reports[0]["tests_run"] -= 1
        self.assertTrue(any("no outcome recorded" in p for p in self.run_check(reports)))

    def test_shards_that_discovered_different_suites_fail(self):
        reports = self.good()
        reports[1]["discovered"] = self.IDS[:-1]
        self.assertTrue(any("discovered a different test list" in p for p in self.run_check(reports)))

    def test_a_report_of_the_wrong_shard_fails(self):
        reports = self.good()
        reports[1]["shard_index"] = 0
        self.assertTrue(self.run_check(reports))

    def test_an_empty_suite_fails(self):
        reports = {0: report(0, 2, []), 1: report(1, 2, [])}
        self.assertTrue(any("no test was discovered" in p for p in self.run_check(reports)))

    def test_an_unreadable_report_exits_2(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "shard-0.json").write_text("{not json")
            Path(directory, "shard-1.json").write_text("{}")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(check_shards.main(["x", directory, "2"]), 2)

    def test_main_returns_0_for_a_clean_run_and_1_for_a_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            write_reports(directory, self.good())
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(check_shards.main(["x", directory, "2"]), 0)
                reports = self.good()
                reports[0]["outcomes"][reports[0]["selected"][0]] = "error"
                write_reports(directory, reports)
                self.assertEqual(check_shards.main(["x", directory, "2"]), 1)
