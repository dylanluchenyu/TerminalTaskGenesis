"""Sequence the seven agents. No branching on topic, language, or deliverable format."""

import shutil
import subprocess
from dataclasses import asdict
from pathlib import Path

from .agents.res_agent import ResearchAgent, read_proposal
from .agents.plan_agent import PlanningAgent
from .agents.env_agent import EnvAgent
from .agents.initial_verifier import InitialVerifier
from .agents.sol_agent import SolutionAgents
from .agents.evaluation_refinement import EvaluationRefinement
from .agents.trajectory_judge import TrajectoryJudge
from .harness.core import InfrastructureError, Run, STAGES, Problem, digest, save
from .protocols.schemas import InvalidResponse
from .harness.runtime import Docker
from .harness.task import freeze

AGENTS = {
    "research": ResearchAgent(),
    "planning": PlanningAgent(),
    "environment": EnvAgent(),
    "verifier": InitialVerifier(),
    "solutions": SolutionAgents(),
    "refinement": EvaluationRefinement(),
}
JUDGE = TrajectoryJudge()


def restricted_feedback(ctx, finding):
    """Reconstruct advice from authorized objects. No reviewer prose crosses a role boundary."""
    target = finding["target"]
    if target == "solutions":
        return None  # Blind generation and independent panels start from their original inputs.
    issue, correction = {
        "research": ("The premise needs revision.", "Ground a distinct idea in the topic and cited material."),
        "planning": ("The public task definition needs clarification.",
                     "Reconcile the objective, starting state and observable success conditions."),
        "environment": ("The starting environment needs correction.",
                        "Rebuild the declared initial state and verify the required dependencies."),
        "verifier": ("The initial checks need correction.",
                     "Rebuild executable checks against the public conditions and starting state."),
        "refinement": ("The effective grading needs correction.",
                       "Reconcile the current checks and labels with the public conditions and recorded evidence."),
    }[target]
    if target in ("planning", "verifier", "refinement") and ctx.plan:
        ids = set(finding["evidence_ids"])
        cited = [e for e in ctx.history[ctx.task_start:] if e["seq"] in ids]
        refs = {e.get("rule") or e.get("criterion_id") for e in cited}
        refs.update(d.get("criterion_id") for e in cited if e["action"] in ("compare", "rescore", "refinement_failed")
                    for d in e["errors"])
        refs.update(d["criterion"] for e in cited if e["action"] == "ambiguity"
                    and e["role"] in ("verifier", "refinement") for d in e["feedback"]["needs_planning"])
        public = sorted(ctx.criteria.keys() & refs)
        if public:
            issue += " Review " + ", ".join(public) + "."
    return dict(issue=issue, correction=correction)


