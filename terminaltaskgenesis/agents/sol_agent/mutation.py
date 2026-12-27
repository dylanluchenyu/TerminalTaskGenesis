"""Generate one batch of independent edits per public target, then execute each edit."""

from ...harness.core import require
from .generation import execute_script, parallel, public, submission
from .prompts import MUTATE


def generate(ctx, parents, rules, count, *, image=None, prefix="mutation", prompt=MUTATE):
    eligible = ctx.valid_solutions
    require(parents and all(p in eligible for p in parents),
            "solutions", "Mutations need replayable passing originals")

    def propose(parent, target):
        return ctx.ask("mutation", prompt, **public(ctx), parent=parent.script,
                       target_criterion_id=target, count=count)["mutations"]

    def apply(name, parent, target, edit):
        # Parent commands such as cd and exit remain local to their own subshell.
        script = f"(\n{parent.script}\n)\n{edit['edit']}\n"
        result, folder = execute_script(ctx, name, script, image)
        case = submission(ctx, name, script, result, folder, "mutation", parent=parent.name,
                          rule=target, **edit)
        ctx.event("mutation", parent_id=parent.name, target_criterion_id=target, **edit,
                  artifact_dir=case.artifact_dir, exit_code=case.exit_code)
        return case

    groups = [(parents[i % len(parents)], target) for i, target in enumerate(rules)]
    batches = parallel(ctx, "mutation", [
        (f"{prefix}-{target}", dict(parent_id=parent.name, target_criterion_id=target), (parent, target))
        for parent, target in groups
    ], propose)
    jobs = []
    for (parent, target), edits in zip(groups, batches):
        for index, edit in enumerate(edits, 1):
            name = f"{prefix}-{target}-{index}"
            jobs.append((name, dict(parent_id=parent.name, target_criterion_id=target),
                         (name, parent, target, edit)))
    cases = parallel(ctx, "mutation_execution", jobs, apply)
    # Different shell snippets can still leave identical handoffs. Replace only
    # collisions within the same target, without consulting any grade or label.
    for start in range(0, len(cases), count):
        group = cases[start:start + count]
        duplicates = [i for i, case in enumerate(group) if any(case.same_outputs(c) for c in group[:i])]
        if not duplicates:
            continue
        parent, target = groups[start // count]
        feedback = dict(previous=batches[start // count], error=dict(
            kind="duplicate", field=["mutations"], actual=duplicates,
            expected="Supply only replacements for these zero-based indices with distinct submitted artifacts.",
        ))
        def replace():
            return ctx.ask("mutation", prompt, **public(ctx), parent=parent.script, target_criterion_id=target,
                           count=len(duplicates), correction=feedback)["mutations"]
        replacements, = parallel(ctx, "mutation", [(f"{prefix}-{target}", dict(repair=True), ())], replace)
        retry = [(group[i].name, dict(repair=True), (group[i].name, parent, target, edit))
                 for i, edit in zip(duplicates, replacements)]
        for i, case in zip(duplicates, parallel(ctx, "mutation_execution", retry, apply)):
            group[i] = cases[start + i] = case
        require(all(not any(c.same_outputs(other) for other in group[:i]) for i, c in enumerate(group)),
                ctx.stage, f"Repeated mutation handoffs for {target} after correction")
    return cases
