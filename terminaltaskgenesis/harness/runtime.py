"""The only production executor. Build public and private images from disjoint contexts."""

from dataclasses import dataclass
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import tarfile
import tempfile
from threading import BoundedSemaphore
from typing import Optional
from uuid import uuid4

from .core import InfrastructureError, digest, relative

# All topics in this process share the Docker budget, including builds and cleanup.
_DOCKER_SLOTS = BoundedSemaphore(3)

# A stopped container cannot run a file probe. Record one bit per declared path
# before shutdown, separately from command output and preserving the exit status.
_CAPTURE = """
status=0
/bin/sh -ec "$1" || status=$?
inventory=$2
shift 2
for path do
    if [ -e "$path" ] || [ -L "$path" ]; then printf 1; else printf 0; fi
done > "$inventory"
exit "$status"
"""


@dataclass
class Result:
    code: int
    output: str
    report: Optional[dict] = None
    stderr: str = ""


def stage_submission(artifacts):
    """Overlay a separate submission on pristine inputs in the current workspace."""
    # Remove starter versions even when their submitted replacements are missing.
    paths = shlex.join("./" + relative(path) for path in artifacts)
    return f'rm -rf -- {paths}\ncp -Rp "$SUBMISSION/." .\n'


class Docker:
    def cli(self, *args, timeout=90, check=True, stdin=None, strict_utf8=False, separate_streams=False):
        if not shutil.which("docker"):
            raise InfrastructureError(
                "Docker is required for workspace execution. Use --until planning for a draft."
            )
        proc = subprocess.run(
            ["docker", *args],
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if separate_streams else subprocess.STDOUT,
            timeout=timeout,
        )
        # Preserve literal CR and CRLF. Only diagnostic logs may replace invalid bytes.
        try:
            output = proc.stdout.decode("utf-8", errors="strict" if strict_utf8 else "replace")
        except UnicodeDecodeError as exc:
            raise RuntimeError(f"docker {args[0]} returned invalid UTF-8 at byte {exc.start}") from exc
        result = Result(proc.returncode, output[-5000:])
        if separate_streams:
            result.stderr = proc.stderr.decode("utf-8", errors="replace")[-5000:]
        if check and result.code:
            raise InfrastructureError(f"docker {args[0]} failed: {result.output}")
        return result

    def build(self, folder, log, fresh=False):
        with _DOCKER_SLOTS, tempfile.TemporaryDirectory() as tmp:
            iid = Path(tmp) / "image"
            flags = ["--no-cache"] if fresh else []
            result = self.cli(
                "build", *flags, "--iidfile", str(iid), str(folder.resolve()), timeout=420, check=False
            )
            log.write_text(result.output)
            if result.code:
                # Distinguish a lost Docker daemon from a failing build recipe.
                self.cli("info", "--format", "{{.ServerVersion}}")
                raise RuntimeError(result.output)
            return iid.read_text().strip()

    def upload(self, name, source, destination):
        # Keep file modes (including 0600), but never import the host user's UID.
        def owner(info):
            if not (info.isdir() or info.isfile()):
                raise ValueError(f"Unexpected artifact type: {info.name}")
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            return info

        with tempfile.TemporaryFile() as stream:
            with tarfile.open(fileobj=stream, mode="w") as archive:
                archive.add(source, arcname=destination, filter=owner)
            stream.seek(0)
            self.cli("cp", "-a", "-", name + ":/", stdin=stream)

    def execute(self, image, script, *, capture=None, outputs=(), submission=None, experiment=None, grading=False,
                capture_on_success=False, capture_outputs=None):
        with _DOCKER_SLOTS:
            name = "terminaltaskgenesis-" + uuid4().hex
            # A judge sees the public image and an isolated copy of the submitted files.
            # Keeping them separate preserves both missing files and the original inputs.
            location = f"/{name}"
            options = ["--env", f"SUBMISSION={location}"] if experiment is not None else []
            command = [script]
            if experiment is not None and outputs:
                # Separate setup errors from a non-zero probe without reading terminal text.
                ready = f"/tmp/{name}.ready"
                command = [stage_submission(outputs) + f": > {ready}\n" + script]
            if capture is not None:
                collect = [relative(path) for path in (outputs if capture_outputs is None else capture_outputs)]
                inventory = f"/tmp/{name}.outputs"
                command = [_CAPTURE, "capture", command[0], inventory, *("/app/" + p for p in collect)]
            # Only the private controller can switch identities and manage Worker files.
            # RewardKit verifies that submitted code has no capabilities before exec.
            if grading:
                if submission is None or experiment is not None or capture is not None:
                    raise ValueError("Grading requires only a private verifier and a handoff")
                options.extend(f"--cap-add={cap}" for cap in ("SETUID", "SETGID", "CHOWN", "FOWNER", "DAC_OVERRIDE"))
            # A create timeout can leave the named container on the daemon.
            try:
                self.cli(
                    "create",
                    *options,
                    "--name",
                    name,
                    "--network=none",
                    "--memory=1g",
                    "--pids-limit=128",
                    "--cpus=1",
                    "--cap-drop=ALL",
                    "--security-opt=no-new-privileges",
                    "--workdir=/app",
                    "--entrypoint=/bin/sh",
                    image,
                    "-ec",
                    *command,
                )
                source = experiment if experiment is not None else submission
                if source is not None:
                    self.upload(name, source, name if experiment is not None else "app")
                result = self.cli(
                    "start",
                    "-a",
                    name,
                    check=False,
                    strict_utf8=experiment is not None and capture_outputs is None,
                    separate_streams=capture_outputs is not None,
                    timeout=90 if submission is not None or experiment is not None else 600,
                )
                result.code = int(self.cli("inspect", "--format", "{{.State.ExitCode}}", name).output)
                if grading and result.code:
                    state = json.loads(self.cli("inspect", "--format", "{{json .State}}", name).output)
                    if state["OOMKilled"] or state["Error"]:
                        raise InfrastructureError(state["Error"] or "Docker killed the verifier for memory use")
                if experiment is not None and outputs and result.code:
                    with tempfile.TemporaryDirectory() as tmp:
                        self.cli("cp", name + ":" + ready, tmp)
                if grading:
                    with tempfile.TemporaryDirectory() as tmp:
                        filename = "checker-error.json" if result.code else "reward-details.json"
                        report = Path(tmp) / filename
                        # A failed verifier may abort before it can identify a criterion.
                        copied = self.cli(
                            "cp", name + ":/logs/verifier/" + filename, str(report), check=not result.code
                        )
                        if not copied.code:
                            try:
                                result.report = json.loads(report.read_text())
                            except ValueError:
                                if not result.code:
                                    raise
                if capture is not None and (result.code == 0 or not capture_on_success):
                    with tempfile.TemporaryDirectory() as tmp:
                        flags = Path(tmp) / "present"
                        self.cli("cp", name + ":" + inventory, str(flags))
                        if flags.is_symlink() or not flags.is_file() or flags.stat().st_size != len(collect):
                            raise InfrastructureError("Missing or incomplete handoff inventory")
                        present = flags.read_bytes()
                        if set(present) - set(b"01"):
                            raise InfrastructureError("Invalid handoff inventory")
                    capture.mkdir(parents=True)
                    for path, exists in zip(collect, present):
                        if exists == ord("0"):
                            continue
                        dest = capture / path
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        self.cli("cp", name + ":/app/" + path, str(dest))
                        digest(capture)
                return result
            finally:
                self.cli("rm", "-fv", name, check=False)


def build(ctx, folder, label, fresh=False):
    log = ctx.folder / (label + ".log")
    image = ctx.runtime.build(folder, log, fresh=fresh)
    ctx.event("build", label=label, image=image, log=log.name, fresh=fresh)
    return image


def execute(ctx, image, script, label, *, candidate=None, silent=False, **kwargs):
    if not silent:
        ctx.event("command", label=label, command=script, image=image)
    try:
        result = ctx.runtime.execute(image, script, **kwargs)
    except subprocess.TimeoutExpired as exc:
        # A different worker may have logged the latest command.
        exc.execution_label = label
        raise
    if not silent:
        ctx.event("result", label=label, candidate=candidate, exit_code=result.code, output=result.output)
    return result
