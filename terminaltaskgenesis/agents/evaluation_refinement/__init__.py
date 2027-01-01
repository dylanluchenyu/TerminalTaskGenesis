"""Review concrete disputes once, then repair only the checks that still need work."""

from dataclasses import replace
import json
import shutil
import subprocess

from ...harness.core import FAIL, InfrastructureError, Problem, Suite, save
from ...harness.task import passing_original
from ...protocols.schemas import InvalidResponse, WORKSPACE
from ..sol_agent import has_negative
from ..sol_agent.evidence import experiment
from ..trajectory_judge import complete_evaluation
from .evaluation import apply_patch, discrepancy, evaluate, published, recompare, submissions
from .prompts import REPAIR, REVIEW
from .schema import LABEL_BY_OUTCOME, pair


def evidence(ctx, cases, labels, current, issues):
    """Only execution, replay and pair-specific experiments are citable, never score IDs."""
    by_pair = {pair(e): e for e in issues}
    for issue in issues:
        issue["evidence_ids"] = [o["evidence_id"] for o in issue.get("observations", [])]
    details = submissions(cases, labels, issues)
    probes = []
    for item in ctx.refinement_probes:
        obs = item["observation"]
        issue = by_pair.get((item["solution_id"], obs["rule"]))
        if issue:
            issue["evidence_ids"].append(obs["id"])
            probes.append(item)
    grades = []
    for row in current["cases"]:
        if row.get("precheck"):
            continue
        failures = {k: v for k, v in row["failures"].items() if (row["solution_id"], k) in by_pair}
        grades.append(dict({k: v for k, v in row.items() if k != "observations"}, failures=failures))
    return dict(task_instruction=ctx.plan["task_instruction"], workspace={k: ctx.workspace[k] for k in WORKSPACE},
                verifier=ctx.grader.files, grades=grades, submissions=details, experiments=probes)


def pending(ctx, cases, current, known, writable):
    """Each disputed pair gets one completed review for this collection."""
    rows = {row["solution_id"]: row for row in current["cases"]}
    issues = []
    for error in current["errors"]:
        if error["error_type"] not in ("false_positive", "false_negative"):
            continue
        name, key = pair(error)
        if (name, key) in known or key not in writable:
            continue
        row = rows[name]
        judge_failed = error["expected"] == FAIL
        if judge_failed:
            claim = [r["reason"] for j in cases[name].judge_results for r in j["results"]
                     if r["criterion_id"] == key and r["status"] == FAIL]
        else:
            claim = [row["failures"][key]["reason"]]
        observations = []
        if key in row["observations"]:
            observations.append(dict(observation=row["observations"][key], attempt=ctx.attempt,
                                     version=current["version"], evidence_id=f"{row['evidence_id']}/{key}/observations"))
        issues.append(dict(error, fail_source="judge" if judge_failed else "verifier",
                           claim=claim, observations=observations))
    return issues


def request(ctx, phase, **inputs):
    prompt = REVIEW if phase == "review" else REPAIR
    reply = ctx.ask("refinement", prompt, phase=phase, **inputs)
    if "blocker" in reply:
        ctx.event("refinement_blocker", **reply["blocker"])
        # Only the trajectory judge can attribute this issue to an upstream agent.
        raise Problem("refinement", reply["blocker"]["issue"])
    return reply


def review(ctx, cases, labels, current, issues, version):
    data = evidence(ctx, cases, labels, current, issues)
    disputed = {pair(e): e for e in issues}
    for remaining in range(2, -1, -1):
        reply = request(ctx, "review", errors=issues, remaining=remaining, **data)
        if "decisions" in reply:
            return reply["decisions"]
        for cmd in reply["run"]:
            name, key = pair(cmd)
            scope = f"v{version}/{name}"
            if ctx.attempt:
                scope = f"attempt-{ctx.attempt}/{scope}"
            obs = experiment(ctx, ctx.image, cases[name].artifacts, scope, len(ctx.refinement_probes) + 1, key, cmd)
            item = dict(solution_id=name, observation=obs)
            ctx.refinement_probes.append(item)
            data["experiments"].append(item)
            disputed[name, key]["evidence_ids"].append(obs["id"])


