"""Offline measurements and repair. All executable commands here are fixed test fixtures."""

import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_pipeline import Author, FixtureRuntime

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
        first, second, third = judge_messages.values()
        self.assertTrue(first)
        self.assertEqual(first[::2], second[::2])
        self.assertEqual(first[::2], third[::2])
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

    def test_private_threshold_cannot_influence_votes_even_when_all_grades_agree(self):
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
