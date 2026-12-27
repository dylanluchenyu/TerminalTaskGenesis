"""Continuous refinement with real shell fixtures and frozen source evidence."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_pipeline import Author, FixtureRuntime, fixture_suite, offline_requests, verifier_repair
from terminaltaskgenesis.agents.evaluation_refinement import EvaluationRefinement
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
        spec = fixture_suite({**self.author.checks, **initial}, self.author.fixture, self.author.artifacts)
        ctx.initial = ctx.grader = compile_suite(ctx, spec, "initial")
        return EvaluationRefinement().run(ctx)

    def respond(self, role, prompt, data):
        self.assertEqual(role, "refinement")
        self.calls.append(data)
        if not self.edits:
            return self.author(role, prompt, data)
        edit = self.edits.pop(0)
        if isinstance(edit, Exception):
            raise edit
        if callable(edit):
            return edit(data)
        checks = {k: dict(type="custom", source=v) for k, v in edit.items()}
        return verifier_repair(checks, data["errors"])

    def change(self, data):
        decisions, changes = [], []
        for e in data["errors"]:
            ids = dict(solution_id=e["solution_id"], criterion_id=e["criterion_id"])
            changes.append(dict(**ids, new_label=e["actual"]))
            decisions.append(dict(**ids, outcome="reproduced" if e["expected"] == PASS else "not_reproduced",
                                  evidence_ids=e["evidence_ids"][1:], reason="Checked the actual handoff"))
        return dict(label_updates=changes, decisions=decisions)

    def publish(self):
        save(self.ctx.collection_path, [c.evidence() for c in self.ctx.collection])
        self.labels = self.ctx.collection_path.read_bytes()

    def history(self):
        return json.loads((self.ctx.folder / "refinement.json").read_text())

    def test_unanimous_grades_skip_model_and_publish_every_case(self):
        report = self.run_stage()
        self.assertFalse(self.calls)
        self.assertEqual(self.history()["history"], [])
        self.assertEqual((report["rounds"], report["status"]), (0, "matched"))
        self.assertEqual([c["label"] for c in report["cases"]], [PASS, PASS, FAIL, FAIL])
        self.assertEqual(self.ctx.collection_path.read_bytes(), self.labels)
        self.assertTrue((self.ctx.folder / "final/criteria/checks.py").is_file())
        self.assertEqual(json.loads((self.ctx.folder / "final-verifier.json").read_text()), self.ctx.initial.files)

    def test_wrong_item_with_correct_overall_label_is_a_false_positive(self):
        result = self.run_stage(colors="exit 0")
        self.assertEqual(result["rounds"], 1)
        request, = self.calls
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
        request, = self.calls
        self.assertEqual({e["error_type"] for e in request["errors"]}, {"false_positive", "false_negative"})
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

    def test_continuous_versions_rescore_after_new_disagreements(self):
        self.edits = [{"colors": self.author.checks["colors"]},
                      {"count": 'test "$(cat out/count)" = 003'},
                      {"count": self.author.checks["count"]}]
        result = self.run_stage(colors="exit 0", count="exit 0")
        self.assertEqual((result["version"], result["rounds"]), (3, 3))
        rows = self.history()["history"]
        self.assertEqual([h["base_version"] for h in rows], [0, 1, 2])
        self.assertTrue(all(h["decision"] == "advanced" for h in rows))
        self.assertNotEqual(self.calls[1]["verifier"], self.calls[2]["verifier"])
        self.assertEqual(self.calls[2]["verifier"]["checks"]["count"], rows[1]["patch"]["checks"]["count"])
        self.assertNotIn("valid-edit", json.dumps(self.calls))
        for version in range(4):
            events = [e for e in self.ctx.history if e["action"] == "grade" and e["version"] == version]
            self.assertCountEqual([e["solution_id"] for e in events], [f"solution-{i:03d}" for i in range(1, 5)])
            if version:
                self.assertTrue((self.ctx.folder / f"v{version}/evaluation.json").is_file())

    def test_new_overall_failure_is_carried_into_the_next_round(self):
        self.edits = [{"colors": self.author.checks["colors"]}]
        self.ctx.refinement_rounds = 1
        with self.assertRaises(Problem):
            self.run_stage(colors="exit 1", count="exit 0")
        row, = self.history()["history"]
        self.assertEqual(row["decision"], "advanced")
        self.assertLess(len(row["errors_after"]), len(row["errors_before"]))
        self.assertIn("solution-004", [e["solution_id"] for e in row["errors_after"]])

    def test_invalid_unrelated_and_ineffective_edits_exhaust_exactly_five_attempts(self):
        self.edits = [{"colors": "exit 1"}, {"foreign": "exit 0"}, {"count": "exit 2"},
                      {"count": "true"}, {"count": "exit 0"}]
        with self.assertRaises(Problem) as error:
            self.run_stage(count="exit 0")
        self.assertEqual(error.exception.target, "refinement")
        self.assertEqual(error.exception.evaluation["status"], "failed")
        self.assertEqual(self.history()["status"], "failed")
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(len([e for e in self.ctx.history if e["action"] == "invalid_response"]), 2)
        self.assertEqual(self.history()["history"][2]["errors_after"][0]["error_type"], "checker_error")
        self.assertEqual(self.calls[3]["verifier"]["checks"]["count"]["source"], "exit 2")
        self.assertEqual(self.history()["version"], 5)
        self.assertFalse((self.ctx.folder / "final").exists())

    def test_label_only_reproduction_preserves_sources_and_rescores_everyone(self):
        case = self.ctx.collection[1]
        case.expected["count"] = FAIL
        self.publish()
        self.edits = [self.change]
        result = self.run_stage()
        self.assertEqual(self.ctx.collection_path.read_bytes(), self.labels)
        self.assertEqual(case.status, FAIL)
        self.assertEqual(self.ctx.candidates[1].status, PASS)
        self.assertEqual(self.ctx.grader.files, self.ctx.initial.files)
        update, = result["label_updates"]
        self.assertEqual((update["old_label"], update["new_label"], update["refinement_round"]), (FAIL, PASS, 1))
        self.assertEqual(len(result["cases"]), 4)
        self.assertEqual(len([e for e in self.ctx.history if e["action"] == "grade"]), 8)

    def test_mixed_patch_and_update_keep_unrelated_labels(self):
        self.ctx.collection[3].expected["count"] = PASS
        self.publish()

        def mixed(data):
            one = [e for e in data["errors"] if e["criterion_id"] == "count"]
            reply = self.change(dict(errors=one))
            reply["verifier_patch"] = dict(checks=dict(colors=dict(type="custom", source=self.author.checks["colors"])))
            reply["decisions"].extend(verifier_repair({}, [e for e in data["errors"]
                                                           if e["criterion_id"] == "colors"])["decisions"])
            return reply

        self.edits = [mixed]
        result = self.run_stage(colors="exit 0")
        self.assertEqual(result["rounds"], 1)
        self.assertEqual(result["label_updates"][0]["new_label"], FAIL)
        self.assertEqual(self.ctx.candidates[3].expected, dict(colors=PASS, count=FAIL))

    def test_score_alone_cannot_change_a_label(self):
        def score_only(data):
            reply = self.change(data)
            for row in reply["decisions"]:
                row["evidence_ids"] = [next(
                    e["evidence_ids"][0] for e in data["errors"] if e["solution_id"] == row["solution_id"])]
            return reply

        self.edits = [score_only]
        self.run_stage(count="exit 0")
        self.assertEqual(self.history()["history"][0]["decision"], "invalid")
        self.assertEqual(self.ctx.candidates[3].status, FAIL)

    def test_change_removing_last_correct_original_returns_to_solutions(self):
        self.edits = [self.change]
        with self.assertRaises(Problem) as error:
            self.run_stage(count="test $(cat out/count) = 003")
        self.assertEqual(error.exception.target, "solutions")

    def test_unknown_does_not_vote_and_indeterminate_after_edit_is_discarded(self):
        self.ctx.collection[2].expected["colors"] = UNKNOWN
        self.ctx.collection[1].expected = dict(colors=UNKNOWN, count=FAIL)
        self.publish()
        self.edits = [self.change]
        result = self.run_stage()
        self.assertEqual(result["discarded"], ["solution-002"])
        self.assertEqual(result["cases"][1]["expected"]["colors"], UNKNOWN)
        self.assertEqual(len(self.ctx.collection), 4)
        self.assertEqual(len(self.ctx.candidates), 3)

    def test_experiment_uses_specific_submission_and_qualified_citation(self):
        def run(data):
            error, = data["errors"]
            return dict(run=[dict(solution_id=error["solution_id"], criterion_id="colors",
                                  script='cat "$1"', reference="sort -u in/queue")])

        self.edits = [run]
        self.run_stage(colors="exit 0")
        request = self.calls[1]
        obs, = request["experiments"]
        self.assertEqual(obs["observation"]["probe"]["output"], "red\n")
        self.assertEqual(obs["observation"]["reference"]["output"], "blue\nred\n")
        self.assertEqual(obs["observation"]["id"], "v1/solution-003/probe-1")
        self.assertIn(obs["observation"]["id"], request["errors"][0]["evidence_ids"])
        self.assertEqual(self.history()["rounds"], 1)

    def test_ambiguity_is_routed_to_planning(self):
        self.edits = [lambda data: dict(needs_planning=[dict(criterion="count", issue="unclear", impact="tie")])]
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
        self.assertEqual({(e["criterion_id"], e["error_type"]) for e in self.calls[0]["errors"]},
                         {("count", "checker_error")})

    def test_unbuildable_patch_is_repaired_in_place_and_costs_one_round(self):
        self.edits = [{"colors": "return ("}]

        def build(ctx, spec, label):
            if label == "v1/suite":
                raise Problem("refinement", "colors line 1: unclosed parenthesis")
            return compile_suite(ctx, spec, label)

        with patch("terminaltaskgenesis.agents.evaluation_refinement.compile_suite", side_effect=build):
            result = self.run_stage(colors="exit 0")
        self.assertEqual(result["rounds"], 2)
        self.assertEqual(self.calls[1]["verifier"]["checks"]["colors"]["source"], "return (")
        self.assertIn("colors line 1", self.calls[1]["previous_refinements"][0]["reason"])
        self.assertFalse((self.ctx.folder / "v1/evaluation.json").exists())

    def test_model_outage_does_not_consume_a_round(self):
        self.edits = [InfrastructureError("unavailable")]
        with self.assertRaises(InfrastructureError):
            self.run_stage(count="exit 0")
        self.assertEqual(self.history()["rounds"], 0)
        self.assertEqual(self.history()["status"], "infrastructure_error")

    def test_docker_outage_is_not_a_failed_submission(self):
        with patch.object(self.ctx.runtime, "execute", side_effect=RuntimeError("offline")):
            with self.assertRaises(InfrastructureError):
                self.run_stage()
        self.assertEqual(self.history()["rounds"], 0)
        self.assertFalse(self.calls)

    def test_cited_review_can_reopen_a_matching_verifier(self):
        feedback = dict(issue="Check count", correction="Enforce the public condition.")
        self.ctx.feedback = dict(target="refinement", feedback=feedback)
        self.edits = [{"count": self.author.checks["count"] + "\n"}]
        self.assertEqual(self.run_stage()["rounds"], 1)
        self.assertEqual(self.calls[0]["errors"][0]["issue"], feedback)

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
