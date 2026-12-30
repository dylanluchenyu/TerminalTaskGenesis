"""Compile public criteria into an isolated Harbor RewardKit verifier."""

import ast
import builtins
import json
import symtable
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path

from ...harness import runtime
from ...harness.core import InfrastructureError, Problem, Suite, save, write_files
from ...protocols.schemas import InvalidResponse, number, obj, validate
from ..env_agent import dockerfile
from ..plan_agent import accepts_number, numeric_limits
from .criteria import validate_cases
from .prompts import REPAIR, WRITE
from .schema import verifier_fields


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
"$python" -I "$bundle/runner.py" "$work/base" "$work/handoff"
"""
    )


class _FragmentErrors(SyntaxError):
    """Only criterion-local diagnostics can authorize a repair."""

    def __init__(self, errors):
        self.errors = errors
        super().__init__("; ".join(f"{e['rule']}: {e['message']}" for e in errors))


def _predicate(fn, source, filename, entry):
    """Compile without evaluating generated code. Python resolves local and closure names."""
    module = ast.parse(f"def {fn}(results): pass")
    definition = module.body[0]
    definition.body = ast.parse(source, filename=filename).body
    if not definition.body:
        raise SyntaxError("Expected a Python predicate", (filename, 1, 1, source))
    compile(module, filename, "exec")
    code = ast.unparse(module)
    symbols = symtable.symtable(code, filename, "exec")
    available = {"json", "Decimal", "Path", "INPUTS", "handoff", "fixture"} | set(vars(builtins))

    def check_names(table):
        for symbol in table.get_symbols():
            name = symbol.get_name()
            if symbol.is_global() and (symbol.is_assigned() or name not in available):
                line = next((n for n in ast.walk(definition) if isinstance(n, ast.Name) and n.id == name), None)
                raise SyntaxError(f"Undefined or nonlocal checker name {name!r}",
                                  (filename, getattr(line, "lineno", 1), 1, source))
        for child in table.get_children():
            check_names(child)

    check_names(symbols.get_children()[0])
    # Validate literal references. Dynamic indexing remains subject to the runtime mappings.
    for node in ast.walk(definition):
        if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name)
                and node.value.id == "results" and isinstance(node.slice, ast.Constant)
                and node.slice.value not in entry["cases"]):
            raise SyntaxError(f"Unknown case {node.slice.value!r}", (filename, node.lineno, 1, source))
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "fixture"
                and node.args and isinstance(node.args[0], ast.Constant)
                and node.args[0].value not in entry["fixtures"]):
            raise SyntaxError(f"Unknown fixture {node.args[0].value!r}", (filename, node.lineno, 1, source))
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            modules = [node.module] if isinstance(node, ast.ImportFrom) else [n.name for n in node.names]
            if any(name and name.partition(".")[0] in {"runner", "rewardkit", "docker", "subprocess", "os"} for name in modules):
                raise SyntaxError("Declare executions in cases", (filename, node.lineno, 1, source))
        if isinstance(node, ast.Attribute) and node.attr == "files":
            raise SyntaxError("Use the case's outputs by logical key", (filename, node.lineno, 1, source))
    # An early conditional return is a legitimate guard, as are constant returns in local helpers.
    for stmt in definition.body:
        if isinstance(stmt, ast.Return):
            if stmt.value is None or isinstance(stmt.value, ast.Constant):
                raise SyntaxError("Unconditional constant return", (filename, stmt.lineno, 1, source))
            break
        if not isinstance(stmt, (ast.FunctionDef, ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign, ast.Expr, ast.Pass)):
            break
    else:
        raise SyntaxError("Expected a returned verdict", (filename, 1, 1, source))
    return code


def criteria_source(checks):
    """Compile the schema-validated predicates into one RewardKit registration module."""
    blocks = [
        """import json
from decimal import Decimal
from pathlib import Path
import rewardkit as rk
from runner import INPUTS, evaluate, fixture, handoff

