"""Verifier generation, executable check bindings and fragment repair."""

from ...protocols.schemas import (
    FEEDBACK, INT, NULL, PRIOR, PUBLIC, RECORD, S, TEXT, WORKSPACE,
    arr, choice, contract, number, obj,
)
from ..plan_agent import is_runtime, output_bindings
from ..plan_agent.schema import ambiguities
from .criteria import builtin_schema, custom

INPUTS = {
    "verifier": obj(task_instruction=PUBLIC["task_instruction"], workspace=obj(**WORKSPACE), previous=PRIOR,
                    feedback=FEEDBACK),
    "verifier_repair": obj(task_instruction=PUBLIC["task_instruction"], previous=RECORD,
                           errors=arr(obj(field=choice(["helpers", "checks"]), rule={"anyOf": [TEXT, NULL]},
                                          source=S, error_type=TEXT, message=TEXT,
                                          lineno={"anyOf": [INT, NULL]}, offset={"anyOf": [INT, NULL]}), minItems=1)),
}


def repair_schema(inputs):
    """The runner identifies the failed fragments. Never let a patch select other IDs."""
    public = inputs["task_instruction"]["success_criteria"]
    fields, checks = {}, {}
    for error in inputs["errors"]:
        if error["field"] == "helpers":
            fields["helpers"] = dict(S, examples=["def measure(workspace):\n    ..."])
        elif error["field"] == "checks" and error["rule"] in public:
            checks[error["rule"]] = custom()
        else:
            raise ValueError("Invalid verifier repair target")
    if checks:
        fields["checks"] = obj(**checks)
    if not fields:
        raise ValueError("Verifier repair needs at least one diagnostic")
    return obj(**fields)


def verifier_fields(inputs, defs, *, revision=False):
    public = inputs["task_instruction"]["success_criteria"]
    if not isinstance(public, dict) or not public:
        raise ValueError("Expected nonempty task_instruction.success_criteria")
    defs["path"] = contract("plan_agent")["$defs"]["path"]
    path = {"$ref": "#/$defs/path"}
    task = inputs["task_instruction"]
    outputs = task.get("deliverables", {})
    inventory = {**task.get("initial_state", {}), **outputs}
    if inventory and all(entry["type"] == "file" for entry in inventory.values()):
        defs["workspace_path"] = choice(inventory)
    else:
        defs["workspace_path"] = path
    checks = {}
    bindings = output_bindings(task)
    for key, rule in public.items():
        if (key in bindings or number(rule.get("reference")) or "baseline" in rule
                or (outputs and is_runtime(task, rule))):
            checks[key] = custom(scoped=revision and key in bindings and "output_schema" not in rule)
            continue
        bound = bool(outputs) and outputs[rule["artifact"]]["type"] == "file"
        name = "file_check" if bound else "check"
        if name not in defs:
            paths = {"$ref": "#/$defs/workspace_path"}
            defs[name] = {"anyOf": [custom(), *builtin_schema(paths, bound=bound)]}
        checks[key] = {"$ref": "#/$defs/" + name}
    checks = obj(**checks)
    fixtures = dict(type="object", propertyNames=path, additionalProperties=S, examples=[{}])
    return dict(checks=checks, helpers=dict(S, examples=[""]), fixtures=fixtures)


def replies(role, inputs, defs):
    if role == "verifier_repair":
        return [repair_schema(inputs)]
    return [obj(**verifier_fields(inputs, defs)), ambiguities(inputs["task_instruction"]["success_criteria"])]
