"""Audit the active task. Only the harness may execute an authorized diagnostic probe."""

import subprocess

from ...harness.core import FAIL, PASS, STAGES, TRACE_FILES, InfrastructureError, Run, save
from ...harness.task import passing_original
from ..sol_agent.evidence import experiment
from .prompts import REVIEW


def complete_evaluation(ctx, evaluation):
    """Check the scoring matrix separately from the availability of a passing Oracle."""
    from ..evaluation_refinement.evaluation import complete_labels, overall

    if not evaluation["complete"] or not ctx.valid_solutions or not any(c.status == FAIL for c in ctx.candidates):
        return False
    cases = {case.name: case for case in ctx.candidates}
    mapping, rows = evaluation["mapping"], evaluation["cases"]

    def complete(row):
        case = cases[mapping[row["solution_id"]]]
        if (not complete_labels(case, ctx.criteria) or row["expected"] != case.expected
                or row["label"] != case.status or row.get("precheck") != case.precheck):
            return False
        if case.precheck:
            return row.get("actual") == {} and row["actual_label"] == FAIL
        return (row["actual_label"] in (PASS, FAIL) and isinstance(row.get("actual"), dict)
                and row["actual_label"] == overall(row["actual"], ctx.criteria))

    return (
        ctx.grader.files["checks"].keys() == ctx.criteria.keys()
        and len(rows) == len(mapping) == len(cases) == len(ctx.candidates)
        and mapping.keys() == {row["solution_id"] for row in rows}
        and set(mapping.values()) == cases.keys()
        and all(complete(row) for row in rows)
    )


def accepted(ctx, evaluation):
    """Recheck the active matrix even for checkpoints written under older gates."""
    return complete_evaluation(ctx, evaluation) and passing_original(ctx, evaluation) is not None


def records(events):
    """Index every event by seq. Retain observations once and link to the full run log."""
    trajectory, versions, outputs, inputs = [], {}, {}, {}
    probes = {}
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
            if action == "experiment":
                # As with command events, seq links to the original scripts in trajectory.jsonl.
                # Keep both observed outputs here, once per experiment.
                row.pop("script")
                row.pop("reference_script", None)
                probes[row["scope"], row["id"]] = row["seq"]
            elif action == "judge_result":
                row["experiment_events"] = [probes[row["scope"], e["id"]] for e in row.pop("experiments")]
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


def audit(ctx, inputs):
    """One audit, with at most one private probe round. Persist only the decision."""
    files = []
    token = TRACE_FILES.set(files)
    probing = False
    try:
        reply = ctx.ask("judge", REVIEW, **inputs)
        if "run" not in reply:
            return reply
        probing = True
        cases = {case.name: case for case in ctx.candidates}
        observations = []
        for index, cmd in enumerate(reply["run"], 1):
            case = cases[cmd["solution_id"]]
            observation = experiment(ctx, ctx.image, case.artifacts, "audit", index,
                                     cmd["criterion_id"], cmd, silent=True)
            observations.append(dict(solution_id=case.name, observation=observation))
        return ctx.ask("judge", REVIEW, **inputs, experiments=observations)
    except (InfrastructureError, subprocess.TimeoutExpired):
        if not probing:
            raise
        raise InfrastructureError("Private audit interrupted. Retry the audit from the recorded evidence.") from None
    finally:
        TRACE_FILES.reset(token)
        if probing:
            for path in files:
                path.unlink(missing_ok=True)


class TrajectoryJudge:
    def run(self, ctx: Run, evaluation: dict | None) -> dict:
        events = ctx.history[ctx.task_start:]
        failure = next((e for e in reversed(events) if e["attempt"] == ctx.attempt
                        and e["action"] == "failure"), None)
        last = failure["stage"] if failure else "refinement"
        if failure is None and (evaluation is None or not accepted(ctx, evaluation)):
            if evaluation is None or not complete_evaluation(ctx, evaluation):
                raise ValueError("Review requires a completed evaluation or a recorded blocking failure")
            failure = dict(stage=last, kind="no_passing_original",
                           reason="No eligible original passed every final verifier check.")
            evaluation = dict(evaluation, accepted=False)
        passed = failure is None
        reached = list(STAGES[:STAGES.index(last) + 1])
        plan = ctx.proposed_plan if last == "planning" else ctx.plan
        trajectory, versions = records(events)
        ctx.stage = "judge"
        ctx.event("start", passed=passed, remaining_retries=ctx.remaining_retries)
        inputs = dict(
            topic=ctx.topic, idea=ctx.idea,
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
        review = audit(ctx, inputs)
        save(ctx.folder / "review.json", review)
        ctx.event("review", **review)
        return review
