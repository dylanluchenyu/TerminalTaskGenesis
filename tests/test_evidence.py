"""Offline measurements and repair. All executable commands here are fixed test fixtures."""

import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_agent_protocol import repair_requests
from test_pipeline import (
    Author, FixtureRuntime, directory_spec, disputes, expected_prompt, file_spec, offline_requests, review_decisions,
)

from terminaltaskgenesis.agents.evaluation_refinement.prompts import REPAIR, REVIEW as RECHECK
from terminaltaskgenesis.agents.initial_verifier.prompts import WRITE
from terminaltaskgenesis.agents.plan_agent import public_condition
from terminaltaskgenesis.agents.plan_agent.prompts import PLAN
from terminaltaskgenesis.agents.sol_agent.evidence import artifact_inventory, experiment
from terminaltaskgenesis.agents.sol_agent.prompts import SOLUTION_JUDGE
from terminaltaskgenesis.agents.trajectory_judge.prompts import REVIEW
from terminaltaskgenesis.harness.core import FAIL, PASS, UNKNOWN, verdict
from terminaltaskgenesis.llm.model import Model
from terminaltaskgenesis.pipeline import Pipeline
from terminaltaskgenesis.protocols.schemas import response_schema, validate
from terminaltaskgenesis.protocols.wire import decode, encode, prepare


class Bound(Author):
    """v0 compares correctly but misreads decimal and multi-digit artifacts."""

    def __init__(self):
        super().__init__()
        self.instruction = "Set the daily queue delay in delay.txt to one decimal number in seconds."
        self.rules = {"delay": "At most 10 s plus 0.25 s scheduler tolerance. Integer or decimal notation."}
        self.artifacts = {"delay.txt": file_spec("Queue delay")}
        self.solve = "wc -l < in/queue | awk '{print $1+7}' > delay.txt"
        self.other = "printf '%.2f\\n' 10 > delay.txt"
        self.wrong = "echo 14 > delay.txt"
        self.probes = {"delay": 'test -f "$SUBMISSION/delay.txt" || exit 4; cat "$SUBMISSION/delay.txt"'}
        self.references = {}
        self.fixture = {}
        self.initial = {"delay": "test -f delay.txt && grep -Eq '^[0-9]+$' delay.txt && cut -c1 delay.txt"}
        self.checks = {
            "delay": """test -f delay.txt && awk '
            NR == 1 && $0 ~ /^-?[0-9]+([.][0-9]+)?$/ {value=$0}
            END {if(NR != 1 || !length(value)) exit 1; print value}
            ' delay.txt"""
        }

    def __call__(self, role, prompt, inputs):
        data = super().__call__(role, prompt, inputs)
        if role == "planning":
            data["task_instruction"]["success_criteria"]["delay"].update(
                operator="le", reference=10, tolerance=0.25, justification="Scheduler resolution is 250 ms"
            )
        return data

    def cases(self, index):
        value = 15 + index
        return {"delay": dict(edit=f"echo {value} > delay.txt", description=f"Set {value} seconds")}