class Pipeline:
    def __init__(
        self, output, topic, model, *, sources=(), runtime=None, solutions=4, steps=3, mutations_per_criterion=3,
        research=None, previous_ideas=(), verifier_syntax_retries=2, refinement_rounds=5,
    ):
        self.ctx = Run(
            Path(output), topic, model, runtime or Docker(), list(sources), solutions, steps,
            verifier_syntax_retries=verifier_syntax_retries, mutations_per_criterion=mutations_per_criterion,
            refinement_rounds=refinement_rounds,
        )
        ResearchAgent.configure(self.ctx, research, previous_ideas)

    def run(self, retries=3, until=None, *, proposal=None, max_tasks=None):
        if max_tasks is not None and (type(max_tasks) is not int or max_tasks < 1):
            raise ValueError("max_tasks must be a positive integer")
        if type(retries) is not int or not 0 <= retries <= 3 or (until and until not in AGENTS):
            raise ValueError("Invalid retry budget or stopping stage")
        ctx = self.ctx
        if proposal is not None:
            if ctx.sources or until == "research":
                raise ValueError("A recorded proposal starts at planning and replaces source selection")
            ctx.idea = read_proposal(Path(proposal))
        ctx.root.mkdir(parents=True, exist_ok=False)
        ctx.event(
            "run",
            topic=ctx.topic,
            research=asdict(ctx.research),
            model=getattr(ctx.model, "name", None),
            auditor=getattr(ctx.model, "auditor", None),
            solution_judges=getattr(ctx.model, "judge_models", None),
            trials=ctx.solutions,
            mutations_per_criterion=ctx.mutations_per_criterion,
            steps=ctx.steps,
            verifier_syntax_retries=ctx.verifier_syntax_retries,
            refinement_rounds=ctx.refinement_rounds,
            runtime=type(ctx.runtime).__name__,
            retries=retries, max_tasks=max_tasks,
        )
        start = "research"
        if proposal is not None:
            start = "planning"
            ctx.stage_sources["research"] = str(proposal)
            ctx.event("reuse", source=str(proposal), **ctx.idea)
            save(ctx.root / "proposal.json", ctx.idea)
        if max_tasks is None and retries < 3:
            max_tasks = 1
        return self._run_stages(start, retries, until, max_tasks)

    def _run_stages(self, start, retries, until=None, max_tasks=None):
        """Attempts are run-global. Only retirement starts a new task budget."""
        ctx = self.ctx
        history = []
        task = 1
        ctx.remaining_retries = retries
        while True:
            ctx.folder.mkdir()
            evaluation = failure = None
            review = None
            problem = False
            for stage in STAGES[STAGES.index(start):-1]:
                ctx.stage = stage
                ctx.event("start")
                try:
                    if stage == "environment" and start == "planning" and ctx.image:
                        ctx.event("reuse", image=ctx.image, source=str(ctx.environment))
                    elif stage == "solutions" and start == "verifier" and ctx.collection:
                        ctx.event("reuse", submissions=[c.name for c in ctx.candidates],
                                  source=str(ctx.collection_path))
                    else:
                        ctx.stage_sources[stage] = str(ctx.folder)
                        result = AGENTS[stage].run(ctx)
                        if stage == "refinement":
                            evaluation = result
                    ctx.event("end")
                except InfrastructureError as exc:
                    ctx.event("infrastructure_error", target=stage, reason=str(exc))
                    raise
                except (Problem, ValueError, TypeError, LookupError, RuntimeError, OSError,
                        subprocess.TimeoutExpired) as exc:
                    problem = isinstance(exc, Problem) and not isinstance(exc.__cause__, InvalidResponse)
                    target = exc.target if problem else stage
                    if problem:
                        evaluation = exc.evaluation
                    action = "failure" if problem else "execution_error"
                    seq = ctx.event(action, target=target, reason=str(exc), error=type(exc).__name__)
                    failure = dict(target=target, reason=str(exc), evidence_seq=[seq])
                    break
                if until == stage:
                    ctx.event("draft", through=stage)
                    return self.finish(history, "draft")

            if not until and (failure is None or problem):
                ctx.stage = "judge"
                try:
                    review = JUDGE.run(ctx, evaluation)
                except (InfrastructureError, ValueError, RuntimeError, OSError) as exc:
                    ctx.event("judge_error", error=type(exc).__name__, reason=str(exc))
                    raise
                decision = self._route(review, failure)
            else:
                # Debug stops and protocol repairs do not ask a downstream reviewer.
                decision = dict(decision="retry", **failure)

            if decision["decision"] == "exported":
                freeze(ctx)
                exported = shutil.copytree(ctx.frozen, ctx.root / "exported")
                if digest(exported) != ctx.fingerprint:
                    raise RuntimeError("Export differs from the frozen package")
            elif (not ctx.remaining_retries or (review and review["decision"] == "RESEARCH")
                  or (until == "refinement" and ctx.stage == until)):
                decision["decision"] = "archived"
                ctx.archived.append(dict(idea=ctx.idea, attempt=ctx.attempt, reason=decision["reason"]))
                save(ctx.root / "archive.json", dict(retired=ctx.archived, last=decision))

            ctx.event("decision", **decision)
            history.append(dict(attempt=ctx.attempt, **decision))
            status = decision["decision"]
            if status == "exported":
                return self.finish(history, status)
            if status == "archived":
                if not review or (max_tasks and task >= max_tasks):
                    return self.finish(history, status)
                task += 1
                ctx.task_start = len(ctx.history)
                ctx.remaining_retries = retries
                ctx.feedback = {}
                start = "research"
            else:
                ctx.remaining_retries -= 1
                start = decision["target"]
                if review:
                    ctx.feedback = dict(target=start, feedback=decision["feedback"])
                else:
                    ctx.feedback = failure
            ctx.attempt += 1
            self._restart(start, preserve_jobs=review is None)

    def _route(self, review, failure):
        ctx = self.ctx
        finding = review["finding"]
        if review["decision"] == "PASS":
            if failure:
                raise ValueError("Cannot export a failed task")
            return dict(decision="exported", review=review)
        if not finding:
            return dict(decision="retry", target="research", review=review,
                        reason=failure["reason"] if failure else "No reliable attribution",
                        evidence_seq=failure["evidence_seq"] if failure else [])
        return dict(decision="retry", target=finding["target"], review=review,
                    reason=failure["reason"] if failure else finding["root_cause"],
                    evidence_seq=finding["evidence_ids"], feedback=restricted_feedback(ctx, finding))

    def _restart(self, target, *, preserve_jobs):
        """Invalidate descendants. The blind solution collection never used the verifier."""
        ctx = self.ctx
        if target == "refinement":
            return
        ctx.refinement_history.clear()
        ctx.refinement_probes.clear()
        ctx.grader = ctx.initial
        if target == "verifier" and ctx.collection:
            ctx.candidates = list(ctx.collection)
        elif target != "solutions" or not preserve_jobs:
            ctx.reset_submissions()
        if target in ("research", "planning", "environment"):
            ctx.grader = ctx.initial = None
        if target == "research":
            ctx.idea, ctx.plan, ctx.proposed_plan, ctx.instruction = {}, {}, {}, ""
        if target in ("research", "environment"):
            ctx.workspace, ctx.environment, ctx.image = {}, None, ""
        for stage in STAGES[STAGES.index(target) + 1:]:
            if stage == "solutions" and ctx.collection:
                continue
            if stage == "environment" and target == "planning" and ctx.image:
                continue
            ctx.stage_sources.pop(stage, None)

    def finish(self, history, status):
        ctx = self.ctx
        summary = {"result": status, "history": history, "trajectory": "trajectory.jsonl"}
        save(ctx.root / "run.json", summary)
        return summary
