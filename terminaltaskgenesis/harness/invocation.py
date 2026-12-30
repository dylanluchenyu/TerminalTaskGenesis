"""Bind permitted case values to the public argv. No model supplies a second command."""

from pathlib import PurePosixPath

from ..protocols.schemas import S, choice, contract, obj, optional


def case_schema(task):
    """Only the public slots that can change are available to a test author."""
    invocation = task["invocation"]
    definitions = contract("plan_agent")["$defs"]
    path = definitions["path"]
    args = {}
    for item in invocation["argv"]:
        if isinstance(item, str) or "deliverable" in item:
            continue
        if "parameter" in item:
            args[item["parameter"]] = choice(item["choices"]) if "choices" in item else definitions["token"]
        elif "input_file" in item or "input_dir" in item:
            fields = {}
            if item.get("variable"):
                fields["path"] = path
            if item.get("replaceable"):
                fields["fixture"] = path
            if fields:
                args[item.get("input_file") or item["input_dir"]] = optional(obj(**fields), *fields)
        elif item.get("variable"):
            args[item.get("output_file") or item["output_dir"]] = path
    fields = {}
    if args:
        fields["args"] = optional(obj(**args), *args)
    if invocation.get("stdin"):
        fields["stdin"] = S
    return optional(obj(**fields), *fields)


def resolve_case(task, case, fixtures):
    """Compile a validated test into literal argv and a per-run file transfer list."""
    args = case.get("args", {})
    runtime = task["runtime_outputs"]
    argv, transfers, reset = [], [], []
    outputs = {p: p for p, spec in runtime.items() if spec["type"] == "file"}
    reserved = {**task["initial_state"], **task["deliverables"]}
    files = {p for p, spec in reserved.items() if spec["type"] == "file"}
    destinations = {}
    protected = set(task["deliverables"])
    protected.update(str(parent) for p in task["deliverables"] for parent in PurePosixPath(p).parents)

    for item in task["invocation"]["argv"]:
        if isinstance(item, str):
            argv.append(item)
            continue
        if "deliverable" in item:
            argv.append(item["deliverable"] if argv else "./" + item["deliverable"])
            continue
        if "parameter" in item:
            argv.append(args.get(item["parameter"], item["default"]))
            continue

        is_input = "input_file" in item or "input_dir" in item
        directory = "input_dir" in item or "output_dir" in item
        key = next(item[k] for k in ("input_file", "input_dir", "output_file", "output_dir") if k in item)
        change = args.get(key, {}) if is_input else {}
        dest = change.get("path", key) if is_input else args.get(key, key)
        argv.append(dest)
        if dest != key:
            if dest in reserved or any(str(p) in files for p in PurePosixPath(dest).parents):
                raise ValueError(f"Path {dest!r} conflicts with a workspace entry")
            if "input_dir" in item and PurePosixPath(key) in PurePosixPath(dest).parents:
                raise ValueError(f"Cannot move {key!r} inside itself")
        if dest in destinations and destinations[dest] != key:
            raise ValueError(f"Arguments share destination {dest!r}")
        destinations[dest] = key
        if not directory:
            files.add(dest)
        if is_input and ("fixture" in change or dest != key) and dest in protected:
            raise ValueError(f"Test input would replace a submission at {dest!r}")

        if "fixture" in change:
            source = change["fixture"]
            if directory:
                members = [p for p in fixtures if PurePosixPath(source) in PurePosixPath(p).parents]
                if not members:
                    raise ValueError(f"No files in fixture directory {source!r}")
                reset.append(dest)
                for name in members:
                    path = PurePosixPath(dest) / PurePosixPath(name).relative_to(source)
                    transfers.append(dict(fixture=name, path=str(path), replace=False))
            elif source in fixtures:
                transfers.append(dict(fixture=source, path=dest, replace=dest == key))
            else:
                raise ValueError(f"Missing fixture {source!r}")
        elif is_input and dest != key:
            transfers.append(dict(workspace=key, path=dest))

        if not is_input or key in runtime:
            if not directory:
                outputs[key] = dest
            else:
                for name in outputs:
                    if PurePosixPath(key) in PurePosixPath(name).parents:
                        outputs[name] = str(PurePosixPath(dest) / PurePosixPath(name).relative_to(key))

    paths = set(outputs.values())
    if len(paths) != len(outputs):
        raise ValueError("Multiple runtime files map to the same path")
    for path in paths | destinations.keys():
        if any(str(p) in paths or str(p) in files for p in PurePosixPath(path).parents):
            raise ValueError(f"A file cannot contain {path!r}")
    for key, path in outputs.items():
        if (path != key and path in reserved) or destinations.get(path, key) != key:
            raise ValueError(f"Output {key!r} would overwrite {path!r}")
        transfers.append(dict(output=key, path=path, raw=key in case.get("raw", ())))
    result = dict(argv=argv, implicit_files=transfers)
    if reset:
        result["reset_dirs"] = reset
    for field in ("stdin", "timeout_sec"):
        if field in case:
            result[field] = case[field]
    return result
