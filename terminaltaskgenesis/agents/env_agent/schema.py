"""Bind the Env reply to the files and directories this workspace requires."""

from ...protocols.schemas import FEEDBACK, PUBLIC, TEXT, arr, contract, obj
from . import generation_scope

INPUT = obj(instruction=PUBLIC["task_instruction"], scope=obj(files=arr(TEXT), directories=arr(TEXT)),
            previous={}, feedback=FEEDBACK)


def replies(inputs, defs):
    result = contract("env_agent")
    defs.update(result.pop("$defs"))
    result.pop("$schema")
    entries = inputs.get("instruction", {}).get("initial_state", {})
    scope = generation_scope({"initial_state": entries})
    if "scope" in inputs and scope != inputs["scope"]:
        raise ValueError("Env scope must match the declared starting state")
    fields = result["properties"]
    files = fields["files"]
    if "instruction" in inputs:
        # Directory members extend the inventory without replacing named starters.
        files["properties"] = dict.fromkeys(scope["files"], files["additionalProperties"])
        files["required"] = scope["files"]
        if not scope["directories"]:
            files["additionalProperties"] = False
            fields["directories"]["maxItems"] = 0
    files["examples"] = [dict.fromkeys(scope["files"], "x")]
    fields["install"]["examples"] = [""]
    fields["smoke"]["examples"] = ["test -d ."]
    fields["base_image"]["examples"] = ["debian:bookworm-slim"]
    return [result]
