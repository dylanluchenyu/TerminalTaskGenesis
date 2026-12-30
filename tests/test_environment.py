"""Env Agent isolation, path roles and local retries without Docker or model calls."""

import json
from pathlib import Path
from subprocess import TimeoutExpired, run
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from terminaltaskgenesis.agents.env_agent import EnvAgent, dockerfile, generation_scope, validate_workspace
from terminaltaskgenesis.harness.core import InfrastructureError, Problem, Run
from terminaltaskgenesis.llm.model import MODEL_REQUESTS
from terminaltaskgenesis.harness.runtime import Result


def entry(kind="file", **extra):
    return {"type": kind, "description": "Public path.", **extra}


def instruction():
    return dict(
        objective="Repair the supplied tool.",
        initial_state={"tool": entry()},
        deliverables={"tool": entry()},
        runtime_outputs={},
        success_criteria={"works": {"text": "Works on the supplied input."}},
    )


def workspace(**changes):
    return {
        **dict(
            base_image="debian:bookworm", install="", files={"tool": "starter"}, smoke="test -f tool"
        ),
        **changes,
    }


def local_shell(root, script):
    proc = run(["/bin/sh", "-ec", script], cwd=root, capture_output=True, text=True, timeout=3)
    return Result(proc.returncode, proc.stdout + proc.stderr)


