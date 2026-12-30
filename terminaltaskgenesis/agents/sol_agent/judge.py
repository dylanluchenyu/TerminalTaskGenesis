"""Three independent judges for submissions that pass the public handoff checks."""

from pathlib import Path

from ...harness.core import FAIL, PASS, UNKNOWN, require, save
from ...protocols.schemas import validate
from ..initial_verifier.runner import precheck
from .evidence import artifact_inventory, experiment, replay
from .generation import parallel, public
from .prompts import SOLUTION_JUDGE
from .schema import check_coverage, judgment


def review(ctx, case, image, seat):
    """Keep generation metadata and other judgments outside the model inputs."""
    scope = f"{case.name}/judge-{seat}"
    rerun, directory = replay(ctx, case, image, scope)
    records = []
    inputs = dict(**public(ctx), script=case.script, exit_code=case.exit_code, output=case.output,
                  artifacts=artifact_inventory(case), replay=rerun, judge_id=seat)
    for remaining in range(3, -1, -1):
        answer = ctx.ask("solution_judge", SOLUTION_JUDGE, **inputs, experiments=records, remaining=remaining)
        if "run" not in answer:
            break
        for key, command in answer["run"].items():
            records.append(experiment(ctx, image, case.artifacts, scope, len(records) + 1, key, command))

    record = dict(scope=scope, judge_id=seat, replay=rerun, replay_dir=directory, experiments=records, **answer)
    ctx.event("judge_result", **record)
    save(ctx.root / Path(directory).parent / "review.json", record)
    return record


def aggregate(judge_results, rules):
    """Combine a complete live or archived panel without using generation metadata."""
    require(len(judge_results) == 3 and {r["judge_id"] for r in judge_results} == {1, 2, 3},
            "solutions", "Expected one result from each of three judges")
    statuses = {key: set() for key in rules}
    for judge in judge_results:
        # Archived panels enter here without passing through Run.ask.
        answer = dict(results=judge["results"])
        validate(judgment(rules, judge["experiments"]), answer)
        check_coverage(rules, answer)
        for item in judge["results"]:
            statuses[item["criterion_id"]].add(item["status"])
    return {key: FAIL if FAIL in seen else PASS if PASS in seen else UNKNOWN for key, seen in statuses.items()}


def evaluate(ctx, cases, image=None):
    """Flatten all panels into one pool. No worker waits for another worker."""
    image = image or ctx.image
    ready = []
    for case in cases:
        case.precheck = precheck(case.artifacts, ctx.deliverables)
        if not case.precheck:
            ready.append(case)
    seats = [(case.name, dict(judge_id=i), (ctx, case, image, i)) for case in ready for i in (1, 2, 3)]
    panels = parallel(ctx, "solution_judge", seats, review)
    for i, case in enumerate(ready):
        case.judge_results = panels[3 * i:3 * i + 3]
        case.expected = aggregate(case.judge_results, ctx.rules)
    for case in cases:
        evidence = case.evidence()
        save(case.artifacts.parent / "submission.json", evidence)
        ctx.event("submission", solution_id=case.name, role=case.role, label=case.status,
                  criterion_labels=case.expected, evidence_path=evidence["evidence_path"],
                  discarded=case.status == UNKNOWN, **(dict(precheck=case.precheck) if case.precheck else {}))
