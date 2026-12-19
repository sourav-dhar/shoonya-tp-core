"""Django test runner of the `backend-tests` CI job: the stock DiscoverRunner plus sharding by test module and a JSON
report of what was discovered, selected and run. Without the extra options it behaves exactly like the stock runner.

    python manage.py test shoonya_backend --noinput --verbosity 2 \
        --testrunner ci_runner.ShardRunner --shard-index 0 --shard-count 4 \
        --shard-weights /usr/src/scripts/ci/shard-weights.txt --report /tmp/shard-0.json

(`ci_runner` is importable when PYTHONPATH contains scripts/ci; docker-compose-test.yml mounts scripts/ read-only.)

Every test of the discovered suite belongs to exactly one shard: a shard is a set of whole test modules, so classes and
their setUpClass stay together, and the stock ordering (TestCase classes before TransactionTestCase classes) is
applied inside each shard. Every shard discovers the whole suite, writes the full list of ids as `discovered`, and
scripts/ci/check_shards.py compares the reports of all shards.

Two properties worth knowing:
  * a class whose setUpClass (or a module whose setUpModule) raises SkipTest is skipped by unittest as a whole and its
    tests have no outcome of their own; the stock runner then ends green with "skipped=N", and so does the check
    (the report holds a `setUpClass (module.Class)` outcome `skip`, and the checker exempts exactly that class's tests);
  * a test class imported into a second module is discovered twice under the same id (its own module and name), which
    check_shards.py refuses ("duplicate test ids"): import the module, not the class, into the other module.
"""

import faulthandler
import json
import time
import unittest

from django.test.runner import DiscoverRunner, reorder_suite


# Weight (seconds) of a test module that is not in shard-weights.txt.
DEFAULT_WEIGHT = 10.0

# The slowest test takes about 6 minutes on a hosted runner; a stack dump after 10 minutes is a stall, not a slow test.
STALL_SECONDS = 600


def flatten(suite):
    """All test cases of a (nested) suite, in order."""
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            for case in flatten(item):
                yield case
        else:
            yield item


def module_of(test):
    """The module that owns a test. An import error is reported by unittest as a _FailedTest named after the module."""
    if type(test).__name__ == "_FailedTest":
        return getattr(test, "_testMethodName", test.id())
    return type(test).__module__


def assign_modules(weights, count):
    """{module: shard index}. Greedy longest-first onto the lightest shard; deterministic.

    `weights` is {module: seconds} for every discovered module (the caller gives a module without a measured weight a
    default one, so a new test file lands somewhere instead of vanishing).
    """
    loads = [0.0] * count
    assigned = {}
    ordered = sorted(weights, key=lambda m: (-weights[m], m))
    for module in ordered:
        index = min(range(count), key=lambda i: (loads[i], i))
        assigned[module] = index
        loads[index] += weights[module]
    return assigned


def load_weights(path):
    """{module: seconds} from a text file of `module seconds` lines (`#` starts a comment)."""
    weights = {}
    if not path:
        return weights
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.split("#", 1)[0].strip()
            if line:
                module, seconds = line.split()
                weights[module] = float(seconds)
    return weights


