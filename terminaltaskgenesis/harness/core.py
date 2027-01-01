"""Data passed between stages. Only explicit fields cross a model boundary."""

from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
from threading import Lock

from ..agents._prompt import CORRECTION
from ..llm.model import MODEL_REQUESTS

STAGES = ("research", "planning", "environment", "verifier", "solutions", "refinement", "judge")


EVENT_CONTEXT = ContextVar("event_context", default={})
TRACE_FILES = ContextVar("trace_files", default=None)


def trace_path(path):
    """Track only the model records written by this worker, when requested."""
    files = TRACE_FILES.get()
    if files is not None:
        files.append(path)
    return path


PASS, FAIL, UNKNOWN = "PASS", "FAIL", "UNKNOWN"


def verdict(labels):
    if FAIL in labels.values():
        return FAIL
    if labels and all(value == PASS for value in labels.values()):
        return PASS
    return UNKNOWN


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


class InfrastructureError(RuntimeError):
    """A model transport or execution host failed before returning usable evidence."""


class Problem(Exception):
    def __init__(self, target, message, *, evaluation=None, feedback=None, criterion_ids=None):
        self.target = target
        self.feedback = feedback
        self.evaluation = evaluation
        self.criterion_ids = criterion_ids
        super().__init__(message)


class ReferenceProblem(Problem):
    """A typed field refers to an incompatible or undeclared object."""

    def __init__(self, target, field, actual, expected, options=()):
        feedback = dict(kind="reference", field=list(field), actual=actual, expected=expected)
        if options:
            feedback["options"] = list(options)
        super().__init__(target, f"{'.'.join(map(str, field))}: {expected}, got {actual!r}", feedback=feedback)


def require(condition, target, reason):
    if not condition:
        raise Problem(target, reason)