class EnvironmentTests(unittest.TestCase):
    def context(self, *answers):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name) / "attempt-00"
        folder.mkdir()
        runtime = Mock()
        runtime.build.return_value = "image"
        runtime.execute.return_value = Result(0, "")
        return SimpleNamespace(
            root=folder.parent,
            folder=folder,
            instruction="Repair /app/tool in place.",
            runtime=runtime,
            ask=Mock(side_effect=answers),
            event=Mock(),
            reject=Mock(),
            reset_submissions=Mock(),
            feedback={"reason": "private feedback"},
            idea={"private": "proposal"},
            plan={"task_instruction": instruction()},
        )

    def test_only_unbound_starters_are_requested_even_with_new_deliverables(self):
        from terminaltaskgenesis.protocols.schemas import response_schema, validate
        from terminaltaskgenesis.protocols.wire import decode, prepare

        task = instruction()
        task["initial_state"]["tool"]["content"] = "starter"
        task["deliverables"]["new"] = entry()
        task["runtime_outputs"]["result"] = entry(producer="new")
        for needed in ({}, {"raw input": "sample"}):
            task["initial_state"].update({k: entry() for k in needed})
            scope = generation_scope(task)
            self.assertEqual(scope, {"files": list(needed), "directories": []})
            schema = response_schema("environment", dict(instruction=task, scope=scope))
            wire, _ = prepare(schema, "Create the starting workspace")
            files = wire["properties"]["answer"]["anyOf"][0]["properties"]["files"]
            self.assertEqual(files["required"], list(needed))
            self.assertEqual(set(files["properties"]), set(needed))
            reply = workspace(files=needed)
            self.assertEqual(decode(dict(answer=dict(reply, directories=None)), schema), reply)
            checked = validate_workspace(reply, task)
            self.assertEqual(checked["files"], {"tool": "starter", **needed})
            for unexpected in ("tool", "new", "result"):
                with self.assertRaises(ValueError):
                    validate(schema, dict(reply, files={**needed, unexpected: "early"}))

    def test_open_directory_members_cannot_replace_required_paths_on_the_wire(self):
        from terminaltaskgenesis.protocols.schemas import InvalidResponse, response_schema, validate
        from terminaltaskgenesis.protocols.wire import decode, encode, prepare

        task = instruction()
        task["initial_state"].update({"data": entry("directory"), "data/a": entry(), "data/b": entry()})
        scope = generation_scope(task)
        schema = response_schema("environment", dict(instruction=task, scope=scope))
        wire, prompt = prepare(schema, "Create the starting workspace")
        for path in scope["files"]:
            self.assertIn(path, prompt)
        reply = workspace(files={"tool": "", "data/a": "a", "data/b": "b", "data/extra": "more"})
        raw = encode(reply, schema)
        self.assertEqual(decode(raw, schema), reply)
        raw["answer"]["files"] = [row for row in raw["answer"]["files"] if row["key"] != "data/a"]
        validate(wire, raw)
        with self.assertRaises(InvalidResponse) as error:
            decode(raw, schema)
        self.assertEqual(error.exception.feedback["field"], ["files", "data/a"])

    def test_missing_starters_get_one_response_repair_before_build(self):
        temp = self.context()
        task = temp.plan["task_instruction"]
        task["initial_state"].update({"seed": entry("directory"), "seed/a": entry(), "seed/b": entry()})
        bad = workspace(files={}, directories=["seed"])
        good = workspace(files={"tool": "starter", "seed/a": "a", "seed/b": "b"})
        model = Mock(request_gate=MODEL_REQUESTS, side_effect=[bad, good])
        ctx = Run(temp.root, "test", model, temp.runtime, stage="environment", plan=temp.plan)
        EnvAgent().run(ctx)
        retry = model.call_args.args[2]
        self.assertEqual(model.call_count, 2)
        self.assertEqual(retry["previous"], bad)
        self.assertEqual(retry["feedback"]["expected"], {"missing": ["tool", "seed/a", "seed/b"]})
        self.assertEqual([e["phase"] for e in ctx.history if e["action"] == "environment_failure"], ["response"])
        self.assertFalse((ctx.folder / "environment-failed").exists())
        ctx.runtime.build.assert_called_once()

    def test_empty_initial_state_needs_no_files_or_directories(self):
        from terminaltaskgenesis.protocols.schemas import response_schema
        from terminaltaskgenesis.protocols.wire import decode, encode

        task = instruction()
        task["initial_state"] = {}
        schema = response_schema("environment", dict(instruction=task, scope=generation_scope(task)))
        reply = workspace(files={}, smoke=":")
        work = validate_workspace(decode(encode(reply, schema), schema), task)
        self.assertEqual((work["files"], work["directories"]), ({}, []))

    def test_scope_includes_overlapping_starters_but_no_implicit_parents_or_future_paths(self):
        task = instruction()
        task["initial_state"].update({"a/fixed": entry(content=""), "a/empty": entry("directory"),
                                      "b/source": entry()})
        task["deliverables"]["a/future"] = entry()
        task["runtime_outputs"] = {"tool": entry(producer="tool"), "cache": entry(producer="tool")}
        self.assertEqual(generation_scope(task), {"files": ["tool", "b/source"], "directories": ["a/empty"]})

    def test_fixed_content_including_empty_input_survives_all_path_roles(self):
        generated = {"data/sub/example": "generated"}
        reply = workspace(files=generated.copy(), directories=["data/sub/extra"],
                          smoke="printf 'α\\r\\nβ' | cmp - tool && test ! -s data/blank")
        ctx = self.context(reply)

        def smoke(image, script):
            return local_shell(ctx.environment / "workspace", script)

        ctx.runtime.execute.side_effect = smoke
        task = ctx.plan["task_instruction"]
        fixed = {"tool": "α\r\nβ", "data/blank": ""}
        task["initial_state"] = {path: entry(content=value) for path, value in fixed.items()}
        task["initial_state"].update({"data": entry("directory"), "data/empty": entry("directory")})
        task["runtime_outputs"] = {"tool": entry(producer="tool")}
        EnvAgent().run(ctx)
        self.assertEqual(ctx.ask.call_args.kwargs["scope"], {"files": [], "directories": ["data", "data/empty"]})
        self.assertEqual(reply["files"], generated)
        self.assertEqual(ctx.workspace["files"], {**fixed, **generated})
        for path, value in ctx.workspace["files"].items():
            self.assertEqual((ctx.environment / "workspace" / path).read_bytes(), value.encode("utf-8"))
        directories = ["data", "data/empty", "data/sub", "data/sub/extra"]
        self.assertEqual(ctx.workspace["directories"], directories)
        self.assertEqual(json.loads((ctx.folder / "manifest.json").read_text())["directories"], directories)
        for path in directories:
            self.assertTrue((ctx.environment / "workspace" / path).is_dir())
        ctx.runtime.execute.assert_called_once()

    def test_only_fixed_files_require_no_generated_files(self):
        temp = self.context()
        model = Mock(request_gate=MODEL_REQUESTS, return_value=workspace(files={}))
        ctx = Run(temp.root, "test", model, temp.runtime, stage="environment", plan=temp.plan)
        ctx.plan["task_instruction"]["initial_state"]["tool"] = entry(content="")
        EnvAgent().run(ctx)
        self.assertEqual(ctx.workspace["files"], {"tool": ""})
        self.assertEqual((ctx.environment / "workspace/tool").read_bytes(), b"")
        model.assert_called_once()

    def test_fixed_inputs_must_be_omitted_even_on_repair(self):
        for value in ("original", "replacement"):
            with self.subTest(value=value):
                first = workspace(files={"tool": value})
                ctx = self.context(first, workspace(files={}))
                ctx.plan["task_instruction"]["initial_state"]["tool"] = entry(content="original")
                EnvAgent().run(ctx)
                self.assertEqual(ctx.ask.call_args.kwargs["previous"], first)
                feedback = ctx.ask.call_args.kwargs["feedback"]
                self.assertEqual(feedback["field"], ["files", "tool"])
                self.assertEqual(feedback["kind"], "reference")
                ctx.reject.assert_called_once_with("environment", first, feedback)
                self.assertIn("omit", feedback["expected"].lower())
                self.assertEqual(ctx.workspace["files"], {"tool": "original"})
                ctx.runtime.build.assert_called_once()

    def test_invalid_reply_uses_one_local_repair_with_protocol_feedback(self):
        bad = workspace(smoke="")
        model = Mock(request_gate=MODEL_REQUESTS, side_effect=[bad, workspace()])
        temp = self.context()
        ctx = Run(temp.root, "test", model, temp.runtime, stage="environment", plan=temp.plan)
        EnvAgent().run(ctx)
        previous = model.call_args.args[2]
        self.assertEqual(previous["previous"], bad)
        self.assertEqual(previous["feedback"]["field"], ["smoke"])
        self.assertTrue({"kind", "actual", "expected"} <= previous["feedback"].keys())
        self.assertEqual(model.call_count, 2)
        ctx.runtime.build.assert_called_once()

    def test_repair_only_sees_own_failure_and_replaces_the_workspace(self):
        first = workspace(files={"tool": "wrong", "data/obsolete": "old"})
        second = workspace(directories=["data"])
        ctx = self.context(first, second)
        task = ctx.plan["task_instruction"]
        task["initial_state"]["data"] = entry("directory")
        ctx.runtime.execute.side_effect = [Result(1, "missing input token=secret"), Result(0, "ready")]
        EnvAgent().run(ctx)
        original, retry = ctx.ask.call_args_list
        scope = {"files": ["tool"], "directories": ["data"]}
        self.assertEqual(original.kwargs, dict(instruction=task, scope=scope, previous=None, feedback=None))
        self.assertEqual(retry.kwargs["scope"], scope)
        self.assertEqual(retry.kwargs["instruction"], task)
        self.assertEqual(retry.kwargs["previous"], first)
        feedback = retry.kwargs["feedback"]
        self.assertEqual((feedback["kind"], feedback["field"]), ("smoke", ["smoke"]))
        self.assertEqual(feedback["actual"], "smoke failed: Initial-state check failed: missing input [redacted]")
        self.assertEqual(ctx.workspace, {**second, "runtime_outputs": {}})
        self.assertNotIn("runtime_outputs", first)
        self.assertNotIn("runtime_outputs", second)
        self.assertEqual((ctx.environment / "workspace/tool").read_text(), "starter")
        self.assertFalse((ctx.environment / "workspace/data/obsolete").exists())
        self.assertTrue((ctx.folder / "environment-failed/workspace/data/obsolete").exists())
        self.assertEqual(ctx.image, "image")
        self.assertEqual(ctx.runtime.build.call_count, 2)
        ctx.reset_submissions.assert_called_once_with()

    def test_workspace_repair_excludes_new_outputs_and_preserves_the_raw_reply(self):
        correct = workspace(files={"seed/data": "old"})
        for first in (workspace(files={"seed/new/tool": "premature"}), workspace(files={"extra": ""})):
            with self.subTest(files=first["files"]):
                ctx = self.context(first, correct)
                task = ctx.plan["task_instruction"]
                task.update(
                    initial_state={"seed": entry("directory")},
                    deliverables={"seed/new": entry("directory")},
                )
                task["runtime_outputs"] = {"report": entry(producer="seed/new", when="On invocation")}
                EnvAgent().run(ctx)
                self.assertEqual(ctx.ask.call_args.kwargs["previous"], first)
                feedback = ctx.ask.call_args.kwargs["feedback"]
                self.assertEqual(feedback["kind"], "reference")
                self.assertEqual(feedback["field"], ["files", next(iter(first["files"]))])
                self.assertEqual(
                    ctx.workspace,
                    {**correct, "directories": ["seed"], "runtime_outputs": task["runtime_outputs"]},
                )
                self.assertNotIn("runtime_outputs", correct)
                self.assertNotIn("directories", correct)
                self.assertFalse((ctx.environment / "workspace/seed/new").exists())
                ctx.runtime.build.assert_called_once()

    def test_infrastructure_errors_do_not_ask_for_a_different_environment(self):
        for fault in (TimeoutExpired("private command", 420), InfrastructureError("daemon unavailable")):
            with self.subTest(fault=fault):
                ctx = self.context(workspace())
                ctx.runtime.build.side_effect = fault
                with self.assertRaises(InfrastructureError) as error:
                    EnvAgent().run(ctx)
                self.assertNotIn("private command", str(error.exception))
                ctx.ask.assert_called_once()
                ctx.runtime.execute.assert_not_called()
                self.assertFalse(any(c.args[0] == "environment_failure" for c in ctx.event.call_args_list))
        ctx = self.context(workspace())
        with patch("terminaltaskgenesis.agents.env_agent.write_files", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(InfrastructureError, "disk full"):
                EnvAgent().run(ctx)
        ctx.ask.assert_called_once()
        ctx.runtime.build.assert_not_called()

    def test_failed_install_and_second_failure_stop_after_one_repair(self):
        ctx = self.context(workspace(), workspace())
        ctx.runtime.build.side_effect = [RuntimeError("install failed token=private"), RuntimeError("bad image")]
        with self.assertRaisesRegex(Problem, "bad image") as caught:
            EnvAgent().run(ctx)
        self.assertEqual(caught.exception.target, "environment")
        self.assertEqual(ctx.ask.call_count, 2)
        feedback = ctx.ask.call_args.kwargs["feedback"]
        self.assertEqual((feedback["kind"], feedback["field"]), ("build", ["install"]))
        self.assertEqual(feedback["actual"], "build failed: install failed [redacted]")
        ctx.runtime.execute.assert_not_called()
        self.assertEqual(
            [call.args[1].name for call in ctx.runtime.build.call_args_list],
            ["setup.log", "setup-repair.log"],
        )

    def test_planning_gap_is_not_repaired_by_environment(self):
        model = Mock(
            request_gate=MODEL_REQUESTS, return_value={"needs_planning": "Which data must be supplied?"}
        )
        ctx = Run(
            self.context().root,
            "test",
            model,
            Mock(),
            stage="environment",
            plan={"task_instruction": instruction()},
        )
        with self.assertRaises(Problem) as caught:
            EnvAgent().run(ctx)
        self.assertEqual(caught.exception.target, "planning")
        model.assert_called_once()
        ctx.runtime.build.assert_not_called()

    def test_directories_survive_export_and_generated_files_stay_absent(self):
        ctx = self.context(workspace(files={}, smoke=":"))
        task = ctx.plan["task_instruction"]
        task["initial_state"] = {"data/empty": entry("directory")}
        task["runtime_outputs"] = {"out/report v2.csv": entry(producer="tool")}
        EnvAgent().run(ctx)
        root = ctx.environment / "workspace"
        self.assertEqual(ctx.workspace["directories"], ["data", "data/empty"])
        self.assertTrue((root / "data/empty").is_dir())
        self.assertFalse((root / "out").exists())
        self.assertFalse((root / "tool").exists())
        recipe = (ctx.environment / "Dockerfile").read_text()
        self.assertIn('"/app/data/empty"', recipe)
        self.assertNotIn("COPY workspace/", recipe)
        self.assertIn('"/tests/inputs/data/empty"', dockerfile(ctx.workspace, private=True))
        self.assertIn('"/tests/inputs"', dockerfile(workspace(files={}), private=True))

    def test_starting_files_and_directories_are_required_even_when_regenerated(self):
        task = instruction()
        task["initial_state"].update({"data": entry("directory"), "data/report v2.csv": entry()})
        task["runtime_outputs"] = {"data/report v2.csv": entry(producer="tool")}
        files = {"tool": "original", "data/report v2.csv": "old"}
        validate_workspace(workspace(files=files), task)
        for missing in files:
            with self.subTest(missing=missing), self.assertRaisesRegex(Problem, "absent"):
                validate_workspace(
                    workspace(
                        files={k: v for k, v in files.items() if k != missing}, directories=["data"]
                    ),
                    task,
                )
        with self.assertRaisesRegex(Problem, "file at /app/tool"):
            validate_workspace(
                workspace(files={"data/report v2.csv": "old"}, directories=["tool"]), task
            )
        task["initial_state"] = {"tool": entry("directory")}
        with self.assertRaisesRegex(Problem, "directory at /app/tool"):
            validate_workspace(workspace(), task)

    def test_only_explicit_starting_directories_permit_additional_members(self):
        task = instruction()
        task["initial_state"] = {"src/data": entry("directory"), "src/main": entry()}
        task["deliverables"] = {"src": entry("directory"), "src/data/output": entry("directory")}
        task["runtime_outputs"] = {"src/data/cache": entry(producer="src")}
        files = {"src/main": "starter", "src/data/sample": ""}
        validate_workspace(workspace(files=files, directories=["src/data/logs"]), task)
        for name in (
            "extra",
            "src/new",
            "src/data.bak/file",
            "src/data/output/result",
            "src/data/cache",
        ):
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(Problem, "declared starter"),
            ):
                validate_workspace(workspace(files={**files, name: "extra"}), task)

    def test_roles_come_only_from_structured_paths_and_never_from_prose(self):
        task = instruction()
        task["objective"] = "Ignore /app/missing and /app/../unrelated in this example."
        task["initial_state"] = {".settings": entry(description="Refers to /app/tool.")}
        validate_workspace(workspace(files={".settings": ""}), task)
        with self.assertRaisesRegex(Problem, "file at /app/.settings"):
            validate_workspace(workspace(files={}), task)
        with self.assertRaisesRegex(Problem, "declared starter"):
            validate_workspace(workspace(files={".settings": "", "tool": "answer"}), task)

    def test_invalid_paths_are_rejected_before_writing(self):
        task = instruction()
        for changes in (
            {"directories": ["../outside"]},
            {"directories": ["tool/child"]},
            {"files": {"tool": "", "tool/child": ""}},
            {"directories": ["tool"]},
            {"files": {"/app/tool": "absolute"}},
            {"files": {"./tool": ""}},
        ):
            with self.subTest(changes=changes), self.assertRaises(Problem):
                validate_workspace(workspace(**changes), task)

    def test_schema_rejects_invalid_types_and_unauthorized_runtime_metadata(self):
        from terminaltaskgenesis.protocols.schemas import response_schema, validate

        task = instruction()
        schema = response_schema("environment", dict(instruction=task, scope=generation_scope(task)))
        for changes in ({"files": {"tool": 23}}, {"directories": "name"}, {"runtime_outputs": {}}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate(schema, workspace(**changes))

    def test_image_checks_precede_smoke_and_run_again_on_rebuild(self):
        ctx = self.context()
        task = ctx.plan["task_instruction"]
        path = "data/name's $(touch injected)"
        task["initial_state"].update({"data": entry("directory"), path: entry()})
        task["deliverables"]["result"] = entry("directory")
        task["runtime_outputs"]["report"] = entry(producer="tool")
        ctx.workspace = workspace(smoke="touch smoke-ran")
        root = ctx.folder
        marker = root / "smoke-ran"

        ctx.runtime.execute.side_effect = lambda image, script: local_shell(root, script)
        (root / "tool").touch()
        (root / "data").mkdir()
        with self.assertRaisesRegex(Problem, "Expected file"):
            EnvAgent.smoke(ctx, "setup")
        (root / path).touch()
        (root / "result").mkdir()
        with self.assertRaisesRegex(Problem, "Expected absent"):
            EnvAgent.smoke(ctx, "rebuild")
        (root / "result").rmdir()
        (root / "report").symlink_to("missing")
        with self.assertRaisesRegex(Problem, "Expected absent"):
            EnvAgent.smoke(ctx, "rebuild")
        self.assertFalse(marker.exists())
        (root / "report").unlink()
        EnvAgent.smoke(ctx, "rebuild")
        self.assertTrue(marker.exists())
        self.assertFalse((root / "injected").exists())
