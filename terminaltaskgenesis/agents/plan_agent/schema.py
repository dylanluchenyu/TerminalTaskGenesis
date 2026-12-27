"""Planning input and scoped edits to the public task defined in schema.json."""

from copy import deepcopy

from ...protocols.schemas import BOOL, FEEDBACK, PRIOR, TEXT, arr, choice, contract, obj, optional
from ..res_agent.schema import PROPOSAL


def ambiguities(ids=None):
    return obj(needs_planning=arr(obj(
        criterion=TEXT if ids is None else choice(ids), issue=TEXT, impact=TEXT,
    ), minItems=1))


INPUT = obj(research=PROPOSAL, previous=PRIOR, feedback={"anyOf": [FEEDBACK, ambiguities()]})


def clarification_schema(task, issues, fields, defs):
    """A clarification can edit only cited criteria and existing public declarations."""
    ids = {issue["criterion"] for issue in issues}
    targets = {task["success_criteria"][key]["artifact"] for key in ids}
    targets.update(item["producer"] for path, item in task["runtime_outputs"].items() if path in targets)
    changes = {k: fields[k] for k in ("input", "constraints", "objective")}
    for group in ("initial_state", "deliverables", "runtime_outputs"):
        keys = [k for k in task[group] if group == "initial_state" or k in targets]
        if keys:
            item = fields[group]
            if "$ref" in item:
                item = defs["paths"]
            changes[group] = optional(obj(**dict.fromkeys(keys, item["additionalProperties"])), *keys)
    rules = {}
    for key, rule in task["success_criteria"].items():
        if key in ids:
            spec = deepcopy(fields["success_criteria"]["additionalProperties"])
            for branch in spec["anyOf"]:
                branch["properties"]["artifact"] = choice([rule["artifact"]])
            rules[key] = spec
    patch = optional(obj(success_criteria=obj(**rules), **changes), *changes)
    return obj(task_instruction=patch, rebuild_environment=BOOL)


def replies(inputs, defs):
    feedback = inputs.get("feedback")
    if isinstance(feedback, dict) and feedback.get("kind") == "reference" and feedback.get("options"):
        *path, field = feedback["field"]
        patch = obj(**{field: choice(feedback["options"])})
        if field == "artifact":
            task = inputs["previous"]["task_instruction"]
            dual = task["deliverables"].keys() & task["runtime_outputs"].keys()
            if dual:
                single = sorted(set(feedback["options"]) - dual)
                patch = obj(artifact=choice(sorted(dual)), phase=choice(["handoff", "runtime"]))
                if single:
                    patch = {"anyOf": [obj(artifact=choice(single)), patch]}
        for key in reversed(path):
            patch = obj(**{key: patch})
        return [patch]
    result = contract("plan_agent")
    defs.update(result.pop("$defs"))
    result.pop("$schema")
    if isinstance(feedback, dict) and "needs_planning" in feedback:
        fields = result["properties"]["task_instruction"]["properties"]
        return [clarification_schema(inputs["previous"]["task_instruction"], feedback["needs_planning"], fields, defs)]
    return [result]
