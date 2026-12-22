"""Rebuild frozen files, replay solutions and evaluate unseen submissions twice."""

from .. import runtime
from ..core import FAIL, Problem, Suite, digest, require, save, verdict
from .environment import EnvAgent
from .evaluation_refinement import compare, summarize
from .initial_verifier import check_boundaries
from .solutions import execute_script, generate_cases, label


def promote_to_regression(ctx, failed):
    promoted = [c for c in ctx.holdout if c.name in failed]
    for case in promoted:
        case.split = "regression"
    ctx.event("regression", cases=[c.name for c in promoted])
    ctx.regressions.extend(promoted)
    ctx.holdout = []


class Validation:
    def run(self, ctx):
        root = ctx.frozen
        require(digest(root) == ctx.fingerprint, "refinement", "Frozen task changed")
        revised = ctx.grader is not ctx.initial
        target = "refinement" if revised else "verifier"
        try:
            image = runtime.build(ctx, root / "environment", "rebuild", fresh=True)
            EnvAgent.smoke(ctx, image)
        except RuntimeError as exc:
            raise Problem("environment", str(exc)) from exc
        try:
            verifier = Suite(
                ctx.grader.files,
                runtime.build(ctx, root / "tests", "rebuild-tests", fresh=True),
                root / "tests",
            )
        except RuntimeError as exc:
            raise Problem(target, str(exc)) from exc

        check_boundaries(ctx, verifier, target)
        # The reference must run verbatim from the exported solution, with no private files.
        replay = []
        for i, c in enumerate(ctx.valid_solutions):
            name = "reference" if i == 0 else f"alternative-{i}"
            script = (root / "solution/solve.sh").read_text() if i == 0 else c.script
            result, folder = execute_script(ctx, name, script, image)
            rerun = label(
                ctx, name, script, result, folder, "replay", image=image, split="replay", parent=c.name
            )
            if result.code or not rerun.valid or rerun.outputs != c.outputs:
                ctx.candidates.remove(c)
                raise Problem("solutions", f"{c.name} did not reproduce on rebuild")
            replay.append(rerun)
        result, folder = execute_script(ctx, "nop-replay", ":", image)
        nop = label(
            ctx, "nop-replay", ":", result, folder, "replay", image=image, split="replay", parent="nop"
        )
        require(result.code == 0, "environment", "Cannot replay the no-op")
        require(verdict(nop.expected) == FAIL, "planning", "Clean no-op already meets the task")
        generate_cases(ctx, "held", image)
        save(ctx.folder / "held-out.json", [c.evidence() for c in ctx.holdout])
        cases = [*ctx.development, *ctx.regressions, *replay, nop, *ctx.holdout]
        try:
            rows = compare(ctx, verifier, cases, target)
            repeat = compare(ctx, verifier, cases, target)
        except Problem:
            if ctx.history[-1]["action"] == "checker_error":
                promote_to_regression(ctx, [ctx.history[-1]["name"]])
            raise
        if rows != repeat:
            changed = [r["name"] for r, s in zip(rows, repeat) if r != s]
            save(ctx.folder / "validation.json", {"unstable": changed, "cases": rows, "repeat": repeat})
            ctx.event("unstable", cases=changed)
            raise Problem("validation", "Unstable grades. Replay the same frozen task and submissions.")
        report = {
            **summarize(rows),
            "clean_build": True,
            "reproducible": True,
            "solutions": len(replay),
            "revised": revised,
            "grading_passes": 2,
            "held_out": summarize(rows[-len(ctx.holdout) :]),
            "cases": rows,
        }
        save(ctx.folder / "validation.json", report)
        ctx.event("validation", **{k: v for k, v in report.items() if k != "cases"})
        if report["discrepancies"]:
            promote_to_regression(ctx, report["held_out"]["discrepancies"])
        return report