def resolve(ctx, labels, known, issues, decisions, log):
    """An established violation means FAIL. A completed negative finding means PASS."""
    by_pair = {pair(e): e for e in issues}
    for decision in decisions:
        name, key = pair(decision)
        issue = by_pair[name, key]
        new = LABEL_BY_OUTCOME[decision["outcome"]]
        old = labels[name][key]
        record = dict(decision, observations=issue["observations"])
        log["decisions"].append(record)
        known[name, key] = record
        if old != new:
            labels[name][key] = new
            change = dict(solution_id=name, criterion_id=key, old_label=old, new_label=new,
                          reason=decision["reason"], evidence_ids=decision["evidence_ids"],
                          refinement_round=log["version"])
            change["event_id"] = ctx.event("label_update", **change)
            log["label_updates"].append(change)


def repairs(ctx, current, labels, known, directed, history, writable):
    groups = {}
    for item in current["errors"] + list(directed.values()):
        key = item["criterion_id"]
        if key not in ctx.criteria:
            raise Problem("verifier", "The verifier failed outside a localizable public check", evaluation=current)
        if key not in writable:
            continue
        if item["error_type"] in ("false_positive", "false_negative") and pair(item) not in known:
            continue
        groups.setdefault(key, dict(problems=[], confirmed=[]))["problems"].append(dict(item))
    for (name, key), decision in known.items():
        if key in groups:
            groups[key]["confirmed"].append(dict(
                solution_id=name, expected=labels[name][key], reason=decision["reason"],
                evidence_ids=decision["evidence_ids"], diagnosis=decision["diagnosis"],
                observations=decision["observations"],
            ))
    if history:
        previous = history[-1]
        for key in groups.keys() & previous["rejected"].keys():
            groups[key]["rejection"] = dict(candidate=previous["patch"][key], errors=previous["rejected"][key])
    return groups


def repair(ctx, cases, labels, current, groups, remaining):
    # Include both confirmed positive and negative cases for each writable check.
    related = {(row["solution_id"], key) for key, group in groups.items()
               for row in group["problems"] + group["confirmed"] if row["solution_id"]}
    issues = [dict(solution_id=n, criterion_id=k) for n, k in sorted(related)]
    data = evidence(ctx, cases, labels, current, issues)
    return request(ctx, "repair", requests=groups, remaining=remaining, **data)["checks"]


