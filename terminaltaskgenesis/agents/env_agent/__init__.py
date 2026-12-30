"""Build and smoke-test the starting workspace from the public instruction alone."""

import json
from pathlib import Path, PurePosixPath
import re
import shlex
import subprocess

from ...harness import runtime
from ...harness.core import (
    InfrastructureError, Problem, ReferenceProblem, digest, relative, require, save, write_files,
)
from .prompts import CREATE


def generation_scope(instruction):
    """Only the runner writes files with fixed content, including empty strings."""
    entries = instruction["initial_state"].items()
    return {
        "files": [p for p, item in entries if item["type"] == "file" and "content" not in item],
        "directories": [p for p, item in entries if item["type"] == "directory"],
    }


def _tree(entries):
    """Include implicit parent directories in a path-to-type map."""
    tree = {PurePosixPath(path): kind for path, kind in entries.items()}
    for path in list(tree):
        for parent in path.parents:
            if parent.parts and tree.setdefault(parent, "directory") != "directory":
                raise ReferenceProblem("environment", ["files", str(parent)], "file",
                                       f"directory containing /app/{path}")
    return tree


def _startup(instruction):
    """Only an explicitly supplied item or an implicit parent may exist at both times."""
    initial = _tree({path: entry["type"] for path, entry in instruction["initial_state"].items()})
    outputs = instruction["deliverables"].keys() | instruction["runtime_outputs"].keys()
    absent = {PurePosixPath(path) for path in outputs} - initial.keys()
    return initial, absent


def validate_workspace(work, instruction):
    """Check path roles and merge fixed inputs into a schema-validated reply."""
    files, directories = work["files"], work.get("directories", [])
    starters = instruction["initial_state"]
    fixed = {p: item["content"] for p, item in starters.items() if "content" in item}
    declared = generation_scope(instruction)["directories"]
    roots = set(map(PurePosixPath, declared))
    initial, absent = _startup(instruction)

    for field, values in (("files", files), ("directories", directories)):
        for index, path in enumerate(values):
            location = [field, path if field == "files" else index]
            try:
                name = PurePosixPath(relative(path))
            except ValueError as exc:
                raise ReferenceProblem("environment", location, path, "canonical path relative to /app") from exc
            if path in fixed:
                raise ReferenceProblem("environment", location, path, "omit files supplied by initial_state.content")
            if field == "directories" and path in files:
                raise ReferenceProblem("environment", location, path, "a directory distinct from every file")
            # Implicit parent directories do not authorize arbitrary siblings.
            if (name in absent or not absent.isdisjoint(name.parents)
                    or (name not in initial and roots.isdisjoint(name.parents))):
                raise ReferenceProblem("environment", location, path,
                                       "a declared starter or member of an initial_state directory, "
                                       "excluding new deliverables and runtime outputs")

    merged = {**fixed, **files}
    actual = _tree({**dict.fromkeys([*declared, *directories], "directory"), **dict.fromkeys(merged, "file")})
    for path, kind in initial.items():
        if actual.get(path) != kind:
            field = ["files", str(path)] if kind == "file" else ["directories"]
            raise ReferenceProblem("environment", field, actual.get(path, "absent"), f"{kind} at /app/{path}")
    directories = sorted(str(path) for path, kind in actual.items() if kind == "directory")
    return {**work, "files": merged, "directories": directories, "runtime_outputs": instruction["runtime_outputs"]}


def _startup_checks(instruction):
    """Confirm the actual image contents before the generated smoke script can change them."""
    initial, absent = _startup(instruction)
    tests = {"file": "-f", "directory": "-d", "absent": "! -e"}
    lines = []
    for path, kind in sorted((initial | dict.fromkeys(absent, "absent")).items()):
        arg = shlex.quote(f"./{path}")
        error = shlex.quote(f"Expected {kind} at /app/{path} at startup")
        lines.append(f"test ! -L {arg} && test {tests[kind]} {arg} || {{ echo {error} >&2; exit 1; }}")
    return lines


