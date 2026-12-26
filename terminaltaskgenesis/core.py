"""Data passed between stages. Only explicit fields cross a model boundary."""

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
from threading import Lock

from .model import MODEL_REQUESTS

STAGES = ("research", "planning", "environment", "verifier", "solutions", "refinement", "validation", "judge")


PASS, FAIL, UNKNOWN = "PASS", "FAIL", "UNKNOWN"


# Required and optional fields for normal replies. Stages validate nested values against
# their actual inputs (public IDs, file paths and the experiments available to this judge).
REPLY_FIELDS = {
    "search": ({"query"}, {"documentation"}),
    "research": ({"task_idea", "materials", "initial_rubric"}, {"questions"}),
    "planning": ({"task_specification", "environment_plan", "refined_rubric"}, {"dropped"}),
    "environment": ({"base_image", "install", "files", "smoke"}, set()),
    "verifier": ({"checks"}, {"comparisons", "fixtures"}),
    "solution": ({"script", "done"}, set()),
    "cases": ({"cases"}, set()),
    "refinement": ({"checks"}, {"comparisons", "fixtures", "reasons", "rubric_updates"}),
    "judge": ({"issues"}, set()),
}



def verdict(labels):
    if FAIL in labels.values():
        return FAIL
    if labels and all(value == PASS for value in labels.values()):
        return PASS
    return UNKNOWN


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def shell_script(value):
    """Nonblank shell source, safe to pass as one process argument."""
    return nonempty(value) and "\x00" not in value


class Problem(Exception):
    def __init__(self, target, message):
        self.target = target
        super().__init__(message)


def require(condition, target, reason):
    if not condition:
        raise Problem(target, reason)


