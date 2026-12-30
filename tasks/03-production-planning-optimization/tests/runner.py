"""Private image entry point. Only the verifier image needs Harbor RewardKit."""

import json
from hashlib import sha256
import linecache
import os
import shlex
import shutil
import sys
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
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


_scope = ContextVar("verifier_scope")
_worker_results = {}
_submitted = {}
_runtime_schemas = {}


@dataclass(frozen=True)
class Fixture:
    path: str


@dataclass(frozen=True)
class Output:
    artifact: str
    path: str | None = None
    raw: bool = False

    def __post_init__(self):
        if self.path is None:
            object.__setattr__(self, "path", self.artifact)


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
    """Read an original submitted file, even after a check edits its workspace."""
    if path not in _submitted:
        raise ValueError(f"Undeclared submitted file: {path!r}")
    data = (Path(sys.argv[2]) / path).read_bytes()
    return data if raw or _submitted[path] is None else json.loads(data.decode("utf-8"))


class _Outputs(Mapping):
    """Membership checks allow an output to be absent in a particular scenario."""

    def __init__(self, requested, files, schemas):
        self._requested = requested
        self._data = {}
        for ref in requested:
            if ref.path in files:
                raw = files[ref.path]
                schema = schemas.get(ref.artifact)
                value = raw if schema is None else _parse(raw, ref.path, schema)
                self._data[ref] = raw if ref.raw else value

    def __iter__(self):
        return iter(self._data)

    def __len__(self):
        return len(self._data)

    def __contains__(self, ref):
        if ref not in self._requested:
            raise ValueError(f"Output not requested in this run: {ref!r}")
        return ref in self._data

    def __getitem__(self, ref):
        if ref not in self:
            raise InvalidOutput(f"Missing output: {ref.path}")
        return self._data[ref]


def _relative(path):
    p = Path(path)
    if not p.parts or p.is_absolute() or ".." in p.parts or str(p) != path or "\x00" in path:
        raise ValueError(f"Expected a relative file path: {path!r}")
    return path


def run(workspace, argv, *, implicit_files=(), stdin=b"", timeout_sec=80):
    """Resolve explicit references once per isolated Worker invocation."""
    import rewardkit as rk

    if not isinstance(argv, (list, tuple)) or not argv:
        raise ValueError("Expected a nonempty argument list")
    observation = _scope.get()
    fixtures, outputs, paths = {}, set(), {}
    if any(not isinstance(ref, (Fixture, Output)) or ref in argv for ref in implicit_files):
        raise ValueError("implicit_files must contain only references absent from argv")
    for ref in (*argv, *implicit_files):
        if isinstance(ref, str):
            continue
        if isinstance(ref, Fixture):
            name = _relative(ref.path)
            src = FIXTURES / name
            if not src.is_file():
                raise ValueError(f"Unknown fixture: {name}")
            fixtures[name] = src
        elif isinstance(ref, Output):
            name = _relative(ref.artifact)
            path = _relative(ref.path)
            if name not in _runtime_schemas or type(ref.raw) is not bool:
                raise ValueError(f"Invalid output reference: {ref!r}")
            if paths.setdefault(name, path) != path:
                raise ValueError(f"Conflicting paths for {name}")
            outputs.add(ref)
        else:
            raise TypeError(f"Invalid execution argument: {ref!r}")
    if len(set(paths.values())) != len(paths):
        raise ValueError("Distinct artifacts cannot share an output path")
    script = shlex.join(arg if isinstance(arg, str) else arg.path for arg in argv)
    worker = rk.Worker(env={"PATH": os.environ["PATH"]})
    # Worker copies each source by basename. Stage only selected fixture keys,
    # preserving subdirectories without mutating the check's workspace.
    with TemporaryDirectory(dir="/run") as tmp:
        if fixtures:
            workspace = shutil.copytree(workspace, Path(tmp) / "staged")
            for name, src in fixtures.items():
                dest = workspace / name
                if dest.exists():
                    raise ValueError(f"Fixture conflicts with workspace: {name}")
                dest.parent.mkdir(parents=True, exist_ok=True)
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
                timeout_sec=timeout_sec,
            )
            if not link.is_symlink():
                raise rk.WorkerSetupError("Worker could not expose its case at /app")
            observation["last_worker"] = dict(
                command=script, exit_code=result.returncode,
                stdout=result.stdout[:2048].decode(errors="replace"), stderr=result.stderr[:2048],
                outputs={key: len(data) for key, data in result.files.items()},
            )
            observation.setdefault("workers", []).append(dict(
                **observation["last_worker"], inputs=list(fixtures), output_paths=paths,
                stdin=stdin[:2048].decode(errors="replace"),
                output_sha256={k: sha256(data).hexdigest() for k, data in result.files.items()},
            ))
            return _Result(result.returncode, result.stdout, result.stderr,
                           _Outputs(outputs, result.files, _runtime_schemas))
        finally:
            app.unlink()


def evaluate(workspace, fn, rule):
    """Keep observations local to this criterion, even when several runs share a helper."""
    error = {"failed_rule": rule}
    try:
        limits = limits_for(rule)
        import rewardkit as rk

        observation = {}
        token = _scope.set(observation)
        previous = sys.getprofile()

        def returned(frame, event, value):
            if event == "return" and frame.f_code is fn.__code__ and (value is False or value is None):
                observation["line"] = frame.f_lineno

        try:
            sys.setprofile(returned)
            result = _evaluate(workspace, fn, limits)
        except rk.WorkerSetupError:
            error["infrastructure"] = True
            raise
        finally:
            sys.setprofile(previous)
            _scope.reset(token)
        if "workers" in observation:
            _worker_results[rule] = {"workers": observation.pop("workers")}
        if result is False:
            # Report the actual exit site in the compiled predicate, without inferring intent.
            line = observation.get("line")
            if line:
                lines = linecache.getlines(fn.__code__.co_filename)
                observation["return_context"] = "".join(lines[max(fn.__code__.co_firstlineno - 1, line - 3):line])
            return {"score": False, "reasoning": json.dumps(observation)}
        return result
    except Exception:
        (LOGS / "checker-error.json").write_text(json.dumps(error))
        raise


def _evaluate(workspace, fn, limits):
    """A custom check can prepare a test case without changing the handoff."""
    import rewardkit as rk

    with TemporaryDirectory() as tmp:
        case = shutil.copytree(workspace, Path(tmp) / "case")
        try:
            value = fn(case)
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

    outputs = json.loads((TESTS / "outputs.json").read_text())
    deliverables = outputs["deliverables"]
    failure = precheck(Path(sys.argv[2]), deliverables)
    if failure:
        details = dict(precheck=failure, reward=dict(score=0.0, criteria=[]))
        (LOGS / "reward-details.json").write_text(json.dumps(details))
        (LOGS / "reward.json").write_text(json.dumps({"reward": 0.0}))
        return 0

    _submitted.update({p: spec.get("output_schema") for p, spec in deliverables.items() if spec["type"] == "file"})
    _runtime_schemas.update(outputs["runtime_schemas"])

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
        import traceback

        traceback.print_exc()
        status = 2
    sys.exit(status)
