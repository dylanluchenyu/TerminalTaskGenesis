"""Exercise Stage 7 routing with the same offline submissions and evidence as the pipeline tests."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from test_pipeline import Author, FixtureRuntime, offline_requests, retry_review, verifier_repair
from terminaltaskgenesis.harness.core import FAIL, PASS
from terminaltaskgenesis.pipeline import Pipeline


class JudgeRoutingTests(unittest.TestCase):
    def setUp(self):
        offline_requests(self)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "run"
        source = Path(tmp.name) / "notes"
        source.write_text("Review the daily queue")
        self.author = Author()
        self.reviews = []
        self.pipeline = Pipeline(self.out, "Operations", self.answer, sources=[source],
                                 runtime=FixtureRuntime(), solutions=1, mutations_per_criterion=1)

    def review(self, data):
        self.fail("A debug stop or protocol failure must not invoke Stage 7")

    def answer(self, role, prompt, data):
        if role == "judge":
            self.assertFalse((self.out / "exported").exists())
            self.reviews.append(data)
            return self.review(data)
        self.assertNotIn("private-diagnosis", json.dumps(data))
        if role == "solution":
            return dict(script=self.author.solve, done=True)
        reply = self.author(role, prompt, data)
        if role == "research" and data["existing_ideas"]:
            reply["ideas"][0]["operation"] = "Audit distinct entries and reconcile queue totals."
        return reply

    def retry(self, data, target, category):
        event = next(e for e in reversed(data["trajectory"]) if e["stage"] == target and e["action"] != "end")
        review = retry_review(target, [event["seq"]], category=category, cause="private-diagnosis")
        review["finding"]["feedback"] = dict(issue="private-diagnosis-1", correction="private-diagnosis-2")
        return review

    def test_budget_is_per_idea_and_target_controls_invalidation(self):
        routes = iter([
            ("environment", "environment_violation"),
            ("solutions", "execution_integrity"),
            ("planning", "task_contradiction"),
            ("planning", "task_contradiction"),
            ("verifier", "invalid_evaluation"),
        ])

        def review(data):
            route = next(routes, None)
            return self.retry(data, *route) if route else dict(decision=PASS, finding=None)

        self.review = review
        result = self.pipeline.run(max_tasks=2)
        self.assertEqual(result["result"], "exported", result)
        self.assertEqual([r["remaining_retries"] for r in self.reviews], [3, 2, 1, 0, 3, 2])
        old, new = self.reviews[0], self.reviews[4]
        self.assertNotEqual(old["idea"], new["idea"])
        self.assertEqual(self.pipeline.ctx.archived[0]["idea"], old["idea"])
        self.assertTrue({e["seq"] for e in old["trajectory"]}.isdisjoint(e["seq"] for e in new["trajectory"]))
        self.assertIn("private-diagnosis", json.dumps(result["history"][0]["review"]))
        self.assertNotIn("private-diagnosis", json.dumps(new))

        # Environment changes invalidate the verifier and submissions. Returning to
        # solutions preserves the verifier. A verifier-only repair preserves submissions.
        def attempts(action):
            return [e["attempt"] for e in self.pipeline.ctx.history if e["action"] == action]

        self.assertEqual(attempts("contract"), [0, 3, 4])
        self.assertEqual(attempts("solution_collection"), [0, 1, 2, 3, 4])
        self.assertEqual(attempts("compare"), list(range(6)))
        self.assertEqual([e["attempt"] for e in self.pipeline.ctx.history
                          if e["action"] == "request" and e["role"] == "verifier"], [0, 1, 3, 4, 5])
        for role in ("planning", "environment", "verifier"):
            feedback = next(i["feedback"] for r, i in self.author.calls if r == role and i["feedback"])
            self.assertEqual(set(feedback), {"issue", "correction"})

    def test_refinement_retry_preserves_corrected_labels_evidence_and_last_valid_suite(self):
        self.author.initial = {**self.author.checks, "count": "test -f out/count"}
        repairs = []

        def answer(role, prompt, data):
            if role != "refinement":
                reply = self.answer(role, prompt, data)
                if role == "solution_judge" and "results" in reply:
                    # Misread an unrelated criterion on the submission with a wrong count.
                    results = {r["criterion_id"]: r for r in reply["results"]}
                    if results["count"]["status"] == FAIL:
                        results["colors"].update(status=FAIL, reason="Colors reported as missing")
                return reply

            self.assertNotIn("private-diagnosis", json.dumps(data))
            if not repairs and not data["experiments"]:
                row = next(e for e in data["errors"] if e["criterion_id"] == "count")
                return dict(run=[dict(solution_id=row["solution_id"], criterion_id="count", script='cat "$1"')])
            repairs.append(data)
            check = self.author.checks["count"] if len(repairs) == 10 else f"test -f out/count # {len(repairs)}"
            reply = verifier_repair({"count": dict(type="custom", source=check)}, data["errors"])
            if len(repairs) == 1:
                color = next(d for d in reply["decisions"] if d["criterion_id"] == "colors")
                color.update(outcome="not_reproduced", reason="Color probe matches the public reference")
                reply["label_updates"].append(dict(solution_id=color["solution_id"],
                                                   criterion_id="colors", new_label=PASS))
            return reply

        def review(data):
            if not data["acceptance"]["passed"]:
                return self.retry(data, "refinement", "invalid_refinement")
            return dict(decision=PASS, finding=None)

        self.review = review
        self.pipeline.ctx.model = answer
        result = self.pipeline.run(retries=1)
        self.assertEqual(result["result"], "exported", result)
        first, last = self.reviews
        self.assertEqual(first["acceptance"]["stage"], "refinement")
        self.assertEqual(first["evaluation"]["status"], "failed")
        self.assertEqual(last["evaluation"]["status"], "matched")
        self.assertEqual(len(repairs), 10)
        self.assertEqual(len(repairs[5]["previous_refinements"]), 5)
        self.assertTrue(repairs[0]["experiments"])
        self.assertEqual(repairs[5]["experiments"], repairs[0]["experiments"])
        self.assertTrue(any(e["error_type"] == "review" for e in repairs[5]["errors"]))
        for review in self.reviews:
            changed, = [r for r in review["submissions"] if r["criterion_labels"] != r["effective_labels"]]
            self.assertEqual(changed["criterion_labels"]["colors"], FAIL)
            self.assertEqual(changed["effective_labels"]["colors"], PASS)
        self.assertEqual(repairs[5]["submissions"][0]["criterion_labels"]["colors"], PASS)
        start, retry = self.out / "attempt-00", self.out / "attempt-01"
        self.assertEqual(json.loads((retry / "v0.json").read_text()),
                         json.loads((start / "v5/verifier.json").read_text()))
        for folder in (start, retry):
            self.assertEqual(len(json.loads((folder / "refinement.json").read_text())["history"]), 5)
        self.assertFalse((retry / "solution_collection.json").exists())

    def test_unattributed_failure_restarts_research_without_exporting_the_failed_task(self):
        self.author.initial = {**self.author.checks, "count": "test -f out/count"}
        self.pipeline.ctx.refinement_rounds = 0

        def review(data):
            if not data["acceptance"]["passed"]:
                self.author.initial = self.author.checks
                return dict(decision="RESEARCH", finding=None)
            return dict(decision=PASS, finding=None)

        self.review = review
        result = self.pipeline.run(max_tasks=2)
        self.assertEqual(result["result"], "exported", result)
        first, last = self.reviews
        self.assertNotEqual(first["idea"], last["idea"])
        self.assertEqual([r["remaining_retries"] for r in self.reviews], [3, 3])
        self.assertFalse((self.out / "attempt-00/frozen").exists())
        self.assertTrue((self.out / "attempt-00/evaluation.json").is_file())

    def test_failed_verifier_retry_does_not_publish_the_rejected_verifier_as_current(self):
        def answer(role, prompt, data):
            if role == "verifier" and self.reviews:
                self.assertEqual(data["previous"], self.reviews[0]["initial_verifier"])
                return dict(missing="Insufficient information to implement the new checks")
            return self.answer(role, prompt, data)

        def review(data):
            if data["acceptance"]["passed"]:
                return self.retry(data, "verifier", "invalid_evaluation")
            return dict(decision="RESEARCH", finding=None)

        self.review = review
        self.pipeline.ctx.model = answer
        result = self.pipeline.run(retries=1)
        self.assertEqual(result["result"], "archived")
        prior, current = self.reviews
        self.assertTrue(prior["initial_verifier"])
        self.assertEqual(current["acceptance"]["stage"], "verifier")
        self.assertIsNone(current["initial_verifier"])
        self.assertIsNone(current["verifier"])
        self.assertEqual(current["workspace"], prior["workspace"])
        self.assertFalse(current["submissions"])

    def test_exhausted_protocol_errors_are_not_a_mandatory_task_failure(self):
        self.author.initial = {**self.author.checks, "count": "test -f out/count"}

        def answer(role, prompt, data):
            if role == "refinement":
                return {"malformed": True}
            return self.answer(role, prompt, data)

        self.pipeline.ctx.model = answer
        result = self.pipeline.run(retries=0)
        self.assertEqual(result["result"], "archived")
        self.assertFalse(self.reviews)
        events = self.pipeline.ctx.history
        self.assertEqual(sum(e["action"] == "invalid_response" for e in events), 5)
        error, = [e for e in events if e["action"] == "execution_error"]
        self.assertEqual(error["target"], "refinement")
        self.assertFalse(any(e["action"] == "failure" for e in events))

    def test_debug_stop_does_not_review_or_export_a_failed_refinement(self):
        self.author.initial = {**self.author.checks, "count": "test -f out/count"}
        self.pipeline.ctx.refinement_rounds = 0
        result = self.pipeline.run(until="refinement")
        self.assertEqual(result["result"], "archived")
        self.assertFalse(self.reviews)
        self.assertFalse((self.out / "exported").exists())
