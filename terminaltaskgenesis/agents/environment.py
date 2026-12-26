"""Materialize and smoke-test the exact starting environment, including any intended fault."""

import re

from .. import runtime
from ..core import Problem, digest, nonempty, require, save, shell_script, write_files
from .planning import runtime_outputs
from .prompts import CREATE


def unplanned(ctx, value):
    plan = ctx.plan["environment_plan"]
    name = value.strip() if nonempty(value) else ""
    path = name.removeprefix("/app/").removeprefix("./")
    if path in plan["files"]:
        correction = f"{path} is already planned. Write its complete starting contents from the description."
    elif path in ctx.plan["task_specification"]["artifacts"]:
        correction = f"{path} is a deliverable. Leave it absent until the solver creates it."
    elif path in runtime_outputs(ctx.plan["task_specification"], plan):
        correction = f"{path} is a runtime output. Leave its creation to the submitted program."
    elif name in plan["dependencies"]:
        correction = f"{name} is already planned. Provide it in the base image or install it before COPY."
    else:
        # Only escalate a specific missing input or a stated dependency gap. Prose describing
        # several files or asking for an image tag is not a new planning requirement.
        token = rf"(?<![\w./+-]){re.escape(path)}(?![\w/+-]|\.\w)"
        single = re.fullmatch(r"[\w.+-]+(?:/[\w.+-]+)*", path)
        if (
            single
            and path not in ctx.artifacts
            and re.search(token, ctx.instruction)
            and not any(re.search(token, dep) for dep in plan["dependencies"])
        ):
            return Problem("planning", f"Missing input or dependency: {path}")
        # A tool may explicitly require an omitted runtime even if it isn't named in the instruction.
        if re.search(
            r"\b(?:requires?|needs?)\b.*\b(?:omitted|missing|unlisted) (?:dependency|runtime|tool)\b",
            name,
            re.I,
        ):
            return Problem("planning", f"Missing input or dependency: {name}")
        correction = (
            "The report does not identify a single plan gap. Create every listed file from its "
            "description, provide the planned dependencies and choose the versioned base image yourself."
        )
    return Problem(
        "environment",
        f"Incorrect unplanned report ({name}). {correction} Return the complete workspace. "
        "Report only one exact name if a required item is genuinely absent from the plan.",
    )


class EnvAgent:
    def run(self, ctx) -> None:
        """Build the planned text files and image, run smoke, then invalidate prior evidence."""
        env_plan = ctx.plan["environment_plan"]
        work = ctx.ask(
            "environment",
            CREATE,
            instruction=ctx.instruction,
            environment_plan=env_plan,
            materials=ctx.idea["materials"],
            feedback=ctx.repair_reason,
        )
        if "unplanned" in work:
            raise unplanned(ctx, work["unplanned"])
        files = work["files"]
        require(isinstance(files, dict), "environment", "Expected a map from planned paths to text")
        require(
            set(files) == set(env_plan["files"])
            and all(isinstance(s, str) for s in files.values()),
            "environment",
            f"Missing or unexpected files: {set(files) ^ set(env_plan['files'])}",
        )
        require(
            nonempty(work["base_image"])
            and re.fullmatch(r"[\w./:@-]+", work["base_image"])
            and shell_script(work["smoke"])
            and isinstance(work["install"], str)
            and "\x00" not in work["install"],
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
        ctx.reset_submissions()
        ctx.initial = ctx.grader = None

    @staticmethod
    def smoke(ctx, image):
        result = runtime.execute(ctx, image, ctx.workspace["smoke"], "smoke")
        require(result.code == 0, "environment", "Initial-state check failed: " + result.output)
