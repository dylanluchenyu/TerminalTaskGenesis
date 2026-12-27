"""The gate, reached stages and current task's event IDs define the legal replies."""

from ...harness.core import STAGES
from ...protocols.schemas import BOOL, COUNT, INT, NULL, PRIOR, RECORD, RECORDS, REPAIR, TEXT, arr, choice, obj


INPUT = obj(
    topic=TEXT, idea=RECORD, task_instruction=RECORD, workspace=RECORD,
    initial_verifier=PRIOR, submissions=RECORDS, verifier=PRIOR, evaluation=PRIOR,
    versions=RECORDS, sources=RECORD, trajectory=arr(RECORD, minItems=1),
    acceptance=obj(passed=BOOL, stage=choice(STAGES[:-1]), failure=PRIOR),
    available_stages=arr(choice(STAGES[:-1]), minItems=1), remaining_retries=dict(COUNT, maximum=3),
)


def replies(inputs):
    ids = [event["seq"] for event in inputs["trajectory"]]
    # A dense interval avoids enumerating thousands of IDs in the prompt.
    event = (dict(INT, minimum=ids[0], maximum=ids[-1]) if ids == list(range(ids[0], ids[-1] + 1))
             else dict(INT, enum=ids))
    finding = obj(
        category=choice(["task_contradiction", "environment_violation", "execution_integrity",
                         "invalid_evaluation", "invalid_refinement"]),
        target=choice(inputs["available_stages"]), root_cause=TEXT,
        evidence_ids=arr(event, minItems=1), feedback=REPAIR,
    )
    terminal = "PASS" if inputs["acceptance"]["passed"] else "RESEARCH"
    return [obj(decision=choice([terminal]), finding=NULL), obj(decision=choice(["RETRY"]), finding=finding)]
