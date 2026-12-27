import json
import unittest

from terminaltaskgenesis.protocols.return_format import examples, return_format


def obj(**fields):
    return dict(type="object", properties=fields, required=list(fields), additionalProperties=False)


class ReturnFormatTests(unittest.TestCase):
    def test_nested_maps_bounds_and_branch_examples(self):
        rule = obj(score=dict(type="number", minimum=1, maximum=10), grade=dict(enum=["ok", "bad"]))
        rule["properties"]["note"] = dict(type="string", minLength=2)
        scores = dict(type="object", propertyNames={"$ref": "#/$defs/id"},
                      additionalProperties=rule, minProperties=2)
        missing = dict(obj(missing=dict(type="string")), examples=[{"missing": "No data"}])
        schema = {"anyOf": [obj(scores=scores), missing], "$defs": {"id": dict(type="string", pattern="^[A-Z][0-9]$")}}
        success, failure = examples(schema)
        self.assertEqual(failure, {"missing": "No data"})
        self.assertEqual(len(success["scores"]), 2)
        for key, item in success["scores"].items():
            self.assertRegex(key, "^[A-Z][0-9]$")
            self.assertEqual(item, {"score": 1, "grade": "ok"})
        prompt = return_format(schema)
        self.assertTrue(prompt.startswith("# Return Format"))
        for token in ("note?", "minLength", "minimum", "maximum", "minProperties", "^[A-Z][0-9]$", '"bad"'):
            self.assertIn(token, prompt)

    def test_bounded_values_including_zero_and_negative_upper_bounds(self):
        schema = obj(short=dict(type="string", maxLength=0), enabled=dict(type="boolean"),
                     steps=dict(type="array", minItems=2, uniqueItems=True,
                                items=dict(type="integer", minimum=1.5, maximum=3)),
                     offset=dict(type="number", maximum=-0.5))
        self.assertEqual(examples(schema), [dict(short="", enabled=True, steps=[2, 3], offset=-0.5)])

    def test_wire_examples_keep_wrapper_nulls_and_array_sizes(self):
        row = obj(source=dict(type="string"), details={"anyOf": [obj(ok=dict(type="boolean")), dict(type="null")]})
        fields = obj(rows=dict(type="array", items=row, minItems=2, maxItems=2),
                     empty=dict(type="array", items=row, maxItems=0))
        schema = obj(answer={"anyOf": [fields, obj(missing=dict(type="string"))]})
        success, failure = examples(schema)
        self.assertEqual(len(success["answer"]["rows"]), 2)
        self.assertIsNone(success["answer"]["rows"][0]["details"])
        self.assertEqual(success["answer"]["empty"], [])
        self.assertIn("missing", failure["answer"])
        samples = [success, {"answer": {"missing": "Try again"}}]
        prompt = return_format(schema, samples)
        self.assertEqual([json.loads(line) for line in prompt.splitlines() if line.startswith("{")], samples)

    def test_repeated_ids_and_nested_references_share_one_definition(self):
        ids = [f"id{i}" for i in range(8)]
        checks = obj(**{key: {"$ref": "#/$defs/check"} for key in ids})
        schema = {"anyOf": [obj(checks=checks)], "$defs": {
            "check": obj(kind=dict(enum=["custom", "builtin"]), source={"$ref": "#/$defs/text"}),
            "text": dict(type="string", pattern=r"\S"),
        }}
        prompt = return_format(schema)
        self.assertEqual(prompt.count('"builtin"'), 1)
        self.assertEqual(prompt.count("source:"), 1)
        self.assertEqual(list(examples(schema)[0]["checks"]), ids)
        self.assertLess(len(prompt), 1000)
