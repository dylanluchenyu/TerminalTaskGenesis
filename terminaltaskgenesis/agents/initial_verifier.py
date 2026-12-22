"""Independently generate audit evidence and executable checks for the public contract."""

import re
import shutil

from .. import runtime
from ..core import Problem, Suite, require, write_files

CONTRACT = """Return {"checks":{"rule_id":"complete POSIX sh script"},"fixtures":{"path":"optional text"}}.
One executable script per criterion. Exit 0 on pass, 1 on a wrong or missing submission,
2 on internal error. Work in /app with ONLY the submitted artifacts. Original inputs are under
"$TESTS_DIR/inputs" and your fixtures under "$TESTS_DIR/fixtures". Use the installed tools.
Check actual outcomes and accept all legitimate alternatives. Create private edge cases as needed.
If checking submitted programs, isolate them from private labels. Never trust their own reports.
Do not require anything the solver could not infer from the public task."""

AUDIT = (
    """Independently derive correctness from the public contract and starting files. Use
a simple trusted calculation, invariants, or independent replay, with evidence for each criterion.
Do not assume a unique answer. """
    + CONTRACT
)

WRITE = (
    """Implement the grading plan using private tests derived from the public requirements.
Correct any documented setup failure or regression. """
    + CONTRACT
)


def wrapper(rules):
    # Harbor reads reward.txt. The coordinator records each rule's result.
    return (
        r"""#!/bin/sh
set -eu
TESTS_DIR=$(cd "$(dirname "$0")" && pwd)
export TESTS_DIR
logs=${VERIFIER_LOG_DIR:-/logs/verifier}
mkdir -p "$logs"
cd "${APP_DIR:-/app}"
reward=1
for id in """
        + " ".join(rules)
        + r"""; do
    rc=0
    sh "$TESTS_DIR/checks/$id.sh" > "$logs/$id.log" 2>&1 || rc=$?
    case "$rc" in
        0) ;;
        1) reward=0 ;;
        *) cat "$logs/$id.log" >&2; exit 2 ;;
    esac
    printf 'TTG_CHECK %s %s\n' "$id" "$rc"
done
printf '%s\n' "$reward" > "$logs/reward.txt"
"""
    )


def compile_suite(ctx, spec, label):
    require(
        set(spec["checks"]) == set(ctx.rules) and all(s.strip() for s in spec["checks"].values()),
        ctx.stage,
        "Expected one nonempty script for every public criterion",
    )
    folder = ctx.folder / label
    write_files(folder / "checks", {name + ".sh": body for name, body in spec["checks"].items()})
    write_files(folder / "fixtures", spec.get("fixtures", {}))
    shutil.copytree(ctx.environment / "workspace", folder / "inputs")
    (folder / "Dockerfile").write_text(runtime.dockerfile(ctx.workspace, private=True))
    runner = folder / "test.sh"
    runner.write_text(wrapper(ctx.rules))
    runner.chmod(0o755)
    return Suite(spec, runtime.build(ctx, folder, label), folder)


def grade(ctx, suite, artifact_dir, name, target="verifier"):
    result = runtime.execute(ctx, suite.image, "sh /tests/test.sh", name, submission=artifact_dir)
    results = {key: rc == "0" for key, rc in re.findall(r"^TTG_CHECK ([\w-]+) ([01])$", result.output, re.M)}
    if result.code or set(results) != set(ctx.rules):
        if suite is ctx.audit:
            ctx.audit = None
            ctx.candidates.clear()
            ctx.regressions.clear()
        raise Problem(target, f"Grading failed on {name}: {result.output}")
    ctx.event("grade", name=name, checks=results)
    return results


class InitialVerifier:
    def run(self, ctx):
        common = dict(instruction=ctx.instruction, workspace=ctx.workspace, criteria=ctx.criteria)
        if ctx.audit is None:
            ctx.audit = compile_suite(ctx, ctx.ask("audit", AUDIT, **common), "audit")
        spec = ctx.ask(
            "verifier",
            WRITE,
            **common,
            refined_rubric=ctx.rubric,
            previous=ctx.initial.files if ctx.initial else None,
            regressions=[c.evidence() for c in ctx.regressions],
            feedback=ctx.repair_reason,
        )
        ctx.initial = compile_suite(ctx, spec, "initial")
        ctx.grader = ctx.initial
