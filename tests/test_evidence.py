"""Offline measurements and repair. All executable commands here are fixed test fixtures."""

import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_pipeline import Author, FixtureRuntime

from terminaltaskgenesis.agents.evaluation_refinement import summarize
from terminaltaskgenesis.agents.prompts import FALSE_ACCEPT, FALSE_REJECT
from terminaltaskgenesis.core import FAIL, PASS, UNKNOWN, verdict
from terminaltaskgenesis.model import Model
from terminaltaskgenesis.pipeline import Pipeline


class Bound(Author):
    """v0 only recognizes integer syntax and forgets to enforce a maximum."""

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
        self.initial = {"delay": "test -f delay.txt && grep -Eq '^[0-9]+$' delay.txt"}
        self.checks = {
            "delay": """test -f delay.txt && awk '
            NR == 1 && $0 ~ /^-?[0-9]+([.][0-9]+)?$/ && $0+0 <= 10.25 {ok=1}
            END {exit !(ok && NR==1)}
            ' delay.txt"""
        }

    def __call__(self, role, prompt, inputs):
        data = super().__call__(role, prompt, inputs)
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
        values = ("15", "10.25", "10.30") if split == "dev" else ("17", "10.24", "10.26")
        return {
            "delay": {
                role: dict(edit=f"echo {value} > delay.txt", description=f"Set {value} seconds")
                for role, value in zip(("mutation", "boundary_pass", "boundary_fail"), values)
            }
        }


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

    def test_mixed_repair_and_unseen_bounds_through_model_transport(self):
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
                *["solution_judge"] * 18,
                "refinement",
                *["solution_judge"] * 18,
                "cases",
                *["solution_judge"] * 18,
                "judge",
            ]
        )

        judges = ("reader-a", "reader-b", "reader-c")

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
                expected = judges[inputs["judge_id"] - 1]
            self.assertEqual(body["model"], expected)
            data = self.author(role, system["content"], inputs)
            return io.BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(data)}}]}).encode())

        with patch("terminaltaskgenesis.model.request.urlopen", respond):
            result = self.generate(Model("writer", "reader", "http://localhost:4040/v1", judge_models=judges))
        self.assertEqual(result["result"], "accepted", result)
        self.assertIsNone(next(roles, None))
        folder = self.ctx.folder

        def rows(name):
            report = json.loads((folder / name).read_text())
            return {r["name"]: r for r in report["cases"]}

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
        for role, value, decision in [("boundary_pass", "10.24", True), ("boundary_fail", "10.26", False)]:
            row = held[f"held-0-{role}-delay"]
            record = json.loads((self.out / row["evidence"]).read_text())["vote"]["ballots"][0][
                "experiments"
            ][0]
            self.assertEqual(record["probe"]["output"], value)
            self.assertEqual(record["probe"], record["repeat"])
            self.assertIn("cat", record["script"])
            self.assertEqual(row["actual"]["delay"], decision)
        repair_input = next(i for k, i in self.author.calls if k == "refinement")
        self.assertNotIn("10.24", json.dumps(repair_input))
        self.assertNotIn("10.26", json.dumps(repair_input))
        self.assertNotIn("audit", [role for role, _ in self.author.calls])
        self.assertFalse(held["nop-replay"]["actual"]["delay"])
        self.assertEqual(held["nop-replay"]["expected"]["delay"], FAIL)
        self.assertEqual(held["nop"]["expected"]["delay"], FAIL)

    def test_equivalent_parameter_edit_is_valid_and_needs_replacement(self):
        original = self.author.cases

        def equivalent(split, index):
            data = original(split, index)
            data["delay"]["mutation"]["edit"] = "echo 9 > delay.txt"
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
                    reference=9.75, criterion="Private-only limit", boundary="Private-only cases"
                )
            return data

        result = self.generate(answer)
        self.assertEqual(result["result"], "accepted", result)
        folder = self.ctx.folder
        for role, inputs in self.author.calls:
            if role in {"solution", "cases", "solution_judge"}:
                self.assertNotIn("Private-only", json.dumps(inputs))
                self.assertNotIn("9.75", json.dumps(inputs))
                self.assertIn("<= 10, absolute tolerance 0.25", inputs["instruction"])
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
