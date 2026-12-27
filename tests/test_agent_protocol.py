"""Every role and transport must agree on reply shapes, examples and routing."""

import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
from tempfile import TemporaryDirectory

from jsonschema import Draft202012Validator

from test_pipeline import disputes, retry_review, verifier_repair

from terminaltaskgenesis.llm import codex_cli
from terminaltaskgenesis.agents.env_agent.prompts import CREATE
from terminaltaskgenesis.agents.evaluation_refinement.prompts import REPAIR as REFINE
from terminaltaskgenesis.agents.initial_verifier.prompts import REPAIR, WRITE
from terminaltaskgenesis.agents.plan_agent.prompts import PLAN
from terminaltaskgenesis.agents.res_agent.prompts import SEARCH, MATERIAL_SCORE, SELECT
from terminaltaskgenesis.agents.sol_agent.prompts import SOLVE, SOLUTION_JUDGE, MUTATE
from terminaltaskgenesis.agents.trajectory_judge.prompts import REVIEW
from terminaltaskgenesis.harness.core import InfrastructureError, Run
from terminaltaskgenesis.protocols.inputs import INPUTS, input_schema, validate_inputs
from terminaltaskgenesis.llm.model import MODEL_REQUESTS
from terminaltaskgenesis.pipeline import Pipeline
from terminaltaskgenesis.protocols.return_format import examples, return_format
from terminaltaskgenesis.protocols.schemas import contract, response_schema, validate
from terminaltaskgenesis.protocols.wire import decode, prepare

TASK = dict(
    initial_state={"input dir": {"type": "directory"}, "input dir/a 1": {"type": "file"}},
    deliverables={"out": {"type": "file"}},
    success_criteria={"Result-A": {"artifact": "out"}, "Max": {"artifact": "out", "reference": 2}},
)
PUBLIC = dict(task_instruction=TASK)
REVIEW_INPUT = PUBLIC
RECORDS = [dict(rule=k, id=f"probe-{i}") for i, k in enumerate(TASK["success_criteria"], 1)]


def calls():
    sources = [{"id": "S9"}, {"id": "S41"}]
    yield "search", SEARCH, {}
    yield "material_score", MATERIAL_SCORE, dict(sources=sources)
    yield "research", SELECT, dict(sources=sources, ideas_n=2)
    yield "planning", PLAN, {}
    yield "environment", CREATE, dict(instruction=TASK)
    yield "verifier", WRITE, PUBLIC
    errors = [dict(field="helpers", rule=None), dict(field="checks", rule="Max")]
    for subset in (errors, errors[:1], errors[1:]):
        yield "verifier_repair", REPAIR, dict(**PUBLIC, errors=subset)
    yield "solution", SOLVE, {}
    yield "mutation", MUTATE, dict(target_criterion_id="Max", count=3)
    for remaining, records in [(3, []), (2, RECORDS), (0, RECORDS)]:
        yield "solution_judge", SOLUTION_JUDGE, dict(**REVIEW_INPUT, remaining=remaining, experiments=records)
    for remaining, ids in ((2, ["Max"]), (0, TASK["success_criteria"])):
        yield "refinement", REFINE, dict(**PUBLIC, errors=disputes(ids), remaining=remaining)
    fault = dict(solution_id=None, criterion_id=None, expected=None, actual=None,
                 error_type="checker_error", evidence_ids=["v0/compile"])
    yield "refinement", REFINE, dict(**PUBLIC, errors=[fault], remaining=1)
    for passed in (True, False):
        event = dict(seq=1, stage="refinement", action="end" if passed else "failure")
        yield "judge", REVIEW, dict(
            acceptance=dict(passed=passed, stage="refinement", failure=None if passed else event),
            available_stages=["research", "planning", "environment", "verifier", "solutions", "refinement"],
            trajectory=[event], remaining_retries=3,
        )


