"""Collect execution records without interpreting terminal text as a label."""

import shlex
from pathlib import Path

from ...harness import runtime
from ...harness.core import artifact_attributes, digest
from ..plan_agent import handoff_path


def replay(ctx, case, image, scope):
    directory = ctx.folder / scope / "artifacts"
    if directory.exists():
        directory = directory.parent / f"retry-{ctx.event('replay_retry', scope=scope)}" / "artifacts"
    result = runtime.execute(ctx, image, case.script, scope + "/replay", candidate=case.name,
                             capture=directory, outputs=ctx.artifacts)
    data = dict(exit_code=result.code, output=result.output, outputs=digest(directory))
    ctx.event("replay", **data, attributes=artifact_attributes(directory),
              artifact_dir=str(directory.relative_to(ctx.root)))
    return data, str(directory.relative_to(ctx.root))


def probe_setup(declared):
    paths = "|".join(map(shlex.quote, declared))
    return f"""
ttg_workspace=$PWD
clear_outputs() {{
    for path do
        case "$path" in
            {paths}) rm -rf -- "$ttg_workspace/$path" ;;
            *) exit 2 ;;
        esac
    done
}}
"""


def experiment(ctx, image, artifacts: Path, label: str, index: int, key: str, request: dict) -> dict:
    task = ctx.plan["task_instruction"]
    rule = ctx.criteria[key]
    path = handoff_path(task, rule)
    name = f"probe-{index}"
    script = request["script"]
    command = probe_setup(sorted(ctx.deliverables.keys() | task["runtime_outputs"].keys()))
    command += 'set -- "$SUBMISSION"/' + shlex.quote(path) + "\n" + script
    result = runtime.execute(ctx, image, command, f"{label}/{name}/{key}",
                             experiment=artifacts, outputs=ctx.artifacts)
    record = dict(id=name, rule=key, artifact=rule["artifact"], handoff=path, script=script,
                  present=(artifacts / path).exists(), probe=dict(exit_code=result.code, output=result.output))
    if "reference" in request:
        reference = request["reference"]
        result = runtime.execute(ctx, image, reference, f"{label}/{name}/{key}/reference")
        record.update(reference_script=reference, reference=dict(exit_code=result.code, output=result.output))
    ctx.event("experiment", scope=label, **record)
    return record


def artifact_inventory(candidate):
    """Send the hashes and at most 4 KiB of text from this submission."""
    files = {path: attrs.copy() for path, attrs in candidate.attributes.items()}
    remaining = 4096
    for path, checksum in candidate.outputs.items():
        item = files[path]
        item["sha256"] = checksum
        if not remaining:
            continue
        with (candidate.artifacts / path).open("rb") as stream:
            data = stream.read(remaining + 1)
        if b"\0" not in data:
            item.update(
                preview=data[:remaining].decode("utf-8", errors="replace"), truncated=len(data) > remaining
            )
            remaining -= min(len(data), remaining)
    return files
