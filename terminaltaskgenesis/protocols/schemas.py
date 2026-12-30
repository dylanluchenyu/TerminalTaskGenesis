"""Shared JSON Schema primitives, response dispatch and validation."""

import json
import math
from pathlib import Path

from jsonschema import Draft202012Validator, validators

S = {"type": "string"}
TEXT = dict(S, pattern=r"\S")
BOOL = {"type": "boolean"}


def number(value: object) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


# Non-finite floats and boolean integers are not valid model measurements or IDs.
Validator = validators.extend(Draft202012Validator, type_checker=Draft202012Validator.TYPE_CHECKER.redefine_many({
    "number": lambda _, value: number(value),
    "integer": lambda _, value: type(value) is int,
}))


def obj(**fields):
    return dict(type="object", properties=fields, required=list(fields), additionalProperties=False)


def optional(schema, *keys):
    return dict(schema, required=[k for k in schema["required"] if k not in keys])


def arr(item, **limits):
    return dict(type="array", items=item, **limits)


def choice(values):
    return dict(S, enum=list(values))


RECORD = {"type": "object"}
RECORDS = arr(RECORD)
INT = {"type": "integer"}
COUNT = dict(INT, minimum=0)
POSITIVE = dict(INT, minimum=1)
NULL = {"type": "null"}
PRIOR = {"anyOf": [RECORD, NULL]}
DIAGNOSTIC = optional(obj(
    kind=TEXT, field=arr({"anyOf": [S, COUNT]}), actual={}, expected={}, options=arr({}),
), "options")
REPAIR = obj(issue=TEXT, correction=TEXT)
FEEDBACK = {"anyOf": [TEXT, DIAGNOSTIC, REPAIR, NULL]}
FILES = dict(RECORD, additionalProperties=S)
WORKSPACE = dict(files=FILES, directories=arr(TEXT), base_image=TEXT, install=S)
PUBLIC = dict(task_instruction={"$ref": "#/$defs/task"}, **WORKSPACE)


def contract(agent):
    return json.loads((Path(__file__).parents[1] / "agents" / agent / "schema.json").read_text())


def branches(role, inputs, defs):
    # Load the selected contract only after the shared schema helpers are defined.
    if role in ("search", "material_score", "research"):
        from ..agents.res_agent.schema import replies
        return replies(role, inputs)
    if role == "planning":
        from ..agents.plan_agent.schema import replies
        return replies(inputs, defs)
    if role == "environment":
        from ..agents.env_agent.schema import replies
        return replies(inputs, defs)
    if role in ("verifier", "verifier_repair"):
        from ..agents.initial_verifier.schema import replies
        return replies(role, inputs, defs)
    if role in ("solution", "mutation", "solution_judge"):
        from ..agents.sol_agent.schema import replies
        return replies(role, inputs)
    if role == "refinement":
        from ..agents.evaluation_refinement.schema import replies
        return replies(inputs, defs)
    if role == "judge":
        from ..agents.trajectory_judge.schema import replies
        return replies(inputs)
    raise ValueError(f"Unknown model role {role}")


def response_schema(role, inputs):
    defs = {}
    try:
        options = branches(role, inputs, defs)
    except KeyError as exc:
        raise ValueError(f"{role} missing structured input {exc}") from exc
    if role == "planning":
        options.append(obj(needs_research=REPAIR))
    if role in {"environment", "solution", "mutation"}:
        options.append(obj(needs_planning=TEXT))
    if role != "judge":
        options.append(obj(missing=TEXT))
    schema = {"anyOf": options}
    if role in ("verifier", "verifier_repair") or (role == "refinement" and inputs["phase"] == "repair"):
        # Describe the complete shape without synthesizing arbitrary grading code.
        schema["examples"] = []
    if defs:
        schema["$defs"] = defs
    return schema


class InvalidResponse(ValueError):
    """A rejected reply can still provide a failure trace or retired idea history."""

    def __init__(self, message, value, feedback=None):
        self.value = value
        self.feedback = feedback or dict(kind="format", field=[], actual=value, expected=message)
        super().__init__(message)


def validate(schema, value):
    """Expose a failing field without echoing an entire private verifier into the error."""
    error = next(Validator(schema).iter_errors(value), None)
    if error:
        while error.context:
            # Eliminate alternatives contradicted by a declared discriminator, then
            # branches that cannot contain the supplied keys. Never parse error prose.
            errors = error.context
            for constraint in ("enum", "additionalProperties"):
                excluded = {e.schema_path[0] for e in errors if e.validator == constraint and len(e.path) <= 1}
                errors = [e for e in errors if e.schema_path[0] not in excluded] or errors
            error = max(errors, key=lambda e: len(e.absolute_path))
        path = list(error.absolute_path)
        actual = error.instance
        expected = {error.validator: error.validator_value}
        if error.validator == "required":
            missing = [k for k in error.validator_value if k not in actual]
            path.append(missing[0])
            actual = None
            expected = {"missing": missing} if len(missing) > 1 else "Required field"
        elif error.validator == "additionalProperties":
            extra = [k for k in actual if k not in error.schema.get("properties", {})]
            path.append(extra[0])
            actual = actual[extra[0]]
            expected = "No undeclared fields"
        if "propertyNames" in error.absolute_schema_path:
            path.append(actual)
        detail = dict(kind="format", field=path, actual=actual, expected=expected)
        if error.validator == "enum":
            detail.update(expected="Select one of the legal values", options=error.validator_value)
        raise InvalidResponse(f"{error.json_path}: {error.message}", value, detail)


def validate_response(role, result, inputs):
    try:
        validate(response_schema(role, inputs), result)
    except ValueError as exc:
        raise ValueError(f"{role} protocol violation at {exc}") from exc


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON or row key")
    return result
