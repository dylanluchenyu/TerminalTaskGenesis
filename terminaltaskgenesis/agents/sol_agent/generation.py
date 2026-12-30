"""Independent terminal turns and clean replay. See README for upstream sources."""

from concurrent.futures import ThreadPoolExecutor

from ...harness import runtime
from ...harness.core import EVENT_CONTEXT, TRACE_FILES, InfrastructureError, Submission, digest, nonempty, require
from ...llm.model import MODEL_REQUESTS
from .prompts import SOLVE


def public(ctx):
    return dict(task_instruction=ctx.plan["task_instruction"],
                **{k: ctx.workspace[k] for k in ("files", "directories", "install", "base_image")})


def parallel(ctx, role, jobs, worker):
    """One bounded pool per batch. Only the coordinator writes the retry cache."""
    cache = ctx.solution_progress if ctx.stage == "solutions" else {}

    def invoke(name, details, args):
        token = EVENT_CONTEXT.set(dict(role=role, solution_id=name, **details))
        try:
            return worker(*args)
        except Exception as exc:
            ctx.event("worker_error", error=type(exc).__name__, reason=str(exc))
            raise
        finally:
            EVENT_CONTEXT.reset(token)

    errors = []
    keys = []
    with ThreadPoolExecutor(max_workers=MODEL_REQUESTS.max_in_flight) as pool:
        futures = {}
        for name, details, args in jobs:
            key = (role, name, *details.values())
            keys.append(key)
            if key not in cache:
                futures[key] = pool.submit(invoke, name, details, args)
        for key, future in futures.items():
            try:
                cache[key] = future.result()
            except Exception as exc:
                errors.append(exc)
    if errors:
        raise next((e for e in errors if isinstance(e, InfrastructureError)), errors[0])
    return [cache[key] for key in keys]


def shell_script(value):
    """Nonblank shell source, safe to pass as one process argument."""
    return nonempty(value) and "\x00" not in value


def execute_script(ctx, name, script, image=None):
    require(shell_script(script), "solutions", "Expected a nonempty POSIX sh script without NUL")
    folder = ctx.folder / name
    if (folder / "solve.sh").exists():
        folder = folder / f"retry-{ctx.event('execution_retry', name=name)}"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "solve.sh").write_text(script)
    destination = folder / "artifacts"
    result = runtime.execute(ctx, image or ctx.image, script, name, candidate=name,
                             capture=destination, outputs=ctx.artifacts)
    return result, destination


def submission(ctx, name, script, result, folder, role, **details):
    return Submission(name, script, folder, {}, digest(folder), result.code, role,
                      output=result.output, artifact_dir=str(folder.relative_to(ctx.root)), **details)


def attempt(ctx, name):
    """A turn starts clean. Keep detailed records only for a completed submission."""
    observations, steps, files = [], [], []
    token = TRACE_FILES.set(files)
    try:
        for remaining in range(ctx.steps, 0, -1):
            answer = ctx.ask("solution", SOLVE, **public(ctx), remaining=remaining, observations=observations)
            command = answer["shell_command"]
            folder = ctx.folder / name / f"step-{len(steps) + 1}"
            capture = folder / "artifacts" if answer["done"] else None
            result = ctx.runtime.execute(ctx.image, command, capture=capture, outputs=ctx.artifacts,
                                         capture_on_success=True)
            observation = dict(shell_command=command, exit_code=result.code, output=result.output)
            observations.append(observation)
            steps.append(dict(**observation, done=answer["done"]))
            if answer["done"] and result.code == 0:
                (folder / "solve.sh").write_text(command)
                steps[-1]["artifact_dir"] = str(capture.relative_to(ctx.root))
                for step in steps:
                    ctx.event("step", **step)
                return submission(ctx, name, command, result, capture, "original", steps=steps)
    finally:
        TRACE_FILES.reset(token)

    for path in files:
        path.unlink(missing_ok=True)
    ctx.event("generation_discarded", name=name, turns=ctx.steps)
    return None


def originals(ctx, number):
    names = [f"original-{number}-{i + 1}" for i in range(ctx.solutions)]
    results = parallel(ctx, "solution", [(name, {}, (ctx, name)) for name in names], attempt)
    return [case for case in results if case is not None]
