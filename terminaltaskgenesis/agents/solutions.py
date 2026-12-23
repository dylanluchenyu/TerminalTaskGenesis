"""Execute blind solutions, vote, then execute and vote on edits of accepted parents."""

from .. import runtime
from ..core import FAIL, PASS, UNKNOWN, Problem, Submission, digest, nonempty, require, save
from .prompts import CASES, SOLVE
from .voting import review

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


def fully_labeled(case):
    # A single counterexample can settle the verdict while another rule remains unknown.
    return case.status != UNKNOWN and UNKNOWN not in case.expected.values()


def label(ctx, name, script, result, folder, role, image=None, **details):
    candidate = Submission(
        name,
        script,
        folder,
        {},
        digest(folder),
        result.code,
        role,
        output=result.output,
        artifact_dir=str(folder.relative_to(ctx.root)),
        **details,
    )
    candidate.vote = review(ctx, candidate, result, public(ctx), image or ctx.image)
    candidate.expected = (
        dict.fromkeys(ctx.rules, UNKNOWN) if candidate.vote["questions"] else dict(candidate.vote["rules"])
    )
    if role == "mutation" and candidate.valid:
        candidate.role = "alternative"
        ctx.event("equivalent", name=name, rule=candidate.rule, parent=candidate.parent)
    save(folder.parent / "submission.json", candidate.evidence())
    ctx.event(
        "submission",
        name=name,
        role=candidate.role,
        **details,
        expected=candidate.expected,
        exit_code=result.code,
        artifacts=str(folder.relative_to(ctx.root)),
    )
    if candidate.vote.get("questions"):
        raise Problem(
            "planning", f"Clarify the public instruction for {name}: " + " ".join(candidate.vote["questions"])
        )
    if role in ("nop", "replay") and not fully_labeled(candidate):
        disputed = candidate.vote["disputed"]
        reason = f"unresolved rules {disputed}" if disputed else "no consistent whole-submission majority"
        raise Problem(
            "solutions", f"Inconclusive vote on {name}: {reason}. Review the observations and retry."
        )
    return candidate


def execute_edits(ctx, parent, targets, split, image):
    edits = ctx.ask(
        "cases", CASES, **public(ctx), parent=parent.script, targets=targets, split=split, round=ctx.attempt
    )["cases"]
    require(isinstance(edits, dict), "solutions", "Expected edits by public requirement")
    for rule in targets:
        if rule not in edits:
            continue
        edit = edits[rule]
        name = f"{split}-{ctx.attempt}-mutation-{rule}"
        require(
            nonempty(edit["edit"]) and nonempty(edit["description"]), "solutions", f"Empty edit for {name}"
        )
        # The subshell keeps cwd changes and exit in the parent from swallowing the edit.
        script = f"(\n{parent.script}\n)\n{edit['edit']}\n"
        result, folder = execute_script(ctx, name, script, image)
        yield name, script, result, folder, rule, edit, parent


def covers_target(case, parents):
    parent = parents.get(case.parent)
    return (
        case.role == "mutation"
        and parent is not None
        and case.exit_code == 0
        and bool(case.outputs)
        and case.outputs != parent.outputs
        and case.status == FAIL
        and fully_labeled(case)
        and case.expected[case.rule] == FAIL
    )


def generate_cases(ctx, split, image=None):
    """Keep completed reviews. Each pipeline retry requests only outstanding targets."""
    held = split == "held"
    cases = ctx.holdout if held else ctx.candidates
    parents = ctx.valid_solutions
    by_name = {p.name: p for p in parents}
    pending = set(ctx.rules) - {c.rule for c in cases if covers_target(c, by_name)}
    if not held and ctx.extra_target:
        pending.add(ctx.extra_target)

    assignments = {}
    for index, rule in enumerate(ctx.rules):
        if rule in pending:
            parent_index = (index + ctx.attempt + int(held)) % len(parents)
            assignments.setdefault(parent_index, []).append(rule)
    executed = []
    for index, targets in assignments.items():
        executed.extend(execute_edits(ctx, parents[index], targets, split, image))

    for name, script, result, folder, rule, edit, parent in executed:
        case = label(
            ctx,
            name,
            script,
            result,
            folder,
            "mutation",
            image=image,
            split=split,
            parent=parent.name,
            rule=rule,
            description=edit["description"],
            edit=edit["edit"],
        )
        if held:
            repeated = any(
                case.script.strip() == old.script.strip() or case.outputs == old.outputs
                for old in ctx.candidates + ctx.seen_holdouts
            )
            ctx.seen_holdouts.append(case)
            if repeated or not fully_labeled(case):
                continue
        cases.append(case)
        if covers_target(case, by_name):
            pending.discard(rule)
            if not held and rule == ctx.extra_target:
                ctx.extra_target = ""
    ctx.event(
        "case_set",
        split=split,
        parents={parents[i].name: keys for i, keys in assignments.items()},
        pending=sorted(pending),
    )
    require(
        not pending,
        "validation" if held else "solutions",
        f"Missing independently confirmed {split} violations for {sorted(pending)}",
    )


def execute_trials(ctx, count):
    """Finish the independent attempts before any judge sees this round's work."""
    offset = ctx.attempt * ctx.solutions
    active = {}
    for index in range(offset, offset + count):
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


def finalize(ctx):
    groups = {"positive": [], "negative": [], "uncertain": [], "controls": []}
    for case in ctx.candidates:
        group = (
            "controls"
            if case.role == "nop"
            else {PASS: "positive", FAIL: "negative", UNKNOWN: "uncertain"}[case.status]
        )
        groups[group].append(case.evidence())
    save(ctx.folder / "labeled_submissions.json", groups)
    ctx.development = tuple(c for c in ctx.candidates if fully_labeled(c))
    ctx.event("labeled_submissions", counts={key: len(items) for key, items in groups.items()})


class SolutionAgents:
    def run(self, ctx):
        ctx.development = ()
        trials = [c for c in ctx.candidates if c.role == "solution"]
        needed = max(ctx.solutions - len(trials), 2 - len(ctx.valid_solutions))
        for name, script, result, folder, strategy in execute_trials(ctx, needed):
            case = label(ctx, name, script, result, folder, "solution", description=strategy)
            trials.append(case)
            ctx.candidates.append(case)
        ctx.event(
            "solution_set",
            requested=ctx.solutions,
            distinct=len(trials),
            correct=[c.name for c in ctx.valid_solutions],
            incorrect=[c.name for c in trials if c.status == FAIL],
            uncertain=[c.name for c in trials if c.status == UNKNOWN],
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
                "The starting state already satisfies all public requirements",
            )
            ctx.candidates.append(nop)
        generate_cases(ctx, "dev")
        finalize(ctx)
