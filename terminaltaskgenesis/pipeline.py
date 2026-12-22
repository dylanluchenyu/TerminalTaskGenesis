"""Sequence the eight agents. No branching on topic, language, or deliverable format."""

import shutil
import subprocess
from pathlib import Path

from .agents.research import ResearchAgent
from .agents.planning import PlanningAgent
from .agents.environment import EnvAgent
from .agents.initial_verifier import InitialVerifier
from .agents.solutions import SolutionAgents
from .agents.evaluation_refinement import EvaluationRefinement
from .agents.validation import Validation
from .agents.trajectory_judge import TrajectoryJudge
from .core import Run, STAGES, Problem, digest, save
from .runtime import Docker

AGENTS = {
    "research": ResearchAgent(),
    "planning": PlanningAgent(),
    "environment": EnvAgent(),
    "verifier": InitialVerifier(),
    "solutions": SolutionAgents(),
    "refinement": EvaluationRefinement(),
    "validation": Validation(),
}
JUDGE = TrajectoryJudge()


class Pipeline:
    def __init__(self, output, topic, model, *, sources=(), runtime=None, solutions=4, steps=3):
        if solutions < 2 or steps < 1:
            raise ValueError("Use at least two solution attempts and one step per attempt")
        self.ctx = Run(Path(output), topic, model, runtime or Docker(), list(sources), solutions, steps)

    def run(self, retries=2, until=None):
        if retries < 0 or (until and until not in AGENTS):
            raise ValueError("Invalid retry budget or stopping stage")
        ctx = self.ctx
        ctx.root.mkdir(parents=True, exist_ok=False)
        ctx.event(
            "run",
            topic=ctx.topic,
            model=getattr(ctx.model, "name", None),
            auditor=getattr(ctx.model, "auditor", None),
            solution_judges=getattr(ctx.model, "judge_models", None),
            trials=ctx.solutions,
            steps=ctx.steps,
            runtime=type(ctx.runtime).__name__,
            retries=retries,
        )
        start = "research"
        history = []
        for attempt in range(retries + 1):
            ctx.attempt = attempt
            ctx.folder.mkdir()
            report = None
            for stage in STAGES[STAGES.index(start) : -1]:
                ctx.stage = stage
                ctx.event("start")
                try:
                    cached = (
                        stage == "solutions"
                        and start == "verifier"
                        and len(ctx.valid_solutions) >= 2
                        and any(c.role == "mutation" for c in ctx.candidates)
                    )
                    if cached:
                        ctx.event("reuse", submissions=[c.name for c in ctx.candidates])
                    else:
                        result = AGENTS[stage].run(ctx)
                        if stage == "validation":
                            report = result
                    ctx.event("end")
                except (
                    Problem,
                    ValueError,
                    TypeError,
                    LookupError,
                    RuntimeError,
                    OSError,
                    subprocess.TimeoutExpired,
                ) as exc:
                    ctx.event(
                        "failure", target=exc.target if isinstance(exc, Problem) else stage, reason=str(exc)
                    )
                    break
                if until == stage:
                    ctx.event("draft", through=stage)
                    return self.finish(history, "draft")
            ctx.stage = "judge"
            decision = JUDGE.run(ctx, report)
            if decision["decision"] == "accepted":
                if digest(ctx.frozen) != ctx.fingerprint:
                    raise RuntimeError("Frozen package changed after validation")
                shutil.copytree(ctx.frozen, ctx.root / "accepted")
            else:
                start = decision["target"]
                if start == "research":
                    ctx.archived.append({"idea": ctx.idea, "reason": decision["reason"]})
                if attempt == retries:
                    decision["decision"] = "archived"
            ctx.event("decision", **decision)
            history.append({"attempt": attempt, **decision})
            ctx.feedback = decision
            if decision["decision"] != "retry":
                return self.finish(history, decision["decision"])

    def finish(self, history, status):
        ctx = self.ctx
        summary = {"result": status, "history": history, "trajectory": "trajectory.jsonl"}
        if ctx.archived or status == "archived":
            save(ctx.root / "archive.json", {"retired": ctx.archived, "last": ctx.feedback})
        save(ctx.root / "run.json", summary)
        return summary
