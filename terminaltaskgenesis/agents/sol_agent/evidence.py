"""Collect execution records without interpreting terminal text as a label."""

import shlex
from pathlib import Path
from tempfile import TemporaryDirectory

from ...harness import runtime
from ...harness.core import artifact_attributes, digest
from ...harness.invocation import resolve_case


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


def probe_command(case, fixtures):
    """Execute only the resolved public argv. Every argument and private input is literal."""
    def printf(text):
        return shlex.join(["printf", "%b", text.replace("\\", "\\\\").replace("\0", "\\0000")])

    setup = ["unset SUBMISSION"]
    paths = {}
    for path in case.get("reset_dirs", []):
        setup.append(shlex.join(["rm", "-rf", "./" + path]))
    for binding in case["implicit_files"]:
        path = binding["path"]
        if "output" in binding:
            paths[binding["output"]] = path
            continue
        dest = "./" + path
        setup.append(shlex.join(["mkdir", "-p", "./" + str(Path(path).parent)]))
        if "workspace" in binding:
            setup.append(shlex.join(["rm", "-rf", dest]))
            setup.append(shlex.join(["cp", "-R", "./" + binding["workspace"], dest]))
        else:
            if binding["replace"]:
                setup.append(shlex.join(["rm", "-f", dest]))
            setup.append(printf(fixtures[binding["fixture"]]) + " > " + shlex.quote(dest))
    command = shlex.join(["exec", *case["argv"]])
    if "stdin" in case:
        command = printf(case["stdin"]) + " | " + command
    return "\n".join([*setup, command]), paths


def experiment(ctx, image, artifacts: Path, label: str, index: int, key: str, request: dict, *, silent=False) -> dict:
    """Run an isolated probe. Silent audit results live only in the caller's context."""
    task = ctx.plan["task_instruction"]
    name = f"probe-{index}"
    scope = f"{label}/{name}/{key}"
    record = dict(id=f"{label}/{name}" if ctx.stage == "refinement" else name, rule=key)
    if "invocation" in task:
        case = resolve_case(task, request["case"], request["fixtures"])
        script, paths = probe_command(case, request["fixtures"])
        if ctx.stage in ("refinement", "judge"):
            record.update(case=request["case"], fixtures=request["fixtures"])
        with TemporaryDirectory() as tmp:
            capture = Path(tmp) / "outputs"
            result = runtime.execute(ctx, image, script, scope, experiment=artifacts, outputs=ctx.artifacts,
                                     capture=capture, capture_outputs=list(paths.values()), silent=silent)
            record.update(probe=dict(exit_code=result.code, stdout=result.output, stderr=result.stderr),
                          output_paths=paths,
                          outputs=inventory(capture, artifact_attributes(capture), digest(capture)))
    else:
        script = request["script"]
        command = probe_setup(sorted(ctx.deliverables.keys() | task["runtime_outputs"].keys()))
        result = runtime.execute(ctx, image, command + script, scope, experiment=artifacts,
                                 outputs=ctx.artifacts, silent=silent)
        record["probe"] = dict(exit_code=result.code, output=result.output)
    record["script"] = script
    if "reference" in request:
        reference = request["reference"]
        result = runtime.execute(ctx, image, reference, f"{scope}/reference", silent=silent)
        record.update(reference_script=reference, reference=dict(exit_code=result.code, output=result.output))
    if not silent:
        ctx.event("experiment", scope=label, **record)
    return record


def artifact_inventory(candidate):
    """Send the hashes and at most 4 KiB of text from this submission."""
    return inventory(candidate.artifacts, candidate.attributes, candidate.outputs)


def inventory(root, attributes, outputs):
    files = {path: attrs.copy() for path, attrs in attributes.items()}
    remaining = 4096
    for path, checksum in outputs.items():
        item = files[path]
        item["sha256"] = checksum
        if not remaining:
            continue
        with (root / path).open("rb") as stream:
            data = stream.read(remaining + 1)
        if b"\0" not in data:
            item.update(
                preview=data[:remaining].decode("utf-8", errors="replace"), truncated=len(data) > remaining
            )
            remaining -= min(len(data), remaining)
    return files
