"""Run a judge's own probes in disposable copies of the public environment."""

import shlex
import subprocess
import tempfile
from pathlib import Path
from decimal import Decimal, InvalidOperation

from .. import runtime
from ..core import FAIL, PASS, UNKNOWN, shell_script
from .planning import accepts_number


def compare_value(value, reference, rule):
    if isinstance(reference, str):
        return PASS if value == reference else FAIL
    try:
        observed = Decimal(value)
    except InvalidOperation:
        return UNKNOWN
    if not observed.is_finite():
        return UNKNOWN
    return PASS if accepts_number(rule, observed) else FAIL


def consistent_readings(rule, first, second):
    if first == second:
        return True
    # A repeated measurement can vary while both readings satisfy the same public bound.
    if second is None or rule.get("operator") not in ("le", "ge"):
        return False
    status = compare_value(first, rule["reference"], rule)
    return status != UNKNOWN and status == compare_value(second, rule["reference"], rule)


VERDICTS = {"PASS", "FAIL", "TRUE", "FALSE", "UNKNOWN"}


def probe_setup(artifacts, declared):
    outputs = "|".join(map(shlex.quote, declared))
    return runtime.stage_submission(artifacts) + f"""
ttg_workspace=$PWD
clear_outputs() {{
    for path do
        case "$path" in
            {outputs}) rm -rf -- "$ttg_workspace/$path" || {{ echo TTG_SETUP_ERROR >&2; exit 2; }} ;;
            *) echo TTG_SETUP_ERROR >&2; exit 2 ;;
        esac
    done
}}
"""


def probe_fields(rule: dict) -> tuple:
    """Public constants need a measurement alone. Derived targets also need a reference."""
    return ("script",) if "reference" in rule else ("script", "reference")


def experiment(ctx, image, artifacts: Path, label: str, index: int, key: str, request: dict) -> dict:
    """Run a probe for one public ID. Derived targets additionally need a pristine reference.

    Return this judge's observations or a recorded measurement error. Invalid command
    fields are protocol errors and must be rejected before invoking the runtime.
    """
    rule = ctx.requirements[key]
    fields = probe_fields(rule)
    if not isinstance(request, dict) or set(request) != set(fields) or not all(
        shell_script(request[k]) for k in fields
    ):
        raise ValueError(f"{key} requires exactly these nonempty shell commands: {', '.join(fields)}")
    path = rule["artifact"]
    script = request["script"]
    reference = request.get("reference")
    record = dict(id=index, rule=key, artifact=path, script=script, present=(artifacts / path).exists())
    if reference is not None:
        record["reference_script"] = reference
    label = f"{label}/{index}/{key}"

    def run(action, command, folder):
        # Docker can merge a command's stderr before the marker even when the shell exits zero.
        setup = "" if action.startswith("reference") else probe_setup(
            ctx.artifacts, ctx.plan["task_specification"]["artifacts"]
        )
        command = setup + "printf 'TTG_VALUE\\n'\n" + command
        result = runtime.execute(ctx, image, command, f"{label}/{action}", experiment=folder)
        output = result.output.removeprefix("TTG_VALUE\n")
        if not isinstance(rule.get("reference"), str):
            output = output.rstrip("\n")
        record[action] = dict(exit_code=result.code, output=output)
        if record["present"] and (
            "TTG_VALUE\n" not in result.output
            or (result.code and "TTG_SETUP_ERROR" in output)
        ):
            raise RuntimeError("Workspace preparation failed or measurement was truncated")
        if result.code or not output.strip():
            return None
        if not result.output.startswith("TTG_VALUE\n"):
            raise RuntimeError("Diagnostic output preceded the measurement marker")
        target = rule.get("reference")
        literal = isinstance(target, str) and target.strip().upper() in VERDICTS
        if output.strip().upper() in VERDICTS and not literal:
            return None
        return output

    command = 'set -- "$SUBMISSION"/' + shlex.quote(path) + "\n" + script
    try:
        observed = run("probe", command, artifacts)
        if not record["present"]:
            # A required deliverable is absent from the captured inventory.
            return record
        if observed is None:
            record["error"] = "missing observation or failed command"
        elif not consistent_readings(rule, observed, run("repeat", command, artifacts)):
            record["error"] = "conflicting observations"
        else:
            empty = ctx.folder / "empty"
            empty.mkdir(exist_ok=True)
            if run("control", command, empty) is not None:
                record["error"] = "measurement also produced a value without any submission"
            elif isinstance(rule.get("reference"), str) and (artifacts / path).is_file():
                # A presence guard alone defeats the empty control. Change the file's contents too.
                with tempfile.TemporaryDirectory(dir=ctx.folder) as directory:
                    control = Path(directory) / path
                    control.parent.mkdir(parents=True, exist_ok=True)
                    control.write_text("probe-" + Path(directory).name)
                    if run("content_control", command, Path(directory)) == observed:
                        record["error"] = "unchanged measurement on an unrelated file"
            elif "reference" not in rule:
                value = run("reference", reference, empty)
                if value is None or value != run("reference_repeat", reference, empty):
                    record["error"] = "missing or inconsistent pristine result"
                elif observed != value:
                    record["first_difference"] = next(
                        (i for i, (a, b) in enumerate(zip(observed, value)) if a != b),
                        min(len(observed), len(value)),
                    )
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        record["error"] = str(exc)
    return record


def supported_status(rule, record):
    if "error" in record:
        return UNKNOWN
    if not record["present"]:
        return FAIL
    reference = rule["reference"] if "reference" in rule else record["reference"]["output"]
    return compare_value(record["probe"]["output"], reference, rule)
