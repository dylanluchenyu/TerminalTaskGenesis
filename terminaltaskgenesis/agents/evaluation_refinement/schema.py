"""Separate evidence decisions from the checks authorized for a repair."""

from ...harness.core import FAIL, PASS
from ...protocols.schemas import (
    BOOL, COUNT, NULL, PUBLIC, RECORD, REPAIR, S, TEXT, WORKSPACE, InvalidResponse, arr, choice, obj, optional,
)
from ..initial_verifier.schema import verifier_fields
from ..plan_agent.schema import ambiguities
from ..sol_agent.schema import ARTIFACT, OBSERVATION, PROBE, REPLAY, SCRIPT, check_probe, probe_schema


LABEL = choice(["PASS", "FAIL"])
STATUS = choice(["PASS", "FAIL", "UNKNOWN"])
ID = {"anyOf": [TEXT, NULL]}
LABELS = dict(RECORD, additionalProperties=STATUS)
GRADE = obj(solution_id=TEXT, expected=LABELS, label=STATUS, actual=dict(RECORD, additionalProperties=BOOL),
            actual_label={"anyOf": [LABEL, NULL]}, match=BOOL, evidence_id=TEXT,
            failures=dict(RECORD, additionalProperties=obj(reason=TEXT, **OBSERVATION["properties"])))
JUDGMENT = obj(criterion_id=TEXT, status=STATUS, reason=TEXT, evidence_ids=arr(TEXT))
JUDGE = obj(judge_id=COUNT, results=arr(JUDGMENT), replay=obj(id=TEXT, **REPLAY["properties"]),
            experiments=arr(PROBE))
SUBMISSION = obj(solution_id=TEXT, solution=SCRIPT, artifacts=dict(RECORD, additionalProperties=ARTIFACT),
                 criterion_labels=LABELS, overall_label=STATUS, judge_results=arr(JUDGE),
                 execution_evidence=obj(id=TEXT, **OBSERVATION["properties"]))
COMMON = dict(task_instruction=PUBLIC["task_instruction"], workspace=obj(**WORKSPACE), verifier=RECORD,
              submissions=arr(SUBMISSION), grades=arr(GRADE), remaining=COUNT,
              experiments=arr(obj(solution_id=TEXT, observation=PROBE)))
LABEL_BY_OUTCOME = {"reproduced": FAIL, "not_reproduced": PASS}
CITATIONS = arr(TEXT, minItems=1)
OBSERVED = obj(evidence_id=TEXT, attempt=COUNT, version=COUNT, observation=RECORD)
DISPUTE = obj(
    solution_id=TEXT, criterion_id=TEXT, expected=LABEL, actual=LABEL,
    error_type=choice(["false_positive", "false_negative"]), fail_source=choice(["judge", "verifier"]),
    claim=arr(TEXT, minItems=1), evidence_ids=CITATIONS, observations=arr(OBSERVED),
)
PROBLEM = optional(obj(
    solution_id=ID, criterion_id=TEXT, expected=ID, actual=ID, evidence_ids=arr(TEXT),
    error_type=choice(["false_positive", "false_negative", "contract_error", "checker_error", "review"]),
    detail=S, issue=REPAIR, diagnostic=RECORD,
), "detail", "issue", "diagnostic")
GROUP = optional(obj(
    problems=arr(PROBLEM, minItems=1),
    confirmed=arr(obj(solution_id=TEXT, expected=LABEL, reason=TEXT, evidence_ids=CITATIONS,
                      diagnosis=REPAIR, observations=arr(OBSERVED))),
    rejection=obj(candidate=RECORD, errors=arr(PROBLEM, minItems=1)),
), "rejection")
INPUT = {"anyOf": [
    obj(phase=choice(["review"]), errors=arr(DISPUTE, minItems=1), **COMMON),
    obj(phase=choice(["repair"]), requests=dict(RECORD, minProperties=1, additionalProperties=GROUP), **COMMON),
]}


def pair(item):
    return item["solution_id"], item["criterion_id"]


def blocker(rows):
    """An upstream blocker needs observed evidence for the affected criterion."""
    refs = {}
    for key, items in rows:
        refs.setdefault(key, set()).update(items)
    options = [obj(criterion_id=choice([key]), issue=TEXT, impact=TEXT,
                   evidence_ids=arr(choice(sorted(ids)), minItems=1)) for key, ids in refs.items() if ids]
    return [obj(blocker={"anyOf": options})] if options else []


def replies(inputs, defs):
    ids = inputs["task_instruction"]["success_criteria"]
    if inputs["phase"] == "repair":
        keys = inputs["requests"].keys()
        if not keys or not keys <= ids.keys():
            raise ValueError("Repair requires authorized public criterion IDs")
        observed = ((key, row["evidence_ids"]) for key, req in inputs["requests"].items()
                    for row in req.get("confirmed", ()))
        return [obj(**verifier_fields(inputs, defs, ids=keys)), *blocker(observed), ambiguities(ids)]
    if inputs["phase"] != "review" or not inputs["errors"]:
        raise ValueError("Expected review of a nonempty set of disputes")
    decisions, probes, example = [], [], []
    for error in inputs["errors"]:
        name, key = pair(error)
        if key not in ids or error["error_type"] not in ("false_positive", "false_negative"):
            raise ValueError("Review requires a public scoring disagreement")
        target = dict(solution_id=choice([name]), criterion_id=choice([key]))
        refs = error["evidence_ids"]
        decisions.append(obj(**target, outcome=choice(LABEL_BY_OUTCOME), reason=TEXT,
                             evidence_ids=arr(choice(refs), minItems=1), diagnosis=REPAIR))
        probes.append(probe_schema(inputs["task_instruction"], **target))
        example.append(dict(solution_id=name, criterion_id=key, outcome="not_reproduced",
                            reason="The observed behavior is permitted.", evidence_ids=refs[:1],
                            diagnosis=dict(issue="The check excludes an allowed result.",
                                           correction="Accept the documented alternatives.")))
    findings = arr({"anyOf": decisions}, minItems=len(decisions), maxItems=len(decisions), examples=[example])
    options = [obj(decisions=findings)]
    if inputs.get("remaining"):
        options.append(obj(run=arr({"anyOf": probes}, minItems=1, maxItems=len(probes))))
    observed = ((e["criterion_id"], e["evidence_ids"]) for e in inputs["errors"])
    return [*options, *blocker(observed), ambiguities(ids)]


def check_reply(inputs, reply):
    for field in ("decisions", "run"):
        if field in reply:
            pairs = list(map(pair, reply[field]))
            if len(pairs) != len(set(pairs)):
                raise InvalidResponse("Each disputed pair may appear only once", reply, dict(
                    kind="reference", field=[field], actual=pairs, expected="Unique disputed pairs",
                ))
    for index, request in enumerate(reply.get("run", [])):
        check_probe(inputs["task_instruction"], request, reply, index)
