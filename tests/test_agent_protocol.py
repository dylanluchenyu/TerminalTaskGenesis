"""Every role and transport must agree on reply shapes, examples and routing."""

import json
from itertools import combinations
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
from tempfile import TemporaryDirectory

from jsonschema import Draft202012Validator

from test_pipeline import disputes, retry_review

from terminaltaskgenesis.llm import codex_cli
from terminaltaskgenesis.agents.env_agent.prompts import CREATE
from terminaltaskgenesis.agents.evaluation_refinement.prompts import REPAIR as REFINE, REVIEW as RECHECK
from terminaltaskgenesis.agents.initial_verifier.prompts import REPAIR, WRITE
from terminaltaskgenesis.agents.plan_agent.prompts import PLAN
from terminaltaskgenesis.agents.res_agent.prompts import SEARCH, MATERIAL_SCORE, SELECT
from terminaltaskgenesis.agents.sol_agent.prompts import SOLVE, SOLUTION_JUDGE, MUTATE
from terminaltaskgenesis.agents.trajectory_judge.prompts import REVIEW
from terminaltaskgenesis.harness.core import InfrastructureError, Problem, Run
from terminaltaskgenesis.protocols.inputs import INPUTS, input_schema, validate_inputs
from terminaltaskgenesis.llm.model import MODEL_REQUESTS, RequestGate
from terminaltaskgenesis.pipeline import Pipeline
from terminaltaskgenesis.protocols.return_format import examples, return_format
from terminaltaskgenesis.protocols.schemas import InvalidResponse, contract, response_schema, validate
from terminaltaskgenesis.protocols.wire import decode, encode, prepare

TASK = dict(
    objective="Report an integer within the stated limit.",
    initial_state={"input dir": dict(type="directory", description="Data."),
                   "input dir/a 1": dict(type="file", description="Measurements.")},
    deliverables={"out": dict(type="file", description="Result.")},
    runtime_outputs={},
    success_criteria={
        "Result-A": dict(text="Submit a result file."),
        "Max": dict(text="At most two.", operator="le", reference=2),
    },
)
PUBLIC = dict(task_instruction=TASK)
REVIEW_INPUT = PUBLIC
REFINEMENT_INPUT = dict(**PUBLIC, workspace=dict(files={}, directories=[], base_image="image", install=""),
                        verifier={}, submissions=[], grades=[], experiments=[])
RECORDS = [dict(rule=k, id=f"probe-{i}") for i, k in enumerate(TASK["success_criteria"], 1)]


def repair_requests(keys):
    return {key: dict(confirmed=[], problems=[
        dict(solution_id=None, criterion_id=key, expected=None, actual=None, evidence_ids=["v0/compile"],
             error_type="checker_error", detail="The check raised an exception.")
    ]) for key in keys}


def calls():
    sources = [{"id": "S9"}, {"id": "S41"}]
    for history in ([], [dict(searches=[dict(channel="github", query="logs")])]):
        yield "search", SEARCH, dict(communities={"unix": "Unix & Linux"}, past_queries=history,
                                     sites=["man7.org"], topic="Logs", grounding_materials=[], feedback=None)
    yield "material_score", MATERIAL_SCORE, dict(sources=sources)
    yield "research", SELECT, dict(sources=sources, ideas_n=2)
    yield "planning", PLAN, {}
    yield "environment", CREATE, dict(instruction=TASK)
    yield "verifier", WRITE, PUBLIC
    yield "verifier", WRITE, dict(**PUBLIC, criterion_ids=["Max"])
    errors = [dict(field="checks", rule=key) for key in TASK["success_criteria"]]
    for subset in (errors, errors[:1], errors[1:]):
        yield "verifier_repair", REPAIR, dict(**PUBLIC, errors=subset)
    yield "solution", SOLVE, {}
    yield "mutation", MUTATE, dict(target_criterion_id="Max", count=3)
    for remaining, records in [(3, []), (2, RECORDS), (0, RECORDS)]:
        yield "solution_judge", SOLUTION_JUDGE, dict(**REVIEW_INPUT, remaining=remaining, experiments=records)
    for remaining, ids in ((2, ["Max"]), (0, TASK["success_criteria"])):
        yield "refinement", RECHECK, dict(**REFINEMENT_INPUT, phase="review", errors=disputes(ids), remaining=remaining)
        yield "refinement", REFINE, dict(**REFINEMENT_INPUT, phase="repair", requests=repair_requests(ids), remaining=0)
    for passed in (True, False):
        event = dict(seq=1, stage="refinement", action="end" if passed else "failure")
        yield "judge", REVIEW, dict(
            **PUBLIC,
            acceptance=dict(passed=passed, stage="refinement", failure=None if passed else event),
            available_stages=["research", "planning", "environment", "verifier", "solutions", "refinement"],
            trajectory=[event], remaining_retries=3,
        )


