"""The only production executor. Build public and private images from disjoint contexts."""

from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from uuid import uuid4

from .core import digest, relative


@dataclass
class Result:
    code: int
    output: str


def dockerfile(workspace, private=False):
    install = workspace["install"].strip()
    recipe = [f"FROM {workspace['base_image']}", "WORKDIR /app"]
    if install:
        recipe.append("RUN " + json.dumps(["/bin/sh", "-ec", install]))
    recipe.append("COPY . /tests/" if private else "COPY workspace/ /app/")
    return "\n".join(recipe) + "\n"


class Docker:
    def cli(self, *args, timeout=90, check=True):
        if not shutil.which("docker"):
            raise RuntimeError(
                "Docker is required for workspace execution. Use --until planning for a draft."
            )
        proc = subprocess.run(
            ["docker", *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            timeout=timeout,
        )
        result = Result(proc.returncode, proc.stdout[-5000:])
        if check and result.code:
            raise RuntimeError(f"docker {args[0]} failed: {result.output}")
        return result

    def build(self, folder, log, fresh=False):
        with tempfile.TemporaryDirectory() as tmp:
            iid = Path(tmp) / "image"
            flags = ["--no-cache"] if fresh else []
            result = self.cli(
                "build", *flags, "--iidfile", str(iid), str(folder.resolve()), timeout=420, check=False
            )
            log.write_text(result.output)
            if result.code:
                raise RuntimeError(result.output)
            return iid.read_text().strip()

    def execute(self, image, script, *, capture=None, outputs=(), submission=None, experiment=None):
        name = "terminaltaskgenesis-" + uuid4().hex
        # A judge sees the public image and an isolated copy of the submitted files.
        # Keeping them separate preserves both missing files and the original inputs.
        location = f"/{name}"
        options = ["--env", f"SUBMISSION={location}"] if experiment is not None else []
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
            script,
        )
        try:
            if submission is not None:
                self.cli("cp", str(submission.resolve()) + "/.", name + ":/app/")
            if experiment is not None:
                self.cli("cp", str(experiment.resolve()), name + ":" + location)
            result = self.cli(
                "start",
                "-a",
                name,
                check=False,
                timeout=90 if submission is not None or experiment is not None else 600,
            )
            result.code = int(self.cli("inspect", "--format", "{{.State.ExitCode}}", name).output)
            if capture is not None:
                capture.mkdir(parents=True)
                for path in outputs:
                    dest = capture / relative(path)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    copy = self.cli("cp", name + ":/app/" + path, str(dest), check=False)
                    if (
                        copy.code
                        and "could not find" not in copy.output.lower()
                        and "no such" not in copy.output.lower()
                    ):
                        raise RuntimeError(copy.output)
                    digest(capture)
            return result
        finally:
            self.cli("rm", "-fv", name, check=False)


def build(ctx, folder, label, fresh=False):
    log = ctx.folder / (label + ".log")
    image = ctx.runtime.build(folder, log, fresh=fresh)
    ctx.event("build", label=label, image=image, log=log.name, fresh=fresh)
    return image


def execute(ctx, image, script, label, **kwargs):
    ctx.event("command", label=label, command=script, image=image)
    result = ctx.runtime.execute(image, script, **kwargs)
    ctx.event("result", label=label, exit_code=result.code, output=result.output)
    return result
