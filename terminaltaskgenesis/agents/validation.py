"""Rebuild frozen files, replay solutions and evaluate unseen submissions twice."""

from .. import runtime
from ..core import Problem, Suite, digest, require, save
from .environment import EnvAgent
from .evaluation_refinement import compare, summarize
from .solutions import execute_script, generate_cases, label


def promote_to_regression(ctx):
    for case in ctx.holdout:
        case.split = "regression"
    ctx.event("regression", cases=[c.name for c in ctx.holdout])
    ctx.regressions.extend(ctx.holdout)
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

        # The reference must run verbatim from the exported solution, with no private files.
        replay = []
        for i, c in enumerate(ctx.valid_solutions):
            name = "reference" if i == 0 else f"alternative-{i}"
            script = (root / "solution/solve.sh").read_text() if i == 0 else c.script
            result, folder = execute_script(ctx, name, script, image)
            rerun = label(ctx, name, script, result, folder, "replay", split="replay", parent=c.name)
            if result.code or not rerun.valid or rerun.outputs != c.outputs:
                ctx.candidates.remove(c)
                raise Problem("solutions", f"{c.name} did not reproduce on rebuild")
            replay.append(rerun)
        if not ctx.holdout:
            holdout = generate_cases(ctx, "held", image)
            prior = ctx.candidates + ctx.regressions
            known = {c.script.strip() for c in prior}
            require(
                not any(c.script.strip() in known for c in holdout),
                "solutions",
                "Validation repeated a development submission",
            )
            # An exact-answer task may have only one valid output. Wrong artifacts must be new.
            require(
                not any(c.outputs == old.outputs for c in holdout if not c.valid for old in prior),
                "solutions",
                "Generate new targeted errors for the held-out cases",
            )
            ctx.holdout = holdout
        save(ctx.folder / "held-out.json", [c.evidence() for c in ctx.holdout])
        cases = ctx.candidates + ctx.regressions + replay + ctx.holdout
        try:
            rows = compare(ctx, verifier, cases, target)
            repeat = compare(ctx, verifier, cases, target)
        except Problem:
            promote_to_regression(ctx)
            raise
        require(rows == repeat, "validation", "Unstable grades. Replay the same frozen task and submissions.")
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
            promote_to_regression(ctx)
        return report
