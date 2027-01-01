"""Check the frozen package without running the submitted code or building any image."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from harbor.models.task.task import Task
from harbor.models.task.verifier_mode import resolve_verifier_environment_definition

from terminaltaskgenesis.agents.initial_verifier import compile_suite
from terminaltaskgenesis.agents.plan_agent import public_condition, render_instruction
from terminaltaskgenesis.harness.core import FAIL, PASS, Problem, Run, Submission, digest
from terminaltaskgenesis.harness.task import freeze


PROPOSAL = dict(
    task_idea=dict(problem="Missing report.", initial_state="Source data.",
                   operation="Inspect the output.", outcome="A complete report."),
    materials={"S1": dict(url="local", quote="report", fact="A report is required.")},
)


class TaskExportTests(unittest.TestCase):
    def test_private_explanation_uses_final_checks_and_public_bounds(self):
        with TemporaryDirectory() as tmp:
            ctx = Run(Path(tmp), "Report", None, Mock())
            ctx.runtime.build.return_value = "unused"
            ctx.environment = ctx.folder / "environment"
            (ctx.environment / "workspace").mkdir(parents=True)
            ctx.workspace = dict(files={}, directories=[], install="", base_image="unused")
            ctx.idea = PROPOSAL
            task = dict(
                objective="Produce a report.", initial_state={}, runtime_outputs={},
                deliverables={"out.json": dict(type="file", description="Report", output_schema=dict(
                    type="object", description="Measurement report.", required=["flag", "rate"],
                    properties=dict(flag=dict(type="boolean", description="Status flag."),
                                    rate=dict(type="number", description="Rate.")), additionalProperties=False,
                ))},
                success_criteria={
                    "flag": dict(text="Disable the flag."),
                    "rate": dict(text="Report the rate.", operator="eq",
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
            ctx.initial = SimpleNamespace(files={"checks": {
                "rate": dict(cases={}, fixtures={}, check=dict(type="custom", source="return 99"))
            }})
            body = ('def measure():\n    return handoff("out.json")["rate"]\n'
                    'marker = """\n```\n"""\n'
                    "return measure() if results['sample'].stdout.decode() == marker else None")
            builtin = dict(type="builtin", function="json_key_equals",
                           args=dict(path="out.json", key="flag", expected=False))
            spec = dict(checks=dict(
                flag=dict(cases={}, fixtures={}, check=builtin),
                rate=dict(cases=dict(sample=dict(argv=["cat", {"fixture": "hidden"}])),
                          fixtures={"hidden": "\n```\n"},
                          check=dict(type="custom", source=body)),
            ))
            ctx.grader = compile_suite(ctx, spec, "final")
            evaluation = dict(accepted=True, mapping={"s1": "sample"},
                              cases=[dict(solution_id="s1", actual_label="PASS", actual=dict.fromkeys(ctx.rules, True))])
            freeze(ctx, evaluation)

            loaded = Task(ctx.frozen)
            verifier = resolve_verifier_environment_definition(loaded.config, loaded.paths)
            self.assertTrue(verifier.bundled_tests)
            self.assertEqual(verifier.directory, (ctx.frozen / "tests").resolve())

            readme = (ctx.frozen / "README.md").read_text()
            for field in ctx.idea["task_idea"].values():
                self.assertIn(field, readme)
            self.assertNotIn(str(ctx.idea["task_idea"]), readme)
            for key, rule in ctx.criteria.items():
                self.assertIn(f"### `{key}`", readme)
                self.assertIn(public_condition(rule), readme)
            self.assertIn("all-pass", readme)
            self.assertIn("1.5 <= value <= 2.5", readme)
            self.assertIn(f"rk.json_key_equals(name='flag', **{builtin['args']!r})", readme)
            self.assertIn(f"````python\n{body}\n````", readme)
            self.assertNotIn("return 99", readme)
            self.assertEqual(digest(ctx.frozen / "tests"), digest(ctx.grader.folder))
            self.assertEqual(json.loads((ctx.frozen / "tests/cases.json").read_text()),
                             {k: c["cases"] for k, c in spec["checks"].items()})
            self.assertEqual((ctx.frozen / "tests/fixtures/rate/hidden").read_text(),
                             spec["checks"]["rate"]["fixtures"]["hidden"])
            for path in ("tests/criteria/checks.py", "tests/fixtures/", "tests/limits.json", "tests/cases.json"):
                self.assertIn(path, readme)
                self.assertTrue((ctx.frozen / path).exists())
            self.assertEqual((ctx.frozen / "instruction.md").read_text(), ctx.instruction)
            self.assertFalse(any((ctx.frozen / "environment/workspace").iterdir()))

    def test_harbor_packages_compiled_invocations_without_exposing_private_inputs(self):
        with TemporaryDirectory() as tmp:
            ctx = Run(Path(tmp), "Measure", None, Mock())
            ctx.idea = PROPOSAL
            ctx.runtime.build.return_value = "image"
            ctx.environment = ctx.folder / "environment"
            (ctx.environment / "workspace").mkdir(parents=True)
            (ctx.environment / "Dockerfile").write_text("FROM scratch")
            ctx.workspace = dict(files={}, directories=[], install="", base_image="unused")
            instruction = dict(
                objective="Print the argument.", initial_state={}, runtime_outputs={},
                deliverables={"show": dict(type="file", description="Shell program")},
                invocation=dict(argv=["sh", {"deliverable": "show"}, {"parameter": "value", "default": "first"}]),
                success_criteria={"prints": dict(text="Print the supplied argument verbatim.")},
            )
            ctx.plan = dict(task_instruction=instruction)
            ctx.instruction = render_instruction(instruction)
            artifacts = ctx.folder / "artifacts"
            artifacts.mkdir()
            (artifacts / "show").write_text('echo "$1"')
            ctx.candidates = [Submission("one", """echo 'echo "$1"' > show""", artifacts,
                                         {"prints": PASS}, digest(artifacts), 0, "original",
                                         judge_results=[dict(replay=dict(exit_code=0)) for _ in range(3)])]
            check = dict(cases=dict(other=dict(args=dict(value="private example"))), fixtures={},
                         check=dict(type="custom", source="return results['other'].stdout == b'private example\\n'"))
            ctx.grader = compile_suite(ctx, dict(checks={"prints": check}), "final")
            freeze(ctx, dict(accepted=True, mapping={"s": "one"}, cases=[
                dict(solution_id="s", actual_label=PASS, actual={"prints": True})]))
            self.assertEqual(Task(ctx.frozen).config.artifacts, ["/app/show"])
            text = (ctx.frozen / "instruction.md").read_text()
            self.assertIn("sh show first", text)
            self.assertNotIn("private example", text)
            self.assertEqual(digest(ctx.frozen / "tests"), digest(ctx.grader.folder))
            cases = json.loads((ctx.frozen / "tests/cases.json").read_text())
            self.assertEqual(cases["prints"]["other"]["argv"], ["sh", "show", "private example"])

    def test_harbor_loads_only_declared_handoff_trees_and_separate_verifier(self):
        with TemporaryDirectory() as tmp:
            ctx = Run(Path(tmp), 'Package "demo"', None, Mock())
            ctx.idea = PROPOSAL
            ctx.environment = ctx.folder / "environment"
            ctx.environment.mkdir(parents=True)
            (ctx.environment / "Dockerfile").write_text("FROM scratch")
            task = dict(
                objective="Export the current count.",
                initial_state={"counter": dict(type="file", description="Starter program.")},
                deliverables={
                    "counter": dict(type="file", description="Updated program."),
                    "data": dict(type="directory", description="Input directory."),
                    "data/count": dict(type="file", description="Current count.",
                                       output_schema=dict(type="integer", description="Submitted count.")),
                },
                runtime_outputs={"result": dict(type="file", description="Computed value.", producer="counter",
                                                output_schema=dict(type="integer", description="Computed count."))},
                success_criteria={"match": dict(text="The generated count matches the submitted count.")},
                metadata=dict(category="Data", subcategory="Counts", tags=["numbers"]),
            )
            ctx.plan = dict(task_instruction=task)
            ctx.instruction = render_instruction(task)
            submitted = ctx.folder / "submitted"
            (submitted / "data").mkdir(parents=True)
            (submitted / "data/count").write_text("1")
            (submitted / "counter").write_text("cat data/count > result")
            ctx.candidates = [Submission(
                "sample", ":", submitted, {"match": PASS}, digest(submitted), 0, "original",
                judge_results=[dict(replay=dict(exit_code=0)) for _ in range(3)],
            )]
            folder = ctx.folder / "active"
            folder.mkdir()
            (folder / "test.sh").write_text("active verifier")
            check = dict(type="custom", source="return results['sample'].outputs['result'] == handoff('data/count')")
            case = dict(argv=["sh", {"workspace": "counter"}], implicit_files=[{"output": "result"}])
            ctx.grader = SimpleNamespace(folder=folder, files=dict(checks={
                "match": dict(cases=dict(sample=case), fixtures={}, check=check)
            }))
            freeze(ctx, dict(accepted=True, mapping={"s1": "sample"},
                             cases=[dict(solution_id="s1", actual_label="PASS", actual={"match": True})]))

            loaded = Task(ctx.frozen)
            self.assertEqual(loaded.instruction, ctx.instruction)
            self.assertIn("Submitted count.", loaded.instruction)
            self.assertIn("Computed count.", loaded.instruction)
            config = loaded.config
            self.assertEqual((ctx.frozen / "task.toml").read_text(), config.model_dump_toml())
            self.assertEqual(config.task.description, ctx.topic)
            self.assertEqual(config.metadata, task["metadata"])
            self.assertEqual(config.artifacts, ["/app/counter", "/app/data"])
            self.assertEqual(config.verifier.environment_mode, "separate")
            self.assertEqual((config.agent.timeout_sec, config.verifier.timeout_sec), (600, 90))
            env = config.environment
            self.assertEqual(env.network_mode, "no-network")
            self.assertEqual((env.build_timeout_sec, env.cpus, env.memory_mb, env.storage_mb, env.gpus),
                             (420, 1, 1024, 10240, 0))

    def test_oracle_uses_effective_scores_then_original_order(self):
        for scores, expected in [([False, True, True], "second"), ([True, True, False], "first"),
                                 ([False, False, False], None), ([], None)]:
            with self.subTest(scores=scores), TemporaryDirectory() as tmp:
                ctx = Run(Path(tmp), "Example", None, Mock())
                ctx.environment = ctx.folder / "environment"
                ctx.environment.mkdir(parents=True)
                ctx.idea = PROPOSAL
                ctx.instruction = "Produce the required output."
                ctx.plan = dict(task_instruction=dict(
                    initial_state={}, runtime_outputs={}, deliverables={"result": dict(type="file")},
                    success_criteria={"r": dict(text="Result.")},
                ))
                folder = ctx.folder / "active"
                folder.mkdir()
                (folder / "test.sh").write_text("active verifier")
                check = dict(type="custom", source="return bool(handoff('result'))")
                ctx.grader = SimpleNamespace(folder=folder, files=dict(checks={
                    "r": dict(cases={}, fixtures={}, check=check)
                }))
                # A verifier-positive negative and mutation cannot become the Oracle.
                incomplete = ctx.folder / "incomplete"
                incomplete.mkdir()
                failure = dict(kind="missing", path="result", expected="file")
                ctx.candidates.append(Submission("incomplete", ":", incomplete, {}, {}, 0, "original",
                                                 precheck=failure))
                mapping = {"bad": "incomplete"}
                rows = [dict(solution_id="bad", actual_label="FAIL", actual={}, precheck=failure)]
                self.assertEqual(ctx.candidates[0].status, FAIL)
                records = [("wrong", FAIL, "original", True), ("child", PASS, "mutation", True)]
                records += [(n, PASS, "original", score)
                            for n, score in zip(("first", "second", "third"), scores)]
                for index, (name, label, role, score) in enumerate(records):
                    path = ctx.folder / name
                    path.mkdir()
                    (path / "result").write_text(name)
                    ctx.candidates.append(Submission(name, "echo " + name, path, {"r": label}, digest(path),
                                                     0, role, judge_results=[dict(replay=dict(exit_code=0))] * 3))
                    neutral = f"case-{index}"
                    mapping[neutral] = name
                    rows.insert(0, dict(solution_id=neutral, actual_label="PASS" if score else "FAIL", actual={"r": score}))
                evaluation = dict(accepted=bool(scores), mapping=mapping, cases=rows)
                if expected is None:
                    with self.assertRaises(Problem) as blocked:
                        freeze(ctx, evaluation)
                    self.assertEqual(blocked.exception.target, "judge" if scores else "solutions")
                    self.assertFalse((ctx.folder / "frozen").exists())
                    continue
                freeze(ctx, evaluation)
                event = ctx.history[-1]
                self.assertEqual(event["reference"], expected)
                self.assertEqual(event["verifier_passed"], any(scores))
                self.assertEqual((ctx.frozen / "solution/solve.sh").read_text().splitlines()[-1], "echo " + expected)
                self.assertEqual((ctx.frozen / "tests/test.sh").read_text(), "active verifier")
