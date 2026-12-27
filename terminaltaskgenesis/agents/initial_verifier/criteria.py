"""Names and keyword arguments of RewardKit's binary, data-only criteria."""

from pathlib import Path

from ...protocols.schemas import TEXT, choice, contract, obj, optional, validate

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


def builtin_schema(path, *, bound=False):
    choices = []
    for function, fields in BUILTINS.items():
        args = {}
        for field, kind in fields.items():
            if kind is Path:
                if not bound or field != primary_path(function):
                    args[field] = path
            else:
                types = [JSON_TYPES[t] for t in arg_types(kind) if t is not int or float not in arg_types(kind)]
                args[field] = {"type": types[0]} if len(types) == 1 else {"anyOf": [{"type": t} for t in types]}
        choices.append(obj(function=choice([function]), type=choice(["builtin"]), args=obj(**args)))
    return choices


def custom(*, scoped=False):
    fields = dict(type=choice(["custom"]), source=dict(TEXT, examples=["return measure(workspace)"]))
    if scoped:
        return optional(obj(**fields, output_scope=choice(["criterion"])), "output_scope")
    return obj(**fields)


def validate_check(check, numeric=False, *, scoped=False):
    """Check a fully bound criterion before embedding its arguments in Python."""
    if numeric or (isinstance(check, dict) and check.get("type") == "custom"):
        validate(custom(scoped=scoped), check)
    else:
        path = contract("plan_agent")["$defs"]["path"]
        validate({"anyOf": builtin_schema(path)}, check)


def primary_path(function):
    """The registry lists RewardKit's subject before any comparison path."""
    return next(k for k, kind in BUILTINS[function].items() if kind is Path)


def bind_paths(checks, task):
    """Supply file targets from Planning, leaving directory member selection explicit."""
    result = dict(checks)
    for key, check in checks.items():
        if check["type"] != "builtin":
            continue
        path = task["success_criteria"][key]["artifact"]
        field = primary_path(check["function"])
        args = check["args"]
        if task["deliverables"][path]["type"] == "file":
            result[key] = dict(check, args={field: path, **args})
        elif args[field] != path and Path(path) not in Path(args[field]).parents:
            raise ValueError(f"{key} must check a path within {path!r}")
    return result