class CodexInputTests(unittest.TestCase):
    def test_cli_transport_notice_is_not_a_tool_or_a_submission_failure(self):
        def invoke(kind, status):
            def transport(args, *, cwd, **kwargs):
                event = dict(type="item.completed", item=dict(type=kind, message="transport notice"))
                if status == 0:
                    (cwd / "response.txt").write_text('{"answer":{"done":true}}', encoding="utf-8")
                return Mock(stdout=json.dumps(event), stderr="", returncode=status)

            with TemporaryDirectory() as root, patch.object(codex_cli.subprocess, "run", transport):
                client = codex_cli.CodexCLI(Path(root), "test")
                client.request_gate = RequestGate(min_launch_interval_s=0)
                contract = dict(type="object", properties={"done": {"type": "boolean"}},
                                required=["done"], additionalProperties=False)
                return client("probe", "Review", {}, contract=contract)

        with self.assertRaisesRegex(InfrastructureError, "transport notice"):
            invoke("error", 1)
        self.assertEqual(invoke("error", 0), {"done": True})
        with self.assertRaisesRegex(RuntimeError, "Unexpected tool action"):
            invoke("command_execution", 0)

    def cli_transport(self, *outcomes):
        attempts = []
        outcomes = iter(outcomes)
        gate = Mock(wraps=RequestGate(min_launch_interval_s=0))
        gate.defer = Mock()  # Record rate-limit backoff without sleeping.

        def transport(args, *, cwd, input, timeout, **kwargs):
            attempts.append((list(args), input, (cwd / "schema.json").read_bytes(), timeout))
            outcome = next(outcomes)
            if outcome == "timeout":
                raise codex_cli.subprocess.TimeoutExpired(args, timeout)
            if outcome == 429:
                return Mock(stdout="", stderr="429 Too Many Requests", returncode=1)
            (cwd / "response.txt").write_text(json.dumps({"answer": outcome}))
            return Mock(stdout="", stderr="", returncode=0)

        self.enterContext(patch.object(codex_cli.subprocess, "run", transport))
        self.enterContext(patch.object(codex_cli.CodexCLI, "request_gate", gate))
        return gate, attempts

    def test_cli_retries_two_timeouts_in_fresh_slots_then_returns_success(self):
        done = dict(shell_command="printf ok", done=True)
        gate, attempts = self.cli_transport("timeout", "timeout", done)
        with TemporaryDirectory() as root:
            client = codex_cli.CodexCLI(Path(root), "test")
            self.assertEqual(client("solution", SOLVE, {"remaining": 2}), done)
        self.assertEqual([attempt[-1] for attempt in attempts], [1800] * 3)
        self.assertEqual(gate.slot.call_count, 3)
        self.assertEqual(attempts, [attempts[0]] * 3)

    def test_cli_timeout_budget_is_independent_of_rate_limit_backoff(self):
        done = dict(shell_command="printf ok", done=True)
        gate, attempts = self.cli_transport(429, "timeout", 429, "timeout", done)
        with TemporaryDirectory() as root:
            client = codex_cli.CodexCLI(Path(root), "test", timeout_s=45)
            self.assertEqual(client("solution", SOLVE, {}), done)
        self.assertEqual([attempt[-1] for attempt in attempts], [45] * 5)
        self.assertEqual(gate.slot.call_count, 5)
        self.assertEqual([call.args[0] for call in gate.defer.call_args_list], [90, 180])

    def test_audit_initial_timeout_preserves_a_resumable_request(self):
        from terminaltaskgenesis.agents.trajectory_judge import TrajectoryJudge

        answer = dict(decision="RESEARCH", finding=None)
        self.cli_transport("timeout", "timeout", "timeout", answer)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctx = Run(root, "test", codex_cli.CodexCLI(root, "test"), Mock())
            ctx.folder.mkdir()
            ctx.stage = "planning"
            ctx.event("failure", target="planning", reason="Missing definition")
            with self.assertRaises(InfrastructureError):
                TrajectoryJudge().run(ctx, None)
            checkpoint, = (root / "calls").glob("*/checkpoint.json")
            self.assertEqual(ctx.model.resume(checkpoint), answer)

    def test_cli_resume_appends_only_the_exhausted_request(self):
        first = dict(shell_command="ls", done=False)
        done = dict(shell_command="printf ok", done=True)
        gate, attempts = self.cli_transport(first, "timeout", "timeout", "timeout", done)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = codex_cli.CodexCLI(root, "test")
            self.assertEqual(client("solution", SOLVE, {"remaining": 2}), first)
            with self.assertRaises(InfrastructureError):
                client("solution", SOLVE, {"remaining": 1})
            self.assertEqual(len(attempts), 4)
            calls = root / "calls"
            checkpoint = calls / "0004-solution/checkpoint.json"
            self.assertTrue(checkpoint.is_file())
            completed = calls / "0001-solution/decoded.json"
            self.assertEqual(json.loads(completed.read_text()), first)
            self.assertEqual(codex_cli.CodexCLI(root, "test").resume(checkpoint), done)
            self.assertEqual(json.loads(completed.read_text()), first)
            self.assertEqual(json.loads((calls / "0005-solution/decoded.json").read_text()), done)
        self.assertEqual(gate.slot.call_count, 5)
        self.assertNotEqual(attempts[0][1], attempts[1][1])
        self.assertEqual(attempts[1:], [attempts[1]] * 4)

    def test_regular_request_is_unchanged(self):
        request, original = codex_cli.render_request("Review", {"topic": "示例"})
        self.assertIsNone(original)
        self.assertEqual(request, codex_cli.PREFIX +
                         'Use no tools, files or network. Only the runner can retrieve sources.\n'
                         'Review\n\n# Input data\n{"topic":"示例"}')

    def test_oversized_request_preserves_each_observation_and_reference(self):
        # Repeated output differs on individual lines. Experiments are also
        # recorded with the judgment. Keep real data keys distinct from references.
        experiment = {"id": "probe", "script": "inspect\n" * 100}
        events = [dict(seq=i + 1, output=("shared line\r\n" * 1000 + f"result {i}\nend"),
                       experiments=[experiment], evidence_ids=[f"case-{i}"]) for i in range(90)]
        inputs = {"trajectory": events, "other": {"$copy": ["data"]}, "last": events[-1]}
        request, original = codex_cli.render_request("Review", inputs)
        self.assertGreater(len(original), codex_cli.MAX_INPUT_CHARS)
        self.assertLess(len(request), codex_cli.MAX_INPUT_CHARS)
        self.assertEqual(json.loads(original.split("# Input data\n")[1]), inputs)
        data = json.loads(request.split("# Input data\n")[1])

        def restore(value):
            if isinstance(value, list):
                return [restore(v) for v in value]
            if not isinstance(value, dict):
                return value
            if "$$copy" not in value:
                return {k: restore(v) for k, v in value.items()}
            source = data
            for step in value["$$copy"]:
                source = source[step]
            result = restore(source)
            if "replace_lines" in value:
                lines = result.splitlines(keepends=True)
                for number, line in value["replace_lines"].items():
                    lines[int(number) - 1] = line
                return "".join(lines)
            return result

        self.assertEqual(restore(data), inputs)
        self.assertEqual(codex_cli.render_request("Review", inputs), (request, original))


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
                    values = examples(native)
                    samples = [encode(v, native) for v in values] if schema is wire else values
                    self.assertEqual(len(samples), len(native["anyOf"]))
                    for value, example in zip(samples, values):
                        validate(schema, value)
                        self.assertEqual(example, decode(value, native) if schema is wire else value)
                    if role in ("verifier", "verifier_repair") or inputs.get("phase") == "repair":
                        self.assertNotIn("Example replies", text)
                        self.assertNotIn("return workspace.is_dir()", text)
                        samples = []
                    self.assertTrue(text.endswith(return_format(schema, samples)))

    def test_search_channels_and_community_keys_follow_the_available_sites(self):
        inputs = dict(communities={"example": "Example community"}, past_queries=[], sites=["man7.org"],
                      topic="Log files", grounding_materials=[], feedback=None)
        validate_inputs("search", inputs)
        contract = response_schema("search", inputs)
        searches = [
            dict(channel="github", query="log truncation"),
            dict(channel="crossref", query="logging"),
            dict(channel="stackexchange", query="logs", site="example"),
            dict(channel="docs", query="log", url="https://man7.org/example"),
        ]
        data = dict(searches=searches)
        self.assertEqual(decode(encode(data, contract), contract), data)
        for invalid in (dict(query="logs"), dict(stop="complete"), dict(searches=[]),
                        dict(searches=searches, stop="complete")):
            with self.subTest(data=invalid), self.assertRaises(InvalidResponse):
                validate(contract, invalid)
        for invalid in (dict(channel="docs", query="logs"), dict(channel="stackexchange", query="logs"),
                        dict(searches[2], site="stackoverflow"), dict(searches[2], site="Example community"),
                        dict(searches[0], site="example"), dict(searches[1], url=searches[3]["url"])):
            with self.subTest(search=invalid), self.assertRaises(InvalidResponse):
                validate(contract, dict(searches=[invalid]))
        no_sites = response_schema("search", dict(inputs, communities={}))
        validate(no_sites, dict(searches=searches[:2]))
        with self.assertRaises(InvalidResponse):
            validate(no_sites, dict(searches=[searches[2]]))
        later = response_schema("search", dict(inputs, past_queries=[data]))
        validate(later, dict(stop="complete"))
        validate(later, data)

    def test_solution_command_and_observation_share_the_shell_contract(self):
        native = response_schema("solution", {})
        wire, message = prepare(native, SOLVE)
        action, clarify, missing = examples(native)
        self.assertEqual(set(action), {"shell_command", "done"})
        self.assertIs(action["done"], False)
        self.assertEqual(set(clarify), {"needs_planning"})
        self.assertEqual(set(missing), {"missing"})
        self.assertIn(json.dumps({"answer": action}, separators=(",", ":")), message)
        fields = wire["properties"]["answer"]["anyOf"][0]["properties"]
        self.assertIn("/bin/sh -ec", fields["shell_command"]["description"])
        self.assertTrue(fields["done"]["description"])
        for invalid in (dict(script=":", done=True), dict(shell_command=":"), dict(action, done=1)):
            with self.assertRaises(InvalidResponse):
                validate(native, invalid)
        observation = input_schema("solution")["properties"]["observations"]["items"]
        validate(observation, dict(shell_command="false", exit_code=1, output=""))
        with self.assertRaises(InvalidResponse):
            validate(observation, dict(script="false", exit_code=1, output=""))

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

    def test_refinement_review_binds_probes_and_evidence_to_the_exact_pair(self):
        first, second = disputes(["Max", "Result-A"])
        second.update(solution_id="solution-002", evidence_ids=["solution-002/Result-A/probe-1"])
        inputs = dict(**PUBLIC, phase="review", errors=[first, second], remaining=1)
        active = response_schema("refinement", inputs)
        final = response_schema("refinement", dict(inputs, remaining=0))
        decision = dict(solution_id=first["solution_id"], criterion_id="Max", outcome="reproduced",
                        reason="Above the limit.", evidence_ids=first["evidence_ids"],
                        diagnosis=dict(issue="Missing upper limit.", correction="Check the maximum."))
        other = dict(solution_id=second["solution_id"], criterion_id="Result-A", outcome="not_reproduced",
                     reason="The file exists.", evidence_ids=second["evidence_ids"],
                     diagnosis=dict(issue="Judge checked a different path.", correction="Use the declared path."))
        probe = dict(solution_id=first["solution_id"], criterion_id="Max", script="cat out")
        for step in (probe, dict(probe, reference="echo 2")):
            request = dict(run=[step])
            self.assertEqual(decode(encode(request, active), active), request)
            with self.assertRaises(InvalidResponse):
                validate(final, request)
        reply = dict(decisions=[other, decision])
        self.assertEqual(decode(encode(reply, final), final), reply)
        for invalid in (dict(criterion_id="Result-A"), dict(solution_id=second["solution_id"]),
                        dict(evidence_ids=[]), dict(evidence_ids=["unseen"]), dict(evidence_ids=[1]),
                        dict(evidence_ids=other["evidence_ids"]), dict(outcome="unresolved"), dict(reason=" "),
                        dict(diagnosis={}), dict(diagnosis=dict(issue="Issue", correction=" "))):
            bad = dict(decisions=[other, dict(decision, **invalid)])
            with self.subTest(invalid=invalid):
                with self.assertRaises(InvalidResponse):
                    validate(final, bad)
                with self.assertRaises(InvalidResponse):
                    decode({"answer": bad}, final)
        for bad in (dict(run=[]), dict(run=[dict(probe, criterion_id="Result-A")]),
                    dict(run=[dict(probe, output="forged")]), dict(decisions=[decision]),
                    dict(reply, label_updates=[]), dict(reply, checks={})):
            with self.subTest(bad=bad), self.assertRaises(InvalidResponse):
                validate(active, bad)

    def test_refinement_rejects_duplicate_pairs_before_acting_and_corrects_only_the_reply(self):
        errors = disputes(TASK["success_criteria"])
        inputs = dict(**REFINEMENT_INPUT, phase="review", errors=errors, remaining=1)
        valid = examples(response_schema("refinement", inputs))[0]
        probe = dict(solution_id=errors[0]["solution_id"], criterion_id=errors[0]["criterion_id"], script=":")
        for field, duplicate in (("decisions", valid["decisions"][:1] * 2), ("run", [probe, probe])):
            bad = {field: duplicate}
            with self.subTest(field=field), TemporaryDirectory() as directory:
                model = Mock(request_gate=MODEL_REQUESTS, side_effect=[bad, valid])
                ctx = Run(Path(directory), "test", model, None, stage="refinement")
                ctx.folder.mkdir()
                self.assertEqual(ctx.ask("refinement", RECHECK, **inputs), valid)
                correction = model.call_args.args[2]["correction"]
                self.assertEqual(correction["previous"], bad)
                self.assertEqual(correction["error"]["field"], [field])

    def test_refinement_repair_is_limited_to_the_requested_checks(self):
        inputs = dict(**PUBLIC, phase="repair", requests=repair_requests(["Max"]))
        native = response_schema("refinement", inputs)
        check = dict(
            cases=dict(sample=dict(argv=["cat", {"fixture": "data"}])),
            fixtures={"data": "2"},
            check=dict(type="custom", source="return int(results['sample'].stdout)"),
        )
        patch = dict(checks={"Max": check})
        self.assertEqual(decode(encode(patch, native), native), patch)
        for invalid in (dict(checks={}), dict(checks={"Result-A": check}), dict(checks={"Max": check, "extra": check}),
                        dict(verifier_patch=patch), dict(patch, helpers=""), dict(patch, fixtures={}),
                        dict(patch, label_updates=[]), dict(patch, decisions=[]), dict(patch, run=[])):
            with self.subTest(invalid=invalid):
                with self.assertRaises(InvalidResponse):
                    validate(native, invalid)
                with self.assertRaises(InvalidResponse):
                    decode({"answer": invalid}, native)
        for keys in ([], ["unknown"]):
            with self.assertRaises(ValueError):
                response_schema("refinement", dict(inputs, requests=repair_requests(keys)))

    def test_refinement_phases_and_routing_branches_are_exclusive(self):
        review = dict(**REFINEMENT_INPUT, phase="review", errors=disputes(["Max"]), remaining=1)
        repair = dict(**REFINEMENT_INPUT, phase="repair", requests=repair_requests(["Max"]), remaining=0)
        for inputs, prompt in ((review, RECHECK), (repair, REFINE)):
            validate_inputs("refinement", inputs)
            native = response_schema("refinement", inputs)
            replies = examples(native)
            for one, two in combinations(replies, 2):
                with self.assertRaises(InvalidResponse):
                    validate(native, {**one, **two})
                mixed = {**encode(one, native)["answer"], **encode(two, native)["answer"]}
                with self.assertRaises(InvalidResponse):
                    decode({"answer": mixed}, native)
            planning, missing = replies[-2:]
            issue = planning["needs_planning"][0]
            with self.assertRaises(InvalidResponse):
                validate(native, dict(needs_planning=[dict(issue, criterion="unknown")]))
            for reply, target in ((planning, "planning"), (dict(missing, missing="Planning details"), "refinement")):
                with TemporaryDirectory() as directory:
                    model = Mock(request_gate=MODEL_REQUESTS, return_value=reply)
                    ctx = Run(Path(directory), "test", model, None, stage="refinement")
                    with self.assertRaises(Problem) as failed:
                        ctx.ask("refinement", prompt, **inputs)
                    self.assertEqual(failed.exception.target, target)
        for bad in (dict(review, requests=repair["requests"]), dict(repair, phase="review"),
                    dict(review, phase="repair"), dict(review, errors=[]), dict(repair, requests={})):
            with self.assertRaises(ValueError):
                validate_inputs("refinement", bad)
        for kind in ("contract_error", "checker_error", "review"):
            with self.assertRaises(ValueError):
                validate_inputs("refinement", dict(review, errors=[dict(review["errors"][0], error_type=kind)]))

        prior = dict(outcome="reproduced", reason="Violation", evidence_ids=["probe-1"], attempt=1, version=1)
        for extra in (dict(previous=prior), dict(feedback=dict(issue="Review label", correction="Change label"))):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                validate_inputs("refinement", dict(review, errors=[dict(review["errors"][0], **extra)]))

    def test_research_feedback_is_a_separate_branch_for_each_planning_request(self):
        feedback = dict(issue="The proposed operation needs data the source says is unavailable.",
                        correction="Verify which inputs are available and revise the operation.")
        reply = dict(needs_research=feedback)
        reference = dict(kind="reference", field=["task_instruction", "runtime_outputs", "generated", "producer"],
                         actual="other", expected="Declared output", options=["out"])
        previous = dict(task_instruction=dict(TASK, runtime_outputs={
            "generated": dict(type="file", description="New result.", producer="other")
        }))
        for inputs in ({}, dict(previous=previous, feedback=reference),
                       dict(previous=PUBLIC, clarification_ids=["Max"])):
            with self.subTest(inputs=inputs):
                native = response_schema("planning", inputs)
                wire, prompt = prepare(native, PLAN)
                self.assertEqual(wire, codex_cli.schema("planning", inputs))
                self.assertIn("needs_research", prompt.split("# Return Format")[1])
                encoded = encode(reply, native)
                validate(wire, encoded)
                self.assertEqual(decode(encoded, native), reply)
                for bad in (dict(examples(native)[0], **reply), dict(missing="Missing", **reply),
                            dict(needs_research=dict(feedback, issue=" ")),
                            dict(needs_research={"issue": "Incomplete"}),
                            dict(needs_research=dict(feedback, previous=PUBLIC))):
                    with self.assertRaises(InvalidResponse):
                        validate(native, bad)

    def test_planning_is_the_only_definition_of_success(self):
        plan = response_schema("planning", {})
        published = examples(plan)[0]
        self.assertEqual(set(published), {"task_instruction"})
        with self.assertRaises(ValueError):
            validate(plan, dict(published, extra_conditions={}))
        ids = published["task_instruction"]["success_criteria"]
        for role in ("verifier", "refinement"):
            inputs = published if role == "verifier" else dict(**published, phase="review", errors=disputes(ids))
            response = response_schema(role, inputs)
            spec = examples(response)[0]
            if role == "verifier":
                self.assertEqual(set(spec), {"checks"})
                for criterion in spec["checks"].values():
                    self.assertEqual(set(criterion), {"cases", "fixtures", "check"})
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
        bad, good = dict(shell_command=":", done="yes"), dict(shell_command=":", done=True)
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
                        dict(target="verifier"), dict(category="optional_improvement"),
                        dict(feedback=dict(valid["finding"]["feedback"], private_output="secret")),
                        dict(feedback=dict(issue="missing correction")),
                        dict(feedback=dict(issue=" ", correction="invalid issue"))):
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
            self.assertEqual(build.call_args.kwargs["steps"], 5)
            self.assertEqual(build.call_args.kwargs["refinement_rounds"], 0)
            self.assertEqual(build.call_args.kwargs["verifier_syntax_retries"], 1)
            build.return_value.run.assert_called_once_with(3, "refinement", proposal=None, max_tasks=None)
            build.return_value.run.reset_mock()
            argv.extend(["--retries", "1", "--max-tasks", "2", "--steps", "2"])
            self.assertEqual(cli.main(), 0)
            self.assertEqual(build.call_args.kwargs["steps"], 2)
            build.return_value.run.assert_called_once_with(1, "refinement", proposal=None, max_tasks=2)

    def test_independent_syntax_budget(self):
        for count in (0, 1, 4):
            pipeline = Pipeline(Path("unused"), "topic", None, verifier_syntax_retries=count)
            self.assertEqual(pipeline.ctx.verifier_syntax_retries, count)
        self.assertEqual(Pipeline(Path("unused"), "topic", None).ctx.verifier_syntax_retries, 2)
        for invalid in (-1, False, 1.5):
            with self.assertRaises(ValueError):
                Pipeline(Path("unused"), "topic", None, verifier_syntax_retries=invalid)