class AgentProtocolTests(unittest.TestCase):
    def test_every_role_has_legal_native_and_wire_examples_for_every_branch(self):
        for role, prompt, inputs in calls():
            with self.subTest(role=role, prompt=prompt.splitlines()[1]):
                self.assertNotIn("# Return Format", prompt)
                native = response_schema(role, inputs)
                wire, message = prepare(native, prompt)
                self.assertEqual(wire, codex_cli.schema(role, inputs))
                self.assertEqual(message.count("# Return Format"), 1)
                for schema, text in ((native, return_format(native)), (wire, message)):
                    Draft202012Validator.check_schema(schema)
                    samples = [json.loads(line) for line in text.split("Example replies")[-1].splitlines()[1:]]
                    self.assertEqual(len(samples), len(native["anyOf"]))
                    for value, example in zip(samples, examples(native)):
                        validate(schema, value)
                        self.assertEqual(example, decode(value, native) if schema is wire else value)
                    self.assertTrue(text.endswith(return_format(schema, samples)))

    def test_schema_edits_update_prompt_strict_output_and_parser_together(self):
        changed = contract("env_agent")
        changed["properties"]["level"] = dict(type="string", enum=["alpha", "beta"])
        changed["required"].append("level")
        with patch("terminaltaskgenesis.agents.env_agent.schema.contract", return_value=changed):
            native = response_schema("environment", dict(instruction=TASK))
        wire, message = prepare(native, CREATE)
        self.assertIn('level: "alpha" | "beta"', message)
        self.assertIn('"level":"alpha"', message)
        self.assertIn("level", wire["properties"]["answer"]["anyOf"][0]["required"])
        self.assertIn("input dir/a 1", message)
        valid = examples(native)[0]
        self.assertEqual(valid.pop("level"), "alpha")
        with self.assertRaises(ValueError):
            validate(native, valid)

    def test_dynamic_arguments_and_repair_targets_are_bound_to_supplied_values(self):
        schema = response_schema("solution_judge", dict(**REVIEW_INPUT, experiments=[], remaining=2))
        probe = {"script": "read x"}
        with self.assertRaises(ValueError):
            validate(schema, dict(run={"Max": probe, "Unknown": probe}))
        validate(schema, dict(run={"Max": probe, "Result-A": dict(**probe, reference="read y")}))
        final = response_schema("solution_judge", dict(**REVIEW_INPUT, experiments=RECORDS, remaining=0))
        row = dict(status="PASS", reason="measured", evidence_ids=["probe-1"], criterion_id="Result-A")
        other = dict(row, criterion_id="Max")
        with self.assertRaises(ValueError):
            validate(final, dict(results=[row, other]))
        validate(final, dict(results=[row, dict(other, evidence_ids=["probe-2"])]))
        with self.assertRaises(ValueError):
            validate(final, dict(run={"Max": probe}))
        for status in ("PASS", "FAIL"):
            for invalid in (dict(evidence_ids=[]), dict(evidence_ids=["probe-3"]), dict(criterion_id="absent")):
                with self.subTest(status=status, invalid=invalid), self.assertRaises(ValueError):
                    validate(final, dict(results=[row, dict(other, status=status, **invalid)]))
        patch_schema = response_schema("verifier_repair", dict(**PUBLIC, errors=[dict(field="checks", rule="Max")]))
        patch_value = examples(patch_schema)[0]
        self.assertEqual(set(patch_value), {"checks"})
        self.assertEqual(set(patch_value["checks"]), {"Max"})
        with self.assertRaises(ValueError):
            validate(patch_schema, dict(patch_value, helpers=""))
        errors = disputes(["Max"])
        evidence = response_schema("refinement", dict(**PUBLIC, errors=errors))
        check = dict(type="custom", source="return 1")
        patch = verifier_repair({"Max": check}, errors)
        validate(evidence, patch)
        for invalid in (dict(evidence_ids=["unseen"]), dict(criterion_id="Result-A"), dict(solution_id="other")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate(evidence, dict(patch, decisions=[dict(patch["decisions"][0], **invalid)]))
        with self.assertRaises(ValueError):
            validate(evidence, dict(patch, verifier_patch=dict(checks={"Result-A": check})))

    def test_refinement_limits_probes_evidence_and_label_updates_to_the_disputed_pair(self):
        errors = disputes(["Max"])
        pair = dict(solution_id="solution-001", criterion_id="Max")
        probe = dict(run=[dict(**pair, script="cat result")])
        active = response_schema("refinement", dict(**PUBLIC, errors=errors, remaining=1))
        final = response_schema("refinement", dict(**PUBLIC, errors=errors, remaining=0))
        validate(active, probe)
        with self.assertRaises(ValueError):
            validate(final, probe)
        update = dict(**pair, new_label="PASS")
        decision = dict(**pair, outcome="not_reproduced", reason="Measurement within bounds",
                        evidence_ids=errors[0]["evidence_ids"])
        reply = dict(label_updates=[update], decisions=[decision])
        validate(final, reply)
        for foreign in (dict(solution_id="solution-002"), dict(criterion_id="Result-A")):
            with self.subTest(foreign=foreign):
                with self.assertRaises(ValueError):
                    validate(active, dict(run=[dict(probe["run"][0], **foreign)]))
                with self.assertRaises(ValueError):
                    validate(final, dict(reply, label_updates=[dict(update, **foreign)]))
        with self.assertRaises(ValueError):
            validate(final, dict(reply, decisions=[dict(decision, evidence_ids=["unseen"])]))
        with self.assertRaises(ValueError):
            validate(final, dict(reply, label_updates=[dict(update, new_label="UNKNOWN")]))

    def test_planning_is_the_only_definition_of_success(self):
        plan = response_schema("planning", {})
        published = examples(plan)[0]
        self.assertEqual(set(published), {"task_instruction"})
        with self.assertRaises(ValueError):
            validate(plan, dict(published, extra_conditions={}))
        ids = published["task_instruction"]["success_criteria"]
        for role in ("verifier", "refinement"):
            inputs = dict(**published, errors=disputes(ids))
            response = response_schema(role, inputs)
            spec = examples(response)[0]
            if role == "verifier":
                self.assertEqual(set(spec), {"checks", "helpers", "fixtures"})
                self.assertEqual(spec["checks"].keys(), ids.keys())
            else:
                self.assertIn("decisions", spec)
                self.assertTrue(all(item["criterion_id"] in ids for item in spec["decisions"]))
            with self.assertRaises(ValueError):
                validate(response, dict(spec, task_instruction=TASK))
            with self.assertRaises(ValueError):
                validate(response, dict(spec, success_criteria=TASK["success_criteria"]))
            with self.assertRaises(ValueError):
                validate(response, dict(spec, reasons={"invented": "Extend the task."}))

    def test_model_inputs_are_closed_and_all_prompt_roles_have_schemas(self):
        self.assertEqual(set(INPUTS), {role for role, _, _ in calls()})
        for role in INPUTS:
            with self.subTest(role=role):
                schema = input_schema(role)
                Draft202012Validator.check_schema(schema)
                for branch in schema.get("anyOf", [schema]):
                    self.assertFalse(branch["additionalProperties"])
                with self.assertRaisesRegex(ValueError, role):
                    validate_inputs(role, {"unexpected": "private evidence"})

    def test_repair_is_scoped_to_one_rejected_reply_and_preserves_raw_evidence(self):
        task = examples(response_schema("planning", {}))[0]["task_instruction"]
        inputs = dict(task_instruction=task, files={}, directories=[], install="", base_image="image",
                      remaining=1, observations=[])
        bad, good = dict(script=":", done="yes"), dict(script=":", done=True)
        with TemporaryDirectory() as directory:
            model = Mock(request_gate=MODEL_REQUESTS, side_effect=[bad, good])
            ctx = Run(Path(directory), "test", model, None, stage="solutions")
            ctx.folder.mkdir()
            self.assertEqual(ctx.ask("solution", SOLVE, **inputs), good)
            self.assertEqual(model.call_count, 2)
            repair = model.call_args.args[2]
            correction = repair.pop("correction")
            self.assertEqual(repair, inputs)
            self.assertEqual(correction["previous"], bad)
            self.assertEqual(correction["error"]["field"], ["done"])
            self.assertEqual(correction["error"]["actual"], "yes")
            self.assertEqual(correction["error"]["expected"], {"type": "boolean"})
            (reject,) = ctx.folder.glob("rejected-*.json")
            self.assertEqual(json.loads(reject.read_text()), bad)
            model.side_effect = InfrastructureError("host failure")
            with self.assertRaises(InfrastructureError):
                ctx.ask("solution", SOLVE, **inputs)
            self.assertEqual(model.call_count, 3)

    def test_references_are_scoped_to_issued_events_stages_and_statuses(self):
        event = dict(seq=4, stage="planning", action="failure")
        inputs = dict(available_stages=["research", "planning"], trajectory=[dict(seq=1), event],
                      acceptance=dict(passed=False, stage="planning", failure=event), remaining_retries=2)
        schema = response_schema("judge", inputs)
        valid = retry_review("planning", [4])
        validate(schema, valid)
        validate(schema, dict(decision="RESEARCH", finding=None))
        for changes in (dict(evidence_ids=[3]), dict(evidence_ids=[1, 3]), dict(evidence_ids=[]),
                        dict(target="verifier"), dict(category="optional_improvement")):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate(schema, dict(valid, finding=dict(valid["finding"], **changes)))
        for reply in (dict(decision="PASS", finding=None), dict(decision="RETRY", finding=None),
                      dict(valid, finding=[valid["finding"], valid["finding"]]),
                      dict(decision="RESEARCH", finding=valid["finding"])):
            with self.subTest(reply=reply), self.assertRaises(ValueError):
                validate(schema, reply)
        schema = response_schema("solution_judge", dict(**PUBLIC, remaining=0, experiments=RECORDS))
        result = examples(schema)[0]
        result["results"][0]["counterexample"] = True
        with self.assertRaises(ValueError):
            validate(schema, result)

    def test_replies_cannot_leak_hidden_context_to_blind_roles(self):
        task = examples(response_schema("planning", {}))[0]["task_instruction"]
        args = dict(task_instruction=task, files={}, directories=[], install="", base_image="image",
                    parent=":", target_criterion_id="keys", count=3)
        validate_inputs("mutation", args)
        for extra in [dict(verifier={}), dict(target_criterion_id="unissued"), dict(split="other")]:
            with self.assertRaises(ValueError):
                validate_inputs("mutation", dict(args, **extra))

    def test_refinement_budget_is_independent_of_syntax_and_pipeline_retries(self):
        from terminaltaskgenesis import __main__ as cli

        self.assertEqual(Pipeline(Path("unused"), "topic", None).ctx.refinement_rounds, 5)
        for invalid in (-1, False, 1.5, 6):
            with self.assertRaises(ValueError):
                Pipeline(Path("unused"), "topic", None, refinement_rounds=invalid)
        argv = ["ttg", "--topic", "topic", "--model", "model", "--until", "refinement",
                "--refinement-rounds", "0", "--verifier-syntax-retries", "1"]
        with (patch("sys.argv", argv), patch.object(cli, "Model"), patch.object(cli, "Pipeline") as build,
              patch("shutil.which", return_value="docker"), patch("builtins.print")):
            build.return_value.run.return_value = {"result": "draft"}
            self.assertEqual(cli.main(), 0)
            self.assertEqual(build.call_args.kwargs["refinement_rounds"], 0)
            self.assertEqual(build.call_args.kwargs["verifier_syntax_retries"], 1)
            build.return_value.run.assert_called_once_with(3, "refinement", proposal=None, max_tasks=None)
            build.return_value.run.reset_mock()
            argv.extend(["--retries", "1", "--max-tasks", "2"])
            self.assertEqual(cli.main(), 0)
            build.return_value.run.assert_called_once_with(1, "refinement", proposal=None, max_tasks=2)

    def test_independent_syntax_budget(self):
        for count in (0, 1, 4):
            pipeline = Pipeline(Path("unused"), "topic", None, verifier_syntax_retries=count)
            self.assertEqual(pipeline.ctx.verifier_syntax_retries, count)
        self.assertEqual(Pipeline(Path("unused"), "topic", None).ctx.verifier_syntax_retries, 2)
        for invalid in (-1, False, 1.5):
            with self.assertRaises(ValueError):
                Pipeline(Path("unused"), "topic", None, verifier_syntax_retries=invalid)
