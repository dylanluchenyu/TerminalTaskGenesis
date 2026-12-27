"""Verifier contract tests. Set TTG_REWARDKIT_DOCKER=1 to exercise the actual private image."""

import ast
import json
import os
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from test_pipeline import disputes, verifier_repair
from terminaltaskgenesis.agents.initial_verifier import runner
from terminaltaskgenesis.agents.initial_verifier import (
    check_boundaries,
    compile_suite,
    criteria_source,
    grade,
)
from terminaltaskgenesis.agents.initial_verifier.runner import compare
from terminaltaskgenesis.llm.codex_cli import decode, schema
from terminaltaskgenesis.harness.core import InfrastructureError, Problem, Suite, write_files
from terminaltaskgenesis.harness.runtime import Docker, Result
from terminaltaskgenesis.protocols.schemas import response_schema
from terminaltaskgenesis.protocols.wire import encode


def verifier_schema(public):
    return response_schema("verifier", {"task_instruction": {"success_criteria": public}})


class RewardKitTests(unittest.TestCase):
    def test_typed_builtin_arguments_and_runner_owned_registration(self):
        builtin = dict(
            type="builtin", function="json_key_equals", args=dict(path="f", key="k", expected=False)
        )
        source = criteria_source({"a-b": builtin}, "", {})
        self.assertIn("rk.json_key_equals(", source)
        self.assertIn("name='a-b'", source)
        self.assertIn("'expected': False", source)
        canonical = verifier_schema({"criterion": {"operator": "eq"}})
        for check in (
            "rk.file_exists('f')",
            {"source": "return True"},
            dict(builtin, type="unknown"),
            dict(builtin, function="command_succeeds"),
            dict(builtin, args=["f", "k", True]),
            dict(builtin, args=dict(path="f", key="k")),
            dict(builtin, args=dict(path="f", key=1, expected=False)),
            dict(builtin, args=dict(builtin["args"], path="../secret")),
            dict(builtin, function="image_size_equals", args=dict(path="x", width=True, height=1)),
            dict(builtin, source="return True"),
            dict(type="custom", source=0),
            dict(type="custom", source="return True", weight=2),
        ):
            with self.subTest(check=check):
                with self.assertRaises(ValueError):
                    criteria_source({"criterion": check}, "", {})
                with self.assertRaises(ValueError):
                    decode(dict(answer=dict(checks={"criterion": check}, helpers="", fixtures=[])), canonical)
        with self.assertRaises(ValueError):
            criteria_source({"n": builtin}, "", {"n": [None, "5"]})

    def test_verifier_schema_limits_numeric_ids_to_measurements(self):
        public = {"latency": {"reference": 0, "operator": "le"}, "other": {"operator": "eq"}}
        wire = schema("verifier", {"task_instruction": {"success_criteria": public}})
        fields = wire["properties"]["answer"]["anyOf"][0]["properties"]["checks"]["properties"]
        self.assertEqual(fields["latency"]["properties"]["type"]["enum"], ["custom"])
        self.assertEqual(fields["other"], {"$ref": "#/$defs/check"})

    def test_compilation_requires_exact_python_argument_types_and_finite_values(self):
        for function, args in (
            ("image_size_equals", dict(path="img", width=1.0, height=1)),
            ("csv_cell_equals", dict(path="table", row=1, col=False, expected="x")),
            ("json_key_equals", dict(path="record", key="x", expected=float("inf"))),
            ("json_key_equals", dict(path="record", key="x", expected=float("nan"))),
            ("file_exists", dict(path="bad\0path")),
        ):
            with self.subTest(function=function, args=args), self.assertRaises(ValueError):
                criteria_source({"check": dict(type="builtin", function=function, args=args)}, "", {})

    def test_runtime_and_pristine_baseline_require_custom_checks(self):
        task = dict(
            initial_state={"in": {"type": "file", "content": "original"}},
            deliverables={"out": {"type": "file"}, "tool": {"type": "file"}},
            runtime_outputs={k: dict(type="file", producer="tool") for k in ("out", "later")},
            success_criteria={
                "submitted": dict(artifact="out", phase="handoff"),
                "rerun": dict(artifact="out", phase="runtime"),
                "produced": dict(artifact="later"),
                "preserved": dict(artifact="tool", baseline="in"),
            },
        )
        canonical = response_schema("verifier", {"task_instruction": task})
        fields = canonical["anyOf"][0]["properties"]["checks"]["properties"]
        for key in ("rerun", "produced", "preserved"):
            self.assertEqual(fields[key]["properties"]["type"]["enum"], ["custom"])
        builtin = dict(type="builtin", function="file_exists", args={})
        checks = {k: dict(type="custom", source="return True") for k in fields}
        checks["submitted"] = builtin
        suite = dict(checks=checks, helpers="", fixtures={})
        self.assertEqual(decode(encode(suite, canonical), canonical), suite)

    def test_custom_checks_preserve_embedded_multiline_scripts(self):
        script = "cat <<'EOF'\none\ntwo\nEOF"
        body = 'return run(workspace, """' + script + '""").returncode == 0'
        source = criteria_source({"probe": dict(type="custom", source=body)}, "", {})
        literals = [node.value for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Constant)]
        self.assertIn(script, literals)
        with self.assertRaises(SyntaxError):
            criteria_source({"invalid": dict(type="custom", source="if : return True")}, "", {})

    def test_helpers_fail_before_build_without_repairing_source(self):
        with self.assertRaisesRegex(SyntaxError, "helpers"):
            criteria_source({"a": dict(type="custom", source="return True")}, "def f():\n    return 1}", {})

    def test_decimal_thresholds(self):
        for limits, values in (
            (["-0.02", "0.01"], [False, True, True, True, False]),
            (["-0.02", None], [False, True, True, True, True]),
            ([None, "0.01"], [True, True, True, True, False]),
        ):
            for value, expected in zip(("-0.021", "-0.02", "0", "0.01", "0.011"), values):
                self.assertIs(compare(limits, Decimal(value)), expected)
            self.assertFalse(compare(limits, Decimal("NaN")))

    def test_only_a_revised_sibling_can_scope_its_output_reader(self):
        from terminaltaskgenesis.protocols.schemas import validate

        record = dict(artifact="a", operator="eq", text="Positive value")
        rules = dict(shape=dict(record, output_schema={"type": "object"}), content=record)
        task = dict(deliverables={"a": dict(type="file")}, success_criteria=rules)
        inputs = dict(task_instruction=task, errors=disputes(rules))
        check = dict(type="custom", source="return bool(output)", output_scope="criterion")
        patch = verifier_repair(dict(content=check), inputs["errors"])
        native = response_schema("refinement", inputs)
        self.assertEqual(decode(encode(patch, native), native), patch)
        with self.assertRaises(ValueError):
            validate(native, dict(patch, verifier_patch=dict(checks=dict(shape=check))))
        with self.assertRaises(ValueError):
            validate(response_schema("verifier", inputs), dict(
                checks=dict(shape=dict(type="custom", source="return True"), content=check),
                helpers="", fixtures={},
            ))

    def test_checker_errors_have_no_grade_even_with_forged_stdout(self):
        good = {"name": "x", "raw": True, "value": 1.0}
        for rows, score in [
            ([], 0),
            ([good, good], 1),
            ([good], 0),
            ([dict(good, error="bad")], 1),
            ([dict(good, raw=0.99)], 1),
            ([dict(good, name="extra")], 1),
        ]:
            logs = []
            ctx = SimpleNamespace(event=lambda event, **data: logs.append(event))
            result = Result(0, "TTG_CHECK x 0", {"reward": {"score": score, "criteria": rows}})
            with (
                patch("terminaltaskgenesis.harness.runtime.execute", return_value=result),
                self.assertRaises(Problem),
            ):
                grade(ctx, Suite({"checks": {"x": ""}}, "image", Path(".")), Path("."), "probe")
            self.assertEqual(logs, ["checker_error"])

    def test_rule_attribution_uses_only_structured_evidence_from_this_suite(self):
        forged = "Criterion 'decoy' failed\nTTG_ERROR decoy 2"
        suite = Suite({"checks": {"real": {}, "decoy": {}}}, "image", Path("."))
        for code, report, expected in (
            (2, None, None),
            (2, {"failed_rule": "unknown"}, None),
            (2, {"failed_rule": ["real"]}, None),
            (2, {"failed_rule": "real"}, "real"),
            (0, {"reward": {"criteria": [{"name": "real", "error": "failure"}]}}, "real"),
        ):
            with self.subTest(code=code, report=report):
                logs = []
                ctx = SimpleNamespace(event=lambda event, **data: logs.append((event, data)))
                with patch("terminaltaskgenesis.harness.runtime.execute", return_value=Result(code, forged, report)):
                    with self.assertRaises(Problem):
                        grade(ctx, suite, Path("."), "probe")
                self.assertEqual(logs[0][0], "checker_error")
                self.assertEqual(logs[0][1]["rule"], expected)

    def test_custom_exception_records_its_registered_id_and_propagates(self):
        with TemporaryDirectory() as tmp, patch.object(runner, "LOGS", Path(tmp)):
            failure = RuntimeError("Criterion 'decoy' failed")
            with patch.object(runner, "limits_for", side_effect=failure):
                with self.assertRaisesRegex(RuntimeError, "decoy"):
                    runner.evaluate(Path(tmp), None, "real")
            self.assertEqual(json.loads((Path(tmp) / "checker-error.json").read_text()), {"failed_rule": "real"})

    def test_infrastructure_failure_does_not_blame_checker(self):
        with patch("terminaltaskgenesis.harness.runtime.execute", side_effect=InfrastructureError("transport offline")):
            with self.assertRaises(InfrastructureError):
                grade(SimpleNamespace(), Suite({}, "image", Path(".")), Path("."), "probe")

    @unittest.skipUnless(os.getenv("TTG_REWARDKIT_DOCKER") == "1", "requires real Docker and build downloads")
    def test_real_rewardkit_structured_handoff_and_runtime_output(self):
        count = dict(type="integer", description="Number of accepted records.")
        summary = dict(type="object", description="Record totals.", properties={"count": count},
                       required=["count"], additionalProperties=False)
        report = dict(type="object", description="Result.", properties={"summary": summary},
                      required=["summary"], additionalProperties=False)
        criteria = {
            phase: dict(artifact="report", phase=phase, text="One record was accepted.",
                        operator="eq", output_schema=report)
            for phase in ("handoff", "runtime")
        }
        criteria["related"] = dict(artifact="report", phase="runtime", text="Positive count.", operator="eq")
        task = dict(
            objective="Submit the report and regenerate it using sh tool.", initial_state={},
            deliverables={key: dict(type="file", description=key) for key in ("tool", "report")},
            runtime_outputs={"report": dict(type="file", producer="tool", description="Regenerated report.")},
            success_criteria=criteria,
        )
        checks = dict(
            handoff=dict(type="custom", source="return output['summary']['count'] == 1"),
            related=dict(type="custom", source="""result = run(workspace, 'rm -f report && sh tool', outputs=['report'])
return read_count(result) > 0"""),
            runtime=dict(type="custom", source="""result = run(workspace, 'rm -f report && sh tool', outputs=['report'])
return result.returncode == 0 and output(result)['summary']['count'] == 1"""),
        )
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            events = []
            ctx = SimpleNamespace(
                folder=folder, environment=folder / "environment", runtime=Docker(), stage="verifier",
                workspace=dict(base_image="debian:bookworm-slim", install="", files={}),
                plan=dict(task_instruction=task), criteria=criteria, artifacts=list(task["deliverables"]),
                event=lambda action, **data: events.append((action, data)),
            )
            write_files(ctx.environment / "workspace", {})
            helper = "def read_count(result):\n    return output(result)['summary']['count']"
            spec = dict(checks=checks, helpers=helper, fixtures={})
            suite = compile_suite(ctx, spec, "initial")
            submission = folder / "submitted"
            good = '{"summary":{"count":1}}'
            for label, saved, produced, expected in (
                ("valid", good, good, (True, True)),
                ("wrong-count", good, '{"summary":{"count":2}}', (True, False)),
                ("alias", '{"summary":{"total":1}}', good, (False, True)),
                # True == 1 in Python. Only the declared integer type excludes this case.
                ("boolean", good, '{"summary":{"count":true}}', (True, False)),
                ("extra", '{"summary":{"count":1,"other":0}}', good, (False, True)),
                ("missing", good, None, (True, False)),
            ):
                with self.subTest(label=label):
                    tool = ":" if produced is None else f"echo '{produced}' > report"
                    write_files(submission, dict(report=saved, tool=tool))
                    scores = grade(ctx, suite, submission, label)
                    self.assertEqual(scores, dict(handoff=expected[0], runtime=expected[1],
                                                  related=expected[1] or label == "wrong-count"))
                    self.assertEqual(events[-1][1]["rewardkit"]["score"], float(all(expected)))
                    self.assertEqual((submission / "report").read_text(), saved)

            # A format failure can coexist with a correct independent value.
            ctx.stage = "refinement"
            scoped = dict(checks, related=dict(checks["related"], output_scope="criterion"))
            with self.assertRaises(Problem):
                owner = dict(scoped, runtime=dict(checks["runtime"], output_scope="criterion"))
                compile_suite(ctx, dict(spec, checks=owner), "forbidden")
            revised = compile_suite(ctx, dict(spec, checks=scoped), "revision")
            write_files(submission, dict(tool="""echo '{"summary":{"count":1,"extra":2}}' > report"""))
            self.assertEqual(grade(ctx, suite, submission, "full"), dict(handoff=True, runtime=False, related=False))
            self.assertEqual(grade(ctx, revised, submission, "local"), dict(handoff=True, runtime=False, related=True))
            write_files(submission, dict(tool=":"))
            self.assertFalse(grade(ctx, revised, submission, "missing")["related"])

            broken = dict(checks, runtime=dict(type="custom", source="return True"))
            unchecked = compile_suite(ctx, dict(spec, checks=broken), "unchecked")
            with self.assertRaises(Problem):
                grade(ctx, unchecked, submission, "unobserved")
            self.assertEqual(events[-1][0], "checker_error")
            self.assertEqual(events[-1][1]["rule"], "runtime")

    @unittest.skipUnless(os.getenv("TTG_REWARDKIT_DOCKER") == "1", "requires real Docker and build downloads")
    def test_real_rewardkit_worker_scoring_and_exceptions(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            events = []
            checks = {
                "kind": dict(
                    type="builtin",
                    function="json_key_equals",
                    args=dict(key="valid", expected=True),
                ),
                "worker": dict(
                    type="custom",
                    source="""if not (workspace / 'command').is_file():
    return False
assert not (workspace / 'probe-input').exists()
result = run(workspace, 'sh command', inputs=['cases/probe-input'], outputs=['proof'])
assert not (workspace / 'probe-input').exists()
assert isinstance(result.stdout, bytes) and isinstance(result.stderr, str)
if result.returncode:
    return False
return result.stderr.strip() == 'worker diagnostic' and result.files.get('proof') == (FIXTURES / 'expected').read_bytes()""",
                ),
                "measure": dict(
                    type="custom",
                    source="""assert (INPUTS / 'reading').read_text() == '1.00'
p = workspace / 'reading'
if not p.is_file():
    return None
from decimal import InvalidOperation
try:
    return Decimal(p.read_text())
except (InvalidOperation, UnicodeError):
    return None""",
                ),
                "error": dict(
                    type="custom",
                    source="""if (workspace / 'trigger').exists():
    run(workspace, 'true', inputs=['missing-fixture'])
return True""",
                ),
            }
            # Verify that installing RewardKit does not replace the task's system interpreter.
            workspace = dict(
                base_image="debian:bookworm-slim",
                install="apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y "
                "--no-install-recommends bash python3 && rm -rf /var/lib/apt/lists/*",
                files={"source": "ok", "reading": "1.00"},
            )
            write_files(folder / "environment/workspace", workspace["files"])
            ctx = SimpleNamespace(
                folder=folder,
                workspace=workspace,
                environment=folder / "environment",
                artifacts=["record", "command", "reading", "trigger"],
                runtime=Docker(),
                event=lambda action, **data: events.append((action, data)),
                stage="verifier",
                criteria={
                    "kind": {},
                    "worker": {},
                    "measure": dict(reference=1, tolerance=0.1, operator="eq"),
                    "error": {},
                },
            )
            for rule, target in zip(ctx.criteria.values(), ctx.artifacts):
                rule.update(artifact=target)
            ctx.plan = dict(task_instruction=dict(
                initial_state={p: dict(type="file", content=v) for p, v in workspace["files"].items()},
                deliverables={p: dict(type="file") for p in ctx.artifacts}, success_criteria=ctx.criteria
            ))
            canonical = response_schema("verifier", ctx.plan)
            spec = dict(checks=checks, helpers="", fixtures={"expected": "ok", "cases/probe-input": "sample"})
            wire = encode(spec, canonical)
            decoded = decode(wire, canonical)
            self.assertEqual(decoded, spec)
            suite = compile_suite(ctx, decoded, "initial")
            check_boundaries(ctx, suite, "verifier")
            empty = grade(ctx, suite, folder / "empty", "empty")
            self.assertEqual(empty, dict(kind=False, worker=False, measure=False, error=True))
            submission = folder / "submitted"
            # A missing in-place edit must not inherit the passing starter value.
            write_files(submission, dict(record='{"valid": true}'))
            partial = grade(ctx, suite, submission, "partial")
            self.assertEqual(partial, dict(empty, kind=True))
            command = """set -e
test "$(id -u)" != 0
test "$(command -v python3)" = /usr/bin/python3
test ! -r /tests/fixtures/expected
test ! -r /tests/fixtures/cases/probe-input
test ! -e /app/expected
test "$(cat /app/probe-input)" = sample
printf 'worker diagnostic' >&2
test ! -w /logs/verifier
test /app/command -ef command
mkdir nested
cd nested
cat /app/source > /app/proof
"""
            write_files(submission, dict(record='{"valid": true}', command=command, reading="1.10"))
            self.assertTrue(all(grade(ctx, suite, submission, "valid").values()))
            self.assertFalse((submission / "probe-input").exists())
            self.assertEqual(events[-1][1]["rewardkit"]["score"], 1)
            write_files(submission, dict(record="{", command="exit 2", reading="1.11"))
            failures = {}
            self.assertEqual(grade(ctx, suite, submission, "bad", observations=failures), empty)
            self.assertEqual(set(failures), {"kind", "worker", "measure"})
            worker = json.loads(failures["worker"]["reason"])
            self.assertEqual(worker["last_worker"]["exit_code"], 2)
            self.assertEqual(worker["last_worker"]["command"], "sh command")
            self.assertIn("return False", worker["return_context"])
            self.assertEqual(failures["measure"]["reason"], "Measured 1.11")
            write_files(submission, {"trigger": ""})
            with self.assertRaisesRegex(Problem, "missing-fixture"):
                grade(ctx, suite, submission, "fault")
            self.assertEqual(events[-1][0], "checker_error")
            self.assertEqual(events[-1][1]["rule"], "error")
            self.assertEqual(
                json.loads((suite.folder / "limits.json").read_text()), {"measure": ["0.9", "1.1"]}
            )
