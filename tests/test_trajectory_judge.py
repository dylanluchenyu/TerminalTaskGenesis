"""Audit the current task, its acceptance gate and the optional private probe round."""

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from test_pipeline import retry_review

from terminaltaskgenesis.agents.trajectory_judge import TrajectoryJudge, accepted
from terminaltaskgenesis.harness.core import FAIL, PASS, UNKNOWN, InfrastructureError, Run, Submission
from terminaltaskgenesis.llm.model import MODEL_REQUESTS
from terminaltaskgenesis.protocols.return_format import examples
from terminaltaskgenesis.protocols.schemas import InvalidResponse, response_schema, validate
from terminaltaskgenesis.protocols.wire import decode, encode, prepare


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

    def test_probe_outputs_are_indexed_once_per_judge_without_altering_the_log(self):
        ctx = self.ctx
        ctx.stage = "solutions"
        probes = []
        for seat in (1, 2):
            probe = dict(id="probe-1", rule="old", script="inspect " * 70000,
                         probe=dict(exit_code=seat, output=str(seat)),
                         reference_script="control", reference=dict(exit_code=0, output="ok"))
            probes.append(probe)
            ctx.event("experiment", scope=f"trial/{seat}", **probe)
        for seat in (2, 1):
            ctx.event("judge_result", scope=f"trial/{seat}", experiments=[probes[seat - 1]],
                      results=[dict(criterion_id="old", evidence_ids=["probe-1"])])
        original = deepcopy(ctx.history)
        inputs = self.review_failure("solutions", dict(decision="RESEARCH", finding=None))
        events = inputs["trajectory"]
        for event, seq in zip(events[2:4], (2, 1)):
            self.assertEqual(event["experiment_events"], [seq])
            self.assertNotIn("experiments", event)
            observation = events[seq - 1]
            self.assertEqual(observation["scope"], event["scope"])
            self.assertEqual(observation["probe"], probes[seq - 1]["probe"])
            self.assertEqual(observation["reference"], probes[seq - 1]["reference"])
            self.assertNotIn("script", observation)
            self.assertNotIn("reference_script", observation)
        self.assertEqual(ctx.history[:4], original)

    def test_single_refinement_finding_is_preserved_without_redistribution(self):
        self.ctx.stage = "refinement"
        seq = self.ctx.event("rescore", version=5, errors=[{"criterion_id": "old"}])
        finding = retry_review("refinement", [seq], category="invalid_refinement",
                               cause="The last patch removed a mandatory check.")
        finding["finding"]["criterion_ids"] = ["old"]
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

    def test_disagreement_survives_review_even_with_no_retries_left(self):
        ctx = self.ctx
        ctx.plan["task_instruction"]["deliverables"] = {"result": {"type": "file"}}
        ctx.stage = "refinement"
        ctx.remaining_retries = 0
        ctx.grader = SimpleNamespace(files=dict(checks={"old": {}}))
        mapping = {"s1": "good", "s2": "bad", "s3": "unknown"}
        ctx.event("solution_map", mapping=mapping)
        rows = []
        for (key, name), label in zip(mapping.items(), (PASS, FAIL, UNKNOWN)):
            folder = ctx.folder / name
            folder.mkdir()
            (folder / "result").write_text(name)
            ctx.candidates.append(Submission(name, ":", folder, {"old": label}, {}, 0, "original"))
            rows.append(dict(solution_id=key, label=label, actual_label=FAIL, match=label == FAIL,
                             expected={"old": label}, actual={"old": False}))
        errors = [dict(error_type="false_positive", solution_id="s2", criterion_id="old")]
        evaluation = dict(complete=True, cases=rows, mapping=mapping, errors=errors, rounds=5, version=5)
        # A historical accepted flag must not authorize export when all actual scores fail.
        self.assertFalse(accepted(ctx, evaluation))
        self.model.return_value = dict(decision="RESEARCH", finding=None)
        TrajectoryJudge().run(ctx, dict(evaluation, accepted=True))
        blocked = self.model.call_args.args[2]
        self.assertEqual(blocked["acceptance"]["failure"]["kind"], "no_passing_original")
        self.assertFalse(blocked["evaluation"]["accepted"])
        with self.assertRaises(InvalidResponse):
            validate(response_schema("judge", blocked), dict(decision="PASS", finding=None))

        # A genuinely passing original permits export despite another row's false positive.
        for row in rows[:2]:
            row.update(actual={"old": True}, actual_label=PASS, match=row["label"] == PASS)
        ctx.stage = "refinement"
        self.assertTrue(accepted(ctx, evaluation))
        self.assertFalse(accepted(ctx, dict(evaluation, complete=False)))
        self.assertFalse(accepted(ctx, dict(evaluation, cases=rows[:-1])))
        self.assertFalse(accepted(ctx, dict(evaluation, mapping=dict(mapping, s1="other"))))
        self.assertFalse(accepted(ctx, dict(evaluation, cases=[rows[0], rows[0], rows[2]])))
        stale = deepcopy(evaluation)
        stale["cases"][2].update(expected={"old": FAIL}, label=FAIL)
        self.assertFalse(accepted(ctx, stale))
        stale = deepcopy(evaluation)
        for actual in ({}, {"old": 0}, {"old": None}, {"old": False}):
            stale["cases"][0]["actual"] = actual
            self.assertFalse(accepted(ctx, stale))
        del stale["cases"][0]["actual"]
        self.assertFalse(accepted(ctx, stale))
        evaluation.update(accepted=True, status="complete")
        ctx.event("refinement_complete", version=5)
        self.model.return_value = dict(decision="PASS", finding=None)
        self.assertEqual(TrajectoryJudge().run(ctx, evaluation), self.model.return_value)
        inputs = self.model.call_args.args[2]
        self.assertTrue(inputs["acceptance"]["passed"])
        self.assertEqual(inputs["evaluation"], evaluation)
        self.assertEqual(inputs["remaining_retries"], 0)
        self.assertFalse(any(e["action"] == "failure" for e in ctx.history))
        self.assertEqual(ctx.runtime.mock_calls, [])

    def test_audit_probe_is_bound_to_active_handoffs_public_slots_and_one_turn(self):
        inputs = dict(
            available_stages=["verifier", "solutions", "refinement"], acceptance=dict(passed=False),
            task_instruction=dict(success_criteria={"verify": {}}, invocation=dict(
                argv=["tool", dict(input_file="source", variable=False, replaceable=False)])),
            submissions=[dict(solution_id="kept", effective_label=PASS),
                         dict(solution_id="removed", effective_label=None),
                         dict(solution_id="missing", effective_label=FAIL, precheck={"kind": "missing"})],
            trajectory=[dict(seq=1)], initial_verifier=dict(checks={"verify": {}}),
        )
        schema = response_schema("judge", inputs)
        probe = dict(solution_id="kept", criterion_id="verify", case={}, fixtures={})
        request = dict(run=[probe])
        wire, _ = prepare(schema, "Audit")
        encoded = encode(request, schema)
        validate(wire, encoded)
        self.assertEqual(decode(encoded, schema), request)
        for change in (dict(solution_id="removed"), dict(solution_id="missing"), dict(criterion_id="unknown"),
                       dict(case=dict(args=dict(source=dict(fixture="replacement")))), dict(script="other")):
            with self.subTest(change=change), self.assertRaises(InvalidResponse):
                validate(schema, dict(run=[dict(probe, **change)]))
        final = response_schema("judge", dict(inputs, experiments=[{}]))
        with self.assertRaises(InvalidResponse):
            validate(final, request)

    def test_precheck_fail_requires_the_record_and_no_business_scores(self):
        from terminaltaskgenesis.agents.initial_verifier.runner import precheck

        ctx = self.ctx
        ctx.plan["task_instruction"]["deliverables"] = {"result": {"type": "file"}}
        ctx.grader = SimpleNamespace(files=dict(checks={"old": {}}))
        good, bad = ctx.folder / "good", ctx.folder / "bad"
        good.mkdir()
        bad.mkdir()
        (good / "result").write_text("done")
        failed = precheck(bad, ctx.deliverables)
        ctx.candidates = [
            Submission("good", ":", good, {"old": PASS}, {}, 0, "original"),
            Submission("bad", ":", bad, {}, {}, 0, "original", precheck=failed),
        ]
        rows = [
            dict(solution_id="s1", expected={"old": PASS}, actual={"old": True}, label=PASS, actual_label=PASS),
            dict(solution_id="s2", expected={}, actual={}, label=FAIL, actual_label=FAIL, precheck=failed),
        ]
        evaluation = dict(complete=True, cases=rows, mapping={"s1": "good", "s2": "bad"})
        self.assertTrue(accepted(ctx, evaluation))
        for change in (dict(precheck=None), dict(precheck=dict(failed, path="other")),
                       dict(actual_label=PASS), dict(actual={"old": False}), dict(expected={"old": FAIL})):
            with self.subTest(change=change):
                self.assertFalse(accepted(ctx, dict(evaluation, cases=[rows[0], dict(rows[1], **change)])))

    def test_refinement_retry_only_authorizes_checks_even_with_recorded_label_updates(self):
        change = dict(solution_id="s-9", criterion_id="bound")
        updates = [dict(change, event_id=i) for i in (2, 4)]
        inputs = dict(
            available_stages=["planning", "refinement"], acceptance=dict(passed=True),
            task_instruction=dict(success_criteria={"bound": {}, "format": {}}),
            trajectory=[dict(seq=1), dict(seq=2, action="label_update", **change),
                        dict(seq=4, action="label_update", **change)],
            evaluation=dict(mapping={"s-9": "trial"}, label_updates=updates),
        )
        schema = response_schema("judge", inputs)
        wire, message = prepare(schema, "Review")
        self.assertEqual(len(examples(schema)), 3)
        for value in examples(schema):
            validate(schema, value)
            encoded = encode(value, schema)
            validate(wire, encoded)
            self.assertEqual(decode(encoded, schema), value)
        self.assertIn("criterion_ids", message)
        base = retry_review("refinement", [1], category="invalid_refinement")

        def finding(**changes):
            return dict(base, finding=dict(base["finding"], **changes))

        for reply in (finding(criterion_ids=["format", "bound"]), finding(criterion_ids=["bound"], evidence_ids=[1, 4])):
            validate(schema, reply)
            self.assertEqual(decode(encode(reply, schema), schema), reply)
        for reply in (
            base, finding(criterion_ids=[]), finding(criterion_ids=["format", "format"]),
            finding(criterion_ids=["wrong"]), finding(criterion_ids=["bound"], target="planning"),
            finding(**change, evidence_ids=[4]), finding(**change, criterion_ids=["bound"], evidence_ids=[4]),
            finding(solution_id="s-9", criterion_ids=["bound"]), finding(criterion_id="bound", criterion_ids=["bound"]),
            *(finding(criterion_ids=["bound"], evidence_ids=[e]) for e in (True, "1", 1.0, 3)),
        ):
            with self.subTest(reply=reply):
                with self.assertRaises(InvalidResponse):
                    validate(schema, reply)
                with self.assertRaises(ValueError):
                    decode({"answer": reply}, schema)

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
