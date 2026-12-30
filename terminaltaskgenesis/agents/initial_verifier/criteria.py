"""Names and keyword arguments of RewardKit's binary, data-only criteria."""

from pathlib import Path, PurePosixPath

from ...harness.invocation import resolve_case
from ...protocols.schemas import TEXT, choice, obj

# A Path denotes a workspace-relative JSON string. Worker owns command execution.
SCALAR = (str, bool, int, float, type(None))
BUILTINS = {
    "file_exists": dict(path=Path),
    "file_not_exists": dict(path=Path),
    "file_contains": dict(path=Path, text=str),
    "file_contains_regex": dict(path=Path, pattern=str),
    "file_matches": dict(path=Path, expected=str),
    "files_equal": dict(path1=Path, path2=Path),
    "json_key_equals": dict(path=Path, key=str, expected=SCALAR),
    "json_path_equals": dict(path=Path, json_path=str, expected=SCALAR),
    "csv_cell_equals": dict(path=Path, row=int, col=(int, str), expected=str),
    "sqlite_query_equals": dict(db_path=Path, query=str, expected=SCALAR),
    "image_size_equals": dict(path=Path, width=int, height=int),
    "xlsx_cell_equals": dict(path=Path, cell=str, expected=SCALAR, sheet=(str, type(None))),
}
JSON_TYPES = {str: "string", int: "integer", bool: "boolean", float: "number", type(None): "null"}


def arg_types(kind):
    if kind is Path:
        return (str,)
    return kind if isinstance(kind, tuple) else (kind,)


def builtin_schema(path):
    choices = []
    for function, fields in BUILTINS.items():
        args = {}
        for field, kind in fields.items():
            if kind is Path:
                args[field] = path
            else:
                types = [JSON_TYPES[t] for t in arg_types(kind) if t is not int or float not in arg_types(kind)]
                args[field] = {"type": types[0]} if len(types) == 1 else {"anyOf": [{"type": t} for t in types]}
        choices.append(obj(function=choice([function]), type=choice(["builtin"]), args=obj(**args)))
    return choices


def custom():
    return obj(type=choice(["custom"]), source=TEXT)


def validate_cases(entry, task, workspace):
    """Resolve only declared references. A test path is local to one execution."""
    files = set(workspace["files"])
    directories = set(workspace["directories"])
    for role in ("initial_state", "deliverables"):
        for name, spec in task[role].items():
            (files if spec["type"] == "file" else directories).add(name)
    roots = {PurePosixPath(p) for p in directories}
    tree = files | directories
    tree.update(str(p) for name in tuple(tree) for p in PurePosixPath(name).parents if p.parts)
    fixtures = entry["fixtures"]
    if entry["check"]["type"] == "builtin" and (entry["cases"] or fixtures):
        raise ValueError("A builtin takes no execution cases or private fixtures")

    def parents(name):
        return {str(p) for p in PurePosixPath(name).parents if p.parts}

    for path in fixtures:
        if parents(path).intersection(fixtures):
            raise ValueError(f"Fixture file cannot be a parent of {path!r}")

    if "invocation" in task:
        compiled = {}
        for case_id, case in entry["cases"].items():
            try:
                compiled[case_id] = resolve_case(task, case, fixtures)
            except ValueError as exc:
                raise ValueError(f"{case_id}: {exc}") from exc
        return compiled

    for case_id, case in entry["cases"].items():
        args = [x for x in case.get("argv", ()) if isinstance(x, dict)]
        implicit = case.get("implicit_files", ())
        outputs, staged = {}, set()
        for ref in implicit:
            if ref in args:
                raise ValueError(f"{case_id}: already in argv: {ref}")
        for ref in [*args, *implicit]:
            if "workspace" in ref:
                path = ref["workspace"]
                if path not in tree and roots.isdisjoint(PurePosixPath(path).parents):
                    raise ValueError(f"{case_id}: undeclared workspace path {path!r}")
            elif "fixture" in ref:
                path = ref["fixture"]
                if path not in fixtures:
                    raise ValueError(f"{case_id}: missing local fixture {path!r}")
                if path in tree or parents(path) & files:
                    raise ValueError(f"{case_id}: fixture conflicts with workspace at {path!r}")
                staged.add(path)
            else:
                name = ref["output"]
                path = ref.get("path", name)
                binding = (path, ref.get("raw", False))
                if outputs.setdefault(name, binding) != binding:
                    raise ValueError(f"{case_id}: conflicting bindings for {name!r}")
        paths = {path for path, raw in outputs.values()}
        if len(paths) != len(outputs):
            raise ValueError(f"{case_id}: distinct output keys cannot share a path")
        for path in paths:
            if path in staged or path in tree - files or parents(path) & (files | staged | paths):
                raise ValueError(f"{case_id}: conflicting output path {path!r}")
    return entry["cases"]