class EvaluationRefinement:
    def run(self, ctx):
        cases = published(ctx)
        path = ctx.folder / "refinement.json"
        feedback = ctx.feedback if ctx.feedback.get("target") == "refinement" else {}
        if ctx.grader is None:
            ctx.grader = ctx.initial
        history, current, active = [], None, None
        if path.is_file():
            # A stopped model or Docker host leaves the effective matrix and pending work intact.
            saved = json.loads(path.read_text())
            if saved["status"] == "infrastructure_error":
                history, current, active = saved["history"], saved["current"], saved["active"]
                ctx.refinement_probes = saved["experiments"]
                ctx.grader = Suite(**{**saved["grader"], "folder": ctx.root / saved["grader"]["folder"]})
                if active:
                    folder = ctx.folder / f"v{active['version']}"
                    if folder.exists():
                        folder.rename(ctx.folder / f"interrupted-{ctx.event('resume', version=active['version'])}")

        # Only the frozen collection and completed decisions define effective labels.
        # A recorded write documents a change but can never override a decision.
        known = {}
        labels = {name: dict(case.expected) for name, case in cases.items()}
        for log in ctx.refinement_history + history + ([active] if active else []):
            for decision in log["decisions"]:
                name, key = pair(decision)
                known[name, key] = decision
                labels[name][key] = LABEL_BY_OUTCOME[decision["outcome"]]
        if current is not None:
            current = recompare(current, labels)
        writable = feedback.get("criterion_ids", ctx.criteria)
        directed = {key: discrepancy("review", None, key, None, None, f"attempt-{ctx.attempt}/review",
                                     issue=feedback["feedback"]) for key in feedback.get("criterion_ids", [])}
        for log in history:
            for key in log["accepted"]:
                directed.pop(key, None)
        interrupted = None
        try:
            if current is None:
                current = evaluate(ctx, ctx.grader, 0, cases, labels)
                save(ctx.folder / "before.json", current)
                save(ctx.folder / "v0.json", ctx.grader.files)
                ctx.event("compare", version=0, cases=len(current["cases"]), errors=current["errors"])
            while len(history) < ctx.refinement_rounds:
                issues = pending(ctx, cases, current, known, writable)
                if not issues:
                    groups = repairs(ctx, current, labels, known, directed, history, writable)
                    if not groups:
                        break
                version = len(history) + 1
                folder = ctx.folder / f"v{version}"
                folder.mkdir()
                if active is None:
                    active = dict(version=version, attempt=ctx.attempt, base_version=current["version"],
                                  decisions=[], label_updates=[], patch={}, accepted=[], rejected={},
                                  errors_before=current["errors"])
                try:
                    if issues:
                        decisions = review(ctx, cases, labels, current, issues, version)
                        resolve(ctx, labels, known, issues, decisions, active)
                        current = recompare(current, labels)
                        groups = repairs(ctx, current, labels, known, directed, history, writable)
                    if groups:
                        if not active["patch"]:
                            active["patch"] = repair(ctx, cases, labels, current, groups,
                                                     ctx.refinement_rounds - len(history))
                        current = apply_patch(ctx, version, cases, labels, current,
                                              active["patch"], groups, active)
                        for key in active["accepted"]:
                            directed.pop(key, None)
                    active["decision"] = "advanced" if active["accepted"] else "retained"
                except InvalidResponse as exc:
                    active.update(decision="protocol_error", reason=str(exc))
                    save(folder / "error.json", dict(error=type(exc).__name__, reason=str(exc)))
                active["errors_after"] = current["errors"]
                save(folder / "evaluation.json", current)
                save(folder / "verifier.json", ctx.grader.files)
                history.append(active)
                ctx.event("revision", **{k: v for k, v in active.items() if k != "attempt"})
                active = None
                save(path, dict(status="running", version=current["version"], rounds=len(history), history=history))
        except Problem as exc:
            interrupted = exc
            if active and active["decisions"]:
                history.append(dict(active, decision="interrupted"))
        except (InfrastructureError, OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            save(path, dict(status="infrastructure_error", rounds=len(history), history=history,
                            current=current, active=active, experiments=ctx.refinement_probes,
                            grader=dict(files=ctx.grader.files, image=ctx.grader.image, folder=str(ctx.grader.folder.resolve()))))
            ctx.event("infrastructure_error", target="refinement", reason=str(exc))
            if isinstance(exc, InfrastructureError):
                raise
            raise InfrastructureError(str(exc)) from exc

        ctx.refinement_history.extend(history)
        ctx.candidates = [replace(case, expected=labels[name]) for name, case in cases.items()]
        updates = []
        for row in ctx.refinement_history:
            for change in row["label_updates"]:
                name, key = pair(change)
                if change["new_label"] == labels[name][key]:
                    updates.append(change)
                else:
                    ctx.event("label_restored", solution_id=name, criterion_id=key, event_id=change["event_id"],
                              old_label=change["new_label"], new_label=labels[name][key])
        result = dict(current, rounds=len(history), mapping={n: c.name for n, c in cases.items()},
                      label_updates=updates)
        complete = interrupted is None and complete_evaluation(ctx, result)
        result["accepted"] = complete and passing_original(ctx, result) is not None
        result["status"] = "complete" if complete else "failed"
        summary = {k: result[k] for k in ("status", "accepted", "version", "rounds")}
        save(ctx.folder / "evaluation.json", result)
        save(path, dict(summary, history=history, experiments=ctx.refinement_probes))
        if interrupted:
            interrupted.evaluation = result
            raise interrupted
        if not complete:
            target = "solutions" if not ctx.valid_solutions or not has_negative(ctx) else "verifier"
            ctx.event("refinement_failed", **summary, errors=result["errors"], target=target)
            if target == "solutions":
                raise Problem(target, "Missing replayable original or negative sample", evaluation=result)
            # A verifier retry may see its own public IDs and code diagnostics only.
            faults = {}
            for item in result["errors"]:
                key = item["criterion_id"]
                if key in ctx.criteria and item["error_type"] in ("contract_error", "checker_error"):
                    diagnostic = item.get("diagnostic", {})
                    reason = diagnostic.get("error_type", item["error_type"])
                    if diagnostic.get("case_id") and diagnostic["case_id"] in ctx.initial.files["checks"][key]["cases"]:
                        reason += f" in case {diagnostic['case_id']}"
                    if diagnostic.get("lineno"):
                        reason += f" at line {diagnostic['lineno']}"
                    faults[key] = reason
            feedback = dict(issue="No valid criterion result for " + ", ".join(
                f"{key} ({reason})" for key, reason in faults.items()),
                correction="Correct the indicated checks to execute and return the required score types.")
            raise Problem(target, "Incomplete executable scoring matrix", evaluation=result,
                          criterion_ids=list(faults), feedback=feedback)
        final = shutil.copytree(ctx.grader.folder, ctx.folder / "final")
        ctx.grader = Suite(ctx.grader.files, ctx.grader.image, final)
        save(ctx.folder / "final-verifier.json", ctx.grader.files)
        ctx.event("refinement_complete", **summary, image=ctx.grader.image, path=str(final.relative_to(ctx.root)))
        return result
