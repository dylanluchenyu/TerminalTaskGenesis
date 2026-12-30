"""The CLI wire format and Harbor use the same typed public instruction."""

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json
import unittest

from jsonschema import Draft202012Validator

from test_agent_protocol import repair_requests
from terminaltaskgenesis.agents.plan_agent import PlanningAgent, public_condition, render_instruction, validate_instruction
from terminaltaskgenesis.llm.codex_cli import decode, schema
from terminaltaskgenesis.harness.core import Problem, Run
from terminaltaskgenesis.protocols.schemas import response_schema
from terminaltaskgenesis.harness.task import freeze
from terminaltaskgenesis.protocols.inputs import input_schema
from terminaltaskgenesis.protocols.wire import encode, prepare


def proposal():
    task = dict(
        objective="Build the tool.",
        initial_state={},
        deliverables={"bundle": dict(type="directory", description="The submitted tool.")},
        runtime_outputs={
            "reports": dict(
                type="directory", producer="bundle", description="One report per event.",
                when="matching events exist",
            )
        },
        success_criteria={
            "exports": dict(text="Produce matching reports.")
        },
    )
    return encode(dict(task_instruction=task), response_schema("planning", {}))


class InvocationProtocolTests(unittest.TestCase):
    def setUp(self):
        self.entry = {"deliverable": "analyze"}
        self.task = dict(
            objective="Produce two reports from a collection.",
            initial_state={"source records": dict(type="directory", description="Input records."),
                           "config": dict(type="file", description="Options.")},
            deliverables={"analyze": dict(type="file", description="Program."),
                          "notes": dict(type="file", description="Usage notes.")},
            runtime_outputs={p: dict(type="file", description="Report.", producer="analyze")
                             for p in ("reports/a", "reports/daily/b")},
            invocation=dict(argv=[
                "sh", self.entry, {"input_dir": "source records", "variable": True},
                {"input_file": "config", "replaceable": True},
                "--mode", dict(parameter="mode", default="brief", choices=["brief", "long form"]),
                "--label", dict(parameter="name", default=""),
                {"output_dir": "reports", "variable": True},
            ], stdin=True),
            success_criteria=dict(reports=dict(text="Generate both reports.")),
        )

    def test_public_invocation_round_trips_and_renders_the_default_command(self):
        task = self.task
        validate_instruction(task)
        plan = dict(task_instruction=task)
        contract = response_schema("planning", {})
        wire, prompt = prepare(contract, "Plan")
        encoded = encode(plan, contract)
        Draft202012Validator(wire).validate(encoded)
        self.assertEqual(decode(encoded, contract), plan)
        for key in ("invocation", "argv", "replaceable", "parameter", "choices"):
            self.assertIn(key, prompt)
        for role in ("environment", "verifier", "solution", "solution_judge", "refinement"):
            defs = input_schema(role)["$defs"]
            Draft202012Validator({"$defs": defs, "$ref": "#/$defs/task"}).validate(task)
        text = render_instruction(task)
        self.assertIn("sh analyze 'source records' config --mode brief --label '' reports", text)
        for detail in ("long form", "standard input", "relative path", "input contents"):
            self.assertIn(detail, text)
        task["invocation"] = dict(argv=[self.entry])
        validate_instruction(task)
        self.assertIn("\n./analyze\n", render_instruction(task))
        del task["invocation"]
        validate_instruction(task)
        self.assertNotIn("## Invocation", render_instruction(task))

    def test_ambiguous_and_invalid_argument_bindings_are_rejected_by_planning(self):
        for bad in (
            [{"input_file": "source records"}], [{"input_dir": "reports"}],
            [{"deliverable": "missing"}], [{"input_file": "config", "variable": 1}],
            [{"output_file": "reports"}], [{"output_dir": "absent"}],
            [{"output_file": "reports/a", "replaceable": True}],
            [{"input_dir": "source records", "output_dir": "reports"}],
            [{"output_dir": "reports"}, {"output_file": "reports/daily/b"}],
            [{"output_dir": "reports/daily"}, {"output_dir": "reports"}],
            [{"input_file": "config"}, {"parameter": "config", "default": "x"}],
            [{"parameter": "mode", "default": "a", "choices": ["b"]}],
            [{"parameter": "mode", "default": "a", "choices": []}],
            ["flag\0value"], [{"parameter": "x", "default": "bad\0value"}],
        ):
            with self.subTest(args=bad), self.assertRaises(Problem):
                validate_instruction(dict(self.task, invocation=dict(argv=[self.entry, *bad])))
        for argv in ([], ["analyze"], [{"deliverable": "notes"}], ["", self.entry],
                     [dict(parameter="executable", default="sh"), self.entry]):
            with self.subTest(argv=argv), self.assertRaises(Problem):
                validate_instruction(dict(self.task, invocation=dict(argv=argv)))

    def test_an_in_place_input_can_stand_for_the_runtime_output(self):
        self.task["runtime_outputs"]["config"] = dict(
            type="file", producer="analyze", description="Updated options.")
        validate_instruction(self.task)
        self.task["invocation"]["argv"].append({"output_file": "config"})
        with self.assertRaises(Problem):
            validate_instruction(self.task)

    def planning_context(self, *replies):
        from unittest.mock import Mock
        from terminaltaskgenesis.llm.model import MODEL_REQUESTS

        root = self.enterContext(TemporaryDirectory())
        model = Mock(request_gate=MODEL_REQUESTS, side_effect=deepcopy(replies))
        ctx = Run(Path(root), "Reports", model, None, stage="planning")
        ctx.folder.mkdir()
        ctx.idea = dict(task_idea=dict(problem="Reports", initial_state="Records",
                                       operation="Aggregate", outcome="Summary"),
                        materials={"S": dict(url="local", quote="Reports", fact="Summaries")})
        return ctx

    def test_bad_invocation_is_corrected_without_rewriting_other_fields(self):
        previous = deepcopy(self.task)
        previous["invocation"]["argv"][2]["input_dir"] = "unknown"
        patch = dict(task_instruction=dict(invocation=self.task["invocation"]))
        ctx = self.planning_context(dict(task_instruction=previous), patch)
        PlanningAgent().run(ctx)
        self.assertEqual(ctx.plan["task_instruction"], self.task)
        request = ctx.model.call_args.args[2]
        self.assertEqual(request["feedback"]["field"], ["task_instruction", "invocation", "argv", 2, "input_dir"])
        self.assertEqual(request["feedback"]["options"], ["source records"])
        self.assertEqual(request["previous"]["task_instruction"], previous)
        schema = response_schema("planning", request)
        self.assertEqual(decode(encode(patch, schema), schema), patch)
        with self.assertRaises(ValueError):
            encode(dict(task_instruction=self.task), schema)

    def test_clarification_replaces_invocation_and_can_request_a_rebuild(self):
        issue = dict(criterion="reports", issue="Invocation", impact="Input source unclear.")
        invocation = dict(argv=[self.entry, {"input_file": "config"}])
        for rebuild in (True, False):
            with self.subTest(rebuild=rebuild):
                changes = dict(invocation=invocation, success_criteria=self.task["success_criteria"])
                patch = dict(task_instruction=changes, rebuild_environment=rebuild)
                ctx = self.planning_context(patch)
                ctx.plan = dict(task_instruction=self.task)
                ctx.image = "built"
                ctx.feedback = dict(target="planning", feedback=dict(needs_planning=[issue]))
                PlanningAgent().run(ctx)
                self.assertEqual(ctx.plan["task_instruction"], dict(self.task, invocation=invocation))
                self.assertEqual(ctx.image, "" if rebuild else "built")


