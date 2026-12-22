"""Exercise both voting rounds with actual executions and scripted independent reviewers."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from test_evidence import Bound
from test_pipeline import FixtureRuntime

from terminaltaskgenesis.agents.voting import tally
from terminaltaskgenesis.core import FAIL, PASS, UNKNOWN, verdict
from terminaltaskgenesis.model import Model
from terminaltaskgenesis.pipeline import Pipeline


class VotingTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "source"
        self.source.write_text("Review the daily queue")
        self.author = Bound()

    def generate(self, reviewer, until=None):
        def model(role, prompt, inputs):
            answer = self.author(role, prompt, inputs)
            if role == "solution_judge":
                return reviewer(inputs, answer)
            return answer

        pipeline = Pipeline(
            self.root / "run", "Queue", model, sources=[self.source], runtime=FixtureRuntime(), solutions=2
        )
        self.ctx = pipeline.ctx
        return pipeline.run(0, until)

    def test_two_votes_select_parent_and_confirm_mutations_and_fresh_cases(self):
        barrier = Barrier(3, timeout=5)

        def split(inputs, answer):
            barrier.wait()
            if inputs["judge_id"] == 3:
                vote = answer["rules"]["delay"]
                vote["status"] = FAIL if vote["status"] == PASS else PASS
                vote["reason"] = "Dissenting interpretation"
            return answer

        result = self.generate(split)
        self.assertEqual(result["result"], "accepted", result)
        events = [json.loads(line) for line in (self.ctx.root / "trajectory.jsonl").read_text().splitlines()]
        self.assertEqual(events, self.ctx.history)
        votes = [e for e in events if e["action"] == "vote"]
        self.assertEqual(len(votes), 2 + 3 + 3)
        self.assertEqual([e["status"] for e in votes], [PASS, PASS, FAIL, PASS, FAIL, FAIL, PASS, FAIL])
        for vote in votes:
            self.assertEqual([b["judge_id"] for b in vote["ballots"]], [1, 2, 3])
            self.assertEqual(sum(b["status"] == vote["status"] for b in vote["ballots"]), 2)
        actions = [e for e in events if e["stage"] == "solutions" and e["action"] == "result"]
        requests_before_execution = [
            e
            for e in events
            if e.get("role") == "solution" and e["action"] == "request" and e["seq"] < actions[0]["seq"]
        ]
        self.assertEqual(len(requests_before_execution), 2)
        self.assertLess(max(e["seq"] for e in actions if e["label"].startswith("trial-")), votes[0]["seq"])
        create = next(e["seq"] for e in events if e.get("role") == "cases" and e["action"] == "request")
        self.assertLess(votes[1]["seq"], create)
        self.assertLess(max(e["seq"] for e in actions if e["label"].startswith("dev-")), votes[2]["seq"])
        requests = [i for k, i in self.author.calls if k == "solution_judge"]
        self.assertEqual(len(requests), 24)
        self.assertEqual(requests[0]["artifacts"]["delay.txt"]["preview"], "10\n")
        self.assertEqual(len({p for k, p in self.author.prompts if k == "solution_judge"}), 3)
        for request in requests:
            self.assertEqual(
                set(request),
                {
                    "instruction",
                    "criteria",
                    "files",
                    "dependencies",
                    "base_image",
                    "judge_id",
                    "observations",
                    "script",
                    "artifacts",
                    "exit_code",
                    "output",
                },
            )
            self.assertNotIn("status", request["observations"]["delay"])
            self.assertNotIn("reason", request["observations"]["delay"])
            self.assertNotIn("Private method", json.dumps(request))
        repair = next(i for k, i in self.author.calls if k == "refinement")
        self.assertEqual(set(repair["correct"]), {"trial-0-1", "trial-0-2", "dev-0-boundary_pass-delay"})
        self.assertEqual(set(repair["incorrect"]), {"dev-0-mutation-delay", "dev-0-boundary_fail-delay"})
        self.assertNotIn("held-", json.dumps(repair))
        self.assertEqual(self.ctx.holdout[0].parent, "trial-0-2")

    def test_no_majority_prevents_mutation(self):
        def divided(inputs, answer):
            answer["rules"]["delay"]["status"] = (PASS, FAIL, UNKNOWN)[inputs["judge_id"] - 1]
            return answer

        result = self.generate(divided)
        self.assertEqual(result["history"][0]["target"], "solutions")
        self.assertEqual(result["history"][0]["rules"], ["delay"])
        self.assertFalse(any(k in {"cases", "refinement"} for k, _ in self.author.calls))
        vote = next(e for e in self.ctx.history if e["action"] == "vote")
        self.assertEqual(vote["status"], UNKNOWN)
        self.assertIn(vote["seq"], result["history"][0]["evidence_seq"])
        self.assertFalse(self.ctx.valid_solutions)

    def test_majority_cannot_override_measured_violation(self):
        def bad_majority(inputs, answer):
            if inputs["observations"]["delay"]["observed"] == "15" and inputs["judge_id"] != 3:
                answer["rules"]["delay"]["status"] = PASS
            return answer

        result = self.generate(bad_majority)
        self.assertEqual(result["history"][0]["target"], "solutions")
        record = json.loads((self.ctx.folder / "dev-0-mutation-delay/submission.json").read_text())
        self.assertEqual(record["observations"]["delay"]["status"], FAIL)
        self.assertEqual(record["vote"]["overall"], PASS)
        self.assertEqual(record["status"], UNKNOWN)
        self.assertNotIn("refinement", [k for k, _ in self.author.calls])

    def test_one_unavailable_judge_does_not_change_threshold(self):
        def unavailable(inputs, answer):
            if inputs["judge_id"] == 2:
                raise RuntimeError("unavailable")
            return answer

        self.assertEqual(self.generate(unavailable, "solutions")["result"], "draft")
        ballot = self.ctx.candidates[0].vote["ballots"][1]
        self.assertEqual(ballot["status"], UNKNOWN)
        self.assertEqual(ballot["error"], "unavailable")

    def test_one_valid_ballot_is_insufficient(self):
        def malformed(inputs, answer):
            if inputs["judge_id"] == 1:
                return {"rules": {"invented": {"status": PASS, "reason": "invented rule"}}}
            if inputs["judge_id"] == 2:
                return {"rules": {"delay": {"status": True, "reason": "invalid"}}}
            return answer

        self.assertEqual(self.generate(malformed)["result"], "archived")
        vote = next(e for e in self.ctx.history if e["action"] == "vote")
        self.assertEqual([b["status"] for b in vote["ballots"]], [UNKNOWN, UNKNOWN, PASS])
        self.assertFalse((self.ctx.root / "accepted").exists())

    def test_rule_majorities_cannot_combine_into_unendorsed_pass(self):
        measured = dict.fromkeys(("a", "b", "c"), PASS)
        ballots = []
        for key in measured:
            labels = {**measured, key: FAIL}
            ballots.append(dict(labels=labels, status=verdict(labels)))
        result = tally(ballots, measured)
        self.assertEqual(result["rules"], measured)
        self.assertEqual(result["overall"], FAIL)
        self.assertEqual(result["status"], UNKNOWN)

    def test_duplicate_scripts_do_not_fill_the_requested_count(self):
        self.author.other = self.author.solve
        result = self.generate(lambda inputs, answer: answer)
        self.assertEqual(result["history"][0]["target"], "solutions")
        self.assertEqual(len(self.ctx.valid_solutions), 1)
        self.assertTrue(any(e["action"] == "duplicate" for e in self.ctx.history))

    def test_three_seats_default_to_auditor(self):
        model = Model("writer", "reader", "http://localhost:4040/v1")
        self.assertEqual(model.judge_models, ("reader",) * 3)
        with self.assertRaises(ValueError):
            Model("writer", "reader", "http://localhost:4040/v1", judge_models=["a", "b"])
