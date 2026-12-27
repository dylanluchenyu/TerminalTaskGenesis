"""Stage five. Both original attempts and mutations use the same independent review."""

from ...harness.core import FAIL, UNKNOWN, Problem, save
from .generation import originals
from .judge import evaluate
from .mutation import generate


def has_negative(ctx):
    return any(c.status == FAIL for c in ctx.candidates)


def publish(ctx):
    # Every attempt has its own trajectory and submission.json, including discarded ones.
    ctx.candidates = [case for case in ctx.candidates if case.status != UNKNOWN]
    ctx.collection = tuple(ctx.candidates)
    path = ctx.folder / "solution_collection.json"
    save(path, [case.evidence() for case in ctx.collection])
    ctx.collection_path = path
    ctx.event("solution_collection", path=str(path.relative_to(ctx.root)),
              labels={c.name: c.status for c in ctx.collection})
    ctx.solution_progress.clear()


class SolutionAgents:
    def run(self, ctx) -> None:
        """Only missing label classes cause a fresh round. Errors retain completed jobs."""
        ctx.collection = ()
        ctx.collection_path = None
        for number in range(ctx.solution_progress.get("round", 1), 3):
            ctx.solution_progress["round"] = number
            ctx.event("solution_round", number=number, trials=ctx.solutions,
                      mutations_per_criterion=ctx.mutations_per_criterion)
            ctx.candidates = originals(ctx, number)
            evaluate(ctx, ctx.candidates)
            parents = ctx.valid_solutions
            if parents:
                edits = generate(ctx, parents, ctx.rules, ctx.mutations_per_criterion, prefix=f"mutation-{number}")
                evaluate(ctx, edits)
                ctx.candidates.extend(edits)
                if has_negative(ctx):
                    publish(ctx)
                    return
            reason = "no_replayable_original" if not parents else "no_incorrect_submission"
            record = ctx.folder / f"solution-round-{number}.json"
            save(record, [c.evidence() for c in ctx.candidates])
            ctx.event("solution_failure", number=number, reason=reason, retry=number == 1,
                      path=str(record.relative_to(ctx.root)))
            ctx.solution_progress.clear()
        raise Problem("solutions", f"Stage five exhausted two rounds: {reason}")
