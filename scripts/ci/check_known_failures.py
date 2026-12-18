"""Compares the failures in the output of a Django test run with the documented list of known failures.

    python scripts/ci/check_known_failures.py <test output file> scripts/ci/known-failures.txt

Exit status 0 when the failing tests are exactly the listed ones, 1 when a test fails that is not listed or a listed
test no longer fails (remove its line), 2 when the output is not that of a finished test run.
"""

import re
import sys

FAILED = re.compile(r"^(?:ERROR|FAIL): (\w+) \(([\w.]+)\)", re.M)
FINISHED = re.compile(r"^Ran \d+ tests? in ", re.M)


def failing_tests(output):
    """The ids (`module.Class.method`) of the tests reported as ERROR or FAIL (a test can be listed twice)."""
    return {f"{path}.{name}" for name, path in FAILED.findall(output)}


def known_failures(text):
    lines = (line.split("#", 1)[0].strip() for line in text.splitlines())
    return {line for line in lines if line}


def compare(output, known_text):
    """Returns (status, report lines)."""
    if not FINISHED.search(output):
        return 2, ["The test output has no 'Ran N tests' line: the run did not finish."]
    failing, known = failing_tests(output), known_failures(known_text)
    report = []
    for test in sorted(failing - known):
        report.append(f"NEW FAILURE (not in known-failures.txt): {test}")
    for test in sorted(known - failing):
        report.append(f"NOW PASSING (delete it from known-failures.txt): {test}")
    return (1 if report else 0), report or [
        f"{len(failing)} known failing tests, as listed."
    ]


def main(argv):
    if len(argv) != 3:
        print(__doc__)
        return 2
    with open(argv[1], encoding="utf-8", errors="replace") as handle:
        output = handle.read()
    with open(argv[2], encoding="utf-8") as handle:
        known_text = handle.read()
    status, report = compare(output, known_text)
    print("\n".join(report))
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv))
