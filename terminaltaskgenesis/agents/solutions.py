"""Execute blind solutions, vote, then execute and vote on edits of accepted parents."""

from .. import runtime
from ..core import FAIL, UNKNOWN, Problem, Submission, digest, nonempty, require, save
from .evidence import collect, require_resolved
from .prompts import CASES, SOLVE
from .voting import review

CASE_ROLES = ("mutation", "boundary_pass", "boundary_fail")

STRATEGIES = (
    "direct implementation",
    "independent algorithm",
    "decompose and verify each step",
    "use existing command line tools",
    "construct from invariants",
    "minimal change",
)


def public(ctx):
    return dict(
        instruction=ctx.instruction,
        files=ctx.workspace["files"],
        dependencies=ctx.plan["environment_plan"]["dependencies"],
        base_image=ctx.workspace["base_image"],
    )


def execute_script(ctx, name, script, image=None):
    folder = ctx.folder / name
    folder.mkdir(parents=True, exist_ok=True)
    require(script.strip(), "solutions", "Empty candidate command")
    (folder / "solve.sh").write_text(script)
    destination = folder / "artifacts"
    result = runtime.execute(
        ctx, image or ctx.image, script, name, capture=destination, outputs=ctx.artifacts
    )
    return result, destination


def label(ctx, name, script, result, folder, role, **details):
    observations = collect(ctx, folder, name)
    expected = {k: v["status"] for k, v in observations.items()}
    candidate = Submission(
        name,
        script,
        folder,
        expected,
        digest(folder),
        result.code,
        role,
        observations=observations,
        **details,
    )
    # Controls and clean replays only remeasure the previously agreed contract.
    if role not in ("nop", "replay") and UNKNOWN not in expected.values():
        candidate.vote = review(ctx, candidate, result, public(ctx))
        candidate.expected = dict(candidate.vote["rules"])
        for rule in candidate.vote["disputed"]:
            candidate.expected[rule] = UNKNOWN
    save(folder.parent / "submission.json", candidate.evidence())
    ctx.event(
        "submission",
        name=name,
        role=role,
        **details,
        expected=candidate.expected,
        observations=observations,
        exit_code=result.code,
        artifacts=str(folder.relative_to(ctx.root)),
    )
    require_resolved(ctx, candidate)
    if candidate.vote.get("status") == UNKNOWN:
        disputed = candidate.vote["disputed"]
        reason = f"unresolved rules {disputed}" if disputed else "no consistent whole-submission majority"
        raise Problem(
            "solutions", f"Inconclusive vote on {name}: {reason}. Review the observations and retry."
        )
    return candidate


def execute_edits(ctx, parent, split, image):
    edits = ctx.ask(
        "cases",
        CASES,
        **public(ctx),
        parent=parent.script,
        criteria=ctx.criteria,
        boundaries={key: item["boundary"] for key, item in ctx.rubric.items()} if split == "dev" else None,
        split=split,
        round=ctx.attempt,
        feedback=ctx.repair_reason if split == "dev" else None,
    )["cases"]
    require(
        isinstance(edits, dict) and set(edits) == set(ctx.rules),
        "solutions",
        "Missing cases for a rubric rule",
    )
    executed = []
    for rule in ctx.rules:
        require(set(edits[rule]) == set(CASE_ROLES), "solutions", f"Incomplete cases for {rule}")
        for role in CASE_ROLES:
            edit = edits[rule][role]
            name = f"{split}-{ctx.attempt}-{role}-{rule}"
            require(
                nonempty(edit["edit"]) and nonempty(edit["description"]),
                "solutions",
                f"Empty edit for {name}",
            )
            # The subshell keeps cwd changes and exit in the parent from swallowing the edit.
            script = f"(\n{parent.script}\n)\n{edit['edit']}\n"
            result, folder = execute_script(ctx, name, script, image)
            executed.append((name, script, result, folder, role, rule, edit))
    return executed


