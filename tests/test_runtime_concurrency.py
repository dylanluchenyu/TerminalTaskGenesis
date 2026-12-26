"""Exercise Docker scheduling using a local CLI double. No Docker daemon required."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import unittest
from unittest.mock import patch

from terminaltaskgenesis.runtime import Docker, Result


class DockerConcurrencyTests(unittest.TestCase):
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
