"""One continuous sequence of verifier revisions and evidence-backed label changes."""

from copy import deepcopy
from dataclasses import replace
import shutil
import subprocess

from ...harness.core import FAIL, PASS, UNKNOWN, InfrastructureError, Problem, Suite, require, save, verdict
from ...protocols.schemas import InvalidResponse, WORKSPACE
from ..initial_verifier import check_boundaries, compile_suite
from ..sol_agent import has_negative
from ..sol_agent.evidence import experiment
from .evaluation import discrepancy, evaluate, published, submissions
from .prompts import REPAIR


def merge(current, patch, criteria):
    """The response schema limits edits to affected checks and shared dependencies."""
    checks = {k: v for k, v in current["checks"].items() if k in criteria}
    checks.update(patch.get("checks", {}))
    return dict(checks=checks, helpers=patch.get("helpers", current["helpers"]),
                fixtures=patch.get("fixtures", current["fixtures"]))


def pair(row):
    return row["solution_id"], row["criterion_id"]


def request(ctx, cases, labels, spec, current, history, version, probes):
    errors = deepcopy(current["errors"])
    details = submissions(cases, labels, errors)
    # Preserve full evidence on disk. Send detailed failures only for contested rows.
    grades = [dict(row, failures={k: v for k, v in row["failures"].items()
                                  if row["expected"][k] == PASS}) for row in current["cases"]]
    fields = ("version", "decision", "reason", "patch", "decisions", "label_updates")
    previous = [{k: row[k] for k in fields} for row in ctx.refinement_history + history]
    observations = []
    disputed = {pair(item): item for item in errors}
    for item in probes:
        record = item["observation"]
        issue = disputed.get((item["solution_id"], record["rule"]))
        if issue:
            observations.append(item)
            issue["evidence_ids"].append(record["id"])
    for remaining in range(2, -1, -1):
        reply = ctx.ask(
            "refinement", REPAIR, task_instruction=ctx.plan["task_instruction"],
            workspace={key: ctx.workspace[key] for key in WORKSPACE}, verifier=spec,
            submissions=details, grades=grades, errors=errors, previous_refinements=previous,
            experiments=observations, remaining=remaining,
        )
        if "run" not in reply:
            return reply
        commands = reply["run"]
        require(len({pair(cmd) for cmd in commands}) == len(commands), "refinement",
                "Request at most one experiment per disputed pair per turn")
        for cmd in commands:
            name, key = pair(cmd)
            scope = f"v{version}/{name}"
            if ctx.attempt:
                scope = f"attempt-{ctx.attempt}/{scope}"
            record = experiment(ctx, ctx.image, cases[name].artifacts, scope, len(probes) + 1, key, cmd)
            record["id"] = f"{scope}/{record['id']}"
            item = dict(solution_id=name, observation=record)
            observations.append(item)
            probes.append(item)
            disputed[name, key]["evidence_ids"].append(record["id"])


def corrections(reply, errors, version):
    """Only explicit, conclusive reproduction decisions can change an effective label."""
    decisions = {pair(d): d for d in reply["decisions"]}
    require(len(decisions) == len(errors) and all(pair(e) in decisions for e in errors),
            "refinement", "Provide one decision per reported issue")
    changes = []
    for issue in errors:
        name, key = pair(issue)
        decision = decisions[name, key]
        outcome = decision["outcome"]
        if outcome not in ("reproduced", "not_reproduced"):
            continue
        new = FAIL if outcome == "reproduced" else PASS
        if new == issue["expected"]:
            continue
        refs = decision["evidence_ids"]
        require(set(refs) - set(issue["evidence_ids"]), "refinement",
                f"{name}/{key}: cite execution, replay or a relevant probe beyond the verifier score")
        changes.append(dict(solution_id=name, criterion_id=key, old_label=issue["expected"],
                            new_label=new, reason=decision["reason"], evidence_ids=refs,
                            refinement_round=version))
    declared = reply["label_updates"]
    require(len(declared) == len(changes) and {pair(c): c["new_label"] for c in changes}
            == {pair(c): c["new_label"] for c in declared}, "refinement",
            "Label edits must exactly reflect reproduced violations or completed non-reproductions")
    return changes


