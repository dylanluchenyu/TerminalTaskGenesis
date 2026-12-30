"""Planning input and scoped edits to the public task defined in schema.json."""

from ...protocols.schemas import BOOL, FEEDBACK, PRIOR, TEXT, arr, choice, contract, obj, optional
from ..res_agent.schema import PROPOSAL


def ambiguities(ids=None):
    return obj(needs_planning=arr(obj(
        criterion=TEXT if ids is None else choice(ids), issue=TEXT, impact=TEXT,
    ), minItems=1))


INPUT = optional(obj(
    research=PROPOSAL, previous=PRIOR, feedback={"anyOf": [FEEDBACK, ambiguities()]},
    clarification_ids=arr(TEXT, minItems=1),
), "clarification_ids")


def clarification_schema(task, ids, fields):
    """Only cited criteria and explicitly selected existing declarations can change."""
    if not set(ids) <= task["success_criteria"].keys():
        raise ValueError("Clarification must cite existing success criteria")
    changes = {k: fields[k] for k in ("input", "constraints", "objective", "invocation")}
    for group in ("initial_state", "deliverables", "runtime_outputs"):
        keys = task[group].keys()
        if keys:
            spec = fields[group]["additionalProperties"]
            changes[group] = optional(obj(**dict.fromkeys(keys, spec)), *keys)
    rules = dict.fromkeys(ids, fields["success_criteria"]["additionalProperties"])
    patch = optional(obj(success_criteria=obj(**rules), **changes), *changes)
    return obj(task_instruction=patch, rebuild_environment=BOOL)


def replies(inputs, defs):
    feedback = inputs.get("feedback")
    result = contract("plan_agent")
    fields = result["properties"]["task_instruction"]["properties"]
    if isinstance(feedback, dict) and feedback.get("kind") == "reference":
        if feedback["field"][:2] == ["task_instruction", "invocation"]:
            defs.update(result["$defs"])
            return [obj(task_instruction=obj(invocation=fields["invocation"]))]
        if feedback.get("options"):
            *path, field = feedback["field"]
            patch = obj(**{field: choice(feedback["options"])})
            for key in reversed(path):
                patch = obj(**{key: patch})
            return [patch]
    defs.update(result.pop("$defs"))
    result.pop("$schema")
    ids = inputs.get("clarification_ids")
    if isinstance(feedback, dict) and "needs_planning" in feedback:
        ids = [item["criterion"] for item in feedback["needs_planning"]]
    if ids:
        return [clarification_schema(inputs["previous"]["task_instruction"], ids, fields)]
    return [result]
