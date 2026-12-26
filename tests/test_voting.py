"""Exercise both voting rounds with actual executions and scripted independent reviewers."""

import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from test_evidence import Bound
from test_pipeline import Author, FixtureRuntime, offline_requests, ShellFix

from terminaltaskgenesis.agents.prompts import SOLUTION_JUDGE
from terminaltaskgenesis.agents.voting import tally
from terminaltaskgenesis.core import FAIL, PASS, UNKNOWN, digest, verdict
from terminaltaskgenesis.model import Model
from terminaltaskgenesis.pipeline import Pipeline
from terminaltaskgenesis.runtime import Docker, Result


class VotingTests(unittest.TestCase):
    def setUp(self):
        offline_requests(self)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "source"
        self.source.write_text("Review the daily queue")
        self.author = Bound()

    def generate(self, reviewer, until=None, on_run=None):
        def model(role, prompt, inputs):
            answer = self.author(role, prompt, inputs)
            if role == "solution_judge" and "run" in answer and on_run:
                return on_run(inputs, answer)
            if role == "solution_judge" and "rules" in answer:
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
        self.assertEqual(len(votes), 2 + 1 + 1 + 3 + 1)
        self.assertEqual(
            [e["status"] for e in votes],
            [PASS, PASS, FAIL, FAIL, PASS, PASS, FAIL, FAIL],
        )
        for vote in votes:
            self.assertEqual([b["judge_id"] for b in vote["ballots"]], [1, 2, 3])
            self.assertEqual(sum(b["status"] == vote["status"] for b in vote["ballots"]), 2)
            reruns = [
                e
                for e in events
                if e["action"] == "command"
                and e["label"].startswith(f"judge/{vote['name']}/")
                and e["label"].endswith("/replay")
            ]
            self.assertEqual(len(reruns), 3)
            self.assertEqual(len({b["replay_dir"] for b in vote["ballots"]}), 3)
            for ballot in vote["ballots"]:
                path = self.ctx.root / ballot["replay_dir"]
                self.assertEqual(digest(path), ballot["replay"]["outputs"])
                self.assertTrue(path.is_dir())
                original = path.parents[1] / "solve.sh"
                self.assertEqual([e["command"] for e in reruns], [original.read_text()] * 3)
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
        first_edit = next(v["seq"] for v in votes if v["name"].startswith("dev-"))
        self.assertLess(max(e["seq"] for e in actions if e["label"].startswith("dev-")), first_edit)
        requests = [i for k, i in self.author.calls if k == "solution_judge"]
        self.assertEqual(len(requests), 48)
        first = next(r for r in requests if r["script"] == self.author.solve)
        self.assertEqual(first["artifacts"]["delay.txt"]["preview"], "10\n")
        self.assertEqual({p for k, p in self.author.prompts if k == "solution_judge"}, {SOLUTION_JUDGE})
        for request in requests:
            self.assertEqual(
                set(request),
                {
                    "instruction",
                    "files",
                    "dependencies",
                    "base_image",
                    "judge_id",
                    "replay",
                    "experiments",
                    "remaining",
                    "script",
                    "artifacts",
                    "exit_code",
                    "output",
                },
            )
            self.assertEqual(set(request["replay"]), {"exit_code", "output", "outputs"})
            for record in request["experiments"]:
                self.assertIn(f"# judge {request['judge_id']}", record["script"])
                self.assertNotIn("status", record)
                self.assertNotIn("reason", record)
            self.assertNotIn("Private method", json.dumps(request))
        repair = next(i for k, i in self.author.calls if k == "refinement")
        self.assertEqual(set(repair["correct"]), {"trial-0-1", "trial-0-2"})
        self.assertEqual(set(repair["incorrect"]), {"dev-0-mutation-delay"})
        self.assertEqual([c["name"] for c in repair["controls"]], ["nop"])
        self.assertNotIn("held-", json.dumps(repair))
        self.assertEqual(self.ctx.holdout[0].parent, "trial-0-2")

    def test_every_judge_covers_the_entire_solution_in_both_rounds(self):
        self.author = Author()
        result = self.generate(lambda inputs, answer: answer, "solutions")
        self.assertEqual(result["result"], "draft", result)
        self.assertEqual(len(self.ctx.rules), 2)
        for case in self.ctx.candidates:
            for ballot in case.vote["ballots"]:
                self.assertEqual(ballot["labels"], case.expected)
                self.assertEqual(set(ballot["evidence"]), set(self.ctx.rules))
                self.assertEqual(ballot["replay"]["outputs"], case.outputs)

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

    def test_experiments_see_private_copies_and_only_their_own_results(self):
        def design(inputs, answer):
            probes = ['cat "$1"', "awk '{print $1}' \"$1\"", 'sed -n 1p "$1"']
            script = probes[inputs["judge_id"] - 1]
            # The write is confined to this experiment and must not affect any repeat or grading.
            return {"run": {"delay": {"script": 'test -f "$1"\n' + script + '\necho 500 > "$1"'}}}

        result = self.generate(lambda inputs, answer: answer, "solutions", on_run=design)
        self.assertEqual(result["result"], "draft", result)
        candidate = self.ctx.candidates[0]
        self.assertEqual((candidate.artifacts / "delay.txt").read_text(), "10\n")
        records = [b["experiments"][0] for b in candidate.vote["ballots"]]
        self.assertEqual(len({r["script"] for r in records}), 3)
        for record in records:
            self.assertEqual(record["probe"]["output"], "10")
            self.assertEqual(record["probe"], record["repeat"])
            self.assertNotEqual(record["control"]["exit_code"], 0)
        for role, request in self.author.calls:
            if role == "solution_judge" and request["experiments"]:
                self.assertEqual(len(request["experiments"]), 1)
                self.assertEqual(
                    request["experiments"][0]["script"], records[request["judge_id"] - 1]["script"]
                )

    def check_uppercase(self, sample, *, report=True, runtime=None, until="solutions"):
        task = ShellFix()
        # This solution handles common examples but leaves q unchanged.
        task.wrong = """echo 'echo "$1" | tr a-pr-z A-PR-Z' > scripts/title.sh"""
        task.checks = {"upper": task.initial["upper"] + ' && test "$(sh scripts/title.sh quiz)" = QUIZ'}

        def model(role, prompt, inputs):
            answer = task(role, prompt, inputs)
            if role != "solution_judge" or inputs["script"] != task.wrong:
                return answer
            if "confirm_rule" in inputs:
                self.assertEqual(inputs["confirm_rule"], "upper")
                self.assertNotEqual(inputs["judge_id"], 1)
                self.assertTrue({"ballots", "claims", "reasons", "verifier", "plan"}.isdisjoint(inputs))
                answer["rules"]["upper"]["in_scope"] = sample.isalpha()
            elif inputs["judge_id"] == 1:
                if "run" in answer:
                    answer["run"]["upper"] = dict(
                        script=f'sh "$1" {sample}', reference=f"echo {sample} | tr a-z A-Z"
                    )
                elif report:
                    answer["rules"]["upper"]["counterexample"] = True
            return answer

        pipeline = Pipeline(
            self.root / "run", "Labels", model, sources=[self.source], runtime=runtime or FixtureRuntime()
        )
        result = pipeline.run(0, until)
        self.ctx = pipeline.ctx
        self.author = task
        return result, self.ctx.candidates[2].vote

    def test_confirmed_counterexample_overrides_two_passes_and_reaches_refinement(self):
        result, vote = self.check_uppercase("quiz", until=None)
        self.assertEqual(result["result"], "accepted", result)
        self.assertEqual([b["status"] for b in vote["ballots"]], [FAIL, PASS, PASS])
        self.assertEqual(vote["rules"], {"upper": FAIL})
        self.assertEqual(vote["status"], FAIL)
        (check,) = vote["counterexamples"]
        self.assertEqual(check["rerun"]["probe"]["output"], "qUIZ")
        self.assertEqual(check["rerun"]["reference"]["output"], "QUIZ")
        self.assertEqual(check["rerun"]["first_difference"], 0)
        self.assertEqual(check["status"], FAIL)
        repair = next(i for role, i in self.author.calls if role == "refinement")
        case = next(s for s in repair["submissions"] if s["name"] == "trial-0-3")
        self.assertEqual(case["vote"]["counterexamples"], [check])
        self.assertIn("trial-0-3", repair["diagnosis"]["false_positives"])

    def test_ordinary_dissent_keeps_the_majority(self):
        _, vote = self.check_uppercase("quiz", report=False)
        self.assertEqual([b["status"] for b in vote["ballots"]], [FAIL, PASS, PASS])
        self.assertEqual(vote["status"], PASS)
        self.assertFalse(vote["counterexamples"])

    def test_out_of_scope_counterexample_remains_unknown(self):
        _, vote = self.check_uppercase("q1")
        self.assertEqual(vote["rules"], {"upper": UNKNOWN})
        self.assertEqual(vote["status"], UNKNOWN)
        self.assertFalse(vote["counterexamples"][0]["finding"]["in_scope"])

    def test_non_reproducible_counterexample_remains_unknown(self):
        class ChangedReading(FixtureRuntime):
            def execute(self, image, script, **kwargs):
                folder = kwargs.get("experiment")
                if folder and folder.parent.name == "step-1" and 'sh "$1" quiz' in script:
                    script = 'printf "TTG_VALUE\\nQUIZ\\n"'
                return super().execute(image, script, **kwargs)

        _, vote = self.check_uppercase("quiz", runtime=ChangedReading())
        self.assertEqual(vote["status"], UNKNOWN)
        self.assertIn("did not reproduce", vote["counterexamples"][0]["error"])
        self.assertFalse(any("confirm_rule" in i for role, i in self.author.calls))

    def test_counterexample_without_executable_support_cannot_override_to_fail(self):
        def flag(inputs, answer):
            if inputs["judge_id"] == 1:
                answer["rules"]["delay"].update(status=FAIL, counterexample=True)
            return answer

        self.generate(flag)
        vote = self.ctx.candidates[0].vote
        self.assertEqual(vote["status"], UNKNOWN)
        self.assertEqual(vote["counterexamples"][0]["status"], UNKNOWN)
        self.assertFalse(any("confirm_rule" in i for role, i in self.author.calls))

    def test_confirmed_violation_settles_verdict_without_filling_in_other_rules(self):
        ballots = [dict(labels={"a": PASS, "b": UNKNOWN}, status=UNKNOWN)] * 3
        vote = tally(ballots, ["a", "b"], [{"rule": "a", "status": FAIL}])
        self.assertEqual(vote["status"], FAIL)
        self.assertEqual(vote["rules"], {"a": FAIL, "b": UNKNOWN})
        self.assertEqual(vote["disputed"], ["b"])

    def test_unexecuted_and_invented_evidence_cannot_receive_votes(self):
        def skip(inputs, answer):
            if inputs["judge_id"] == 1:
                return {"rules": {"delay": {"status": PASS, "reason": "looks fine", "experiment": 1}}}
            return answer

        def forge(inputs, answer):
            if inputs["judge_id"] == 2:
                answer["rules"]["delay"]["experiment"] = 99
            return answer

        result = self.generate(forge, on_run=skip)
        self.assertEqual(result["history"][0]["target"], "solutions")
        ballots = next(e["ballots"] for e in self.ctx.history if e["action"] == "vote")
        self.assertEqual([b["status"] for b in ballots], [UNKNOWN, UNKNOWN, PASS])
        self.assertEqual([len(b["experiments"]) for b in ballots], [0, 1, 1])

    def test_tool_round_limit_stops_unfinished_judges(self):
        def repeat(inputs, answer):
            return {"run": {"delay": {"script": 'cat "$1"'}}}

        result = self.generate(repeat)
        self.assertEqual(result["history"][0]["target"], "solutions")
        ballots = next(e["ballots"] for e in self.ctx.history if e["action"] == "vote")
        for b in ballots:
            self.assertEqual(len(b["experiments"]), 3)
            self.assertIn("budget", b["error"])
            self.assertEqual(b["status"], UNKNOWN)

    def test_specification_question_is_not_outvoted(self):
        question = "Does the limit apply to each job or their average?"

        def clarify(inputs, answer):
            return {"needs_planning": question} if inputs["judge_id"] == 3 else answer

        result = self.generate(clarify)
        self.assertEqual(result["history"][0]["target"], "planning")
        self.assertIn(question, result["history"][0]["reason"])
        vote = next(e for e in self.ctx.history if e["action"] == "vote")
        self.assertEqual([b["status"] for b in vote["ballots"]], [PASS, PASS, UNKNOWN])
        self.assertEqual(vote["status"], UNKNOWN)
        self.assertEqual(vote["questions"], [question])
        self.assertFalse(any(k in {"cases", "refinement"} for k, _ in self.author.calls))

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
            if inputs["experiments"][0]["probe"]["output"] == "15" and inputs["judge_id"] != 3:
                answer["rules"]["delay"]["status"] = PASS
            return answer

        result = self.generate(bad_majority)
        self.assertEqual(result["history"][0]["target"], "solutions")
        record = json.loads((self.ctx.folder / "dev-0-mutation-delay/submission.json").read_text())
        ballots = record["vote"]["ballots"]
        self.assertEqual([b["claims"]["delay"] for b in ballots], [PASS, PASS, FAIL])
        self.assertEqual([b["labels"]["delay"] for b in ballots], [UNKNOWN, UNKNOWN, FAIL])
        self.assertEqual(record["vote"]["overall"], UNKNOWN)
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

    def test_invalid_trial_script_or_done_never_reaches_the_runtime(self):
        from terminaltaskgenesis.agents.solutions import execute_trials

        self.generate(lambda _, answer: answer, until="environment")
        for script, done in [(" \n", True), (None, True), ("echo x\0", True), (":", 1), (":", "true")]:
            with self.subTest(script=script, done=done), patch.object(self.ctx.runtime, "execute") as execute:
                execute.side_effect = AssertionError("Ran an invalid solution")
                self.ctx.model = lambda *_: {"script": script, "done": done}
                self.assertEqual(list(execute_trials(self.ctx, 1)), [])
                self.assertEqual(self.ctx.history[-1]["action"], "trial_error")
                execute.assert_not_called()

    def test_all_mutation_targets_and_edits_are_checked_before_execution(self):
        from terminaltaskgenesis.agents.solutions import generate_cases
        from terminaltaskgenesis.core import Problem, Submission

        self.author = Author()
        self.generate(lambda _, answer: answer, until="environment")
        parents = [
            Submission(
                name, ":", self.root, dict.fromkeys(self.ctx.rules, PASS), {}, 0, "solution",
                vote={"status": PASS},
            )
            for name in ("first", "second")
        ]
        edit = {"edit": "echo change", "description": "Change a record"}
        for responses in [
            [{"colors": edit}],
            [{"colors": edit, "count": edit, "extra": edit}],
            [{"colors": edit, "count": dict(edit, edit=" ")}],
            [{"colors": edit, "count": dict(edit, edit="echo x\0")}],
            [{"colors": edit, "count": dict(edit, description="")}],
            [{"colors": edit, "count": dict(edit, extra=True)}],
            [{"colors": edit}, {"count": None}],
        ]:
            with self.subTest(responses=responses), patch.object(self.ctx.runtime, "execute") as execute:
                execute.side_effect = AssertionError("Ran a mutation before validating the batch")
                self.ctx.candidates = parents[: len(responses)]
                replies = iter(responses)
                self.ctx.model = lambda *_: {"cases": next(replies)}
                with self.assertRaises(Problem) as failure:
                    generate_cases(self.ctx, "dev")
                self.assertEqual(failure.exception.target, "solutions")
                execute.assert_not_called()

    def test_unsupported_capture_keeps_only_that_mutation_pending(self):
        author = Author()
        runtime = FixtureRuntime()
        execute = runtime.execute
        rejected = "held-0-mutation-colors"

        def capture_with_link(*args, **kwargs):
            capture = kwargs.get("capture")
            if capture and capture.parent.name == rejected:
                capture.mkdir(parents=True)
                (capture / "link").symlink_to("missing")
                digest(capture)  # Docker checks the snapshot before returning a result.
            return execute(*args, **kwargs)

        pipeline = Pipeline(
            self.root / "run", "Queue", author, sources=[self.source], runtime=runtime, solutions=2
        )
        with patch.object(runtime, "execute", capture_with_link):
            result = pipeline.run(retries=1)
        self.assertEqual(result["result"], "accepted", result)
        self.assertEqual(result["history"][0]["target"], "validation")
        history = pipeline.ctx.history
        pending = [e["pending"] for e in history if e["action"] == "case_set" and e["split"] == "held"]
        self.assertEqual(pending, [["colors"], []])
        (skipped,) = [e for e in history if e["action"] == "mutation_unavailable"]
        self.assertEqual((skipped["name"], skipped["split"], skipped["rule"]), (rejected, "held", "colors"))
        self.assertIn("Unexpected symlink", skipped["reason"])
        self.assertFalse(any(e["action"] == "vote" and e["name"] == rejected for e in history))
        requests = [x["targets"] for role, x in author.calls if role == "cases" and x["split"] == "held"]
        self.assertEqual(requests, [["colors"], ["count"], ["colors"]])
        self.assertEqual(
            {c.name for c in pipeline.ctx.holdout}, {"held-0-mutation-count", "held-1-mutation-colors"}
        )

    def test_other_mutation_capture_value_errors_propagate(self):
        from terminaltaskgenesis.agents.solutions import generate_cases

        self.generate(lambda _, answer: answer, until="solutions")
        with patch.object(self.ctx.runtime, "execute", side_effect=ValueError("invalid exit code")):
            with self.assertRaisesRegex(ValueError, "invalid exit code"):
                generate_cases(self.ctx, "held")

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
