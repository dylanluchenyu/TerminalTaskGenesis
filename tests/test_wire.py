"""The wire protocol must preserve the canonical reply through both directions."""

from copy import deepcopy
import json
from pathlib import Path
import unittest

from terminaltaskgenesis.protocols.return_format import examples
from terminaltaskgenesis.protocols.schemas import InvalidResponse, response_schema, validate
from terminaltaskgenesis.protocols.wire import decode, encode, parse_reply, prepare, wire_schema


def obj(**fields):
    return dict(type="object", properties=fields, required=list(fields), additionalProperties=False)


TEXT = {"type": "string"}
NULL = {"type": "null"}


class WireTests(unittest.TestCase):
    def test_real_planning_and_environment_schemas(self):
        agents = Path(__file__).resolve().parents[1] / "terminaltaskgenesis" / "agents"
        for agent in ("plan_agent", "env_agent"):
            primary = json.loads((agents / agent / "schema.json").read_text())
            defs = primary.pop("$defs")
            schema = {"anyOf": [primary, obj(missing=TEXT)], "$defs": defs}
            original = deepcopy(schema)
            wire, prompt = prepare(schema, "# Role\nTask")
            self.assertTrue(prompt.startswith("# Role\nTask"))
            self.assertEqual(prompt.count("# Return Format"), 1)
            samples = [json.loads(line) for line in prompt.splitlines() if line.startswith("{")]
            self.assertEqual(samples, [encode(s, schema) for s in examples(schema)])
            self.assertEqual([decode(row, schema) for row in samples], examples(schema))
            self.assertEqual(schema, original)
            self.assertEqual(wire["required"], ["answer"])
            self.assertEqual(set(wire["$defs"]), set(defs))
            for keyword in ("examples", "if", "then", "not", "dependentRequired", "propertyNames"):
                self.assertNotIn(f'"{keyword}":', json.dumps(wire))

    def test_instruction_constraints_hold_before_decode_and_point_to_the_right_field(self):
        native = response_schema("planning", {})
        strict = wire_schema(native)
        good = examples(native)[0]
        for comparison in (
            dict(operator="le"), dict(operator="ge", reference="5"),
            dict(operator="eq"), dict(operator="eq", reference="literal"),
            dict(operator="eq", reference=2, tolerance=0.5),
            dict(operator="eq", reference=2, justification="unused"),
        ):
            with self.subTest(comparison=comparison):
                bad = deepcopy(good)
                bad["task_instruction"]["success_criteria"]["keys"].update(comparison)
                with self.assertRaises(InvalidResponse) as caught:
                    validate(native, bad)
                self.assertEqual(caught.exception.feedback["field"][:3],
                                 ["task_instruction", "success_criteria", "keys"])
                if comparison["operator"] != "eq":
                    self.assertEqual(caught.exception.feedback["field"][-1], "reference")
                message = encode(good, native)
                rule = message["answer"]["task_instruction"]["success_criteria"][0]["value"]
                rule.update(comparison)
                with self.assertRaises(InvalidResponse):
                    validate(strict, message)
        for operator in ("ge", "le", "eq"):
            for tolerance in ({}, {"tolerance": 0, "justification": "Exact measurement"}):
                rule = good["task_instruction"]["success_criteria"]["keys"]
                rule.clear()
                rule.update(text="Measure", operator=operator, reference=1, **tolerance)
                self.assertEqual(decode(encode(good, native), native), good)
        message = encode(good, native)
        entry = message["answer"]["task_instruction"]["initial_state"][0]["value"]
        entry.update(type="directory", content="")
        with self.assertRaises(InvalidResponse):
            validate(strict, message)

    def test_criterion_text_and_file_schemas_have_separate_wire_shapes(self):
        native = response_schema("planning", {})
        plan = examples(native)[0]
        message = encode(plan, native)
        task = message["answer"]["task_instruction"]
        self.assertEqual(set(task["success_criteria"][0]["value"]), {"text"})
        entry = task["deliverables"][0]["value"]
        self.assertEqual(entry["output_schema"]["type"], "object")
        self.assertEqual(decode(message, native), plan)
        entry["type"] = "directory"
        with self.assertRaises(InvalidResponse):
            validate(wire_schema(native), message)

    def test_paths_are_checked_before_use_and_dotfiles_are_valid(self):
        native = response_schema("planning", {})
        for path in ("../item", "outer/../item", "outer/./item", ".", "outer/..", "real//item", "/absolute"):
            with self.subTest(path=path):
                message = encode(examples(native)[0], native)
                message["answer"]["task_instruction"]["initial_state"][0]["key"] = path
                with self.assertRaises(InvalidResponse):
                    decode(message, native)
        message = encode(examples(native)[0], native)
        message["answer"]["task_instruction"]["initial_state"][0]["key"] = ".data/sub..part"
        self.assertIn(".data/sub..part", decode(message, native)["task_instruction"]["initial_state"])

    def test_nested_optional_fields_and_required_null_are_distinct(self):
        payload = obj(value={"anyOf": [TEXT, NULL]})
        payload["properties"]["note"] = TEXT
        rows = dict(type="object", additionalProperties={"$ref": "#/$defs/data"},
                    propertyNames=dict(enum=["first", "second"]))
        schema = {
            "anyOf": [obj(result={"$ref": "#/$defs/rows", "minProperties": 1})],
            "$defs": {"rows": rows, "data": payload},
        }
        data = dict(result={"first": {"value": None}, "second": {"value": "ok", "note": ""}})
        reply = encode(data, schema)
        self.assertEqual(reply["answer"]["result"], [
            {"key": "first", "value": None, "note": None},
            {"key": "second", "value": "ok", "note": ""},
        ])
        field = wire_schema(schema)["properties"]["answer"]["anyOf"][0]["properties"]["result"]
        self.assertEqual(field["minItems"], 1)
        self.assertEqual(field["items"]["properties"]["key"]["type"], "string")
        self.assertEqual(decode(reply, schema), data)
        reply["answer"]["result"].append(reply["answer"]["result"][0])
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            decode(reply, schema)

    def test_selects_by_branch_schema_and_keeps_fixed_objects(self):
        files = dict(type="object", additionalProperties=TEXT)
        choice = {"anyOf": [obj(mode=dict(enum=["list"]), data=dict(type="array", items=TEXT)),
                            obj(mode=dict(enum=["map"]), data=files)]}
        schema = {"anyOf": [obj(checks=obj(a={"$ref": "#/$defs/check"}))], "$defs": {"check": choice}}
        for item in (dict(mode="map", data={"k": "x"}), dict(mode="list", data=["x"])):
            data = dict(checks={"a": item})
            wire = encode(data, schema)
            actual = wire["answer"]["checks"]["a"]["data"]
            self.assertEqual(actual, [{"key": "k", "value": "x"}] if item["mode"] == "map" else ["x"])
            self.assertEqual(decode(wire, schema), data)

    def test_map_items_can_have_their_own_key_and_value(self):
        entries = dict(type="object", additionalProperties=obj(key=TEXT, value=TEXT))
        schema = {"anyOf": [obj(entries=entries)]}
        for data in ({"entries": {}}, {"entries": {"a": {"key": "b", "value": "text"}}}):
            self.assertEqual(decode(encode(data, schema), schema), data)

    def test_bad_json_and_duplicate_keys_keep_the_original_output(self):
        schema = {"anyOf": [obj(query=TEXT)]}
        for raw in ('{"answer":', '{"answer":{"query":"first","query":"second"}}'):
            with self.assertRaises(InvalidResponse) as error:
                parse_reply(raw, schema)
            self.assertEqual(error.exception.value, raw)
            self.assertEqual(error.exception.feedback["kind"], "format")

    def test_decode_rejects_invalid_wire_and_canonical_values(self):
        files = dict(type="object", additionalProperties=TEXT,
                     propertyNames=dict(type="string", **{"not": {"pattern": "^/"}}))
        schema = {"anyOf": [obj(files=files)]}
        for reply in [
            dict(answer=dict(files=[]), extra=0),
            dict(answer=dict(files=[dict(key="file")])),
            dict(answer=dict(files=[dict(key="/outside", value="x")])),
        ]:
            with self.subTest(reply=reply), self.assertRaises(ValueError):
                decode(reply, schema)
