"""Private image entry point. Only the verifier image needs Harbor RewardKit."""

import json
from hashlib import sha256
import linecache
import os
import shlex
import shutil
import subprocess
import sys
import traceback
from collections.abc import Mapping
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType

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


_current_rule = ContextVar("current_rule")
_cases = {}
_worker_results = {}
_submitted = {}
_runtime_schemas = {}


@dataclass(frozen=True)
class _Result:
    returncode: int
    stdout: bytes
    stderr: str
    outputs: Mapping


class InvalidOutput(Exception):
    """Submitted data failed the published format."""


def _parse(raw, name, schema):
    from jsonschema import Draft202012Validator

    def invalid_constant(value):
        raise ValueError(value)

    try:
        value = json.loads(raw.decode("utf-8"), parse_constant=invalid_constant)
    except ValueError as exc:
        raise InvalidOutput(f"Invalid JSON in {name}: {exc}") from exc
    error = next(Draft202012Validator(schema).iter_errors(value), None)
    if error:
        raise InvalidOutput(f"{name} {error.json_path}: {error.message}")
    return value


def precheck(root: Path, deliverables: dict):
    """Check the raw handoff before any scoring or overlay of starting files."""
    for name, spec in deliverables.items():
        path = root / name
        if path.is_symlink():
            actual = "symlink"
        elif path.is_file():
            actual = "file"
        elif path.is_dir():
            actual = "directory"
        elif not path.exists():
            return dict(kind="missing", path=name, expected=spec["type"])
        else:
            actual = "other"
        if actual != spec["type"]:
            return dict(kind="type", path=name, expected=spec["type"], actual=actual)

    for name, spec in deliverables.items():
        if "output_schema" in spec:
            try:
                _parse((root / name).read_bytes(), name, spec["output_schema"])
            except InvalidOutput as exc:
                return dict(kind="output_schema", path=name, reason=str(exc))
    return None


def handoff(path, *, raw=False):
    """Read submitted files or members of a declared directory before any rerun."""
    name = Path(_relative(path))
    spec = _submitted.get(path)
    if spec is None and any(_submitted.get(str(parent), {}).get("type") == "directory" for parent in name.parents):
        spec = {"type": "file"}
    if not spec or spec["type"] != "file":
        raise ValueError(f"Undeclared submitted file: {path!r}")
    src = Path(sys.argv[2])
    for part in name.parts:
        src = src / part
        if src.is_symlink():
            raise InvalidOutput(f"Linked submitted path: {path}")
    if not src.is_file():
        raise InvalidOutput(f"Missing submitted file: {path}")
    data = src.read_bytes()
    return data if raw or "output_schema" not in spec else json.loads(data.decode("utf-8"))


def fixture(path):
    """Read a private expected value without exposing it to a submission."""
    return (FIXTURES / _current_rule.get() / _relative(path)).read_bytes()


class _Outputs(Mapping):
    """Immutable observations keyed by the task's logical artifact names."""

    def __init__(self, requested, files, schemas):
        self._requested = requested
        self._data = {}
        for key, ref in requested.items():
            path = ref.get("path", key)
            if path in files:
                raw = files[path]
                schema = schemas[key]
                value = raw if schema is None else _parse(raw, path, schema)
                self._data[key] = raw if ref.get("raw") else value

    def __iter__(self):
        return iter(self._data)

    def __len__(self):
        return len(self._data)

    def __contains__(self, key):
        if key not in self._requested:
            raise ValueError(f"Output not requested in this case: {key!r}")
        return key in self._data

    def __getitem__(self, key):
        if key not in self:
            raise InvalidOutput(f"Missing output: {self._requested[key].get('path', key)}")
        # Keep JSON dict/list types without allowing one read to mutate the next.
        return deepcopy(self._data[key])

    def get(self, key, default=None):
        return self[key] if key in self else default


def _relative(path):
    p = Path(path)
    if not p.parts or p.is_absolute() or ".." in p.parts or str(p) != path or "\x00" in path:
        raise ValueError(f"Expected a relative file path: {path!r}")
    return path


