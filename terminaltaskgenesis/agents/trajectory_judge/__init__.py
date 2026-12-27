"""Review the active handoff and its recorded history without executing any task code."""

from ...harness.core import FAIL, PASS, STAGES, UNKNOWN, Run, save, verdict
from .prompts import REVIEW


def accepted(ctx, evaluation):
    """Require a full score matrix for the active labels, including any corrected labels."""
    if not evaluation or evaluation["status"] != "matched" or evaluation["errors"]:
        return False
    rows = evaluation["cases"]
    if not ctx.valid_solutions or not any(c.status == FAIL for c in ctx.candidates):
        return False
    mapping = next((e["mapping"] for e in reversed(ctx.history[ctx.task_start:])
                    if e["action"] == "solution_map"), {})
    labels = {c.name: c.expected for c in ctx.candidates}
    return (len(rows) == len(labels) and all(
        row["match"] and row["label"] == row["actual_label"] == verdict(row["expected"])
        and row["expected"].keys() == ctx.criteria.keys() == row["actual"].keys()
        and all(s == UNKNOWN or (s in (PASS, FAIL) and (s == PASS) == row["actual"][key])
                for key, s in row["expected"].items())
        for row in rows
    ) and {mapping.get(r["solution_id"]): r["expected"] for r in rows} == labels)


def records(events):
    """Index every event by seq. Retain observations once and link to the full run log."""
    trajectory, versions, outputs, inputs = [], {}, {}, {}
    for event in events:
        action = event["action"]
        if action in ("request", "response", "command", "result", "step", "replay", "finding"):
            # Scripts, judgments and probe outputs live with their owning evidence.
            row = {k: event[k] for k in ("seq", "stage", "attempt", "action", "exit_code", "solution_id")
                   if k in event}
            if action == "request":
                row["role"] = event["role"]
                first = inputs.setdefault(tuple(event["inputs"]), event["seq"])
                row["inputs"] = event["inputs"] if first == event["seq"] else dict(event=first)
        else:
            row = {k: v for k, v in event.items() if k not in (
                "at", "source_log", "rewardkit", "errors_before", "errors_after", "replay_dir",
                "replay",
            )}
            if "finding_id" in row:
                row.pop("finding", None)
            if action in ("rescore", "compare", "refinement_failed") and "errors" in row:
                row["errors"] = [{k: v for k, v in e.items() if k != "detail"} for e in row["errors"]]
            if "output" in row and row["output"]:
                first = outputs.setdefault(row["output"], row["seq"])
                if first != row["seq"]:
                    row["output"] = dict(event=first)
        if event["stage"] == "refinement" and "version" in event and action not in ("command", "result"):
            key = event["attempt"], event["version"]
            item = versions.setdefault(key, dict(attempt=key[0], version=key[1], events=[]))
            item["events"].append(event["seq"])
        trajectory.append(row)
    return trajectory, list(versions.values())


def scores(evaluation):
    """Identical worker diagnostics can dominate a score matrix. Keep one copy per observation."""
    if not evaluation:
        return None
    cases, seen = [], {}
    for row in evaluation["cases"]:
        item = row.copy()
        if row.get("failures"):
            failures = item["failures"] = {}
            for key, failure in row["failures"].items():
                ref = (row["evidence_id"], key)
                first = seen.setdefault(failure["reason"], ref)
                if first == ref or len(failure["reason"]) < 256:
                    failures[key] = failure
                else:
                    failures[key] = dict(failure, reason=dict(evidence_id=first[0], criterion_id=first[1]))
        cases.append(item)
    return dict(evaluation, cases=cases)


def collection(ctx):
    """Preserve original labels even when a later edit changes or discards a case."""
    panels = {e["scope"]: e for e in ctx.history[ctx.task_start:] if e["action"] == "judge_result"}
    active = {c.name: c for c in ctx.candidates}
    rows = []
    for case in ctx.collection or ctx.candidates:
        item = case.evidence()
        current = active.get(case.name)
        item.update(effective_labels=current.expected if current else None,
                    effective_label=current.status if current else None)
        # Keep script_path and evidence_path. Mutation scripts repeat the parent plus edit.
        item["execution"].pop("steps")
        if case.parent:
            item.pop("script")
        item["judge_results"] = [
            dict(scope=r["scope"], event=panels[r["scope"]]["seq"],
                 replay={k: r["replay"][k] for k in ("exit_code", "output")})
            if r["scope"] in panels and panels[r["scope"]]["results"] == r["results"] else r
            for r in case.judge_results
        ]
        rows.append(item)
    return rows


class TrajectoryJudge:
    def run(self, ctx: Run, evaluation: dict | None) -> dict:
        events = ctx.history[ctx.task_start:]
        failure = next((e for e in reversed(events) if e["attempt"] == ctx.attempt
                        and e["action"] == "failure"), None)
        last = failure["stage"] if failure else "refinement"
        passed = failure is None and accepted(ctx, evaluation)
        if not passed and not failure:
            ctx.stage = last
            ctx.event("failure", target=last, reason="Incomplete or inconsistent final evaluation")
            failure = ctx.history[-1]
            events.append(failure)
        reached = list(STAGES[:STAGES.index(last) + 1])
        plan = ctx.proposed_plan if last == "planning" else ctx.plan
        trajectory, versions = records(events)
        ctx.stage = "judge"
        ctx.event("start", passed=passed, remaining_retries=ctx.remaining_retries)
        review = ctx.ask(
            "judge", REVIEW, topic=ctx.topic, idea=ctx.idea,
            task_instruction=plan.get("task_instruction", {}) if "planning" in reached else {},
            workspace=ctx.workspace if "environment" in reached else {},
            initial_verifier=ctx.initial.files if ctx.initial and "verifier" in reached else None,
            submissions=collection(ctx) if "solutions" in reached else [],
            verifier=ctx.grader.files if ctx.grader and "verifier" in reached else None,
            evaluation=scores(evaluation), versions=versions,
            sources={k: v for k, v in ctx.stage_sources.items() if k in reached},
            trajectory=trajectory, available_stages=reached, remaining_retries=ctx.remaining_retries,
            acceptance=dict(passed=passed, stage=last, failure=failure),
        )
        save(ctx.folder / "review.json", review)
        ctx.event("review", **review)
        return review
