"""Check the frozen package without running the submitted code or building any image."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from terminaltaskgenesis.agents.initial_verifier import compile_suite
from terminaltaskgenesis.agents.plan_agent import public_condition, render_instruction
from terminaltaskgenesis.harness.core import PASS, Run, Submission, digest
from terminaltaskgenesis.harness.task import freeze


class TaskExportTests(unittest.TestCase):
    def test_private_explanation_uses_final_checks_and_public_bounds(self):
        with TemporaryDirectory() as tmp:
            ctx = Run(Path(tmp), "Report", None, Mock())
            ctx.runtime.build.return_value = "unused"
            ctx.environment = ctx.folder / "environment"
            (ctx.environment / "workspace").mkdir(parents=True)
            ctx.workspace = dict(files={}, install="", base_image="unused")
            ctx.idea = dict(task_idea="Inspect a report.", materials={})
            task = dict(
                objective="Produce a report.", initial_state={}, runtime_outputs={},
                deliverables={"out.json": dict(type="file", description="Report")},
                success_criteria={
                    "flag": dict(text="Disable the flag.", artifact="out.json", operator="eq"),
                    "rate": dict(text="Report the rate.", artifact="out.json", operator="eq",
                                 reference=2, tolerance=0.5, justification="Rounding"),
                },
            )
            ctx.plan = dict(task_instruction=task)
            ctx.instruction = render_instruction(task)
            artifacts = ctx.folder / "artifacts"
            artifacts.mkdir()
            (artifacts / "out.json").write_text('{"flag": false, "rate": 2}')
            ctx.candidates = [Submission(
                "sample", ":", artifacts, dict.fromkeys(ctx.rules, PASS), digest(artifacts), 0, "original",
                judge_results=[dict(replay=dict(exit_code=0)) for _ in range(3)],
            )]
            ctx.initial = SimpleNamespace(files={"checks": {"rate": {"source": "return 99"}}})
            body = 'marker = """\n```\n"""\nreturn measure(workspace, marker)'
            builtin = dict(type="builtin", function="json_key_equals",
                           args=dict(key="flag", expected=False))
            spec = dict(
                checks=dict(flag=builtin, rate=dict(type="custom", source=body)),
                helpers="def measure(workspace, marker): return json.loads((workspace / 'out.json').read_text())['rate']",
                fixtures={"hidden": "private fixture"},
            )
            ctx.grader = compile_suite(ctx, spec, "final")
            freeze(ctx)

            readme = (ctx.frozen / "README.md").read_text()
            for key, rule in ctx.criteria.items():
                self.assertIn(f"### `{key}`", readme)
                self.assertIn(public_condition(rule), readme)
            self.assertIn("all-pass", readme)
            self.assertIn("1.5 <= value <= 2.5", readme)
            bound = dict(path="out.json", **builtin["args"])
            self.assertIn(f"rk.json_key_equals(name='flag', **{bound!r})", readme)
            self.assertIn(f"````python\n{body}\n````", readme)
            self.assertNotIn("return 99", readme)
            for path in ("tests/criteria/checks.py", "tests/fixtures/", "tests/limits.json"):
                self.assertIn(path, readme)
                self.assertTrue((ctx.frozen / path).exists())
            self.assertEqual((ctx.frozen / "instruction.md").read_text(), ctx.instruction)
            self.assertFalse(any((ctx.frozen / "environment/workspace").iterdir()))
