"""Exercise Stage 7 routing with the same offline submissions and evidence as the pipeline tests."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from test_pipeline import Author, FixtureRuntime, fixture_suite, offline_requests, retry_review, review_decisions
from terminaltaskgenesis.agents.plan_agent import PlanningAgent
from terminaltaskgenesis.harness.core import FAIL, PASS, InfrastructureError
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
        self.fail("This run must not invoke Stage 7")

    def answer(self, role, prompt, data):
        if role == "judge":
            self.assertFalse((self.out / "exported").exists())
            self.reviews.append(data)
            return self.review(data)
        self.assertNotIn("private-diagnosis", json.dumps(data))
        if role in ("solution", "solution_judge", "mutation"):
            self.assertNotIn("feedback", data)
            self.assertNotIn("Review the solutions handoff", json.dumps(data))
        if role == "solution":
            return dict(shell_command=self.author.solve, done=True)
        reply = self.author(role, prompt, data)
        if role == "research" and data["existing_ideas"]:
            reply["ideas"][0]["task_idea"]["operation"] = "Audit distinct entries and reconcile queue totals."
        return reply

    def retry(self, data, target, category):
        event = next(e for e in reversed(data["trajectory"]) if e["stage"] == target and e["action"] != "end")
        review = retry_review(target, [event["seq"]], category=category, cause="private-diagnosis")
        review["finding"]["feedback"] = dict(
            issue=f"The {target} handoff omits the record count.",
            correction=f"Review the {target} handoff against the specified count.",
        )
        return review

    def test_judge_probe_is_ephemeral_and_leaves_only_the_final_review(self):
        marker = "temporary-audit-observation"

        def review(data):
            if len(self.reviews) == 1:
                name = data["submissions"][0]["solution_id"]
                return dict(run=[dict(solution_id=name, criterion_id="count", script="printf " + marker)])
            experiment, = data["experiments"]
            self.assertEqual(experiment["observation"]["probe"]["output"], marker)
            self.assertEqual(experiment["solution_id"], data["submissions"][0]["solution_id"])
            return dict(decision=PASS, finding=None)

        self.review = review
        result = self.pipeline.run(max_tasks=1)
        self.assertEqual(result["result"], "exported")
        self.assertEqual(len(self.reviews), 2)
        events = [e for e in self.pipeline.ctx.history if e["stage"] == "judge"]
        self.assertEqual(sum(e["action"] == "review" for e in events), 1)
        self.assertFalse(any(e["action"] in ("experiment", "command", "result") for e in events))
        for path in self.out.rglob("*"):
            if path.is_file():
                self.assertNotIn(marker.encode(), path.read_bytes(), str(path))

    def test_audit_probe_timeout_discards_private_data_without_a_verdict(self):
        from subprocess import TimeoutExpired
        from unittest.mock import patch

        self.review = lambda data: dict(run=[dict(solution_id=data["submissions"][0]["solution_id"],
                                                  criterion_id="count", script="echo private-command")])
        with patch("terminaltaskgenesis.agents.trajectory_judge.experiment",
                   side_effect=TimeoutExpired("private-command", 10)):
            with self.assertRaises(InfrastructureError):
                self.pipeline.run(max_tasks=1)
        self.assertFalse((self.out / "exported").exists())
        self.assertNotIn("private-command", json.dumps(self.pipeline.ctx.history))
        self.assertFalse(any(e["action"] == "review" for e in self.pipeline.ctx.history))

    def test_no_passing_original_routes_to_a_scoped_verifier_repair(self):
        self.author.initial = dict(self.author.checks, count="test ! -e out/count")
        self.pipeline.ctx.refinement_rounds = 0

        def review(data):
            if len(self.reviews) == 1:
                self.assertEqual(data["acceptance"]["failure"]["kind"], "no_passing_original")
                self.assertTrue(all(r["actual_label"] == FAIL for r in data["evaluation"]["cases"]))
                reply = self.retry(data, "verifier", "invalid_evaluation")
                reply["finding"]["criterion_ids"] = ["count"]
                self.author.initial = self.author.checks
                return reply
            self.assertTrue(data["acceptance"]["passed"])
            return dict(decision=PASS, finding=None)

        self.review = review
        result = self.pipeline.run(max_tasks=1, retries=1)
        self.assertEqual(result["result"], "exported", result)
        _, retry = [data for role, data in self.author.calls if role == "verifier"]
        self.assertEqual(retry["criterion_ids"], ["count"])
        self.assertEqual(set(retry["previous"]["checks"]), {"count"})
        self.assertEqual(sum(e["action"] == "solution_collection" for e in self.pipeline.ctx.history), 1)

    def test_planning_returns_to_research_without_an_intermediate_judge(self):
        feedback = dict(issue="The proposed input and operation contradict each other.",
                        correction="Revise the operation to use the available records.")

        def answer(role, prompt, inputs):
            if role == "planning" and not self.pipeline.ctx.attempt:
                return dict(needs_research=feedback)
            return self.answer(role, prompt, inputs)

        self.pipeline.ctx.model = answer
        self.review = lambda data: dict(decision=PASS, finding=None)
        result = self.pipeline.run(max_tasks=1)
        self.assertEqual(result["result"], "exported", result)
        first, final = result["history"]
        self.assertEqual((first["target"], first["feedback"]), ("research", feedback))
        self.assertNotIn("review", first)
        self.assertEqual(final["decision"], "exported")
        self.assertEqual([r["remaining_retries"] for r in self.reviews], [2])
        self.assertFalse((self.out / "attempt-00/plan.json").exists())
        research = [v for role, v in self.author.calls if role == "research"]
        self.assertEqual([v["feedback"] for v in research], [None, feedback])
        self.assertTrue(research[1]["existing_ideas"])
        plan, = [v for role, v in self.author.calls if role == "planning"]
        self.assertIsNone(plan["previous"])
        self.assertIsNone(plan["feedback"])

    def test_planning_reference_repair_can_return_to_research_until_budget_expires(self):
        feedback = dict(issue="The premise conflicts with the cited facts.",
                        correction="Recheck the source and remove the contradictory premise.")

        def answer(role, prompt, inputs):
            if role == "planning" and inputs["feedback"]:
                self.assertEqual(inputs["feedback"]["kind"], "reference")
                self.assertEqual(inputs["feedback"]["field"], ["task_instruction", "runtime_outputs", "summary", "producer"])
                return dict(needs_research=feedback)
            reply = self.answer(role, prompt, inputs)
            if role == "planning":
                reply["task_instruction"]["runtime_outputs"] = {
                    "summary": dict(type="file", description="Generated summary.", producer="unpublished-path")
                }
            if role == "research" and inputs["feedback"]:
                self.assertEqual(inputs["feedback"], feedback)
                self.assertNotIn("unpublished-path", json.dumps(inputs))
            return reply

        self.pipeline.ctx.model = answer
        result = self.pipeline.run(retries=1, max_tasks=1)
        self.assertEqual(result["result"], "archived", result)
        self.assertEqual([d["decision"] for d in result["history"]], ["retry", "archived"])
        self.assertTrue(all(d["target"] == "research" for d in result["history"]))
        self.assertEqual(self.pipeline.ctx.remaining_retries, 0)
        self.assertFalse(self.reviews)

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
        self.assertEqual(json.loads((self.out / "archive.json").read_text())["retired"][0]["idea"], old["idea"])
        history = next(data["existing_ideas"] for role, data in self.author.calls
                       if role == "research" and data["existing_ideas"])
        self.assertEqual(history.count(old["idea"]["task_idea"]), 1)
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
        self.assertIsNone(result["history"][1]["feedback"])
        for role in ("planning", "environment", "verifier"):
            feedback = next(i["feedback"] for r, i in self.author.calls if r == role and i["feedback"])
            decision = next(d for d in result["history"] if d.get("target") == role)
            self.assertEqual(feedback, decision["review"]["finding"]["feedback"])
            self.assertEqual(feedback, decision["feedback"])

    def test_first_event_null_conflict_keeps_the_judges_specific_correction(self):
        # Minimal replay of the first-event contradiction in formal-01, topic 01, run 02.
        ctx = self.pipeline.ctx
        ctx.folder.mkdir(parents=True)
        ctx.idea = dict(
            task_idea=dict(problem="Missing trace.", initial_state="Events.", operation="Trace events.",
                           outcome="An ordered report."),
            materials={"S1": dict(url="local", quote="time", fact="time")},
        )
        rule = dict(text="The first watermark_before must be null.")
        order = dict(text="Keep arrival order.")
        schema = dict(type="object", description="First event.", required=["watermark_before"],
                      properties=dict(watermark_before=dict(type="integer", description="Prior time.")),
                      additionalProperties=False)
        ctx.plan = dict(task_instruction=dict(
            objective="Report the event trace.", initial_state={}, runtime_outputs={},
            deliverables={"report.json": dict(type="file", description="Event report.", output_schema=schema)},
            success_criteria=dict(report_format_trace=rule, order=order),
        ))
        seq = ctx.event("ambiguity", role="verifier", feedback=dict(needs_planning=[
            dict(criterion="report_format_trace", issue="Private observation", impact="Private impact")
        ]))
        review = retry_review("planning", [seq])
        feedback = dict(issue="The report contract cannot simultaneously satisfy the declared type "
                              "and the required first-event trace.",
                        correction="Make watermark_before explicitly nullable in the schema, or replace "
                                   "the first-event null requirement with a valid integer sentinel and define its meaning.")
        review["finding"]["feedback"] = feedback
        decision = self.pipeline._route(review, None)
        ctx.feedback = dict(target=decision["target"], feedback=decision["feedback"])

        def clarify(role, prompt, inputs):
            self.assertEqual(inputs["feedback"], feedback)
            self.assertEqual(inputs["clarification_ids"], ["report_format_trace"])
            previous = inputs["previous"]["task_instruction"]
            report = previous["deliverables"]["report.json"]
            report["output_schema"]["properties"]["watermark_before"]["type"] = ["integer", "null"]
            return dict(task_instruction=dict(success_criteria=dict(report_format_trace=rule),
                                              deliverables={"report.json": report}),
                        rebuild_environment=False)

        ctx.model = clarify
        ctx.attempt += 1
        ctx.folder.mkdir()
        ctx.stage = "planning"
        PlanningAgent().run(ctx)
        self.assertEqual(ctx.criteria["order"], order)
        self.assertEqual(ctx.criteria["report_format_trace"], rule)
        fields = ctx.deliverables["report.json"]["output_schema"]["properties"]
        self.assertEqual(fields["watermark_before"]["type"], ["integer", "null"])

    def test_refinement_retry_preserves_corrected_labels_evidence_and_last_valid_suite(self):
        self.author.initial = {**self.author.checks, "count": "test -f out/count"}
        repairs, disputes = [], []
        hardcoded = 'test -f out/count && test "$(cat out/count)" != 6'
        feedback = dict(issue="The count check only rejects the submitted value 6.",
                        correction="Compare the total to the record count.")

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
            if data["phase"] == "review":
                disputes.append(data)
                if not data["experiments"]:
                    row = next(e for e in data["errors"] if e["criterion_id"] == "count")
                    return dict(run=[dict(
                        solution_id=row["solution_id"], criterion_id="count",
                        script='cat "$SUBMISSION/out/colors" "$SUBMISSION/out/count"',
                    )])
                probe = data["experiments"][0]["observation"]
                self.assertEqual(set(probe), {"id", "rule", "script", "probe"})
                self.assertEqual(probe["probe"], dict(exit_code=0, output="blue\nred\n6\n"))
                reply = review_decisions(data["errors"])
                color = next(d for d in reply["decisions"] if d["criterion_id"] == "colors")
                color.update(outcome="not_reproduced", reason="Color probe matches the public reference")
                count = next(d for d in reply["decisions"] if d["criterion_id"] == "count")
                count["evidence_ids"] = [probe["id"]]
                return reply

            repairs.append(data)
            self.assertEqual(set(data["requests"]), {"count"})
            check = {5: hardcoded, 10: self.author.checks["count"]}.get(len(repairs), "test -f out/count")
            return fixture_suite({"count": check}, {})

        def review(data):
            self.assertTrue(data["acceptance"]["passed"])
            self.assertFalse(data["evaluation"]["errors"])
            if len(self.reviews) == 1:
                event = next(e for e in data["trajectory"] if e["action"] == "revision" and e["accepted"])
                self.assertEqual(event["patch"]["count"]["cases"]["sample"]["shell"], hardcoded)
                reply = retry_review("refinement", [event["seq"]], category="invalid_refinement",
                                     cause="private-diagnosis")
                reply["finding"].update(criterion_ids=["count"], feedback=feedback)
                return reply
            return dict(decision=PASS, finding=None)

        self.review = review
        self.pipeline.ctx.model = answer
        result = self.pipeline.run(retries=1)
        self.assertEqual(result["result"], "exported", result)
        first, last = self.reviews
        self.assertEqual(last["remaining_retries"], 0)
        self.assertEqual(first["evaluation"]["status"], "complete")
        self.assertEqual(last["evaluation"]["status"], "complete")
        self.assertEqual(len(disputes), 2)  # Only the initial review and its probe response.
        self.assertEqual(first["evaluation"]["label_updates"], last["evaluation"]["label_updates"])
        self.assertEqual([e["attempt"] for e in self.pipeline.ctx.history
                          if e["action"] == "revision" and e["decisions"]], [0])
        self.assertEqual([r["remaining"] for r in repairs], [5, 4, 3, 2, 1] * 2)
        self.assertTrue(repairs[0]["experiments"])
        self.assertEqual(repairs[5]["experiments"], repairs[0]["experiments"])
        request = repairs[5]["requests"]["count"]
        self.assertEqual(request["confirmed"], repairs[0]["requests"]["count"]["confirmed"])
        self.assertEqual(request["confirmed"][0]["expected"], FAIL)
        review_error, = request["problems"]
        self.assertEqual(review_error["error_type"], "review")
        self.assertEqual(review_error["issue"], feedback)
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
        self.assertEqual(last["verifier"]["checks"]["count"]["cases"]["sample"]["shell"], self.author.checks["count"])
        self.assertEqual((self.out / "exported/tests/criteria/checks.py").read_bytes(),
                         (retry / "final/criteria/checks.py").read_bytes())

    def test_verifier_retry_reuses_reviews_but_new_collection_reviews_same_ids_again(self):
        self.author.initial = {**self.author.checks, "count": "test -f out/count"}
        calls = []

        def answer(role, prompt, data):
            reply = self.answer(role, prompt, data)
            if role == "refinement" and data["phase"] == "review":
                issue, = data["errors"]
                submission, = data["submissions"]
                calls.append((self.pipeline.ctx.attempt, issue["solution_id"], issue["criterion_id"],
                              submission["solution"]))
                if len(calls) == 1:
                    reply["decisions"][0].update(outcome="not_reproduced", reason="No violation established.")
            return reply

        def review(data):
            if len(self.reviews) == 1:
                self.author.initial = {**self.author.checks, "count": "test -s out/count"}
                return self.retry(data, "verifier", "invalid_evaluation")
            if len(self.reviews) == 2:
                return self.retry(data, "solutions", "execution_integrity")
            return dict(decision=PASS, finding=None)

        self.pipeline.ctx.model = answer
        self.review = review
        result = self.pipeline.run(retries=2)
        self.assertEqual(result["result"], "exported", result)
        original, rebuilt, fresh = self.reviews
        self.assertNotEqual(original["verifier"], rebuilt["verifier"])
        update, = original["evaluation"]["label_updates"]
        self.assertEqual(update["new_label"], PASS)
        self.assertEqual(rebuilt["evaluation"]["label_updates"], [update])
        self.assertEqual(fresh["evaluation"]["label_updates"], [])
        self.assertEqual([call[0] for call in calls], [0, 2])
        self.assertEqual(calls[0][1:3], calls[1][1:3])
        self.assertNotEqual(calls[0][3], calls[1][3])
        self.assertEqual([e["attempt"] for e in self.pipeline.ctx.history
                          if e["action"] == "solution_collection"], [0, 2])

    def test_loss_of_negative_class_and_audit_retry_share_the_three_rollbacks(self):
        self.author.initial = {"colors": "test -f out/colors", "count": "test -f out/count"}

        def answer(role, prompt, data):
            if role == "refinement" and self.pipeline.ctx.attempt < 2:
                reply = review_decisions(data["errors"])
                for decision in reply["decisions"]:
                    decision.update(outcome="not_reproduced")
                return reply
            return self.answer(role, prompt, data)

        def review(data):
            self.assertTrue(data["acceptance"]["passed"])
            if len(self.reviews) == 1:
                return self.retry(data, "solutions", "execution_integrity")
            return dict(decision=PASS, finding=None)

        self.review = review
        self.pipeline.ctx.model = answer
        result = self.pipeline.run(max_tasks=1)
        self.assertEqual(result["result"], "exported", result)
        self.assertEqual([r["remaining_retries"] for r in self.reviews], [1, 0])
        self.assertEqual([d["target"] for d in result["history"][:-1]], ["solutions"] * 3)
        self.assertFalse(any("review" in d for d in result["history"][:2]))
        self.assertEqual([e["attempt"] for e in self.pipeline.ctx.history
                          if e["action"] == "solution_collection"], [0, 1, 2, 3])

    def test_loss_of_only_positive_original_returns_to_solutions_without_audit(self):
        self.author.initial = {**self.author.checks, "count": "false"}

        def answer(role, prompt, data):
            if role == "refinement":
                reply = review_decisions(data["errors"])
                for decision in reply["decisions"]:
                    decision.update(outcome="reproduced")
                return reply
            return self.answer(role, prompt, data)

        self.pipeline.ctx.model = answer
        result = self.pipeline.run(max_tasks=1)
        self.assertEqual(result["result"], "archived", result)
        self.assertEqual([d["decision"] for d in result["history"]], ["retry"] * 3 + ["archived"])
        self.assertEqual([d["target"] for d in result["history"]], ["solutions"] * 4)
        self.assertFalse(self.reviews)
        self.assertFalse((self.out / "exported").exists())

    def test_unattributed_failure_restarts_research_without_exporting_the_failed_task(self):
        self.author.initial = {**self.author.checks, "count": "test -f out/count"}

        def answer(role, prompt, data):
            if role == "refinement" and not self.reviews:
                return dict(missing="Necessary information for a reproducible check is unavailable.")
            return self.answer(role, prompt, data)

        def review(data):
            if not data["acceptance"]["passed"]:
                self.assertEqual(data["acceptance"]["stage"], "refinement")
                self.author.initial = self.author.checks
                return dict(decision="RESEARCH", finding=None)
            return dict(decision=PASS, finding=None)

        self.pipeline.ctx.model = answer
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
        self.review = lambda data: dict(decision=PASS, finding=None)
        self.author.initial = {**self.author.checks, "count": "test -f out/count"}

        def answer(role, prompt, data):
            if role == "refinement":
                return {"malformed": True}
            return self.answer(role, prompt, data)

        self.pipeline.ctx.model = answer
        result = self.pipeline.run(retries=0)
        self.assertEqual(result["result"], "exported")
        review, = self.reviews
        self.assertTrue(review["acceptance"]["passed"])
        self.assertEqual(review["evaluation"]["version"], 0)
        self.assertEqual(review["evaluation"]["rounds"], 5)
        self.assertEqual(review["evaluation"]["label_updates"], [])
        self.assertTrue(review["evaluation"]["errors"])
        events = self.pipeline.ctx.history
        self.assertEqual(sum(e["action"] == "invalid_response" for e in events), 10)
        revisions = [e for e in events if e["action"] == "revision"]
        self.assertEqual(len(revisions), 5)
        self.assertTrue(all(not r["decisions"] and not r["accepted"] for r in revisions))
        self.assertFalse(any(e["action"] == "failure" for e in events))

    def test_debug_stop_keeps_zero_round_disagreements_in_the_draft(self):
        self.author.initial = {**self.author.checks, "count": "test -f out/count"}
        self.pipeline.ctx.refinement_rounds = 0
        result = self.pipeline.run(until="refinement")
        self.assertEqual(result["result"], "draft")
        final = json.loads((self.out / "attempt-00/evaluation.json").read_text())
        self.assertTrue(final["accepted"])
        self.assertTrue(final["errors"])
        self.assertEqual(final["rounds"], 0)
        self.assertFalse(self.reviews)
        self.assertFalse((self.out / "exported").exists())
