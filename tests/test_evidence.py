"""Offline measurements and repair. All executable commands here are fixed test fixtures."""

import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_pipeline import Author, FixtureRuntime, offline_requests

from terminaltaskgenesis.agents.evaluation_refinement import summarize
from terminaltaskgenesis.agents.planning import public_condition
from terminaltaskgenesis.agents.prompts import FALSE_ACCEPT, FALSE_REJECT
from terminaltaskgenesis.core import FAIL, PASS, UNKNOWN, verdict
from terminaltaskgenesis.model import Model
from terminaltaskgenesis.pipeline import Pipeline


class Bound(Author):
    """v0 compares correctly but misreads decimal and multi-digit artifacts."""

    def __init__(self):
        super().__init__()
        self.instruction = "Set the daily queue delay in delay.txt to one decimal number in seconds."
        self.rules = {"delay": "At most 10 s plus 0.25 s scheduler tolerance. Integer or decimal notation."}
        self.artifacts = {"delay.txt": "Queue delay"}
        self.edges = {"delay": "Values immediately around the inclusive upper limit"}
        self.solve = "wc -l < in/queue | awk '{print $1+7}' > delay.txt"
        self.other = "printf '%.2f\\n' 10 > delay.txt"
        self.wrong = "echo 14 > delay.txt"
        self.probes = {"delay": 'cat "$1"'}
        self.references = {}
        self.fixture = {}
        self.comparison = """awk -v v="$1" 'BEGIN {exit !(v <= 10.25)}'"""
        self.initial = {"delay": "test -f delay.txt && grep -Eq '^[0-9]+$' delay.txt && cut -c1 delay.txt"}
        self.checks = {
            "delay": """test -f delay.txt && awk '
            NR == 1 && $0 ~ /^-?[0-9]+([.][0-9]+)?$/ {value=$0}
            END {if(NR != 1 || !length(value)) exit 1; print value}
            ' delay.txt"""
        }

    def __call__(self, role, prompt, inputs):
        data = super().__call__(role, prompt, inputs)
        if role in ("verifier", "refinement"):
            data["comparisons"] = {"delay": self.comparison}
        if role == "planning":
            data["task_specification"]["requirements"]["delay"].update(
                operator="le", reference=10, tolerance=0.25, justification="Scheduler resolution is 250 ms"
            )
            data["refined_rubric"]["delay"].update(
                operator="le",
                reference=10,
                tolerance=0.25,
                justification="Scheduler resolution is 250 ms",
                observable="Configured seconds",
                violation="Longer than the maximum",
            )
        return data

    def cases(self, split, index):
        value = "15" if split == "dev" else "17"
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

    def generate(self, model=None, runtime=None, retries=0):
        pipeline = Pipeline(
            self.out, "Queue", model or self.author, sources=[self.doc], runtime=runtime or FixtureRuntime()
        )
        self.ctx = pipeline.ctx
        return pipeline.run(retries)

    def test_instruction_spells_out_the_effective_numeric_limits(self):
        rule = dict(text="Delay in seconds", artifact="delay.txt", reference=1.5)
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
        self.author.comparison = self.author.comparison.replace("<=", "<")
        result = self.generate()
        self.assertEqual(result["history"][0]["target"], "verifier")
        self.assertEqual(result["history"][0]["rules"], ["delay"])
        self.assertIn("Pass if `value <= 10.25`", self.ctx.instruction)
        last = [e for e in self.ctx.history if e["action"] == "boundary_check"][-1]
        self.assertEqual((last["value"], last["expected_exit"], last["exit_code"]), ("10.25", 0, 1))
        self.assertFalse(
            any(role in {"solution", "solution_judge", "cases"} for role, _ in self.author.calls)
        )

    def test_revision_cannot_change_the_public_cutoff(self):
        def answer(role, prompt, inputs):
            data = self.author(role, prompt, inputs)
            if role == "refinement":
                data["comparisons"]["delay"] = self.author.comparison.replace("10.25", "10.26")
            return data

        result = self.generate(answer)
        self.assertEqual(result["history"][0]["target"], "refinement")
        self.assertIn("10.26", result["history"][0]["reason"])
        self.assertIs(self.ctx.grader, self.ctx.initial)
        diff = json.loads((self.ctx.folder / "revision.json").read_text())["diff"]
        self.assertIn("comparisons/delay", diff)
        self.assertFalse((self.out / "accepted").exists())

    def test_mixed_repair_and_unseen_mutations_through_model_transport(self):
        # Exercise real request rendering and parsing, replacing the HTTP service only.
        roles = iter(
            [
                "research",
                "planning",
                "environment",
                "verifier",
                *["solution"] * 7,
                *["solution_judge"] * 30,
                "cases",
                *["solution_judge"] * 6,
                "refinement",
                *["solution_judge"] * 18,
                "cases",
                *["solution_judge"] * 6,
                "judge",
            ]
        )

        judges = ("reader-a", "reader-b", "reader-c")
        judge_messages = {name: [] for name in judges}

        def respond(req, timeout):
            role = next(roles)
            body = json.loads(req.data)
            expected = "reader" if role == "cases" else "writer"
            system, task = body["messages"]
            self.assertEqual([system["role"], task["role"]], ["system", "user"])
            for section in (
                "# Role",
                "# Inputs",
                "# Workflow",
                "# Hard Requirements",
                "# Completion Criteria",
            ):
                self.assertIn(section, system["content"])
            self.assertNotIn("delay.txt", system["content"])
            inputs = json.loads(task["content"])
            if role == "solution_judge":
                self.assertNotIn("judge_id", inputs)
                self.assertNotIn("replay_dir", inputs)
                judge_messages[body["model"]].append(body["messages"])
                # The mock reviewer records its identity locally, outside the model prompt.
                inputs["judge_id"] = judges.index(body["model"]) + 1
            else:
                self.assertEqual(body["model"], expected)
            data = self.author(role, system["content"], inputs)
            return io.BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(data)}}]}).encode())

        with patch("terminaltaskgenesis.model.request.urlopen", respond):
            result = self.generate(Model("writer", "reader", "http://localhost:4040/v1", judge_models=judges))
        self.assertEqual(result["result"], "accepted", result)
        self.assertIsNone(next(roles, None))
        # Different submissions may finish out of order. Compare every blind first request.
        starts = []
        for calls in judge_messages.values():
            first = [m for m in calls if not json.loads(m[1]["content"])["experiments"]]
            self.assertEqual(len(first), 10)
            self.assertEqual(len(calls), 2 * len(first))
            starts.append(first)
        self.assertCountEqual(starts[0], starts[1])
        self.assertCountEqual(starts[0], starts[2])
        self.assertEqual(len({m[0]["content"] for calls in judge_messages.values() for m in calls}), 1)
        folder = self.ctx.folder

        def rows(name):
            report = json.loads((folder / name).read_text())
            return {r["name"]: r for r in report["cases"]}

        for stage in ("verifier", "refinement", "validation"):
            checks = [e for e in self.ctx.history if e["stage"] == stage and e["action"] == "boundary_check"]
            self.assertEqual(
                [(e["value"], e["exit_code"]) for e in checks], [("10.24", 0), ("10.25", 0), ("10.26", 1)]
            )
        before, after = rows("before.json"), rows("after.json")
        names = ["trial-0-1", "trial-0-2", "trial-0-3"]
        self.assertEqual([before[n]["actual"]["delay"] for n in names], [True, False, True])
        self.assertEqual([after[n]["actual"]["delay"] for n in names], [True, True, False])
        self.assertEqual([after[n]["expected"]["delay"] for n in names], [PASS, PASS, FAIL])
        self.assertEqual(
            [c.vote["ballots"][0]["experiments"][0]["probe"]["output"] for c in self.ctx.candidates[:3]],
            ["10", "10.00", "14"],
        )
        revisions = [p for k, p in self.author.prompts if k == "refinement"]
        self.assertEqual(len(revisions), 1)
        self.assertIn(FALSE_ACCEPT, revisions[0])
        self.assertIn(FALSE_REJECT, revisions[0])
        change = json.loads((folder / "revision.json").read_text())
        self.assertIn("checks/delay", change["diff"])
        self.assertIn("delay", change["reasons"])
        self.assertEqual((folder / "initial/checks/delay.sh").read_text(), self.author.initial["delay"])
        self.assertEqual(
            (folder / "instruction.md").read_text(), (self.out / "accepted/instruction.md").read_text()
        )
        held = rows("validation.json")
        row = held["held-0-mutation-delay"]
        record = json.loads((self.out / row["evidence"]).read_text())["vote"]["ballots"][0]["experiments"][0]
        self.assertEqual(record["probe"]["output"], "17")
        self.assertEqual(record["probe"], record["repeat"])
        self.assertFalse(row["actual"]["delay"])
        repair_input = next(i for k, i in self.author.calls if k == "refinement")
        self.assertNotIn("echo 17", json.dumps(repair_input))
        self.assertNotIn("audit", [role for role, _ in self.author.calls])
        self.assertFalse(held["nop-replay"]["actual"]["delay"])
        self.assertEqual(held["nop-replay"]["expected"]["delay"], FAIL)
        self.assertEqual(held["nop"]["expected"]["delay"], FAIL)

    def test_equivalent_parameter_edit_is_valid_and_needs_replacement(self):
        original = self.author.cases

        def equivalent(split, index):
            data = original(split, index)
            data["delay"]["edit"] = "echo 9 > delay.txt"
            return data

        self.author.cases = equivalent
        result = self.generate()
        self.assertEqual(result["history"][0]["target"], "solutions")
        self.assertEqual(self.ctx.candidates[-1].role, "alternative")
        self.assertTrue(self.ctx.candidates[-1].valid)
        self.assertEqual(self.author.revisions, 0)

    def first_probe(self):
        vote = next(e for e in self.ctx.history if e["action"] == "vote")
        self.assertEqual(vote["status"], UNKNOWN)
        return vote["ballots"][0]["experiments"][0]

    def probe_context(self, rule, files, submission):
        from terminaltaskgenesis.core import Run, write_files

        ctx = Run(self.out, "Review", None, FixtureRuntime())
        ctx.folder.mkdir(parents=True)
        ctx.image = str(ctx.folder / "environment")
        write_files(Path(ctx.image) / "workspace", files)
        ctx.plan = {"task_specification": {"requirements": {"item": rule}, "artifacts": list(submission)}}
        write_files(ctx.folder / "artifacts", submission)
        return ctx

    def test_multifile_probe_and_counterexample_use_the_same_submitted_dependencies(self):
        from terminaltaskgenesis.agents.evidence import experiment, supported_status
        from terminaltaskgenesis.agents.voting import confirm_counterexample
        from terminaltaskgenesis.core import Submission, digest

        rule = {"artifact": "launch"}
        files = {"in": "42\n", "tool": "echo starter"}
        submitted = {"launch": "sh tool > result", "tool": "cat in 'my config'", "my config": "extra\n",
                     "result": "stale\n"}
        ctx = self.probe_context(rule, files, submitted)
        artifacts = ctx.folder / "artifacts"
        original = digest(artifacts)
        request = dict(
            script="""test -f "$1"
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
        self.assertEqual(record["probe"], record["repeat"])
        self.assertEqual(record["probe"]["output"], "42\nextra")
        self.assertEqual(record["reference"]["output"], "42")
        self.assertNotEqual(record["control"]["exit_code"], 0)
        self.assertEqual(supported_status(rule, record), FAIL)
        candidate = Submission("trial", ":", artifacts, {}, original, 0, "solution")
        source = dict(judge_id=1, evidence={"item": 1}, experiments=[record])
        ctx.model = lambda *_: {"rules": {"item": dict(status=FAIL, experiment=1, in_scope=True,
                                                       reason="Additional record")}}
        check = confirm_counterexample(ctx, candidate, ctx.image, {}, source, "item")
        self.assertEqual(check["status"], FAIL)
        self.assertEqual(check["rerun"], record)
        self.assertEqual(digest(artifacts), original)
        (artifacts / "tool").unlink()
        missing = experiment(ctx, ctx.image, artifacts, "judge", 2, "item", request)
        self.assertEqual(supported_status(rule, missing), UNKNOWN)
        rule["artifact"] = "tool"
        missing = experiment(ctx, ctx.image, artifacts, "judge", 3, "item", request)
        self.assertEqual(supported_status(rule, missing), FAIL)

    def test_submission_identity_includes_empty_directories_and_executable_mode(self):
        from terminaltaskgenesis.agents.voting import artifact_inventory
        from terminaltaskgenesis.core import Submission, digest

        def capture():
            return Submission("trial", ":", directory, {}, digest(directory), 0, "solution")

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
        from terminaltaskgenesis.core import Run

        for paths in (["bundle", "bundle/out"], ["bundle/out", "bundle"]):
            ctx = Run(self.out, "task", None, None)
            outputs = dict.fromkeys(paths + ["bundle-2"], "artifact")
            ctx.plan = {"task_specification": {"artifacts": outputs}}
            self.assertEqual(ctx.artifacts, ["bundle", "bundle-2"])
            self.assertIn("bundle/out", outputs)

    def test_vote_fields_are_typed_and_scoped_to_each_review(self):
        from terminaltaskgenesis.agents.voting import validate_vote

        valid = dict(status=PASS, reason="measured exact result", experiment=1)
        for vote in (dict(valid, counterexample=True), dict(valid, counterexample="false"),
                     dict(valid, experiment=True), dict(valid, in_scope=True), dict(valid, experiment=None)):
            with self.subTest(vote=vote), self.assertRaises(ValueError):
                validate_vote("item", vote)
        validate_vote("item", dict(status=UNKNOWN, reason="no valid measurement"))
        validate_vote("item", dict(valid, status=FAIL, in_scope=True), confirmation=True)

    def test_model_outputs_must_select_one_response_shape(self):
        from terminaltaskgenesis.core import Run

        for role, reply in [
            ("refinement", {"checks": {}, "need_evidence": "item"}),
            ("environment", {"unplanned": "X", "files": {}}),
            ("solution_judge", {"run": {}, "rules": {}}),
            ("solution", {"script": ":", "done": True, "needs_planning": "Which units?"}),
            ("research", {"task_idea": "X", "missing": "Y"}),
            ("search", {"query": "term", "sources": []}),
            ("research", {"task_idea": "X", "materials": []}),
            ("planning", {"refined_rubric": {}, "task_specification": {}}),
            ("verifier", {"checks": {}, "solution": "not a verifier field"}),
            ("refinement", {"checks": {}, "requirements": {}}),
            ("verifier", {"checks": {}, "needs_planning": ""}),
        ]:
            with self.subTest(role=role), self.assertRaisesRegex(ValueError, role):
                Run(self.out.parent, "test", lambda *_: reply, None).ask(role, "test")

    def test_shell_contract_excludes_nul_without_rewriting_escapes(self):
        from terminaltaskgenesis.core import shell_script

        for bad in ("  ", None, 12, "echo \x00"):
            self.assertFalse(shell_script(bad))
        self.assertTrue(shell_script(r"printf '\0'"))

    def test_review_declares_exact_commands_from_public_measurement_modes(self):
        from terminaltaskgenesis.agents.voting import review_instruction
        from terminaltaskgenesis.agents.prompts import PLAN, SOLUTION_JUDGE
        from terminaltaskgenesis.core import Run

        ctx = Run(self.out, "review", None, None)
        ctx.instruction = "Write two exact lines with a final newline."
        ctx.plan = {
            "task_specification": {"requirements": {
                "bytes": {"artifact": "report", "operator": "eq"},
                "text": {"artifact": "note", "operator": "eq", "reference": "ok\n"},
                "duration": {"artifact": "app", "operator": "le", "reference": 3},
            }},
            "refined_rubric": {"bytes": {"reference": "PRIVATE"}},
        }
        sent = review_instruction(ctx)
        self.assertTrue(sent.startswith(ctx.instruction + "\n"))
        self.assertNotIn("PRIVATE", sent)
        fields = json.loads(sent.splitlines()[-1])
        self.assertEqual(fields, {"bytes": ["script", "reference"], "text": ["script"], "duration": ["script"]})
        self.assertEqual(ctx.instruction, "Write two exact lines with a final newline.")
        self.assertIn("required run fields", SOLUTION_JUDGE)
        self.assertNotIn("Omit reference for a published constant", SOLUTION_JUDGE)
        self.assertIn("exact final newlines", PLAN)

    def test_probes_require_a_command_pair_only_for_derived_targets(self):
        from terminaltaskgenesis.agents.evidence import experiment

        ctx = self.probe_context({"artifact": "data"}, {}, {"data": "a"})
        with patch("terminaltaskgenesis.runtime.execute") as execute:
            with self.assertRaisesRegex(ValueError, "reference"):
                experiment(ctx, ctx.image, ctx.folder / "artifacts", "probe", 1, "item", {"script": 'cat "$1"'})
            execute.assert_not_called()

    def test_probe_rejects_bad_commands_before_execution(self):
        from terminaltaskgenesis.agents.evidence import experiment

        ctx = self.probe_context({"artifact": "data"}, {}, {"data": "a"})
        with patch("terminaltaskgenesis.runtime.execute") as execute:
            for request in ({"script": "cat", "reference": "echo \0"},
                            {"script": "echo \0", "reference": "cat"},
                            {"script": "cat", "reference": "cat", "expected": "a"}):
                with self.subTest(request=request), self.assertRaises(ValueError):
                    experiment(ctx, ctx.image, ctx.folder / "artifacts", "probe", 1, "item", request)
            execute.assert_not_called()

    def test_probe_error_before_stdout_marker_remains_a_failed_measurement(self):
        from terminaltaskgenesis.agents.evidence import experiment, supported_status
        from terminaltaskgenesis.runtime import Result

        rule = {"artifact": "data", "reference": "test"}
        ctx = self.probe_context(rule, {}, {"data": "a"})
        with patch("terminaltaskgenesis.runtime.execute", return_value=Result(2, "syntax error\nTTG_VALUE\n")):
            record = experiment(ctx, ctx.image, ctx.folder / "artifacts", "probe", 1, "item",
                                {"script": 'cat "$1"'})
        self.assertEqual(supported_status(rule, record), UNKNOWN)
        self.assertIn("failed command", record["error"])
        self.assertIn("syntax error", record["probe"]["output"])

    def test_diagnostic_before_measurement_is_not_a_workspace_failure(self):
        from terminaltaskgenesis.agents.evidence import experiment, supported_status
        from terminaltaskgenesis.runtime import Result

        rule = {"artifact": "data", "reference": "test"}
        ctx = self.probe_context(rule, {}, {"data": "a"})
        for output in ("diagnostic\nTTG_VALUE\ntest", "truncated data"):
            with patch("terminaltaskgenesis.runtime.execute", return_value=Result(0, output)):
                record = experiment(ctx, ctx.image, ctx.folder / "artifacts", "probe", 1, "item",
                                    {"script": 'cat "$1"'})
            self.assertEqual(supported_status(rule, record), UNKNOWN)
            self.assertEqual(record["probe"]["output"], output)
            self.assertEqual("Workspace preparation" in record["error"], "TTG_VALUE" not in output)

    def test_public_measurement_and_prompt_contracts(self):
        from terminaltaskgenesis.agents import prompts

        self.assertIn('"reproduction_steps":', prompts.PLAN)
        self.assertIn("regressions", prompts.WRITE)
        self.assertIn("corrected experiment ID", prompts.SOLUTION_JUDGE)
        self.assertIn("required count is zero", prompts.SOLUTION_JUDGE)
        self.assertIn("remaining=1", prompts.SOLVE)
        self.assertIn("Omit unchanged IDs", prompts.repair(True, True))

    def test_setup_failure_cannot_support_a_violation(self):
        from terminaltaskgenesis.agents.evidence import experiment, supported_status

        rule = {"artifact": "answer", "reference": "expected"}
        ctx = self.probe_context(rule, {}, {"answer": "different"})
        with patch("terminaltaskgenesis.runtime.stage_submission", return_value="exit 2\n"):
            record = experiment(ctx, ctx.image, ctx.folder / "artifacts", "probe", 1, "item",
                                {"script": 'cat "$1"'})
        self.assertEqual(supported_status(rule, record), UNKNOWN)
        self.assertIn("preparation", record["error"])

    def test_duplicate_key_does_not_fail_a_separate_locale_requirement(self):
        from terminaltaskgenesis.agents.evidence import experiment, supported_status

        ctx = self.probe_context({}, {"input": "NULL Hello\nfr-FR Bonjour\n"},
                                 {"rows": "NULL Hello\nNULL Hello\nfr-FR Bonjour\n"})
        rules = ctx.requirements
        rules.clear()
        labels = {}
        for key, locale in (("R1", "NULL"), ("R2", "fr-FR")):
            rules[key] = {"artifact": "rows"}
            select = f"grep '^{locale} '"
            request = dict(script=select + ' "$1"', reference=select + " input")
            record = experiment(ctx, ctx.image, ctx.folder / "artifacts", "judge", 1, key, request)
            labels[key] = supported_status(rules[key], record)
        self.assertEqual(labels, {"R1": FAIL, "R2": PASS})
        self.assertEqual(verdict(labels), FAIL)

    def test_literal_newlines_and_guarded_constants(self):
        from terminaltaskgenesis.agents.evidence import experiment, supported_status

        rule = {"artifact": "answer"}
        ctx = self.probe_context(rule, {}, {"answer": ""})
        for target, value, script, expected in [
            ("hello\n", "hello\n", 'cat "$1"', PASS),
            ("hello", "hello\n\n", 'cat "$1"', FAIL),
            ("PASS", "FAIL", 'test -s "$1" && printf PASS', UNKNOWN),
        ]:
            with self.subTest(target=target, value=value):
                rule["reference"] = target
                artifacts = ctx.folder / "artifacts"
                (artifacts / "answer").write_text(value)
                reading = experiment(ctx, ctx.image, artifacts, "measure", 1, "item", {"script": script})
                self.assertEqual(supported_status(rule, reading), expected)

    def test_delivery_checks_precede_reruns_and_distinguish_invalid_submissions(self):
        from terminaltaskgenesis.agents.prompts import PLAN, SOLUTION_JUDGE, WRITE, repair

        self.assertIn("at handoff", PLAN)
        for prompt in (WRITE, repair(True, True), SOLUTION_JUDGE):
            self.assertIn("before running any submitted command", prompt)
            self.assertIn("only after regeneration", prompt)
        for prompt in (WRITE, repair(True, True)):
            self.assertIn("missing internal metadata", prompt)
            self.assertIn("including tool exit codes greater than 1", prompt)

    def test_instruction_limits_every_grading_prompt_even_without_sample_errors(self):
        from terminaltaskgenesis.agents.prompts import PLAN, WRITE, repair

        variants = [repair(fp, fn) for fp in (False, True) for fn in (False, True)]
        for prompt in (PLAN, WRITE, *variants):
            self.assertIn("explicitly required by or logically implied by the task instruction", prompt)
            self.assertIn("semantically equivalent solutions", prompt)
            self.assertIn("exact formats and performance limits", prompt)
            self.assertIn("evidence, never extra solver obligations", prompt)
            self.assertIn("vary one detail while keeping the required property true", prompt)
        self.assertIn("Before writing checks", WRITE)
        self.assertIn("the instruction overrides the rubric", WRITE)
        for prompt in variants:
            self.assertIn("even if all labels and grades agree", prompt)
            self.assertIn("could reject a compliant alternative", prompt)
        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text()
        for prompt in (WRITE, repair(True, True)):
            self.assertIn(prompt, readme)

    def test_independent_checks_override_overlapping_private_methods(self):
        from terminaltaskgenesis.agents.prompts import WRITE, repair

        for prompt in (WRITE, repair(True, True)):
            self.assertIn("omit assertions belonging only to another ID", prompt)

    def test_checker_paths_and_final_shell_condition(self):
        import subprocess
        from terminaltaskgenesis.agents.prompts import WRITE, repair

        for prompt in (WRITE, repair(True, True)):
            self.assertIn("actual destination", prompt)
            self.assertIn('test "$bad" -eq 0', prompt)
        for bad in (0, 1):
            result = subprocess.run(["sh", "-c", f'bad={bad}\ntest "$bad" -eq 0'])
            self.assertEqual(result.returncode, bad)

    def test_shell_checker_exit_codes_survive_expected_nonzero_results(self):
        import subprocess
        from terminaltaskgenesis.agents.prompts import WRITE, repair

        for prompt in (WRITE, repair(True, True)):
            self.assertIn("command || rc=$?", prompt)
        for code in (0, 1, 2):
            script = f'rc=0\n(exit {code}) || rc=$?\nexit "$rc"'
            self.assertEqual(subprocess.run(["sh", "-ec", script]).returncode, code)

    def test_refinement_requires_reason_even_for_script_only_edits(self):
        from terminaltaskgenesis.agents.evaluation_refinement import record_revision
        from terminaltaskgenesis.agents.prompts import repair
        from terminaltaskgenesis.core import Problem, Run, Suite

        ctx = Run(self.out, "review", None, None)
        ctx.plan = self.author("planning", "", {})
        ctx.initial = Suite({"checks": {"delay": "exit 0"}}, "test", self.out)
        with self.assertRaisesRegex(Problem, "delay"):
            record_revision(ctx, {"checks": {"delay": "exit 0\n"}}, {"rule_errors": {}})
        self.assertIn("byte-for-byte", repair(False, True))

    def test_judge_must_check_reference_against_the_public_condition(self):
        from terminaltaskgenesis.agents.prompts import SOLUTION_JUDGE

        self.assertIn("derive the required value before simulating", SOLUTION_JUDGE)
        self.assertIn("both outputs can share the same violation", SOLUTION_JUDGE)

    def test_reviewers_distinguish_workspace_from_delivery(self):
        from terminaltaskgenesis.agents.prompts import REVIEW, SOLUTION_JUDGE

        for prompt in (SOLUTION_JUDGE, REVIEW):
            self.assertIn("$SUBMISSION contains only declared deliverables", prompt)
            self.assertIn("Starting materials are available in /app", prompt)
            self.assertIn("the exact paths in files", prompt)
        self.assertIn("A reference cannot read new deliverables", SOLUTION_JUDGE)

    def test_public_contract_and_verifier_workspace_agree_across_roles(self):
        from terminaltaskgenesis.agents.prompts import PLAN, SOLUTION_JUDGE, WRITE, repair

        for prompt in (WRITE, repair(True, False), repair(False, True), repair(True, True)):
            self.assertIn("fresh /app with public inputs", prompt)
            self.assertNotIn("Starting inputs are absent", prompt)
        self.assertIn("only in the instruction prose", PLAN)
        self.assertIn("experiments is empty", SOLUTION_JUDGE)
        self.assertNotIn("Treat these labels as fixed", repair(True, True))

    def test_explicit_literal_text_still_requires_an_observation(self):
        from terminaltaskgenesis.agents.evidence import experiment, supported_status

        rule = {"artifact": "answer"}
        ctx = self.probe_context(rule, {}, {"answer": ""})
        artifacts = ctx.folder / "artifacts"

        def measure(value, script='cat "$1"'):
            (artifacts / "answer").write_text(value)
            result = experiment(ctx, ctx.image, artifacts, "probe", 1, "item", {"script": script})
            return supported_status(rule, result)

        for target in ("PASS", "FAIL", "TRUE", "FALSE", "UNKNOWN"):
            rule["reference"] = target
            self.assertEqual(measure(target), PASS)
            self.assertEqual(measure("TRUE" if target != "TRUE" else "FALSE"), FAIL)
            self.assertEqual(measure(target.lower()), FAIL)
            self.assertEqual(measure("unrelated", "echo " + target), UNKNOWN)
        self.assertEqual(measure("   "), UNKNOWN)
        self.assertEqual(measure("UNKNOWN", 'cat "$1"; exit 1'), UNKNOWN)
        rule["reference"] = "ordinary"
        self.assertEqual(measure("PASS"), UNKNOWN)

    def test_boolean_agreement_without_measurement_cannot_authorize_acceptance(self):
        self.author.probes = self.author.initial = {"delay": "echo PASS"}
        result = self.generate()
        self.assertEqual(result["result"], "archived")
        self.assertEqual(result["history"][0]["target"], "solutions")
        self.assertIn("missing observation", self.first_probe()["error"])
        self.assertFalse((self.out / "accepted").exists())

    def test_constant_self_report_rejected_by_empty_control(self):
        self.author.probes = {"delay": "echo 10"}
        self.assertEqual(self.generate()["result"], "archived")
        record = self.first_probe()
        self.assertEqual(record["probe"], record["control"])
        self.assertIn("without any submission", record["error"])

    def test_judges_distinguish_equivalent_conflicting_and_unavailable_replays(self):
        script_under_test = self.author.solve

        class Replays(FixtureRuntime):
            def execute(self, image, script, **kwargs):
                capture = kwargs.get("capture")
                if capture and script == script_under_test:
                    judge = capture.parent.name
                    if judge == "judge-1":
                        script = "echo 10.00 > delay.txt"
                    elif judge == "judge-2":
                        script = "echo 14 > delay.txt"
                    elif judge == "judge-3":
                        raise RuntimeError("replay unavailable")
                return super().execute(image, script, **kwargs)

        self.generate(runtime=Replays())
        candidate = self.ctx.candidates[0]
        self.assertEqual((candidate.artifacts / "delay.txt").read_text(), "10\n")
        equivalent, conflicting, unavailable = candidate.vote["ballots"]
        self.assertEqual(equivalent["status"], PASS)
        evidence = equivalent["experiments"][0]
        self.assertEqual(evidence["probe"]["output"], "10.00")
        self.assertEqual(evidence["original"]["probe"]["output"], "10")
        self.assertEqual(conflicting["status"], UNKNOWN)
        self.assertIn("Conflicting evidence", conflicting["experiments"][0]["error"])
        self.assertEqual(unavailable["status"], UNKNOWN)
        self.assertEqual(unavailable["error"], "replay unavailable")
        self.assertEqual(candidate.status, UNKNOWN)

    def test_repeated_measurements_respect_the_public_bound(self):
        from terminaltaskgenesis.agents.evidence import consistent_readings

        rule = dict(operator="le", reference=10, tolerance=0.25)
        self.assertTrue(consistent_readings(rule, "10.25", "10.24"))
        self.assertTrue(consistent_readings(rule, "10.26", "11"))
        for other in ("10.26", "NaN", "bad", None):
            self.assertFalse(consistent_readings(rule, "10.25", other))
        self.assertFalse(consistent_readings(dict(operator="eq", reference=10), "1", "2"))
        self.assertFalse(consistent_readings(dict(operator="eq"), "A", "B"))

    def test_rebuilt_output_still_requires_independent_confirmation(self):
        class Rebuilt(FixtureRuntime):
            def __init__(self, value):
                self.value = value

            def execute(self, image, script, **kwargs):
                capture = kwargs.get("capture")
                if capture and capture.parent.name == "reference":
                    script = f"echo {self.value} > delay.txt"
                return super().execute(image, script, **kwargs)

        self.assertEqual(self.generate(runtime=Rebuilt("10.00"))["result"], "accepted")
        self.assertTrue(any(e["action"] == "replay_difference" for e in self.ctx.history))
        self.out = self.out.parent / "changed"
        self.assertEqual(self.generate(runtime=Rebuilt("14"))["result"], "archived")
        self.assertFalse((self.out / "accepted").exists())

    def test_conflicting_measurements_are_unknown(self):
        class Conflict(FixtureRuntime):
            def __init__(self):
                self.seen = set()

            def execute(self, image, script, **kwargs):
                if kwargs.get("experiment") is not None:
                    if script in self.seen:
                        script = script.replace('cat "$1"', "echo 11")
                    self.seen.add(script)
                return super().execute(image, script, **kwargs)

        result = self.generate(runtime=Conflict())
        self.assertEqual(result["history"][0]["target"], "solutions")
        record = self.first_probe()
        self.assertEqual(record["error"], "conflicting observations")
        self.assertNotEqual(record["probe"], record["repeat"])

    def test_crashing_measurement_is_not_a_failed_assertion(self):
        self.author.probes = {"delay": "exit 2"}
        self.assertEqual(self.generate()["history"][0]["target"], "solutions")
        self.assertEqual(self.first_probe()["probe"]["exit_code"], 2)
        self.assertFalse(any(k == "refinement" for k, _ in self.author.calls))

    def test_unknown_rule_is_excluded_from_mismatch_counts(self):
        self.assertEqual(verdict({"a": FAIL, "b": UNKNOWN}), FAIL)
        self.assertEqual(verdict({"a": PASS, "b": UNKNOWN}), UNKNOWN)
        report = summarize(
            [dict(name="pending", expected={"a": PASS, "b": UNKNOWN}, actual={"a": False, "b": True})]
        )
        self.assertEqual((report["valid"], report["invalid"], report["unknown"]), (0, 0, 1))
        self.assertEqual(
            report["rule_errors"], {"a": {"false_positives": [], "false_negatives": ["pending"]}}
        )
        self.assertEqual(report["pending"], {"pending": ["b"]})
        self.assertEqual(report["false_negatives"], [])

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
                    return {"run": {"delay": {"script": 'cat "$1"'}}}
            return data

        result = self.generate(answer)
        self.assertEqual(result["result"], "accepted", result)
        for ballot in self.ctx.candidates[0].vote["ballots"]:
            self.assertEqual(ballot["evidence"], {"delay": 2})
            self.assertEqual(ballot["experiments"][0]["probe"]["output"], "missing-tool")
            self.assertEqual(ballot["experiments"][1]["probe"]["output"], "10")

    def test_clean_grades_use_the_initial_review_without_an_extra_model_call(self):
        from terminaltaskgenesis.agents.prompts import WRITE

        self.author.initial = self.author.checks
        result = self.generate()
        self.assertEqual(result["result"], "accepted", result)
        before = json.loads((self.ctx.folder / "before.json").read_text())
        self.assertFalse(before["discrepancies"] or before["contract_gaps"])
        grading = [(role, p) for role, p in self.author.prompts if role in ("verifier", "refinement")]
        self.assertEqual(grading, [("verifier", WRITE)])

    def test_private_threshold_cannot_influence_votes_even_when_all_grades_agree(self):
        from terminaltaskgenesis.agents.prompts import repair

        self.author.initial = self.author.checks

        def answer(role, prompt, inputs):
            data = self.author(role, prompt, inputs)
            if role == "planning":
                data["refined_rubric"]["delay"].update(
                    reference=9.75, criterion="Private-only limit", violation="Private-only violation"
                )
            return data

        result = self.generate(answer)
        self.assertEqual(result["result"], "accepted", result)
        folder = self.ctx.folder
        for role, inputs in self.author.calls:
            if role in {"solution", "cases", "solution_judge"}:
                self.assertNotIn("Private-only", json.dumps(inputs))
                self.assertNotIn("9.75", json.dumps(inputs))
                self.assertIn("Pass if `value <= 10.25`", inputs["instruction"])
        before = json.loads((folder / "before.json").read_text())
        self.assertFalse(before["discrepancies"])
        self.assertEqual(before["contract_gaps"]["changed_terms"]["delay"], ["criterion", "reference"])
        self.assertEqual([p for role, p in self.author.prompts if role == "refinement"], [repair(False, False)])
        self.assertEqual(self.ctx.draft["delay"]["reference"], 9.75)
        self.assertEqual(self.ctx.requirements["delay"]["reference"], 10)
        change = json.loads((folder / "revision.json").read_text())
        self.assertFalse(change["diff"])
        self.assertEqual(change["rubric_diff"]["delay"]["before"]["reference"], 9.75)
        final = json.loads((folder / "rubric.json").read_text())
        self.assertEqual(final["delay"]["reference"], 10)
        self.assertEqual(final["delay"]["tolerance"], 0.25)
        self.assertIn(final["delay"]["check"], (self.out / "accepted/README.md").read_text())
        self.assertEqual(next(i for k, i in self.author.calls if k == "judge")["rubric"], final)

    def test_refinement_cannot_change_public_terms(self):
        def answer(role, prompt, inputs):
            data = self.author(role, prompt, inputs)
            if role == "refinement":
                data["rubric_updates"]["delay"]["tolerance"] = 1
            return data

        result = self.generate(answer)
        self.assertEqual(result["history"][0]["target"], "refinement")
        self.assertIn("Only private", result["history"][0]["reason"])
        self.assertEqual(self.ctx.requirements["delay"]["tolerance"], 0.25)
        self.assertFalse((self.out / "accepted").exists())

    def test_missing_public_bound_is_not_inferred_from_private_draft(self):
        def answer(role, prompt, inputs):
            data = self.author(role, prompt, inputs)
            if role == "planning":
                del data["task_specification"]["requirements"]["delay"]["reference"]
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
        question = "Which input sizes are covered by the time limit?"

        def answer(role, prompt, inputs):
            if role == "verifier" and self.ctx.attempt == 0:
                return {"needs_planning": question}
            data = self.author(role, prompt, inputs)
            if role == "planning" and self.ctx.attempt:
                self.assertEqual(inputs["feedback"], question)
                data["task_specification"]["instruction"] += " Use only the supplied queue."
            return data

        result = self.generate(answer, retries=1)
        self.assertEqual(result["history"][0]["target"], "planning")
        self.assertEqual(result["result"], "accepted", result)
        self.assertFalse(any(e.get("role") == "solution" and e["attempt"] == 0 for e in self.ctx.history))
        self.assertIn("only the supplied queue", self.ctx.instruction)

    def test_unjustified_tolerance_stops_before_attempts(self):
        def answer(role, prompt, inputs):
            data = self.author(role, prompt, inputs)
            if role == "planning":
                del data["task_specification"]["requirements"]["delay"]["justification"]
            return data

        self.assertEqual(self.generate(answer)["history"][0]["target"], "planning")
        self.assertFalse(any(k == "solution" for k, _ in self.author.calls))

    def test_planned_dependency_returns_to_environment(self):
        def answer(role, prompt, inputs):
            if role == "environment":
                return {"unplanned": inputs["environment_plan"]["dependencies"][0]}
            return self.author(role, prompt, inputs)

        self.assertEqual(self.generate(answer)["history"][0]["target"], "environment")

    def test_unplanned_dependency_returns_to_planning(self):
        def answer(role, prompt, inputs):
            if role == "environment":
                return {"unplanned": "The specified reader requires an omitted runtime."}
            return self.author(role, prompt, inputs)

        self.assertEqual(self.generate(answer)["history"][0]["target"], "planning")
