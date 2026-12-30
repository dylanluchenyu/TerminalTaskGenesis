"""Verifier contract tests. Set TTG_REWARDKIT_DOCKER=1 to exercise the actual private image."""

import ast
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from test_agent_protocol import repair_requests
from terminaltaskgenesis.agents.initial_verifier import runner
from terminaltaskgenesis.agents.initial_verifier import (
    CheckerError,
    check_boundaries,
    compile_suite,
    criteria_source,
    grade,
)
from terminaltaskgenesis.agents.initial_verifier.runner import compare
from terminaltaskgenesis.agents.plan_agent import validate_instruction
from terminaltaskgenesis.llm.codex_cli import decode
from terminaltaskgenesis.harness.core import InfrastructureError, Problem, Suite, write_files
from terminaltaskgenesis.harness.runtime import Docker, Result
from terminaltaskgenesis.protocols.schemas import response_schema, validate
from terminaltaskgenesis.protocols.wire import encode


def verifier_schema(public):
    return response_schema("verifier", {"task_instruction": {"success_criteria": public}})


def criterion(check, *, cases=None, fixtures=None):
    if isinstance(check, str):
        check = dict(type="custom", source=check)
    return dict(cases=cases or {}, fixtures=fixtures or {}, check=check)


class RewardKitTests(unittest.TestCase):
    def test_precheck_requires_original_files_and_directories_before_format_validation(self):
        declared = {"total": dict(type="file", output_schema=dict(type="integer")),
                    "bundle": dict(type="directory"), "bundle/payload": dict(type="file")}
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_files(root, {"total": "false", "bundle": ""})
            self.assertEqual(runner.precheck(root, declared),
                             dict(kind="type", path="bundle", expected="directory", actual="file"))
            (root / "bundle").unlink()
            (root / "bundle").mkdir()
            self.assertEqual(runner.precheck(root, declared),
                             dict(kind="missing", path="bundle/payload", expected="file"))
            (root / "bundle/payload").mkdir()
            self.assertEqual(runner.precheck(root, declared),
                             dict(kind="type", path="bundle/payload", expected="file", actual="directory"))
            (root / "bundle/payload").rmdir()
            write_files(root, {"bundle/payload": ""})
            self.assertEqual(runner.precheck(root, declared)["kind"], "output_schema")
            write_files(root, {"total": "0"})
            self.assertIsNone(runner.precheck(root, declared))

    def test_precheck_failure_writes_zero_reward_without_running_business_checks(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            declared = {"value": dict(type="file", output_schema=dict(type="integer"))}
            write_files(root, {"outputs.json": json.dumps(dict(deliverables=declared, runtime_schemas={})),
                               "base/value": "1", "handoff/value": "true"})
            with (patch.object(runner, "TESTS", root), patch.object(runner, "LOGS", root),
                  patch.object(runner.sys, "argv", ["runner.py", str(root / "base"), str(root / "handoff")])):
                self.assertEqual(runner.main(), 0)
            self.assertEqual(json.loads((root / "reward.json").read_text()), {"reward": 0})
            report = json.loads((root / "reward-details.json").read_text())
            self.assertEqual(report["reward"], {"score": 0, "criteria": []})
            self.assertEqual(report["precheck"], runner.precheck(root / "handoff", declared))
            events = []
            ctx = SimpleNamespace(event=lambda action, **data: events.append((action, data)))
            suite = Suite(dict(checks={"rule": {}}), "image", root)
            with patch("terminaltaskgenesis.harness.runtime.execute", return_value=Result(0, "", report)):
                self.assertEqual(grade(ctx, suite, root / "handoff", "sample"), {})
            self.assertEqual(events[-1][1]["precheck"], report["precheck"])

    def test_directory_handoff_is_scoped_and_rejects_links(self):
        with TemporaryDirectory() as tmp, patch.object(runner, "_submitted", {"bundle": dict(type="directory")}), \
                patch.object(runner.sys, "argv", ["runner", "unused", tmp]):
            root = Path(tmp)
            write_files(root, {"bundle/data/member": "raw", "other": "private"})
            (root / "bundle/link").symlink_to(root)
            self.assertEqual(runner.handoff("bundle/data/member"), b"raw")
            for key in ("other", "bundle/../other", "bundle"):
                with self.assertRaises(ValueError):
                    runner.handoff(key)
            for key in ("bundle/absent", "bundle/link/other"):
                with self.assertRaises(runner.InvalidOutput):
                    runner.handoff(key)

    def test_runtime_reader_keeps_results_and_schemas_independent(self):
        schemas = {"measurement": {"type": "integer"}, "ready": {"type": "boolean"}}
        first = runner._Outputs({"measurement": {"path": "x"}, "ready": {"path": "dir/y"}},
                                {"x": b"7", "dir/y": b"true"}, schemas)
        second = runner._Outputs({"measurement": {"path": "other/x"}},
                                 {"x": b"8", "other/x": b"9"}, schemas)
        self.assertIn("measurement", first)
        self.assertEqual(second["measurement"], 9)
        self.assertIs(first["ready"], True)
        self.assertEqual(first["measurement"], 7)
        for unrequested in ("x", "ready", "unknown", "other/x"):
            with self.subTest(key=unrequested), self.assertRaises(ValueError):
                second[unrequested]

        absent = runner._Outputs({"measurement": {"path": "x"}}, {"measurement": b"7"}, schemas)
        self.assertNotIn("measurement", absent)
        self.assertIsNone(absent.get("measurement"))
        with self.assertRaises(runner.InvalidOutput):
            absent["measurement"]

    def test_raw_representation_keeps_schema_validation(self):
        request = {"measurement": dict(raw=True), "buffer": {}}
        schemas = {"measurement": {"type": "integer"}, "buffer": None}
        files = {"measurement": b" 7\n", "buffer": b"\0\xff"}
        outputs = runner._Outputs(request, files, schemas)
        self.assertEqual(outputs["buffer"], b"\0\xff")
        self.assertEqual(outputs["measurement"], b" 7\n")
        for invalid in (b"true", b"[", b"NaN", b"\xff"):
            with self.subTest(invalid=invalid), self.assertRaises(runner.InvalidOutput):
                runner._Outputs(request, {"measurement": invalid}, schemas)

    def test_results_are_read_only_and_each_case_runs_once_per_criterion(self):
        outputs = runner._Outputs({"key": {}}, {"key": b'{"items":[1]}'}, {"key": {"type": "object"}})
        result = runner._Result(0, b"data", "", outputs)

        def check(results):
            with self.assertRaises(TypeError):
                results["second"] = results["first"]
            with self.assertRaises(TypeError):
                results["first"].outputs["key"] = {}
            results["first"].outputs["key"]["items"].append(2)
            self.assertEqual(results["first"].outputs["key"], {"items": [1]})
            return results["first"].returncode == 0 and results["second"].stdout == b"data"

        cases = {"key": {"first": dict(argv=["true"]), "second": dict(shell="echo data")}}
        with (patch.dict(runner.sys.modules, rewardkit=SimpleNamespace()),
              patch.object(runner, "_cases", cases), patch.object(runner, "limits_for", return_value=None),
              patch.object(runner, "_execute_case", return_value=result) as execute):
            self.assertIs(runner.evaluate(Path("."), check, "key"), True)
            self.assertEqual([call.args[1] for call in execute.call_args_list], ["first", "second"])

    def test_numeric_check_rejects_booleans_and_text_as_checker_errors(self):
        for bad in (True, False, "1"):
            with self.subTest(bad=bad), self.assertRaises(TypeError):
                runner._predicate(lambda results: bad, {}, ["0", "1"])

    def test_criterion_local_fixture_data(self):
        with TemporaryDirectory() as tmp, patch.object(runner, "FIXTURES", Path(tmp)):
            write_files(Path(tmp), {"one/value": "1", "two/value": "2"})
            for rule, expected in [("one", b"1"), ("two", b"2")]:
                token = runner._current_rule.set(rule)
                try:
                    self.assertEqual(runner.fixture("value"), expected)
                    with self.assertRaises(ValueError):
                        runner.fixture("../two/value")
                finally:
                    runner._current_rule.reset(token)

    def test_typed_builtin_arguments_and_runner_owned_registration(self):
        builtin = dict(
            type="builtin", function="json_key_equals", args=dict(path="f", key="k", expected=False)
        )
        source = criteria_source({"a-b": criterion(builtin)})
        self.assertIn("rk.json_key_equals(", source)
        self.assertIn("name='a-b'", source)
        self.assertIn("'expected': False", source)
        canonical = verifier_schema({"criterion": {"text": "Check behavior."}})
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
                    validate(canonical, dict(checks={"criterion": dict(cases={}, fixtures={}, check=check)}))
                with self.assertRaises(ValueError):
                    decode(dict(answer=dict(checks={"criterion": dict(cases=[], fixtures=[], check=check)})), canonical)

    def test_verifier_schema_limits_numeric_ids_to_measurements(self):
        public = {"latency": {"reference": 0, "operator": "le"}, "other": {"text": "Check behavior."}}
        canonical = verifier_schema(public)
        builtin = criterion(dict(type="builtin", function="file_exists", args=dict(path="value")))
        valid = dict(checks={"latency": criterion("return len(handoff('value'))"), "other": builtin})
        self.assertEqual(decode(encode(valid, canonical), canonical), valid)
        with self.assertRaises(ValueError):
            validate(canonical, dict(checks=dict(valid["checks"], latency=builtin)))

    def test_compilation_requires_exact_python_argument_types_and_finite_values(self):
        for function, args in (
            ("image_size_equals", dict(path="img", width=1.0, height=1)),
            ("csv_cell_equals", dict(path="table", row=1, col=False, expected="x")),
            ("json_key_equals", dict(path="record", key="x", expected=float("inf"))),
            ("json_key_equals", dict(path="record", key="x", expected=float("nan"))),
            ("file_exists", dict(path="bad\0path")),
        ):
            with self.subTest(function=function, args=args), self.assertRaises(ValueError):
                validate(verifier_schema({"check": {}}), dict(
                    checks={"check": criterion(dict(type="builtin", function=function, args=args))}))

    def test_builtin_paths_are_explicit_and_independent_of_rule_ids(self):
        task = dict(
            initial_state={"in": {"type": "file", "content": "original"}},
            deliverables={"out": {"type": "file"}, "tool": {"type": "file"}},
            runtime_outputs={k: dict(type="file", producer="tool") for k in ("out", "later")},
            success_criteria={"same": {"text": "Match the input."}, "exists": {"text": "Submit the output."}},
        )
        canonical = response_schema("verifier", {"task_instruction": task})
        checks = dict(same=dict(type="builtin", function="files_equal", args=dict(path1="in", path2="out")),
                      exists=dict(type="builtin", function="file_exists", args=dict(path="out")))
        suite = dict(checks={k: criterion(v) for k, v in checks.items()})
        self.assertEqual(decode(encode(suite, canonical), canonical), suite)
        for bad in ({}, dict(path="later"), dict(path="other")):
            with self.subTest(args=bad), self.assertRaises(ValueError):
                encode(dict(checks=dict(suite["checks"], exists=criterion(dict(checks["exists"], args=bad)))), canonical)

    def test_invalid_case_references_fail_before_build(self):
        checks = {"quantity": {}}
        task = dict(initial_state={}, deliverables={"tool": {"type": "file"}},
                    runtime_outputs={"quantity": {"type": "file", "producer": "tool"}}, success_criteria=checks)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        ctx = SimpleNamespace(stage="verifier", folder=Path(directory.name), workspace=dict(files={}, directories=[]),
                              plan=dict(task_instruction=task), criteria=checks)
        for case in (
            dict(argv=["sh", {"output": "undeclared"}]),
            dict(argv=["sh", {"output": "quantity", "path": "../one"}]),
            dict(argv=["sh", {"output": "quantity"}], implicit_files=[{"output": "quantity"}]),
            dict(argv=["sh"], implicit_files=["input"]),
            dict(argv=["sh", {"fixture": "undeclared"}]),
            dict(argv=["sh", {"workspace": "missing"}]),
            dict(argv=["sh", {"output": "quantity", "path": "a"}, {"output": "quantity", "path": "b"}]),
            dict(shell="echo data", implicit_files=[{"fixture": "tool"}]),
        ):
            item = criterion("return results['case'].returncode == 0", cases={"case": case}, fixtures={"tool": "private"})
            with self.subTest(case=case):
                with self.assertRaises(CheckerError) as err:
                    compile_suite(ctx, dict(checks={"quantity": item}), "rejected")
                self.assertEqual(err.exception.rule, "quantity")

    def test_custom_checks_preserve_embedded_multiline_data(self):
        text = "one\ntwo\n"
        body = 'return results["sample"].stdout.decode() == """' + text + '"""'
        source = criteria_source({"probe": criterion(body, cases={"sample": dict(shell="printf 'one\\ntwo\\n'")})})
        literals = [node.value for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Constant)]
        self.assertIn(text, literals)
        with self.assertRaises(SyntaxError):
            criteria_source({"invalid": criterion("if : return True")})

    def test_legacy_shared_scope_is_rejected(self):
        spec = dict(checks={"c": criterion("return len(handoff('out')) > 0")})
        canonical = verifier_schema({"c": {}})
        validate(canonical, spec)
        for field, value in (("helpers", ""), ("fixtures", {})):
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate(canonical, {**spec, field: value})

    def test_decimal_thresholds(self):
        for limits, values in (
            (["-0.02", "0.01"], [False, True, True, True, False]),
            (["-0.02", None], [False, True, True, True, True]),
            ([None, "0.01"], [True, True, True, True, False]),
        ):
            for value, expected in zip(("-0.021", "-0.02", "0", "0.01", "0.011"), values):
                self.assertIs(compare(limits, Decimal(value)), expected)
            self.assertFalse(compare(limits, Decimal("NaN")))

    def test_repair_shares_the_same_unbound_check_protocol(self):
        rules = dict(shape=dict(text="A record."), content=dict(text="Positive value."))
        task = dict(deliverables={"a": dict(type="file", output_schema={"type": "object"})}, success_criteria=rules)
        inputs = dict(task_instruction=task, phase="repair", requests=repair_requests(["content"]))
        check = criterion("return handoff('a')['value'] > 0")
        patch = dict(checks=dict(content=check))
        native = response_schema("refinement", inputs)
        self.assertEqual(decode(encode(patch, native), native), patch)
        with self.assertRaises(ValueError):
            validate(native, dict(checks=dict(content=check, shape=check)))
        for role, schema, reply in (
            ("refinement", native, patch),
            ("verifier", response_schema("verifier", dict(task_instruction=task)),
             dict(checks=dict(content=check, shape=check))),
        ):
            validate(schema, reply)
            old = dict(check, output_scope="criterion")
            with self.subTest(role=role), self.assertRaises(ValueError):
                validate(schema, dict(reply, checks=dict(reply["checks"], content=old)))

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
            with patch.object(runner, "limits_for", side_effect=failure), patch.dict(runner.sys.modules, rewardkit=SimpleNamespace()):
                with self.assertRaisesRegex(RuntimeError, "decoy"):
                    runner.evaluate(Path(tmp), None, "real")
            self.assertEqual(json.loads((Path(tmp) / "checker-error.json").read_text()),
                             {"failed_rule": "real", "error_type": "RuntimeError", "lineno": None})

    def test_worker_failures_distinguish_submission_and_infrastructure(self):
        rk = SimpleNamespace(WorkerSetupError=type("WorkerSetupError", (RuntimeError,), {}),
                             WorkerError=type("WorkerError", (RuntimeError,), {}))
        cases = dict(rule=dict(test=dict(argv=["program"])))
        with (TemporaryDirectory() as tmp, patch.object(runner, "LOGS", Path(tmp)),
              patch.object(runner, "_cases", cases), patch.dict(runner.sys.modules, rewardkit=rk),
              patch.object(runner, "limits_for", return_value=None),
              patch.object(runner, "_execute_case") as execute):
            execute.side_effect = rk.WorkerError("submission exceeded output limit")
            self.assertFalse(runner.evaluate(Path(tmp), None, "rule")["score"])
            self.assertFalse((Path(tmp) / "checker-error.json").exists())
            execute.side_effect = rk.WorkerSetupError("setup failed")
            with self.assertRaises(rk.WorkerSetupError):
                runner.evaluate(Path(tmp), None, "rule")
            self.assertEqual(json.loads((Path(tmp) / "checker-error.json").read_text()),
                             dict(failed_rule="rule", case_id="test", error_type="WorkerSetupError",
                                  infrastructure=True, lineno=None))

    def test_infrastructure_failure_does_not_blame_checker(self):
        with patch("terminaltaskgenesis.harness.runtime.execute", side_effect=InfrastructureError("transport offline")):
            with self.assertRaises(InfrastructureError):
                grade(SimpleNamespace(), Suite({}, "image", Path(".")), Path("."), "probe")

    def test_worker_setup_failure_uses_structured_diagnostic(self):
        suite = Suite({"checks": {"worker": {}}}, "image", Path("."))
        ctx = SimpleNamespace(event=lambda *args, **kw: None)
        for report, message, error in (
            ({"failed_rule": "worker", "infrastructure": True}, "", InfrastructureError),
            ({"failed_rule": "worker"}, "WorkerSetupError", CheckerError),
        ):
            with self.subTest(report=report), patch(
                "terminaltaskgenesis.harness.runtime.execute", return_value=Result(2, message, report)
            ), self.assertRaises(error):
                grade(ctx, suite, Path("."), "candidate")

    @unittest.skipUnless(os.getenv("TTG_REWARDKIT_DOCKER") == "1", "requires real Docker and build downloads")
    def test_real_rewardkit_cross_file_and_behavior_checks(self):
        # The same path has three different contents. A rerun must never change the submitted value.
        task = dict(
            objective="Increment the starting total, copy it into the second file and support a status query.",
            initial_state={"total": dict(type="file", description="Starting count.", content="2")},
            deliverables={
                "total": dict(type="file", description="Incremented count.", output_schema=dict(type="integer")),
                "copy": dict(type="file", description="Matching record.", output_schema=dict(
                    type="object", properties={"n": dict(type="integer")}, required=["n"], additionalProperties=False)),
                "tool": dict(type="file", description="Status and refresh command."),
            },
            runtime_outputs={"total": dict(type="file", description="Refresh status.", producer="tool",
                                           when="On refresh only.", output_schema=dict(type="boolean"))},
            success_criteria={k: dict(text=v) for k, v in (
                ("relation", "The submitted count and copy agree."),
                ("increment", "The submitted total is one above the original."),
                ("status", "The status query prints ready and exits 7."),
                ("refresh", "Refresh rewrites the count as true."),
            )},
        )
        validate_instruction(task)
        checks = {
            "relation": criterion("return handoff('total') == handoff('copy')['n']"),
            "increment": criterion("return handoff('total') == 1 + int((INPUTS / 'total').read_text())"),
            "status": criterion("r = results['status']\nreturn r.returncode == 7 and r.stdout == b'ready\\n'",
                                cases=dict(status=dict(argv=["sh", {"workspace": "tool"}, "status"]))),
            "refresh": criterion("r = results['run']\nreturn r.returncode == 0 and r.outputs['total'] is True",
                                 cases=dict(run=dict(argv=["sh", {"workspace": "tool"}, "refresh"],
                                                     implicit_files=[{"output": "total"}]))),
        }
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            ctx = SimpleNamespace(
                folder=folder, environment=folder / "environment", runtime=Docker(), stage="verifier",
                workspace=dict(base_image="debian:bookworm-slim", install="", directories=[], files={"total": "2"}),
                plan=dict(task_instruction=task), criteria=task["success_criteria"], artifacts=list(task["deliverables"]),
                event=lambda *a, **kw: None,
            )
            write_files(ctx.environment / "workspace", ctx.workspace["files"])
            spec = dict(checks=checks)
            suite = compile_suite(ctx, spec, "cross")
            tool = 'if [ "$1" = status ]; then echo ready; exit 7; fi\necho true > total'
            base = dict(tool=tool, total="3", copy='{"n":3}')
            for label, data, failed in [
                ("good", base, set()),
                ("disagree", dict(base, copy='{"n":4}'), {"relation"}),
                ("schema", dict(base, copy='{"n":3,"extra":1}'), None),
                ("missing", dict(tool=tool, copy='{"n":2}'), None),
                ("wrong-status", dict(base, tool=tool.replace("exit 7", "exit 0")), {"status"}),
                ("bad-refresh", dict(base, tool=tool.replace("echo true", "echo 1")), {"refresh"}),
            ]:
                with self.subTest(label=label):
                    write_files(folder / label, data)
                    grades = grade(ctx, suite, folder / label, label)
                    if failed is None:
                        self.assertEqual(grades, {})
                    else:
                        self.assertEqual(set(grades), set(checks))
                        self.assertEqual({k for k, passed in grades.items() if not passed}, failed)

    @unittest.skipUnless(os.getenv("TTG_REWARDKIT_DOCKER") == "1", "requires real Docker and build downloads")
    def test_real_rewardkit_structured_handoff_and_runtime_output(self):
        count = dict(type="integer", description="Number of accepted records.")
        summary = dict(type="object", description="Record totals.", properties={"count": count},
                       required=["count"], additionalProperties=False)
        record = dict(type="object", description="A calibration reading.", required=["value", "unit"],
                      properties=dict(value=dict(type=["number", "null"], minimum=-0.5, maximum=1,
                                                 description="Calibrated value, if available."),
                                      unit=dict(type="string", enum=["A", "B"], description="Sensor unit.")),
                      additionalProperties=False)
        samples = dict(type="array", minItems=1, maxItems=2, items=record, description="Calibration readings.")
        report = dict(type="object", description="Result.", properties={"summary": summary, "samples": samples},
                      required=["summary"], additionalProperties=False)
        criteria = {
            "handoff": dict(text="The submitted report accepts one record."),
            "runtime": dict(text="The regenerated report accepts one record."),
            "related": dict(text="The regenerated count is positive."),
            "format": dict(text="The submitted report is present in the declared format."),
        }
        task = dict(
            objective="Submit the report and regenerate it using sh tool.", initial_state={},
            deliverables={"tool": dict(type="file", description="Generator."),
                          "report": dict(type="file", description="Submitted report.", output_schema=report)},
            runtime_outputs={"report": dict(type="file", producer="tool", description="Regenerated report.",
                                            output_schema=report)},
            success_criteria=criteria,
        )
        planning = response_schema("planning", {})
        task = decode(encode(dict(task_instruction=task), planning), planning)["task_instruction"]
        validate_instruction(task)
        criteria = task["success_criteria"]

        def regenerate(condition):
            return criterion("r = results['refresh']\n"
                             "return r.returncode == 0 and r.outputs['report']['summary']['count'] " + condition,
                             cases=dict(refresh=dict(shell="rm -f report && sh tool",
                                                     implicit_files=[{"output": "report"}])))

        checks = dict(
            format=criterion(dict(type="builtin", function="file_exists", args={"path": "report"})),
            handoff=criterion("return handoff('report')['summary']['count'] == 1"),
            related=regenerate("> 0"),
            runtime=regenerate("== 1"),
        )
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            events = []
            ctx = SimpleNamespace(
                folder=folder, environment=folder / "environment", runtime=Docker(), stage="verifier",
                workspace=dict(base_image="debian:bookworm-slim", install="", directories=[], files={}),
                plan=dict(task_instruction=task), criteria=criteria, artifacts=list(task["deliverables"]),
                event=lambda action, **data: events.append((action, data)),
            )
            write_files(ctx.environment / "workspace", {})
            spec = dict(checks=checks)
            suite = compile_suite(ctx, spec, "initial")
            submission = folder / "submitted"
            good = '{"summary":{"count":1}}'

            def readings(*values):
                return json.dumps(dict(summary=dict(count=1), samples=list(values)))

            first = dict(value=-0.5, unit="A")
            last = dict(value=1, unit="B")

            for label, saved, produced, expected in (
                ("valid", good, good, (True, True)),
                ("nullable", readings(dict(first, value=None)), readings(first, last), (True, True)),
                ("enum", readings(dict(first, unit="C")), good, (False, True)),
                ("range", readings(dict(first, value=-0.51)), good, (False, False)),
                ("length", readings(), good, (False, False)),
                ("presence", readings(dict(unit="A")), good, (False, False)),
                ("runtime-range", good, readings(dict(last, value=1.1)), (True, False)),
                ("runtime-length", good, readings(first, first, last), (True, False)),
                ("runtime-null", good, readings(dict(first, value="null")), (True, False)),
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
                    if expected[0]:
                        self.assertEqual(scores, dict(handoff=True, format=True, runtime=expected[1],
                                                      related=expected[1] or label == "wrong-count"))
                    else:
                        self.assertEqual(scores, {})
                        self.assertEqual(events[-1][1]["precheck"]["kind"], "output_schema")
                        self.assertEqual(events[-1][1]["rewardkit"]["criteria"], [])
                    self.assertEqual(events[-1][1]["rewardkit"]["score"], float(all(expected)))
                    self.assertEqual((submission / "report").read_text(), saved)

            # Precheck runs even when no business check reads the submitted file.
            unchecked = {k: criterion("return bool(handoff('tool'))") for k in checks}
            independent = compile_suite(ctx, dict(spec, checks=unchecked), "independent")
            self.assertEqual(grade(ctx, independent, submission, "valid-unread"), dict.fromkeys(checks, True))
            write_files(submission, {"report": "false"})
            self.assertEqual(grade(ctx, independent, submission, "invalid-unread"), {})
            self.assertEqual(events[-1][1]["precheck"]["path"], "report")

    @unittest.skipUnless(os.getenv("TTG_REWARDKIT_DOCKER") == "1", "requires real Docker and build downloads")
    def test_real_rewardkit_invocation_remaps_inputs_and_collects_all_logical_outputs(self):
        task = dict(
            objective="Weigh a shipment, write its net mass and label, and issue a receipt naming the input paths.",
            initial_state={"tare": dict(type="file", description="Packaging mass.", content="5"),
                           "cartons": dict(type="directory", description="Gross mass in lot/mass.")},
            deliverables={"weigh": dict(type="file", description="Shell script.")},
            runtime_outputs={
                "report/data/net": dict(type="file", producer="weigh", description="Net mass times the scale.",
                                        output_schema=dict(type="integer")),
                "report/label": dict(type="file", producer="weigh", description="Label from stdin."),
                "receipt": dict(type="file", producer="weigh", description="Input paths, separated by a colon."),
            },
            invocation=dict(argv=[
                "sh", {"deliverable": "weigh"},
                {"input_file": "tare", "variable": True, "replaceable": True},
                {"input_dir": "cartons", "variable": True, "replaceable": True},
                {"output_dir": "report", "variable": True}, {"output_file": "receipt", "variable": True},
                {"parameter": "scale", "default": "1", "choices": ["1", "2"]},
            ], stdin=True),
            success_criteria={"shipment": dict(text="Report scaled net mass, label and the correct source paths.")},
        )
        validate_instruction(task)
        check = criterion(
            """def matches(case, net, label, receipt):
    r = results[case]
    return (r.returncode == 0 and r.outputs["report/data/net"] == net
            and r.outputs["report/label"] == label and r.outputs["receipt"] == receipt)
return (matches("base", 18, b"dock", b"tare:cartons")
        and matches("replaced", 39, b"rail", b"tare:cartons")
        and matches("moved", 78, b"port", b"other tare:new cartons"))""",
            fixtures={"private/offset": "3", "shipment/lot/mass": "42"},
            cases={
                "base": dict(stdin="dock\n"),
                "replaced": dict(stdin="rail\n", args={"tare": {"fixture": "private/offset"},
                                                       "cartons": {"fixture": "shipment"}}),
                "moved": dict(stdin="port\n", args={
                    "tare": {"fixture": "private/offset", "path": "other tare"},
                    "cartons": {"fixture": "shipment", "path": "new cartons"},
                    "report": "new report", "receipt": "new ticket", "scale": "2",
                }),
            },
        )
        spec = dict(checks={"shipment": check})
        canonical = response_schema("verifier", {"task_instruction": task})
        self.assertEqual(decode(encode(spec, canonical), canonical), spec)
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            ctx = SimpleNamespace(
                folder=folder, environment=folder / "environment", runtime=Docker(), stage="verifier",
                workspace=dict(base_image="debian:bookworm-slim", install="", directories=["cartons", "cartons/lot"],
                               files={"tare": "5", "cartons/lot/mass": "23"}),
                plan=dict(task_instruction=task), criteria=task["success_criteria"], artifacts=["weigh"],
                event=lambda *a, **kw: None,
            )
            baseline = ctx.environment / "workspace"
            write_files(baseline, ctx.workspace["files"])
            suite = compile_suite(ctx, spec, "invocation")
            script = """set -eu
read -r label
tare=$(cat "$1")
mass=$(cat "$2/lot/mass")
mkdir -p "$3/data"
echo "$(( (mass - tare) * $5 ))" > "$3/data/net"
printf '%s' "$label" > "$3/label"
printf '%s:%s' "$1" "$2" > "$4"
"""
            for test, command, expected in (
                ("ok", script, True),
                ("ignores-path", script.replace('> "$4"', '> receipt'), False),
                ("bad-type", script.replace('echo "$(( (mass - tare) * $5 ))"', 'echo true'), False),
            ):
                with self.subTest(test=test):
                    write_files(folder / test, {"weigh": command})
                    self.assertEqual(grade(ctx, suite, folder / test, test), {"shipment": expected})
            for path, content in ctx.workspace["files"].items():
                self.assertEqual((baseline / path).read_text(), content)

    @unittest.skipUnless(os.getenv("TTG_REWARDKIT_DOCKER") == "1", "requires real Docker and build downloads")
    def test_real_rewardkit_per_run_output_mapping(self):
        kinds = {"quantity": "integer", "state": "boolean"}
        criteria = {"quantity": dict(text="One item when ready."), "state": dict(text="Ready is true.")}
        task = dict(
            objective="Run sh tool COUNT_PATH STATE_PATH to write the count and readiness.",
            initial_state={"input": dict(type="file", description="Source.", content="original")},
            deliverables={key: dict(type="file", description=key) for key in ("tool", "probe")},
            runtime_outputs={key: dict(type="file", producer="tool", description=key,
                                      output_schema=dict(type=kind, description=key)) for key, kind in kinds.items()},
            success_criteria=criteria,
        )
        validate_instruction(task)
        checks = dict(
            quantity=criterion("""result = results["both"]
assert result.outputs["input"] == b"original"
if "state" not in result.outputs:
    return False
return (results["single"].outputs["quantity"] == b"1\\n" and result.outputs["quantity"] == 1
        and result.outputs["state"])""", cases=dict(
                both=dict(argv=["sh", {"workspace": "tool"}, {"output": "quantity", "path": "one"},
                                {"output": "state", "path": "two's $ file"}],
                          implicit_files=[{"output": "input"}]),
                single=dict(argv=["sh", {"workspace": "tool"},
                                  {"output": "quantity", "path": "another", "raw": True}, "ignored"]),
            )),
            state=criterion("""state = results["single"].outputs
return "state" in state and state["state"]""",
                            cases=dict(single=dict(argv=["sh", {"workspace": "tool"}, "quantity", {"output": "state"}]))),
        )
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            ctx = SimpleNamespace(
                folder=folder, environment=folder / "environment", runtime=Docker(), stage="verifier",
                workspace=dict(base_image="debian:bookworm-slim", install="", directories=[], files={"input": "original"}),
                plan=dict(task_instruction=task), criteria=criteria, artifacts=list(task["deliverables"]),
                event=lambda *args, **kwargs: None,
            )
            write_files(ctx.environment / "workspace", ctx.workspace["files"])
            suite = compile_suite(ctx, dict(checks=checks), "mapped")

            def score(name, quantity="1", state="true"):
                script = f'echo {quantity} > "$1"\n'
                if state is not None:
                    script += f'echo {state} > "$2"\n'
                handoff = folder / name
                write_files(handoff, dict(tool=script, probe=name))
                return grade(ctx, suite, handoff, name)

            with ThreadPoolExecutor(max_workers=2) as pool:
                valid = pool.submit(score, "valid")
                # JSON true equals 1 in Python, but violates the integer schema.
                invalid = pool.submit(score, "wrong-type", "true")
                self.assertEqual(valid.result(), dict(quantity=True, state=True))
                self.assertEqual(invalid.result(), dict(quantity=False, state=True))
            for name, value in (("missing", None), ("wrong-sibling-type", "1")):
                self.assertEqual(score(name, state=value), dict(quantity=False, state=False))

    @unittest.skipUnless(os.getenv("TTG_REWARDKIT_DOCKER") == "1", "requires real Docker and build downloads")
    def test_real_rewardkit_worker_scoring_and_exceptions(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            events = []
            checks = {
                "kind": criterion(dict(type="builtin", function="json_key_equals",
                                       args=dict(path="record", key="valid", expected=True))),
                "worker": criterion(
                    """result = results["probe"]
assert isinstance(result.stdout, bytes) and isinstance(result.stderr, str)
if result.returncode:
    return False
return (result.stderr.strip() == 'worker diagnostic' and result.outputs['proof'] == fixture('expected'))""",
                    cases=dict(probe=dict(
                        argv=["sh", {"workspace": "command"}, {"fixture": "cases/probe-input"},
                              {"fixture": "cases/additional input"}, {"workspace": "source"}, "cases/private"],
                        implicit_files=[{"fixture": "cases/fixed"}, {"output": "proof"}], stdin="line\n")),
                    fixtures={"expected": "ok", "cases/probe-input": "sample", "cases/additional input": "extra",
                              "cases/fixed": "implicit", "cases/private": "not requested"},
                ),
                "measure": criterion("""assert (INPUTS / 'reading').read_text() == '1.00'
from decimal import InvalidOperation
try:
    return Decimal(handoff('reading').decode())
except (InvalidOperation, UnicodeError):
    return None"""),
                "error": criterion(
                    """if handoff("trigger"):
    raise RuntimeError("controlled checker failure")
result = results["probe"]
return result.returncode == 9 and 'proof' not in result.outputs""",
                    cases=dict(probe=dict(
                        shell='test "$(cat cases/probe-input)" = other && exit 9',
                        implicit_files=[{"fixture": "cases/probe-input"}, {"output": "proof"}])),
                    fixtures={"cases/probe-input": "other"},
                ),
            }
            # Verify that installing RewardKit does not replace the task's system interpreter.
            workspace = dict(
                base_image="debian:bookworm-slim",
                install="apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y "
                "--no-install-recommends bash python3 && rm -rf /var/lib/apt/lists/*",
                directories=["source"], files={"source/start": "ok", "reading": "1.00"},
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
            ctx.plan = dict(task_instruction=dict(
                initial_state={"source": dict(type="directory"), "reading": dict(type="file", content="1.00")},
                deliverables={p: dict(type="file") for p in ctx.artifacts}, success_criteria=ctx.criteria,
                runtime_outputs={"proof": dict(type="file", producer="command", when="On success.")},
            ))
            canonical = response_schema("verifier", ctx.plan)
            spec = dict(checks=checks)
            wire = encode(spec, canonical)
            decoded = decode(wire, canonical)
            self.assertEqual(decoded, spec)
            suite = compile_suite(ctx, decoded, "initial")
            check_boundaries(ctx, suite, "verifier")
            empty = grade(ctx, suite, folder / "empty", "empty")
            self.assertEqual(empty, {})
            self.assertEqual(events[-1][1]["precheck"]["kind"], "missing")
            submission = folder / "submitted"
            # A missing in-place edit must not inherit the passing starter value.
            write_files(submission, dict(record='{"valid": true}'))
            partial = grade(ctx, suite, submission, "partial")
            self.assertEqual(partial, {})
            self.assertEqual(events[-1][1]["rewardkit"], {"score": 0, "criteria": []})
            command = """set -e
test "$(id -u)" != 0
test "$(command -v python3)" = /usr/bin/python3
test ! -r /tests/fixtures/worker/expected
test ! -r /tests/fixtures/worker/cases/probe-input
test ! -e /app/expected
test ! -e /app/cases/private
test "$(cat "$1")" = sample
test "$(cat "$2")" = extra
test "$(cat cases/fixed)" = implicit
test "$3" = source
test "$4" = cases/private
read -r line
test "$line" = line
printf 'worker diagnostic' >&2
test ! -w /logs/verifier
test /app/command -ef command
mkdir nested
cd nested
cat "/app/$3/start" > /app/proof
"""
            write_files(submission, dict(record='{"valid": true}', command=command, reading="1.10", trigger=""))
            self.assertEqual(grade(ctx, suite, submission, "valid"), dict.fromkeys(checks, True))
            self.assertFalse((submission / "cases").exists())
            self.assertEqual(events[-1][1]["rewardkit"]["score"], 1)
            write_files(submission, dict(record="{", command="exit 2", reading="1.11"))
            failures, observations = {}, {}
            self.assertEqual(grade(ctx, suite, submission, "bad", observations=failures, worker_evidence=observations),
                             dict(kind=False, worker=False, measure=False, error=True))
            self.assertEqual(set(failures), {"kind", "worker", "measure"})
            worker = json.loads(failures["worker"]["reason"])
            executed, = observations["worker"]["workers"]
            self.assertEqual(executed["case_id"], "probe")
            self.assertEqual(executed["exit_code"], 2)
            self.assertEqual(executed["command"],
                             "sh command cases/probe-input 'cases/additional input' source cases/private")
            self.assertIn("return False", worker["return_context"])
            self.assertEqual(failures["measure"]["reason"], "Measured 1.11")
            write_files(submission, {"trigger": "error"})
            with self.assertRaises(CheckerError) as error:
                grade(ctx, suite, submission, "fault")
            self.assertEqual(error.exception.rule, "error")
            diagnostic = error.exception.diagnostic
            self.assertEqual(diagnostic["error_type"], "RuntimeError")
            lines = (suite.folder / "criteria/checks.py").read_text().splitlines()
            self.assertIn("raise RuntimeError", lines[diagnostic["lineno"] - 1])
            self.assertNotIn("controlled checker failure", json.dumps(diagnostic))
            self.assertEqual(events[-1][0], "checker_error")
            self.assertEqual(events[-1][1]["rule"], "error")
            self.assertEqual(
                json.loads((suite.folder / "limits.json").read_text()), {"measure": ["0.9", "1.1"]}
            )
