"""Bind each refinement decision and optional experiment to a current discrepancy."""

from ...protocols.schemas import (
    BOOL, COUNT, NULL, PUBLIC, RECORD, S, TEXT, WORKSPACE, arr, choice, obj, optional,
)
from ..initial_verifier.schema import verifier_fields
from ..plan_agent.schema import ambiguities
from ..sol_agent.schema import ARTIFACT, OBSERVATION, PROBE, REPLAY, SCRIPT


LABEL = choice(["PASS", "FAIL"])
STATUS = choice(["PASS", "FAIL", "UNKNOWN"])
ID = {"anyOf": [TEXT, NULL]}
LABELS = dict(RECORD, additionalProperties=STATUS)
GRADE = obj(solution_id=TEXT, expected=LABELS, label=LABEL, actual=dict(RECORD, additionalProperties=BOOL),
            actual_label={"anyOf": [LABEL, NULL]}, match=BOOL, evidence_id=TEXT,
            failures=dict(RECORD, additionalProperties=obj(reason=TEXT, **OBSERVATION["properties"])))
ERROR = optional(obj(
    solution_id=ID, criterion_id=ID, expected=ID, actual=ID, evidence_ids=arr(TEXT, minItems=1),
    error_type=choice(["false_positive", "false_negative", "contract_error", "checker_error", "review"]),
    detail=S, issue=RECORD,
), "detail", "issue")
JUDGMENT = obj(criterion_id=TEXT, status=STATUS, reason=TEXT, evidence_ids=arr(TEXT))
JUDGE = obj(judge_id=COUNT, results=arr(JUDGMENT), replay=obj(id=TEXT, **REPLAY["properties"]),
            experiments=arr(PROBE))
SUBMISSION = obj(solution_id=TEXT, solution=SCRIPT, artifacts=dict(RECORD, additionalProperties=ARTIFACT),
                 criterion_labels=LABELS, overall_label=LABEL, judge_results=arr(JUDGE),
                 execution_evidence=obj(id=TEXT, **OBSERVATION["properties"]))
INPUT = obj(task_instruction=PUBLIC["task_instruction"], workspace=obj(**WORKSPACE), verifier=RECORD,
            submissions=arr(SUBMISSION), grades=arr(GRADE), errors=arr(ERROR, minItems=1),
            previous_refinements=arr(obj(version=COUNT, decision=TEXT, reason=S, patch=RECORD,
                                         decisions=arr(RECORD), label_updates=arr(RECORD))),
            experiments=arr(obj(solution_id=TEXT, observation=PROBE)), remaining=COUNT)


def replies(inputs, defs):
    fields = verifier_fields(inputs, defs, revision=True)
    checks = fields["checks"]["properties"]
    decisions, updates, probes, example = [], [], [], []
    allowed = {}
    for error in inputs["errors"]:
        name, key = error["solution_id"], error["criterion_id"]
        if key is None:
            allowed.update(checks)
        elif key in checks:
            allowed[key] = checks[key]
        pair = dict(solution_id=choice([name]) if name else NULL, criterion_id=choice([key]) if key else NULL)
        if error["error_type"] in ("false_positive", "false_negative"):
            outcomes = ["reproduced", "not_reproduced", "unresolved", "checker_error"]
            updates.append(obj(**pair, new_label=choice([error["actual"]])))
            probes.append(optional(obj(**pair, script=SCRIPT, reference=SCRIPT), "reference"))
        else:
            outcomes = ["repair", "unresolved"]
        refs = error["evidence_ids"]
        decisions.append(obj(**pair, outcome=choice(outcomes), reason=TEXT,
                             evidence_ids=arr(choice(refs), minItems=1)))
        example.append(dict(solution_id=name, criterion_id=key, outcome="unresolved",
                            reason="Insufficient evidence", evidence_ids=refs[:1]))

    fields["checks"] = optional(obj(**allowed), *allowed)
    patch = optional(obj(**fields), "helpers", "fixtures")
    labels = arr({"anyOf": updates}, examples=[[]]) if updates else arr(NULL, maxItems=0)
    findings = arr({"anyOf": decisions}, minItems=len(decisions), maxItems=len(decisions), examples=[example])
    result = optional(obj(verifier_patch=patch, label_updates=labels, decisions=findings), "verifier_patch")
    options = [result]
    if probes and inputs.get("remaining"):
        options.append(obj(run=arr({"anyOf": probes}, minItems=1, maxItems=len(probes))))
    return [*options, ambiguities(checks)]