class RecordingMixin:
    """Remembers the outcome of every test id (the worst one if a test has several, e.g. failing subtests)."""

    RANK = {"ok": 0, "skip": 1, "xfail": 1, "xpass": 2, "fail": 3, "error": 4}

    def stopTest(self, test):
        """Seconds since the previous test finished (or since the first test started): the test plus the class
        fixtures set up before it. The sum of all is the wall time of the run without the database creation."""
        faulthandler.cancel_dump_traceback_later()
        now = time.monotonic()
        last = self.__dict__.get("_last_stop")
        if last is None:
            last = self.__dict__.get("_first_start", now)
        self.__dict__.setdefault("durations", {})[test.id()] = round(now - last, 3)
        self.__dict__["_last_stop"] = now
        super().stopTest(test)

    def startTest(self, test):
        self.__dict__.setdefault("_first_start", time.monotonic())
        # Hang diagnosis (parked item P16: the job stalled twice with no output): when one test runs longer than
        # STALL_SECONDS, the stack of every thread is written to stderr, so the log shows where it waits (Redis,
        # Celery, a lock, the network). It only prints; the step timeout of the workflow ends a real hang.
        faulthandler.dump_traceback_later(STALL_SECONDS, exit=False)
        super().startTest(test)

    def _note(self, test, outcome):
        outcomes = self.__dict__.setdefault("recorded", {})
        previous = outcomes.get(test.id())
        if previous is None or self.RANK[outcome] > self.RANK[previous]:
            outcomes[test.id()] = outcome

    def addSuccess(self, test):
        self._note(test, "ok")
        super().addSuccess(test)

    def addFailure(self, test, err):
        self._note(test, "fail")
        super().addFailure(test, err)

    def addError(self, test, err):
        self._note(test, "error")
        super().addError(test, err)

    def addSkip(self, test, reason):
        self._note(test, "skip")
        super().addSkip(test, reason)

    def addExpectedFailure(self, test, err):
        self._note(test, "xfail")
        super().addExpectedFailure(test, err)

    def addUnexpectedSuccess(self, test):
        self._note(test, "xpass")
        super().addUnexpectedSuccess(test)

    def addSubTest(self, test, subtest, err):
        if err is not None:
            self._note(test, "fail" if issubclass(err[0], test.failureException) else "error")
        super().addSubTest(test, subtest, err)


class ShardRunner(DiscoverRunner):
    @classmethod
    def add_arguments(cls, parser):
        super().add_arguments(parser)
        parser.add_argument("--shard-index", type=int, default=0)
        parser.add_argument("--shard-count", type=int, default=1)
        parser.add_argument("--shard-weights", default="", help="text file of `module seconds` lines")
        parser.add_argument("--shard-default-weight", type=float, default=DEFAULT_WEIGHT)
        parser.add_argument("--report", default="", help="write the JSON report here")

    def __init__(self, shard_index=0, shard_count=1, shard_weights="", shard_default_weight=DEFAULT_WEIGHT, report="", **kwargs):
        super().__init__(**kwargs)
        if shard_count < 1 or not 0 <= shard_index < shard_count:
            raise ValueError("--shard-index must be in 0..shard-count-1")
        if shard_count > 1 and self.parallel > 1:
            raise ValueError("--parallel is not supported with shards (the shards share one Redis per job)")
        self.shard_index = shard_index
        self.shard_count = shard_count
        self.shard_weights = shard_weights
        self.shard_default_weight = shard_default_weight
        self.report = report
        self.discovered = []
        self.selected = []

    def get_resultclass(self):
        base = super().get_resultclass() or unittest.TextTestResult
        return type("RecordingResult", (RecordingMixin, base), {})

    def build_suite(self, test_labels=None, extra_tests=None, **kwargs):
        suite = super().build_suite(test_labels, extra_tests, **kwargs)
        cases = list(flatten(suite))
        self.discovered = sorted(case.id() for case in cases)
        if self.shard_count > 1:
            weights = load_weights(self.shard_weights)
            modules = {module_of(case): weights.get(module_of(case), self.shard_default_weight) for case in cases}
            assigned = assign_modules(modules, self.shard_count)
            chosen = [case for case in cases if assigned[module_of(case)] == self.shard_index]
            suite = reorder_suite(unittest.TestSuite(chosen), self.reorder_by, self.reverse)
            cases = chosen
        self.selected = sorted(case.id() for case in cases)
        return suite

    def run_suite(self, suite, **kwargs):
        result = super().run_suite(suite, **kwargs)
        if self.report:
            report = {
                "shard_index": self.shard_index,
                "shard_count": self.shard_count,
                "discovered": self.discovered,
                "selected": self.selected,
                "outcomes": getattr(result, "recorded", {}),
                "durations": getattr(result, "durations", {}),
                "tests_run": result.testsRun,
                "was_successful": result.wasSuccessful(),
            }
            with open(self.report, "w", encoding="utf-8") as handle:
                json.dump(report, handle, indent=1, sort_keys=True)
        return result