@rk.criterion(shared=True)
def _ttg_custom(workspace, fn, rule):
    return evaluate(workspace, fn, rule)
"""
    ]
    errors = []
    for index, (key, entry) in enumerate(checks.items()):
        check = entry["check"]
        if check["type"] == "builtin":
            blocks.append(f"rk.{check['function']}(name={key!r}, **{check['args']!r})")
            continue
        source = check["source"]
        try:
            for case_id, case in entry["cases"].items():
                if "shell" in case:
                    source = case["shell"]
                    result = subprocess.run(["/bin/sh", "-n"], input=source, text=True, capture_output=True)
                    if result.returncode:
                        raise SyntaxError(f"cases.{case_id}.shell: {result.stderr.strip()}")
            source = check["source"]
            fn = f"_check_{index}"
            blocks.append(_predicate(fn, source, f"checks/{key}/check/source", entry))
            blocks.append(f"rk._ttg_custom({fn}, {key!r}, name={key!r})")
        except SyntaxError as exc:
            errors.append(dict(field="checks", rule=key, source=source, error_type=type(exc).__name__,
                               message=exc.msg, lineno=exc.lineno, offset=exc.offset))
    if errors:
        raise _FragmentErrors(errors)
    source = "\n\n".join(blocks) + "\n"
    compile(source, "criteria/checks.py", "exec")
    return source


def _repair(ctx, spec, errors, folder, index):
    public = dict(task_instruction=ctx.plan["task_instruction"])
    ctx.event("verifier_syntax_retry", index=index)
    previous = dict(checks={e["rule"]: spec["checks"][e["rule"]] for e in errors})
    patch = ctx.ask("verifier_repair", REPAIR, **public, previous=previous, errors=errors)
    save(folder / f"raw-{index:02d}.json", patch)
    if patch["checks"].keys() != {error["rule"] for error in errors}:
        raise Problem("verifier", "Repair must replace exactly the affected criteria")
    return dict(checks={**spec["checks"], **patch["checks"]})


def _checked_source(ctx, spec, retry_syntax, criterion_ids):
    folder = ctx.folder / "verifier-syntax"
    task = ctx.plan["task_instruction"]
    defs = {}
    schema = obj(**verifier_fields({"task_instruction": task}, defs, criterion_ids))
    index = 0
    while True:
        try:
            validate({**schema, "$defs": defs}, spec)
            if retry_syntax and index == 0:
                folder.mkdir()
                save(folder / "raw-00.json", spec)
            errors, cases = [], {}
            for key, entry in spec["checks"].items():
                try:
                    cases[key] = validate_cases(entry, task, ctx.workspace)
                except ValueError as exc:
                    errors.append(dict(field="checks", rule=key, source=json.dumps(entry), error_type="ValueError",
                                       message=str(exc), lineno=None, offset=None))
            if errors:
                raise _FragmentErrors(errors)
            source = criteria_source(spec["checks"])
        except InvalidResponse as exc:
            field = exc.feedback["field"]
            rule = field[1] if len(field) > 1 and field[0] == "checks" else None
            raise CheckerError(ctx.stage, f"Invalid verifier: {exc}", rule, "contract_error") from exc
        except _FragmentErrors as exc:
            errors = exc.errors
            if not retry_syntax:
                raise CheckerError(ctx.stage, f"Invalid RewardKit criterion: {exc}",
                                   errors[0]["rule"], "checker_error") from exc
            path = folder / f"errors-{index:02d}.json"
            save(path, errors)
            ctx.event(
                "verifier_syntax_error", index=index, path=str(path.relative_to(ctx.root)),
                errors=[{k: v for k, v in e.items() if k != "source"} for e in errors],
            )
            if index >= ctx.verifier_syntax_retries:
                raise Problem("verifier", f"Invalid RewardKit criterion after {index} retries: {exc}") from exc
        else:
            return spec, source, index, cases
        index += 1
        spec = _repair(ctx, spec, errors, folder, index)


REWARDKIT = """COPY --from=ghcr.io/astral-sh/uv@sha256:95f2aa1fe59274951cfe9b0cbc7972e879ff1004bc8945d130a32eb0dbd85945 /uv /opt/ttg-uv
RUN export UV_PYTHON_INSTALL_DIR=/opt/rewardkit/python UV_NO_CACHE=1 UV_HTTP_TIMEOUT=240 && /opt/ttg-uv venv --managed-python --python 3.12 /opt/rewardkit/venv && /opt/ttg-uv pip install --python /opt/rewardkit/venv/bin/python 'harbor-rewardkit==0.2.4'{extras} && rm /opt/ttg-uv
ENV LITELLM_LOCAL_MODEL_COST_MAP=True
"""


def compile_suite(ctx, spec: dict, label: str, *, retry_syntax=False, criterion_ids=None) -> Suite:
    """One check per public ID. The task defines numeric thresholds, never the model."""
    task = ctx.plan["task_instruction"]
    limits = {
        key: [str(v) if v is not None else None for v in numeric_limits(rule)]
        for key, rule in ctx.criteria.items()
        if number(rule.get("reference")) and (criterion_ids is None or key in criterion_ids)
    }
    spec, source, index, cases = _checked_source(ctx, spec, retry_syntax, criterion_ids)
    folder = ctx.folder / label
    write_files(
        folder / "criteria",
        {
            "checks.py": source,
            "reward.toml": '[scoring.checks]\naggregation = "all-pass"\n',
        },
    )
    save(folder / "cases.json", cases)
    for key, entry in spec["checks"].items():
        if entry["fixtures"]:
            write_files(folder / "fixtures" / key, entry["fixtures"])
    save(folder / "limits.json", limits)
    deliverables = {p: {k: item[k] for k in ("type", "output_schema") if k in item}
                    for p, item in task["deliverables"].items()}
    runtime_schemas = {p: None for role in ("initial_state", "deliverables") for p in task[role]}
    runtime_schemas.update({p: item.get("output_schema") for p, item in task["runtime_outputs"].items()})
    save(folder / "outputs.json", dict(deliverables=deliverables, runtime_schemas=runtime_schemas))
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
        if any(item["check"].get("function") == name for item in spec["checks"].values())
    ]
    if any("output_schema" in entry for group in ("deliverables", "runtime_outputs") for entry in task[group].values()):
        packages.append("'jsonschema>=4.18'")
    install = REWARDKIT.format(extras="".join(f" {p}" for p in packages))
    recipe = dockerfile(ctx.workspace, private=True, artifacts=ctx.artifacts, verifier_setup=install)
    recipe += (
        "RUN /bin/sh -n /tests/test.sh && /opt/rewardkit/venv/bin/python -I "
        "-m py_compile /tests/runner.py /tests/criteria/checks.py && "
        "/opt/rewardkit/venv/bin/python -I /tests/runner.py --syntax\n"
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
        if key not in suite.files["checks"] or not number(rule.get("reference")):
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
            if result.code != expected:
                message = f"{key} comparison at {value}: expected exit {expected}, got {result.code}. {result.output}"
                raise CheckerError(target, message, key, "checker_error")


class CheckerError(Problem):
    """A verifier failed to return a usable score. Preserve its structured attribution."""

    def __init__(self, target, message, rule, kind, partial=None, diagnostic=None):
        super().__init__(target, message)
        self.rule = rule
        self.kind = kind
        self.partial = partial or {}
        self.diagnostic = diagnostic or {}


def grade(ctx, suite, artifact_dir, name, target="verifier", *, observations=None, worker_evidence=None):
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
    diagnostic = {}
    kind = "checker_error"
    results = {}
    try:
        if result.code:
            if isinstance(result.report, dict):
                failed = result.report.get("failed_rule")
                diagnostic = {k: result.report[k] for k in ("error_type", "lineno", "case_id") if k in result.report}
                if result.report.get("infrastructure") is True:
                    ctx.event("infrastructure_error", target=target, name=name, reason=result.output)
                    raise InfrastructureError(f"Worker setup failed on {name}: {result.output}")
            raise ValueError(result.output or f"Verifier exited with code {result.code}")
        reward = result.report["reward"]
        if "precheck" in result.report:
            failure = result.report["precheck"]
            if (not isinstance(failure, dict) or not failure.get("path") or not failure.get("kind")
                    or reward["score"] != 0 or reward["criteria"] != []):
                raise ValueError("Inconsistent submission precheck result")
            ctx.event("grade", name=name, checks={}, rewardkit=reward, precheck=failure)
            return {}
        faults = {}
        for row in reward["criteria"]:
            key = row["name"]
            if key in results or key in faults or key not in suite.files["checks"]:
                results.pop(key, None)
                faults[key] = ("contract_error", f"Unexpected or duplicate criterion result: {key}")
            elif row.get("error"):
                faults[key] = ("checker_error", f"Criterion error: {key}: {row['error']}")
            elif type(row.get("raw")) is not bool or row.get("value") != row["raw"]:
                faults[key] = ("checker_error", f"Invalid criterion result: {key}")
            else:
                results[key] = row["raw"]
        # A malformed item does not erase valid siblings in the same report.
        if observations is not None:
            for row in reward["criteria"]:
                key = row["name"]
                if results.get(key) is False:
                    observations[key] = dict(reason=row.get("reasoning") or row.get("description")
                                             or f"Check {key} rejected the submitted artifact",
                                             exit_code=result.code, output=result.output)
        if worker_evidence is not None:
            worker_evidence.update({k: v for k, v in result.report.get("observations", {}).items() if k in results})
        if faults:
            failed = next(iter(faults))
            kind, message = faults[failed]
            raise ValueError(message)
        missing = suite.files["checks"].keys() - results.keys()
        if missing:
            failed, kind = next(iter(missing)) if len(missing) == 1 else None, "contract_error"
            raise ValueError("Missing RewardKit criteria")
        if not results or reward["score"] != all(results.values()):
            raise ValueError("Incomplete or inconsistent RewardKit results")
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        rule = failed if isinstance(failed, str) and failed in suite.files["checks"] else None
        ctx.event(
            "checker_error",
            target=target,
            name=name,
            rule=rule, error_type=kind, diagnostic=diagnostic,
            exit_code=result.code,
            output=str(exc),
        )
        raise CheckerError(target, f"Grading failed on {name}: {exc}", rule, kind, results, diagnostic) from exc
    ctx.event("grade", name=name, checks=results, rewardkit=reward)
    return results


class InitialVerifier:
    def run(self, ctx) -> None:
        """Build ctx.initial from public success criteria and workspace, then test numeric boundaries."""
        directed = ctx.feedback if ctx.feedback.get("target") == "verifier" else {}
        ids = directed.get("criterion_ids")
        previous = ctx.initial.files if ctx.initial else None
        scope = {}
        if ids:
            # Only expose this agent's own earlier work, never downstream patches or submissions.
            previous = dict(checks={k: previous["checks"][k] for k in ids})
            scope["criterion_ids"] = ids
        else:
            ctx.initial = ctx.grader = None
        spec = ctx.ask(
            "verifier", WRITE, task_instruction=ctx.plan["task_instruction"],
            workspace={k: ctx.workspace[k] for k in ("files", "directories", "base_image", "install")},
            previous=previous, feedback=directed.get("feedback"), **scope,
        )
        if ids:
            if spec["checks"].keys() != set(ids):
                raise Problem("verifier", "Only the requested criteria may be repaired")
            spec = dict(checks={**ctx.grader.files["checks"], **spec["checks"]})
        suite = compile_suite(ctx, spec, "initial", retry_syntax=True)
        check_boundaries(ctx, suite, "verifier")
        if not ids:
            ctx.initial = suite
        ctx.grader = suite
        ctx.event("initial_verifier", rules=list(suite.files["checks"]),
                  path=str(suite.folder.relative_to(ctx.root)))
