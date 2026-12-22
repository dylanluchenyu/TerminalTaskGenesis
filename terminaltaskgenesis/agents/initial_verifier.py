"""Build the first executable verifier before any submission is generated."""

import re
import shutil
import subprocess

from .. import runtime
from ..core import Problem, Suite, nonempty, require, write_files
from .prompts import WRITE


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
        *) printf 'TTG_ERROR %s %s\n' "$id" "$rc" >&2; cat "$logs/$id.log" >&2; exit 2 ;;
    esac
    printf 'TTG_CHECK %s %s\n' "$id" "$rc"
done
printf '%s\n' "$reward" > "$logs/reward.txt"
"""
    )


def compile_suite(ctx, spec, label):
    require(
        isinstance(spec["checks"], dict)
        and spec["checks"]
        and (
            spec["checks"].keys() <= (ctx.requirements.keys() | ctx.draft.keys())
            if label == "initial"
            else set(spec["checks"]) == set(ctx.rules)
        )
        and all(nonempty(s) for s in spec["checks"].values()),
        ctx.stage,
        "Initial checks must use known IDs"
        if label == "initial"
        else "Expected one script per public requirement",
    )
    fixtures = spec.get("fixtures", {})
    require(
        isinstance(fixtures, dict) and all(isinstance(value, str) for value in fixtures.values()),
        ctx.stage,
        "Fixtures must map paths to text",
    )
    folder = ctx.folder / label
    write_files(folder / "checks", {name + ".sh": body for name, body in spec["checks"].items()})
    write_files(folder / "fixtures", fixtures)
    shutil.copytree(ctx.environment / "workspace", folder / "inputs")
    (folder / "Dockerfile").write_text(runtime.dockerfile(ctx.workspace, private=True))
    runner = folder / "test.sh"
    runner.write_text(wrapper(spec["checks"]))
    runner.chmod(0o755)
    return Suite(spec, runtime.build(ctx, folder, label), folder)


def grade(ctx, suite, artifact_dir, name, target="verifier"):
    try:
        result = runtime.execute(ctx, suite.image, "sh /tests/test.sh", name, submission=artifact_dir)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        ctx.event("infrastructure_error", target=target, name=name, reason=str(exc))
        raise Problem(
            "validation" if ctx.stage == "validation" else target, f"Could not run checks on {name}: {exc}"
        ) from exc
    results = {key: rc == "0" for key, rc in re.findall(r"^TTG_CHECK ([\w-]+) ([01])$", result.output, re.M)}
    if result.code or set(results) != set(suite.files["checks"]):
        failed = re.search(r"^TTG_ERROR ([\w-]+) ", result.output, re.M)
        ctx.event(
            "checker_error",
            target=target,
            name=name,
            rule=failed[1] if failed else None,
            exit_code=result.code,
            output=result.output,
        )
        raise Problem(target, f"Grading failed on {name}: {result.output}")
    ctx.event("grade", name=name, checks=results)
    return results


class InitialVerifier:
    def run(self, ctx):
        spec = ctx.ask(
            "verifier",
            WRITE,
            instruction=ctx.instruction,
            workspace={k: ctx.workspace[k] for k in ("files", "base_image", "install")},
            refined_rubric=ctx.draft,
            previous=ctx.initial.files if ctx.initial else None,
            regressions=[c.evidence() for c in ctx.regressions],
            feedback=ctx.repair_reason,
        )
        ctx.initial = compile_suite(ctx, spec, "initial")
        ctx.grader = ctx.initial
        ctx.final_rubric = {}
        ctx.event(
            "initial_verifier", rules=list(spec["checks"]), path=str(ctx.initial.folder.relative_to(ctx.root))
        )
