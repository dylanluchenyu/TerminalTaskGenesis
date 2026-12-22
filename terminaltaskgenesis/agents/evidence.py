"""Measure submissions in the audit image. The runner owns comparisons and labels."""

import shlex
import subprocess
from decimal import Decimal, InvalidOperation

from .. import runtime
from ..core import FAIL, PASS, UNKNOWN, Problem, save


def evidence_error(ctx, message, **details):
    ctx.event(
        "evidence_error", reason=message, collector=str(ctx.audit.folder.relative_to(ctx.root)), **details
    )
    # Labels depend on the collector. A replacement must not reuse its old labels.
    ctx.audit = None
    ctx.candidates.clear()
    ctx.regressions.clear()
    ctx.holdout.clear()
    raise Problem("verifier", message)


def measure(ctx, folder, name, rule, reference=False, control=False):
    group = "references" if reference else "checks"
    arg = "" if reference else shlex.quote(ctx.rubric[rule]["artifact"])
    # Keep diagnostics outside the value. A truncated record cannot establish a measurement.
    command = (
        "export TESTS_DIR=${TESTS_DIR:-/tests}\n"
        f'value=$(sh "$TESTS_DIR/{group}/{rule}.sh" {arg}) || exit $?\n'
        "printf 'TTG_VALUE\\n%s\\n' \"$value\""
    )
    try:
        result = runtime.execute(ctx, ctx.audit.image, command, f"audit/{name}/{rule}", submission=folder)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        evidence_error(
            ctx, f"Measurement infrastructure failed for {rule}: {exc}", rule=rule, kind="infrastructure"
        )
    if result.code == 3 or (control and result.code):
        return None
    if result.code:
        evidence_error(
            ctx,
            f"Measurement crashed on {name}/{rule} (exit {result.code})",
            rule=rule,
            kind="crash",
            exit_code=result.code,
        )
    if not result.output.startswith("TTG_VALUE\n"):
        return None
    value = result.output.removeprefix("TTG_VALUE\n").removesuffix("\n")
    if value.strip().upper() in {"", "PASS", "FAIL", "TRUE", "FALSE", "UNKNOWN"}:
        return None
    return value


def calibrate(ctx):
    """Run pristine calculations before attempts. Constant collectors cannot pass this control."""
    empty = ctx.folder / "empty"
    empty.mkdir()
    for key, rule in ctx.rubric.items():
        if measure(ctx, empty, "empty", key, control=True) is not None:
            evidence_error(
                ctx, f"{key} produced a value without its required artifact", rule=key, kind="unsupported"
            )
        if "reference" in rule:
            reference = rule["reference"]
        else:
            reference = measure(ctx, empty, "pristine", key, reference=True)
            if reference is None or reference != measure(ctx, empty, "pristine-repeat", key, reference=True):
                evidence_error(
                    ctx, f"Missing or inconsistent pristine calculation for {key}", rule=key, kind="reference"
                )
        ctx.audit.references[key] = reference
    save(ctx.folder / "references.json", ctx.audit.references)
    ctx.event("calibration", references=ctx.audit.references)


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


def collect(ctx, folder, name):
    observations = {}
    for key, rule in ctx.rubric.items():
        artifact = rule["artifact"]
        ref = ctx.audit.references[key]
        source = (ctx.audit.folder / "checks" / (key + ".sh")).relative_to(ctx.root)
        record = dict(
            rule=key,
            artifact=artifact,
            source=str(source),
            reference_source=(
                "refined_rubric"
                if "reference" in rule
                else str(source.parent.parent / "references" / source.name)
            ),
            observable=rule["observable"],
            expected_property=rule["criterion"],
            operator=rule["operator"],
            reference=ref,
            tolerance=rule.get("tolerance", 0),
        )
        if not (folder / artifact).exists():
            record.update(source="artifact inventory", observed=None, status=FAIL, reason="missing artifact")
        else:
            value = measure(ctx, folder, name, key)
            repeat = measure(ctx, folder, name + "-repeat", key)
            if value is None or repeat is None:
                status, reason = UNKNOWN, "missing observation"
            elif value != repeat:
                status, reason = UNKNOWN, "conflicting observations"
            else:
                status = compare_value(value, ref, rule)
                reason = "invalid numeric measurement" if status == UNKNOWN else "measured comparison"
            record.update(observed=value, repeat=repeat, status=status, reason=reason)
        observations[key] = record
    return observations


def require_resolved(ctx, case):
    pending = {k: v["reason"] for k, v in case.observations.items() if v["status"] == UNKNOWN}
    if pending:
        evidence_error(
            ctx,
            f"Recollect {case.name} with reproducible measurements: {pending}",
            kind="unknown",
            pending=pending,
        )
