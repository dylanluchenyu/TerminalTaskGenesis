"""Continuous refinement with real shell fixtures and frozen source evidence."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_pipeline import Author, FixtureRuntime, fixture_suite, offline_requests, review_decisions
from terminaltaskgenesis.agents.evaluation_refinement import EvaluationRefinement, evaluation
from terminaltaskgenesis.agents.initial_verifier import compile_suite
from terminaltaskgenesis.agents.sol_agent.generation import submission
from terminaltaskgenesis.harness.core import FAIL, PASS, STAGES, UNKNOWN, InfrastructureError, Problem, Run, save, write_files
from terminaltaskgenesis.pipeline import AGENTS
from terminaltaskgenesis.harness.runtime import Result


class RefinementTests(unittest.TestCase):
    def setUp(self):
        offline_requests(self)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.calls = []
        self.edits = []
        self.reviews = []
        self.author = Author()
        ctx = self.ctx = Run(Path(tmp.name), "Queue", self.respond, FixtureRuntime(), stage="refinement")
        ctx.folder.mkdir()
        ctx.plan = self.author("planning", "", {})
        ctx.workspace = dict(files=self.author.files, directories=[], install="", base_image="local")
        ctx.environment = ctx.folder / "environment"
        write_files(ctx.environment / "workspace", self.author.files)
        ctx.image = str(ctx.environment)
        rows = []
        for name, count, colors, labels in [
            ("original", "3", "blue\nred", [PASS, PASS]),
            ("valid-edit", "003", "blue\nred", [PASS, PASS]),
            ("both", "5", "red", [FAIL, FAIL]),
            ("one", "4", "blue\nred", [PASS, FAIL]),
        ]:
            path = ctx.folder / name / "artifacts"
            write_files(path, {"out/count": count+"\n", "out/colors": colors+"\n"})
            role = "original" if name == "original" else "mutation"
            case = submission(ctx, name, ":", Result(0, ""), path, role)
            case.expected = dict(zip(ctx.rules, labels))
            case.judge_results = [
                dict(scope=name + f"/judge-{i}", judge_id=i, replay_dir=f"private/{name}",
                     results=[dict(criterion_id=k, status=v, reason="Observed file", evidence_ids=["replay"])
                              for k, v in case.expected.items()],
                     replay=dict(exit_code=0, output="done", outputs=case.outputs), experiments=[])
                for i in range(1, 4)
            ]
            ctx.candidates.append(case)
            rows.append(case.evidence())
        ctx.collection = tuple(ctx.candidates)
        ctx.collection_path = ctx.folder / "solution_collection.json"
        save(ctx.collection_path, rows)
        self.labels = ctx.collection_path.read_bytes()

    def run_stage(self, **initial):
        ctx = self.ctx
        spec = fixture_suite({**self.author.checks, **initial}, self.author.fixture)
        ctx.initial = ctx.grader = compile_suite(ctx, spec, "initial")
        return EvaluationRefinement().run(ctx)

    def respond(self, role, prompt, data):
        self.assertEqual(role, "refinement")
        self.calls.append(data)
        queue = self.reviews if data["phase"] == "review" else self.edits
        if not queue:
            return self.author(role, prompt, data)
        edit = queue.pop(0)
        if isinstance(edit, Exception):
            raise edit
        if callable(edit):
            return edit(data)
        return fixture_suite(edit, self.author.fixture)

    def change(self, data):
        return dict(decisions=[
            dict(solution_id=e["solution_id"], criterion_id=e["criterion_id"],
                 outcome="reproduced" if e["expected"] == PASS else "not_reproduced",
                 evidence_ids=e["evidence_ids"][:1], reason="Checked the actual handoff",
                 diagnosis=dict(issue="The judge misread the result.", correction="Use the observed count."))
            for e in data["errors"]
        ])

    def publish(self):
        for case in self.ctx.collection:
            for judge in case.judge_results:
                for item in judge["results"]:
                    item["status"] = case.expected[item["criterion_id"]]
        save(self.ctx.collection_path, [c.evidence() for c in self.ctx.collection])
        self.labels = self.ctx.collection_path.read_bytes()

    def history(self):
        return json.loads((self.ctx.folder / "refinement.json").read_text())

    def test_unanimous_grades_skip_model_and_publish_every_case(self):
        report = self.run_stage()
        self.assertFalse(self.calls)
        self.assertEqual(self.history()["history"], [])
        self.assertEqual((report["rounds"], report["status"]), (0, "complete"))
        self.assertEqual([c["label"] for c in report["cases"]], [PASS, PASS, FAIL, FAIL])
        self.assertEqual(self.ctx.collection_path.read_bytes(), self.labels)
        self.assertTrue((self.ctx.folder / "final/criteria/checks.py").is_file())
        self.assertEqual(json.loads((self.ctx.folder / "final-verifier.json").read_text()), self.ctx.initial.files)

    def test_precheck_failures_stay_out_of_business_grading_and_repair(self):
        from terminaltaskgenesis.agents.initial_verifier.runner import precheck

        ctx = self.ctx
        path = ctx.folder / "incomplete/artifacts"
        write_files(path, {"out/count": "3"})
        case = submission(ctx, "incomplete", ":", Result(0, ""), path, "original")
        case.precheck = precheck(path, ctx.deliverables)
        ctx.collection += (case,)
        self.publish()
        result = self.run_stage(count="exit 0")
        self.assertTrue(result["accepted"])
        self.assertEqual(result["version"], 1)
        row = result["cases"][-1]
        self.assertEqual(row["precheck"], case.precheck)
        self.assertEqual((row["label"], row["actual_label"]), (FAIL, FAIL))
        self.assertEqual((row["expected"], row["actual"]), ({}, {}))
        self.assertEqual(result["statistics"]["criteria"]["count"]["compared"], 4)
        self.assertEqual(result["statistics"]["overall"]["compared"], 5)
        self.assertEqual([d["phase"] for d in self.calls], ["review", "repair"])
        for call in self.calls:
            for field in ("grades", "submissions"):
                self.assertNotIn(row["solution_id"], {item["solution_id"] for item in call[field]})
        self.assertFalse(any(e["action"] == "grade" and e["solution_id"] == row["solution_id"]
                             for e in ctx.history))
        self.assertEqual(ctx.collection_path.read_bytes(), self.labels)

    def test_wrong_item_with_correct_overall_label_is_a_false_positive(self):
        result = self.run_stage(colors="exit 0")
        self.assertEqual(result["rounds"], 1)
        request, repair = self.calls
        error, = request["errors"]
        self.assertEqual((error["solution_id"], error["criterion_id"], error["error_type"]),
                         ("solution-003", "colors", "false_positive"))
        row = next(c for c in request["grades"] if c["solution_id"] == "solution-003")
        self.assertEqual(row["label"], row["actual_label"])
        self.assertFalse(row["match"])

    def test_false_negative_includes_a_passing_mutation(self):
        self.run_stage(count="exit 1")
        errors = self.calls[0]["errors"]
        self.assertEqual({e["error_type"] for e in errors}, {"false_negative"})
        self.assertIn("solution-002", {e["solution_id"] for e in errors})
        self.assertEqual(self.ctx.grader.files["checks"]["colors"], self.ctx.initial.files["checks"]["colors"])

    def test_multiple_errors_one_patch_with_qualified_evidence(self):
        result = self.run_stage(count="exit 1", colors="exit 0")
        self.assertEqual(result["rounds"], 1)
        request, repair = self.calls
        self.assertEqual({e["error_type"] for e in request["errors"]}, {"false_positive", "false_negative"})
        self.assertEqual([request["phase"], repair["phase"]], ["review", "repair"])
        self.assertEqual(set(repair["requests"]), {"count", "colors"})
        self.assertEqual(len(repair["requests"]["count"]["confirmed"]), 2)
        self.assertEqual(len(repair["requests"]["colors"]["confirmed"]), 1)
        history, = self.history()["history"]
        self.assertEqual(len(history["decisions"]), len(request["errors"]))
        mapping = json.loads((self.ctx.folder / "solution-map.json").read_text())
        for row in request["submissions"]:
            self.assertEqual(set(row), {"solution_id", "solution", "artifacts", "criterion_labels",
                                        "overall_label", "judge_results", "execution_evidence"})
            name = row["solution_id"]
            self.assertIn(mapping[name], {c.name for c in self.ctx.collection})
            for judge in row["judge_results"]:
                replay = judge["replay"]["id"]
                self.assertEqual(replay, f"{name}/judge-{judge['judge_id']}/replay")
                self.assertEqual(judge["results"][0]["evidence_ids"], [replay])
        self.assertNotIn("private/", json.dumps(request))
        self.assertNotIn("valid-edit", json.dumps(request))
        self.assertEqual(self.ctx.collection_path.read_bytes(), self.labels)

    def test_pair_diagnoses_and_failed_candidate_details_survive_local_retry(self):
        def diagnose(data):
            reply = review_decisions(data["errors"])
            for decision in reply["decisions"]:
                decision["diagnosis"] = dict(
                    issue=f"Comparison discards {decision['solution_id']} evidence.",
                    correction="Use the supplied data and accept equivalent numeric representations.",
                )
            return reply

        self.reviews = [diagnose]
        self.edits = [{"count": 'test "$(cat out/count)" = 003'}]
        report = self.run_stage(count="exit 1")
        self.assertEqual(report["errors"], [])
        review, initial, retry = self.calls
        decisions = diagnose(review)["decisions"]
        self.assertEqual(len(decisions), 2)
        for request in (initial, retry):
            group = request["requests"]["count"]
            for finding, entry in zip(decisions, group["confirmed"], strict=True):
                for key in ("solution_id", "diagnosis", "reason", "evidence_ids"):
                    self.assertEqual(entry[key], finding[key])
        rejected, = retry["requests"]["count"]["rejection"]["errors"]
        self.assertEqual(rejected["solution_id"], "solution-001")
        self.assertTrue(rejected["detail"])
        self.assertEqual([d["diagnosis"] for d in self.history()["history"][0]["decisions"]],
                         [d["diagnosis"] for d in decisions])

    def test_new_disputes_are_reviewed_once_and_confirmed_scores_do_not_regress(self):
        self.edits = [{"count": 'test "$(cat out/count)" = 003'}, {"count": "exit 0"}]
        result = self.run_stage(count="exit 0")
        self.assertEqual((result["version"], result["rounds"]), (3, 3))
        rows = self.history()["history"]
        self.assertEqual([h["base_version"] for h in rows], [0, 1, 1])
        self.assertEqual([h["accepted"] for h in rows], [["count"], [], ["count"]])
        self.assertIn("count", rows[1]["rejected"])
        reviews = [item["errors"] for item in self.calls if item["phase"] == "review"]
        self.assertEqual([[e["solution_id"] for e in batch] for batch in reviews],
                         [["solution-003", "solution-004"], ["solution-001"]])
        self.assertEqual(self.calls[-1]["verifier"]["checks"]["count"], rows[0]["patch"]["count"])
        self.assertEqual(len(self.calls[-1]["requests"]["count"]["confirmed"]), 3)
        self.assertNotIn("valid-edit", json.dumps(self.calls))
        for version in range(4):
            events = [e for e in self.ctx.history if e["action"] == "grade" and e["version"] == version
                      and "/candidate-" not in e["evidence_id"]]
            if version == 2:
                self.assertEqual(events, [])  # Rejected. Keep the previous full grades.
                continue
            self.assertCountEqual([e["solution_id"] for e in events], [f"solution-{i:03d}" for i in range(1, 5)])
            if version:
                self.assertTrue((self.ctx.folder / f"v{version}/evaluation.json").is_file())

    def test_past_pass_is_not_a_permanent_constraint_but_current_targets_are(self):
        self.ctx.refinement_rounds = 3
        first = 'test "$(cat out/count)" = 003'
        second = 'test "$(cat out/count)" = 3'
        self.edits = [{"count": second}, {"count": "exit 1"}, {"count": first}]
        result = self.run_stage(count=first)
        a, b, c = self.history()["history"]
        self.assertEqual(a["accepted"], ["count"])
        self.assertEqual(b["rejected"]["count"][0]["solution_id"], "solution-002")
        self.assertEqual(c["accepted"], ["count"])
        self.assertEqual([d["solution_id"] for log in (a, b, c) for d in log["decisions"]],
                         ["solution-001", "solution-002"])
        self.assertEqual(result["version"], 3)
        self.assertEqual([e["solution_id"] for e in result["errors"]], ["solution-001"])
        self.assertEqual(result["cases"][1]["actual_label"], PASS)  # Only a mutation passes.
        self.assertEqual(result["status"], "complete")
        self.assertFalse(result["accepted"])

    def test_fifth_round_new_disagreement_is_preserved_without_sixth_call(self):
        self.edits = [{"count": "exit 2"}] * 4 + [{"count": 'test "$(cat out/count)" = 003'}]
        result = self.run_stage(count="exit 0")
        self.assertTrue(result["complete"])
        self.assertFalse(result["accepted"])  # The only eligible original still fails.
        self.assertEqual((result["version"], result["rounds"]), (5, 5))
        self.assertEqual([d["phase"] for d in self.calls], ["review"] + ["repair"] * 5)
        self.assertEqual(result["errors"][0]["solution_id"], "solution-001")
        self.assertFalse(result["cases"][0]["match"])
        self.assertEqual(result["statistics"]["criteria"]["count"], dict(compared=4, matched=3))
        self.assertEqual(result["label_updates"], [])

    def test_invalid_unrelated_and_ineffective_edits_never_become_the_next_base(self):
        self.edits = [{"colors": "exit 1"}, {"foreign": "exit 0"}, {"count": "exit 2"},
                      {"count": "true"}, {"count": "exit 0"}, {"count": "exit 0"}]
        result = self.run_stage(count="exit 0")
        self.assertEqual((result["rounds"], result["version"]), (5, 0))
        self.assertEqual(len([e for e in self.ctx.history if e["action"] == "invalid_response"]), 2)
        self.assertEqual(self.history()["history"][0]["decision"], "protocol_error")
        self.assertIn("count", self.history()["history"][1]["rejected"])
        self.assertTrue(all(d["verifier"] == self.ctx.initial.files for d in self.calls))
        self.assertTrue(result["accepted"])
        self.assertTrue(result["errors"])

    def test_new_worker_facts_and_rejected_patches_never_reopen_reviewed_pairs(self):
        grade = evaluation.grade

        def observed(ctx, suite, path, name, target, **kwargs):
            scores = grade(ctx, suite, path, name, target, **kwargs)
            workers = [dict(command="first", exit_code=0), dict(command="second", exit_code=1)]
            if suite != ctx.initial:
                workers.reverse()
                if name == "solution-003":
                    workers.append(dict(command="different", exit_code=1))
            kwargs["worker_evidence"]["count"] = dict(workers=workers)
            return scores

        self.edits = [{"count": "true"}, {"count": 'test "$(cat out/count)" != 4'}]
        with patch.object(evaluation, "grade", side_effect=observed):
            result = self.run_stage(count="exit 0")
        review, = [d for d in self.calls if d["phase"] == "review"]
        self.assertEqual(len(review["errors"]), 2)
        self.assertEqual(result["version"], 3)
        self.assertFalse(result["errors"])
        self.assertEqual(result["label_updates"], [])
        self.assertEqual(result["cases"][2]["expected"]["count"], FAIL)
        self.assertEqual(result["cases"][3]["expected"]["count"], FAIL)
        first, second, final = self.history()["history"]
        self.assertEqual([len(r["decisions"]) for r in (first, second, final)], [2, 0, 0])
        self.assertIn("count", first["rejected"])
        self.assertIn("count", second["rejected"])
        self.assertEqual(final["accepted"], ["count"])
        candidate = json.loads((self.ctx.folder / "v1/candidate-1-scores.json").read_text())
        self.assertEqual(candidate["cases"][2]["observations"]["count"]["workers"][-1]["command"], "different")

    def test_partial_rollback_reexecutes_only_the_surviving_combination(self):
        self.ctx.refinement_rounds = 1
        self.edits = [{"colors": "exit 2", "count": self.author.checks["count"]}]
        result = self.run_stage(colors="exit 0", count="exit 0")
        log, = self.history()["history"]
        self.assertEqual(log["accepted"], ["count"])
        self.assertIn("colors", log["rejected"])
        self.assertEqual(self.ctx.grader.files["checks"]["colors"], self.ctx.initial.files["checks"]["colors"])
        self.assertEqual({e["criterion_id"] for e in result["errors"]}, {"colors"})
        self.assertTrue(result["complete"])
        self.assertTrue(all(c["evidence_id"] == "v1/" + c["solution_id"] for c in result["cases"]))
        self.assertEqual(result["cases"], json.loads((self.ctx.folder / "v1/evaluation.json").read_text())["cases"])
        self.assertTrue(all(c["actual"]["colors"] for c in result["cases"]))

    def test_local_private_data_and_cases_are_part_of_the_accepted_version(self):
        def revise(data):
            return fixture_suite({"count": "cmp -s out/count expected || test $(cat out/count) = 003"},
                                 {"count": {"expected": "3\n"}})

        self.edits = [revise]
        result = self.run_stage(count="exit 0")
        self.assertFalse(result["errors"])
        suite = self.ctx.grader
        self.assertEqual(suite.files["checks"]["colors"], self.ctx.initial.files["checks"]["colors"])
        self.assertEqual(suite.files["checks"]["count"]["fixtures"], {"expected": "3\n"})
        self.assertEqual((suite.folder / "fixtures/count/expected").read_text(), "3\n")
        self.assertEqual(json.loads((suite.folder / "cases.json").read_text())["count"],
                         suite.files["checks"]["count"]["cases"])

    def test_merged_score_can_reject_a_single_regression_without_losing_another_fix(self):
        grade = evaluation.grade

        def regress(ctx, suite, path, name, target, **kwargs):
            scores = grade(ctx, suite, path, name, target, **kwargs)
            if suite.folder.name == "suite" and name == "solution-003":
                scores["colors"] = True
            return scores

        self.ctx.refinement_rounds = 1
        with patch.object(evaluation, "grade", side_effect=regress):
            result = self.run_stage(count="exit 0", colors="exit 0")
        log, = self.history()["history"]
        self.assertEqual(log["accepted"], ["count"])
        self.assertEqual(log["rejected"]["colors"][0]["solution_id"], "solution-003")
        self.assertEqual(self.ctx.grader.files["checks"]["colors"], self.ctx.initial.files["checks"]["colors"])
        self.assertTrue(result["complete"])
        self.assertEqual([e["criterion_id"] for e in result["errors"]], ["colors"])

    def test_label_only_reproduction_preserves_sources_without_rescoring(self):
        case = self.ctx.collection[1]
        case.expected["count"] = FAIL
        self.publish()
        self.reviews = [self.change]
        result = self.run_stage()
        self.assertEqual(self.ctx.collection_path.read_bytes(), self.labels)
        self.assertEqual(case.status, FAIL)
        self.assertEqual(self.ctx.candidates[1].status, PASS)
        self.assertEqual(self.ctx.grader.files, self.ctx.initial.files)
        update, = result["label_updates"]
        self.assertEqual((update["old_label"], update["new_label"], update["refinement_round"]), (FAIL, PASS, 1))
        self.assertEqual(len(result["cases"]), 4)
        self.assertEqual(len([e for e in self.ctx.history if e["action"] == "grade"]), 4)
        self.assertEqual([d["phase"] for d in self.calls], ["review"])

    def test_mixed_patch_and_update_keep_unrelated_labels(self):
        self.ctx.collection[3].expected["count"] = PASS
        self.publish()

        def mixed(data):
            one = [e for e in data["errors"] if e["criterion_id"] == "count"]
            reply = self.change(dict(errors=one))
            reply["decisions"].extend(review_decisions([e for e in data["errors"]
                                                           if e["criterion_id"] == "colors"])["decisions"])
            return reply

        self.reviews = [mixed]
        result = self.run_stage(colors="exit 0")
        self.assertEqual(result["rounds"], 1)
        self.assertEqual(result["label_updates"][0]["new_label"], FAIL)
        self.assertEqual(self.ctx.candidates[3].expected, dict(colors=PASS, count=FAIL))

    def test_score_alone_cannot_change_a_label(self):
        def score_only(data):
            reply = self.change(data)
            for row in reply["decisions"]:
                row["evidence_ids"] = [next(
                    e["evidence_id"] for e in data["grades"] if e["solution_id"] == row["solution_id"])]
            return reply

        self.reviews = [score_only]
        result = self.run_stage(count="exit 0")
        self.assertIn("correction", self.calls[1])
        self.assertEqual(result["label_updates"], [])
        self.assertEqual(self.ctx.candidates[3].status, FAIL)

    def test_change_removing_last_correct_original_returns_to_solutions(self):
        self.reviews = [self.change]
        with self.assertRaises(Problem) as error:
            self.run_stage(count="test $(cat out/count) = 003")
        self.assertEqual(error.exception.target, "solutions")

    def test_unknown_does_not_vote_and_indeterminate_after_edit_is_retained(self):
        self.ctx.collection[2].expected["colors"] = UNKNOWN
        self.ctx.collection[1].expected = dict(colors=UNKNOWN, count=FAIL)
        self.publish()
        self.reviews = [self.change]
        result = self.run_stage()
        self.assertEqual(result["cases"][1]["label"], UNKNOWN)
        self.assertEqual(result["cases"][1]["expected"]["colors"], UNKNOWN)
        self.assertEqual(len(self.ctx.collection), 4)
        self.assertEqual(len(self.ctx.candidates), 4)

    def test_experiment_uses_specific_submission_and_qualified_citation(self):
        def run(data):
            error, = data["errors"]
            return dict(run=[dict(solution_id=error["solution_id"], criterion_id="colors",
                                  script='test "$#" -eq 0; cat "$SUBMISSION/out/colors" out/count', reference="sort -u in/queue")])

        self.reviews = [run, run]
        self.run_stage(colors="exit 0")
        first, request, last, repair = self.calls
        self.assertEqual([r["remaining"] for r in (first, request, last)], [2, 1, 0])
        self.assertEqual(repair["experiments"], last["experiments"])
        self.assertEqual(self.history()["experiments"], last["experiments"])
        events = [e for e in self.ctx.history if e["action"] == "experiment"]
        self.assertEqual([e["id"] for e in events], [p["observation"]["id"] for p in last["experiments"]])
        obs, = request["experiments"]
        self.assertEqual(set(obs["observation"]), {"id", "rule", "script", "probe", "reference", "reference_script"})
        self.assertEqual(obs["observation"]["probe"]["output"], "red\n5\n")
        self.assertEqual(obs["observation"]["reference"]["output"], "blue\nred\n")
        self.assertEqual(obs["observation"]["id"], "v1/solution-003/probe-1")
        self.assertIn(obs["observation"]["id"], request["errors"][0]["evidence_ids"])
        self.assertEqual(self.history()["rounds"], 1)

    def test_upstream_blocker_stops_review_without_updating_labels_or_choosing_a_target(self):
        def blocked(data):
            error = next(e for e in data["errors"] if e["criterion_id"] == "colors")
            return dict(blocker=dict(criterion_id="colors", issue="Required source unavailable.",
                                     impact="Cannot establish the expected set.",
                                     evidence_ids=error["evidence_ids"][:1]))

        self.reviews = [blocked]
        with self.assertRaises(Problem) as caught:
            self.run_stage(colors="exit 0")
        self.assertEqual(caught.exception.target, "refinement")
        self.assertFalse(caught.exception.evaluation["accepted"])
        self.assertEqual(caught.exception.evaluation["label_updates"], [])
        self.assertFalse(self.history()["history"])
        event, = [e for e in self.ctx.history if e["action"] == "refinement_blocker"]
        for key, value in blocked(self.calls[0])["blocker"].items():
            self.assertEqual(event[key], value)
        self.assertEqual(len(self.calls), 1)

    def test_repair_blocker_cites_only_evidence_from_the_affected_check(self):
        def blocked(data):
            group = data["requests"]["colors"]
            return dict(blocker=dict(criterion_id="colors", issue="The starter conflicts with the instruction.",
                                     impact="Cannot infer required colors.", evidence_ids=group["confirmed"][0]["evidence_ids"]))

        self.edits = [lambda data: dict(blocker=dict(blocked(data)["blocker"], evidence_ids=["unissued"])),
                      blocked]
        with self.assertRaises(Problem) as caught:
            self.run_stage(colors="exit 0")
        self.assertEqual(caught.exception.target, "refinement")
        self.assertEqual([c["phase"] for c in self.calls], ["review", "repair", "repair"])
        self.assertIn("correction", self.calls[-1])
        self.assertEqual(len(self.history()["history"][0]["decisions"]), 1)
        self.assertEqual(len([e for e in self.ctx.history if e["action"] == "refinement_blocker"]), 1)

    def test_ambiguity_is_routed_to_planning(self):
        self.reviews = [lambda data: dict(needs_planning=[dict(criterion="count", issue="unclear", impact="tie")])]
        with self.assertRaises(Problem) as error:
            self.run_stage(count="exit 0")
        self.assertEqual(error.exception.target, "planning")
        self.assertEqual(self.ctx.history[-1]["action"], "ambiguity")
        self.assertEqual(error.exception.evaluation["status"], "failed")
        before = json.loads((self.ctx.folder / "before.json").read_text())
        self.assertEqual(error.exception.evaluation["cases"], before["cases"])

    def test_checker_fault_is_attributed_and_repaired(self):
        result = self.run_stage(count="exit 2")
        self.assertEqual(result["rounds"], 1)
        self.assertEqual({(e["criterion_id"], e["error_type"]) for e in self.calls[0]["requests"]["count"]["problems"]},
                         {("count", "checker_error")})

    def test_unattributed_checker_failure_is_localized_by_isolated_scoring(self):
        grade = evaluation.grade

        def anonymous(*args, **kwargs):
            try:
                return grade(*args, **kwargs)
            except evaluation.CheckerError as exc:
                exc.rule = None
                raise

        with patch.object(evaluation, "grade", side_effect=anonymous):
            result = self.run_stage(count="exit 2")
        self.assertTrue(result["complete"])
        request, = self.calls
        self.assertEqual(list(request["requests"]), ["count"])
        self.assertEqual(result["label_updates"], [])

    def test_exhausted_execution_error_routes_only_broken_check_without_private_details(self):
        self.ctx.refinement_rounds = 1
        self.edits = [{"count": "exit 2"}]
        with self.assertRaises(Problem) as error:
            self.run_stage(count="echo private-replay >&2; exit 2")
        problem = error.exception
        self.assertEqual(problem.target, "verifier")
        self.assertEqual(problem.criterion_ids, ["count"])
        self.assertIn("count", problem.feedback["issue"])
        self.assertTrue(problem.feedback["correction"])
        self.assertNotIn("private-replay", json.dumps(problem.feedback))
        self.assertNotIn("solution-001", json.dumps(problem.feedback))
        self.assertFalse(problem.evaluation["complete"])
        self.assertEqual(problem.evaluation["label_updates"], [])
        self.assertEqual([call["phase"] for call in self.calls], ["repair"])

    def test_unbuildable_patch_is_repaired_in_place_and_costs_one_round(self):
        def broken(data):
            reply = fixture_suite(self.author.checks, self.author.fixture)
            reply["checks"]["colors"]["check"]["source"] = "return ("
            return reply

        self.edits = [broken]
        result = self.run_stage(colors="exit 0", count="exit 0")
        self.assertEqual(result["rounds"], 2)
        first, second = self.history()["history"]
        self.assertEqual(first["accepted"], ["count"])
        self.assertEqual(list(first["rejected"]), ["colors"])
        self.assertEqual(second["accepted"], ["colors"])
        self.assertEqual(list(self.calls[-1]["requests"]), ["colors"])
        request = self.calls[-1]["requests"]["colors"]
        self.assertEqual(request["rejection"]["candidate"], first["patch"]["colors"])
        self.assertEqual(request["problems"][0]["error_type"], "false_positive")
        self.assertIn("colors", request["rejection"]["errors"][0]["detail"])
        self.assertEqual(json.loads((self.ctx.folder / "v1/evaluation.json").read_text())["version"], 1)

    def test_model_outage_does_not_consume_a_round(self):
        self.reviews = [InfrastructureError("unavailable")]
        with self.assertRaises(InfrastructureError):
            self.run_stage(count="exit 0")
        self.assertEqual(self.history()["rounds"], 0)
        self.assertEqual(self.history()["status"], "infrastructure_error")
        result = EvaluationRefinement().run(self.ctx)
        self.assertEqual(result["rounds"], 1)
        self.assertEqual(len([e for e in self.ctx.history if e["action"] == "compare"]), 1)

    def test_interrupted_repair_keeps_completed_review(self):
        self.edits = [InfrastructureError("transport unavailable")]
        with self.assertRaises(InfrastructureError):
            self.run_stage(count="exit 0")
        self.assertEqual(len(self.history()["active"]["decisions"]), 2)
        result = EvaluationRefinement().run(self.ctx)
        self.assertEqual([d["phase"] for d in self.calls], ["review", "repair", "repair"])
        self.assertEqual(result["rounds"], 1)
        self.assertEqual(result["errors"], [])

    def test_reentry_restores_confirmed_label_without_asking_the_model(self):
        self.ctx.collection[1].expected["count"] = FAIL
        self.publish()
        self.reviews = [self.change]
        first = self.run_stage()
        legal, = first["label_updates"]
        self.assertEqual(legal["new_label"], PASS)
        ctx = self.ctx
        invalid = dict(legal, old_label=PASS, new_label=FAIL, reason="Override to match another score")
        del invalid["event_id"]
        invalid["event_id"] = ctx.event("label_update", **invalid)
        ctx.refinement_history[-1]["label_updates"].append(invalid)
        ctx.candidates[1].expected["count"] = FAIL
        ctx.attempt += 1
        ctx.folder.mkdir()
        self.calls.clear()
        second = EvaluationRefinement().run(ctx)
        self.assertEqual(self.calls, [])
        self.assertEqual(second["label_updates"], [legal])
        self.assertEqual(ctx.candidates[1].expected["count"], PASS)
        self.assertEqual(ctx.collection[1].expected["count"], FAIL)
        restored, = [e for e in ctx.history if e["action"] == "label_restored"]
        self.assertEqual(restored["event_id"], invalid["event_id"])
        self.assertEqual(restored["new_label"], PASS)

    def test_docker_outage_is_not_a_failed_submission(self):
        with patch.object(self.ctx.runtime, "execute", side_effect=RuntimeError("offline")):
            with self.assertRaises(InfrastructureError):
                self.run_stage()
        self.assertEqual(self.history()["rounds"], 0)
        self.assertFalse(self.calls)

    def test_cited_review_can_reopen_a_matching_verifier(self):
        feedback = dict(issue="Check count", correction="Enforce the public condition.")
        self.ctx.feedback = dict(target="refinement", feedback=feedback, criterion_ids=["count"])
        self.edits = [{"count": self.author.checks["count"] + "\n"}]
        self.assertEqual(self.run_stage()["rounds"], 1)
        self.assertEqual(self.calls[0]["requests"]["count"]["problems"][0]["issue"], feedback)

    def test_targeted_reentry_does_not_authorize_other_outstanding_repairs(self):
        self.ctx.refinement_rounds = 1
        self.edits = [{"colors": "true"}]
        first = self.run_stage(colors="exit 0")
        self.assertTrue(first["errors"])
        self.calls.clear()
        self.ctx.attempt += 1
        self.ctx.folder.mkdir()
        self.ctx.feedback = dict(target="refinement", criterion_ids=["count"],
                                 feedback=dict(issue="Check count", correction="Apply the public rule."))
        self.edits = [{"count": self.author.checks["count"] + "\n"}]
        second = EvaluationRefinement().run(self.ctx)
        request, = self.calls
        self.assertEqual(set(request["requests"]), {"count"})
        self.assertEqual(self.ctx.grader.files["checks"]["colors"], self.ctx.initial.files["checks"]["colors"])
        self.assertEqual([e["criterion_id"] for e in second["errors"]], ["colors"])

    def test_missing_final_label_or_changed_handoff_is_an_upstream_failure(self):
        rows = json.loads(self.labels)
        rows[0].pop("label")
        save(self.ctx.collection_path, rows)
        with self.assertRaises(Problem) as error:
            self.run_stage()
        self.assertEqual(error.exception.target, "solutions")
        self.ctx.collection_path.write_bytes(self.labels)
        (self.ctx.collection[1].artifacts / "out/count").unlink()
        with self.assertRaises(Problem) as error:
            EvaluationRefinement().run(self.ctx)
        self.assertEqual(error.exception.target, "solutions")
        self.assertFalse(self.calls)

    def test_pipeline_ends_in_refinement_and_review(self):
        self.assertEqual(STAGES, ("research", "planning", "environment", "verifier",
                                  "solutions", "refinement", "judge"))
        self.assertEqual(tuple(AGENTS), STAGES[:-1])