def save(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def relative(name):
    path = PurePosixPath(name)
    if not path.parts or path.is_absolute() or ".." in path.parts or str(path) != name:
        raise ValueError(f"Expected a relative workspace path, got {name!r}")
    return name


def write_files(root, files):
    root.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        path = root / relative(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


class UnsupportedSnapshot(ValueError):
    """A captured artifact cannot be safely represented in a snapshot."""


def digest(folder):
    hashes = {}
    for path in sorted(folder.rglob("*")):
        if path.is_symlink():
            raise UnsupportedSnapshot(f"Unexpected symlink in snapshot: {path.name}")
        if path.is_file():
            with path.open("rb") as f:
                h = sha256()
                for block in iter(lambda: f.read(65536), b""):
                    h.update(block)
            hashes[path.relative_to(folder).as_posix()] = h.hexdigest()
    return hashes


def artifact_attributes(folder: Path) -> dict:
    """Record file modes and directories that file-content hashes alone cannot represent."""
    return {
        path.relative_to(folder).as_posix(): {
            "type": "directory" if path.is_dir() else "file",
            "mode": oct(path.stat().st_mode & 0o777),
        }
        for path in sorted(folder.rglob("*"))
    }


@dataclass
class Submission:
    name: str
    script: str
    artifacts: Path
    expected: dict
    outputs: dict
    exit_code: int
    role: str
    split: str = "dev"
    parent: str = ""
    rule: str = ""
    description: str = ""
    edit: str = ""
    vote: dict = field(default_factory=dict)
    output: str = ""
    artifact_dir: str = ""
    attributes: dict = field(init=False)

    def __post_init__(self):
        self.attributes = artifact_attributes(self.artifacts)

    def same_outputs(self, other) -> bool:
        return self.outputs == other.outputs and self.attributes == other.attributes

    def unchanged(self) -> bool:
        return digest(self.artifacts) == self.outputs and artifact_attributes(self.artifacts) == self.attributes

    @property
    def status(self):
        return self.vote.get("status", UNKNOWN)

    @property
    def valid(self):
        return verdict(self.expected) == PASS and self.status == PASS

    def evidence(self):
        return dict(
            name=self.name,
            role=self.role,
            split=self.split,
            parent=self.parent,
            rule=self.rule,
            description=self.description,
            edit=self.edit,
            script=self.script,
            expected=self.expected,
            status=self.status,
            output=self.output,
            artifact_dir=self.artifact_dir,
            script_path=str(Path(self.artifact_dir).parent / "solve.sh"),
            evidence_path=str(Path(self.artifact_dir).parent / "submission.json"),
            vote=self.vote,
            outputs=self.outputs,
            attributes=self.attributes,
            exit_code=self.exit_code,
        )


@dataclass
class Suite:
    files: dict
    image: str
    folder: Path


@dataclass
class Run:
    root: Path
    topic: str
    model: object
    runtime: object
    sources: list = field(default_factory=list)
    solutions: int = 4
    steps: int = 3
    attempt: int = 0
    stage: str = "research"
    history: list = field(default_factory=list)
    _event_lock: Lock = field(default_factory=Lock, init=False, repr=False)
    feedback: dict = field(default_factory=dict)
    archived: list = field(default_factory=list)

    # Public specification, workspace and private grading evidence.
    idea: dict = field(default_factory=dict)
    plan: dict = field(default_factory=dict)
    proposed_plan: dict = field(default_factory=dict)
    final_rubric: dict = field(default_factory=dict)
    instruction: str = ""
    workspace: dict = field(default_factory=dict)
    environment: Path = None
    image: str = ""
    initial: Suite = None
    grader: Suite = None
    candidates: list = field(default_factory=list)
    development: tuple = ()
    extra_target: str = ""
    review_request: tuple = ()
    reviewed: set = field(default_factory=set)
    regressions: list = field(default_factory=list)
    holdout: list = field(default_factory=list)
    seen_holdouts: list = field(default_factory=list)
    frozen: Path = None
    fingerprint: dict = field(default_factory=dict)

    @property
    def folder(self):
        return self.root / f"attempt-{self.attempt:02d}"

    @property
    def requirements(self):
        return self.plan["task_specification"]["requirements"]

    @property
    def rules(self):
        return list(self.requirements)

    @property
    def draft(self):
        return self.plan["refined_rubric"]

    @property
    def rubric(self):
        return self.final_rubric or self.draft

    @property
    def artifacts(self):
        """Transfer each declared subtree once, keeping child requirements in the public plan."""
        paths = self.plan["task_specification"]["artifacts"]
        return [p for p in paths if not any(str(parent) in paths for parent in PurePosixPath(p).parents)]

    def reset_submissions(self):
        self.candidates.clear()
        self.development = ()
        self.extra_target = ""
        self.review_request = ()
        self.reviewed.clear()
        self.regressions.clear()
        self.holdout.clear()
        self.seen_holdouts.clear()

    @property
    def valid_solutions(self):
        return [c for c in self.candidates if c.role == "solution" and c.exit_code == 0 and c.valid]

    @property
    def repair_reason(self):
        return self.feedback.get("reason") if self.feedback.get("target") == self.stage else None

    def event(self, action, **data):
        with self._event_lock:
            item = dict(
                seq=len(self.history) + 1,
                at=datetime.now(timezone.utc).isoformat(),
                attempt=self.attempt,
                stage=self.stage,
                action=action,
                **data,
            )
            self.history.append(item)
            with (self.root / "trajectory.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")

    def ask(self, role: str, prompt: str, **inputs) -> dict:
        """Request one role-specific JSON object. A routing request excludes normal results."""
        self.event("request", role=role, inputs=sorted(inputs))
        if role in ("solution", "solution_judge"):
            inputs = deepcopy(inputs)
        # Transports with their own retry loop reserve the shared budget for each send.
        if getattr(self.model, "request_gate", None) is MODEL_REQUESTS:
            result = self.model(role, prompt, inputs)
        else:
            with MODEL_REQUESTS.slot():
                result = self.model(role, prompt, inputs)
        if not isinstance(result, dict):
            raise ValueError(f"{role} must return a JSON object")
        self.event("response", role=role, fields=sorted(result))
        # Validate the entire response before acting on any request to change stages.
        controls = {
            "missing": {role},
            "needs_planning": {"verifier", "solution", "solution_judge", "cases", "refinement"},
            "infeasible": {"research"},
            "unplanned": {"environment"},
            "need_evidence": {"refinement"},
        }
        for key in result.keys() & controls.keys():
            allowed = {key, "submission"} if key == "need_evidence" else {key}
            if role not in controls[key] or result.keys() - allowed or not nonempty(result[key]):
                raise ValueError(f"{role} must return a separate {key} request with a nonempty reason or ID")
        if not controls.keys() & result.keys():
            if role == "solution_judge":
                if set(result) not in ({"run"}, {"rules"}):
                    raise ValueError("solution_judge must return only run or only rules")
            else:
                required, optional = REPLY_FIELDS[role]
                missing = required - result.keys()
                extra = result.keys() - required - optional
                if missing or extra:
                    raise ValueError(f"{role} missing fields {sorted(missing)}, unexpected fields {sorted(extra)}")
        if "needs_planning" in result and role != "solution_judge":
            raise Problem("planning", result["needs_planning"])
        if "missing" in result:
            reason = result["missing"]
            target = {"cases": "solutions", "refinement": "planning"}.get(role, self.stage)
            if role in {"solution", "solution_judge", "judge"}:
                raise ValueError(reason)
            raise Problem(target, reason)
        return result
