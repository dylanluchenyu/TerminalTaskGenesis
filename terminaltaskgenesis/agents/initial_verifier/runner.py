"""Private image entry point. Only the verifier image needs Harbor RewardKit."""

import json
import linecache
import os
import shutil
import sys
from contextvars import ContextVar
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

TESTS = Path(__file__).parent
INPUTS = TESTS / "inputs"
FIXTURES = TESTS / "fixtures"
LOGS = Path("/logs/verifier")


def limits_for(key):
    return json.loads((TESTS / "limits.json").read_text()).get(key)


def compare(limits, value):
    low, high = limits
    value = Decimal(str(value))
    return (
        value.is_finite()
        and (low is None or value >= Decimal(low))
        and (high is None or value <= Decimal(high))
    )


_observation = ContextVar("observation", default=None)


def run(workspace, script, *, inputs=(), outputs=(), stdin=b"", timeout_sec=80):
    """Only public inputs and the selected test case enter the unprivileged worker."""
    import rewardkit as rk

    files = list(workspace.iterdir())
    if inputs:
        # Resolve only named fixture files. A bad reference is a checker error.
        fixtures = {p.relative_to(FIXTURES).as_posix(): p for p in FIXTURES.rglob("*") if p.is_file()}
        files.extend(fixtures[key] for key in inputs)
    worker = rk.Worker(env={"PATH": os.environ["PATH"]})
    # Worker creates a fresh, unpredictable scratch directory. Expose that same
    # tree at the public /app path, even if a program changes directory.
    with TemporaryDirectory(dir="/run") as tmp:
        os.chmod(tmp, 0o1733)
        link = Path(tmp) / "case"
        app = Path("/app")
        app.symlink_to(link)
        try:
            result = worker.run(
                f'ln -s "$PWD" {link} || exit 125\n' + script,
                files=files,
                outputs=outputs,
                stdin=stdin,
                timeout_sec=timeout_sec,
            )
            if not link.is_symlink():
                raise rk.WorkerSetupError("Worker could not expose its case at /app")
            observation = _observation.get()
            if observation is not None:
                observation["last_worker"] = dict(
                    command=script, exit_code=result.returncode,
                    stdout=result.stdout[:2048].decode(errors="replace"), stderr=result.stderr[:2048],
                    outputs={key: len(data) for key, data in result.files.items()},
                )
            return result
        finally:
            app.unlink()


def evaluate(workspace, fn, rule, binding=None):
    """Record the registered criterion ID privately before RewardKit wraps an exception."""
    try:
        limits = limits_for(rule)
        observation = {}
        token = _observation.set(observation)
        previous = sys.getprofile()

        def returned(frame, event, value):
            if event == "return" and frame.f_code is fn.__code__ and (value is False or value is None):
                observation["line"] = frame.f_lineno

        try:
            sys.setprofile(returned)
            result = _evaluate(workspace, fn, limits, binding)
        finally:
            sys.setprofile(previous)
            _observation.reset(token)
        if result is False:
            # Report the actual exit site in the compiled predicate, without inferring intent.
            line = observation.get("line")
            if line:
                lines = linecache.getlines(fn.__code__.co_filename)
                observation["return_context"] = "".join(lines[max(fn.__code__.co_firstlineno - 1, line - 3):line])
            return {"score": False, "reasoning": json.dumps(observation)}
        return result
    except Exception:
        (LOGS / "checker-error.json").write_text(json.dumps({"failed_rule": rule}))
        raise


class InvalidOutput(Exception):
    """Submitted data failed the published format."""


_reader = ContextVar("runtime_output_reader")


def output(result):
    """The bound reader is also available inside module-level verifier helpers."""
    return _reader.get()(result)


def _structured(case, fn, binding, numeric):
    from jsonschema import Draft202012Validator

    path, runtime, schema = binding
    validator = Draft202012Validator(schema)

    def parse(raw):
        if raw is None:
            raise InvalidOutput(f"Missing {path}")
        try:
            value = json.loads(raw.decode("utf-8"), parse_constant=invalid_constant)
        except ValueError as exc:
            raise InvalidOutput(f"Invalid JSON in {path}: {exc}") from exc
        error = next(validator.iter_errors(value), None)
        if error:
            raise InvalidOutput(f"{path} {error.json_path}: {error.message}")
        return value

    def invalid_constant(value):
        raise ValueError(f"Non-JSON constant {value}")

    if not runtime:
        file = case / path
        return fn(case, parse(file.read_bytes() if file.is_file() else None))

    observed = False

    def read(result):
        nonlocal observed
        value = parse(result.files.get(path))
        observed = True
        return value

    token = _reader.set(read)
    try:
        value = fn(case)
    finally:
        _reader.reset(token)
    passed = value is not None if numeric else value is True
    if passed and not observed:
        raise RuntimeError(f"Missing runtime observation for {path}")
    return value


def _evaluate(workspace, fn, limits, binding):
    """A custom check can prepare a test case without changing the handoff."""
    import rewardkit as rk

    with TemporaryDirectory() as tmp:
        case = shutil.copytree(workspace, Path(tmp) / "case")
        try:
            value = _structured(case, fn, binding, limits is not None) if binding else fn(case)
        except (rk.WorkerError, InvalidOutput) as exc:
            return {"score": False, "reasoning": str(exc)}
    if limits is None:
        if type(value) is not bool:
            raise TypeError("A nonnumeric check must return a bool")
        return value
    if value is None:
        return False
    return {"score": compare(limits, value), "reasoning": f"Measured {value}"}


def main():
    if sys.argv[1] == "--boundary":
        return int(not compare(limits_for(sys.argv[2]), sys.argv[3]))

    import rewardkit as rk

    # -I excludes uploaded modules and Python environment overrides.
    sys.path.insert(0, str(TESTS))
    rk.run(
        TESTS / "criteria",
        workspace=Path(sys.argv[1]),
        output=LOGS / "reward.json",
        max_concurrent_programmatic=1,
    )
    return 0


if __name__ == "__main__":
    try:
        status = main()
    except Exception:
        # Exit 1 is reserved for an out-of-bounds probe.
        import traceback

        traceback.print_exc()
        status = 2
    sys.exit(status)