class TaskProtocolTests(unittest.TestCase):
    def test_output_schema_is_public_and_round_trips_in_generated_examples(self):
        from terminaltaskgenesis.protocols.schemas import validate

        native = response_schema("planning", {})
        plan = decode(proposal(), native)
        task = plan["task_instruction"]
        item = dict(
            type="object", description="One measurement.",
            properties={
                "sensor": dict(type="string", description="Sensor identifier."),
                "samples": dict(type="integer", description="Number of observations."),
                "valid": dict(type="boolean", description="All observations are usable."),
                "mean": dict(type="number", description="Arithmetic mean."),
                "missing": dict(type="null", description="Optional marker for missing metadata."),
            },
            required=["sensor", "samples", "valid", "mean"], additionalProperties=False,
        )
        spec = dict(type="object", description="Measurements keyed by batch.", properties={}, required=[],
                    additionalProperties=dict(type="array", description="Readings in time order.", items=item))
        task["runtime_outputs"]["reports"].update(type="file", output_schema=spec)
        validate_instruction(task)
        native["anyOf"][0]["examples"] = [plan]
        wire, message = prepare(native, "Define the public task.")
        self.assertEqual(wire, schema("planning", {}))
        validate(native, plan)
        reply = encode(plan, native)
        validate(wire, reply)
        self.assertEqual(decode(reply, native), plan)
        self.assertIn("output_schema", message)
        self.assertIn("Number of observations.", message)
        markdown = render_instruction(task)
        for field in ("samples", "integer", "Number of observations.", "Readings in time order."):
            self.assertIn(field, markdown)

    def test_nullable_fields_round_trip_without_turning_omissions_into_null_data(self):
        measurement = dict(type=["integer", "null"], minimum=0, maximum=100,
                           description="Measured percentage or unknown.")
        status = dict(type=["null", "string"], enum=["open", "null", None],
                      description="Status code or unknown.")
        row = dict(type=["object", "null"], description="A reading.", required=["reading"],
                   properties=dict(reading=measurement, status=status), additionalProperties=False)
        spec = dict(type=["array", "null"], items=row, minItems=1, maxItems=2,
                    description="Readings for this period.")
        native = response_schema("planning", {})
        plan = decode(proposal(), native)
        task = plan["task_instruction"]
        task["runtime_outputs"]["reports"].update(type="file", output_schema=spec)
        validate_instruction(task)
        validator = Draft202012Validator(spec)
        for valid in (None, [None], [{"reading": None}], [{"reading": 0, "status": None}],
                      [{"reading": 100, "status": "null"}, {"reading": 22, "status": "open"}]):
            validator.validate(valid)
        for invalid in ([], [None] * 3, [{}], [{"reading": "null"}], [{"reading": False}],
                        [{"reading": -1}], [{"reading": 101}], [{"reading": 0, "status": "closed"}]):
            self.assertFalse(validator.is_valid(invalid), invalid)

        wire, prompt = prepare(native, "Plan")
        for keyword in ("enum", "minimum", "maximum", "minItems", "maxItems"):
            self.assertIn(keyword, prompt)
        message = encode(plan, native)
        Draft202012Validator(wire).validate(message)
        encoded = message["answer"]["task_instruction"]["runtime_outputs"][0]["value"]["output_schema"]
        self.assertIsNone(encoded["enum"])
        self.assertEqual(decode(message, native), plan)
        # Strict CLI only constrains array size and member names. The canonical
        # validator must still reject a pair without exactly one null type.
        for pair in (["array", "array"], ["null", "null"]):
            encoded["type"] = pair
            with self.assertRaises(ValueError):
                decode(message, native)
        self.assertEqual(json.loads(render_instruction(task).split("```json\n")[1].split("```")[0]), spec)
        for role in ("environment", "verifier", "solution_judge", "refinement"):
            definitions = input_schema(role)["$defs"]
            Draft202012Validator({"$defs": definitions, "$ref": "#/$defs/task"}).validate(task)
        issues = [dict(criterion="exports", issue="Missing format", impact="Unclear output")]
        repair = response_schema("planning", dict(previous=plan, feedback=dict(needs_planning=issues)))
        patch = dict(task_instruction=dict(success_criteria=task["success_criteria"]), rebuild_environment=False)
        self.assertEqual(decode(encode(patch, repair), repair), patch)

    def test_nested_constraints_reject_contradictory_declarations(self):
        task = decode(proposal(), response_schema("planning", {}))["task_instruction"]
        task["deliverables"]["bundle"]["type"] = "file"
        file = task["deliverables"]["bundle"]
        number = dict(type=["number", "null"], minimum=-1.25, maximum=0, description="Offset.")
        scores = dict(type=["null", "array"], description="Offsets.", items=number, minItems=0, maxItems=0)
        group = dict(type=["object", "null"], description="Samples.", properties={}, required=[],
                     additionalProperties=scores)
        file["output_schema"] = group
        validate_instruction(task)
        for invalid in (
            dict(number, type=["integer", "number"]), dict(number, type=["null", "null"]),
            dict(number, minimum=0.01), dict(number, maximum=True), dict(number, enum=[]),
            dict(number, enum=[0, 0]),
            dict(number, enum=[None, "null"]), dict(number, enum=[0, 1]), dict(number, minItems=1),
            dict(scores, minItems=-1), dict(scores, minItems=0.5), dict(scores, minItems=1),
            dict(scores, maximum=3), dict(group, required=["absent"]),
            dict(type="string", description="Key.", enum=[False]),
        ):
            with self.subTest(schema=invalid), self.assertRaises(Problem):
                file["output_schema"] = dict(group, additionalProperties=dict(scores, items=invalid))
                validate_instruction(task)

    def test_enum_literals_preserve_objects_arrays_and_native_scalar_types(self):
        native = response_schema("planning", {})
        plan = decode(proposal(), native)
        task = plan["task_instruction"]
        task["deliverables"]["bundle"]["type"] = "file"
        file = task["deliverables"]["bundle"]
        for spec in (
            dict(type="object", properties={}, required=[], additionalProperties=True,
                 enum=[{}, {"entries": [True, 2, None]}]),
            dict(type="array", items=dict(type="boolean", description="Switch."), enum=[[], [False]]),
            dict(type=["null", "boolean"], enum=[False, None]),
            dict(type="number", enum=[-0.5, 0, 1], minimum=-0.5, maximum=1),
        ):
            with self.subTest(spec=spec):
                file["output_schema"] = dict(spec, description="Allowed configuration.")
                validate_instruction(task)
                self.assertEqual(decode(encode(plan, native), native), plan)

    def test_output_schema_belongs_only_to_declared_output_files(self):
        task = decode(proposal(), response_schema("planning", {}))["task_instruction"]
        spec = dict(type="number", description="Length in metres.")
        task["deliverables"]["record"] = dict(type="file", description="A measurement.", output_schema=spec)
        task["initial_state"]["seed"] = dict(type="file", description="Raw input.")
        validate_instruction(task)
        for section, key in (("initial_state", "seed"), ("deliverables", "bundle"),
                             ("runtime_outputs", "reports"), ("success_criteria", "exports")):
            with self.subTest(section=section), self.assertRaises(Problem):
                bad = deepcopy(task)
                bad[section][key]["output_schema"] = spec
                validate_instruction(bad)

    def test_nested_output_schema_rejects_undefined_fields_and_external_references(self):
        task = decode(proposal(), response_schema("planning", {}))["task_instruction"]
        task["deliverables"]["bundle"]["type"] = "file"
        prop = dict(type="boolean", description="The reading is usable.")
        row = dict(type="object", description="One reading.", properties={"usable": prop},
                   required=["usable"], additionalProperties=False)
        spec = dict(type="array", description="Measurements.", items=row)
        task["deliverables"]["bundle"]["output_schema"] = spec
        validate_instruction(task)
        for invalid in (dict(row, required=["unknown"]), dict(row, properties={"usable": {"type": "bad"}}),
                        {"$ref": "https://example.org/unknown"}, dict(row, description="")):
            with self.subTest(invalid=invalid), self.assertRaises(Problem):
                spec["items"] = invalid
                validate_instruction(task)

    def test_dynamic_conditional_runtime_output_does_not_transfer_at_handoff(self):
        spec = decode(proposal(), response_schema("planning", {}))["task_instruction"]
        validate_instruction(spec)
        self.assertNotIn("input", spec)
        self.assertEqual(spec["initial_state"], {})
        self.assertEqual(spec["runtime_outputs"]["reports"]["producer"], "bundle")
        text = render_instruction(spec)
        self.assertIn("matching events exist", text)
        self.assertIn("generated by `bundle`", text)
        ctx = Run(Path("."), "test", None, None)
        ctx.plan = {"task_instruction": spec}
        self.assertEqual(ctx.artifacts, ["bundle"])

    def test_reused_path_has_distinct_public_schemas_without_a_criterion_binding(self):
        native = response_schema("planning", {})
        plan = decode(proposal(), native)
        task = plan["task_instruction"]
        task["initial_state"]["record"] = dict(type="file", description="Starter.")
        task["deliverables"]["record"] = dict(type="file", description="Seed.", output_schema=dict(type="integer"))
        task["runtime_outputs"]["record"] = dict(type="file", producer="bundle", description="Updated record.",
                                                 output_schema=dict(type="array", items=dict(type="number")))
        task["success_criteria"] = {
            "status": dict(text="Return zero on success."),
            "relation": dict(text="After execution the record lists one total per report."),
        }
        validate_instruction(task)
        self.assertEqual(decode(encode(plan, native), native), plan)
        markdown = render_instruction(task)
        declared, rest = markdown.split("## Runtime Outputs")
        runtime, criteria = rest.split("## Success Criteria")
        self.assertIn('"type": "integer"', declared)
        self.assertIn('"type": "array"', runtime)
        self.assertNotIn("JSON Schema", criteria)
        self.assertIn("status — Return zero on success.", criteria)
        for field in ("artifact", "artifacts", "phase", "baseline"):
            with self.subTest(field=field), self.assertRaises(Problem):
                bad = deepcopy(task)
                bad["success_criteria"]["status"][field] = "record"
                validate_instruction(bad)

    def test_producer_error_restricts_the_correction_to_one_declared_link(self):
        from terminaltaskgenesis.harness.core import ReferenceProblem
        from terminaltaskgenesis.protocols.schemas import validate

        plan = decode(proposal(), response_schema("planning", {}))
        task = plan["task_instruction"]
        task["runtime_outputs"]["reports"]["producer"] = "invented"
        with self.assertRaises(ReferenceProblem) as caught:
            validate_instruction(task)
        info = caught.exception.feedback
        self.assertEqual(info["actual"], "invented")
        self.assertEqual(info["options"], ["bundle"])
        self.assertEqual(info["field"], ["task_instruction", "runtime_outputs", "reports", "producer"])
        schema = response_schema("planning", dict(previous=plan, feedback=info))
        patch = dict(task_instruction=dict(runtime_outputs=dict(reports=dict(producer="bundle"))))
        wire, message = prepare(schema, "Correct the reference.")
        self.assertEqual(decode(encode(patch, schema), schema), patch)
        self.assertIn("bundle", message)
        self.assertTrue(wire["properties"]["answer"])
        with self.assertRaises(ValueError):
            validate(schema, plan)
        patch["task_instruction"]["runtime_outputs"]["reports"]["producer"] = "other"
        with self.assertRaises(ValueError):
            validate(schema, patch)

    def test_numeric_conditions_are_optional_and_use_deterministic_bounds(self):
        self.assertEqual(public_condition({"text": "Exit cleanly."}), "Exit cleanly.")
        rule = dict(text="Report a measurement", operator="eq", reference=5, tolerance=0.2,
                    justification="Known uncertainty.")
        self.assertIn("4.8 <= value <= 5.2", public_condition(rule))

    def test_summary_clarification_is_scoped_to_the_ambiguous_public_ids(self):
        from terminaltaskgenesis.protocols.schemas import validate

        plan = decode(proposal(), response_schema("planning", {}))
        task = plan["task_instruction"]
        task["success_criteria"]["totals"] = dict(
            text="The summary object reports all passing cases."
        )
        task["deliverables"]["summary"] = dict(type="file", description="Summary.")
        issue = dict(criterion="totals", issue="No key or type for the summary count.",
                     impact="Several different encodings could represent the same count.")
        feedback = dict(needs_planning=[issue])
        verifier = response_schema("verifier", plan)
        self.assertEqual(decode(encode(feedback, verifier), verifier), feedback)
        for invalid in ("guess the key", [], [dict(issue, criterion="unknown")], [dict(issue, impact="")]):
            with self.assertRaises(ValueError):
                validate(verifier, dict(needs_planning=invalid))
        repair = response_schema("planning", dict(previous=plan, feedback=feedback))
        from terminaltaskgenesis.protocols.return_format import examples
        prepare(repair, "Clarify")
        sample = examples(repair)[0]["task_instruction"]["success_criteria"]
        self.assertEqual(set(sample), {"totals"})
        self.assertEqual(set(sample["totals"]), {"text"})
        change = dict(text="summary.passed is the number of passing cases in reports.")
        summary = dict(task["deliverables"]["summary"], output_schema=dict(
            type="object", properties=dict(passed=dict(type="integer")), required=["passed"],
            additionalProperties=False,
        ))
        reports = dict(task["runtime_outputs"]["reports"], description="One report per evaluated case.")
        patch = dict(task_instruction=dict(success_criteria=dict(totals=change), deliverables=dict(summary=summary),
                                          runtime_outputs=dict(reports=reports)), rebuild_environment=False)
        self.assertEqual(decode(encode(patch, repair), repair), patch)
        with self.assertRaises(ValueError):
            validate(repair, dict(patch, task_instruction=dict(patch["task_instruction"], deliverables={"new": summary})))
        with self.assertRaises(ValueError):
            response_schema("planning", dict(previous=plan, clarification_ids=["unknown"]))
        patch["task_instruction"]["success_criteria"]["exports"] = task["success_criteria"]["exports"]
        with self.assertRaises(ValueError):
            validate(repair, patch)

    def test_fixed_starters_and_preservation_are_explicit_and_round_trip(self):
        contract = response_schema("planning", {})
        task = decode(proposal(), contract)["task_instruction"]
        task["initial_state"] = {"seed": dict(type="file", content="x\r\n", description="Exact starter.")}
        task["success_criteria"]["exports"]["text"] = "Keep the initial seed contents unchanged."
        validate_instruction(task)
        self.assertEqual(decode(encode(dict(task_instruction=task), contract), contract)["task_instruction"], task)
        self.assertIn("Keep the initial seed contents unchanged.", render_instruction(task))
        task["initial_state"]["seed"]["type"] = "directory"
        with self.assertRaises(Problem):
            validate_instruction(task)

    def test_verifier_and_repair_explicitly_supply_builtin_paths(self):
        from terminaltaskgenesis.protocols.schemas import validate

        task = decode(proposal(), response_schema("planning", {}))["task_instruction"]
        task["initial_state"] = {"seed": dict(type="file", description="Input.")}
        task["deliverables"]["item"] = dict(type="file", description="Answer.")
        task["success_criteria"] = {
            "present": dict(text="Submit the item."),
            "unchanged": dict(text="The item matches the initial seed."),
            "generated": dict(text="Generate reports."),
        }
        validate_instruction(task)
        simple = dict(type="builtin", function="file_exists", args={"path": "item"})
        comparison = dict(type="builtin", function="files_equal", args=dict(path1="item", path2="seed"))
        custom = dict(type="custom", source="return bool(handoff('item'))")
        checks = dict(present=simple, unchanged=comparison, generated=custom)
        for role in ("verifier", "refinement"):
            inputs = dict(task_instruction=task)
            if role == "refinement":
                inputs.update(phase="repair", requests=repair_requests(checks))
            schema = response_schema(role, inputs)

            def reply(items):
                return dict(checks={k: dict(cases={}, fixtures={}, check=v) for k, v in items.items()})

            response = reply(checks)
            validate(schema, response)
            self.assertEqual(decode(encode(response, schema), schema), response)
            for bad in (dict(checks, present=dict(simple, args={})),
                        dict(checks, unchanged=dict(comparison, args={"path1": "item"})),
                        dict(checks, generated=dict(custom, output_scope="criterion"))):
                with self.assertRaises(ValueError):
                    validate(schema, reply(bad))

    def test_path_roles_may_overlap_but_types_must_agree(self):
        spec = decode(proposal(), response_schema("planning", {}))["task_instruction"]
        spec["initial_state"]["bundle"] = deepcopy(spec["deliverables"]["bundle"])
        spec["runtime_outputs"]["bundle"] = dict(spec["deliverables"]["bundle"], producer="bundle")
        validate_instruction(spec)
        for field in ("initial_state", "deliverables", "runtime_outputs"):
            wrong = deepcopy(spec)
            wrong[field]["bundle"]["type"] = "file"
            with self.assertRaises(Problem) as result:
                validate_instruction(wrong)
            self.assertEqual(result.exception.target, "planning")

    def test_export_rejects_wrong_handoff_type(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bundle").write_text("file")
            ctx = SimpleNamespace(
                valid_solutions=[SimpleNamespace(name="a", artifacts=root)],
                deliverables=decode(proposal(), response_schema("planning", {}))["task_instruction"]["deliverables"],
            )
            with self.assertRaisesRegex(Problem, "directory"):
                freeze(ctx, {})

    def test_wire_duplicate_keys_do_not_overwrite_a_declaration(self):
        reply = proposal()
        reply["answer"]["task_instruction"]["runtime_outputs"] *= 2
        with self.assertRaises(ValueError):
            decode(reply, response_schema("planning", {}))

    def test_private_cases_and_local_functions_round_trip_per_criterion(self):
        criteria = {"present": dict(text="Submit result."), "count": dict(text="Count the rows.")}
        task = dict(success_criteria=criteria, deliverables={"result": dict(type="file")})
        inputs = dict(task_instruction=task)
        request = schema("verifier", inputs)["properties"]["answer"]["anyOf"][0]
        fields = request["properties"]
        self.assertEqual(set(fields), {"checks"})
        self.assertEqual(set(fields["checks"]["required"]), set(criteria))
        self.assertFalse(fields["checks"]["additionalProperties"])
        row = dict(key="sample.txt", value="red\nblue\n")
        check = dict(type="custom", source=(
            "def read_rows(data):\n    return data.splitlines()\n"
            "return len(read_rows(results['lines'].stdout)) == int(handoff('result'))"
        ))
        checks = {
            "present": dict(cases={}, fixtures={}, check=dict(
                type="builtin", function="file_exists", args={"path": "result"})),
            "count": dict(cases=dict(lines=dict(argv=["cat", {"fixture": row["key"]}])),
                          fixtures={row["key"]: row["value"]}, check=check),
        }
        canonical = response_schema("verifier", inputs)
        wire = encode(dict(checks=checks), canonical)
        self.assertEqual(decode(wire, canonical), dict(checks=checks))
        self.assertEqual(wire["answer"]["checks"]["count"]["fixtures"], [row])
        for field, value in (("helpers", ""), ("fixtures", {})):
            with self.assertRaises(ValueError):
                decode(dict(answer=dict(wire["answer"], **{field: value})), canonical)
        encoded = wire["answer"]["checks"]
        for invalid in ({"present": encoded["present"]}, {**encoded, "extra": encoded["count"]}):
            with self.assertRaises(ValueError):
                decode({"answer": dict(checks=invalid)}, canonical)
        for bad in ([row, row], {}, [dict(row, value=1)], [dict(row, key="../x")], [dict(row, extra=True)]):
            malformed = deepcopy(wire)
            malformed["answer"]["checks"]["count"]["fixtures"] = bad
            with self.assertRaises(ValueError):
                decode(malformed, canonical)

    def test_same_structured_case_contract_for_generation_repair_and_scoped_retry(self):
        from terminaltaskgenesis.protocols.schemas import validate

        task = dict(
            initial_state={"data": dict(type="directory")},
            deliverables={"process": dict(type="file")},
            runtime_outputs={p: dict(type="file", producer="process") for p in ("summary", "detail")},
            success_criteria={"run": dict(text="Produce both reports."), "other": dict(text="Unrelated.")},
        )
        case = dict(
            argv=["sh", {"workspace": "process"}, {"workspace": "data"}, {"fixture": "setup"}, "--out",
                  {"output": "summary", "path": "private/summary"}],
            implicit_files=[{"output": "detail", "raw": True}], stdin="ok\n", timeout_sec=4,
        )
        criterion = dict(
            cases=dict(probe=case, listing=dict(shell="cat data/* | sort")),
            fixtures=dict(setup="init"),
            check=dict(type="custom", source="return results['probe'].outputs['summary'] == b'OK'"),
        )
        patch = dict(checks=dict(run=criterion))
        for role, args in (
            ("verifier", dict(criterion_ids=["run"])),
            ("verifier_repair", dict(errors=[dict(rule="run", field="checks")])),
            ("refinement", dict(phase="repair", requests=repair_requests(["run"]))),
        ):
            with self.subTest(role=role):
                canonical = response_schema(role, dict(task_instruction=task, **args))
                encoded = encode(patch, canonical)
                self.assertEqual(decode(encoded, canonical), patch)
                for invalid in (dict(argv=[]), dict(case, shell="true"), dict(argv=[{"output": "unknown"}]),
                                dict(argv=[{"output": "detail", "path": "../elsewhere"}]),
                                dict(argv=[{"fixture": "file", "workspace": "file"}]),
                                dict(case, outputs=["summary"]), dict(case, bindings=[])):
                    bad = dict(criterion, cases=dict(probe=invalid))
                    with self.assertRaises(ValueError):
                        validate(canonical, dict(checks={"run": bad}))
                for duplicate in ("cases", "fixtures"):
                    malformed = deepcopy(encoded)
                    rows = malformed["answer"]["checks"]["run"][duplicate]
                    rows.append(deepcopy(rows[0]))
                    with self.assertRaises(ValueError):
                        decode(malformed, canonical)
                with self.assertRaises(ValueError):
                    validate(canonical, dict(checks=dict(run=criterion, other=criterion)))

    def test_checker_exceptions_cannot_be_recorded_as_submission_failures(self):
        from unittest.mock import Mock, patch
        from terminaltaskgenesis.agents.initial_verifier import grade
        from terminaltaskgenesis.harness.runtime import Result

        ctx = Mock()
        suite = SimpleNamespace(image="img", files={"checks": {"ok": {}}})
        with patch("terminaltaskgenesis.harness.runtime.execute", return_value=Result(2, "failed", {"failed_rule": "ok"})):
            with self.assertRaises(Problem):
                grade(ctx, suite, Path("."), "candidate")
        self.assertEqual(ctx.event.call_args.args, ("checker_error",))
        self.assertEqual(ctx.event.call_args.kwargs["rule"], "ok")

    def test_judge_wire_contract_uses_current_events_and_gate(self):
        for passed, terminal in ((True, "PASS"), (False, "RESEARCH")):
            inputs = dict(acceptance=dict(passed=passed), trajectory=[dict(seq=10), dict(seq=11)],
                          available_stages=["research", "planning"])
            branches = schema("judge", inputs)["properties"]["answer"]["anyOf"]
            self.assertEqual([b["properties"]["decision"]["enum"] for b in branches], [[terminal], ["RETRY"]])
            fields = branches[1]["properties"]["finding"]["properties"]
            self.assertEqual(fields["target"]["enum"], inputs["available_stages"])
            self.assertEqual(fields["evidence_ids"]["items"], dict(type="integer", minimum=10, maximum=11))

    def test_env_wire_format_cannot_change_runtime_roles(self):
        fields = schema("environment", {})["properties"]["answer"]["anyOf"][0]["properties"]
        self.assertEqual(set(fields), {"base_image", "install", "files", "directories", "smoke"})
        canonical = response_schema("environment", {})
        workspace = dict(files={"data": ""}, base_image="image", install="", smoke="true")
        wire = encode(workspace, canonical)
        self.assertEqual(wire["answer"]["files"], [{"key": "data", "value": ""}])
        answer = decode(wire, canonical)
        self.assertEqual(answer, workspace)
        self.assertNotIn("runtime_outputs", answer)
        wire["answer"]["runtime_outputs"] = []
        with self.assertRaises(ValueError):
            decode(wire, canonical)
