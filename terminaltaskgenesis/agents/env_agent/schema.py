"""Bind the Env reply to the files and directories this workspace requires."""

from pathlib import Path

from ...protocols.schemas import FEEDBACK, PUBLIC, TEXT, arr, choice, contract, obj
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
    files = dict.fromkeys(scope["files"], "x")
    directories = scope["directories"]
    fields = result["properties"]
    if "instruction" in inputs and not directories:
        # Only an explicitly declared directory allows an open set of member names.
        # A closed inventory binds the exact keys, including an empty object.
        fields["files"] = obj(**dict.fromkeys(files, fields["files"]["additionalProperties"]))
        parents = sorted({str(p) for k in entries for p in Path(k).parents if p.parts})
        if parents:
            fields["directories"]["items"] = choice(parents)
        else:
            fields["directories"]["maxItems"] = 0
    fields["files"]["examples"] = [files]
    fields["directories"]["examples"] = [directories]
    fields["install"]["examples"] = [""]
    fields["smoke"]["examples"] = ["test -d ."]
    fields["base_image"]["examples"] = ["debian:bookworm-slim"]
    return [result]
