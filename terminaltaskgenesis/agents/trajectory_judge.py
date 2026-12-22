"""Route to the earliest evidenced cause. Model review cannot waive a failed check."""

from ..core import STAGES, Problem
from .solutions import CASE_ROLES


REVIEW = """Review the task, trajectory across retries and validation report. Trace unresolved
problems to their earliest cause. Cite event numbers and explain the correction. Ignore old
issues already fixed. Mere failed attempts do not imply infeasibility. Check the specification,
materials and rubric lineage, starting state, independence of the solutions, grader and acceptance evidence.
Check whether solution approaches are genuinely diverse, mutations are meaningful, and boundary
pairs really test the stated condition. Flag contradictions between the audit and the public rules.
Return {"issues":[]} or {"issues":[{"target":"stage","reason":"evidence and correction"}]}.
Targets: research only for unusable evidence, planning for contradictions or omitted requirements,
environment for a broken build, verifier for original grading errors, solutions for missing
independent working attempts, refinement for a bad revision, validation for an inconclusive replay."""


def decide(report, issues, rules):
    if report and report["discrepancies"]:
        issues = issues + [
            Problem(
                "refinement" if report["revised"] else "verifier",
                f"Rule discrepancies: {report['discrepancies']}",
            )
        ]
    if issues:
        first = min(issues, key=lambda issue: STAGES.index(issue.target))
        return dict(decision="retry", target=first.target, reason=str(first))
    if report:
        verdicts = {r["name"]: all(r["actual"].values()) for r in report["cases"]}
        covered = {
            (r["split"], r["rule"], r["role"])
            for r in report["cases"]
            if r["role"] in CASE_ROLES
            and r["match"]
            and r["parent"]
            and (
                all(r["expected"].values()) if r["role"] == "boundary_pass" else not r["expected"][r["rule"]]
            )
        }
        if (
            report["clean_build"]
            and report["reproducible"]
            and report["grading_passes"] >= 2
            and report["solutions"] >= 2
            and verdicts.get("reference")
            and verdicts.get("alternative-1")
            and verdicts.get("nop") is False
            and not report["false_positives"]
            and not report["false_negatives"]
            and all(
                (split, rule, role) in covered
                for split in ("dev", "held")
                for rule in rules
                for role in CASE_ROLES
            )
        ):
            return dict(decision="accepted")
    return dict(decision="retry", target="validation", reason="Incomplete acceptance evidence")


class TrajectoryJudge:
    def run(self, ctx, report):
        current = [e for e in ctx.history if e["attempt"] == ctx.attempt]
        issues = [Problem(e["target"], e["reason"]) for e in current if e["action"] == "failure"]
        last = current[-1]["stage"] if issues else "validation"
        ctx.event("start")
        try:
            review = ctx.ask(
                "judge",
                REVIEW,
                topic=ctx.topic,
                idea=ctx.idea,
                plan=ctx.plan,
                workspace=ctx.workspace,
                trajectory=list(ctx.history),
                report=report,
                verifier=ctx.grader.files if ctx.grader else None,
                audit=ctx.audit.files if ctx.audit else None,
                submissions=[c.evidence() for c in ctx.candidates + ctx.regressions + ctx.holdout],
            )
            for item in review["issues"]:
                target = item["target"]
                if target not in STAGES[:-1] or STAGES.index(target) > STAGES.index(last):
                    raise ValueError("Judge selected an unavailable stage")
                issues.append(Problem(target, item["reason"]))
            ctx.event("review", issues=review["issues"])
        except (RuntimeError, ValueError, OSError, KeyError, IndexError, TypeError) as exc:
            ctx.event("review_error", reason=str(exc))
            if not issues:
                issues.append(Problem("validation", f"Inconclusive review: {exc}"))
        result = decide(report, issues, ctx.rules if report else [])
        if result.get("target") == "refinement" and ctx.grader is not ctx.initial:
            ctx.grader = ctx.initial
            ctx.event("rollback", restored="initial", regressions=len(ctx.regressions))
        result["evidence_seq"] = [
            e["seq"]
            for e in ctx.history
            if e["attempt"] == ctx.attempt
            and e["action"]
            in ("failure", "compare", "rescore", "validation", "review", "review_error", "rollback")
        ]
        return result
