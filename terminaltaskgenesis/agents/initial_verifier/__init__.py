"""Compile public criteria into an isolated Harbor RewardKit verifier."""

import ast
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path

from ...harness import runtime
from ...harness.core import InfrastructureError, Problem, Suite, require, save, write_files
from ...protocols.schemas import number, obj, validate, validate_response
from ..env_agent import dockerfile
from ..plan_agent import accepts_number, numeric_limits, output_bindings
from .criteria import bind_paths, validate_check
from .prompts import REPAIR, WRITE
from .schema import repair_schema, verifier_fields


def staging_script(artifacts):
    """Stage pristine inputs and only the supplied replacements, preserving modes."""
    return (
        r"""cp -Rp "$bundle/inputs" "$work/base"
(
    cd "$work/base"
"""
        + runtime.stage_submission(artifacts)
        + r""")
uid=$(id -u)
find "$work/base" ! -user "$uid" -exec chown -h "$uid:$(id -g)" {} +
"""
    )


def wrapper(artifacts):
    return (
        r"""#!/bin/sh
set -eu
bundle=/tests
python=/opt/rewardkit/venv/bin/python
if [ "$#" -gt 0 ]; then
    exec "$python" -I "$bundle/runner.py" "$@"
fi
mkdir -p /logs/verifier
chmod 700 /tests /logs/verifier
rm -f /logs/verifier/reward.json /logs/verifier/reward-details.json /logs/verifier/reward.txt /logs/verifier/checker-error.json
SUBMISSION=/app
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
"""
        + staging_script(artifacts)
        + r"""# Keep the uploaded tree outside the path used by isolated reruns.
cd /
mv /app "$work/handoff"
trap 'mv "$work/handoff" /app && rm -rf "$work"' EXIT
"$python" -I "$bundle/runner.py" "$work/base"
"""
    )


class _FragmentErrors(SyntaxError):
    """Syntax errors attributable to model-written fragments, in source coordinates."""

    def __init__(self, errors):
        self.errors = errors
        super().__init__("; ".join(
            f"{e['rule'] or 'helpers'} line {e['lineno']}: {e['message']}" for e in errors
        ))


def _diagnostic(exc, source, rule=None, prefix=0):
    return dict(
        field="helpers" if rule is None else "checks", rule=rule, source=source,
        error_type=type(exc).__name__, message=exc.msg,
        lineno=exc.lineno - prefix if exc.lineno else None, offset=exc.offset,
    )


def criteria_source(checks: dict, helpers: str, limits: dict, task=None) -> str:
    """Compile each fragment and the complete module without executing generated code."""
    errors = []
    try:
        compile(helpers, "helpers", "exec")
    except SyntaxError as exc:
        errors.append(_diagnostic(exc, helpers))
    blocks = [
        """import json
from decimal import Decimal
from pathlib import Path
import rewardkit as rk
from runner import INPUTS, FIXTURES, evaluate, output, run

@rk.criterion(shared=True)
def _ttg_custom(workspace, fn, rule, binding):
    return evaluate(workspace, fn, rule, binding)
""",
        helpers,
    ]
    bindings = output_bindings(task) if task else {}
    for index, (key, check) in enumerate(checks.items()):
        try:
            binding = bindings.get(key)
            scoped = binding is not None and "output_schema" not in task["success_criteria"][key]
            validate_check(check, numeric=key in limits, scoped=scoped)
        except ValueError as exc:
            raise ValueError(f"{key}: {exc}") from exc
        if check["type"] == "builtin":
            blocks.append(f"rk.{check['function']}(name={key!r}, **{check['args']!r})")
        else:
            source = check["source"]
            fn = f"_check_{index}"
            # Indenting raw lines corrupts multiline strings and embedded scripts.
            filename = f"checks/{key}/source"
            if check.get("output_scope") == "criterion":
                # The declaring ID still enforces the complete public schema. Its sibling
                # observes the same JSON independently, including the required runtime read.
                binding = (*binding[:2], {})
            args = "workspace, output" if binding and not binding[1] else "workspace"
            module = ast.parse(f"def {fn}({args}): pass")
            try:
                body = ast.parse(source, filename=filename).body
                if not body:
                    raise SyntaxError("Expected a Python statement", (filename, 1, 1, source))
                module.body[0].body = body
                # Parsing alone accepts constructs such as 'continue' outside a loop.
                compile(module, filename, "exec")
            except SyntaxError as exc:
                errors.append(_diagnostic(exc, source, key))
                continue
            blocks.append(ast.unparse(module))
            blocks.append(f"rk._ttg_custom({fn}, {key!r}, {binding!r}, name={key!r})")
    if errors:
        raise _FragmentErrors(errors)
    source = "\n\n".join(blocks) + "\n"
    try:
        compile(source, "criteria/checks.py", "exec")
    except SyntaxError as exc:
        # A future import may compile alone but fail below the registration preamble.
        prefix = blocks[0].count("\n") + 2
        if exc.lineno and prefix < exc.lineno <= prefix + len(helpers.splitlines()):
            raise _FragmentErrors([_diagnostic(exc, helpers, prefix=prefix)]) from exc
        raise
    return source