def dockerfile(workspace, private=False, artifacts=(), verifier_setup=""):
    install = workspace["install"].strip()
    recipe = [f"FROM {workspace['base_image']}", "WORKDIR /app"]
    if install:
        recipe.append("RUN " + json.dumps(["/bin/sh", "-ec", install]))
    if private:
        if verifier_setup:
            recipe.append(verifier_setup.rstrip())
        # Harbor uploads each declared path into an existing parent directory.
        parents = {str((Path("/app") / relative(path)).parent) for path in artifacts}
        if parents - {"/app"}:
            recipe.append("RUN " + json.dumps(["mkdir", "-p", *sorted(parents - {"/app"})]))
    # Empty directories can disappear when a task is exported through Git.
    # Keep verifier inputs private until test.sh stages a fresh copy for each check.
    root = Path("/tests/inputs" if private else "/app")
    directories = [str(root / relative(path)) for path in workspace.get("directories", [])]
    if directories or (private and not workspace["files"]):
        recipe.append("RUN " + json.dumps(["mkdir", "-p", *(directories or [str(root)])]))
    if private or workspace["files"]:
        recipe.append("COPY . /tests/" if private else "COPY workspace/ /app/")
    return "\n".join(recipe) + "\n"


def write_environment(env, work):
    """Materialize the validated tree and its build recipe before Docker validation."""
    root = env / "workspace"
    write_files(root, work["files"])
    for directory in work["directories"]:
        (root / directory).mkdir(parents=True, exist_ok=True)
    (env / "Dockerfile").write_text(dockerfile(work))
    baseline = digest(root)
    save(
        env.parent / "manifest.json",
        {
            "image": work["base_image"],
            "install": work["install"],
            "materials": list(work["files"]),
            "directories": work["directories"],
            "runtime_outputs": work["runtime_outputs"],
            "baseline": baseline,
            "smoke": work["smoke"],
        },
    )
    return baseline


def diagnostic(phase, error, root):
    """Only a local setup diagnostic can be sent back to this agent."""
    message = str(error)
    if isinstance(error, subprocess.TimeoutExpired):
        message = f"Timed out after {error.timeout} seconds"
    for path in (root.resolve(), root.absolute()):
        message = message.replace(str(path), "<run>")
    message = re.sub(r"(?i)(?:bearer\s+|sk-|(?:token|password|api_key)=)[^\s]+", "[redacted]", message)
    return f"{phase} failed: {message[-3000:]}"


class EnvAgent:
    def run(self, ctx) -> None:
        from ...protocols.schemas import InvalidResponse

        env = ctx.folder / "environment"
        manifest = ctx.folder / "manifest.json"
        instruction = ctx.plan["task_instruction"]
        scope = generation_scope(instruction)
        previous = None
        feedback = ctx.feedback.get("feedback") if ctx.feedback.get("target") == "environment" else None
        for retry in (False, True):
            phase = "response"
            try:
                reply = ctx.ask(
                    "environment", CREATE, instruction=instruction, scope=scope, previous=previous, feedback=feedback
                )
                phase = "workspace"
                work = validate_workspace(reply, instruction)
                baseline = write_environment(env, work)
                ctx.environment, ctx.workspace, ctx.image = env, work, ""
                phase = "build"
                image = runtime.build(ctx, env, "setup-repair" if retry else "setup")
                phase = "smoke"
                self.smoke(ctx, image)
            except (InfrastructureError, OSError, subprocess.TimeoutExpired) as exc:
                raise InfrastructureError(diagnostic(phase, exc, ctx.root)) from exc
            except (InvalidResponse, Problem, RuntimeError) as exc:
                reason = diagnostic(phase, exc, ctx.root)
                if isinstance(exc, InvalidResponse):
                    reply, feedback = exc.value, exc.feedback
                elif phase == "workspace" and isinstance(exc, ReferenceProblem):
                    feedback = exc.feedback
                    ctx.reject("environment", reply, feedback)
                elif phase in ("build", "smoke"):
                    feedback = dict(
                        kind=phase,
                        field=["install" if phase == "build" else "smoke"],
                        actual=reason,
                        expected=("Build the base image and install dependencies successfully."
                                  if phase == "build" else "Verify the initial state and exit zero."),
                    )
                else:
                    raise
                ctx.event("environment_failure", phase=phase, reason=reason, feedback=feedback, retry=not retry)
                if retry:
                    raise Problem("environment", reason) from exc
                # Keep the failed build context out of the next attempt and the final task.
                if env.is_dir():
                    ctx.environment = env.rename(ctx.folder / "environment-failed")
                    if manifest.is_file():
                        manifest.rename(ctx.environment / "manifest.json")
                previous = reply
                continue
            ctx.image = image
            ctx.event("baseline", files=baseline, directories=work["directories"], image=image)
            ctx.reset_submissions()
            ctx.initial = ctx.grader = None
            return

    @staticmethod
    def smoke(ctx, image):
        checks = _startup_checks(ctx.plan["task_instruction"])
        script = "\n".join([*checks, ctx.workspace["smoke"]])
        result = runtime.execute(ctx, image, script, "smoke")
        require(result.code == 0, "environment", "Initial-state check failed: " + result.output)