def save(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def relative(name):
    if not nonempty(name) or "\x00" in name:
        raise ValueError(f"Expected a relative workspace path, got {name!r}")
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
    parent: str = ""
    rule: str = ""
    description: str = ""
    edit: str = ""
    judge_results: list = field(default_factory=list)
    steps: list = field(default_factory=list)
    output: str = ""
    artifact_dir: str = ""
    precheck: dict | None = None
    attributes: dict = field(init=False)

    def __post_init__(self):
        self.attributes = artifact_attributes(self.artifacts)

    def same_outputs(self, other) -> bool:
        return self.outputs == other.outputs and self.attributes == other.attributes

    def unchanged(self) -> bool:
        return digest(self.artifacts) == self.outputs and artifact_attributes(self.artifacts) == self.attributes

    @property
    def status(self):
        return FAIL if self.precheck else verdict(self.expected)

    @property
    def valid(self):
        return self.status == PASS

    def evidence(self):
        """Local evidence IDs resolve within a single reviewer, qualified IDs across the run."""
        directory = Path(self.artifact_dir).parent
        manifest = {k: dict(v, **({"sha256": self.outputs[k]} if k in self.outputs else {}))
                    for k, v in self.attributes.items()}
        ids = [f"{self.name}/execution"]
        for record in self.judge_results:
            scope = record["scope"]
            ids.append(f"{scope}/replay")
            ids.extend(f"{scope}/{item['id']}" for item in record["experiments"])
        return dict(
            solution_id=self.name, origin=self.role, parent_id=self.parent or None,
            target_criterion_id=self.rule or None, script=self.script, artifacts=manifest,
            execution=dict(exit_code=self.exit_code, output=self.output, steps=self.steps,
                           artifact_dir=self.artifact_dir, script_path=str(directory / "solve.sh")),
            evidence_path=str(directory / "submission.json"), evidence_ids=ids,
            judge_results=self.judge_results,
            criterion_labels=self.expected, label=self.status,
            **(dict(precheck=self.precheck) if self.precheck else {}),
            **(dict(edit=self.edit, description=self.description) if self.edit else {}),
        )


@dataclass
class Suite:
    files: dict
    image: str
    folder: Path


@dataclass(frozen=True)
class ResearchConfig:
    max_rounds: int = 3
    max_materials: int = 18
    top_k: int = 5
    ideas_n: int = 3
    embedding_model: str = ""
    similarity_threshold: float = 0.72

    def __post_init__(self):
        if type(self.similarity_threshold) not in (int, float) or not 0 <= self.similarity_threshold <= 1:
            raise ValueError("Use a cosine similarity threshold from 0 to 1")
        limits = (self.max_rounds, self.max_materials, self.top_k, self.ideas_n)
        if not all(type(x) is int and x > 0 for x in limits) or self.ideas_n < 2:
            raise ValueError("Use positive research limits and at least two candidate ideas")


@dataclass
class Run:
    root: Path
    topic: str
    model: object
    runtime: object
    sources: list = field(default_factory=list)
    solutions: int = 4
    steps: int = 5
    attempt: int = 0
    stage: str = "research"
    history: list = field(default_factory=list)
    _event_lock: Lock = field(default_factory=Lock, init=False, repr=False)
    feedback: dict = field(default_factory=dict)
    archived: list = field(default_factory=list)

    task_start: int = 0
    stage_sources: dict = field(default_factory=dict)
    remaining_retries: int = 3
    refinement_history: list = field(default_factory=list)
    refinement_probes: list = field(default_factory=list)

    # Research history belongs to this run, including its failed attempts.
    research: ResearchConfig = field(default_factory=ResearchConfig)
    queries: list = field(default_factory=list)
    material_bank: dict = field(default_factory=dict)
    idea_history: list = field(default_factory=list)

    # Public specification, workspace and private grading evidence.
    idea: dict = field(default_factory=dict)
    plan: dict = field(default_factory=dict)
    proposed_plan: dict = field(default_factory=dict)
    instruction: str = ""
    workspace: dict = field(default_factory=dict)
    environment: Path = None
    image: str = ""
    initial: Suite = None
    grader: Suite = None
    candidates: list = field(default_factory=list)
    collection: tuple = ()
    collection_path: Path = None
    mutations_per_criterion: int = 3
    solution_progress: dict = field(default_factory=dict)
    frozen: Path = None
    fingerprint: dict = field(default_factory=dict)
    verifier_syntax_retries: int = 2
    refinement_rounds: int = 5

    def __post_init__(self):
        if any(type(n) is not int or n < 1 for n in (self.solutions, self.steps, self.mutations_per_criterion)):
            raise ValueError("Use positive solution, step and mutation counts")
        if type(self.verifier_syntax_retries) is not int or self.verifier_syntax_retries < 0:
            raise ValueError("verifier_syntax_retries must be a nonnegative integer")
        if type(self.refinement_rounds) is not int or not 0 <= self.refinement_rounds <= 5:
            raise ValueError("refinement_rounds must be an integer from 0 to 5")

    @property
    def folder(self):
        return self.root / f"attempt-{self.attempt:02d}"

    @property
    def criteria(self):
        return self.plan["task_instruction"]["success_criteria"]

    @property
    def deliverables(self):
        return self.plan["task_instruction"]["deliverables"]

    @property
    def rules(self):
        return list(self.criteria)

    @property
    def artifacts(self):
        """Transfer each declared subtree once, keeping member paths in the instruction."""
        paths = self.deliverables
        return [p for p in paths if not any(str(parent) in paths for parent in PurePosixPath(p).parents)]

    def reset_submissions(self):
        self.candidates.clear()
        self.collection = ()
        self.collection_path = None
        self.solution_progress.clear()

    @property
    def valid_solutions(self):
        return [c for c in self.candidates if c.role == "original" and c.valid and c.exit_code == 0
                and all(r["replay"]["exit_code"] == 0 for r in c.judge_results)
                and all(c.attributes.get(k, {}).get("type") == v["type"] for k, v in self.deliverables.items())]

    @property
    def repair_reason(self):
        if self.feedback.get("target") == self.stage:
            return self.feedback.get("feedback", self.feedback.get("reason"))

    def event(self, action, **data):
        with self._event_lock:
            item = dict(
                seq=len(self.history) + 1,
                at=datetime.now(timezone.utc).isoformat(),
                attempt=self.attempt,
                stage=self.stage,
                action=action,
                **{**EVENT_CONTEXT.get(), **data},
            )
            self.history.append(item)
            with (self.root / "trajectory.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
            return item["seq"]

    def reject(self, role, value, feedback):
        """One event ID per attempt, including simultaneous workers of the same role."""
        diagnostic = feedback if TRACE_FILES.get() is None else dict(kind=feedback["kind"], field=feedback["field"])
        seq = self.event("invalid_response", role=role, feedback=diagnostic)
        if self.folder.is_dir():
            save(trace_path(self.folder / f"rejected-{seq}.json"), value)

    def ask(self, role: str, prompt: str, **inputs) -> dict:
        """Request one role-specific JSON object. A routing request excludes normal results."""
        from ..protocols.inputs import CORRECTABLE, SOLUTION_INPUTS, validate_inputs
        from ..agents.sol_agent.schema import check_reply
        from ..protocols.return_format import return_format
        from ..protocols.schemas import InvalidResponse, response_schema, validate

        # Replay a protocol diagnostic only to its author, never across blind reviewers.
        if self.attempt and role in ("search", "material_score", "research", "planning", "verifier"):
            diagnostic = next((e for e in reversed(self.history[self.task_start:])
                               if e["attempt"] == self.attempt - 1 and e["action"] == "invalid_response"
                               and e["stage"] == self.stage and e["role"] == role
                               and e["feedback"]["kind"] == "format"), None)
            if diagnostic and not isinstance(inputs.get("feedback"), dict):
                inputs["feedback"] = diagnostic["feedback"]
        validate_inputs(role, inputs)
        private = role == "judge" and "experiments" in inputs
        trace = not private and (EVENT_CONTEXT.get() or (role in ("refinement", "judge") and self.folder.is_dir()))
        seq = None if private else self.event("request", role=role, inputs=sorted(inputs))
        if trace:
            save(trace_path(self.folder / f"request-{seq}.json"), inputs)
        verifier = role in ("verifier", "verifier_repair")
        inputs = deepcopy(inputs)
        contract = response_schema(role, inputs)
        base_prompt = prompt
        if "correction" in inputs:
            prompt += CORRECTION
        raw_path = None
        if verifier and self.folder.is_dir():
            index = sum(e["action"] == "request" and e["attempt"] == self.attempt
                        and e.get("role") == "verifier_repair" for e in self.history)
            raw_path = self.folder / f"verifier-response-{index:02d}.json"
        # Built-in transports encode the schema before rendering. Other callables
        # see and return the native JSON representation.
        structured = getattr(self.model, "structured", False) is True
        kwargs = {}
        if structured:
            if raw_path is None and not private and self.folder.is_dir():
                raw_path = trace_path(self.folder / f"response-{seq}.json")
            kwargs = dict(contract=contract, raw_path=raw_path)
        else:
            prompt += "\n\n" + return_format(contract)
        try:
            if getattr(self.model, "request_gate", None) is MODEL_REQUESTS:
                result = self.model(role, prompt, inputs, **kwargs)
            else:
                with MODEL_REQUESTS.slot():
                    result = self.model(role, prompt, inputs, **kwargs)
            if not structured:
                if raw_path is not None and isinstance(result, dict) and ("missing" in result or "needs_planning" in result):
                    save(raw_path, result)
                validate(contract, result)
            if role in SOLUTION_INPUTS:
                check_reply(role, inputs, result)
            elif role == "refinement":
                from ..agents.evaluation_refinement.schema import check_reply as check_refinement
                check_refinement(inputs, result)
            elif role == "judge" and "run" in result:
                from ..agents.sol_agent.schema import check_probe
                for index, cmd in enumerate(result["run"]):
                    check_probe(inputs["task_instruction"], cmd, result, index)
        except InvalidResponse as exc:
            rejected = exc.value
            if raw_path is not None and not structured:
                save(raw_path, rejected)
            if (role == "planning" and not isinstance(inputs.get("feedback"), dict)
                    and isinstance(rejected, dict) and "task_instruction" in rejected):
                self.proposed_plan = rejected
                if self.folder.is_dir():
                    save(self.folder / "plan.json", rejected)
            if not private:
                self.reject(role, rejected, exc.feedback)
            if role in CORRECTABLE and "correction" not in inputs:
                return self.ask(role, base_prompt, **inputs, correction=dict(previous=rejected, error=exc.feedback))
            reason = f"{role} protocol violation at {exc}"
            raise InvalidResponse(reason, rejected, exc.feedback) from exc
        if trace:
            save(trace_path(self.folder / f"answer-{seq}.json"), result)
        if not private:
            self.event("response", role=role, fields=sorted(result), request_id=seq)
        if "needs_research" in result:
            feedback = result["needs_research"]
            raise Problem("research", feedback["issue"], feedback=feedback)
        if "needs_planning" in result:
            reason = result["needs_planning"]
            if role in ("verifier", "refinement"):
                reason = " ".join(f"{x['criterion']}: {x['issue']} {x['impact']}" for x in reason)
            self.event("ambiguity", role=role, target="planning", reason=reason, feedback=result)
            raise Problem("planning", reason)
        if "missing" in result:
            reason = result["missing"]
            if role in SOLUTION_INPUTS:
                raise ValueError(reason)
            raise Problem(self.stage, reason)
        return result
