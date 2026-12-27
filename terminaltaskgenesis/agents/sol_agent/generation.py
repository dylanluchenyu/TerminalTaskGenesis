"""Independent terminal turns and clean replay. See README for upstream sources."""

from concurrent.futures import ThreadPoolExecutor

from ...harness import runtime
from ...harness.core import EVENT_CONTEXT, InfrastructureError, Submission, digest, nonempty, require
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


def execute_script(ctx, name, script, image=None, *, trial=None):
    require(shell_script(script), "solutions", "Expected a nonempty POSIX sh script without NUL")
    folder = ctx.folder / name
    if (folder / "solve.sh").exists():
        folder = folder / f"retry-{ctx.event('execution_retry', name=name)}"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "solve.sh").write_text(script)
    destination = folder / "artifacts"
    result = runtime.execute(ctx, image or ctx.image, script, name, candidate=trial or name,
                             capture=destination, outputs=ctx.artifacts)
    return result, destination


def submission(ctx, name, script, result, folder, role, **details):
    return Submission(name, script, folder, {}, digest(folder), result.code, role,
                      output=result.output, artifact_dir=str(folder.relative_to(ctx.root)), **details)


def attempt(ctx, name):
    """Adapt the mini-SWE-agent query/action/observation loop to full-script turns."""
    observations, steps = [], []
    for remaining in range(ctx.steps, 0, -1):
        answer = ctx.ask("solution", SOLVE, **public(ctx), remaining=remaining, observations=observations)
        script = answer["script"]
        step = f"{name}/step-{len(steps) + 1}"
        result, folder = execute_script(ctx, step, script, trial=name)
        observation = dict(script=script, exit_code=result.code, output=result.output)
        steps.append(dict(**observation, done=answer["done"], artifact_dir=str(folder.relative_to(ctx.root))))
        ctx.event("step", **steps[-1])
        if remaining == 1 or (answer["done"] and not result.code):
            return submission(ctx, name, script, result, folder, "original", steps=steps)
        observations.append(observation)


def originals(ctx, number):
    names = [f"original-{number}-{i + 1}" for i in range(ctx.solutions)]
    return parallel(ctx, "solution", [(name, {}, (ctx, name)) for name in names], attempt)
