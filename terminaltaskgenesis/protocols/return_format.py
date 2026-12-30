"""Compact prompt notation and JSON examples for the agent response schemas."""

import json
import math
import re


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def examples(schema):
    """Use a supplied example for complex branches, otherwise build a small one."""
    def sample(node, index=0):
        if "$ref" in node:
            definition = schema["$defs"][node["$ref"].split("/")[-1]]
            return sample({**definition, **{k: v for k, v in node.items() if k != "$ref"}}, index)
        if node.get("examples"):
            # A schema edit can invalidate an older illustrative value.
            from jsonschema import Draft202012Validator
            value = node["examples"][0]
            if Draft202012Validator(schema).evolve(schema=node).is_valid(value):
                return value
        if "enum" in node:
            return node["enum"][index % len(node["enum"])]
        if "anyOf" in node:
            choices = node["anyOf"]
            return None if any(c.get("type") == "null" for c in choices) else sample(choices[0], index)
        kind = node.get("type", "string")
        if kind == "object":
            fields = node.get("properties", {})
            extra = node.get("additionalProperties")
            show_key = isinstance(extra, dict) and node.get("maxProperties") != 0
            count = node.get("minProperties", int(show_key))
            result = {k: sample(fields[k], index) for k in node.get("required", [])}
            for key, field in fields.items():
                if key not in result and (len(result) < count or field.get("examples")):
                    result[key] = sample(field, index)
            for i in range(len(result), count):
                result[sample(node.get("propertyNames", {}), i)] = sample(extra)
            if len(result) >= count:
                return result
        elif kind == "array":
            count = node.get("minItems", 0 if node.get("maxItems") == 0 else 1)
            return [sample(node["items"], i) for i in range(count)]
        elif kind in ("integer", "number"):
            low = node.get("minimum", 0)
            value = math.ceil(low) + index if kind == "integer" else low + index
            high = node.get("maximum", value)
            return min(value, math.floor(high) if kind == "integer" else high)
        elif kind == "boolean":
            return index % 2 == 0
        elif kind == "null":
            return None
        else:
            pattern = node.get("pattern", "")
            forbidden = node.get("not", {}).get("pattern")
            for value in (f"x{index or ''}", f"A{index + 1}", f"R{index + 1}", str(index + 1)):
                value = value.ljust(node.get("minLength", 0), "x")[:node.get("maxLength")]
                if re.search(pattern, value) and (forbidden is None or not re.search(forbidden, value)):
                    return value
        raise ValueError(f"Supply a schema example for {node!r}")

    answer = schema.get("properties", {}).get("answer")
    if answer and "anyOf" in answer:
        return [{"answer": sample(branch)} for branch in answer["anyOf"]]
    return [sample(branch) for branch in schema.get("anyOf", [schema])]


def prompt_examples(schema):
    return schema["examples"] if "examples" in schema else examples(schema)


def return_format(schema, samples=None):
    """Render the exact response shape, optionally with transport-encoded examples."""
    refs = []

    def shape(node):
        if "$ref" in node:
            text = node["$ref"].split("/")[-1]
            if text not in refs:
                refs.append(text)
        elif "enum" in node:
            text = " | ".join(map(_json, node["enum"]))
        elif "anyOf" in node:
            options = [shape(option) for option in node["anyOf"]]
            separator = "\n  | " if sum(map(len, options)) > 120 else " | "
            text = separator.join(options)
        elif node.get("type") == "array":
            text = "[" + shape(node["items"]) + "]"
            if "description" in node:
                text += " (" + node["description"] + ")"
        elif node.get("type") == "object":
            groups = {}
            for key, field in node.get("properties", {}).items():
                name = key if key.isidentifier() else _json(key)
                if key not in node.get("required", []):
                    name += "?"
                groups.setdefault(shape(field), []).append(name)
            fields = [f"{', '.join(names)}: {kind}" for kind, names in groups.items()]
            extra = node.get("additionalProperties")
            if isinstance(extra, dict):
                key = shape(node.get("propertyNames", {"type": "string"}))
                fields.append(f"[key: {key}]: {shape(extra)}")
            text = "{" + ", ".join(fields) + "}"
        else:
            text = node.get("type", "string")
        limits = ("minItems", "maxItems", "minProperties", "maxProperties", "minLength", "maxLength",
                  "minimum", "maximum", "uniqueItems", "contains", "maxContains", "pattern", "not",
                  "if", "then", "dependentRequired")
        rules = [key + "=" + _json(node[key]) for key in limits if key in node]
        return text + (" (" + ", ".join(rules) + ")" if rules else "")

    lines = [
        "# Return Format",
        "Return one JSON object without Markdown or extra keys. ? marks optional keys. "
        "Grouped keys share a type. | separates alternatives.",
        "Reply = " + shape(schema),
    ]
    for name in refs:  # Nested definitions may add more references.
        lines.append(name + " = " + shape(schema["$defs"][name]))
    if samples is None:
        samples = prompt_examples(schema)
    if samples:
        lines.append("Example replies (choose one shape and supply your own values)")
        lines.extend(map(_json, samples))
    return "\n".join(lines)
