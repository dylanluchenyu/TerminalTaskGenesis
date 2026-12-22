"""Run a judge's own probes in disposable copies of the public environment."""

import shlex
import subprocess
from decimal import Decimal, InvalidOperation

from .. import runtime
from ..core import FAIL, PASS, UNKNOWN, nonempty


def compare_value(value, reference, rule):
    if isinstance(reference, str):
        return PASS if value == reference else FAIL
    try:
        observed = Decimal(value)
    except InvalidOperation:
        return UNKNOWN
    if not observed.is_finite():
        return UNKNOWN
    expected = Decimal(str(reference))
    tolerance = Decimal(str(rule.get("tolerance", 0)))
    op = rule["operator"]
    if op == "le":
        ok = observed <= expected + tolerance
    elif op == "ge":
        ok = observed >= expected - tolerance
    else:
        ok = abs(observed - expected) <= tolerance
    return PASS if ok else FAIL


def experiment(ctx, image, candidate, judge, index, key, request):
    """Return only this judge's observations. No verifier, private rubric or peer results."""
    rule = ctx.requirements[key]
    path = rule["artifact"]
    script = request["script"]
    reference = request.get("reference")
    if not nonempty(script) or (reference is not None and not nonempty(reference)):
        raise ValueError("Expected a shell command for the experiment and any reference")
    if "reference" in rule and reference is not None:
        raise ValueError("A public target cannot be replaced by a reference command")
    record = dict(
        id=index, rule=key, artifact=path, script=script, present=(candidate.artifacts / path).exists()
    )
    label = f"judge/{candidate.name}/{judge}/{index}/{key}"

    def run(action, command, folder):
        # A missing prefix means the runtime truncated the output.
        command = "printf 'TTG_VALUE\\n'\n" + command
        result = runtime.execute(ctx, image, command, f"{label}/{action}", experiment=folder)
        output = result.output.removeprefix("TTG_VALUE\n").rstrip("\n")
        record[action] = dict(exit_code=result.code, output=output)
        if result.code or not result.output.startswith("TTG_VALUE\n"):
            return None
        if output.strip().upper() in {"", "PASS", "FAIL", "TRUE", "FALSE", "UNKNOWN"}:
            return None
        return output

    command = 'set -- "$SUBMISSION"/' + shlex.quote(path) + "\n" + script
    try:
        observed = run("probe", command, candidate.artifacts)
        if not record["present"]:
            # A required deliverable is absent from the captured inventory.
            return record
        if observed is None:
            record["error"] = "missing observation or failed command"
        elif observed != run("repeat", command, candidate.artifacts):
            record["error"] = "conflicting observations"
        else:
            empty = ctx.folder / "empty"
            empty.mkdir(exist_ok=True)
            if run("control", command, empty) is not None:
                record["error"] = "measurement also produced a value without any submission"
            elif "reference" not in rule:
                if reference is None:
                    record["error"] = "a calculation from pristine inputs is required"
                else:
                    record["reference_script"] = reference
                    value = run("reference", reference, empty)
                    if value is None or value != run("reference_repeat", reference, empty):
                        record["error"] = "missing or inconsistent pristine result"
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
