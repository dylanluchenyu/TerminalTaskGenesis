"""Execute blind solutions, vote, then execute and vote on edits of accepted parents."""

import shutil
from concurrent.futures import ThreadPoolExecutor

from .. import runtime
from ..core import (
    FAIL, PASS, UNKNOWN, Problem, Submission, UnsupportedSnapshot, digest, nonempty, require, save, shell_script,
)
from ..model import MODEL_REQUESTS
from .prompts import CASES, SOLVE
from .voting import REVIEW_ERRORS, finish_review, submit_review

STRATEGIES = (
    "direct implementation",
    "independent algorithm",
    "decompose and verify each step",
    "use existing command line tools",
    "construct from invariants",
    "minimal change",
)


def public(ctx):
    """Return only the public instruction and workspace inputs shared with solvers and judges."""
    return dict(
        instruction=ctx.instruction,
        files=ctx.workspace["files"],
        dependencies=ctx.plan["environment_plan"]["dependencies"],
        base_image=ctx.workspace["base_image"],
    )


def execute_script(ctx, name, script, image=None):
    """Run one POSIX sh script in a clean workspace and return (result, artifact directory)."""
    require(shell_script(script), "solutions", "Expected a nonempty POSIX sh script without NUL")
    folder = ctx.folder / name
    folder.mkdir(parents=True, exist_ok=True)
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
    """Review a single control, recheck or replay using the same scheduling path."""
    (case,) = label_batch(ctx, [(name, script, result, folder, details)], role, image)
    return case


def label_batch(ctx, items, role, image=None):
    """Review independent submissions together. Only the caller commits cases, in input order."""
    image = image or ctx.image
    panels = []
    errors = {}
    # Two full panels can overlap. The shared request and Docker limits apply to each seat.
    with ThreadPoolExecutor(max_workers=6) as pool:
        for index, (name, script, result, folder, details) in enumerate(items):
            try:
                candidate = Submission(
                    name, script, folder, {}, digest(folder), result.code, role,
                    output=result.output, artifact_dir=str(folder.relative_to(ctx.root)), **details,
                )
                panel = submit_review(pool, ctx, candidate, public(ctx), image)
                panels.append((index, candidate, details, panel))
            except REVIEW_ERRORS as exc:
                errors[index] = exc
        for index, candidate, details, panel in panels:
            try:
                candidate.vote = finish_review(ctx, candidate, image, *panel)
                record_label(ctx, candidate, details)
            except (Problem, *REVIEW_ERRORS) as exc:
                errors[index] = exc
                continue
            yield candidate
    # Preserve successful siblings before routing the first failure in submission order.
    if errors:
        raise errors[min(errors)]


