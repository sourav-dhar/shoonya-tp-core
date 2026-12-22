"""Structure of .github/workflows/backend-tests.yml, checked by scripts/ci/check_workflow.py: the job named `backend-tests`
(the required check) must stay a gate that cannot be green when a shard failed, was skipped or never reported.

Each rule has a mutation test: the real workflow text is changed in one way (a weaker comparison, a job dropped from
`needs`, `always()` removed, the matrix out of step with SHARD_COUNT, `continue-on-error` or `|| true` on a gating
step, a path filter, `pull_request_target`, an unpinned action) and the check must report it.
PyYAML is already in backend/deploy/requirements.txt; the test container mounts `.github` read-only (docker-compose-test.yml).
"""

import importlib.util
from pathlib import Path

import yaml
from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[3]  # <repo> (in the test container: /usr/src)
WORKFLOW = ROOT / ".github" / "workflows" / "backend-tests.yml"
spec = importlib.util.spec_from_file_location("check_workflow", ROOT / "scripts" / "ci" / "check_workflow.py")
check_workflow = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check_workflow)

TEXT = WORKFLOW.read_text(encoding="utf-8")


def problems(text):
    return check_workflow.check(yaml.safe_load(text))


def mutate(old, new, count=1):
    assert old in TEXT, f"the mutation target is not in the workflow any more: {old!r}"
    return TEXT.replace(old, new, count)


class RealWorkflowTests(SimpleTestCase):
    def test_the_workflow_file_is_there(self):
        self.assertTrue(WORKFLOW.is_file(), f"{WORKFLOW} is not mounted in the test container")

    def test_the_real_workflow_has_no_problem(self):
        self.assertEqual(problems(TEXT), [])

    def test_the_gate_is_named_exactly_backend_tests(self):
        wf = yaml.safe_load(TEXT)
        self.assertEqual(wf["jobs"]["backend-tests"]["name"], "backend-tests")

    def test_the_gate_waits_for_every_other_job(self):
        wf = yaml.safe_load(TEXT)
        others = set(wf["jobs"]) - {"backend-tests"}
        self.assertEqual(set(wf["jobs"]["backend-tests"]["needs"]), others)

    def test_the_matrix_is_range_of_shard_count(self):
        wf = yaml.safe_load(TEXT)
        self.assertEqual(
            wf["jobs"]["shard"]["strategy"]["matrix"]["index"], list(range(int(wf["env"]["SHARD_COUNT"])))
        )

    def test_the_suite_step_has_a_25_minute_limit_and_verbose_output(self):
        wf = yaml.safe_load(TEXT)
        (step,) = [s for s in wf["jobs"]["shard"]["steps"] if "manage.py test" in s.get("run", "")]
        self.assertEqual(step["timeout-minutes"], 25)
        self.assertIn("--verbosity 2", step["run"])

    def test_the_diagnostic_step_shows_the_whole_query_and_the_server_version(self):
        wf = yaml.safe_load(TEXT)
        (step,) = [s for s in wf["jobs"]["shard"]["steps"] if s.get("name", "").startswith("Postgres state")]
        self.assertIn("left(query, 4000)", step["run"])
        self.assertNotIn("left(query, 600)", step["run"])
        self.assertIn("select version()", step["run"])
        self.assertTrue(step["continue-on-error"])
        # the test database is destroyed after a normal failing run: the step must not fail on that
        self.assertIn("test_main", step["run"])
        self.assertRegex(step["run"], r"(?s)pg_database|\\l")


