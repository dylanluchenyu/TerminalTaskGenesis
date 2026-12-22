"""Route to the earliest evidenced cause. Model review cannot waive a failed check."""

from ..core import FAIL, PASS, STAGES, Problem, nonempty, verdict
from .prompts import REVIEW
from .solutions import CASE_ROLES


def decide(report, issues, rules):
    if report and report["pending"]:
        issues = issues + [Problem("verifier", f"Collect missing evidence for {report['pending']}")]
    if report and report["discrepancies"]:
        issues = issues + [Problem("refinement", f"Repair confirmed rule errors: {report['rule_errors']}")]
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
                verdict(r["expected"]) == PASS
                if r["role"] == "boundary_pass"
                else r["expected"][r["rule"]] == FAIL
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
            and verdicts.get("nop-replay") is False
            and all(
                row["match"]
                and (row["role"] in ("nop", "replay") or row["vote"] == verdict(row["expected"]))
                and set(row["expected"]) == set(rules) == set(row["actual"])
                and all(
                    s in (PASS, FAIL) and (s == PASS) == row["actual"][k] for k, s in row["expected"].items()
                )
                for row in report["cases"]
            )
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
        cited = []
        ctx.event("start")
        try:
            review = ctx.ask(
                "judge",
                REVIEW,
                topic=ctx.topic,
                instruction=ctx.instruction,
                idea=ctx.idea,
                plan=ctx.plan,
                workspace=ctx.workspace,
                trajectory=list(ctx.history),
                report=report,
                verifier=ctx.grader.files if ctx.grader else None,
                audit=ctx.audit.files if ctx.audit else None,
                submissions=[c.evidence() for c in ctx.candidates + ctx.regressions + ctx.holdout],
            )
            if not isinstance(review["issues"], list):
                raise ValueError("Judge must supply a list of issues")
            for item in review["issues"]:
                target = item["target"]
                if target not in STAGES[:-1] or STAGES.index(target) > STAGES.index(last):
                    raise ValueError("Judge selected an unavailable stage")
                if not (
                    nonempty(item["reason"])
                    and nonempty(item["counterevidence"])
                    and nonempty(item["next_experiment"])
                    and isinstance(item["rules"], list)
                    and set(item["rules"]) <= ctx.plan.get("refined_rubric", {}).keys()
                    and isinstance(item["events"], list)
                    and item["events"]
                    and all(type(seq) is int and 1 <= seq <= current[-1]["seq"] for seq in item["events"])
                ):
                    raise ValueError(
                        "Judge issue needs known rules, trajectory citations and a next experiment"
                    )
                issues.append(Problem(target, item["reason"] + ". Next: " + item["next_experiment"]))
            cited = review["issues"]
            ctx.event("review", issues=cited)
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
            in (
                "failure",
                "compare",
                "revision",
                "rescore",
                "validation",
                "unstable",
                "evidence_error",
                "equivalent",
                "vote",
                "checker_error",
                "infrastructure_error",
                "review",
                "review_error",
                "rollback",
            )
        ]
        rules = set(report["rule_errors"] if report else ())
        for event in current:
            if event.get("rule") and event["action"] in ("evidence_error", "checker_error", "equivalent"):
                rules.add(event["rule"])
            if event["action"] == "vote":
                rules.update(event["disputed"])
            if event["action"] == "evidence_error":
                rules.update(event.get("pending", {}))
        for item in cited:
            if item["target"] == result.get("target"):
                result["evidence_seq"] = sorted(set(result["evidence_seq"] + item["events"]))
                rules.update(item["rules"])
        if rules:
            result["rules"] = sorted(rules)
        return result
