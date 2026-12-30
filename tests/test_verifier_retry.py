"""Criterion-local verifier validation before any Docker build or retry."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from terminaltaskgenesis.agents.initial_verifier import CheckerError, InitialVerifier, compile_suite, criteria_source
from terminaltaskgenesis.harness.core import Problem, Run, Suite
from terminaltaskgenesis.protocols.schemas import InvalidResponse, response_schema, validate
from terminaltaskgenesis.protocols.wire import decode, encode, prepare


def custom(source, cases=None, fixtures=None):
    return dict(check=dict(type="custom", source=source), cases=cases or {}, fixtures=fixtures or {})


class VerifierRetryTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        ctx = self.ctx = Run(Path(directory.name), "test", None, Mock())
        ctx.stage = "verifier"
        ctx.environment = ctx.folder / "environment"
        (ctx.environment / "workspace").mkdir(parents=True)
        ctx.workspace = dict(files={}, directories=[], install="", base_image="unused")
        ctx.runtime.build.return_value = "private"
        ctx.plan = dict(
            task_instruction=dict(
                objective="Submit the two files.", initial_state={}, runtime_outputs={},
                deliverables={k: dict(type="file", description=k) for k in ("left", "right")},
                success_criteria={k: dict(text=k) for k in ("left", "right")},
            ),
        )
        self.left = custom("return handoff('left') == fixture('expected')", fixtures={"expected": "ok"})
        self.right = custom("return bool(handoff('right'))")
        self.spec = dict(checks={"left": self.left, "right": self.right})
        self.records = ctx.folder / "verifier-syntax"

    def run_stage(self, *replies):
        self.ctx.ask = Mock(side_effect=replies)
        InitialVerifier().run(self.ctx)

    def read(self, file):
        return json.loads((self.records / file).read_text())

    def test_rejects_syntax_unknown_globals_constant_and_obsolete_api(self):
        for body in ("break", "return True", "return False", "pass", "x=1\nreturn True",
                     "return bool(fixture('absent'))", "return results['undeclared'].returncode == 0",
                     "return missing(results)", "return any(x > limit for x in [])",
                     "def inner():\n    return unknown\nreturn inner()", "return run(workspace, [])",
                     "return results['id'].files['name']", "import subprocess\nreturn subprocess.run([])"):
            with self.subTest(body=body), self.assertRaises(SyntaxError):
                criteria_source({"item": custom(body)})

    def test_valid_first_response_compiles_without_running_generated_code(self):
        self.left["check"]["source"] = (
            "import unavailable_during_compilation\n"
            "def positive(items):\n    return all(x > 0 for x in items)\n"
            "if not handoff('left'):\n    return False\nreturn positive([1,2])"
        )
        self.run_stage(self.spec)
        self.ctx.ask.assert_called_once()
        inputs = self.ctx.ask.call_args.kwargs
        self.assertEqual(set(inputs), {"task_instruction", "workspace", "previous", "feedback"})
        self.assertEqual(inputs["task_instruction"], self.ctx.plan["task_instruction"])
        self.ctx.runtime.build.assert_called_once()
        self.assertEqual(self.read("raw-00.json"), self.read("final.json"))
        self.assertFalse((self.records / "errors-00.json").exists())

    def test_build_does_not_grade_an_empty_submission(self):
        self.run_stage(self.spec)
        self.ctx.runtime.execute.assert_not_called()
        self.assertFalse((self.ctx.folder / "empty").exists())
        self.assertEqual(self.ctx.history[-1]["action"], "initial_verifier")

    def test_only_invalid_python_and_shell_repaired_and_retry_recorded(self):
        bad = custom("return results['a'].returncode == 0", {"a": {"shell": "if then"}})
        self.spec["checks"]["left"] = custom("if True:\n    continue")
        first = {"checks": {"left": bad}}
        second = {"checks": {"left": self.left}}
        self.run_stage(self.spec, first, second)
        self.assertEqual([c.args[0] for c in self.ctx.ask.call_args_list],
                         ["verifier", "verifier_repair", "verifier_repair"])
        inputs = self.ctx.ask.call_args_list[1].kwargs
        self.assertEqual(set(inputs), {"task_instruction", "previous", "errors"})
        self.assertEqual(inputs["task_instruction"], self.ctx.plan["task_instruction"])
        self.assertEqual(inputs["previous"], {"checks": {"left": self.spec["checks"]["left"]}})
        errors = inputs["errors"]
        self.assertEqual(errors, self.read("errors-00.json"))
        self.assertEqual([(e["field"], e["rule"]) for e in errors], [("checks", "left")])
        self.assertEqual(errors[0]["lineno"], 2)
        self.assertEqual(errors[0]["source"], self.spec["checks"]["left"]["check"]["source"])
        self.assertEqual(errors[0]["error_type"], "SyntaxError")
        self.assertIn("offset", errors[0])
        self.assertEqual(self.read("raw-00.json"), self.spec)
        self.assertEqual(self.read("raw-01.json"), first)
        self.assertEqual(self.read("raw-02.json"), second)
        self.assertEqual(self.read("errors-01.json")[0]["source"], "if then")
        self.assertEqual(self.read("final.json"), self.ctx.initial.files)
        self.assertEqual(self.ctx.initial.files, dict(checks={"left": self.left, "right": self.right}))
        self.ctx.runtime.build.assert_called_once()
        self.ctx.runtime.execute.assert_not_called()
        self.assertEqual([e["action"] for e in self.ctx.history if e["action"].startswith("verifier_syntax")],
                         ["verifier_syntax_error", "verifier_syntax_retry"] * 2 + ["verifier_syntax_valid"])

    def test_exhaustion_keeps_all_errors_and_never_builds(self):
        self.spec["checks"]["left"] = custom("return (")
        bad = {"checks": {"left": custom("return foo")}}
        with self.assertRaises(Problem) as raised:
            self.run_stage(self.spec, bad, bad)
        self.assertEqual(raised.exception.target, "verifier")
        self.assertIn("left", str(raised.exception))
        self.assertEqual(self.ctx.ask.call_count, 3)
        self.assertEqual(self.read("errors-02.json")[0]["source"], "return foo")
        self.assertFalse((self.records / "final.json").exists())
        self.ctx.runtime.build.assert_not_called()

    def test_zero_retries_keeps_diagnostic(self):
        self.ctx.verifier_syntax_retries = 0
        self.spec["checks"]["right"] = custom("from __future__ import annotations")
        with self.assertRaises(Problem):
            self.run_stage(self.spec)
        self.ctx.ask.assert_called_once()
        self.ctx.runtime.build.assert_not_called()
        error, = self.read("errors-00.json")
        self.assertEqual((error["rule"], error["lineno"]), ("right", 1))

    def test_repair_cannot_replace_good_check(self):
        self.spec["checks"]["left"] = custom("if :")
        with self.assertRaises(Problem):
            self.run_stage(self.spec, {"checks": {"left": self.left, "right": self.right}})
        self.ctx.runtime.build.assert_not_called()
        self.assertEqual(self.ctx.ask.call_count, 2)

    def test_structural_error_does_not_request_syntax_repair(self):
        self.left["check"] = dict(type="builtin", function="file_contains", args={})
        with self.assertRaises(Problem):
            self.run_stage(self.spec)
        self.ctx.ask.assert_called_once()
        self.ctx.runtime.build.assert_not_called()

    def test_explicit_file_argument_survives_unrelated_local_repair(self):
        self.spec["checks"]["left"] = dict(cases={}, fixtures={}, check=dict(
            type="builtin", function="file_exists", args={"path": "right"}))
        self.spec["checks"]["right"] = custom("return (")
        self.run_stage(self.spec, {"checks": {"right": self.right}})
        source = (self.ctx.initial.folder / "criteria/checks.py").read_text()
        self.assertIn("rk.file_exists(name='left', **{'path': 'right'})", source)
        self.assertEqual(self.read("final.json")["checks"]["left"], self.spec["checks"]["left"])

    def test_check_ids_must_match_public_success_criteria_exactly(self):
        for ids in (("left",), ("left", "right", "extra"), ("left", "RIGHT")):
            with self.subTest(ids=ids):
                self.spec["checks"] = {key: self.left for key in ids}
                with self.assertRaisesRegex(Problem, "checks") as raised:
                    self.run_stage(self.spec)
                self.assertEqual(raised.exception.target, "verifier")
                self.ctx.ask.assert_called_once()
                self.ctx.runtime.build.assert_not_called()

    def test_copied_runner_is_compiled_before_build_and_never_sent_for_repair(self):
        def corrupt_copy(source, target):
            target.write_text("return True")

        with patch("terminaltaskgenesis.agents.initial_verifier.shutil.copyfile", side_effect=corrupt_copy):
            with self.assertRaisesRegex(Problem, "runner"):
                self.run_stage(self.spec)
        self.ctx.ask.assert_called_once()
        self.ctx.runtime.build.assert_not_called()
        self.assertFalse((self.records / "final.json").exists())

    def test_boundary_failure_does_not_trigger_another_syntax_repair(self):
        self.spec["checks"]["left"] = custom("return X")
        with patch("terminaltaskgenesis.agents.initial_verifier.check_boundaries",
                   side_effect=Problem("verifier", "boundary mismatch")):
            with self.assertRaisesRegex(Problem, "boundary mismatch"):
                self.run_stage(self.spec, dict(checks={"left": self.left}))
        self.assertEqual([call.args[0] for call in self.ctx.ask.call_args_list], ["verifier", "verifier_repair"])
        self.assertEqual(self.read("final.json")["checks"]["left"], self.left)
        self.assertFalse((self.records / "errors-01.json").exists())
        self.ctx.runtime.build.assert_called_once()

    def test_transport_failure_is_not_a_syntax_retry(self):
        self.spec["checks"]["left"] = custom("if :")
        with self.assertRaisesRegex(RuntimeError, "offline"):
            self.run_stage(self.spec, RuntimeError("offline"))
        self.assertEqual(self.ctx.ask.call_count, 2)

    def test_build_failure_is_not_a_syntax_retry(self):
        self.ctx.runtime.build.side_effect = RuntimeError("build failed")
        with self.assertRaisesRegex(RuntimeError, "build failed"):
            self.run_stage(self.spec)
        self.ctx.ask.assert_called_once()

    def test_case_reference_conflicts_are_rejected_before_build(self):
        for case, fixtures in [
            ({"argv": ["x", {"fixture": "absent"}]}, {}),
            ({"argv": ["x", {"output": "left"}, {"output": "right", "path": "left"}]}, {}),
            ({"argv": ["x", {"output": "left"}, {"output": "left", "path": "tmp"}]}, {}),
            ({"argv": ["x", {"fixture": "left"}]}, {"left": ""}),
            ({"argv": ["x", {"workspace": "left"}], "implicit_files": [{"workspace": "left"}]}, {}),
            ({"argv": ["x", {"output": "left", "path": "../out"}]}, {}),
            ({"argv": ["x", {"output": "undeclared"}]}, {}),
            ({"argv": ["x", {"workspace": "undeclared"}]}, {}),
            ({"argv": ["x"]}, {"dir": "", "dir/file": ""}),
        ]:
            self.left.update(cases={"a": case}, fixtures=fixtures)
            with self.subTest(case=case), self.assertRaises(Problem):
                compile_suite(self.ctx, self.spec, "never")
        self.ctx.runtime.build.assert_not_called()

    def public_command(self):
        task = self.ctx.plan["task_instruction"]
        task.update(
            initial_state={"source": dict(type="file", description="Input"),
                           "settings": dict(type="file", description="Immutable settings")},
            runtime_outputs={p: dict(type="file", description="Output", producer="left")
                             for p in ("dest/a", "dest/sub/b", "other")},
            invocation=dict(argv=["sh", {"deliverable": "left"}, {"input_file": "settings"},
                                  {"input_file": "source", "replaceable": True, "variable": True},
                                  {"parameter": "mode", "default": "one", "choices": ["one", "two"]},
                                  {"output_dir": "dest", "variable": True}]),
        )
        return task

    def test_generation_and_both_repairs_cannot_change_the_command(self):
        task = self.public_command()
        self.left["cases"] = {"base": {}, "edge": {"args": {
            "source": {"fixture": "expected", "path": "a b"}, "dest": "alt", "mode": "two",
        }}}
        affected = dict(checks=dict(left=self.left))
        for role, fields, value in (
            ("verifier", {}, self.spec),
            ("verifier_repair", dict(errors=[dict(rule="left")]), affected),
            ("refinement", dict(phase="repair", requests={"left": {}}), affected),
        ):
            schema = response_schema(role, dict(task_instruction=task, **fields))
            self.assertEqual(value, decode(encode(value, schema), schema))
            for invalid in (dict(argv=["other"]), dict(shell=":"), dict(implicit_files=[]),
                            dict(stdin="not declared"), dict(args={"settings": {"fixture": "x"}}),
                            dict(args={"left": "right"}), dict(args={"mode": "disabled"}),
                            dict(args={"dest/a": "elsewhere"}), dict(args={"dest": "../escape"})):
                entry = dict(self.left, cases={"test": invalid})
                reply = dict(checks={**value["checks"], "left": entry})
                with self.subTest(role=role, case=invalid), self.assertRaises(InvalidResponse):
                    validate(schema, reply)
        suite = compile_suite(self.ctx, self.spec, "compiled")
        compiled = json.loads((suite.folder / "cases.json").read_text())["left"]
        self.assertEqual(compiled["edge"]["argv"], ["sh", "left", "settings", "a b", "two", "alt"])
        for name, root in (("base", "dest"), ("edge", "alt")):
            paths = {r["output"]: r["path"] for r in compiled[name]["implicit_files"] if "output" in r}
            self.assertEqual(paths, {"dest/a": root + "/a", "dest/sub/b": root + "/sub/b", "other": "other"})
        self.assertEqual(self.left["cases"]["base"], {})

    def test_invalid_public_case_reference_is_a_checker_error_before_build(self):
        self.public_command()
        for args in ({"source": {"fixture": "absent"}}, {"source": {"path": "left"}},
                     {"source": {"path": "other"}}, {"dest": "settings/nested"},
                     {"source": {"path": "target"}, "dest": "target"}):
            self.left["cases"] = {"bad": dict(args=args)}
            with self.subTest(args=args):
                with self.assertRaises(CheckerError) as rejected:
                    compile_suite(self.ctx, self.spec, "rejected")
                self.assertEqual(rejected.exception.rule, "left")
        self.ctx.runtime.build.assert_not_called()

    def test_case_schema_native_wire_and_local_files(self):
        task = self.ctx.plan["task_instruction"]
        task["initial_state"] = {"data": {"type": "directory", "description": "inputs"}}
        task["runtime_outputs"] = {"stats": {"type": "file", "producer": "left", "description": "counts"}}
        self.left["cases"]["one"] = dict(argv=["left", {"workspace": "data"}, {"fixture": "expected"},
                                                {"output": "stats", "path": "alt/data"}], stdin="hello")
        self.right.update(cases={"one": {"shell": "cat expected", "implicit_files": [{"fixture": "expected"}]}},
                          fixtures={"expected": "different"})
        schema = response_schema("verifier", {"task_instruction": task})
        self.assertEqual(decode(encode(self.spec, schema), schema), self.spec)
        _, prompt = prepare(schema, "")
        for field in ("argv", "implicit_files", "fixture", "output", "shell"):
            self.assertIn(field, prompt)
        self.run_stage(self.spec)
        folder = self.ctx.initial.folder
        self.assertEqual(json.loads((folder / "cases.json").read_text())["left"], self.left["cases"])
        self.assertEqual((folder / "fixtures/left/expected").read_text(), "ok")
        self.assertEqual((folder / "fixtures/right/expected").read_text(), "different")

    def test_directed_repair_merges_active_suite_without_exposing_other_checks(self):
        ctx = self.ctx
        ctx.initial = Suite(self.spec, "baseline", ctx.folder)
        sibling = custom("return handoff('right') == b'other'")
        ctx.grader = Suite(dict(checks={"left": self.left, "right": sibling}), "active", ctx.folder)
        ctx.feedback = dict(target="verifier", criterion_ids=["left"],
                            feedback=dict(issue="left does not run", correction="Fix the call"))
        fixed = custom("return bool(handoff('left'))")
        self.run_stage(dict(checks={"left": fixed}))
        self.assertEqual(ctx.grader.files, dict(checks={"left": fixed, "right": sibling}))
        self.assertEqual(ctx.ask.call_args.kwargs["previous"], dict(checks={"left": self.left}))
        self.assertEqual(ctx.ask.call_args.kwargs["criterion_ids"], ["left"])
        self.assertEqual(ctx.ask.call_args.kwargs["feedback"], ctx.feedback["feedback"])
