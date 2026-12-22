"""Materialize and smoke-test the exact starting environment, including any intended fault."""

import re

from .. import runtime
from ..core import require, save, write_files

CREATE = """Construct the actual workspace for this plan. Return
{"base_image":"public Linux image with /bin/sh, pin a version or digest",
"install":"noninteractive POSIX shell build commands or empty string",
"files":{"relative/path":"complete original text contents"},
"smoke":"POSIX shell script that verifies dependencies, materials and documented initial state"}.
Install the tools needed for execution and checking. Install runs at image build before COPY.
Supply exactly the listed materials, including a working reproducer if promised. For an intended
fault, the smoke script must verify it exists and return zero only when confirmed. Use relative
paths from /app. No solutions, private tests or external runtime downloads in the workspace."""


class EnvAgent:
    def run(self, ctx):
        work = ctx.ask("environment", CREATE, plan=ctx.plan, evidence=ctx.idea, feedback=ctx.repair_reason)
        env_plan = ctx.plan["environment_plan"]
        files = work["files"]
        require(
            set(files) == set(env_plan["files"]),
            "environment",
            f"Missing or unexpected files: {set(files) ^ set(env_plan['files'])}",
        )
        require(
            re.fullmatch(r"[\w./:@-]+", work["base_image"]) and work["smoke"].strip(),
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
            "smoke": work["smoke"],
        }
        save(ctx.folder / "manifest.json", manifest)
        ctx.image = runtime.build(ctx, env, "setup")
        self.smoke(ctx, ctx.image)
        # Replacing the workspace invalidates all cached submissions and probes.
        ctx.candidates.clear()
        ctx.regressions.clear()
        ctx.holdout.clear()
        ctx.audit = ctx.initial = ctx.grader = None

    @staticmethod
    def smoke(ctx, image):
        result = runtime.execute(ctx, image, ctx.workspace["smoke"], "smoke")
        require(result.code == 0, "environment", "Initial-state check failed: " + result.output)
