"""One independent case set, private file map and predicate per public criterion."""

from pathlib import PurePosixPath

from ...harness.invocation import case_schema
from ...protocols.schemas import (
    BOOL, FEEDBACK, INT, NULL, POSITIVE, PRIOR, PUBLIC, RECORD, S, TEXT, WORKSPACE,
    arr, choice, contract, number, obj, optional,
)
from ..plan_agent.schema import ambiguities
from .criteria import builtin_schema, custom

INPUTS = {
    "verifier": optional(obj(task_instruction=PUBLIC["task_instruction"], workspace=obj(**WORKSPACE),
                             previous=PRIOR, feedback=FEEDBACK,
                             criterion_ids=arr(TEXT, minItems=1, uniqueItems=True)), "criterion_ids"),
    "verifier_repair": obj(task_instruction=PUBLIC["task_instruction"], previous=RECORD,
                           errors=arr(obj(field=choice(["checks"]), rule=TEXT, source=S,
                                          error_type=TEXT, message=TEXT,
                                          lineno={"anyOf": [INT, NULL]}, offset={"anyOf": [INT, NULL]}), minItems=1)),
}


def verifier_fields(inputs, defs, ids=None):
    task = inputs["task_instruction"]
    public = task["success_criteria"]
    if not isinstance(public, dict) or not public:
        raise ValueError("Expected nonempty task_instruction.success_criteria")
    keys = list(public if ids is None else ids)
    if not keys or not set(keys) <= public.keys() or len(keys) != len(set(keys)):
        raise ValueError("Expected unique, authorized public criterion IDs")

    defs["path"] = contract("plan_agent")["$defs"]["path"]
    path = {"$ref": "#/$defs/path"}
    inventory = {**task.get("initial_state", {}), **task.get("deliverables", {})}
    if inventory and all(v["type"] == "file" for v in inventory.values()):
        names = dict.fromkeys(inventory)
        for name in inventory:
            names.update({str(parent): None for parent in PurePosixPath(name).parents if parent.parts})
        defs["workspace_path"] = choice(names)
    else:
        defs["workspace_path"] = path
    workspace = {"$ref": "#/$defs/workspace_path"}
    if "invocation" in task:
        case = case_schema(task)
        case["properties"]["timeout_sec"] = POSITIVE
        formatted = [p for p, item in task["runtime_outputs"].items() if "output_schema" in item]
        if formatted:
            case["properties"]["raw"] = arr(choice(formatted), uniqueItems=True)
        defs["case"] = case
    else:
        refs = [obj(workspace=workspace), obj(fixture=path)]
        files = [p for p, v in {**inventory, **task.get("runtime_outputs", {})}.items() if v["type"] == "file"]
        if files:
            refs.append(optional(obj(output=choice(files), path=path, raw=BOOL), "path", "raw"))
        defs["file_ref"] = {"anyOf": refs}
        ref = {"$ref": "#/$defs/file_ref"}
        options = dict(implicit_files=arr(ref), stdin=S, timeout_sec=POSITIVE)
        defs["case"] = {"anyOf": [
            optional(obj(argv=arr({"anyOf": [S, ref]}, minItems=1), **options), *options),
            optional(obj(shell=TEXT, **options), *options),
        ]}
    cases = dict(type="object", propertyNames=TEXT, additionalProperties={"$ref": "#/$defs/case"}, examples=[{}])
    fixtures = dict(type="object", propertyNames=path, additionalProperties=S, examples=[{}])
    defs["check"] = {"anyOf": [custom(), *builtin_schema(workspace)]}
    defs["criterion"] = obj(cases=cases, fixtures=fixtures, check={"$ref": "#/$defs/check"})
    defs["numeric"] = obj(cases=cases, fixtures=fixtures, check=custom())
    return dict(checks=obj(**{
        key: {"$ref": "#/$defs/numeric" if number(public[key].get("reference")) else "#/$defs/criterion"}
        for key in keys
    }))


def replies(role, inputs, defs):
    if role == "verifier_repair":
        ids = [e["rule"] for e in inputs["errors"]]
        return [obj(**verifier_fields(inputs, defs, ids))]
    fields = verifier_fields(inputs, defs, inputs.get("criterion_ids"))
    return [obj(**fields), ambiguities(inputs["task_instruction"]["success_criteria"])]
