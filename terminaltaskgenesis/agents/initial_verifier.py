"""Build the first executable verifier before any submission is generated."""

import re
import shutil
import subprocess
from decimal import Decimal

from .. import runtime
from ..core import Problem, Suite, require, shell_script, write_files
from .planning import accepts_number, number, numeric_limits
from .prompts import WRITE


def wrapper(rules, artifacts):
    # Harbor reads reward.txt. The coordinator records each rule's result.
    return (
        r"""#!/bin/sh
set -eu
bundle=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export TESTS_DIR="$work/tests"
logs=${VERIFIER_LOG_DIR:-/logs/verifier}
mkdir -p "$logs"
SUBMISSION=$(cd "${APP_DIR:-/app}" && pwd -P)
cp -Rp "$bundle/inputs" "$work/base"
(
    cd "$work/base"
"""
        + runtime.stage_submission(artifacts)
        + r""")
# Harbor uploads may carry host IDs. Match the verifier user on the private copy.
uid=$(id -u)
find "$work/base" ! -user "$uid" -exec chown -h "$uid:$(id -g)" {} +
# Keep custom source directories intact. Absolute reruns in the container require /app.
if [ "$SUBMISSION" = /app ]; then
    cd /app
else
    export APP_DIR="$work/app"
    mkdir "$APP_DIR"
    cd "$APP_DIR"
fi
reward=1
for id in """
        + " ".join(rules)
        + r"""; do
    rm -rf ./* ./.[!.]* ./..?* "$TESTS_DIR"
    cp -Rp "$work/base/." .
    cp -Rp "$bundle" "$TESTS_DIR"
    rc=0
    check="$TESTS_DIR/checks/$id.sh"
    compare="$TESTS_DIR/comparisons/$id.sh"
    if [ -f "$compare" ]; then
        value=$(sh "$check" 2>"$logs/$id.log") || rc=$?
        if [ "$rc" -eq 0 ] && [ -z "$value" ]; then
            echo "Missing numeric measurement" >> "$logs/$id.log"
            rc=2
        elif [ "$rc" -eq 0 ]; then
            sh "$compare" "$value" >> "$logs/$id.log" 2>&1 || rc=$?
        fi
    else
        sh "$check" > "$logs/$id.log" 2>&1 || rc=$?
    fi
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


def compile_suite(ctx, spec: dict, label: str) -> Suite:
    """Build checks, numeric comparisons and text fixtures. Only initial drafts may have ID gaps."""
    require(
        isinstance(spec["checks"], dict)
        and spec["checks"]
        and (
            spec["checks"].keys() <= (ctx.requirements.keys() | ctx.draft.keys())
            if label == "initial"
            else set(spec["checks"]) == set(ctx.rules)
        )
        and all(shell_script(s) for s in spec["checks"].values()),
        ctx.stage,
        "Initial checks must use known IDs"
        if label == "initial"
        else "Expected one script per public requirement",
    )
    comparisons = spec.get("comparisons", {})
    numeric = {k for k, rule in ctx.requirements.items() if number(rule.get("reference"))}
    require(
        isinstance(comparisons, dict)
        and comparisons.keys() == numeric
        and numeric <= spec["checks"].keys()
        and all(shell_script(s) for s in comparisons.values()),
        ctx.stage,
        f"Provide a measurement and a comparison script for each public numeric target: {sorted(numeric)}",
    )
    fixtures = spec.get("fixtures", {})
    require(
        isinstance(fixtures, dict) and all(isinstance(value, str) for value in fixtures.values()),
        ctx.stage,
        "Fixtures must map paths to text",
    )
    folder = ctx.folder / label
    write_files(folder / "checks", {name + ".sh": body for name, body in spec["checks"].items()})
    if comparisons:
        write_files(folder / "comparisons", {name + ".sh": body for name, body in comparisons.items()})
    write_files(folder / "fixtures", fixtures)
    shutil.copytree(ctx.environment / "workspace", folder / "inputs")
    (folder / "Dockerfile").write_text(runtime.dockerfile(ctx.workspace, private=True, artifacts=ctx.artifacts))
    runner = folder / "test.sh"
    runner.write_text(wrapper(spec["checks"], ctx.artifacts))
    runner.chmod(0o755)
    return Suite(spec, runtime.build(ctx, folder, label), folder)


def boundary_values(rule):
    """Probe inclusive limits and nearby values without running a timed submission."""
    low, high = numeric_limits(rule)
    places = min(x.as_tuple().exponent for x in (low, high) if x is not None)
    step = Decimal(1).scaleb(min(-2, places) if places < 0 else 0)
    if low is None:
        return [high - step, high, high + step]
    if high is None:
        return [low - step, low, low + step]
    return sorted({low - step, low, Decimal(str(rule["reference"])), high, high + step})


def check_boundaries(ctx, suite, target):
    """Exercise the same comparison scripts used by test.sh, independently of measurement."""
    for key in suite.files.get("comparisons", {}):
        rule = ctx.requirements[key]
        empty = ctx.folder / "empty"
        empty.mkdir(exist_ok=True)
        for point in boundary_values(rule):
            value = format(point, "f")
            expected = 0 if accepts_number(rule, point) else 1
            result = runtime.execute(
                ctx,
                suite.image,
                f"sh /tests/comparisons/{key}.sh {value}",
                f"boundary/{key}/{value}",
                submission=empty,
            )
            ctx.event(
                "boundary_check",
                rule=key,
                value=value,
                expected_exit=expected,
                exit_code=result.code,
                target=target,
            )
            require(
                result.code == expected,
                target,
                f"{key} comparison at {value}: expected exit {expected}, got {result.code}. {result.output}",
            )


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
    def run(self, ctx) -> None:
        """Build ctx.initial from the public workspace and draft, then test numeric boundaries."""
        # Retry reasons can contain submissions, private readings and trajectory paths.
        feedback = None
        previous = ctx.initial.files if ctx.initial and not ctx.regressions else None
        if ctx.repair_reason:
            rules = sorted(ctx.requirements.keys() & set(ctx.feedback.get("rules", [])))
            feedback = "Recheck the public conditions and checker exits."
            for event in reversed(ctx.history):
                if event["attempt"] != ctx.attempt - 1:
                    continue
                if event["action"] == "checker_error":
                    # Keep the failed suite on disk without seeding its broken control flow.
                    previous = None
                    feedback = (
                        "A checker aborted. Rebuild from the public conditions. For each tool invoked "
                        "on submitted data, separate malformed or incomplete input (exit 1) from "
                        "failure of the checker itself (exit 2). Never forward arbitrary tool exits."
                    )
                    break
                if event["action"] == "boundary_check" and event["expected_exit"] != event["exit_code"]:
                    feedback = "A numeric comparison disagreed with a published boundary."
                    break
            if rules:
                feedback += " Affected rules: " + ", ".join(rules)
        spec = ctx.ask(
            "verifier",
            WRITE,
            instruction=ctx.instruction,
            workspace={k: ctx.workspace[k] for k in ("files", "base_image", "install")},
            refined_rubric=ctx.draft,
            previous=previous,
            regressions=sorted({c.rule for c in ctx.regressions if c.rule in ctx.requirements}),
            feedback=feedback,
        )
        ctx.initial = compile_suite(ctx, spec, "initial")
        ctx.grader = ctx.initial
        ctx.final_rubric = {}
        check_boundaries(ctx, ctx.initial, "verifier")
        ctx.event(
            "initial_verifier", rules=list(spec["checks"]), path=str(ctx.initial.folder.relative_to(ctx.root))
        )
