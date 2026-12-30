"""Exercise Docker scheduling using a local CLI double. No Docker daemon required."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import unittest
from unittest.mock import patch

from terminaltaskgenesis.harness.core import InfrastructureError
from terminaltaskgenesis.harness.runtime import Docker, Result, _CAPTURE


class DockerConcurrencyTests(unittest.TestCase):
    def test_failed_build_uses_daemon_status_instead_of_error_wording(self):
        for status, error in ((0, RuntimeError), (1, InfrastructureError)):
            replies = [subprocess.CompletedProcess([], code, b"diagnostic") for code in (1, status)]
            with (
                self.subTest(status=status), TemporaryDirectory() as tmp,
                patch("shutil.which", return_value="docker"),
                patch("subprocess.run", side_effect=replies) as run,
                self.assertRaises(error) as raised,
            ):
                Docker().build(Path(tmp), Path(tmp) / "log")
            self.assertIs(type(raised.exception), error)
            self.assertEqual(run.call_args.args[0][1], "info")

    def test_handoff_probe_preserves_command_result_and_literal_paths(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "report $(touch leaked) v2"
            path.write_text("present")
            (root / "broken").symlink_to("missing")
            command = ["/bin/sh", "-ec", _CAPTURE, "capture", "printf 111; exit 7",
                       "inventory", path.name, "absent", "broken"]
            result = subprocess.run(command, cwd=root, capture_output=True, timeout=3)
            self.assertEqual((result.returncode, result.stdout), (7, b"111"))
            self.assertEqual((root / "inventory").read_text(), "101")
            self.assertFalse((root / "leaked").exists())

    def test_failed_generation_does_not_copy_partial_files(self):
        def run(action, *args, **kwargs):
            self.assertNotEqual(action, "cp")
            return Result(0, "7" if action == "inspect" else "original error")

        with TemporaryDirectory() as tmp, patch.object(Docker, "cli", side_effect=run):
            folder = Path(tmp) / "handoff"
            result = Docker().execute("image", "exit 7", capture=folder, outputs=["file"], capture_on_success=True)
            self.assertEqual((result.code, result.output), (7, "original error"))
            self.assertFalse(folder.exists())

    def test_copies_only_present_artifacts_and_propagates_transport_failure(self):
        copied = []

        def run(argv, **kwargs):
            if argv[1] == "cp":
                if argv[2].endswith(".outputs"):
                    Path(argv[3]).write_text("01")
                else:
                    copied.append(argv[2].split(":", 1)[1])
                    return subprocess.CompletedProcess(argv, 1, b"no such file")
            return subprocess.CompletedProcess(argv, 0, b"0")

        with TemporaryDirectory() as tmp, patch("shutil.which", return_value="docker"), patch(
            "subprocess.run", side_effect=run
        ):
            with self.assertRaises(InfrastructureError):
                Docker().execute("image", ":", capture=Path(tmp) / "handoff", outputs=["absent", "file"])
            self.assertEqual(copied, ["/app/file"])

    def test_private_checker_failure_record_is_optional(self):
        for data, expected in ((None, None), ("{", None), ('{"failed_rule":"x"}', {"failed_rule": "x"})):
            def cli(command, *args, **kwargs):
                if command == "inspect":
                    if args[1] == "{{json .State}}":
                        return Result(0, '{"OOMKilled":false,"Error":""}')
                    return Result(0, "2")
                if command == "cp" and args[0] != "-a":
                    self.assertTrue(args[0].endswith(":/logs/verifier/checker-error.json"))
                    if data is None:
                        return Result(1, "unavailable")
                    Path(args[1]).write_text(data)
                return Result(0, "")

            with self.subTest(data=data), TemporaryDirectory() as tmp, patch.object(Docker, "cli", side_effect=cli):
                result = Docker().execute("image", ":", submission=Path(tmp), grading=True)
                self.assertEqual((result.code, result.report), (2, expected))

    def test_grading_memory_exhaustion_is_an_infrastructure_error(self):
        def cli(command, *args, **kwargs):
            if command == "inspect":
                return Result(0, "137" if args[1] == "{{.State.ExitCode}}" else '{"OOMKilled":true,"Error":""}')
            return Result(0, "")

        with TemporaryDirectory() as tmp, patch.object(Docker, "cli", side_effect=cli):
            with self.assertRaises(InfrastructureError):
                Docker().execute("image", ":", submission=Path(tmp), grading=True)

    def test_build_and_execution_share_three_slots_through_cleanup(self):
        occupied = Barrier(4, timeout=5)
        release = Event()
        entered = Event()
        next_wave = Barrier(3, timeout=5)
        names = set()

        def cli(command, *args, **kwargs):
            if command == "build":
                Path(args[args.index("--iidfile") + 1]).write_text("built-image")
                if "--no-cache" not in args:
                    entered.set()
                    next_wave.wait()
                    return Result(0, "")
                self.assertEqual(kwargs["timeout"], 420)
            elif command == "create":
                if args[-1] == "queued":
                    entered.set()
                    next_wave.wait()
                else:
                    names.add(args[args.index("--name") + 1])
                    self.assertTrue(
                        {
                            "--network=none",
                            "--cpus=1",
                            "--memory=1g",
                            "--pids-limit=128",
                            "--cap-drop=ALL",
                            "--security-opt=no-new-privileges",
                        }
                        <= set(args)
                    )
                return Result(0, "")
            elif command == "start":
                self.assertEqual(kwargs["timeout"], 600)
                if args[-1] in names:
                    raise subprocess.TimeoutExpired(command, 600)
                return Result(0, "ok")
            elif command != "rm" or args[-1] not in names:
                return Result(0, "0")
            # One build and two timed-out runs inside rm still occupy all three slots.
            occupied.wait()
            self.assertTrue(release.wait(5))
            return Result(1, "build failed") if command == "build" else Result(0, "")

        with TemporaryDirectory() as tmp, patch.object(Docker, "cli", side_effect=cli):
            root = Path(tmp)
            with ThreadPoolExecutor(max_workers=6) as pool:
                build = pool.submit(Docker().build, root, root / "build.log", True)
                runs = [pool.submit(Docker().execute, "image", "hold") for _ in range(2)]
                try:
                    occupied.wait()
                    self.assertEqual(len(names), 2)
                    next_build = pool.submit(Docker().build, root, root / "next.log")
                    next_runs = [pool.submit(Docker().execute, "image", "queued") for _ in range(2)]
                    self.assertFalse(entered.wait(0.2), "Docker admitted a fourth operation")
                finally:
                    release.set()
                with self.assertRaisesRegex(RuntimeError, "build failed"):
                    build.result(timeout=5)
                for run in runs:
                    with self.assertRaises(subprocess.TimeoutExpired):
                        run.result(timeout=5)
                self.assertEqual(next_build.result(timeout=5), "built-image")
                for run in next_runs:
                    self.assertEqual(run.result(timeout=5).output, "ok")

    def test_failures_clean_up_the_same_container(self):
        for command, error in (
            ("create", subprocess.TimeoutExpired("create", 90)),
            ("cp", RuntimeError("upload failed")),
            ("rm", subprocess.TimeoutExpired("rm", 90)),
        ):

            def cli(action, *args, command=command, error=error, **kwargs):
                if action == command:
                    raise error
                return Result(0, "0")

            with self.subTest(command=command), TemporaryDirectory() as tmp:
                docker = Docker()
                with patch.object(docker, "cli", side_effect=cli) as calls:
                    with self.assertRaises(type(error)):
                        docker.execute("image", ":", experiment=Path(tmp))
                    create = calls.call_args_list[0].args
                    name = create[create.index("--name") + 1]
                    self.assertIn(f"SUBMISSION=/{name}", create)
                    calls.assert_called_with("rm", "-fv", name, check=False)
