"""Materialize and smoke-test the exact starting environment, including any intended fault."""

import re

from .. import runtime
from ..core import Problem, digest, nonempty, require, save, write_files
from .prompts import CREATE


class EnvAgent:
    def run(self, ctx):
        env_plan = ctx.plan["environment_plan"]
        work = ctx.ask(
            "environment",
            CREATE,
            instruction=ctx.instruction,
            environment_plan=env_plan,
            materials=ctx.idea["materials"],
            feedback=ctx.repair_reason,
        )
        if nonempty(work.get("unplanned")):
            missing = work["unplanned"]
            planned = missing in env_plan["dependencies"] or missing in env_plan["files"]
            raise Problem("environment" if planned else "planning", f"Missing input or dependency: {missing}")
        files = work["files"]
        require(
            isinstance(files, dict)
            and set(files) == set(env_plan["files"])
            and all(isinstance(s, str) for s in files.values()),
            "environment",
            f"Missing or unexpected files: {set(files) ^ set(env_plan['files'])}",
        )
        require(
            re.fullmatch(r"[\w./:@-]+", work["base_image"])
            and nonempty(work["smoke"])
            and isinstance(work["install"], str),
            "environment",
            "Missing base image or startup checks",
        )
        env = ctx.folder / "environment"
        write_files(env / "workspace", files)
        (env / "Dockerfile").write_text(runtime.dockerfile(work))
        ctx.environment, ctx.workspace = env, work
        manifest = {
            "dependencies": env_plan["dependencies"],
            "image": work["base_image"],
            "install": work["install"],
            "materials": list(files),
            "baseline": digest(env / "workspace"),
            "smoke": work["smoke"],
        }
        save(ctx.folder / "manifest.json", manifest)
        ctx.image = runtime.build(ctx, env, "setup")
        self.smoke(ctx, ctx.image)
        ctx.event("baseline", files=manifest["baseline"], image=ctx.image)
        # Replacing the workspace invalidates all cached submissions and probes.
        ctx.candidates.clear()
        ctx.regressions.clear()
        ctx.holdout.clear()
        ctx.seen_holdouts.clear()
        ctx.audit = ctx.initial = ctx.grader = None

    @staticmethod
    def smoke(ctx, image):
        result = runtime.execute(ctx, image, ctx.workspace["smoke"], "smoke")
        require(result.code == 0, "environment", "Initial-state check failed: " + result.output)