def record_label(ctx, candidate, details):
    name, role = candidate.name, candidate.role
    candidate.expected = (
        dict.fromkeys(ctx.rules, UNKNOWN) if candidate.vote["questions"] else dict(candidate.vote["rules"])
    )
    if role == "mutation" and candidate.valid:
        candidate.role = "alternative"
        ctx.event("equivalent", name=name, rule=candidate.rule, parent=candidate.parent)
    save(candidate.artifacts.parent / "submission.json", candidate.evidence())
    ctx.event(
        "submission",
        name=name,
        role=candidate.role,
        **details,
        expected=candidate.expected,
        exit_code=candidate.exit_code,
        artifacts=candidate.artifact_dir,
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


def execute_edits(ctx, parents, assignments, split, image):
    """Validate all targets grouped by parent index, then yield one execution per edit."""
    prepared = []
    for index, targets in assignments.items():
        parent = parents[index]
        edits = ctx.ask(
            "cases", CASES, **public(ctx), parent=parent.script, targets=targets, split=split, round=ctx.attempt
        )["cases"]
        require(
            isinstance(edits, dict) and set(edits) == set(targets),
            "solutions",
            f"Expected exactly one mutation for each requested target {targets}",
        )
        for rule in targets:
            edit = edits[rule]
            require(
                isinstance(edit, dict)
                and set(edit) == {"edit", "description"}
                and shell_script(edit["edit"])
                and nonempty(edit["description"]),
                "solutions",
                f"Expected a nonempty POSIX sh edit without NUL and a description for {rule}",
            )
            prepared.append((parent, rule, edit))
    for parent, rule, edit in prepared:
        name = f"{split}-{ctx.attempt}-mutation-{rule}"
        # The subshell keeps cwd changes and exit in the parent from swallowing the edit.
        script = f"(\n{parent.script}\n)\n{edit['edit']}\n"
        try:
            result, folder = execute_script(ctx, name, script, image)
        except UnsupportedSnapshot as exc:
            ctx.event(
                "mutation_unavailable", name=name, split=split, parent=parent.name, rule=rule, reason=str(exc)
            )
            continue
        yield name, script, result, folder, rule, edit, parent


def covers_target(case, parents):
    parent = parents.get(case.parent)
    return (
        case.role == "mutation"
        and parent is not None
        and case.exit_code == 0
        and bool(case.outputs or case.attributes)
        and not case.same_outputs(parent)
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
    executed = list(execute_edits(ctx, parents, assignments, split, image))

    items = [
        (name, script, result, folder, dict(
            split=split, parent=parent.name, rule=rule, description=edit["description"], edit=edit["edit"]
        ))
        for name, script, result, folder, rule, edit, parent in executed
    ]
    for case in label_batch(ctx, items, "mutation", image):
        rule = case.rule
        if held:
            repeated = any(
                case.script.strip() == old.script.strip() or case.same_outputs(old)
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
    """Finish count blind attempts, then yield (name, script, result, folder, strategy) per distinct trial."""
    offset = ctx.attempt * ctx.solutions
    active = {}
    for index in range(offset, offset + count):
        name = f"trial-{ctx.attempt}-{index - offset + 1}"
        strategy = STRATEGIES[index % len(STRATEGIES)]
        active[index] = (name, strategy, [])
        ctx.event("trial", trial=name, approach=strategy)

    finished = {}
    with ThreadPoolExecutor(max_workers=MODEL_REQUESTS.max_in_flight) as pool:
        for remaining in range(ctx.steps, 0, -1):
            # Finish this blind generation round before executing or sharing any feedback.
            calls = {
                index: pool.submit(
                    ctx.ask, "solution", SOLVE, **public(ctx), approach=strategy,
                    trial=index + 1, remaining=remaining, observations=list(observations),
                )
                for index, (_, strategy, observations) in active.items()
            }
            proposals = {}
            for index, call in calls.items():
                try:
                    answer = call.result()
                    if not shell_script(answer["script"]) or type(answer["done"]) is not bool:
                        raise ValueError("A solution requires a nonempty POSIX sh script without NUL and boolean done")
                    proposals[index] = (answer["script"], answer["done"])
                except (KeyError, ValueError, RuntimeError, OSError) as exc:
                    ctx.event("trial_error", trial=active[index][0], reason=str(exc))

            executions = {
                index: pool.submit(execute_script, ctx, f"{name}/step-{len(observations) + 1}", proposals[index][0])
                for index, (name, _, observations) in active.items() if index in proposals
            }
            pending = {}
            for index, execution in executions.items():
                name, strategy, observations = active[index]
                script, done = proposals[index]
                try:
                    result, folder = execution.result()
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


def recheck_submission(ctx):
    """Use a fresh blind panel on the same captured work, once per disputed submission."""
    name, key = ctx.review_request
    require(name not in ctx.reviewed, "solutions", f"Unresolved recheck of {name} for {key}")
    cases = ctx.candidates if any(c.name == name for c in ctx.candidates) else ctx.regressions
    index = next(i for i, case in enumerate(cases) if case.name == name)
    old = cases[index]
    require(old.unchanged(), "solutions", f"Changed submission {name}")
    folder = ctx.folder / "recheck" / name
    copy = shutil.copytree(old.artifacts, folder / "artifacts")
    (folder / "solve.sh").write_text(old.script)
    ctx.reviewed.add(name)
    ctx.event("recheck", name=name, rule=key, original=old.artifact_dir, outputs=old.outputs)
    fresh = label(
        ctx, name, old.script, runtime.Result(old.exit_code, old.output), copy, old.role,
        split=old.split, parent=old.parent, rule=old.rule, description=old.description, edit=old.edit,
    )
    require(fully_labeled(fresh), "solutions", f"Inconclusive recheck of {name} for {key}")
    require(old.role != "nop" or fresh.status == FAIL, "planning", "Rechecked no-op passed")
    cases[index] = fresh
    ctx.review_request = ()


class SolutionAgents:
    def run(self, ctx) -> None:
        """Execute and independently label original work and targeted edits for ctx.development."""
        ctx.development = ()
        rechecking = bool(ctx.review_request)
        if rechecking:
            recheck_submission(ctx)
        trials = [c for c in ctx.candidates if c.role == "solution"]
        needed = max(ctx.solutions - len(trials), 2 - len(ctx.valid_solutions))
        # An explicit return for more independent solutions cannot reuse an unchanged set.
        fresh_required = bool(ctx.feedback.get("fresh_solution") and not rechecking and not ctx.extra_target)
        if fresh_required:
            needed = max(1, needed)
        items = [
            (name, script, result, folder, dict(description=strategy))
            for name, script, result, folder, strategy in execute_trials(ctx, needed)
        ]
        for case in label_batch(ctx, items, "solution"):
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
        if fresh_required:
            require(
                any(c.valid and c.name.startswith(f"trial-{ctx.attempt}-") for c in trials),
                "solutions",
                "No new independently confirmed solution on retry",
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
