"""Register agent inputs and validate the shared task and correction envelopes."""

from ..agents.env_agent.schema import INPUT as ENVIRONMENT
from ..agents.evaluation_refinement.schema import INPUT as REFINEMENT
from ..agents.initial_verifier.schema import INPUTS as VERIFIER_INPUTS
from ..agents.plan_agent.schema import INPUT as PLANNING
from ..agents.res_agent.schema import INPUTS as RESEARCH_INPUTS
from ..agents.sol_agent.schema import INPUTS as SOLUTION_INPUTS, check_inputs
from ..agents.trajectory_judge.schema import INPUT as JUDGE
from .schemas import DIAGNOSTIC, contract, obj, validate

INPUTS = {
    **RESEARCH_INPUTS,
    "planning": PLANNING,
    "environment": ENVIRONMENT,
    **VERIFIER_INPUTS,
    **SOLUTION_INPUTS,
    "refinement": REFINEMENT,
    "judge": JUDGE,
}

# Roles without a feedback channel must keep errors local to this call.
CORRECTABLE = {*SOLUTION_INPUTS, "judge", "verifier_repair", "refinement"}


def input_schema(role):
    schema = INPUTS[role]
    if role in ("environment", "verifier", "verifier_repair", *SOLUTION_INPUTS, "refinement"):
        plan = contract("plan_agent")
        schema = {**schema, "$defs": {**plan["$defs"], "task": plan["properties"]["task_instruction"]}}
    if role in CORRECTABLE:
        correction = obj(previous={}, error=DIAGNOSTIC)
        def with_correction(branch):
            return dict(branch, properties=dict(branch["properties"], correction=correction))
        if "anyOf" in schema:
            schema = dict(schema, anyOf=[with_correction(branch) for branch in schema["anyOf"]])
        else:
            schema = with_correction(schema)
    return schema


def validate_inputs(role, inputs):
    try:
        validate(input_schema(role), inputs)
        if role in SOLUTION_INPUTS:
            check_inputs(role, inputs)
    except (KeyError, ValueError) as exc:
        raise ValueError(f"{role} input protocol violation at {exc}") from exc
