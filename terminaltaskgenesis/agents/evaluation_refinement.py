"""Use independently labeled submissions to refine grading, without changing the task."""

from ..core import require, save
from ..task import freeze
from .initial_verifier import CONTRACT, compile_suite, grade

REVISE = (
    """Repair the executable verifier, not the task or solutions. Diagnose the discrepancies
using task-level and per-rule false positives (wrong accepted) and false negatives (valid rejected),
the recorded attempts, their independent labels and grading results. Preserve every
published rule, accept valid alternatives and reject targeted failures. Generalize, never special-case
known submissions or compare against a single reference artifact. """
    + CONTRACT
)


def compare(ctx, suite, cases, target):
    rows = []
    for c in cases:
        actual = grade(ctx, suite, c.artifacts, c.name, target)
        rows.append(
            dict(
                name=c.name,
                role=c.role,
                split=c.split,
                rule=c.rule,
                parent=c.parent,
                expected=c.expected,
                actual=actual,
                match=c.expected == actual,
            )
        )
    return rows


def summarize(rows):
    positives, negatives, per_rule = [], [], {}
    valid = 0
    for row in rows:
        expected, actual = row["expected"], row["actual"]
        good, passed = all(expected.values()), all(actual.values())
        valid += good
        if passed and not good:
            positives.append(row["name"])
        if good and not passed:
            negatives.append(row["name"])
        for rule, outcome in expected.items():
            if outcome != actual[rule]:
                errors = per_rule.setdefault(rule, {"false_positives": [], "false_negatives": []})
                errors["false_negatives" if outcome else "false_positives"].append(row["name"])
    return dict(
        valid=valid,
        invalid=len(rows) - valid,
        false_positives=positives,
        false_negatives=negatives,
        rule_errors=per_rule,
        discrepancies=[r["name"] for r in rows if not r["match"]],
    )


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
        if diagnosis["discrepancies"] or ctx.repair_reason:
            spec = ctx.ask(
                "refinement",
                REVISE,
                plan=ctx.plan,
                workspace=ctx.workspace,
                original=ctx.initial.files,
                submissions=[c.evidence() for c in cases],
                grades=before,
                diagnosis=diagnosis,
                feedback=ctx.repair_reason,
                attempts=[
                    e
                    for e in ctx.history
                    if e["stage"] == "solutions" and e["action"] in ("trial_error", "submission", "result")
                ],
            )
            ctx.grader = compile_suite(ctx, spec, "revision")
            after = compare(ctx, ctx.grader, cases, "refinement")
            remaining = diagnose(ctx, after, "after.json", "rescore")["discrepancies"]
            require(not remaining, "refinement", f"Revision still disagrees on {remaining}")
        freeze(ctx)
