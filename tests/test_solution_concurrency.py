"""Concurrency checks using the trusted local shell fixture only."""

import json
import subprocess
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Lock, get_ident
from unittest.mock import patch

from test_pipeline import Author, FixtureRuntime, offline_requests

from terminaltaskgenesis.harness.core import InfrastructureError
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

        turns = {}

        def generate(role, prompt, inputs):
            if role == "solution":
                actor = get_ident()
                turns.setdefault(actor, []).append(inputs)
                rounds[inputs["remaining"]].wait()
                if not inputs["observations"]:
                    return {"shell_command": f"echo trial-{actor}", "done": False}
                return {"shell_command": self.author.solve, "done": True}
            return self.author(role, prompt, inputs)

        self.ctx.model = generate
        result = self.pipeline.run(0, "solutions")
        self.assertFalse(any(gate.broken for gate in rounds.values()), "Solution requests ran serially")
        self.assertEqual(result["result"], "draft", result)
        self.assertEqual(len(turns), 2)
        for actor, pair in turns.items():
            self.assertEqual([x["remaining"] for x in pair], [2, 1])
            self.assertEqual(pair[0]["observations"], [])
            self.assertEqual(pair[1]["observations"], [
                {"shell_command": f"echo trial-{actor}", "exit_code": 0, "output": f"trial-{actor}\n"}
            ])

    def test_exhausted_generation_does_not_discard_a_parallel_submission(self):
        from terminaltaskgenesis.harness.core import EVENT_CONTEXT

        def generate(role, prompt, inputs):
            if role == "solution":
                if EVENT_CONTEXT.get()["solution_id"] == "original-1-1":
                    return dict(shell_command="echo abandoned-output; exit 4", done=True)
                return dict(shell_command=self.author.solve, done=True)
            return self.author(role, prompt, inputs)

        self.ctx.model = generate
        result = self.pipeline.run(0, "solutions")
        self.assertEqual(result["result"], "draft", result)
        case, = [c for c in self.ctx.collection if c.role == "original"]
        self.assertEqual(case.name, "original-1-2")
        self.assertEqual(len(case.judge_results), 3)
        self.assertTrue(all(c.parent == case.name for c in self.ctx.collection if c.role == "mutation"))
        self.assertEqual(sum(e["action"] == "solution_round" for e in self.ctx.history), 1)
        self.assertEqual((case.artifacts.parent / "solve.sh").read_text(), self.author.solve)
        for path in self.ctx.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"abandoned-output", path.read_bytes(), path)

    def test_schema_failure_skips_only_its_panel_and_preserves_submission_order(self):
        from terminaltaskgenesis.harness.core import EVENT_CONTEXT, FAIL, PASS

        self.author.artifacts["out/count"]["output_schema"] = dict(type="integer", description="Count.")
        invalid = self.author.solve + "\necho false >out/count"

        def generate(role, prompt, inputs):
            if role == "solution":
                script = invalid if EVENT_CONTEXT.get()["solution_id"] == "original-1-1" else self.author.solve
                return dict(shell_command=script, done=True)
            return self.author(role, prompt, inputs)

        self.ctx.model = generate
        result = self.pipeline.run(0, "solutions")
        self.assertEqual(result["result"], "draft", result)
        bad, good, *edits = self.ctx.collection
        self.assertEqual((bad.name, bad.status, bad.expected), ("original-1-1", FAIL, {}))
        self.assertEqual(bad.precheck["kind"], "output_schema")
        self.assertEqual(bad.precheck["path"], "out/count")
        self.assertEqual(bad.judge_results, [])
        self.assertEqual((good.name, good.status, len(good.judge_results)), ("original-1-2", PASS, 3))
        self.assertTrue(edits and all(c.parent == good.name for c in edits))
        self.assertFalse(any(inputs["script"] == invalid for role, inputs in self.author.calls
                             if role == "solution_judge"))

    def test_panels_overlap_and_merge_in_submission_order(self):
        # Three seats of the first panel plus two seats of another can be live at once.
        gates = {role: Barrier(5, timeout=5) for role in ("original", "mutation")}
        counts = {key: 0 for key in gates}
        lock = Lock()

        def dispatch(role, prompt, inputs):
            if role == "solution_judge" and inputs["remaining"] == 3:
                key = "original" if inputs["script"] in (self.author.solve, self.author.other) else "mutation"
                with lock:
                    counts[key] += 1
                    wait = counts[key] <= 5
                if wait:
                    gates[key].wait()
            return self.author(role, prompt, inputs)

        self.ctx.model = dispatch
        result = self.pipeline.run(0, "solutions")
        self.assertEqual(result["result"], "draft", result)
        self.assertEqual(counts, {"original": 2 * 3, "mutation": len(self.ctx.rules) * 3 * 3})
        events = [json.loads(line) for line in (self.ctx.root / "trajectory.jsonl").read_text().splitlines()]
        self.assertEqual(events, self.ctx.history)
        self.assertEqual([e["seq"] for e in events], list(range(1, len(events) + 1)))
        names = ["original-1-1", "original-1-2", *(
            f"mutation-1-{key}-{i}" for key in self.ctx.rules for i in (1, 2, 3)
        )]
        self.assertEqual([c.name for c in self.ctx.collection], names)
        self.assertEqual([e["solution_id"] for e in events if e["action"] == "submission"], names)
        for case in self.ctx.collection:
            saved = json.loads((case.artifacts.parent / "submission.json").read_text())
            self.assertEqual(saved, case.evidence())
            self.assertEqual([r["judge_id"] for r in case.judge_results], [1, 2, 3])
            self.assertEqual(len({r["replay_dir"] for r in case.judge_results}), 3)
            for review in case.judge_results:
                self.assertEqual(review["replay"]["outputs"], case.outputs)
                self.assertTrue((self.ctx.root / review["replay_dir"]).is_dir())
        for event in events:
            if event["stage"] != "solutions" or event["action"] != "response":
                continue
            request = event["request_id"]
            self.assertTrue((self.ctx.folder / f"request-{request}.json").exists())
            self.assertTrue((self.ctx.folder / f"answer-{request}.json").exists())
            self.assertEqual(event["solution_id"], events[request - 1]["solution_id"])

    def test_custom_transports_share_capacity_across_topics_and_isolate_inputs(self):
        release = Event()
        full = Event()
        overflow = Event()
        lock = Lock()
        seen = []

        def transport(role, prompt, inputs):
            with lock:
                seen.append(inputs["files"].pop("in/queue"))
                if len(seen) == 5:
                    full.set()
                if len(seen) > 5:
                    overflow.set()
            self.assertTrue(release.wait(5))
            if role == "solution_judge":
                return {"results": [dict(criterion_id=k, status="UNKNOWN", reason="unsure", evidence_ids=[])
                                    for k in inputs["task_instruction"]["success_criteria"]]}
            return {"shell_command": ":", "done": True}

        first = self.ctx
        first.model = transport
        second = Pipeline(first.root.parent / "other", "Other topic", transport).ctx
        for ctx in (first, second):
            ctx.root.mkdir()
        task = self.author("planning", "", {})["task_instruction"]
        files = {"in/queue": "original"}
        public = dict(task_instruction=task, files=files, directories=[], install="", base_image="debian:bookworm-slim")
        trial = dict(remaining=1, observations=[])
        review = dict(
            judge_id=1, remaining=0, experiments=[], replay=dict(exit_code=0, output="", outputs={}),
            script=":", exit_code=0, output="", artifacts={},
        )
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [
                pool.submit(ctx.ask, role, "Test", **public, **kwargs)
                for _ in range(4)
                for ctx, role, kwargs in ((first, "solution", trial), (second, "solution_judge", review))
            ]
            try:
                self.assertTrue(full.wait(3))
                self.assertFalse(overflow.wait(0.2))
            finally:
                release.set()
            for future in futures:
                future.result(timeout=5)
        self.assertEqual(seen, ["original"] * 8)
        self.assertEqual(files, {"in/queue": "original"})

    def test_failed_seat_keeps_other_completed_seats(self):
        from terminaltaskgenesis.agents.sol_agent import SolutionAgents

        self.assertEqual(self.pipeline.run(0, "verifier")["result"], "draft")
        fail = True
        seen = []

        def offline(role, prompt, inputs):
            if role == "solution_judge" and not inputs["experiments"]:
                seen.append((inputs["script"], inputs["judge_id"]))
                if fail and inputs["script"] == self.author.solve and inputs["judge_id"] == 1:
                    raise InfrastructureError("Host unavailable")
            return self.author(role, prompt, inputs)

        self.ctx.model = offline
        self.ctx.stage = "solutions"
        with self.assertRaisesRegex(InfrastructureError, "Host unavailable"):
            SolutionAgents().run(self.ctx)
        self.assertFalse(self.ctx.collection)
        self.assertEqual(len(seen), 6)
        self.assertEqual(len(list(self.ctx.folder.glob("*/judge-*/review.json"))), 5)
        fail = False
        self.ctx.attempt += 1
        self.ctx.folder.mkdir()
        SolutionAgents().run(self.ctx)
        self.assertEqual(seen[6], (self.author.solve, 1))
        self.assertEqual(len(seen), 7 + 6 * 3)
        self.assertEqual(len(self.ctx.collection), 8)

    def test_timeout_stays_with_the_worker_that_raised_it(self):
        from terminaltaskgenesis.harness.runtime import execute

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
