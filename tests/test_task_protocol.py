"""The CLI wire format and Harbor use the same typed public instruction."""

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from test_pipeline import disputes, verifier_repair
from terminaltaskgenesis.agents.initial_verifier.criteria import bind_paths
from terminaltaskgenesis.agents.plan_agent import handoff_path, render_instruction, validate_instruction
from terminaltaskgenesis.llm.codex_cli import decode, schema
from terminaltaskgenesis.harness.core import Problem, Run
from terminaltaskgenesis.protocols.schemas import response_schema
from terminaltaskgenesis.harness.task import freeze
from terminaltaskgenesis.protocols.wire import encode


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
            "exports": dict(artifact="bundle", text="Produce matching reports.", operator="eq")
        },
    )
    return encode(dict(task_instruction=task), response_schema("planning", {}))


class TaskProtocolTests(unittest.TestCase):
    def test_output_schema_is_public_and_round_trips_in_generated_examples(self):
        from terminaltaskgenesis.protocols.schemas import validate
        from terminaltaskgenesis.protocols.wire import prepare

        native = response_schema("planning", {})
        plan = decode(proposal(), native)
        task = plan["task_instruction"]
        task["runtime_outputs"]["reports"]["type"] = "file"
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
        task["success_criteria"]["exports"].update(artifact="reports", output_schema=spec)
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

    def test_output_schema_must_reference_a_declared_file(self):
        task = decode(proposal(), response_schema("planning", {}))["task_instruction"]
        task["deliverables"]["record"] = dict(type="file", description="A submitted measurement.")
        rule = task["success_criteria"]["exports"]
        rule.update(artifact="record", output_schema=dict(type="number", description="Length in metres."))
        validate_instruction(task)
        for path in ("undeclared", "bundle", "reports"):
            with self.subTest(path=path), self.assertRaises(Problem):
                rule["artifact"] = path
                validate_instruction(task)

    def test_nested_output_schema_rejects_undefined_fields_and_external_references(self):
        task = decode(proposal(), response_schema("planning", {}))["task_instruction"]
        task["deliverables"]["bundle"]["type"] = "file"
        prop = dict(type="boolean", description="The reading is usable.")
        row = dict(type="object", description="One reading.", properties={"usable": prop},
                   required=["usable"], additionalProperties=False)
        spec = dict(type="array", description="Measurements.", items=row)
        task["success_criteria"]["exports"]["output_schema"] = spec
        validate_instruction(task)
        for invalid in (dict(row, required=["unknown"]), dict(row, properties={"usable": {"type": "boolean"}}),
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

    def test_runtime_target_binds_its_producer_without_changing_handoff(self):
        task = decode(proposal(), response_schema("planning", {}))["task_instruction"]
        rule = task["success_criteria"]["exports"]
        rule["artifact"] = "reports"
        original = deepcopy(task)
        validate_instruction(task)
        self.assertEqual(handoff_path(task, rule), "bundle")
        self.assertIn("after running `bundle`", render_instruction(task))
        self.assertEqual(task, original)
        task["deliverables"]["reports"] = dict(type="directory", description="Also submit this collection.")
        with self.assertRaisesRegex(Problem, "phase"):
            validate_instruction(task)
        for phase, submitted in (("handoff", "reports"), ("runtime", "bundle")):
            rule["phase"] = phase
            validate_instruction(task)
            self.assertEqual(handoff_path(task, rule), submitted)

    def test_reference_errors_identify_one_field_and_restrict_its_correction(self):
        from terminaltaskgenesis.harness.core import ReferenceProblem
        from terminaltaskgenesis.protocols.schemas import validate
        from terminaltaskgenesis.protocols.wire import prepare

        task = decode(proposal(), response_schema("planning", {}))["task_instruction"]
        task["initial_state"] = {"source.v1": dict(type="file", description="Given.", content="")}
        for section, key, field, wrong, allowed in (
            ("runtime_outputs", "reports", "producer", "invented", ["bundle"]),
            ("success_criteria", "exports", "artifact", "invented", ["bundle", "reports"]),
            ("success_criteria", "exports", "baseline", "bundle", ["source.v1"]),
            ("success_criteria", "exports", "phase", "runtime", ["handoff"]),
        ):
            with self.subTest(field=field):
                bad = deepcopy(task)
                bad[section][key][field] = wrong
                with self.assertRaises(ReferenceProblem) as caught:
                    validate_instruction(bad)
                info = caught.exception.feedback
                self.assertEqual(info["actual"], wrong)
                self.assertEqual(info["options"], allowed)
                path = ["task_instruction", section, key, field]
                self.assertEqual(info["field"], path)
                schema = response_schema("planning", dict(previous={"task_instruction": bad}, feedback=info))
                patch = {"task_instruction": {section: {key: {field: allowed[0]}}}}
                validate(schema, patch)
                wire, message = prepare(schema, "Correct the reference.")
                self.assertEqual(decode(encode(patch, schema), schema), patch)
                self.assertIn(allowed[0], message)
                self.assertTrue(wire["properties"]["answer"])
                with self.assertRaises(ValueError):
                    validate(schema, dict(task_instruction=task))

    def test_artifact_patch_binds_phase_only_for_overlapping_paths(self):
        from terminaltaskgenesis.protocols.schemas import validate

        plan = decode(proposal(), response_schema("planning", {}))
        task = plan["task_instruction"]
        task["deliverables"]["reports"] = dict(type="directory", description="Initial version")
        feedback = dict(kind="reference", field=["task_instruction", "success_criteria", "exports", "artifact"],
                        options=["reports", "bundle"])
        schema = response_schema("planning", dict(previous=plan, feedback=feedback))
        for target in (dict(artifact="reports", phase="runtime"), dict(artifact="bundle")):
            patch = dict(task_instruction=dict(success_criteria=dict(exports=target)))
            self.assertEqual(decode(encode(patch, schema), schema), patch)
        for target in (dict(artifact="reports"), dict(artifact="bundle", phase="runtime")):
            with self.assertRaises(ValueError):
                validate(schema, dict(task_instruction=dict(success_criteria=dict(exports=target))))

    def test_summary_clarification_is_scoped_to_the_ambiguous_public_ids(self):
        from terminaltaskgenesis.protocols.schemas import validate
        from terminaltaskgenesis.protocols.wire import prepare

        plan = decode(proposal(), response_schema("planning", {}))
        task = plan["task_instruction"]
        task["success_criteria"]["totals"] = dict(
            artifact="reports", text="The summary object reports all passing cases.", operator="eq"
        )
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
        self.assertEqual(sample["totals"]["artifact"], "reports")
        change = dict(task["success_criteria"]["totals"], text="summary.passed is the integer count of passing cases.")
        patch = dict(task_instruction=dict(success_criteria=dict(totals=change)), rebuild_environment=False)
        self.assertEqual(decode(encode(patch, repair), repair), patch)
        patch["task_instruction"]["success_criteria"]["exports"] = task["success_criteria"]["exports"]
        with self.assertRaises(ValueError):
            validate(repair, patch)

    def test_fixed_starters_and_preservation_are_explicit_and_round_trip(self):
        contract = response_schema("planning", {})
        task = decode(proposal(), contract)["task_instruction"]
        task["initial_state"] = {"seed": dict(type="file", content="x\r\n", description="Exact starter.")}
        task["success_criteria"]["exports"]["baseline"] = "seed"
        validate_instruction(task)
        self.assertEqual(decode(encode(dict(task_instruction=task), contract), contract)["task_instruction"], task)
        self.assertIn("against the initial `seed`", render_instruction(task))
        task["initial_state"]["seed"]["type"] = "directory"
        with self.assertRaises(Problem):
            validate_instruction(task)

    def test_builtin_target_is_bound_and_runtime_and_baseline_require_execution(self):
        from terminaltaskgenesis.protocols.schemas import validate

        task = decode(proposal(), response_schema("planning", {}))["task_instruction"]
        task["initial_state"] = {"seed": dict(type="file", description="Input.")}
        task["deliverables"]["item"] = dict(type="file", description="Answer.")
        task["success_criteria"] = {
            "present": dict(text="Submit the file.", artifact="item", operator="eq"),
            "unchanged": dict(text="Preserve data.", artifact="item", operator="eq", baseline="seed"),
            "generated": dict(text="Generate reports.", artifact="reports", operator="eq"),
        }
        validate_instruction(task)
        simple = dict(type="builtin", function="file_exists", args={})
        custom = dict(type="custom", source="return True")
        checks = dict(present=simple, unchanged=custom, generated=custom)
        errors = disputes(checks)
        for role in ("verifier", "refinement"):
            schema = response_schema(role, dict(task_instruction=task, errors=errors))

            def reply(items):
                if role == "verifier":
                    return dict(checks=items, helpers="", fixtures={})
                return verifier_repair(items, errors)

            response = reply(checks)
            validate(schema, response)
            self.assertEqual(decode(encode(response, schema), schema), response)
            self.assertEqual(bind_paths(checks, task)["present"]["args"], {"path": "item"})
            self.assertEqual(simple["args"], {})
            for key in ("unchanged", "generated", "present"):
                with self.assertRaises(ValueError):
                    bad = dict(checks, **{key: simple if key != "present" else dict(simple, args={"path": "seed"})})
                    validate(schema, reply(bad))

    def test_path_roles_may_overlap_but_types_must_agree(self):
        spec = decode(proposal(), response_schema("planning", {}))["task_instruction"]
        spec["initial_state"]["bundle"] = deepcopy(spec["deliverables"]["bundle"])
        spec["runtime_outputs"]["bundle"] = dict(spec["deliverables"]["bundle"], producer="bundle")
        spec["success_criteria"]["exports"]["phase"] = "handoff"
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
                freeze(ctx)

    def test_wire_duplicate_keys_do_not_overwrite_a_declaration(self):
        reply = proposal()
        reply["answer"]["task_instruction"]["runtime_outputs"] *= 2
        with self.assertRaises(ValueError):
            decode(reply, response_schema("planning", {}))

    def test_verifier_schema_binds_checks_to_public_ids_and_preserves_python_helpers(self):
        criteria = {
            "present": dict(text="Submit result.", artifact="result", operator="eq"),
            "count": dict(text="Count the rows.", artifact="result", operator="eq"),
        }
        inputs = dict(task_instruction={"success_criteria": criteria})
        request = schema("verifier", inputs)["properties"]["answer"]["anyOf"][0]
        fields = request["properties"]
        self.assertEqual(set(fields), {"checks", "helpers", "fixtures"})
        self.assertEqual(set(fields["checks"]["required"]), set(criteria))
        self.assertFalse(fields["checks"]["additionalProperties"])
        checks = {
            "present": dict(type="builtin", function="file_exists", args={"path": "result"}),
            "count": dict(type="custom", source="return len(read_rows(workspace / 'result')) == 2"),
        }
        helpers = "def read_rows(path):\n    return path.read_text().splitlines()\n"
        row = dict(key="sample.txt", value="red\nblue\n")
        canonical = response_schema("verifier", inputs)
        decoded = decode({"answer": dict(checks=deepcopy(checks), helpers=helpers, fixtures=[row])}, canonical)
        self.assertEqual(decoded, dict(checks=checks, helpers=helpers, fixtures={"sample.txt": row["value"]}))
        for invalid in ({"present": checks["present"]}, {**checks, "extra": checks["count"]}):
            with self.assertRaises(ValueError):
                decode({"answer": dict(checks=invalid, helpers=helpers, fixtures=[row])}, canonical)
        for bad in ([row, row], {}, [dict(row, value=1)], [dict(row, key="../x")], [dict(row, extra=True)]):
            with self.assertRaises(ValueError):
                decode({"answer": dict(checks=checks, helpers=helpers, fixtures=bad)}, canonical)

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
