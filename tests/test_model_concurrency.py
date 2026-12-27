"""Exercise request scheduling without sending network requests or waiting for backoff."""

import io
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, get_ident
from unittest.mock import patch
from urllib.error import HTTPError

from terminaltaskgenesis.llm.model import MODEL_REQUESTS, Model, RequestGate
from terminaltaskgenesis.protocols.return_format import examples
from terminaltaskgenesis.protocols.schemas import response_schema
from terminaltaskgenesis.protocols.wire import encode


class RequestGateTests(unittest.TestCase):
    def test_model_instances_share_production_defaults(self):
        for name in ("writer", "auditor"):
            client = Model(name, base_url="http://localhost:4040/v1")
            self.assertIs(client.request_gate, MODEL_REQUESTS)
        self.assertEqual((MODEL_REQUESTS.max_in_flight, MODEL_REQUESTS.min_launch_interval_s), (5, 8))

    def test_five_requests_can_run_together(self):
        gate = RequestGate(min_launch_interval_s=0)
        together = Barrier(5, timeout=3)

        def work():
            with gate.slot():
                together.wait()

        with ThreadPoolExecutor(max_workers=5) as pool:
            futures = [pool.submit(work) for _ in range(5)]
            for future in futures:
                future.result(timeout=5)

    def test_full_gate_serves_waiters_in_order_and_releases_after_failure(self):
        gate = RequestGate(max_in_flight=1, min_launch_interval_s=0)
        order = []
        waiting = [Event() for _ in range(3)]
        wait = gate._condition.wait

        def work(index):
            with gate.slot():
                order.append(index)
                if index == 0:
                    raise RuntimeError("request failed")

        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = []
            with gate.slot():
                for index, arrived in enumerate(waiting):
                    # Enqueue in a known order without relying on thread startup timing.
                    def observe(timeout=None, signal=arrived):
                        signal.set()
                        return wait(timeout)

                    with patch.object(gate._condition, "wait", observe):
                        futures.append(pool.submit(work, index))
                        self.assertTrue(arrived.wait(timeout=3))
                self.assertEqual(order, [])
            with self.assertRaisesRegex(RuntimeError, "request failed"):
                futures[0].result(timeout=3)
            for future in futures[1:]:
                future.result(timeout=3)
        self.assertEqual(order, [0, 1, 2])

    def test_waiter_rechecks_global_cooldown(self):
        gate = RequestGate(max_in_flight=2, min_launch_interval_s=8)
        clock = [0]
        waits = []

        def wait(delay):
            waits.append(delay)
            if len(waits) == 1:
                gate.defer(90)
                gate.defer(10)
            clock[0] += delay

        with patch("terminaltaskgenesis.llm.model.monotonic", lambda: clock[0]), patch.object(
            gate._condition, "wait", wait
        ):
            with gate.slot(), gate.slot():
                self.assertEqual(clock[0], 90)
        self.assertEqual(waits, [8, 82])

    def test_interrupted_waiter_does_not_block_the_queue(self):
        gate = RequestGate(max_in_flight=1)
        with gate.slot(), patch.object(gate._condition, "wait", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt), gate.slot():
                self.fail("An interrupted launch must not proceed")
        self.assertFalse(gate._queue)

    def test_nested_launch_shares_capacity_with_a_waiter_already_queued(self):
        gate = RequestGate(max_in_flight=1, min_launch_interval_s=0)
        owner = get_ident()
        waiting = Event()
        wait = gate._condition.wait

        def observe(timeout=None):
            if get_ident() == owner:
                self.fail("Nested launch blocked behind the outer call's own slot")
            waiting.set()
            return wait(timeout)

        def work():
            with gate.slot():
                return "done"

        with ThreadPoolExecutor(max_workers=1) as pool:
            with gate.slot(), patch.object(gate._condition, "wait", observe):
                future = pool.submit(work)
                self.assertTrue(waiting.wait(timeout=3))
                with gate.slot():
                    self.assertFalse(future.done())
            self.assertEqual(future.result(timeout=3), "done")


class ModelRetryTests(unittest.TestCase):
    def setUp(self):
        self.client = Model("writer", base_url="http://localhost:4040/v1")
        self.gate = self.client.request_gate = RequestGate()
        self.now = 0
        self.starts = []
        self.canonical = response_schema("planning", {})
        self.example = examples(self.canonical)[0]

    def call(self, status, failures):
        def send(req, timeout):
            self.starts.append(self.now)
            if len(self.starts) <= failures:
                raise HTTPError(req.full_url, status, "error", {}, io.BytesIO())
            reply = encode(self.example, self.canonical)
            message = {"content": json.dumps(reply)}
            return io.BytesIO(json.dumps({"choices": [{"message": message}]}).encode())

        def advance(delay):
            self.now += delay

        with patch("terminaltaskgenesis.llm.model.request.urlopen", send), patch(
            "terminaltaskgenesis.llm.model.monotonic", lambda: self.now
        ), patch.object(self.gate._condition, "wait", advance):
            return self.client("planning", "Test", {})

    def test_429_retries_and_success(self):
        defer = self.gate.defer

        def postpone(delay):
            self.assertEqual(len(self.gate._active), 1)
            defer(delay)

        with patch.object(self.gate, "defer", postpone):
            self.assertEqual(self.call(429, failures=3), self.example)
        self.assertEqual(self.starts, [0, 90, 270, 630])

    def test_429_retry_budget(self):
        with self.assertRaisesRegex(RuntimeError, "planning returned HTTP 429"):
            self.call(429, failures=4)
        self.assertEqual(self.starts, [0, 90, 270, 630])

    def test_other_http_errors_are_not_retried(self):
        with self.assertRaisesRegex(RuntimeError, "planning returned HTTP 503"):
            self.call(503, failures=1)
        self.assertEqual(self.starts, [0])