def _repair(ctx, spec, errors, folder, index):
    """Request replacements for the failing source fragments only."""
    public = dict(task_instruction=ctx.plan["task_instruction"])
    ctx.event("verifier_syntax_retry", index=index)
    patch = ctx.ask("verifier_repair", REPAIR, **public, previous=spec, errors=errors)
    save(folder / f"raw-{index:02d}.json", patch)
    validate(repair_schema({**public, "errors": errors}), patch)
    revised = {**spec, **patch, "checks": {**spec["checks"], **patch.get("checks", {})}}
    validate_response("verifier", revised, public)
    return revised


def _checked_source(ctx, spec, task, limits, retry_syntax):
    """Only syntax errors in Initial Verifier source consume the local retry budget."""
    folder = ctx.folder / "verifier-syntax"
    if retry_syntax:
        folder.mkdir()
        save(folder / "raw-00.json", spec)
    index = 0
    while True:
        try:
            checks = bind_paths(spec["checks"], task)
            source = criteria_source(checks, spec["helpers"], limits, task)
        except _FragmentErrors as exc:
            if not retry_syntax:
                raise Problem(ctx.stage, f"Invalid RewardKit criterion: {exc}") from exc
            errors = exc.errors
            path = folder / f"errors-{index:02d}.json"
            save(path, errors)
            ctx.event(
                "verifier_syntax_error", index=index, path=str(path.relative_to(ctx.root)),
                errors=[{k: v for k, v in e.items() if k != "source"} for e in errors],
            )
            if index >= ctx.verifier_syntax_retries:
                raise Problem("verifier", f"Invalid RewardKit criterion after {index} retries: {exc}") from exc
        except (SyntaxError, ValueError) as exc:
            raise Problem(ctx.stage, f"Invalid RewardKit criterion: {exc}") from exc
        else:
            return spec, source, index
        index += 1
        spec = _repair(ctx, spec, errors, folder, index)


REWARDKIT = """COPY --from=ghcr.io/astral-sh/uv@sha256:95f2aa1fe59274951cfe9b0cbc7972e879ff1004bc8945d130a32eb0dbd85945 /uv /opt/ttg-uv
RUN export UV_PYTHON_INSTALL_DIR=/opt/rewardkit/python UV_NO_CACHE=1 UV_HTTP_TIMEOUT=240 && /opt/ttg-uv venv --managed-python --python 3.12 /opt/rewardkit/venv && /opt/ttg-uv pip install --python /opt/rewardkit/venv/bin/python 'harbor-rewardkit==0.2.4'{extras} && rm /opt/ttg-uv
ENV LITELLM_LOCAL_MODEL_COST_MAP=True
"""


