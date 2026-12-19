"""Checks the reports of all shards of the `backend-tests` job (written by scripts/ci/ci_runner.py).

    python scripts/ci/check_shards.py <directory with shard-0.json ... shard-<N-1>.json> <N>

Exit status 0 only when
  - exactly the reports shard-0 ... shard-<N-1> exist (a shard that never ran, or ran twice, has no report or a wrong one),
  - every shard discovered the same full list of test ids,
  - the shards' selections are disjoint and together are that full list (no test dropped, none run twice),
  - every selected test has an outcome and the number of tests run matches,
  - no outcome is a failure, an error or an unexpected success.
Prints a per-shard table and the totals. Exit status 1 on a violation, 2 when a report cannot be read.
"""

import json
import os
import sys

BAD = {"fail", "error", "xpass"}


def is_holder(test_id):
    """`setUpClass (module.Class)` / `setUpModule (module)`: unittest's stand-in for a class or module level event."""
    return test_id.startswith(("setUpClass (", "setUpModule ("))


def skipped_by_setup(outcomes, selected):
    """Selected tests that never ran because their class (setUpClass) or module (setUpModule) was skipped."""
    prefixes = [
        test[test.index("(") + 1 : -1] + "."
        for test, outcome in outcomes.items()
        if outcome == "skip" and is_holder(test) and test.endswith(")")
    ]
    return {test for test in selected if test.startswith(tuple(prefixes))} if prefixes else set()


def load(directory, count):
    reports, problems = {}, []
    expected = {f"shard-{i}.json" for i in range(count)}
    present = (
        {name for name in os.listdir(directory) if name.endswith(".json")}
        if os.path.isdir(directory)
        else set()
    )
    for name in sorted(expected - present):
        problems.append(f"MISSING report {name}: that shard did not finish or did not run")
    for name in sorted(present - expected):
        problems.append(f"UNEXPECTED report {name}")
    for index in range(count):
        path = os.path.join(directory, f"shard-{index}.json")
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8") as handle:
                reports[index] = json.load(handle)
        except (OSError, ValueError) as exc:
            problems.append(f"UNREADABLE report shard-{index}.json: {exc}")
    return reports, problems


def check(reports, count):
    """Returns (problems, table lines)."""
    problems, table = [], []
    for index, report in sorted(reports.items()):
        if report.get("shard_index") != index or report.get("shard_count") != count:
            problems.append(
                f"shard-{index}.json says shard {report.get('shard_index')} of {report.get('shard_count')}, expected {index} of {count}"
            )
    if problems or len(reports) != count:
        return problems, table
    discovered = reports[0]["discovered"]
    if not discovered:
        problems.append("no test was discovered")
    if len(set(discovered)) != len(discovered):
        problems.append("the discovered list has duplicate test ids")
    seen = {}
    for index, report in sorted(reports.items()):
        if report["discovered"] != discovered:
            problems.append(f"shard {index} discovered a different test list than shard 0")
        selected = report["selected"]
        if len(set(selected)) != len(selected):
            problems.append(f"shard {index} selected a test id twice")
        for test in selected:
            if test in seen:
                problems.append(f"{test} is selected by shard {seen[test]} and shard {index}")
            seen[test] = index
        outcomes = report["outcomes"]
        skipped = skipped_by_setup(outcomes, selected)
        for test in sorted(set(selected) - set(outcomes) - skipped):
            problems.append(f"shard {index}: no outcome recorded for {test} (selected but not run)")
        if report["tests_run"] != len(selected) - len(skipped):
            problems.append(
                f"shard {index}: ran {report['tests_run']} tests but selected {len(selected) - len(skipped)}"
                + (f" ({len(skipped)} more are in skipped classes)" if skipped else "")
            )
        # an outcome without a selected id is a setUpClass/setUpModule error holder: it is a failure anyway
        for test, outcome in sorted(outcomes.items()):
            if outcome in BAD:
                problems.append(f"shard {index}: {outcome.upper()} {test}")
            if test not in set(selected) and outcome not in BAD and not (outcome == "skip" and is_holder(test)):
                problems.append(f"shard {index}: outcome for unselected test {test}")
        if not report.get("was_successful", False) and not any(o in BAD for o in outcomes.values()):
            problems.append(f"shard {index}: the run was not successful")
        counts = {}
        for outcome in outcomes.values():
            counts[outcome] = counts.get(outcome, 0) + 1
        table.append(
            f"shard {index}: {len(selected)} tests, "
            + ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
            + (f", {len(skipped)} in a skipped class" if skipped else "")
        )
    for test in sorted(set(discovered) - set(seen)):
        problems.append(f"{test} was discovered but no shard selected it")
    for test in sorted(set(seen) - set(discovered)):
        problems.append(f"{test} was selected but never discovered")
    table.append(f"total: {len(seen)} tests selected of {len(discovered)} discovered")
    return problems, table


def main(argv):
    if len(argv) != 3:
        print(__doc__)
        return 2
    directory, count = argv[1], int(argv[2])
    reports, problems = load(directory, count)
    if any(p.startswith("UNREADABLE") for p in problems):
        print("\n".join(problems))
        return 2
    more, table = check(reports, count)
    problems += more
    print("\n".join(table))
    if problems:
        print("\n".join(["PROBLEMS:"] + problems))
        return 1
    print("OK: every discovered test ran exactly once, in one shard, and none failed.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
