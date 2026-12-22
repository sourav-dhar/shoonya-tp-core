"""Structure check of .github/workflows/backend-tests.yml: the job named `backend-tests` (the required check) must stay
a gate that is red when a shard failed, was skipped, was cancelled or never reported.

    python scripts/ci/check_workflow.py .github/workflows/backend-tests.yml     (needs PyYAML)

Used by backend/shoonya_backend/tests/test_ci_workflow.py, which also proves that each rule fails on a mutated workflow.
Exit status 0 when the workflow is as expected, 1 with the list of problems otherwise.
"""

import re
import sys

GATE = "backend-tests"
PINNED = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
DIAGNOSTIC_STEP = "Postgres state"
OR_TRUE = re.compile(r"\|\|\s*true\b")
HUBIO_BUILD = "docker build --file hubio/Dockerfile --target test --tag shoonya-hubio-test ."
HUBIO_TEST = (
    "docker run --rm --network none --read-only --tmpfs /tmp:size=64m --cap-drop ALL "
    "--security-opt no-new-privileges shoonya-hubio-test"
)


def as_list(value):
    return [value] if isinstance(value, str) else list(value or [])


def steps_of(job):
    return job.get("steps") or []


def check(workflow):
    errors = []
    jobs = workflow.get("jobs") or {}
    gate = jobs.get(GATE)
    if gate is None:
        return [f"no job with the id {GATE}"]

    # --- the gate itself
    if gate.get("name") != GATE:
        errors.append(f"the gate's name is {gate.get('name')!r}, it must be exactly {GATE!r} (the required check)")
    others = set(jobs) - {GATE}
    needs = set(as_list(gate.get("needs")))
    if needs != others:
        errors.append(f"the gate's needs {sorted(needs)} must be every other job {sorted(others)}")
    if "always()" not in str(gate.get("if", "")):
        errors.append("the gate has no always() in its if: a failed shard would skip it, and a skipped check counts as passed")
    if "continue-on-error" in gate:
        errors.append("continue-on-error on the gate job")
    gate_steps = steps_of(gate)
    env = {}
    for step in gate_steps:
        env.update(step.get("env") or {})
    run = "\n".join(step.get("run", "") for step in gate_steps)
    for job in sorted(others):
        variables = [name for name, value in env.items() if f"needs.{job}.result" in str(value)]
        if not variables:
            errors.append(f"the gate does not read needs.{job}.result")
        for name in variables:
            if f'test "${name}" = "success"' not in run:
                errors.append(f'the gate does not compare ${name} (needs.{job}.result) with "success"')
    if "||" in run:
        errors.append("the gate's script contains || (the results must be joined with &&)")
    if not any('check_shards.py reports "$SHARD_COUNT"' in step.get("run", "") for step in gate_steps):
        errors.append("the gate does not run check_shards.py on the shard reports")

    # --- no job but the gate may be conditional; no step may hide a failure
    for job_id, job in jobs.items():
        if job_id != GATE and "if" in job:
            errors.append(f"job {job_id} has an if: (a skipped shard must not be possible)")
        if job_id != GATE and "continue-on-error" in job:
            errors.append(f"continue-on-error on job {job_id}")
        for step in steps_of(job):
            name = step.get("name", step.get("uses", "?"))
            if "continue-on-error" in step and not str(step.get("name", "")).startswith(DIAGNOSTIC_STEP):
                errors.append(f"continue-on-error on the step {name!r} of {job_id} (only the diagnostic step may have it)")
            if OR_TRUE.search(step.get("run", "")) and not str(step.get("name", "")).startswith("Inherited app tests"):
                errors.append(f"`|| true` in the step {name!r} of {job_id} (only the inherited-failures step may have it)")
            if job_id != GATE and "manage.py" in step.get("run", "") and "if" in step:
                errors.append(f"the step {name!r} of {job_id} has an if:")
            uses = step.get("uses")
            if uses and not PINNED.match(uses):
                errors.append(f"action {uses!r} is not pinned by a full commit SHA")

    # --- the hub-io job: hubio/ is not part of the Django suite, so this job is the only place its tests run. Its
    # commands are compared whole: an added option (a network, another entry point) or line would change what runs.
    hubio = jobs.get("hubio")
    if hubio is None:
        errors.append("no job with the id hubio: the tests of hubio/ would not run")
    else:
        if "defaults" in workflow or "defaults" in hubio:
            errors.append("defaults: could replace the shell of the hubio steps")
        for step in steps_of(hubio):
            for key in ("if", "shell"):
                if key in step:
                    errors.append(f"the step {step.get('name', step.get('uses', '?'))!r} of hubio has an {key}:")
        lines = [line.strip() for step in steps_of(hubio) for line in step.get("run", "").splitlines()]
        if HUBIO_BUILD not in lines:
            errors.append(f"the hubio job does not build the test image with exactly {HUBIO_BUILD!r}")
        if not any(step.get("run", "").strip() == HUBIO_TEST for step in steps_of(hubio)):
            errors.append(f"the hubio job needs a step whose whole command is {HUBIO_TEST!r} (--network none)")
        for line in lines:
            if "shoonya-hubio-test" in line and line not in (HUBIO_BUILD, HUBIO_TEST):
                errors.append(f"another command of the hubio job names shoonya-hubio-test: {line!r}")

    # --- the matrix is exactly the shard numbers
    shard = jobs.get("shard") or {}
    strategy = shard.get("strategy") or {}
    try:
        count = int(str((workflow.get("env") or {}).get("SHARD_COUNT")))
    except ValueError:
        count = None
    if count is None or (strategy.get("matrix") or {}).get("index") != list(range(count)):
        errors.append(
            f"matrix index {(strategy.get('matrix') or {}).get('index')} is not range(SHARD_COUNT={count})"
        )
    if strategy.get("fail-fast") is not False:
        errors.append("the shard job must have fail-fast: false")
    suite = [s for s in steps_of(shard) if "manage.py test" in s.get("run", "")]
    if len(suite) != 1 or "timeout-minutes" not in suite[0] or "--verbosity 2" not in suite[0].get("run", ""):
        errors.append("the shard job needs exactly one suite step with timeout-minutes and --verbosity 2")

    # --- the triggers: every pull request, every push to master, nothing else
    triggers = workflow.get("on", workflow.get(True)) or {}
    if not isinstance(triggers, dict):
        triggers = {name: None for name in as_list(triggers)}
    if set(triggers) != {"pull_request", "push"}:
        errors.append(f"triggers are {sorted(map(str, triggers))}; expected pull_request and push (no pull_request_target, no workflow_run)")
    if "pull_request_target" in triggers:
        errors.append("pull_request_target is used")
    if triggers.get("pull_request"):
        errors.append(f"pull_request has a filter {triggers['pull_request']}: the gate must run for every pull request")
    if triggers.get("push") != {"branches": ["master"]}:
        errors.append(f"push must be exactly branches: [master] (no paths filters), is {triggers.get('push')}")
    return errors


def main(argv):
    if len(argv) != 2:
        print(__doc__)
        return 2
    import yaml

    with open(argv[1], encoding="utf-8") as handle:
        errors = check(yaml.safe_load(handle))
    print("\n".join(errors) if errors else "OK: the workflow has the expected structure.")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