def compile_suite(ctx, spec: dict, label: str, *, retry_syntax=False) -> Suite:
    """One check per public ID. The task defines numeric thresholds, never the model."""
    task = ctx.plan["task_instruction"]
    defs = {}
    try:
        suite = obj(**verifier_fields({"task_instruction": task}, defs, revision=ctx.stage == "refinement"))
        validate({**suite, "$defs": defs}, spec)
    except ValueError as exc:
        raise Problem(ctx.stage, f"Invalid verifier: {exc}") from exc
    limits = {
        key: [str(v) if v is not None else None for v in numeric_limits(rule)]
        for key, rule in ctx.criteria.items()
        if number(rule.get("reference"))
    }
    spec, source, index = _checked_source(ctx, spec, task, limits, retry_syntax)
    folder = ctx.folder / label
    write_files(
        folder / "criteria",
        {
            "checks.py": source,
            "reward.toml": '[scoring.checks]\naggregation = "all-pass"\n',
        },
    )
    write_files(folder / "fixtures", spec["fixtures"])
    save(folder / "limits.json", limits)
    shutil.copyfile(Path(__file__).with_name("runner.py"), folder / "runner.py")
    try:
        compile((folder / "runner.py").read_bytes(), "runner.py", "exec")
    except SyntaxError as exc:
        raise Problem(ctx.stage, f"Invalid verifier runner: {exc}") from exc
    if retry_syntax:
        final = ctx.folder / "verifier-syntax" / "final.json"
        save(final, spec)
        ctx.event("verifier_syntax_valid", index=index, path=str(final.relative_to(ctx.root)))
    shutil.copytree(ctx.environment / "workspace", folder / "inputs")
    runner = folder / "test.sh"
    runner.write_text(wrapper(ctx.artifacts))
    runner.chmod(0o755)
    packages = [
        pkg
        for name, pkg in (("image_size_equals", "Pillow"), ("xlsx_cell_equals", "openpyxl"))
        if any(check.get("function") == name for check in spec["checks"].values())
    ]
    if any("output_schema" in rule for rule in ctx.criteria.values()):
        packages.append("'jsonschema>=4.18'")
    install = REWARDKIT.format(extras="".join(f" {p}" for p in packages))
    recipe = dockerfile(ctx.workspace, private=True, artifacts=ctx.artifacts, verifier_setup=install)
    recipe += (
        "RUN /bin/sh -n /tests/test.sh && /opt/rewardkit/venv/bin/python -I "
        "-m py_compile /tests/runner.py /tests/criteria/checks.py\n"
    )
    (folder / "Dockerfile").write_text(recipe)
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
    """Probe the exact Decimal predicate used by the RewardKit criterion."""
    for key, rule in ctx.criteria.items():
        if not number(rule.get("reference")):
            continue
        empty = ctx.folder / "empty"
        empty.mkdir(exist_ok=True)
        for point in boundary_values(rule):
            value = format(point, "f")
            expected = 0 if accepts_number(rule, point) else 1
            result = runtime.execute(
                ctx,
                suite.image,
                f"sh /tests/test.sh --boundary {key} {value}",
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


class CheckerError(Problem):
    """A verifier failed to return a usable score. Preserve its structured attribution."""

    def __init__(self, target, message, rule, kind):
        super().__init__(target, message)
        self.rule = rule
        self.kind = kind


def grade(ctx, suite, artifact_dir, name, target="verifier", *, observations=None):
    try:
        result = runtime.execute(
            ctx, suite.image, "sh /tests/test.sh", name, submission=artifact_dir, grading=True
        )
    except InfrastructureError:
        raise
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        ctx.event("infrastructure_error", target=target, name=name, reason=str(exc))
        raise InfrastructureError(f"Could not run checks on {name}: {exc}") from exc
    failed = None
    kind = "checker_error"
    try:
        if result.code:
            if isinstance(result.report, dict):
                failed = result.report.get("failed_rule")
            raise ValueError(result.output)
        reward = result.report["reward"]
        results = {}
        for row in reward["criteria"]:
            key = row["name"]
            if row.get("error"):
                failed = key
                raise ValueError(f"Criterion error: {key}")
            if key in results or key not in suite.files["checks"]:
                failed, kind = key, "contract_error"
                raise ValueError(f"Unexpected or duplicate criterion result: {key}")
            if type(row["raw"]) is not bool or row["value"] != row["raw"]:
                failed = key
                raise ValueError(f"Invalid criterion result: {key}")
            results[key] = row["raw"]
        missing = suite.files["checks"].keys() - results.keys()
        if missing:
            failed, kind = next(iter(missing)) if len(missing) == 1 else None, "contract_error"
            raise ValueError("Missing RewardKit criteria")
        if reward["score"] != all(results.values()):
            raise ValueError("Incomplete or inconsistent RewardKit results")
    except (KeyError, TypeError, ValueError) as exc:
        rule = failed if isinstance(failed, str) and failed in suite.files["checks"] else None
        ctx.event(
            "checker_error",
            target=target,
            name=name,
            rule=rule, error_type=kind,
            exit_code=result.code,
            output=str(exc),
        )
        raise CheckerError(target, f"Grading failed on {name}: {exc}", rule, kind) from exc
    if observations is not None:
        for row in reward["criteria"]:
            if not row["raw"]:
                key = row["name"]
                observations[key] = dict(reason=row.get("reasoning") or row.get("description")
                                         or f"Check {key} rejected the submitted artifact",
                                         exit_code=result.code, output=result.output)
    ctx.event("grade", name=name, checks=results, rewardkit=reward)
    return results


class InitialVerifier:
    def run(self, ctx) -> None:
        """Build ctx.initial from public success criteria and workspace, then test numeric boundaries."""
        feedback = ctx.feedback.get("feedback") if ctx.feedback.get("target") == "verifier" else None
        previous = ctx.initial.files if ctx.initial else None
        ctx.initial = ctx.grader = None
        if feedback and any(e["stage"] == "verifier" and e["action"] == "checker_error"
                            and e["attempt"] == ctx.attempt - 1 for e in ctx.history[ctx.task_start:]):
            previous = None
        spec = ctx.ask(
            "verifier",
            WRITE,
            task_instruction=ctx.plan["task_instruction"],
            workspace={k: ctx.workspace[k] for k in ("files", "directories", "base_image", "install")},
            previous=previous,
            feedback=feedback,
        )
        ctx.initial = compile_suite(ctx, spec, "initial", retry_syntax=True)
        ctx.grader = ctx.initial
        check_boundaries(ctx, ctx.initial, "verifier")
        empty = ctx.folder / "empty"
        empty.mkdir(exist_ok=True)
        grade(ctx, ctx.initial, empty, "verifier-empty")
        ctx.event(
            "initial_verifier", rules=list(spec["checks"]), path=str(ctx.initial.folder.relative_to(ctx.root))
        )
