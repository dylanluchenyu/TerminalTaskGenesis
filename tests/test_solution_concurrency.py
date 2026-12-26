"""Concurrency checks using the trusted local shell fixture only."""

import json
import subprocess
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, BrokenBarrierError, Event, Lock
from unittest.mock import patch

from test_pipeline import Author, FixtureRuntime, offline_requests

from terminaltaskgenesis.core import Problem
from terminaltaskgenesis.pipeline import Pipeline


class SolutionConcurrencyTests(unittest.TestCase):
    def setUp(self):
        offline_requests(self)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        source = Path(tmp.name) / "source"
        source.write_text("Review the daily queue")
        self.author = Author()
        self.pipeline = Pipeline(
            source.parent / "run", "Queue", self.author, sources=[source], runtime=FixtureRuntime(),
            solutions=2, steps=2,
        )
        self.ctx = self.pipeline.ctx

    def test_trials_overlap_each_round_with_private_ordered_observations(self):
        rounds = {turn: Barrier(2, timeout=3) for turn in (1, 2)}

        def generate(role, prompt, inputs):
            answer = self.author(role, prompt, inputs)
            if role == "solution":
                rounds[inputs["remaining"]].wait()
                if not inputs["observations"]:
                    return {"script": f"echo trial-{inputs['trial']}", "done": False}
            return answer

        self.ctx.model = generate
        result = self.pipeline.run(0, "solutions")
        self.assertFalse(any(gate.broken for gate in rounds.values()), "Solution requests ran serially")
        self.assertEqual(result["result"], "draft", result)
        for trial in (1, 2):
            turns = [x for role, x in self.author.calls if role == "solution" and x["trial"] == trial]
            self.assertEqual([x["remaining"] for x in turns], [2, 1])
            self.assertEqual(turns[0]["observations"], [])
            self.assertEqual(turns[1]["observations"], [
                {"script": f"echo trial-{trial}", "exit_code": 0, "output": f"trial-{trial}\n"}
            ])

    def test_independent_panels_overlap_and_merge_in_submission_order(self):
        # Hold one seat of the first candidate until the second candidate is voting.
        # A barrier also works when the second candidate reaches this point first.
        markers = {
            "solution": (self.author.solve, self.author.other),
            "replay": (self.author.solve, self.author.other),
            **{
                split: tuple(edit["edit"] for edit in self.author.cases(split, 0).values())
                for split in ("dev", "held")
            },
        }
        gates = {batch: Barrier(2, timeout=3) for batch in markers}
        reviews = []

        def review(role, prompt, inputs):
            answer = self.author(role, prompt, inputs)
            if role != "solution_judge":
                return answer
            script = inputs["script"]
            for batch, pair in markers.items():
                if batch in ("solution", "replay"):
                    stage = "validation" if batch == "replay" else "solutions"
                    if self.ctx.stage != stage or not any(script.rstrip().endswith(s) for s in pair):
                        continue
                elif not any(edit in script for edit in pair):
                    continue
                if inputs["experiments"] and batch != "replay":
                    reviews.append(inputs)
                if inputs["judge_id"] == 1 and bool(inputs["experiments"]) == (pair[1] in script):
                    try:
                        gates[batch].wait()
                    except BrokenBarrierError:
                        pass  # Report all serialized batches together after the pipeline finishes.
                break
            return answer

        self.ctx.model = review
        result = self.pipeline.run(0)
        self.assertEqual(result["result"], "accepted", result)
        self.assertEqual([batch for batch, gate in gates.items() if gate.broken], [])
        self.assertEqual([e["name"] for e in self.ctx.history if e["action"] == "vote"
                          and e["name"] in ("reference", "alternative-1")], ["reference", "alternative-1"])
        events = [json.loads(line) for line in (self.ctx.root / "trajectory.jsonl").read_text().splitlines()]
        self.assertEqual(events, self.ctx.history)
        self.assertEqual([e["seq"] for e in events], list(range(1, len(events) + 1)))
        cases = [c for c in self.ctx.candidates if c.role != "nop"] + self.ctx.holdout
        names = [
            "trial-0-1", "trial-0-2", "dev-0-mutation-colors", "dev-0-mutation-count",
            "held-0-mutation-colors", "held-0-mutation-count",
        ]
        self.assertEqual([c.name for c in cases], names)
        for action in ("vote", "submission"):
            self.assertEqual([e["name"] for e in events if e["action"] == action and e["name"] in names], names)
        self.assertEqual(len(reviews), 3 * len(cases))
        for case in cases:
            saved = json.loads((case.artifacts.parent / "submission.json").read_text())
            self.assertEqual(saved, case.evidence())
            ballots = case.vote["ballots"]
            self.assertEqual([b["judge_id"] for b in ballots], [1, 2, 3])
            requests = [x for x in reviews if x["script"] == case.script]
            self.assertCountEqual([x["judge_id"] for x in requests], [1, 2, 3])
            for request in requests:
                ballot = ballots[request["judge_id"] - 1]
                self.assertEqual(request["replay"]["outputs"], case.outputs)
                self.assertEqual(request["experiments"], ballot["experiments"])
                self.assertFalse({"parent", "split", "rule", "expected", "vote"} & request.keys())

    def test_failed_panel_preserves_other_holdouts_and_retries_only_missing_target(self):
        edit = self.author.cases("held", 0)["colors"]["edit"]

        def review(role, prompt, inputs):
            if role == "solution_judge" and inputs["judge_id"] == 1 and edit in inputs["script"]:
                raise Problem("validation", "Interrupted review")
            return self.author(role, prompt, inputs)

        self.ctx.model = review
        result = self.pipeline.run(1)
        self.assertEqual(result["result"], "accepted", result)
        self.assertEqual(result["history"][0]["target"], "validation")
        self.assertNotIn("Interrupted review", result["history"][0]["reason"])
        failure = next(e for e in self.ctx.history if e["action"] == "failure")
        self.assertIn("Interrupted review", failure["reason"])
        targets = sorted(
            (x["round"], x["targets"]) for role, x in self.author.calls
            if role == "cases" and x["split"] == "held"
        )
        self.assertEqual(targets, [(0, ["colors"]), (0, ["count"]), (1, ["colors"])])
        self.assertEqual([c.name for c in self.ctx.holdout], ["held-0-mutation-count", "held-1-mutation-colors"])
        self.assertFalse(any(c.split == "held" for c in self.ctx.development))

    def test_custom_transports_share_capacity_across_topics_and_isolate_inputs(self):
        release = Event()
        full = Event()
        overflow = Event()
        lock = Lock()
        seen = []

        def transport(role, prompt, inputs):
            with lock:
                seen.append(inputs["files"].pop("source"))
                if len(seen) == 5:
                    full.set()
                if len(seen) > 5:
                    overflow.set()
            self.assertTrue(release.wait(5))
            return {"rules": {}} if role == "solution_judge" else {"script": ":", "done": True}

        first = self.ctx
        first.model = transport
        second = Pipeline(first.root.parent / "other", "Other topic", transport).ctx
        for ctx in (first, second):
            ctx.root.mkdir()
        files = {"source": "original"}
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [
                pool.submit(ctx.ask, role, "Test", files=files)
                for _ in range(4)
                for ctx, role in ((first, "solution"), (second, "solution_judge"))
            ]
            try:
                self.assertTrue(full.wait(3))
                self.assertFalse(overflow.wait(0.2))
            finally:
                release.set()
            for future in futures:
                future.result(timeout=5)
        self.assertEqual(seen, ["original"] * 8)
        self.assertEqual(files, {"source": "original"})

    def test_missing_artifact_during_setup_keeps_successful_development_review(self):
        from terminaltaskgenesis.agents.voting import artifact_inventory

        def inventory(case):
            if case.name == "dev-0-mutation-count":
                raise OSError("artifact read interrupted")
            return artifact_inventory(case)

        with patch("terminaltaskgenesis.agents.voting.artifact_inventory", inventory):
            result = self.pipeline.run(1, "solutions")
        self.assertEqual(result["result"], "draft", result)
        self.assertEqual(result["history"][0]["target"], "solutions")
        mutations = [c.name for c in self.ctx.candidates if c.role == "mutation"]
        self.assertEqual(mutations, ["dev-0-mutation-colors", "dev-1-mutation-count"])

    def test_timeout_stays_with_the_worker_that_raised_it(self):
        from terminaltaskgenesis.runtime import execute

        self.ctx.root.mkdir()
        failure = subprocess.TimeoutExpired(["docker", "start", "-a", "first"], 600)

        def interrupted(*args):
            self.ctx.event("command", label="another-worker")
            raise failure

        with patch.object(self.ctx.runtime, "execute", side_effect=interrupted):
            with self.assertRaises(subprocess.TimeoutExpired) as caught:
                execute(self.ctx, "image", ":", "trial-0-1/step-1")
        self.assertIs(caught.exception, failure)
        self.assertEqual(caught.exception.execution_label, "trial-0-1/step-1")
