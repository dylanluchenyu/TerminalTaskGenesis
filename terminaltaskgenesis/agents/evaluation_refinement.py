"""Use independently labeled submissions to refine grading, without changing the task."""

from difflib import unified_diff

from ..core import FAIL, PASS, UNKNOWN, digest, nonempty, require, save, verdict
from ..task import freeze
from .evidence import evidence_error
from .initial_verifier import compile_suite, grade
from .prompts import repair


def compare(ctx, suite, cases, target):
    rows = []
    for c in cases:
        require(
            digest(c.artifacts) == c.outputs, "solutions", f"Submission {c.name} changed after measurement"
        )
        if c.role not in ("nop", "replay"):
            require(
                c.vote.get("status") in (PASS, FAIL)
                and c.vote["status"] == verdict(c.expected)
                and c.vote["rules"] == c.expected,
                "solutions",
                f"{c.name} needs a confirmed vote before grading",
            )
        actual = grade(ctx, suite, c.artifacts, c.name, target)
        rows.append(
            dict(
                name=c.name,
                role=c.role,
                split=c.split,
                rule=c.rule,
                parent=c.parent,
                expected=c.expected,
                vote=c.vote.get("status"),
                actual=actual,
                evidence=str((c.artifacts.parent / "submission.json").relative_to(ctx.root)),
                match=all(v != UNKNOWN and (v == PASS) == actual[k] for k, v in c.expected.items()),
            )
        )
    return rows


def summarize(rows):
    positives, negatives, per_rule = [], [], {}
    counts = {PASS: 0, FAIL: 0, UNKNOWN: 0}
    pending, discrepancies = {}, []
    for row in rows:
        expected, actual = row["expected"], row["actual"]
        outcome = verdict(expected)
        counts[outcome] += 1
        passed = all(actual.values())
        if passed and outcome == FAIL:
            positives.append(row["name"])
        if outcome == PASS and not passed:
            negatives.append(row["name"])
        wrong = False
        for rule, status in expected.items():
            if status == UNKNOWN:
                pending.setdefault(row["name"], []).append(rule)
            elif (status == PASS) != actual[rule]:
                wrong = True
                errors = per_rule.setdefault(rule, {"false_positives": [], "false_negatives": []})
                errors["false_negatives" if status == PASS else "false_positives"].append(row["name"])
        if wrong:
            discrepancies.append(row["name"])
    return dict(
        valid=counts[PASS],
        invalid=counts[FAIL],
        unknown=counts[UNKNOWN],
        pending=pending,
        false_positives=positives,
        false_negatives=negatives,
        rule_errors=per_rule,
        discrepancies=discrepancies,
    )


def record_revision(ctx, spec, diagnosis):
    reasons = spec.get("reasons", {})
    require(
        isinstance(reasons, dict)
        and reasons.keys() <= ctx.rubric.keys()
        and all(nonempty(r) for r in reasons.values()),
        "refinement",
        "Invalid revision reasons",
    )
    diff = {}
    for group in ("checks", "fixtures"):
        old, new = ctx.initial.files.get(group, {}), spec.get(group, {})
        for key in sorted(old.keys() | new.keys()):
            if old.get(key) != new.get(key):
                path = f"{group}/{key}"
                diff[path] = list(
                    unified_diff(
                        old.get(key, "").splitlines(True),
                        new.get(key, "").splitlines(True),
                        fromfile="initial/" + path,
                        tofile="revision/" + path,
                    )
                )
    changed = {k for k in ctx.rules if f"checks/{k}" in diff}
    require(
        changed <= reasons.keys() and (not diff or reasons),
        "refinement",
        "Explain every changed check or fixture",
    )
    change = dict(
        diff=diff,
        reasons=reasons,
        errors=diagnosis["rule_errors"],
        feedback=ctx.repair_reason,
        initial=str(ctx.initial.folder.relative_to(ctx.root)),
    )
    save(ctx.folder / "revision.json", change)
    ctx.event("revision", **change)


def diagnose(ctx, rows, filename, action):
    report = summarize(rows)
    save(ctx.folder / filename, dict(cases=rows, **report))
    ctx.event(action, submissions=len(rows), **report)
    return report


class EvaluationRefinement:
    def run(self, ctx):
        cases = ctx.candidates + ctx.regressions
        ctx.grader = ctx.initial
        before = compare(ctx, ctx.initial, cases, "verifier")
        diagnosis = diagnose(ctx, before, "before.json", "compare")
        if diagnosis["pending"]:
            evidence_error(ctx, "Missing observations for " + str(diagnosis["pending"]), kind="unknown")
        if diagnosis["discrepancies"] or ctx.repair_reason:
            errors = list(diagnosis["rule_errors"].values())
            prompt = repair(
                any(e["false_positives"] for e in errors), any(e["false_negatives"] for e in errors)
            )
            baseline = max(e["seq"] for e in ctx.history if e["action"] == "baseline")
            history = [e for e in ctx.history if e["seq"] > baseline]

            spec = ctx.ask(
                "refinement",
                prompt,
                instruction=ctx.instruction,
                plan=ctx.plan,
                workspace=ctx.workspace,
                original=ctx.initial.files,
                submissions=[c.evidence() for c in cases],
                correct=[c.name for c in cases if c.vote.get("status") == PASS],
                incorrect=[c.name for c in cases if c.vote.get("status") == FAIL],
                grades=before,
                diagnosis=diagnosis,
                feedback=ctx.repair_reason,
                attempts=[
                    e
                    for e in history
                    if (e["stage"] == "solutions" and e["action"] in ("trial_error", "submission", "result"))
                    or (
                        e["stage"] == "refinement" and e["action"] == "result" and e["attempt"] == ctx.attempt
                    )
                ],
                previous_refinements=[
                    e for e in history if e["action"] in ("revision", "rescore", "rollback")
                ],
            )
            if "need_evidence" in spec:
                key = spec["need_evidence"]
                require(key in ctx.rules, "refinement", "Unknown evidence request")
                evidence_error(ctx, f"Review the independent observation for {key}", rule=key, kind="unknown")
            ctx.grader = compile_suite(ctx, spec, "revision")
            record_revision(ctx, spec, diagnosis)
            after = compare(ctx, ctx.grader, cases, "refinement")
            remaining = diagnose(ctx, after, "after.json", "rescore")["discrepancies"]
            require(not remaining, "refinement", f"Revision still disagrees on {remaining}")
        freeze(ctx)
