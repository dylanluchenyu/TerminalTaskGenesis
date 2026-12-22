"""Blind terminal attempts followed by mutations and boundary cases of verified solutions."""

from .. import runtime
from ..core import Submission, digest, require, save
from .initial_verifier import grade

SOLVE = """Work in a fresh terminal on the supplied task. Use the assigned approach. You only
have the public starting workspace and your own command results. Return
{"script":"complete POSIX sh commands","done":false}. You may inspect the project, run tools,
edit files and check your work. Each turn starts clean in /app. When ready return done=true with
the full replayable script that creates the required deliverables from scratch. Do not use
network or private tests. Use relative paths. At the final turn submit the complete script."""

CASE_ROLES = ("mutation", "boundary_pass", "boundary_fail")

CASES = """Create test cases for EACH rule from the supplied independently verified parent solution.
Return {"cases":{"rule_id":{
"mutation":{"edit":"sh commands","description":"plausible specific mistake"},
"boundary_pass":{"edit":"sh commands","description":"why this edge is allowed"},
"boundary_fail":{"edit":"sh commands","description":"why the nearby edge violates the rule"}}}}.
Each edit runs separately at /app AFTER the parent has run in a clean workspace. Make a small
change to submitted artifacts only. Do not rewrite the whole solution, omit all outputs, or
simulate failure through exit status. Exit 0. Keep other rules satisfied where possible.
Make the two failing artifacts distinct. For an exact answer, a passing edge can reconstruct
the same bytes in another valid way. Use the boundary plan when supplied.
For dev use common mistakes. For held derive independent edge cases from the public rules,
using fresh, subtler edits and varying them by round.
You have no access to either grading implementation."""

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
    expected = grade(ctx, ctx.audit, folder, "audit/" + name)
    candidate = Submission(name, script, folder, expected, digest(folder), result.code, role, **details)
    save(folder.parent / "submission.json", candidate.evidence())
    ctx.event(
        "submission",
        name=name,
        role=role,
        **details,
        expected=expected,
        exit_code=result.code,
        artifacts=str(folder.relative_to(ctx.root)),
    )
    return candidate


def generate_cases(ctx, split, image=None):
    parent = ctx.valid_solutions[0 if split == "dev" else 1]
    edits = ctx.ask(
        "cases",
        CASES,
        **public(ctx),
        parent=parent.script,
        criteria=ctx.criteria,
        boundaries={key: item["boundary"] for key, item in ctx.rubric.items()} if split == "dev" else None,
        split=split,
        round=ctx.attempt,
        feedback=ctx.repair_reason,
    )["cases"]
    require(set(edits) == set(ctx.rules), "solutions", "Missing cases for a rubric rule")
    cases = []
    for rule in ctx.rules:
        require(set(edits[rule]) == set(CASE_ROLES), "solutions", f"Incomplete cases for {rule}")
        wrong_outputs = []
        for role in CASE_ROLES:
            edit = edits[rule][role]
            name = f"{split}-{ctx.attempt}-{role}-{rule}"
            require(
                edit["edit"].strip() and edit["description"].strip(), "solutions", f"Empty edit for {name}"
            )
            # The subshell keeps cwd changes and exit in the parent from swallowing the edit.
            script = f"(\n{parent.script}\n)\n{edit['edit']}\n"
            result, folder = execute_script(ctx, name, script, image)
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
            if role == "boundary_pass":
                matches = case.valid
            else:
                matches = (
                    case.outputs
                    and case.outputs != parent.outputs
                    and case.outputs not in wrong_outputs
                    and not case.expected[rule]
                )
                wrong_outputs.append(case.outputs)
            require(
                result.code == 0 and matches,
                "solutions",
                f"{name} must produce distinct targeted errors or a passing edge confirmed by audit",
            )
            cases.append(case)
    return cases


class SolutionAgents:
    def run(self, ctx):
        for n in range(ctx.solutions):
            index = ctx.attempt * ctx.solutions + n
            strategy = STRATEGIES[index % len(STRATEGIES)]
            name = f"trial-{ctx.attempt}-{n + 1}"
            ctx.event("trial", trial=name, approach=strategy)
            observations = []
            try:
                for turn in range(ctx.steps):
                    answer = ctx.ask(
                        "solution",
                        SOLVE,
                        **public(ctx),
                        approach=strategy,
                        trial=index + 1,
                        remaining=ctx.steps - turn,
                        observations=observations,
                    )
                    script = answer["script"]
                    step = f"{name}/step-{turn + 1}"
                    result, folder = execute_script(ctx, step, script)
                    observations.append(dict(script=script, exit_code=result.code, output=result.output))
                    if answer["done"] and not result.code:
                        break
                if any(c.script.strip() == script.strip() for c in ctx.candidates):
                    ctx.event("duplicate", trial=name)
                    continue
                ctx.candidates.append(
                    label(ctx, name, script, result, folder, "solution", description=strategy)
                )
            except (KeyError, ValueError, RuntimeError, OSError) as exc:
                ctx.event("trial_error", trial=name, reason=str(exc))
        require(
            len(ctx.valid_solutions) >= 2,
            "solutions",
            f"Only {len(ctx.valid_solutions)} distinct independently verified solutions",
        )
        if not any(c.role == "nop" for c in ctx.candidates):
            result, folder = execute_script(ctx, "nop", ":")
            nop = label(ctx, "nop", ":", result, folder, "nop")
            require(
                not nop.valid, "planning", "The starting state already satisfies all audited requirements"
            )
            ctx.candidates.append(nop)
        ctx.candidates = [c for c in ctx.candidates if c.role not in CASE_ROLES]
        ctx.candidates.extend(generate_cases(ctx, "dev"))