class MeasurementTests(unittest.TestCase):
    def setUp(self):
        offline_requests(self)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "run"
        self.doc = Path(tmp.name) / "source"
        self.doc.write_text("Review the daily queue")
        self.author = Bound()

    def generate(self, model=None, runtime=None, retries=0, until=None):
        pipeline = Pipeline(
            self.out, "Queue", model or self.author, sources=[self.doc], runtime=runtime or FixtureRuntime()
        )
        self.ctx = pipeline.ctx
        return pipeline.run(retries, until=until)

    def test_instruction_spells_out_the_effective_numeric_limits(self):
        rule = dict(text="Delay in seconds", reference=1.5)
        for op, tol, condition in [
            ("le", 0, "value <= 1.5"),
            ("ge", 0.1, "value >= 1.4"),
            ("eq", 0.2, "1.3 <= value <= 1.7"),
            ("eq", 0, "value = 1.5"),
        ]:
            with self.subTest(operator=op, tolerance=tol):
                public = public_condition(dict(rule, operator=op, tolerance=tol))
                self.assertIn(f"Pass if `{condition}`.", public)

    def test_strict_instead_of_inclusive_comparison_stops_before_solving(self):
        class Strict(FixtureRuntime):
            def compare_value(self, value, bounds):
                if value == bounds[1]:
                    return 1
                return super().compare_value(value, bounds)

        result = self.generate(runtime=Strict())
        self.assertEqual(result["history"][0]["target"], "verifier")
        review, = [i for k, i in self.author.calls if k == "judge"]
        self.assertFalse(review["acceptance"]["passed"])
        self.assertEqual(review["acceptance"]["stage"], "verifier")
        self.assertEqual(result["history"][0]["review"]["finding"]["category"], "invalid_evaluation")
        self.assertIn("Pass if `value <= 10.25`", self.ctx.instruction)
        last = [e for e in self.ctx.history if e["action"] == "boundary_check"][-1]
        self.assertEqual(last["rule"], "delay")
        self.assertIn(last["seq"], [e["seq"] for e in review["trajectory"]])
        self.assertEqual((last["value"], last["expected_exit"], last["exit_code"]), ("10.25", 0, 1))
        self.assertFalse(
            any(role in {"solution", "solution_judge", "mutation"} for role, _ in self.author.calls)
        )

    def test_revision_cannot_change_the_public_cutoff(self):
        class WrongCutoff(FixtureRuntime):
            def build(self, folder, log, fresh=False):
                if folder.name != "initial" and (folder / "limits.json").is_file():
                    path = folder / "limits.json"
                    limits = json.loads(path.read_text())
                    limits["delay"][1] = "10.26"
                    path.write_text(json.dumps(limits))
                return super().build(folder, log, fresh)

        result = self.generate(runtime=WrongCutoff())
        self.assertEqual(result["result"], "exported", result)
        review, = [i for k, i in self.author.calls if k == "judge"]
        self.assertTrue(review["acceptance"]["passed"])
        self.assertEqual(review["evaluation"]["status"], "complete")
        self.assertEqual(review["evaluation"]["version"], 0)
        self.assertTrue(review["evaluation"]["errors"])
        self.assertEqual(review["verifier"], self.ctx.initial.files)
        bad = [e for e in self.ctx.history if e["action"] == "boundary_check"
               and e["exit_code"] != e["expected_exit"]]
        self.assertTrue(bad)
        self.assertTrue(all(e["rule"] == "delay" and e["value"] == "10.26" for e in bad))
        self.assertEqual(self.ctx.grader.files, self.ctx.initial.files)
        history = json.loads((self.ctx.folder / "refinement.json").read_text())["history"]
        self.assertEqual(len(history), self.ctx.refinement_rounds)
        for item in history:
            self.assertEqual(item["accepted"], [])
            self.assertIn("delay", item["rejected"])
        for folder in (self.ctx.initial.folder, self.ctx.grader.folder):
            self.assertEqual(json.loads((folder / "limits.json").read_text())["delay"], [None, "10.25"])
        active = json.loads((self.out / "exported/tests/cases.json").read_text())
        self.assertEqual(active["delay"]["sample"]["shell"], self.author.initial["delay"])

    def test_verifier_only_repair_through_model_transport(self):
        # Exercise real request rendering and parsing, replacing the HTTP service only.
        judges = ("reader-a", "reader-b", "reader-c")
        judge_messages = {name: [] for name in judges}

        def respond(req, timeout):
            body = json.loads(req.data)
            role = body["response_format"]["json_schema"]["name"]
            expected = "reader" if role == "mutation" else "writer"
            system, task = body["messages"]
            self.assertEqual([system["role"], task["role"]], ["system", "user"])
            inputs = json.loads(task["content"])
            bases = {"planning": PLAN, "verifier": WRITE, "solution_judge": SOLUTION_JUDGE, "judge": REVIEW}
            if role == "refinement":
                bases[role] = {"review": RECHECK, "repair": REPAIR}[inputs["phase"]]
            if role in bases:
                wire, rendered = prepare(response_schema(role, inputs), bases[role])
                self.assertEqual(body["response_format"]["json_schema"]["schema"], wire)
                self.assertTrue(system["content"].endswith(rendered))
            else:
                for section in ("# Role", "# Inputs", "# Workflow", "# Hard Requirements"):
                    self.assertIn(section, system["content"])
            # Only the generated format may carry the task's public, dynamic reference enum.
            self.assertNotIn("delay.txt", system["content"].partition("# Return Format")[0])
            self.assertEqual(system["content"].count("# Return Format"), 1)
            self.assertEqual(body["response_format"]["type"], "json_schema")
            self.assertIs(body["response_format"]["json_schema"]["strict"], True)
            if role == "solution_judge":
                self.assertNotIn("judge_id", inputs)
                self.assertNotIn("replay_dir", inputs)
                self.assertEqual(inputs["task_instruction"], self.ctx.plan["task_instruction"])
                self.assertNotIn("instruction", inputs)
                self.assertFalse({"target_criterion_id", "judge_results", "label", "parent", "origin"} & inputs.keys())
                judge_messages[body["model"]].append(body["messages"])
                # The mock reviewer records its identity locally, outside the model prompt.
                inputs["judge_id"] = judges.index(body["model"]) + 1
            else:
                self.assertEqual(body["model"], expected)
            data = self.author(role, system["content"], inputs)
            reply = encode(data, response_schema(role, inputs))
            return io.BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(reply)}}]}).encode())

        with patch("terminaltaskgenesis.llm.model.request.urlopen", respond):
            result = self.generate(Model("writer", "reader", "http://localhost:4040/v1", judge_models=judges))
        self.assertEqual(result["result"], "exported", result)
        roles = [k for k, _ in self.author.calls]
        self.assertEqual(roles.count("mutation"), 1)
        reviewed = sum(not case.precheck for case in self.ctx.collection)
        self.assertEqual(roles.count("solution_judge"), 2 * 3 * reviewed)
        self.assertEqual(sum(e["action"] == "judge_result" for e in self.ctx.history), 3 * reviewed)
        # Different submissions may finish out of order. Compare every blind first request.
        starts = []
        for calls in judge_messages.values():
            first = [m for m in calls if not json.loads(m[1]["content"])["experiments"]]
            self.assertEqual(len(first), reviewed)
            self.assertEqual(len(calls), 2 * len(first))
            starts.append(first)
        self.assertCountEqual(starts[0], starts[1])
        self.assertCountEqual(starts[0], starts[2])
        # The response schema changes with the available evidence. All three seats
        # receive the same full review instructions and the same schema at each phase.
        for reviewed in (False, True):
            systems = {
                system["content"] for calls in judge_messages.values() for system, task in calls
                if bool(json.loads(task["content"])["experiments"]) == reviewed
            }
            self.assertEqual(len(systems), 1)
            self.assertIn(SOLUTION_JUDGE, systems.pop())
        folder = self.ctx.folder

        def rows(name):
            report = json.loads((folder / name).read_text())
            return {r["solution_id"]: r for r in report["cases"]}

        for stage in ("verifier", "refinement"):
            checks = [e for e in self.ctx.history if e["stage"] == stage and e["action"] == "boundary_check"]
            self.assertEqual(
                [(e["value"], e["exit_code"]) for e in checks], [("10.24", 0), ("10.25", 0), ("10.26", 1)]
            )
        before, after = rows("before.json"), rows("evaluation.json")
        by_id = {f"solution-{i:03}": c for i, c in enumerate(self.ctx.collection, 1)}
        self.assertEqual(set(before), set(after))
        self.assertEqual(set(after), set(by_id))
        originals = {c.script: name for name, c in by_id.items() if c.role == "original"}
        scripts = [self.author.solve, self.author.other, self.author.wrong]
        names = [originals[script] for script in scripts]
        self.assertEqual([before[n]["actual"]["delay"] for n in names], [True, False, True])
        self.assertEqual([after[n]["actual"]["delay"] for n in names], [True, True, False])
        self.assertEqual([after[n]["expected"]["delay"] for n in names], [PASS, PASS, FAIL])
        self.assertEqual(
            [by_id[name].judge_results[0]["experiments"][0]["probe"]["output"] for name in names],
            ["10\n", "10.00\n", "14\n"],
        )
        review_input, repair_input = [i for k, i in self.author.calls if k == "refinement"]
        self.assertEqual((review_input["phase"], repair_input["phase"]), ("review", "repair"))
        self.assertNotIn("requests", review_input)
        self.assertNotIn("errors", repair_input)
        self.assertEqual(set(repair_input["requests"]), {"delay"})
        history = json.loads((folder / "refinement.json").read_text())["history"]
        (iteration,) = history
        self.assertEqual(iteration["decision"], "advanced")
        self.assertEqual({e["error_type"] for e in iteration["errors_before"]},
                         {"false_positive", "false_negative"})
        self.assertFalse(iteration["errors_after"])
        self.assertEqual(iteration["label_updates"], [])
        self.assertEqual(iteration["accepted"], ["delay"])
        self.assertEqual(iteration["patch"]["delay"]["cases"]["sample"]["shell"], self.author.checks["delay"])
        self.assertEqual(self.ctx.grader.files["checks"]["delay"], iteration["patch"]["delay"])
        self.assertEqual(self.ctx.grader.files["checks"]["delay"]["fixtures"], {})
        decisions = iteration["decisions"]
        group = repair_input["requests"]["delay"]
        self.assertEqual(len(group["problems"]), len(decisions))
        self.assertEqual({item["solution_id"]: item["expected"] for item in group["confirmed"]},
                         {d["solution_id"]: after[d["solution_id"]]["expected"]["delay"] for d in decisions})
        self.assertEqual(len(decisions), len(iteration["errors_before"]))
        self.assertEqual({d["outcome"] for d in decisions}, {"reproduced", "not_reproduced"})
        for decision in decisions:
            self.assertEqual(decision["criterion_id"], "delay")
            self.assertTrue(decision["reason"] and decision["evidence_ids"])
            name = decision["solution_id"]
            error, = [e for e in review_input["errors"] if e["solution_id"] == name]
            self.assertEqual(error["fail_source"], "judge" if error["expected"] == FAIL else "verifier")
            self.assertTrue(error["claim"])
            self.assertTrue(set(decision["evidence_ids"]) <= set(error["evidence_ids"]))
            self.assertNotIn(before[name]["evidence_id"], error["evidence_ids"])
            self.assertIn(f"{name}/execution", error["evidence_ids"])
            self.assertIn(f"{name}/judge-1/probe-1", error["evidence_ids"])
        initial = json.loads((folder / "initial/cases.json").read_text())
        self.assertEqual(initial["delay"]["sample"]["shell"], self.author.initial["delay"])
        self.assertEqual(json.loads((folder / "initial/limits.json").read_text())["delay"], [None, "10.25"])
        self.assertEqual(
            (folder / "instruction.md").read_text(), (self.out / "exported/instruction.md").read_text()
        )
        name, mutant = next((name, c) for name, c in by_id.items() if c.role == "mutation")
        row = after[name]
        case = json.loads((self.out / mutant.evidence()["evidence_path"]).read_text())
        self.assertEqual(len(case["judge_results"]), 3)
        for judge in case["judge_results"]:
            self.assertEqual(judge["experiments"][0]["probe"]["output"], "15\n")
            self.assertEqual(judge["results"][0]["status"], FAIL)
            self.assertEqual(judge["results"][0]["evidence_ids"], [judge["experiments"][0]["id"]])
        self.assertEqual(case["criterion_labels"], {"delay": FAIL})
        self.assertFalse(row["actual"]["delay"])
        environment = next(i for k, i in self.author.calls if k == "environment")
        self.assertEqual(set(environment), {"instruction", "scope", "previous", "feedback"})
        self.assertEqual(environment["instruction"], self.ctx.plan["task_instruction"])
        self.assertIsNone(environment["previous"])
        self.assertIsNone(environment["feedback"])
        self.assertNotIn(self.author.initial["delay"], json.dumps(environment))
        verifier = next(i for k, i in self.author.calls if k == "verifier")
        self.assertEqual(set(verifier["workspace"]), {"files", "directories", "base_image", "install"})
        review = next(i for k, i in self.author.calls if k == "judge")
        for inputs in (verifier, review_input, repair_input, review):
            self.assertEqual(inputs["task_instruction"], self.ctx.plan["task_instruction"])
            self.assertNotIn("instruction", inputs)
            self.assertNotIn("plan", inputs)
        self.assertEqual(review_input["verifier"], self.ctx.initial.files)
        self.assertEqual(repair_input["verifier"], self.ctx.initial.files)
        self.assertEqual(review["verifier"], self.ctx.grader.files)
        self.assertEqual(set(review["verifier"]["checks"]), set(self.ctx.criteria))
        explanation = (self.out / "exported/README.md").read_text()
        self.assertIn(public_condition(self.ctx.criteria["delay"]), explanation)
        self.assertIn("tests/cases.json", explanation)
        self.assertIn(self.ctx.grader.files["checks"]["delay"]["check"]["source"], explanation)
        active = json.loads((self.out / "exported/tests/cases.json").read_text())
        self.assertEqual(active["delay"]["sample"]["shell"], self.author.checks["delay"])
        self.assertNotEqual(active, initial)
        self.assertNotIn("audit", [role for role, _ in self.author.calls])

    def test_equivalent_parameter_edit_is_retained_with_mutation_provenance(self):
        original = self.author.cases

        def equivalent(index):
            data = original(index)
            data["delay"]["edit"] = f"echo {9 - index} > delay.txt"
            return data

        self.author.cases = equivalent
        result = self.generate()
        self.assertEqual(result["result"], "exported", result)
        mutations = [c for c in self.ctx.collection if c.role == "mutation"]
        self.assertEqual(len(mutations), 3)
        for c in mutations:
            self.assertTrue(c.valid)
            self.assertEqual(c.rule, "delay")
            self.assertIn(c.parent, [p.name for p in self.ctx.valid_solutions])
            self.assertEqual(c.expected, {"delay": PASS})
            self.assertEqual([j["results"][0]["status"] for j in c.judge_results], [PASS] * 3)
        self.assertTrue(any(c.status == FAIL and c.outputs for c in self.ctx.collection if c.role == "original"))

    def probe_context(self, rule, files, submission):
        from terminaltaskgenesis.harness.core import Run, write_files

        ctx = Run(self.out, "Review", None, FixtureRuntime())
        ctx.folder.mkdir(parents=True)
        ctx.image = str(ctx.folder / "environment")
        write_files(Path(ctx.image) / "workspace", files)
        ctx.plan = {"task_instruction": {
            "objective": "Inspect the submitted result.",
            "success_criteria": {"item": rule},
            "initial_state": {path: file_spec("Starting file") for path in files},
            "deliverables": {path: file_spec("Submitted file") for path in submission},
            "runtime_outputs": {},
        }}
        write_files(ctx.folder / "artifacts", submission)
        return ctx

    def test_runtime_probe_explicitly_runs_the_producer_against_pristine_inputs(self):
        rule = dict(text="Reproduce the initial result.")
        ctx = self.probe_context(rule, {"out file": "42\n"}, {"run": "echo 42 > 'out file'"})
        task = ctx.plan["task_instruction"]
        task["runtime_outputs"] = {"out file": dict(file_spec("Rebuilt result"), producer="run")}
        root = ctx.folder / "artifacts"
        request = dict(
            script="""test "$#" -eq 0
test -f "$SUBMISSION/run"
clear_outputs 'out file'
test ! -e 'out file'
sh "$SUBMISSION/run"
cat 'out file'""",
            reference="""test ! -e run
cat 'out file'""",
        )
        record = experiment(ctx, ctx.image, root, "judge", 1, "item", request)
        self.assertEqual(set(record), {"id", "rule", "script", "probe", "reference_script", "reference"})
        self.assertEqual(record["script"], request["script"])
        self.assertEqual(record["probe"], {"exit_code": 0, "output": "42\n"})
        self.assertEqual(record["probe"], record["reference"])
        self.assertFalse((root / "out file").exists())
        (root / "run").unlink()
        missing = experiment(ctx, ctx.image, root, "judge", 2, "item", request)
        self.assertNotEqual(missing["probe"]["exit_code"], 0)

    def test_one_probe_compares_original_submission_and_regeneration_at_the_same_path(self):
        from terminaltaskgenesis.agents.plan_agent import validate_instruction

        ctx = self.probe_context(
            {"text": "Regenerate the report from the submitted result."},
            {"result": "starter"}, {"run": "printf final > result", "result": "submitted"},
        )
        task = ctx.plan["task_instruction"]
        task["runtime_outputs"] = {"result": dict(file_spec("New result"), producer="run")}
        validate_instruction(task)
        root = ctx.folder / "artifacts"
        record = experiment(ctx, ctx.image, root, "judge", 1, "item", dict(
            script='clear_outputs result; sh run; cat "$SUBMISSION/result" result', reference="cat result"))
        self.assertEqual(record["probe"], {"exit_code": 0, "output": "submittedfinal"})
        self.assertEqual(record["reference"], {"exit_code": 0, "output": "starter"})
        self.assertEqual((root / "result").read_text(), "submitted")

    def test_multifile_probe_keeps_the_submitted_dependencies_isolated_from_pristine_inputs(self):
        from terminaltaskgenesis.harness.core import digest

        rule = {"text": "Reproduce the input."}
        files = {"in": "42\n", "tool": "echo starter"}
        submitted = {"launch": "sh tool > result", "tool": "cat in 'my config'", "my config": "extra\n",
                     "result": "stale\n"}
        ctx = self.probe_context(rule, files, submitted)
        artifacts = ctx.folder / "artifacts"
        original = digest(artifacts)
        request = dict(
            script="""test -f "$SUBMISSION/launch"
clear_outputs result
test ! -e result
sh launch
test "$(cat "$SUBMISSION/result")" = stale
cat result""",
            reference="""test ! -e launch && test ! -e "$SUBMISSION/tool" || exit 1
test "$(sh tool)" = starter
cat in""",
        )
        record = experiment(ctx, ctx.image, artifacts, "judge", 1, "item", request)
        self.assertEqual(record["probe"], {"exit_code": 0, "output": "42\nextra\n"})
        self.assertEqual(record["reference"], {"exit_code": 0, "output": "42\n"})
        self.assertEqual(digest(artifacts), original)
        (artifacts / "tool").unlink()
        missing = experiment(ctx, ctx.image, artifacts, "judge", 2, "item", request)
        self.assertNotEqual(missing["probe"]["exit_code"], 0)
        absence = experiment(ctx, ctx.image, artifacts, "judge", 3, "item", dict(
            script='test ! -e "$SUBMISSION/tool"; test ! -e tool', reference="test -f tool"))
        self.assertEqual(absence["probe"]["exit_code"], 0)
        self.assertEqual(absence["reference"]["exit_code"], 0)

    def test_submission_identity_includes_empty_directories_and_executable_mode(self):
        from terminaltaskgenesis.harness.core import Submission, digest

        def capture():
            return Submission("trial", ":", directory, {}, digest(directory), 0, "original")

        directory = self.out
        directory.mkdir()
        path = directory / "program"
        path.write_bytes(b"\x00\xfe")
        path.chmod(0o644)
        original = capture()
        path.chmod(0o755)
        executable = capture()
        self.assertEqual(original.outputs, executable.outputs)
        self.assertFalse(original.same_outputs(executable))
        self.assertFalse(original.unchanged())
        (directory / "empty").mkdir()
        with_empty = capture()
        self.assertFalse(executable.same_outputs(with_empty))
        inventory = artifact_inventory(with_empty)
        self.assertEqual(inventory["empty"]["type"], "directory")
        self.assertNotIn("preview", inventory["program"])
        self.assertEqual(inventory["program"]["sha256"], original.outputs["program"])

    def test_nested_paths_are_transferred_once_in_either_order(self):
        from terminaltaskgenesis.harness.core import Run

        for paths in (["bundle", "bundle/out"], ["bundle/out", "bundle"]):
            ctx = Run(self.out, "task", None, None)
            outputs = {
                p: directory_spec("Tree") if p == "bundle" else file_spec("Artifact")
                for p in paths + ["bundle-2"]
            }
            ctx.plan = {"task_instruction": {"deliverables": outputs}}
            self.assertEqual(ctx.artifacts, ["bundle", "bundle-2"])
            self.assertEqual(ctx.deliverables, outputs)
            self.assertIn("bundle/out", ctx.deliverables)

    def test_review_fields_are_typed_and_scoped_to_available_evidence(self):
        inputs = dict(task_instruction={"success_criteria": {"item": {"text": "Report status."}}},
                      experiments=[dict(rule="item", id="probe-1")], remaining=0)
        schema = response_schema("solution_judge", inputs)
        valid = dict(criterion_id="item", status=FAIL, reason="measured a difference", evidence_ids=["probe-1"])
        validate(schema, {"results": [valid]})
        for update in (dict(evidence_ids=[True]), dict(evidence_ids=["probe-2"]), dict(criterion_id="other"),
                       dict(evidence_ids=[]), dict(status="error"), dict(reason="")):
            with self.subTest(update=update), self.assertRaises(ValueError):
                validate(schema, {"results": [dict(valid, **update)]})
        validate(schema, {"results": [dict(valid, status=UNKNOWN, reason="inconclusive", evidence_ids=[])]})
        inputs["task_instruction"]["success_criteria"]["other"] = {"text": "Compare both files."}
        inputs["experiments"].append(dict(rule="other", id="probe-2"))
        schema = response_schema("solution_judge", inputs)
        other = dict(valid, criterion_id="other", evidence_ids=["probe-2"])
        validate(schema, {"results": [valid, other]})
        with self.assertRaises(ValueError):
            validate(schema, {"results": [dict(valid, evidence_ids=["probe-2"]), other]})

    def test_model_outputs_must_select_one_response_shape(self):
        from terminaltaskgenesis.protocols.schemas import validate_response
        from terminaltaskgenesis.protocols.return_format import examples

        suite = dict(checks={"item": dict(
            cases=dict(probe=dict(shell="printf x")), fixtures={},
            check=dict(type="custom", source="return results['probe'].stdout == b'x'"),
        )})
        grading = dict(task_instruction={"success_criteria": {"item": {"text": "Check the result."}}})
        inputs = {
            "verifier": grading,
            "refinement": dict(grading, phase="repair", requests=repair_requests(["item"])),
            "solution_judge": dict(grading, experiments=[], remaining=1),
            "material_score": dict(sources=[{"id": "S1"}]),
            "research": dict(sources=[{"id": "S1"}], ideas_n=1),
            "search": dict(past_queries=[], communities={}, sites=[]),
        }
        patch_value = dict(checks=suite["checks"])
        validate_response("refinement", patch_value, inputs["refinement"])
        for role, reply in [
            ("refinement", dict(patch_value, label="PASS")),
            ("environment", {"needs_planning": "Which input?", "files": {}}),
            ("environment", {"base_image": "image", "install": "", "files": {}, "smoke": ":", "materials": {}}),
            ("solution_judge", {"run": {"item": {"script": ":"}}, "results": []}),
            ("solution", {"shell_command": ":", "done": True, "needs_planning": "Which units?"}),
            ("material_score", {"scores": {}, "sources": []}),
            ("research", {"ideas": [], "missing": "Y"}),
            ("search", {"searches": [{"channel": "github", "query": "term"}], "sources": []}),
            ("research", {"task_idea": "X", "materials": []}),
            ("planning", {"task_instruction": {}}),
            ("planning", dict(examples(response_schema("planning", {}))[0], checks={})),
            ("verifier", dict(suite, solution="not a verifier field")),
            ("refinement", dict(patch_value, success_criteria={})),
            ("refinement", dict(patch_value, decisions=[])),
            ("refinement", dict(patch_value, verifier_patch=dict(checks={"extra": suite["checks"]["item"]}))),
            ("refinement", dict(patch_value, reasons={"extra": "Invent a condition."})),
            ("verifier", dict(suite, comparisons={})),
            ("refinement", dict(patch_value, comparisons={})),
            ("verifier", dict(suite, needs_planning="")),
            *[
                (role, {k: v for k, v in response.items() if k != missing})
                for role, response in (("verifier", suite), ("refinement", patch_value)) for missing in response
            ],
        ]:
            with self.subTest(role=role, reply=reply), self.assertRaisesRegex(ValueError, role):
                validate_response(role, reply, inputs.get(role, {}))

    def test_shell_contract_excludes_nul_without_rewriting_escapes(self):
        from terminaltaskgenesis.agents.sol_agent.generation import shell_script

        for bad in ("  ", None, 12, "echo \x00"):
            self.assertFalse(shell_script(bad))
        self.assertTrue(shell_script(r"printf '\0'"))

    def test_optional_reference_command_runs_only_when_requested(self):
        ctx = self.probe_context({"text": "Copy the input."}, {"source": "a"}, {"data": "a"})
        root = ctx.folder / "artifacts"
        request = {"script": 'cat "$SUBMISSION/data"'}
        observation = experiment(ctx, ctx.image, root, "probe", 1, "item", request)
        self.assertEqual(set(observation), {"id", "rule", "script", "probe"})
        self.assertEqual(observation["probe"], {"exit_code": 0, "output": "a"})
        separate = experiment(ctx, ctx.image, root, "probe", 2, "item",
                              dict(request, reference="test ! -e data; cat source"))
        self.assertEqual(separate["reference"], observation["probe"])
        self.assertNotEqual(observation["id"], separate["id"])

    def test_probe_schema_rejects_bad_commands_before_execution(self):
        inputs = dict(task_instruction={"success_criteria": {"item": {"text": "Report status."}}}, experiments=[], remaining=1)
        schema = response_schema("solution_judge", inputs)
        for request in ({"script": "cat", "reference": "echo \0"},
                        {"script": "echo \0", "reference": "cat"},
                        {"script": "cat", "reference": "cat", "expected": "a"}):
            with self.subTest(request=request), self.assertRaises(ValueError):
                validate(schema, {"run": {"item": request}})
        for command in ({"script": "printf ready; exit 3"},
                        {"script": 'cat "$SUBMISSION/a" "$SUBMISSION/b"', "reference": "cat source"}):
            reply = {"run": {"item": command}}
            self.assertEqual(decode(encode(reply, schema), schema), reply)

    def test_invocation_probes_bind_only_public_slots_for_both_reviewers(self):
        from terminaltaskgenesis.agents.evaluation_refinement.schema import check_reply as review_check
        from terminaltaskgenesis.agents.sol_agent.schema import check_reply as judge_check
        from terminaltaskgenesis.protocols.schemas import InvalidResponse

        ctx = self.probe_context({"text": "Read input."}, {"data": "x"}, {"tool": "cat data"})
        task = ctx.plan["task_instruction"]
        task["invocation"] = {"argv": ["sh", {"deliverable": "tool"},
                                       {"input_file": "data", "replaceable": True},
                                       {"parameter": "mode", "choices": ["a", "b"], "default": "a"}]}
        command = dict(case={"args": {"data": {"fixture": "test"}, "mode": "b"}}, fixtures={"test": "y"})
        for role, prompt in (("solution_judge", SOLUTION_JUDGE), ("refinement", RECHECK)):
            inputs = dict(task_instruction=task, experiments=[], remaining=1)
            if role == "solution_judge":
                def reply(request):
                    return {"run": {"item": request}}

                def check(response):
                    judge_check(role, inputs, response)
            else:
                inputs.update(phase="review", errors=disputes(["item"]))

                def reply(request):
                    return {"run": [dict(request, solution_id="solution-001", criterion_id="item")]}

                def check(response):
                    review_check(inputs, response)
            schema = response_schema(role, inputs)
            wire, _ = prepare(schema, prompt)
            for request in (command, dict(case={}, fixtures={})):
                encoded = encode(reply(request), schema)
                validate(wire, encoded)
                self.assertEqual(decode(encoded, schema), reply(request))
                check(reply(request))
            for invalid in (dict(script="echo bypass"), dict(command, script=":"), dict(command, case={"argv": ["a"]}),
                            dict(command, case={"shell": "x"}), dict(command, case={"stdin": "x"}),
                            dict(command, case={"args": {"data": {"path": "elsewhere"}}}),
                            dict(command, case={"args": {"mode": "c"}})):
                with self.subTest(role=role, invalid=invalid), self.assertRaises(InvalidResponse):
                    validate(schema, reply(invalid))
            with self.assertRaises(InvalidResponse) as caught:
                check(reply(dict(command, fixtures={})))
            self.assertEqual(caught.exception.feedback["kind"], "reference")
            self.assertIn("test", caught.exception.feedback["expected"])

    def test_invocation_probe_preserves_exit_files_literal_values_and_reference_isolation(self):
        from terminaltaskgenesis.agents.sol_agent.schema import PROBE

        source = 'cat "$1" - > "$2"; printf "%s" "$3"; printf rejected >&2; exit 7'
        ctx = self.probe_context({"text": "Copy input."}, {"in": "initial"}, {"tool": source})
        task = ctx.plan["task_instruction"]
        task["runtime_outputs"] = {"report": dict(file_spec("Copy"), producer="tool")}
        task["invocation"] = {"stdin": True, "argv": [
            "sh", {"deliverable": "tool"}, {"input_file": "in", "replaceable": True, "variable": True},
            {"output_file": "report", "variable": True}, {"parameter": "mode", "default": "a"}]}
        value = "quoted '$(exit 8)'\\n\n"
        path = "out file; exit 5"
        request = dict(case=dict(args={"in": dict(path="nested/in file", fixture="sample"),
                                       "report": path, "mode": value}, stdin="tail"),
                       fixtures={"sample": value}, reference="test ! -e tool; cat in")
        record = experiment(ctx, ctx.image, ctx.folder / "artifacts", "probe", 1, "item", request)
        validate(PROBE, record)
        self.assertEqual(record["probe"], dict(exit_code=7, stdout=value, stderr="rejected"))
        self.assertEqual(record["output_paths"], {"report": path})
        self.assertEqual(set(record["outputs"]), {path})
        self.assertEqual(record["outputs"][path]["preview"], value + "tail")
        self.assertEqual(record["reference"], dict(exit_code=0, output="initial"))
        self.assertEqual((ctx.folder / "artifacts/tool").read_text(), source)

    def test_invocation_probe_resets_private_directories_and_relocates_originals(self):
        ctx = self.probe_context({"text": "Read directory."}, {"data/original": "original"},
                                 {"tool": 'cat "$1"/*'})
        task = ctx.plan["task_instruction"]
        task["initial_state"] = {"data": directory_spec("Data")}
        task["invocation"] = {"argv": ["sh", {"deliverable": "tool"},
                                       {"input_dir": "data", "replaceable": True, "variable": True}]}
        for n, (change, expected) in enumerate((({"fixture": "new"}, "private"),
                                                 ({"path": "other/dir"}, "original")), 1):
            request = dict(case={"args": {"data": change}}, fixtures={"new/other": "private"})
            record = experiment(ctx, ctx.image, ctx.folder / "artifacts", "probe", n, "item", request)
            self.assertEqual(record["probe"], dict(exit_code=0, stdout=expected, stderr=""))
            self.assertEqual(record["outputs"], {})

    def test_probe_keeps_arbitrary_text_and_failed_exit_separate(self):
        ctx = self.probe_context({"text": "Check stdout and exit status."}, {}, {"data": "a"})
        for code, output in ((2, "syntax error\nTTG_VALUE\n"), (0, "diagnostic\nTTG_VALUE\ntest"),
                             (0, "truncated data"), (1, "PASS")):
            with self.subTest(code=code, output=output):
                request = {"script": f"""test "$#" -eq 0; printf '%s' '{output}'; exit {code}"""}
                record = experiment(ctx, ctx.image, ctx.folder / "artifacts", "probe", 1, "item", request)
                self.assertEqual(record["probe"], {"exit_code": code, "output": output})
                self.assertNotIn("status", record)

    def test_public_measurements_round_trip_without_text_inference(self):
        from terminaltaskgenesis.protocols.return_format import examples

        schema = response_schema("planning", {})
        proposal = examples(schema)[0]
        task = proposal["task_instruction"]
        task["success_criteria"] = {
            "literal": dict(text="Print ok followed by a newline."),
            "bound": dict(text="Seconds", operator="le", reference=10,
                          tolerance=0.25, justification="Clock resolution"),
        }
        self.assertEqual(decode(encode(proposal, schema), schema), proposal)
        self.assertEqual(set(proposal), {"task_instruction"})
        requests = repair_requests(task["success_criteria"])
        for role in ("verifier", "refinement"):
            inputs = proposal if role == "verifier" else dict(proposal, phase="repair", requests=requests)
            native = response_schema(role, inputs)
            spec = examples(native)[0]
            checks = spec["checks"]
            self.assertEqual(decode(encode(spec, native), native), spec)
            self.assertEqual(checks.keys(), task["success_criteria"].keys())
            self.assertEqual(checks["bound"]["check"]["type"], "custom")
            checks["bound"]["check"] = dict(type="builtin", function="file_exists", args={"path": "counts.json"})
            with self.assertRaises(ValueError):
                validate(native, spec)

    def test_execution_host_failure_does_not_become_a_measurement(self):
        from terminaltaskgenesis.harness.core import InfrastructureError

        ctx = self.probe_context({"text": "Print the expected answer."}, {}, {"answer": "different"})
        with patch("terminaltaskgenesis.harness.runtime.execute", side_effect=InfrastructureError("Unavailable")):
            with self.assertRaises(InfrastructureError):
                experiment(ctx, ctx.image, ctx.folder / "artifacts", "probe", 1, "item",
                           {"script": 'cat "$SUBMISSION/answer"'})

    def test_duplicate_key_does_not_fail_a_separate_locale_requirement(self):
        ctx = self.probe_context({}, {"input": "NULL Hello\nfr-FR Bonjour\n"},
                                 {"rows": "NULL Hello\nNULL Hello\nfr-FR Bonjour\n"})
        rules = ctx.criteria
        rules.clear()
        observations = {}
        for i, (key, locale) in enumerate((("R1", "NULL"), ("R2", "fr-FR")), 1):
            rules[key] = {"text": f"Match the input rows for {locale}."}
            select = f"grep '^{locale} '"
            request = dict(script=select + ' "$SUBMISSION/rows"', reference=select + " input")
            record = experiment(ctx, ctx.image, ctx.folder / "artifacts", "judge", i, key, request)
            observations[record["rule"]] = (record["probe"]["output"], record["reference"]["output"])
        self.assertEqual(observations, {"R1": ("NULL Hello\nNULL Hello\n", "NULL Hello\n"),
                                        "R2": ("fr-FR Bonjour\n", "fr-FR Bonjour\n")})

    def test_literal_newlines_and_status_words_are_not_interpreted_as_labels(self):
        rule = {"text": "Print hello and a newline."}
        ctx = self.probe_context(rule, {}, {"answer": ""})
        artifacts = ctx.folder / "artifacts"
        for value in ("hello\n", "hello\n\n", "PASS", "FALSE", "unknown", "   ", "", "FAIL\n"):
            with self.subTest(value=value):
                (artifacts / "answer").write_text(value)
                reading = experiment(ctx, ctx.image, artifacts, "measure", 1, "item",
                                     {"script": 'cat "$SUBMISSION/answer"'})
                self.assertEqual(reading["probe"], {"exit_code": 0, "output": value})
                self.assertNotIn("status", reading)

    def test_builtin_paths_are_explicit_in_both_generation_and_authorized_repair(self):
        task = dict(objective="Submit and regenerate a report.", initial_state={},
                    deliverables={"out": file_spec("Report"), "tool": file_spec("Generator")},
                    runtime_outputs={"out": dict(file_spec("Regenerated report"), producer="tool")},
                    success_criteria={"report": dict(text="Submit the report.")})
        check = dict(type="builtin", function="file_exists", args={"path": "out"})
        for role in ("verifier", "refinement"):
            inputs = dict(task_instruction=task)
            spec = dict(checks={"report": dict(cases={}, fixtures={}, check=check)})
            if role == "refinement":
                inputs.update(phase="repair", requests=repair_requests(["report"]))
            schema = response_schema(role, inputs)
            validate(schema, spec)
            spec["checks"]["report"]["check"] = dict(check, args={})
            with self.assertRaises(ValueError):
                validate(schema, spec)

    def test_readme_links_to_each_stage_prompt(self):
        root = Path(__file__).resolve().parents[1]
        readme = (root / "README.md").read_text()
        for source in (root / "terminaltaskgenesis/agents").glob("*/prompts.py"):
            self.assertIn(f"({source.relative_to(root).as_posix()})", readme)

    def test_verifier_prompts_use_the_runner_interface_and_generated_format(self):
        for text in (WRITE, REPAIR):
            self.assertIn("handoff(", text)
            self.assertIn("results[", text)
            self.assertIn(".outputs[", text)
        for prompt in (PLAN, WRITE, RECHECK, REPAIR, REVIEW):
            self.assertNotIn("# Return Format", prompt)

    def test_check_ids_and_task_cannot_be_redefined_by_grading(self):
        from terminaltaskgenesis.protocols.return_format import examples

        proposal = examples(response_schema("planning", {}))[0]
        task = proposal["task_instruction"]
        requests = repair_requests(task["success_criteria"])
        for role in ("verifier", "refinement"):
            inputs = proposal if role == "verifier" else dict(proposal, phase="repair", requests=requests)
            schema = response_schema(role, inputs)
            example = examples(schema)[0]
            with self.assertRaises(ValueError):
                validate(schema, dict(example, task_instruction=task))
            unknown = {"unknown": next(iter(example["checks"].values()))}
            with self.assertRaises(ValueError):
                validate(schema, dict(example, checks=unknown))
            self.assertEqual(example["checks"].keys(), task["success_criteria"].keys())
            for key in task["success_criteria"]:
                incomplete = dict(example["checks"])
                incomplete.pop(key)
                with self.assertRaises(ValueError):
                    validate(schema, dict(example, checks=incomplete))

    def test_numeric_probes_do_not_run_the_business_checker(self):
        self.author.initial = {"delay": "exit 2"}
        result = self.generate(until="verifier")
        self.assertEqual(result["result"], "draft")
        self.assertTrue(any(e["action"] == "boundary_check" for e in self.ctx.history))
        self.assertFalse(any(e["action"] in ("grade", "checker_error") for e in self.ctx.history))
        self.assertFalse(any(k in {"solution", "solution_judge", "mutation"} for k, _ in self.author.calls))

    def test_refinement_requires_reason_and_evidence_before_requesting_repairs(self):
        task = self.author("planning", PLAN, {})["task_instruction"]
        errors = disputes(["delay"])
        schema = response_schema("refinement", dict(task_instruction=task, phase="review", errors=errors))
        spec = review_decisions(errors)
        validate(schema, spec)
        for field in ("reason", "evidence_ids", "criterion_id", "solution_id", "outcome"):
            invalid = dict(spec["decisions"][0])
            invalid.pop(field)
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate(schema, dict(spec, decisions=[invalid]))

    def test_judge_can_check_public_baseline_separately_from_submission(self):
        rule = dict(text="Preserve public input.")
        ctx = self.probe_context(rule, {"file": "before"}, {"file": "after"})
        record = experiment(ctx, ctx.image, ctx.folder / "artifacts", "probe", 1, "item", dict(
            script='cat "$SUBMISSION/file"; cat file', reference='test -z "$SUBMISSION"; cat file'))
        self.assertEqual(record["probe"], {"exit_code": 0, "output": "afterafter"})
        self.assertEqual(record["reference"], {"exit_code": 0, "output": "before"})

    def test_public_contract_and_verifier_workspace_agree_across_roles(self):
        from terminaltaskgenesis.protocols.inputs import input_schema

        verifier = input_schema("verifier")
        self.assertEqual(set(verifier["properties"]["workspace"]["required"]),
                         {"base_image", "install", "files", "directories"})
        self.assertEqual(verifier["$defs"]["task"], input_schema("environment")["$defs"]["task"])
        self.assertTrue({"submissions", "judge_results", "grades"}.isdisjoint(
            verifier["properties"]
        ))

    def test_replay_differences_leave_original_observations_intact(self):
        script_under_test = self.author.solve

        class Replays(FixtureRuntime):
            def execute(self, image, script, **kwargs):
                capture = kwargs.get("capture")
                if capture and script == script_under_test:
                    if capture.parent.name == "judge-1":
                        script = "echo 10.00 > delay.txt"
                    elif capture.parent.name == "judge-2":
                        script = "echo 14 > delay.txt"
                return super().execute(image, script, **kwargs)

        result = self.generate(runtime=Replays(), until="solutions")
        self.assertEqual(result["result"], "draft", result)
        candidate = next(c for c in self.ctx.collection if c.script == script_under_test)
        self.assertEqual((candidate.artifacts / "delay.txt").read_text(), "10\n")
        first, second, third = candidate.judge_results
        self.assertNotEqual(first["replay"]["outputs"], second["replay"]["outputs"])
        self.assertNotEqual(first["replay"]["outputs"], third["replay"]["outputs"])
        self.assertEqual(third["replay"]["outputs"], candidate.outputs)
        for judge in candidate.judge_results:
            self.assertEqual(judge["experiments"][0]["probe"]["output"], "10\n")

    def test_failed_replay_is_an_execution_error(self):
        from terminaltaskgenesis.harness.core import InfrastructureError

        class Unavailable(FixtureRuntime):
            def execute(self, image, script, **kwargs):
                capture = kwargs.get("capture")
                if capture and capture.parent.name == "judge-3":
                    raise InfrastructureError("replay unavailable")
                return super().execute(image, script, **kwargs)

        with self.assertRaisesRegex(InfrastructureError, "replay unavailable"):
            self.generate(runtime=Unavailable(), until="solutions")
        self.assertFalse(self.ctx.collection)
        self.assertFalse(any(k == "mutation" for k, _ in self.author.calls))

    def test_final_grades_preserve_distinct_equivalent_outputs(self):
        base = self.author.cases

        def equivalent(index):
            data = base(index)
            if index == 0:
                data["delay"]["edit"] = "echo 10.000 > delay.txt"
            return data

        self.author.cases = equivalent
        result = self.generate(until="refinement")
        self.assertEqual(result["result"], "draft", result)
        rows = json.loads((self.ctx.folder / "evaluation.json").read_text())["cases"]
        actual = {r["solution_id"]: r["actual_label"] for r in rows}
        outcomes = {(case.artifacts / "delay.txt").read_text().strip(): actual[f"solution-{i:03}"]
                    for i, case in enumerate(self.ctx.collection, 1) if (case.artifacts / "delay.txt").exists()}
        self.assertEqual([outcomes[key] for key in ("10", "10.00", "10.000", "14")], [PASS, PASS, PASS, FAIL])

    def test_conflicting_observations_are_a_judge_decision(self):
        def answer(role, prompt, inputs):
            if role == "solution_judge" and inputs["script"] == self.author.solve:
                records = inputs["experiments"]
                if len(records) == 1:
                    return {"run": {"delay": {"script": "echo 11"}}}
                if len(records) == 2:
                    return {"results": [dict(
                        criterion_id="delay", status=UNKNOWN, reason="Unresolved discrepancy",
                        evidence_ids=[r["id"] for r in records],
                    )]}
            return self.author(role, prompt, inputs)

        result = self.generate(answer, until="solutions")
        self.assertEqual(result["result"], "draft", result)
        event, = [e for e in self.ctx.history if e["action"] == "submission" and e["label"] == UNKNOWN]
        candidate = json.loads((self.out / event["evidence_path"]).read_text())
        self.assertEqual(candidate["script"], self.author.solve)
        self.assertEqual(candidate["label"], UNKNOWN)
        self.assertNotIn(candidate["solution_id"], {c.name for c in self.ctx.collection})
        self.assertEqual(len(candidate["judge_results"]), 3)
        for judge in candidate["judge_results"]:
            self.assertEqual(judge["results"][0]["status"], UNKNOWN)
            self.assertEqual([r["probe"]["output"] for r in judge["experiments"]], ["10\n", "11\n"])

    def test_crashing_measurement_preserves_judges_uncertainty(self):
        self.author.probes = {"delay": "exit 2"}
        result = self.generate(until="solutions")
        self.assertEqual(result["history"][0]["target"], "solutions")
        self.assertFalse(any(k == "refinement" for k, _ in self.author.calls))
        # This fixture returns UNKNOWN for failed probes on existing files.
        # No replayable PASS remains to supply a mutation parent.
        self.assertFalse(self.ctx.collection)
        probes = [i["experiments"][0] for k, i in self.author.calls
                  if k == "solution_judge" and i["experiments"]]
        self.assertTrue(probes)
        self.assertTrue(all(e["probe"]["exit_code"] == 2 for e in probes))

    def test_unknown_input_is_not_a_binary_final_label(self):
        from terminaltaskgenesis.agents.evaluation_refinement import EvaluationRefinement
        from terminaltaskgenesis.harness.core import Problem

        self.assertEqual(verdict({"a": FAIL, "b": UNKNOWN}), FAIL)
        self.assertEqual(verdict({"a": PASS, "b": UNKNOWN}), UNKNOWN)
        self.assertEqual(self.generate(until="solutions")["result"], "draft")
        self.ctx.stage = "refinement"
        self.ctx.collection[0].expected["delay"] = UNKNOWN
        with self.assertRaises(Problem) as issue:
            EvaluationRefinement().run(self.ctx)
        self.assertEqual(issue.exception.target, "solutions")
        self.assertFalse(any(k == "refinement" for k, _ in self.author.calls))

    def test_judges_retry_a_failed_tool_call_without_leaking_grades(self):
        def answer(role, prompt, inputs):
            data = self.author(role, prompt, inputs)
            if role == "solution_judge":
                records = inputs["experiments"]
                if not records:
                    return {"run": {"delay": {"script": "echo missing-tool; exit 3"}}}
                if len(records) == 1:
                    self.assertEqual(records[0]["probe"]["exit_code"], 3)
                    self.assertNotIn("verifier", inputs)
                    self.assertNotIn("submissions", inputs)
                    return {"run": {"delay": {"script": self.author.probes["delay"]}}}
            return data

        result = self.generate(answer)
        self.assertEqual(result["result"], "exported", result)
        candidate = next(c for c in self.ctx.collection if c.script == self.author.solve)
        for judge in candidate.judge_results:
            first, second = judge["experiments"]
            self.assertEqual(judge["results"][0]["evidence_ids"], [second["id"]])
            self.assertEqual(first["probe"]["output"], "missing-tool\n")
            self.assertEqual(second["probe"]["output"], "10\n")

    def test_clean_grades_use_the_initial_review_without_an_extra_model_call(self):
        self.author.initial = self.author.checks
        result = self.generate()
        self.assertEqual(result["result"], "exported", result)
        final = json.loads((self.ctx.folder / "evaluation.json").read_text())
        self.assertEqual(final["errors"], [])
        self.assertEqual(final["rounds"], 0)
        grading = [(role, p) for role, p in self.author.prompts if role in ("verifier", "refinement")]
        (inputs,) = [x for role, x in self.author.calls if role == "verifier"]
        self.assertEqual(grading, [("verifier", expected_prompt("verifier", WRITE, inputs))])

    def test_verifier_cannot_supply_its_own_public_terms(self):
        for field, value in (("operator", "ge"), ("reference", 9.75), ("tolerance", 1)):
            with self.subTest(field=field):
                self.out = self.out.parent / field
                self.author = Bound()

                def answer(role, prompt, inputs):
                    data = self.author(role, prompt, inputs)
                    if role == "verifier":
                        data["checks"]["delay"][field] = value
                    return data

                result = self.generate(answer)
                self.assertEqual(result["history"][0]["target"], "verifier")
                self.assertIn(field, result["history"][0]["reason"])
                self.assertEqual(self.ctx.criteria["delay"]["tolerance"], 0.25)
                self.assertFalse(any(k in {"solution", "solution_judge", "mutation"} for k, _ in self.author.calls))

    def test_contract_gaps_compare_public_ids_with_executable_checks(self):
        from terminaltaskgenesis.agents.evaluation_refinement import EvaluationRefinement
        from terminaltaskgenesis.harness.core import Problem, Suite

        self.assertEqual(self.generate(until="solutions")["result"], "draft")
        ctx = self.ctx
        ctx.stage = "refinement"
        ctx.refinement_rounds = 0
        check = ctx.initial.files["checks"]["delay"]
        ctx.initial = Suite(dict(ctx.initial.files, checks={"other": check}), ctx.initial.image, ctx.initial.folder)
        ctx.grader = ctx.initial
        with self.assertRaises(Problem) as failed:
            EvaluationRefinement().run(ctx)
        self.assertEqual(failed.exception.target, "verifier")
        baseline = json.loads((ctx.folder / "before.json").read_text())
        self.assertFalse(baseline["complete"])
        gaps = {(e["criterion_id"], e["evidence_ids"][0]) for e in baseline["errors"]
                if e["error_type"] == "contract_error" and e["solution_id"] is None}
        self.assertEqual(gaps, {("delay", "v0/checks/delay"), (None, "v0/checks/other")})
        for row in baseline["cases"]:
            self.assertEqual(row["actual_label"], FAIL if row.get("precheck") else None)
        self.assertEqual(set(ctx.criteria), {"delay"})

    def test_verifier_cannot_leak_private_code_or_mutate_public_terms(self):
        self.author.initial = {"delay": "# Private-only 9.75 s\n" + self.author.checks["delay"]}

        def answer(role, prompt, inputs):
            data = self.author(role, prompt, inputs)
            if role == "verifier":
                inputs["task_instruction"]["success_criteria"]["delay"]["reference"] = 9.75
            return data

        result = self.generate(answer)
        self.assertEqual(result["result"], "exported", result)
        for role, inputs in self.author.calls:
            if role in {"solution", "mutation", "solution_judge"}:
                self.assertNotIn("verifier", inputs)
                self.assertNotIn("plan", inputs)
                self.assertNotIn("Private-only", json.dumps(inputs))
                self.assertNotIn("9.75", json.dumps(inputs))
                self.assertNotIn("instruction", inputs)
                self.assertEqual(inputs["task_instruction"], self.ctx.plan["task_instruction"])
                rule = inputs["task_instruction"]["success_criteria"]["delay"]
                self.assertIn("Pass if `value <= 10.25`", public_condition(rule))
        final = json.loads((self.ctx.folder / "evaluation.json").read_text())
        self.assertEqual(final["errors"], [])
        self.assertEqual(final["rounds"], 0)
        self.assertEqual(self.author.revisions, 0)
        self.assertEqual(self.ctx.criteria["delay"]["reference"], 10)
        self.assertEqual(self.ctx.criteria["delay"]["tolerance"], 0.25)
        review = next(i for k, i in self.author.calls if k == "judge")
        self.assertEqual(review["task_instruction"], self.ctx.plan["task_instruction"])
        self.assertEqual(review["verifier"]["checks"]["delay"]["cases"]["sample"]["shell"], self.author.initial["delay"])
        self.assertNotIn("9.75", (self.out / "exported/instruction.md").read_text())

    def test_refinement_cannot_change_public_terms(self):
        def answer(role, prompt, inputs):
            data = self.author(role, prompt, inputs)
            if role == "refinement":
                data["task_instruction"] = inputs["task_instruction"]
                data["task_instruction"]["success_criteria"]["delay"]["tolerance"] = 1
            return data

        result = self.generate(answer)
        rejected = [e["feedback"] for e in self.ctx.history if e["action"] == "invalid_response"]
        self.assertEqual(result["result"], "exported")
        review, = [data for role, data in self.author.calls if role == "judge"]
        self.assertEqual(review["evaluation"]["version"], 0)
        self.assertEqual(review["evaluation"]["label_updates"], [])
        self.assertEqual(review["task_instruction"], self.ctx.plan["task_instruction"])
        attempts = [i for role, i in self.author.calls if role == "refinement"]
        self.assertEqual(len(rejected), len(attempts))
        self.assertTrue(any("correction" in i for i in attempts))
        self.assertTrue(all(i["phase"] == "review" for i in attempts))
        self.assertTrue(all("task_instruction" in e["field"] for e in rejected))
        self.assertEqual(self.ctx.grader.files, self.ctx.initial.files)
        self.assertEqual(self.ctx.criteria["delay"]["tolerance"], 0.25)
        self.assertEqual(self.ctx.plan, json.loads((self.ctx.folder / "plan.json").read_text()))
        self.assertEqual((self.out / "exported/instruction.md").read_text(), self.ctx.instruction)

    def test_missing_public_bound_is_not_inferred_from_prose(self):
        def answer(role, prompt, inputs):
            data = self.author(role, prompt, inputs)
            if role == "planning":
                rule = data["task_instruction"]["success_criteria"]["delay"]
                self.assertIn("10 s", rule["text"])
                del rule["reference"]
            return data

        result = self.generate(answer)
        self.assertEqual(result["history"][0]["target"], "planning")
        self.assertIn("reference", result["history"][0]["reason"])
        self.assertFalse(any(role in {"verifier", "solution"} for role, _ in self.author.calls))

    def test_solver_can_report_ambiguous_aggregation(self):
        def answer(role, prompt, inputs):
            if role == "solution":
                return {"needs_planning": "Is compliance required on every input or on average?"}
            return self.author(role, prompt, inputs)

        result = self.generate(answer)
        self.assertEqual(result["history"][0]["target"], "planning")
        self.assertIn("every input", result["history"][0]["reason"])
        self.assertFalse(self.ctx.candidates)

    def test_ambiguous_scope_returns_to_planning_before_trials(self):
        request = {"needs_planning": [dict(
            criterion="delay", issue="Which input sizes are covered by the time limit?",
            impact="The delay depends on the queue size.",
        )]}

        def answer(role, prompt, inputs):
            if role == "verifier" and self.ctx.attempt == 0:
                return request
            if role == "planning" and self.ctx.attempt:
                self.assertEqual(inputs["feedback"], request)
                original = json.loads((self.out / "attempt-00/plan.json").read_text())
                self.assertEqual(inputs["previous"], original)
                delay = original["task_instruction"]["success_criteria"]["delay"]
                return dict(
                    task_instruction=dict(
                        constraints="Use only the supplied queue.",
                        success_criteria={"delay": dict(delay, text=delay["text"] + " Measure the supplied queue.")},
                    ),
                    rebuild_environment=False,
                )
            return self.author(role, prompt, inputs)

        result = self.generate(answer, retries=1, until="verifier")
        self.assertEqual(result["history"][0]["target"], "planning")
        self.assertEqual(result["result"], "draft", result)
        self.assertFalse(any(role == "judge" for role, _ in self.author.calls))
        self.assertFalse(any(e.get("role") == "solution" and e["attempt"] == 0 for e in self.ctx.history))
        self.assertIn("only the supplied queue", self.ctx.instruction)
        self.assertIn("Measure the supplied queue.", self.ctx.criteria["delay"]["text"])
        self.assertEqual(self.ctx.criteria["delay"]["tolerance"], 0.25)
        self.assertEqual(sum(role == "environment" for role, _ in self.author.calls), 1)

    def test_reviewed_planning_retry_excludes_private_verifier_feedback(self):
        request = {"needs_planning": [dict(
            criterion="delay", issue="Which queue sizes count?", impact="Private verifier observation.",
        )]}

        feedback = dict(issue="The delay criterion omits the workload.",
                        correction="Measure only the supplied queue.")

        def answer(role, prompt, inputs):
            if role == "verifier" and self.ctx.attempt == 0:
                return request
            if role == "planning" and self.ctx.attempt:
                self.assertEqual(inputs["feedback"], feedback)
                self.assertEqual(inputs["clarification_ids"], ["delay"])
                self.assertNotIn("Private verifier observation", json.dumps(inputs))
                self.assertNotIn("Which queue sizes count?", json.dumps(inputs))
                self.assertEqual(inputs["previous"], json.loads((self.out / "attempt-00/plan.json").read_text()))
                delay = inputs["previous"]["task_instruction"]["success_criteria"]["delay"]
                return dict(task_instruction=dict(constraints=inputs["feedback"]["correction"],
                                                  success_criteria={"delay": delay}), rebuild_environment=False)
            result = self.author(role, prompt, inputs)
            if role == "judge" and self.ctx.attempt == 0:
                result["finding"]["feedback"] = feedback
            return result

        result = self.generate(answer, retries=1)
        self.assertEqual(result["result"], "exported", result)
        first, last = [i for role, i in self.author.calls if role == "judge"]
        self.assertFalse(first["acceptance"]["passed"])
        self.assertTrue(last["acceptance"]["passed"])
        self.assertEqual(result["history"][0]["target"], "planning")
        self.assertIn("Private verifier observation", result["history"][0]["reason"])
        self.assertEqual(last["task_instruction"]["constraints"], feedback["correction"])
        self.assertEqual(sum(role == "environment" for role, _ in self.author.calls), 1)
        self.assertEqual(self.ctx.criteria["delay"]["tolerance"], 0.25)
        self.assertFalse(any(e.get("role") == "solution" and e["attempt"] == 0 for e in self.ctx.history))

    def test_unjustified_tolerance_stops_before_attempts(self):
        def answer(role, prompt, inputs):
            data = self.author(role, prompt, inputs)
            if role == "planning":
                del data["task_instruction"]["success_criteria"]["delay"]["justification"]
            return data

        self.assertEqual(self.generate(answer)["history"][0]["target"], "planning")
        self.assertFalse(any(k == "solution" for k, _ in self.author.calls))

    def test_environment_retries_a_broken_smoke_once_before_failing(self):
        def answer(role, prompt, inputs):
            data = self.author(role, prompt, inputs)
            if role == "environment":
                data["smoke"] = "echo missing-runtime >&2; exit 1"
            return data

        result = self.generate(answer)
        self.assertEqual(result["history"][0]["target"], "environment")
        first, retry = [i for k, i in self.author.calls if k == "environment"]
        self.assertEqual(set(first), {"instruction", "scope", "previous", "feedback"})
        self.assertEqual(set(retry), set(first))
        self.assertEqual(retry["instruction"], first["instruction"])
        self.assertIsNone(first["previous"])
        self.assertIn("missing-runtime", retry["previous"]["smoke"])
        self.assertEqual(retry["feedback"]["kind"], "smoke")
        self.assertEqual(retry["feedback"]["field"], ["smoke"])
        self.assertIn("missing-runtime", retry["feedback"]["actual"])
        self.assertFalse(any(k in {"verifier", "solution"} for k, _ in self.author.calls))

    def test_missing_public_input_contract_returns_to_planning(self):
        question = "Which input format should the supplied reader accept?"

        def answer(role, prompt, inputs):
            if role == "environment":
                return {"needs_planning": question}
            return self.author(role, prompt, inputs)

        result = self.generate(answer)
        self.assertEqual(result["history"][0]["target"], "planning")
        self.assertIn(question, result["history"][0]["reason"])
        self.assertFalse(any(k in {"verifier", "solution"} for k, _ in self.author.calls))
