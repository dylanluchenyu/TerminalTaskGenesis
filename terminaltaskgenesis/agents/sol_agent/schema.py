"""Stage five has three model interfaces. Evidence names are local to a review."""

from ...harness.invocation import case_schema, resolve_case
from ...protocols.schemas import (
    BOOL, FILES, INT, POSITIVE, PUBLIC, RECORD, S, TEXT, InvalidResponse, arr, choice, contract, obj, optional,
)

SCRIPT = {**TEXT, "not": {"pattern": r"\u0000"}}
SHELL_COMMAND = dict(SCRIPT, description="Complete POSIX shell command executed by /bin/sh -ec in a fresh workspace.")
OBSERVATION = obj(exit_code=INT, output=S)
REPLAY = obj(exit_code=INT, output=S, outputs=dict(type="object", additionalProperties=TEXT))
ARTIFACT = optional(obj(type=choice(["file", "directory"]), mode=TEXT, sha256=TEXT,
                        preview=S, truncated=BOOL), "sha256", "preview", "truncated")
INVENTORY = dict(type="object", additionalProperties=ARTIFACT)
PROBE_FIELDS = dict(id=TEXT, rule=TEXT, script=SCRIPT, reference_script=SCRIPT, reference=OBSERVATION)
PROBE = {"anyOf": [
    optional(obj(**PROBE_FIELDS, probe=OBSERVATION), "reference", "reference_script"),
    optional(obj(**PROBE_FIELDS, probe=obj(exit_code=INT, stdout=S, stderr=S),
                 case=RECORD, fixtures=FILES, output_paths=dict(type="object", additionalProperties=TEXT), outputs=INVENTORY),
             "case", "fixtures", "reference", "reference_script"),
]}
REVIEW = dict(**PUBLIC, script=SCRIPT, exit_code=INT, output=S, artifacts=INVENTORY,
              replay=REPLAY, remaining=dict(INT, minimum=0), experiments=arr(PROBE))
INPUTS = {
    "solution": obj(**PUBLIC, remaining=POSITIVE, observations=arr(obj(shell_command=SHELL_COMMAND, **OBSERVATION["properties"]))),
    "mutation": obj(**PUBLIC, parent=SCRIPT, target_criterion_id=TEXT, count=POSITIVE),
    "solution_judge": obj(**REVIEW, judge_id=dict(POSITIVE, maximum=3)),
}


def check_inputs(role, inputs):
    ids = inputs["task_instruction"]["success_criteria"]
    if role == "mutation" and inputs["target_criterion_id"] not in ids:
        raise ValueError("Unknown mutation target")
    for index, record in enumerate(inputs.get("experiments", []), 1):
        if record["rule"] not in ids or record["id"] != f"probe-{index}":
            raise ValueError("Expected ordered experiments for this review")


def probe_schema(task, **target):
    if "invocation" in task:
        fixtures = dict(type="object", propertyNames=contract("plan_agent")["$defs"]["path"],
                        additionalProperties=S, examples=[{}])
        return optional(obj(**target, case=case_schema(task), fixtures=fixtures, reference=SCRIPT), "reference")
    return optional(obj(**target, script=SCRIPT, reference=SCRIPT), "reference")


def check_probe(task, request, reply, index):
    if "invocation" in task:
        try:
            resolve_case(task, request["case"], request["fixtures"])
        except ValueError as exc:
            raise InvalidResponse(str(exc), reply, dict(
                kind="reference", field=["run", index, "case"], actual=request["case"], expected=str(exc),
            )) from exc


def replies(role, inputs):
    if role == "solution":
        done = dict(BOOL, description="False to explore or test. True to submit this command if it exits zero.")
        action = obj(shell_command=SHELL_COMMAND, done=done)
        action["examples"] = [dict(shell_command="pwd\nls -la", done=False)]
        return [action]
    if role == "mutation":
        n = inputs["count"]
        edits = arr(obj(edit=SCRIPT, description=TEXT), minItems=n, maxItems=n)
        edits["examples"] = [[dict(edit=f"edit_{i}", description=f"change {i}") for i in range(1, n + 1)]]
        return [obj(target_criterion_id=choice([inputs["target_criterion_id"]]), mutations=edits)]
    ids = list(inputs["task_instruction"]["success_criteria"])
    options = []
    if inputs["remaining"]:
        command = probe_schema(inputs["task_instruction"])
        run = optional(obj(**dict.fromkeys(ids, command)), *ids)
        options.append(obj(run=dict(run, minProperties=1)))

    options.append(judgment(ids, inputs["experiments"]))
    return options


def judgment(ids, experiments):
    """The same complete, evidence-bound reply for live and recorded judges."""
    def citations(key, minimum):
        names = ["execution", "replay", *(e["id"] for e in experiments if e["rule"] == key)]
        return arr(choice(names), minItems=minimum)

    # Tie a citation to its criterion even if this judge tested multiple targets.
    variants = [
        obj(criterion_id=choice([key]), status=choice(statuses), reason=TEXT,
            evidence_ids=citations(key, minimum))
        for key in ids for statuses, minimum in ((["PASS", "FAIL"], 1), (["UNKNOWN"], 0))
    ]
    results = arr({"anyOf": variants}, minItems=len(ids), maxItems=len(ids))
    results["examples"] = [[dict(criterion_id=k, status="PASS", reason="x", evidence_ids=["replay"]) for k in ids]]
    return obj(results=results)


def check_coverage(ids, reply):
    actual = [r["criterion_id"] for r in reply["results"]]
    if set(actual) != set(ids):
        raise InvalidResponse("Report every public criterion once", reply,
                              dict(kind="reference", field=["results"], actual=actual, expected=list(ids)))


def check_reply(role, inputs, reply):
    if role == "solution_judge" and "run" in reply:
        for key, request in reply["run"].items():
            check_probe(inputs["task_instruction"], request, reply, key)
    if role == "solution_judge" and "results" in reply:
        check_coverage(inputs["task_instruction"]["success_criteria"], reply)
    if role == "mutation" and "mutations" in reply:
        edits = [row["edit"].strip() for row in reply["mutations"]]
        if len(set(edits)) != len(edits):
            raise InvalidResponse("Provide distinct edits for this target", reply,
                                  dict(kind="format", field=["mutations"], actual=edits, expected="distinct edits"))
