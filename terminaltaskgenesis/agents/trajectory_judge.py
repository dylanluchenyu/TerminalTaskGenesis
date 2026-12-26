"""Route to the earliest evidenced cause. Model review cannot waive a failed check."""

import re
from typing import Optional

from ..core import FAIL, PASS, STAGES, Problem, Run, nonempty, verdict
from .prompts import REVIEW


def decide(report: Optional[dict], issues: list[Problem], rules: list[str]) -> dict:
    """Return acceptance only for a complete validation report, otherwise route a retry."""
    if report and report["pending"]:
        issues = issues + [Problem("solutions", f"Collect missing evidence for {report['pending']}")]
    if report and report["discrepancies"]:
        issues = issues + [Problem("refinement", f"Repair confirmed rule errors: {report['rule_errors']}")]
    if issues:
        first = min(issues, key=lambda issue: STAGES.index(issue.target))
        return dict(decision="retry", target=first.target, reason=str(first))
    if report:
        verdicts = {r["name"]: all(r["actual"].values()) for r in report["cases"]}
        covered = {
            (r["split"], r["rule"])
            for r in report["cases"]
            if r["role"] == "mutation" and r["match"] and r["parent"] and r["expected"][r["rule"]] == FAIL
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
                and row["vote"] == verdict(row["expected"])
                and set(row["expected"]) == set(rules) == set(row["actual"])
                and all(
                    s in (PASS, FAIL) and (s == PASS) == row["actual"][k] for k, s in row["expected"].items()
                )
                for row in report["cases"]
            )
            and not report["false_positives"]
            and not report["false_negatives"]
            and all((split, rule) in covered for split in ("dev", "held") for rule in rules)
        ):
            return dict(decision="accepted")
    return dict(decision="retry", target="validation", reason="Incomplete acceptance evidence")


class TrajectoryJudge:
    def run(self, ctx: Run, report: Optional[dict]) -> dict:
        """Review the trajectory and optional validation report, then return a decision with evidence."""
        current = [e for e in ctx.history if e["attempt"] == ctx.attempt]
        issues = [Problem(e["target"], e["reason"]) for e in current if e["action"] == "failure"]
        last = current[-1]["stage"] if issues else "validation"
        # A rejected proposal is evidence for review, never an approved downstream plan.
        proposed = ctx.proposed_plan if last == "planning" else {}
        spec = proposed.get("task_specification", {})
        spec = spec if isinstance(spec, dict) else {}
        cited = []
        ctx.event("start")
        try:
            review = ctx.ask(
                "judge",
                REVIEW,
                topic=ctx.topic,
                instruction=spec.get("instruction", "") if proposed else ctx.instruction,
                idea=ctx.idea,
                plan=proposed or ctx.plan,
                rubric=proposed.get("refined_rubric") if proposed else (ctx.rubric if ctx.plan else None),
                workspace=ctx.workspace,
                trajectory=list(ctx.history),
                report=report,
                verifier=ctx.grader.files if ctx.grader else None,
                submissions=[c.evidence() for c in ctx.candidates + ctx.regressions + ctx.holdout],
            )
            if not isinstance(review["issues"], list):
                raise ValueError("Judge must supply a list of issues")
            terms = (spec.get("requirements"), proposed.get("refined_rubric")) if proposed else (
                (ctx.requirements, ctx.draft) if ctx.plan else ()
            )
            known = {key for group in terms if isinstance(group, dict) for key in group}
            reviewed = []
            for item in review["issues"]:
                if not isinstance(item, dict):
                    raise ValueError("Each judge issue must be an object")
                target = item["target"]
                if target not in STAGES[:-1] or STAGES.index(target) > STAGES.index(last):
                    raise ValueError("Judge selected an unavailable stage")
                if not (
                    nonempty(item["reason"])
                    and nonempty(item["counterevidence"])
                    and nonempty(item["next_experiment"])
                    and isinstance(item["rules"], list)
                    and all(nonempty(rule) and rule in known for rule in item["rules"])
                    and isinstance(item["events"], list)
                    and item["events"]
                    and all(type(seq) is int and 1 <= seq <= current[-1]["seq"] for seq in item["events"])
                ):
                    raise ValueError(
                        "Judge issue needs known rules, trajectory citations and a next experiment"
                    )
                reviewed.append(Problem(target, item["reason"] + ". Next: " + item["next_experiment"]))
            ctx.event("review", issues=review["issues"])
            cited = review["issues"]
            issues.extend(reviewed)
        except (RuntimeError, ValueError, OSError, KeyError, IndexError, TypeError) as exc:
            ctx.event("review_error", reason=str(exc))
            if not issues:
                issues.append(Problem("validation", f"Inconclusive review: {exc}"))
        result = decide(report, issues, ctx.rules if report else [])
        if result.get("target") == "environment" and any(
            e["action"] == "failure" and e["target"] == "environment" for e in current
        ):
            # The mandatory failure wins ties. Keep one grounded suggestion from the validated review.
            plan = ctx.plan["environment_plan"]
            for item in cited:
                if item["target"] != "environment":
                    continue
                hint = item["next_experiment"].strip()
                names = {
                    word.rstrip(".").removeprefix("/app/").removeprefix("./")
                    for word in re.findall(r"[\w./+-]+", hint)
                }
                paths = {s for s in names if "/" in s or "." in s} - {"/app", "/bin/sh"}
                if paths - plan["files"].keys() or re.search(
                    r"\b(skip|omit|delete|remove|bypass|ignore|disable|do not)\b", hint, re.I
                ):
                    continue
                if names & plan["files"].keys() or "smoke" in names or any(
                    re.search(rf"(?<![\w-]){re.escape(dep)}(?![\w-])", hint) for dep in plan["dependencies"]
                ):
                    if hint not in result["reason"]:
                        result["reason"] += " Next (within the existing plan): " + hint
                    break
        if result.get("target") == "refinement" and ctx.grader is not ctx.initial:
            ctx.grader = ctx.initial
            ctx.final_rubric = {}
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
                "need_evidence",
                "boundary_check",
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
            if event.get("rule") and event["action"] in ("checker_error", "equivalent", "need_evidence"):
                rules.add(event["rule"])
            if event["action"] == "boundary_check" and event["exit_code"] != event["expected_exit"]:
                rules.add(event["rule"])
            if event["action"] == "vote":
                rules.update(event["disputed"])
        for item in cited:
            if item["target"] == result.get("target"):
                result["evidence_seq"] = sorted(set(result["evidence_seq"] + item["events"]))
                rules.update(item["rules"])
        if rules:
            result["rules"] = sorted(rules)
        if result.get("target") == "solutions" and (
            any(item["target"] == "solutions" for item in cited)
            or any(e.get("reason") == "No new independently confirmed solution on retry" for e in current)
        ):
            result["fresh_solution"] = True
        if result.get("target") and any(
            e["stage"] == "validation" and e.get("role") == "cases" for e in ctx.history
        ):
            # Full review text stays in the trajectory. A reviewer has now seen private holdouts.
            public = sorted(rules & set(ctx.rules))
            reason = f"Recheck {result['target']} against the public requirements after validation."
            if public:
                reason += " Affected rules: " + ", ".join(public)
            result["reason"] = reason
        return result
