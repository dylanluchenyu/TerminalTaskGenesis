"""Independent reviews, evidence lineage and the two-round stage budget."""

import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_pipeline import Author, FixtureRuntime, offline_requests

from terminaltaskgenesis.agents.sol_agent import SolutionAgents
from terminaltaskgenesis.agents.sol_agent.judge import aggregate
from terminaltaskgenesis.harness.core import FAIL, PASS, UNKNOWN, InfrastructureError, Problem
from terminaltaskgenesis.llm.model import Model
from terminaltaskgenesis.pipeline import Pipeline
from terminaltaskgenesis.harness.runtime import Docker, Result
from terminaltaskgenesis.protocols.schemas import InvalidResponse


class SolutionTests(unittest.TestCase):
    def setUp(self):
        offline_requests(self)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "source"
        self.source.write_text("Review the daily queue")
        self.author = Author()
        pipeline = Pipeline(self.root / "run", "Queue", self.author, sources=[self.source],
                            runtime=FixtureRuntime(), solutions=1, mutations_per_criterion=1)
        self.assertEqual(pipeline.run(0, "verifier")["result"], "draft")
        self.ctx = pipeline.ctx
        self.ctx.stage = "solutions"
        self.ctx.model = self.answer
        self.judgments = [PASS] * 3
        self.panels = []
        self.empty = False

    def answer(self, role, prompt, inputs):
        if role == "solution":
            return {"script": self.author.solve, "done": True}
        if role == "solution_judge":
            self.panels.append((prompt, inputs))
            status = self.judgments[inputs["judge_id"] - 1]
            if self.empty and not inputs["artifacts"]:
                status = FAIL
            return {"results": [dict(criterion_id=key, reason="Observation", status=status,
                                     evidence_ids=[] if status == UNKNOWN else ["replay"])
                                for key in self.ctx.rules]}
        if self.empty and role == "mutation":
            return dict(target_criterion_id=inputs["target_criterion_id"],
                        mutations=[dict(edit="rm -rf out", description="Delete all")])
        return self.author(role, prompt, inputs)

    def test_all_unknown_has_no_parent_and_records_discarded_attempts(self):
        self.judgments = [UNKNOWN] * 3
        with self.assertRaisesRegex(Problem, "no_replayable_original"):
            SolutionAgents().run(self.ctx)
        self.assertEqual(self.ctx.collection, ())
        self.assertFalse(any(role == "mutation" for role, _ in self.author.calls))
        discarded = [e for e in self.ctx.history if e["action"] == "submission"]
        self.assertEqual(len(discarded), 2)
        for event in discarded:
            self.assertTrue(event["discarded"])
            record = json.loads((self.ctx.root / event["evidence_path"]).read_text())
            self.assertEqual(record["label"], UNKNOWN)
            self.assertEqual(len(record["judge_results"]), 3)

    def test_one_pass_per_item_is_enough_but_negatives_are_still_required(self):
        self.judgments = [UNKNOWN, PASS, UNKNOWN]
        with self.assertRaisesRegex(Problem, "no_incorrect_submission"):
            SolutionAgents().run(self.ctx)
        self.assertEqual(self.ctx.collection, ())
        retries = [e["retry"] for e in self.ctx.history if e["action"] == "solution_failure"]
        self.assertEqual(retries, [True, False])
        for i in (1, 2):
            cases = json.loads((self.ctx.folder / f"solution-round-{i}.json").read_text())
            self.assertEqual([c["label"] for c in cases], [PASS] * 3)
            self.assertEqual([c["origin"] for c in cases], ["original", "mutation", "mutation"])
        self.assertEqual(sum(role == "verifier" for role, _ in self.author.calls), 1)

    def test_one_judge_blocks_parent_despite_two_passes(self):
        self.judgments = [PASS, PASS, FAIL]
        with self.assertRaisesRegex(Problem, "no_replayable_original"):
            SolutionAgents().run(self.ctx)
        self.assertEqual(len(self.panels), 6)
        self.assertFalse(any(role == "mutation" for role, _ in self.author.calls))
        self.assertEqual(self.ctx.candidates[0].expected, {"colors": FAIL, "count": FAIL})

    def test_failed_replay_prevents_passing_original_becoming_parent(self):
        from terminaltaskgenesis.agents.sol_agent.evidence import replay

        def failed(ctx, case, image, scope):
            result, directory = replay(ctx, case, image, scope)
            result["exit_code"] = 1
            return result, directory

        with patch("terminaltaskgenesis.agents.sol_agent.judge.replay", failed):
            with self.assertRaisesRegex(Problem, "no_replayable_original"):
                SolutionAgents().run(self.ctx)
        self.assertFalse(any(role == "mutation" for role, _ in self.author.calls))

    def test_empty_failing_handoff_is_kept_and_every_panel_is_blind(self):
        self.empty = True
        SolutionAgents().run(self.ctx)
        self.assertEqual([c.status for c in self.ctx.collection], [PASS, FAIL, FAIL])
        self.assertEqual(len(self.panels), 9)
        self.assertEqual(len({prompt for prompt, _ in self.panels}), 1)
        for _, inputs in self.panels:
            self.assertEqual(set(inputs), {
                "task_instruction", "files", "directories", "base_image", "install",
                "script", "exit_code", "output", "artifacts", "replay",
                "experiments", "remaining", "judge_id",
            })
        self.assertEqual({e["role"] for e in self.ctx.history
                          if e["action"] == "request" and e["stage"] == "solutions"},
                         {"solution", "solution_judge", "mutation"})

    def test_partial_unknown_discards_only_the_inconclusive_mutation(self):
        def mixed(role, prompt, inputs):
            if role != "solution_judge" or inputs["script"] == self.author.solve:
                return self.answer(role, prompt, inputs)
            rows = self.answer(role, prompt, inputs)["results"]
            rows[1].update(status=UNKNOWN, evidence_ids=[])
            if "noise" in inputs["artifacts"]["out/colors"]["preview"] and inputs["judge_id"] == 3:
                rows[0].update(status=FAIL)
            return {"results": rows}

        self.ctx.model = mixed
        SolutionAgents().run(self.ctx)
        original, mutation = self.ctx.collection
        self.assertEqual(self.ctx.candidates, [original, mutation])
        self.assertEqual(mutation.expected, {"colors": FAIL, "count": UNKNOWN})
        self.assertEqual(mutation.status, FAIL)
        discarded, = [e for e in self.ctx.history if e["action"] == "submission" and e["discarded"]]
        self.assertEqual(discarded["criterion_labels"], {"colors": PASS, "count": UNKNOWN})
        self.assertTrue((self.ctx.root / discarded["evidence_path"]).is_file())
        self.assertNotIn(discarded["solution_id"], {c.name for c in self.ctx.collection})

    def test_archived_panel_rejects_incomplete_seats_and_unissued_evidence(self):
        self.empty = True
        SolutionAgents().run(self.ctx)
        case = self.ctx.collection[0]
        rows = case.evidence()["judge_results"]
        self.assertEqual(aggregate(list(reversed(rows)), self.ctx.rules), case.expected)
        for incomplete in (rows[:2], [rows[0], rows[1], rows[1]]):
            with self.assertRaises(Problem):
                aggregate(incomplete, self.ctx.rules)
        rows[0]["results"][0].update(status=FAIL, evidence_ids=["probe-99"])
        with self.assertRaises(ValueError):
            aggregate(rows, self.ctx.rules)

    def test_infrastructure_error_never_becomes_a_label(self):
        def interrupted(role, prompt, inputs):
            if role == "solution_judge" and inputs["judge_id"] == 2:
                raise InfrastructureError("judge offline")
            return self.answer(role, prompt, inputs)

        self.ctx.model = interrupted
        with self.assertRaisesRegex(InfrastructureError, "judge offline"):
            SolutionAgents().run(self.ctx)
        self.assertFalse(self.ctx.collection)
        self.assertFalse(self.ctx.candidates[0].expected)
        self.assertFalse(any(e["action"] == "submission" for e in self.ctx.history))

    def test_invented_evidence_and_duplicate_result_ids_require_correction(self):
        def broken(role, prompt, inputs):
            answer = self.answer(role, prompt, inputs)
            if role == "solution_judge":
                first = answer["results"][0]
                if inputs["judge_id"] == 1:
                    answer["results"][1] = first
                else:
                    first.update(status=FAIL, evidence_ids=["unissued"])
            return answer

        self.ctx.model = broken
        with self.assertRaises(InvalidResponse):
            SolutionAgents().run(self.ctx)
        self.assertFalse(self.ctx.collection)
        self.assertEqual(len(list(self.ctx.folder.glob("rejected-*.json"))), 6)

    def test_invalid_scripts_and_non_boolean_done_cannot_execute(self):
        from terminaltaskgenesis.agents.sol_agent.generation import attempt

        for script, done in [(" \n", True), (None, True), ("echo x\0", True), (":", 1), (":", "true")]:
            with self.subTest(script=script, done=done), patch.object(self.ctx.runtime, "execute") as execute:
                self.ctx.model = lambda *_: {"script": script, "done": done}
                with self.assertRaises(InvalidResponse):
                    attempt(self.ctx, "invalid")
                execute.assert_not_called()

    def test_bad_mutations_do_not_execute(self):
        def broken(role, prompt, inputs):
            if role == "mutation":
                return {"target_criterion_id": inputs["target_criterion_id"],
                        "mutations": [dict(edit="echo x", description="change")] * 2}
            return self.answer(role, prompt, inputs)

        self.ctx.model = broken
        self.ctx.mutations_per_criterion = 2
        with self.assertRaises(InvalidResponse):
            SolutionAgents().run(self.ctx)
        self.assertFalse(any(e.get("role") == "mutation_execution" for e in self.ctx.history))

    def test_only_colliding_edits_get_new_execution(self):
        self.ctx.mutations_per_criterion = 2
        repairs = []

        def identical_artifacts(role, prompt, inputs):
            if role == "mutation":
                answer = self.author(role, prompt, inputs)
                if "correction" in inputs:
                    repairs.append(inputs["correction"]["error"]["actual"])
                elif inputs["target_criterion_id"] == "colors":
                    answer["mutations"][1]["edit"] = answer["mutations"][0]["edit"] + "  "
                    answer["mutations"][1]["edit"] += "\n:"
                return answer
            if role == "solution_judge":
                return self.author(role, prompt, inputs)
            return self.answer(role, prompt, inputs)

        self.ctx.model = identical_artifacts
        SolutionAgents().run(self.ctx)
        self.assertEqual(repairs, [[1]])
        first, second = [c for c in self.ctx.collection if c.rule == "colors"]
        self.assertFalse(first.same_outputs(second))
        self.assertEqual(len(self.ctx.collection), 5)
        self.assertEqual(sum(e["action"] == "mutation" for e in self.ctx.history), 5)
        for case in self.ctx.collection:
            saved = case.evidence()
            for judge in saved["judge_results"]:
                self.assertIn(f"{judge['scope']}/replay", saved["evidence_ids"])
                for experiment in judge["experiments"]:
                    self.assertIn(f"{judge['scope']}/{experiment['id']}", saved["evidence_ids"])

    def test_docker_probe_setup_failure_is_infrastructure(self):
        def cli(command, *args, **kwargs):
            if command == "cp" and args[0] != "-a":
                raise InfrastructureError("Missing workspace marker")
            return Result(0, "1" if command == "inspect" else "")

        with patch.object(Docker, "cli", side_effect=cli), self.assertRaises(InfrastructureError):
            Docker().execute("image", "false", outputs=["file"], experiment=self.root)

    def test_docker_copies_submission_outside_pristine_workspace(self):
        docker = Docker()
        with patch.object(docker, "cli", return_value=Result(0, "0")) as cli:
            docker.execute("public-image", 'cat "$SUBMISSION/file"', experiment=self.root)
        create, copy, start, inspect, cleanup = [c.args for c in cli.call_args_list]
        name = create[create.index("--name") + 1]
        self.assertIn("--network=none", create)
        self.assertIn("--workdir=/app", create)
        self.assertIn(f"SUBMISSION=/{name}", create)
        self.assertIn("public-image", create)
        self.assertEqual(copy, ("cp", "-a", "-", f"{name}:/"))
        self.assertEqual(start, ("start", "-a", name))
        self.assertEqual(inspect[-1], name)
        self.assertEqual(cleanup, ("rm", "-fv", name))

    def test_docker_transfer_preserves_private_mode_under_container_ownership(self):
        import tarfile

        self.source.chmod(0o600)
        original = self.source.stat()
        for dest in ("app", "experiment"):
            def inspect(*args, stdin):
                with tarfile.open(fileobj=stdin, mode="r") as archive:
                    item = archive.getmember(f"{dest}/{self.source.name}")
                    self.assertEqual((item.uid, item.gid, item.mode & 0o777), (0, 0, 0o600))
                    self.assertEqual(archive.extractfile(item).read(), self.source.read_bytes())

            with patch.object(Docker, "cli", side_effect=inspect):
                Docker().upload("container", self.root, dest)
        self.assertEqual(self.source.stat().st_mode, original.st_mode)

    def test_three_seats_default_to_auditor(self):
        model = Model("writer", "reader", "http://localhost:4040/v1")
        self.assertEqual(model.judge_models, ("reader",) * 3)
        with self.assertRaises(ValueError):
            Model("writer", "reader", "http://localhost:4040/v1", judge_models=["a", "b"])


class DockerOutputTests(unittest.TestCase):
    def output(self, data, *, probe=True):
        run = subprocess.run

        def emit(args, **kwargs):
            if args[1] != "start":
                return subprocess.CompletedProcess(args, 0, b"0")
            source = f"import sys; sys.stdout.buffer.write({data!r})"
            return run([sys.executable, "-B", "-c", source], **kwargs)

        with patch("subprocess.run", emit), patch("shutil.which", return_value="docker"):
            with patch.object(Docker, "upload"):
                experiment = "artifacts" if probe else None
                return Docker().execute("fixture", ":", experiment=experiment).output

    def test_cli_preserves_literal_line_endings(self):
        text = "TTG_VALUE\nα\r\nβ\rγ\n"
        self.assertEqual(self.output(text.encode()), text)

    def test_invalid_utf8_cannot_match_a_literal_replacement_character(self):
        self.assertEqual(self.output("�".encode()), "�")
        with self.assertRaisesRegex(RuntimeError, "invalid UTF-8"):
            self.output(b"TTG_VALUE\n\xff")
        self.assertEqual(self.output(b"log:\xff", probe=False), "log:�")