def generate_cases(ctx, split, image=None):
    parent = ctx.valid_solutions[0 if split == "dev" else 1]
    executed = execute_edits(ctx, parent, split, image)
    cases = []
    for name, script, result, folder, role, rule, edit in executed:
        case = label(
            ctx,
            name,
            script,
            result,
            folder,
            role,
            split=split,
            parent=parent.name,
            rule=rule,
            description=edit["description"],
            edit=edit["edit"],
        )
        if role != "boundary_pass" and result.code == 0 and case.valid:
            ctx.event("equivalent", name=name, rule=rule, parent=parent.name)
            if split == "dev" and case.outputs != parent.outputs:
                case.role = "alternative"
                save(folder.parent / "submission.json", case.evidence())
                ctx.candidates.append(case)
            raise Problem(
                "solutions", f"{name} preserves all requirements. Generate a real violation of {rule}."
            )
        if role == "boundary_pass":
            matches = case.valid
        else:
            matches = (
                case.outputs
                and case.outputs != parent.outputs
                and not any(c.rule == rule and not c.valid and c.outputs == case.outputs for c in cases)
                and case.expected[rule] == FAIL
            )
        require(
            result.code == 0 and matches,
            "solutions",
            f"{name} needs a distinct targeted violation or a passing edge confirmed by vote and measurement",
        )
        cases.append(case)
    ctx.event(
        "case_set",
        split=split,
        parent=parent.name,
        correct=[c.name for c in cases if c.valid],
        incorrect=[c.name for c in cases if not c.valid],
    )
    return cases


def execute_trials(ctx):
    """Finish the independent attempts before any judge sees this round's work."""
    offset = ctx.attempt * ctx.solutions
    active = {}
    for index in range(offset, offset + ctx.solutions):
        name = f"trial-{ctx.attempt}-{index - offset + 1}"
        strategy = STRATEGIES[index % len(STRATEGIES)]
        active[index] = (name, strategy, [])
        ctx.event("trial", trial=name, approach=strategy)

    finished = {}
    for remaining in range(ctx.steps, 0, -1):
        # Generate the whole round before executing it. Only unfinished attempts get another turn.
        proposals = {}
        for index, (name, strategy, observations) in active.items():
            try:
                answer = ctx.ask(
                    "solution",
                    SOLVE,
                    **public(ctx),
                    approach=strategy,
                    trial=index + 1,
                    remaining=remaining,
                    observations=list(observations),
                )
                if not nonempty(answer["script"]) or type(answer["done"]) is not bool:
                    raise ValueError("A solution requires a script and boolean done")
                proposals[index] = (answer["script"], answer["done"])
            except (KeyError, ValueError, RuntimeError, OSError) as exc:
                ctx.event("trial_error", trial=name, reason=str(exc))
        pending = {}
        for index, (script, done) in proposals.items():
            name, strategy, observations = active[index]
            try:
                result, folder = execute_script(ctx, f"{name}/step-{len(observations) + 1}", script)
            except (RuntimeError, OSError) as exc:
                ctx.event("trial_error", trial=name, reason=str(exc))
                continue
            if remaining == 1 or (done and not result.code):
                finished[index] = (name, script, result, folder, strategy)
            else:
                observations.append(dict(script=script, exit_code=result.code, output=result.output))
                pending[index] = active[index]
        active = pending
        if not active:
            break

    seen = {c.script.strip() for c in ctx.candidates if c.role == "solution"}
    for index in sorted(finished):
        name, script, *_ = finished[index]
        if script.strip() in seen:
            ctx.event("duplicate", trial=name)
            continue
        seen.add(script.strip())
        yield finished[index]


class SolutionAgents:
    def run(self, ctx):
        for name, script, result, folder, strategy in execute_trials(ctx):
            ctx.candidates.append(label(ctx, name, script, result, folder, "solution", description=strategy))
        trials = [c for c in ctx.candidates if c.role == "solution"]
        ctx.event(
            "solution_set",
            requested=ctx.solutions,
            distinct=len(trials),
            correct=[c.name for c in ctx.valid_solutions],
            incorrect=[c.name for c in trials if not c.valid],
        )
        require(
            len(trials) >= ctx.solutions,
            "solutions",
            f"Only {len(trials)} distinct submissions for {ctx.solutions} requested attempts",
        )
        require(
            len(ctx.valid_solutions) >= 2,
            "solutions",
            f"Only {len(ctx.valid_solutions)} distinct independently verified solutions",
        )
        if not any(c.role == "nop" for c in ctx.candidates):
            result, folder = execute_script(ctx, "nop", ":")
            nop = label(ctx, "nop", ":", result, folder, "nop")
            require(
                FAIL in nop.expected.values(),
                "planning",
                "The starting state already satisfies all audited requirements",
            )
            ctx.candidates.append(nop)
        ctx.candidates = [c for c in ctx.candidates if c.role not in CASE_ROLES]
        ctx.candidates.extend(generate_cases(ctx, "dev"))