def attempt(ctx, cases, labels, spec, current, history, probes):
    version = len(history) + 1
    folder = ctx.folder / f"v{version}"
    folder.mkdir()
    log = dict(version=version, base_version=current["version"], decision="invalid", reason="",
               patch={}, decisions=[], label_updates=[], errors_before=current["errors"])
    try:
        reply = request(ctx, cases, labels, spec, current, history, version, probes)
        log.update(patch=reply.get("verifier_patch", {}), decisions=reply["decisions"])
        changes = corrections(reply, current["errors"], version)
        spec = merge(spec, log["patch"], ctx.criteria)
        save(folder / "verifier.json", spec)
        suite = ctx.grader
        if spec != suite.files:
            suite = compile_suite(ctx, spec, f"v{version}/suite")
            check_boundaries(ctx, suite, "refinement")
        updated = {name: values.copy() for name, values in labels.items()}
        for change in changes:
            name, key = pair(change)
            updated[name][key] = change["new_label"]
        result = evaluate(ctx, suite, version, cases, updated)
        unresolved = {pair(d) for d in reply["decisions"] if d["outcome"] == "unresolved"}
        result["errors"].extend(e for e in current["errors"]
                                if e["error_type"] == "review" and pair(e) in unresolved)
        save(folder / "evaluation.json", result)
        log.update(decision="advanced", label_updates=changes)
        ctx.grader, current, labels = suite, result, updated
        ctx.event("rescore", version=version, cases=len(result["cases"]), errors=result["errors"])
    except (Problem, ValueError) as exc:
        if isinstance(exc, Problem) and exc.target != "refinement":
            raise
        # An unbuildable candidate remains editable. Its scores and labels are never fabricated.
        if isinstance(exc, InvalidResponse):
            log["decision"] = "protocol_error"
        log["reason"] = str(exc)
        save(folder / "error.json", dict(error=type(exc).__name__, reason=str(exc)))
    log["errors_after"] = current["errors"]
    history.append(log)
    ctx.event("revision", **log)
    return labels, spec, current


class EvaluationRefinement:
    def run(self, ctx):
        cases = published(ctx)
        retry = ctx.feedback.get("target") == "refinement"
        if not retry or ctx.grader is None:
            ctx.grader = ctx.initial
        # A trajectory retry starts from the last effective labels, never from parent labels.
        effective = {case.name: case.expected for case in ctx.candidates}
        if retry and effective:
            cases = {name: c for name, c in cases.items() if c.name in effective}
        labels = {name: effective.get(case.name, case.expected) for name, case in cases.items()}
        spec = ctx.grader.files
        history, probes = [], ctx.refinement_probes
        interrupted = None
        try:
            current = evaluate(ctx, ctx.grader, 0, cases, labels)
            if retry and ctx.feedback.get("feedback"):
                current["errors"].append(discrepancy(
                    "review", None, None, None, None, f"attempt-{ctx.attempt}/review",
                    issue=ctx.feedback["feedback"],
                ))
            save(ctx.folder / "before.json", current)
            save(ctx.folder / "v0.json", spec)
            ctx.event("compare", version=0, cases=len(current["cases"]), errors=current["errors"])
            while current["errors"] and len(history) < ctx.refinement_rounds:
                labels, spec, current = attempt(ctx, cases, labels, spec, current, history, probes)
                save(ctx.folder / "refinement.json", dict(history=history, version=current["version"],
                                                          rounds=len(history), status="running"))
        except Problem as exc:
            # Preserve the last completed revision even if a later call needs clarification.
            interrupted = exc
        except (InfrastructureError, OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            save(ctx.folder / "refinement.json", dict(history=history, rounds=len(history),
                                                      status="infrastructure_error", reason=str(exc)))
            ctx.event("infrastructure_error", target="refinement", reason=str(exc))
            if isinstance(exc, InfrastructureError):
                raise
            raise InfrastructureError(str(exc)) from exc

        ctx.refinement_history.extend(history)
        ctx.candidates = [replace(case, expected=labels[name]) for name, case in cases.items()
                          if verdict(labels[name]) != UNKNOWN]
        matched = interrupted is None and not current["errors"] and all(r["match"] for r in current["cases"])
        viable = bool(ctx.valid_solutions) and has_negative(ctx)
        summary = dict(status="matched" if matched and viable else "failed",
                       version=current["version"], rounds=len(history))
        result = dict(current, **summary, label_updates=[item for row in history for item in row["label_updates"]],
                      discarded=[name for name in cases if verdict(labels[name]) == UNKNOWN])
        save(ctx.folder / "evaluation.json", result)
        save(ctx.folder / "refinement.json", dict(summary, history=history))
        if interrupted:
            interrupted.evaluation = result
            raise interrupted
        if history and all(row["decision"] == "protocol_error" for row in history):
            raise InvalidResponse(history[-1]["reason"], None)
        if not viable:
            ctx.event("refinement_failed", **summary, errors=current["errors"], target="solutions")
            raise Problem("solutions", "Effective labels require a replayable passing original and a failing solution",
                          evaluation=result)
        if not matched:
            ctx.event("refinement_failed", **summary, errors=current["errors"])
            raise Problem("refinement", f"Refinement failed after {len(history)} repairs", evaluation=result)
        final = shutil.copytree(ctx.grader.folder, ctx.folder / "final")
        ctx.grader = Suite(ctx.grader.files, ctx.grader.image, final)
        save(ctx.folder / "final-verifier.json", ctx.grader.files)
        ctx.event("refinement_complete", **summary, image=ctx.grader.image, path=str(final.relative_to(ctx.root)))
        return result
