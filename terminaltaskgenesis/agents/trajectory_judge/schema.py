"""The gate, reached stages and current task's event IDs define the legal replies."""

from ...harness.core import STAGES
from ...protocols.schemas import BOOL, COUNT, INT, NULL, PRIOR, RECORD, RECORDS, REPAIR, TEXT, arr, choice, obj, optional
from ..res_agent.schema import PROPOSAL
from ..sol_agent.schema import PROBE, probe_schema


INPUT = optional(obj(
    topic=TEXT, idea={"anyOf": [PROPOSAL, obj()]}, task_instruction=RECORD, workspace=RECORD,
    initial_verifier=PRIOR, submissions=RECORDS, verifier=PRIOR, evaluation=PRIOR,
    versions=RECORDS, sources=RECORD, trajectory=arr(RECORD, minItems=1),
    acceptance=obj(passed=BOOL, stage=choice(STAGES[:-1]), failure=PRIOR),
    available_stages=arr(choice(STAGES[:-1]), minItems=1), remaining_retries=dict(COUNT, maximum=3),
    experiments=arr(obj(solution_id=TEXT, observation=PROBE), minItems=1),
), "experiments")


def replies(inputs):
    ids = [event["seq"] for event in inputs["trajectory"]]
    # A dense interval avoids enumerating thousands of IDs in the prompt.
    event = (dict(INT, minimum=ids[0], maximum=ids[-1]) if ids == list(range(ids[0], ids[-1] + 1))
             else dict(INT, enum=ids))
    terminal = "PASS" if inputs["acceptance"]["passed"] else "RESEARCH"
    options = [obj(decision=choice([terminal]), finding=NULL)]

    def retry(targets, **scope):
        finding = obj(
            target=choice(targets),
            category=choice(["task_contradiction", "environment_violation", "execution_integrity",
                             "invalid_evaluation", "invalid_refinement"]),
            root_cause=TEXT, evidence_ids=arr(event, minItems=1), feedback=REPAIR, **scope,
        )
        options.append(obj(decision=choice(["RETRY"]), finding=finding))

    stages = inputs["available_stages"]
    task = inputs.get("task_instruction", {})
    criteria = task.get("success_criteria", {})
    scoped = [stage for stage in ("verifier", "refinement") if stage in stages and criteria
              and (stage == "refinement" or inputs.get("initial_verifier"))]
    ordinary = [stage for stage in stages if stage != "refinement"]
    if ordinary:
        retry(ordinary)
    if scoped:
        retry(scoped, criterion_ids=arr(choice(criteria), minItems=1, uniqueItems=True))

    # Only the first turn can request probes. Use the active handoff IDs, not grade aliases.
    names = [s["solution_id"] for s in inputs.get("submissions", [])
             if s.get("effective_label") is not None and not s.get("precheck")]
    if names and criteria and "experiments" not in inputs:
        probe = probe_schema(task, solution_id=choice(names), criterion_id=choice(criteria))
        options.append(obj(run=arr(probe, minItems=1)))
    return options