def _execute_case(workspace, case_id, case, observations):
    """Resolve each declared reference once. Only the worker runs the submission."""
    import rewardkit as rk

    staged, outputs = {}, {}

    def bind(arg):
        if isinstance(arg, str):
            return arg
        if "workspace" in arg:
            if "path" in arg:
                staged[arg["path"]] = (workspace / arg["workspace"], False)
            return arg["workspace"]
        if "fixture" in arg:
            name = arg["fixture"]
            path = arg.get("path", name)
            staged[path] = (FIXTURES / _current_rule.get() / name, arg.get("replace", False))
            return path
        key = arg["output"]
        outputs[key] = arg
        return arg.get("path", key)

    script = case["shell"] if "shell" in case else shlex.join(map(bind, case["argv"]))
    for ref in case.get("implicit_files", ()):
        bind(ref)
    paths = {key: ref.get("path", key) for key, ref in outputs.items()}
    stdin = case.get("stdin", "").encode()
    worker = rk.Worker(env={"PATH": os.environ["PATH"]})
    # Worker copies by basename. Stage nested fixture keys without changing the shared base.
    with TemporaryDirectory(dir="/run") as tmp:
        if staged:
            workspace = shutil.copytree(workspace, Path(tmp) / "staged")
            for name in case.get("reset_dirs", ()):
                dest = workspace / _relative(name)
                if dest.is_dir():
                    shutil.rmtree(dest)
            for name, (src, replace) in staged.items():
                dest = workspace / _relative(name)
                if dest.exists() and not replace:
                    raise ValueError(f"Case input conflicts with workspace: {name}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                if src.is_dir():
                    shutil.copytree(src, dest)
                else:
                    shutil.copyfile(src, dest)
        os.chmod(tmp, 0o1733)
        link = Path(tmp) / "case"
        app = Path("/app")
        app.symlink_to(link)
        try:
            result = worker.run(
                f'ln -s "$PWD" {link} || exit 125\n' + script,
                files=list(workspace.iterdir()),
                outputs=list(paths.values()),
                stdin=stdin,
                timeout_sec=case.get("timeout_sec", 80),
            )
            if not link.is_symlink():
                raise rk.WorkerSetupError("Worker could not expose its case at /app")
        finally:
            app.unlink()
    observations.append(dict(
        case_id=case_id, command=script, exit_code=result.returncode,
        stdout=result.stdout[:2048].decode(errors="replace"), stderr=result.stderr[:2048],
        outputs={key: len(data) for key, data in result.files.items()},
        inputs=list(staged), output_paths=paths, stdin=stdin[:2048].decode(errors="replace"),
        output_sha256={k: sha256(data).hexdigest() for k, data in result.files.items()},
    ))
    return _Result(result.returncode, result.stdout, result.stderr,
                   _Outputs(outputs, result.files, _runtime_schemas))


def evaluate(workspace, fn, rule):
    """Execute each case once, then give only the observations to the predicate."""
    token = _current_rule.set(rule)
    error = {"failed_rule": rule}
    try:
        import rewardkit as rk

        limits = limits_for(rule)
        workers, results, failures = [], {}, {}
        for case_id, case in _cases[rule].items():
            error["case_id"] = case_id
            try:
                results[case_id] = _execute_case(workspace, case_id, case, workers)
            except rk.WorkerSetupError:
                error["infrastructure"] = True
                raise
            except (rk.WorkerError, InvalidOutput) as exc:
                failures[case_id] = str(exc)
        error.pop("case_id", None)
        if workers:
            _worker_results[rule] = {"workers": workers}
        if failures:
            return {"score": False, "reasoning": json.dumps(failures)}
        try:
            return _predicate(fn, MappingProxyType(results), limits)
        except InvalidOutput as exc:
            return {"score": False, "reasoning": str(exc)}
    except Exception as exc:
        # No submitted data, trace text or exception messages in upstream diagnostics.
        lines = [line for frame, line in traceback.walk_tb(exc.__traceback__)
                 if frame.f_code.co_filename == str(TESTS / "criteria/checks.py")]
        error.update(error_type=type(exc).__name__, lineno=lines[-1] if lines else None)
        (LOGS / "checker-error.json").write_text(json.dumps(error))
        raise
    finally:
        _current_rule.reset(token)


def _predicate(fn, results, limits):
    """Retain the predicate's actual exit site when it rejects a submission."""
    line = None

    def returned(frame, event, value):
        nonlocal line
        if event == "return" and frame.f_code is fn.__code__ and (value is False or value is None):
            line = frame.f_lineno

    previous = sys.getprofile()
    try:
        sys.setprofile(returned)
        value = fn(results)
    finally:
        sys.setprofile(previous)

    if limits is None:
        if type(value) is not bool:
            raise TypeError("A nonnumeric check must return a bool")
        if value:
            return True
    elif value is not None:
        if type(value) not in (int, float, Decimal):
            raise TypeError("A numeric check must return int, float, Decimal or None")
        return {"score": compare(limits, value), "reasoning": f"Measured {value}"}
    lines = linecache.getlines(fn.__code__.co_filename)
    context = "".join(lines[max(fn.__code__.co_firstlineno - 1, line - 3):line])
    return {"score": False, "reasoning": json.dumps(dict(line=line, return_context=context))}


def main():
    if sys.argv[1] == "--boundary":
        return int(not compare(limits_for(sys.argv[2]), sys.argv[3]))

    if sys.argv[1] == "--syntax":
        for cases in json.loads((TESTS / "cases.json").read_text()).values():
            for case in cases.values():
                if "shell" in case:
                    subprocess.run(["/bin/sh", "-n"], input=case["shell"], text=True, check=True)
        return 0

    outputs = json.loads((TESTS / "outputs.json").read_text())
    deliverables = outputs["deliverables"]
    failure = precheck(Path(sys.argv[2]), deliverables)
    if failure:
        details = dict(precheck=failure, reward=dict(score=0.0, criteria=[]))
        (LOGS / "reward-details.json").write_text(json.dumps(details))
        (LOGS / "reward.json").write_text(json.dumps({"reward": 0.0}))
        return 0

    _submitted.update(deliverables)
    _runtime_schemas.update(outputs["runtime_schemas"])
    _cases.update(json.loads((TESTS / "cases.json").read_text()))

    import rewardkit as rk

    # -I excludes uploaded modules and Python environment overrides.
    sys.path.insert(0, str(TESTS))
    # Generated criteria import runner. Share this invocation's observation map.
    sys.modules["runner"] = sys.modules[__name__]
    rk.run(
        TESTS / "criteria",
        workspace=Path(sys.argv[1]),
        output=LOGS / "reward.json",
        max_concurrent_programmatic=1,
    )
    if _worker_results:
        # Preserve the native RewardKit scores and keep execution separate from reasoning.
        path = LOGS / "reward-details.json"
        details = json.loads(path.read_text())
        details["observations"] = _worker_results
        path.write_text(json.dumps(details))
    return 0


if __name__ == "__main__":
    try:
        status = main()
    except Exception:
        # Exit 1 is reserved for an out-of-bounds probe.
        traceback.print_exc()
        status = 2
    sys.exit(status)