class WorkflowMutantTests(SimpleTestCase):
    """The five mutants a reviewer named, and the other ways the gate could be weakened."""

    def assertCaught(self, text, fragment):
        found = problems(text)
        self.assertTrue(any(fragment in p for p in found), f"{fragment!r} not reported; got {found}")

    # 1. a weakened comparison with `success`
    def test_comparison_weakened_for_the_shards(self):
        self.assertCaught(mutate('test "$SHARD_RESULT" = "success"', 'test "$SHARD_RESULT" != "failure"'), "SHARD_RESULT")

    def test_comparison_weakened_for_the_checks(self):
        self.assertCaught(mutate('test "$CHECKS_RESULT" = "success"', 'test "$CHECKS_RESULT" != "failure"'), "CHECKS_RESULT")

    def test_the_comparisons_joined_by_or(self):
        self.assertCaught(mutate('"success" && test "$CHECKS_RESULT"', '"success" || test "$CHECKS_RESULT"'), "||")

    def test_a_result_that_is_not_read_at_all(self):
        self.assertCaught(mutate("CHECKS_RESULT: ${{ needs.checks.result }}", "CHECKS_RESULT: success"), "needs.checks.result")

    # 2. a job dropped from `needs`
    def test_checks_dropped_from_needs(self):
        self.assertCaught(mutate("needs: [shard, checks, hubio]", "needs: [shard, hubio]"), "needs")

    def test_shard_dropped_from_needs(self):
        self.assertCaught(mutate("needs: [shard, checks, hubio]", "needs: [checks, hubio]"), "needs")

    # 3. always() removed from the gate
    def test_always_removed_from_the_gate(self):
        self.assertCaught(mutate("    needs: [shard, checks, hubio]\n    if: ${{ always() }}\n", "    needs: [shard, checks, hubio]\n"), "always()")

    def test_always_replaced_by_success(self):
        self.assertCaught(mutate("    if: ${{ always() }}\n    runs-on: ubuntu-26.04\n    timeout-minutes: 10", "    if: ${{ success() }}\n    runs-on: ubuntu-26.04\n    timeout-minutes: 10"), "always()")

    # 4. the matrix and SHARD_COUNT drift apart
    def test_matrix_shorter_than_shard_count(self):
        self.assertCaught(mutate("index: [0, 1, 2, 3]", "index: [0, 1, 2]"), "matrix")

    def test_shard_count_larger_than_matrix(self):
        self.assertCaught(mutate('SHARD_COUNT: "4"', 'SHARD_COUNT: "5"'), "matrix")

    def test_fail_fast_turned_on(self):
        self.assertCaught(mutate("fail-fast: false", "fail-fast: true"), "fail-fast")

    # 5. continue-on-error or `|| true` on a gating step
    def test_continue_on_error_on_the_suite_step(self):
        self.assertCaught(
            mutate("        timeout-minutes: 25\n        run: |\n          mkdir -p ci-report", "        timeout-minutes: 25\n        continue-on-error: true\n        run: |\n          mkdir -p ci-report"),
            "continue-on-error",
        )

    def test_continue_on_error_on_the_gate_job(self):
        self.assertCaught(mutate("    name: backend-tests\n    needs:", "    name: backend-tests\n    continue-on-error: true\n    needs:"), "continue-on-error")

    def test_or_true_on_the_suite_step(self):
        self.assertCaught(mutate('--report "/report/shard-${{ matrix.index }}.json"', '--report "/report/shard-${{ matrix.index }}.json" || true'), "|| true")

    def test_or_true_on_the_migrations_check(self):
        self.assertCaught(mutate("makemigrations --check --dry-run", "makemigrations --check --dry-run || true"), "|| true")

    def test_or_true_on_the_report_check(self):
        self.assertCaught(mutate('check_shards.py reports "$SHARD_COUNT"', 'check_shards.py reports "$SHARD_COUNT" || true'), "|| true")

    # the rest
    def test_the_gate_renamed(self):
        self.assertCaught(mutate("    name: backend-tests\n    needs:", "    name: backend-tests-gate\n    needs:"), "name")

    def test_the_report_check_removed_from_the_gate(self):
        self.assertCaught(mutate('python3 scripts/ci/check_shards.py reports "$SHARD_COUNT"', 'echo skipped'), "check_shards.py")

    def test_a_path_filter_on_pull_requests(self):
        self.assertCaught(mutate("on:\n  pull_request:\n", "on:\n  pull_request:\n    paths: ['backend/**']\n"), "pull_request")

    def test_a_path_ignore_filter_on_pushes(self):
        self.assertCaught(mutate("    branches: [master]\n", "    branches: [master]\n    paths-ignore: ['docs/**']\n"), "push")

    def test_pull_request_target(self):
        self.assertCaught(mutate("on:\n  pull_request:\n", "on:\n  pull_request_target:\n"), "pull_request_target")

    def test_an_action_pinned_by_tag(self):
        self.assertCaught(mutate("actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4.4.0", "actions/checkout@v4"), "pinned")

    def test_an_if_on_the_shard_job(self):
        self.assertCaught(mutate("  shard:\n    name:", "  shard:\n    if: ${{ false }}\n    name:"), "shard")

    # the hub-io image and its tests (hubio/ is not part of the Django suite)
    def test_the_hubio_job_runs_the_tests_of_the_built_image_without_a_network(self):
        wf = yaml.safe_load(TEXT)
        run = "\n".join(step.get("run", "") for step in wf["jobs"]["hubio"]["steps"])
        self.assertIn("docker build --file hubio/Dockerfile --target test", run)
        self.assertIn("docker run --rm --network none", run)

    def test_the_hubio_job_removed(self):
        wf = yaml.safe_load(TEXT)
        del wf["jobs"]["hubio"]
        wf["jobs"]["backend-tests"]["needs"].remove("hubio")
        found = check_workflow.check(wf)
        self.assertTrue(any("no job with the id hubio" in p for p in found), found)

    def test_the_hubio_tests_given_a_network(self):
        self.assertCaught(mutate("docker run --rm --network none --read-only", "docker run --rm --read-only"), "--network none")

    def test_the_hubio_tests_replaced_by_a_build_only(self):
        self.assertCaught(mutate("docker run --rm --network none --read-only", "echo --network none"), "hubio")

    def test_the_hubio_test_command_overridden(self):
        self.assertCaught(mutate("shoonya-hubio-test\n", "shoonya-hubio-test true\n"), "hubio")

    def test_the_hubio_tests_step_skipped(self):
        self.assertCaught(
            mutate("      - name: hub-io tests, without a network\n", "      - name: hub-io tests, without a network\n        if: ${{ false }}\n"),
            "has an if",
        )

    def test_the_hubio_test_entrypoint_replaced(self):
        self.assertCaught(mutate("--security-opt no-new-privileges shoonya-hubio-test", "--security-opt no-new-privileges --entrypoint true shoonya-hubio-test"), "hubio")

    def test_a_second_network_given_to_the_hubio_tests(self):
        self.assertCaught(mutate("docker run --rm --network none --read-only", "docker run --rm --network none --network host --read-only"), "hubio")

    def test_a_shell_that_ignores_the_hubio_test_command(self):
        self.assertCaught(
            mutate("      - name: hub-io tests, without a network\n", "      - name: hub-io tests, without a network\n        shell: bash -c true {0}\n"),
            "shell",
        )

    def test_a_default_shell_for_every_step(self):
        self.assertCaught(mutate("jobs:\n", "defaults:\n  run:\n    shell: bash -c true {0}\njobs:\n"), "defaults")

    def test_the_hubio_test_image_build_only_echoed(self):
        self.assertCaught(mutate("docker build --file hubio/Dockerfile --target test", "echo docker build --file hubio/Dockerfile --target test"), "hubio")

    def test_the_hubio_test_image_replaced_after_the_build(self):
        self.assertCaught(
            mutate("docker build --file hubio/Dockerfile --tag shoonya-hubio .", "docker tag alpine shoonya-hubio-test"),
            "shoonya-hubio-test",
        )

    def test_comparison_weakened_for_hubio(self):
        self.assertCaught(mutate('test "$HUBIO_RESULT" = "success"', 'test "$HUBIO_RESULT" != "failure"'), "HUBIO_RESULT")

    def test_hubio_dropped_from_needs(self):
        self.assertCaught(mutate("needs: [shard, checks, hubio]", "needs: [shard, checks]"), "needs")

    def test_every_mutant_changes_the_text(self):
        # mutate() asserts that its target exists; this guards the helper itself
        self.assertNotEqual(mutate("fail-fast: false", "fail-fast: true"), TEXT)
