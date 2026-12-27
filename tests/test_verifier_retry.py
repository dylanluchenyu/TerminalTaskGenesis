"""Local verifier syntax repair. No model, Docker or generated code execution."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from terminaltaskgenesis.agents.initial_verifier import InitialVerifier, criteria_source
from terminaltaskgenesis.harness.core import Problem, Run


def custom(source):
    return {"type": "custom", "source": source}


class VerifierRetryTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        ctx = self.ctx = Run(Path(directory.name), "test", None, Mock())
        ctx.stage = "verifier"
        ctx.verifier_syntax_retries = 2
        ctx.environment = ctx.folder / "environment"
        (ctx.environment / "workspace").mkdir(parents=True)
        ctx.workspace = dict(files={}, directories=[], install="", base_image="unused")
        ctx.runtime.build.return_value = "private"
        ctx.plan = dict(
            task_instruction=dict(
                objective="Submit the two files.", initial_state={}, runtime_outputs={},
                deliverables={k: dict(type="file", description=k) for k in ("left", "right")},
                success_criteria={k: dict(text=k, artifact=k, operator="eq") for k in ("left", "right")},
            ),
        )
        self.spec = dict(
            helpers="", fixtures={"expected": "ok"},
            checks={"left": custom("return True"), "right": custom("return False")},
        )
        self.records = ctx.folder / "verifier-syntax"
        self.grade = patch("terminaltaskgenesis.agents.initial_verifier.grade")
        self.addCleanup(self.grade.stop)
        self.probe = self.grade.start()

    def run_stage(self, *replies):
        self.ctx.ask = Mock(side_effect=replies)
        InitialVerifier().run(self.ctx)

    def read(self, file):
        return json.loads((self.records / file).read_text())

    def test_compile_rejects_illegal_control_flow_and_combined_source(self):
        for body, helpers in (("break", ""), ("return True", "return False"),
                              ("return True", "from __future__ import annotations")):
            with self.subTest(body=body, helpers=helpers), self.assertRaises(SyntaxError):
                criteria_source({"item": custom(body)}, helpers, {})

    def test_valid_first_response_is_compiled_without_running_the_helpers(self):
        self.spec["helpers"] = "import nonexistent_dependency_for_compilation_test"
        self.run_stage(self.spec)
        self.ctx.ask.assert_called_once()
        inputs = self.ctx.ask.call_args.kwargs
        self.assertEqual(set(inputs), {"task_instruction", "workspace", "previous", "feedback"})
        self.assertEqual(inputs["task_instruction"], self.ctx.plan["task_instruction"])
        self.ctx.runtime.build.assert_called_once()
        self.assertEqual(self.read("raw-00.json"), self.read("final.json"))
        self.assertFalse((self.records / "errors-00.json").exists())

    def test_repairs_only_invalid_fragments_and_records_each_round(self):
        self.spec["helpers"] = "def helper():\n    return 1}"
        self.spec["checks"]["left"] = custom("if True:\n    continue")
        first = {"helpers": "def helper():\n    return True", "checks": {"left": custom("return (")}}
        second = {"checks": {"left": custom("return helper()")}}
        self.run_stage(self.spec, first, second)
        self.assertEqual([c.args[0] for c in self.ctx.ask.call_args_list],
                         ["verifier", "verifier_repair", "verifier_repair"])
        inputs = self.ctx.ask.call_args_list[1].kwargs
        self.assertEqual(set(inputs), {"task_instruction", "previous", "errors"})
        self.assertEqual(inputs["task_instruction"], self.ctx.plan["task_instruction"])
        self.assertEqual(inputs["previous"], self.spec)
        errors = inputs["errors"]
        self.assertEqual(errors, self.read("errors-00.json"))
        self.assertEqual([(e["field"], e["rule"]) for e in errors], [("helpers", None), ("checks", "left")])
        self.assertEqual(errors[1]["lineno"], 2)
        self.assertEqual(errors[1]["source"], self.spec["checks"]["left"]["source"])
        for error in errors:
            self.assertTrue(error["message"])
            self.assertEqual(error["error_type"], "SyntaxError")
            self.assertIn("offset", error)
        self.assertEqual(self.read("raw-00.json"), self.spec)
        self.assertEqual(self.read("raw-01.json"), first)
        self.assertEqual(self.read("raw-02.json"), second)
        self.assertEqual([e["rule"] for e in self.read("errors-01.json")], ["left"])
        self.assertEqual(self.read("final.json"), self.ctx.initial.files)
        self.assertEqual(self.ctx.initial.files, dict(
            helpers=first["helpers"], fixtures=self.spec["fixtures"],
            checks=dict(self.spec["checks"], **second["checks"]),
        ))
        self.ctx.runtime.build.assert_called_once()
        self.probe.assert_called_once()
        self.assertEqual([e["action"] for e in self.ctx.history if e["action"].startswith("verifier_syntax")],
                         ["verifier_syntax_error", "verifier_syntax_retry"] * 2 + ["verifier_syntax_valid"])

    def test_exhaustion_keeps_all_errors_and_never_builds(self):
        self.spec["helpers"] = "return 1"
        with self.assertRaises(Problem) as raised:
            self.run_stage(self.spec, {"helpers": "return 2"}, {"helpers": "return 3"})
        self.assertEqual(raised.exception.target, "verifier")
        self.assertIn("helpers", str(raised.exception))
        self.assertEqual(self.ctx.ask.call_count, 3)
        self.assertEqual(self.read("errors-02.json")[0]["source"], "return 3")
        self.assertFalse((self.records / "final.json").exists())
        self.ctx.runtime.build.assert_not_called()
        self.probe.assert_not_called()

    def test_zero_retries_records_assembled_failure_in_fragment_coordinates(self):
        self.ctx.verifier_syntax_retries = 0
        self.spec["helpers"] = "from __future__ import annotations"
        with self.assertRaises(Problem):
            self.run_stage(self.spec)
        self.ctx.ask.assert_called_once()
        self.ctx.runtime.build.assert_not_called()
        error, = self.read("errors-00.json")
        self.assertEqual((error["field"], error["lineno"]), ("helpers", 1))

    def test_repair_cannot_replace_good_check(self):
        self.spec["checks"]["left"] = custom("if :")
        patch_both = {"checks": {"left": custom("return True"), "right": custom("return True")}}
        with self.assertRaises((ValueError, Problem)):
            self.run_stage(self.spec, patch_both)
        self.ctx.runtime.build.assert_not_called()
        self.assertEqual(self.ctx.ask.call_count, 2)

    def test_structural_error_does_not_request_syntax_repair(self):
        self.spec["checks"]["left"] = dict(type="builtin", function="file_contains", args={})
        with self.assertRaises(Problem):
            self.run_stage(self.spec)
        self.ctx.ask.assert_called_once()
        self.ctx.runtime.build.assert_not_called()

    def test_file_target_is_bound_from_the_task_after_local_repair(self):
        self.spec["checks"]["left"] = dict(type="builtin", function="file_exists", args={})
        self.spec["checks"]["right"] = custom("return (")
        self.run_stage(self.spec, {"checks": {"right": custom("return False")}})
        source = (self.ctx.initial.folder / "criteria/checks.py").read_text()
        self.assertIn("rk.file_exists(name='left', **{'path': 'left'})", source)
        self.assertEqual(self.read("final.json")["checks"]["left"], self.spec["checks"]["left"])

    def test_check_ids_must_match_public_success_criteria_exactly(self):
        for ids in (("left",), ("left", "right", "extra"), ("left", "RIGHT")):
            with self.subTest(ids=ids):
                self.spec["checks"] = {key: custom("return True") for key in ids}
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

    def test_runtime_checker_failure_does_not_trigger_another_syntax_repair(self):
        self.spec["helpers"] = "def read():\n    return workspace}"
        patch = {"helpers": "def read():\n    return workspace"}
        self.spec["checks"]["left"] = custom("return read().is_dir()")
        self.probe.side_effect = Problem("verifier", "NameError in the submitted checker")
        with self.assertRaisesRegex(Problem, "NameError"):
            self.run_stage(self.spec, patch)
        self.assertEqual([call.args[0] for call in self.ctx.ask.call_args_list], ["verifier", "verifier_repair"])
        self.assertEqual(self.read("final.json")["helpers"], patch["helpers"])
        self.assertFalse((self.records / "errors-01.json").exists())
        self.ctx.runtime.build.assert_called_once()

    def test_transport_failure_is_not_a_syntax_retry(self):
        self.spec["helpers"] = "if :"
        with self.assertRaisesRegex(RuntimeError, "offline"):
            self.run_stage(self.spec, RuntimeError("offline"))
        self.assertEqual(self.ctx.ask.call_count, 2)
        self.ctx.runtime.build.assert_not_called()

    def test_build_failure_is_not_a_syntax_retry(self):
        self.ctx.runtime.build.side_effect = RuntimeError("build failed")
        with self.assertRaisesRegex(RuntimeError, "build failed"):
            self.run_stage(self.spec)
        self.ctx.ask.assert_called_once()
        self.ctx.runtime.build.assert_called_once()
