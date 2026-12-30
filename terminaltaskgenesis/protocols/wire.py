"""Translate canonical replies to and from strict structured JSON output."""

import json

from jsonschema import Draft202012Validator

from .return_format import prompt_examples, return_format
from .schemas import InvalidResponse, obj, unique, validate


def _resolve(node, defs):
    while "$ref" in node:
        base = defs[node["$ref"].split("/")[-1]]
        node = {**base, **{key: value for key, value in node.items() if key != "$ref"}}
    return node


def _flat(item, defs):
    # A payload with its own key must stay inside value to avoid overwriting the row key.
    fields = _resolve(item, defs).get("properties")
    return fields is not None and "key" not in fields


def _option(option, choices):
    # A map normally travels as rows. In a union with literal arrays, even []
    # would be ambiguous, so give just that map branch an explicit envelope.
    if isinstance(option.get("additionalProperties"), dict) and any(c.get("type") == "array" for c in choices):
        return obj(entries=option)
    return option


def _strict(node, defs):
    if "$ref" in node and len(node) == 1:
        return dict(node)
    node = _resolve(node, defs)
    # Conditional object shapes must be authored as alternatives in the canonical
    # contract. A lossy translation here would silently allow invalid combinations.
    if any(k in node for k in ("if", "then", "else", "dependentRequired", "oneOf", "allOf")):
        raise ValueError("Use explicit anyOf branches for conditional reply shapes")
    if "anyOf" in node:
        choices = node["anyOf"]
        return {"anyOf": [_strict(_option(option, choices), defs) for option in choices]}
    if node.get("type") == "object":
        item = node.get("additionalProperties")
        if isinstance(item, dict):
            key = _strict(node.get("propertyNames", {"type": "string"}), defs)
            if _flat(item, defs):
                fields = _strict(_resolve(item, defs), defs)["properties"]
            else:
                fields = {"value": _strict(item, defs)}
            rows = dict(type="array", items=obj(key=key, **fields))
            if node.get("required"):
                rows["description"] = "Required keys checked on decode: " + json.dumps(node["required"], ensure_ascii=False)
            for bound in ("min", "max"):
                if bound + "Properties" in node:
                    rows[bound + "Items"] = node[bound + "Properties"]
            return rows
        fields = {}
        for key, spec in node["properties"].items():
            field = _strict(spec, defs)
            if key not in node.get("required", []):
                choices = field.get("anyOf", [field])
                if not any(c.get("type") == "null" for c in choices):
                    field = {"anyOf": [*choices, {"type": "null"}]}
            fields[key] = field
        return obj(**fields)
    allowed = ("type", "enum", "pattern", "description", "minLength", "maxLength", "minimum",
               "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "minItems", "maxItems")
    field = {k: node[k] for k in allowed if k in node}
    # Strict transports lack 'not'. Preserve simple exclusions as guidance and
    # enforce them on the decoded value, without translating them into lookaheads.
    if "not" in node:
        exclusion = "Excluded by native validation: " + json.dumps(node["not"])
        field["description"] = (field.get("description", "") + " " + exclusion).strip()
    field.setdefault("type", "string")
    if "items" in node:
        field["items"] = _strict(node["items"], defs)
        # Codex strict mode cannot enforce these array constraints. Decode
        # validates them with the canonical schema, including nullable type pairs.
        deferred = {k: node[k] for k in ("contains", "maxContains", "uniqueItems") if k in node}
        if deferred:
            field["description"] = "Checked on decode: " + json.dumps(deferred, separators=(",", ":"))
    return field


def wire_schema(canonical):
    defs = canonical.get("$defs", {})
    wire = obj(answer=_strict(canonical, defs))
    if defs:
        wire["$defs"] = {name: _strict(node, defs) for name, node in defs.items()}
    return wire


def _convert(value, canonical, wire=None):
    decoding = wire is not None
    defs = canonical.get("$defs", {})
    validator = Draft202012Validator(wire if decoding else canonical)

    def convert(data, node):
        node = _resolve(node, defs)
        if "anyOf" in node:
            for option in node["anyOf"]:
                wire_option = _option(option, node["anyOf"])
                branch = _strict(wire_option, defs) if decoding else option
                if validator.evolve(schema=branch).is_valid(data):
                    if wire_option is not option:
                        return convert(data["entries"], option) if decoding else {"entries": convert(data, option)}
                    return convert(data, option)
            raise ValueError("No matching response branch")
        if node.get("type") == "array":
            return [convert(item, node["items"]) for item in data]
        if node.get("type") != "object":
            return data
        item = node.get("additionalProperties")
        if isinstance(item, dict):
            flat = _flat(item, defs)
            if decoding:
                result = {}
                for row in data:
                    key = row["key"]
                    if key in result:
                        raise ValueError(f"Duplicate row key {key!r}")
                    payload = {k: v for k, v in row.items() if k != "key"} if flat else row["value"]
                    result[key] = convert(payload, item)
                return result
            rows = []
            for key, value in data.items():
                payload = convert(value, item)
                rows.append({"key": key, **payload} if flat else {"key": key, "value": payload})
            return rows
        fields = {}
        for key, spec in node["properties"].items():
            if key not in node.get("required", []) and data.get(key) is None:
                if not decoding:
                    fields[key] = None
            else:
                fields[key] = convert(data[key], spec)
        return fields

    return convert(value, canonical)


def encode(value, canonical):
    return {"answer": _convert(value, canonical)}


def decode(reply, canonical):
    wire = wire_schema(canonical)
    validate(wire, reply)
    value = _convert(reply["answer"], canonical, wire)
    validate(canonical, value)
    return value


def parse_reply(raw, canonical):
    """Keep syntax, duplicate-key and shape errors separate from transport failures."""
    try:
        return decode(json.loads(raw, object_pairs_hook=unique), canonical)
    except InvalidResponse:
        raise
    except (ValueError, TypeError) as exc:
        raise InvalidResponse(str(exc), raw) from exc


def prepare(canonical, prompt):
    wire = wire_schema(canonical)
    samples = [encode(value, canonical) for value in prompt_examples(canonical)]
    instructions = (
        "For maps encoded as rows, use the exact keys without duplicates. "
        "Use null for omitted optional fields."
    )
    return wire, "\n\n".join((prompt.rstrip(), instructions, return_format(wire, samples=samples)))
