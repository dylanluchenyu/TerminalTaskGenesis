"""The trajectory judge reviews only existing events and the current task's evidence."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from test_pipeline import retry_review

from terminaltaskgenesis.agents.trajectory_judge import TrajectoryJudge
from terminaltaskgenesis.harness.core import FAIL, PASS, InfrastructureError, Run, Submission
from terminaltaskgenesis.llm.model import MODEL_REQUESTS
from terminaltaskgenesis.protocols.schemas import InvalidResponse


class TrajectoryJudgeTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.model = Mock(request_gate=MODEL_REQUESTS)
        self.ctx = Run(Path(tmp.name), "test", self.model, Mock())
        self.ctx.folder.mkdir()
        self.ctx.plan = dict(task_instruction=dict(success_criteria={"old": {}}))
        self.ctx.instruction = "Earlier task"

    def review_failure(self, stage, response):
        ctx = self.ctx
        ctx.stage = stage
        seq = ctx.event("failure", target=stage, reason="Original failure")
        ctx.stage = "judge"
        self.model.return_value = response
        self.assertEqual(TrajectoryJudge().run(ctx, None), response)
        self.model.assert_called_once()
        role, _, inputs = self.model.call_args.args
        self.assertEqual(role, "judge")
        self.assertFalse(inputs["acceptance"]["passed"])
        self.assertEqual(inputs["acceptance"]["stage"], stage)
        self.assertEqual(inputs["acceptance"]["failure"]["seq"], seq)
        self.assertEqual(inputs["trajectory"][-1]["seq"], seq)
        self.assertEqual(self.ctx.runtime.mock_calls, [])
        return inputs

    def test_rejected_proposal_replaces_abandoned_task_in_current_review(self):
        self.ctx.proposed_plan = dict(task_instruction=dict(success_criteria={"z": {}, "A-1": {}}))
        inputs = self.review_failure("planning", retry_review("planning", [1]))
        self.assertEqual(inputs["available_stages"], ["research", "planning"])
        self.assertEqual(inputs["task_instruction"], self.ctx.proposed_plan["task_instruction"])
        self.assertTrue({"instruction", "plan", "rule_ids"}.isdisjoint(inputs))

    def test_early_failure_never_borrows_an_earlier_plan(self):
        for stage in ("research", "planning"):
            with self.subTest(stage=stage):
                self.model.reset_mock()
                self.ctx.attempt += 1
                self.ctx.folder.mkdir()
                inputs = self.review_failure(stage, dict(decision="RESEARCH", finding=None))
                self.assertEqual(inputs["task_instruction"], {})
                self.assertEqual(inputs["available_stages"][-1], stage)

    def test_stage_attribution_needs_no_criterion_when_task_is_incomplete(self):
        self.ctx.proposed_plan = dict(task_instruction=dict(success_criteria=[]))
        inputs = self.review_failure("planning", retry_review("research", [1]))
        self.assertIsNone(inputs["evaluation"])
        self.assertEqual(inputs["submissions"], [])

    def test_solution_failure_preserves_all_round_evidence_for_attribution(self):
        self.ctx.stage = "solutions"
        start = self.ctx.event("solution_round", number=2)
        submission = self.ctx.event("submission", criterion_labels={"old": FAIL})
        self.ctx.event("submission", criterion_labels={"unknown": PASS})
        failure = self.ctx.event("solution_failure", reason="No eligible parent")
        finding = retry_review("solutions", [start, submission, failure], category="execution_integrity",
                               cause="An ineligible submission was used as a parent.")
        inputs = self.review_failure("solutions", finding)
        self.assertEqual(inputs["task_instruction"], self.ctx.plan["task_instruction"])
        self.assertEqual([e["action"] for e in inputs["trajectory"]],
                         ["solution_round", "submission", "submission", "solution_failure", "failure"])

    def test_single_refinement_finding_is_preserved_without_redistribution(self):
        self.ctx.stage = "refinement"
        seq = self.ctx.event("rescore", version=5, errors=[{"criterion_id": "old"}])
        finding = retry_review("refinement", [seq], category="invalid_refinement",
                               cause="The last patch removed a mandatory check.")
        inputs = self.review_failure("refinement", finding)
        self.assertEqual(inputs["available_stages"][-1], "refinement")

    def test_review_transport_failure_is_not_a_verifier_issue(self):
        self.ctx.stage = "refinement"
        self.ctx.event("failure", target="refinement", reason="Unresolved disagreement")
        self.ctx.stage = "judge"
        self.model.side_effect = InfrastructureError("Unavailable")
        with self.assertRaises(InfrastructureError):
            TrajectoryJudge().run(self.ctx, None)
        self.model.assert_called_once()
        self.assertFalse(any(e["action"] == "review_error" for e in self.ctx.history))

    def test_a_matched_score_matrix_requires_the_current_submission_mapping(self):
        ctx = self.ctx
        ctx.plan["task_instruction"]["deliverables"] = {"result": {"type": "file"}}
        ctx.stage = "refinement"
        ctx.event("solution_map", mapping={"s1": "good", "s2": "bad"})
        rows = []
        for key, name, label in (("s1", "good", PASS), ("s2", "bad", FAIL)):
            folder = ctx.folder / name
            folder.mkdir()
            (folder / "result").write_text(name)
            ctx.candidates.append(Submission(name, ":", folder, {"old": label}, {}, 0, "original"))
            rows.append(dict(solution_id=key, label=label, actual_label=label, match=True,
                             expected={"old": label}, actual={"old": label == PASS}))
        evaluation = dict(status="matched", cases=rows, errors=[], rounds=0, version=0)
        ctx.event("refinement_complete")
        self.model.return_value = dict(decision="PASS", finding=None)
        self.assertEqual(TrajectoryJudge().run(ctx, evaluation), self.model.return_value)
        self.assertTrue(self.model.call_args.args[2]["acceptance"]["passed"])

        ctx.attempt += 1
        ctx.folder.mkdir()
        ctx.stage = "refinement"
        rows[0]["solution_id"] = "unmapped"
        ctx.event("refinement_complete")
        self.model.return_value = dict(decision="RESEARCH", finding=None)
        self.assertEqual(TrajectoryJudge().run(ctx, evaluation), self.model.return_value)
        self.assertFalse(self.model.call_args.args[2]["acceptance"]["passed"])
        self.assertEqual(ctx.runtime.mock_calls, [])

    def test_unknown_event_in_otherwise_valid_finding_is_a_protocol_error(self):
        self.ctx.stage = "planning"
        self.ctx.event("failure", target="planning", reason="Conflicting declarations")
        self.ctx.stage = "judge"
        self.model.return_value = retry_review("planning", [1, 999])
        with self.assertRaises(InvalidResponse):
            TrajectoryJudge().run(self.ctx, None)
        self.assertEqual(self.model.call_count, 2)
        first, repair = [call.args[2] for call in self.model.call_args_list]
        self.assertEqual(repair["trajectory"], first["trajectory"])
        self.assertEqual(repair["correction"]["previous"], self.model.return_value)
        self.assertEqual([e["role"] for e in self.ctx.history if e["action"] == "invalid_response"],
                         ["judge", "judge"])
        self.assertFalse(any(e["stage"] == "refinement" for e in self.ctx.history))
