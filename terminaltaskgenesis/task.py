"""Export exactly the public workspace, chosen solution and separate Harbor verifier."""

import json
import shutil

from .core import digest


def freeze(ctx):
    root = ctx.folder / "frozen"
    root.mkdir()
    shutil.copytree(ctx.environment, root / "environment")
    shutil.copytree(ctx.grader.folder, root / "tests")
    (root / "instruction.md").write_text(ctx.instruction)
    artifacts = json.dumps(["/app/" + path for path in ctx.artifacts], ensure_ascii=False)
    (root / "task.toml").write_text(f"""schema_version = "1.0"
artifacts = {artifacts}

[agent]
timeout_sec = 600

[verifier]
environment_mode = "separate"
timeout_sec = 90

[environment]
cpus = 1
memory_mb = 1024
""")
    solution = root / "solution"
    solution.mkdir()
    script = solution / "solve.sh"
    script.write_text('#!/bin/sh\nset -eu\ncd "${APP_DIR:-/app}"\n' + ctx.valid_solutions[0].script + "\n")
    script.chmod(0o755)
    sources = ctx.idea["materials"]
    lines = ["# " + ctx.topic, "", ctx.idea["task_idea"], "", "## Source observations", ""]
    for key, item in sources.items():
        lines.append(f"- {key} · {item['fact']} ({item['url']})")
    lines.extend(["", "## Initial rubric", ""])
    for key, entry in ctx.idea["initial_rubric"].items():
        lines.append(f"- {key} ({', '.join(entry['sources'])}) — {entry['criterion']}")
    for key, reason in ctx.plan.get("dropped", {}).items():
        lines.append(f"- Dropped {key} — {reason}")
    lines.extend(["", "## Grading", ""])
    for key, entry in ctx.rubric.items():
        source = ", ".join(entry["from"]) or "public instruction"
        lines.append(f"- {key} (from {source}) — {entry['criterion']} · {entry['check']}")
    lines.extend(
        [
            "",
            "## Reproduction",
            "",
            "Build environment/ from scratch. Run solution/solve.sh from /app. Transfer only the "
            "artifacts in task.toml to the separate verifier. Run /tests/test.sh to produce "
            "/logs/verifier/reward.txt. Keep solution/ and tests/ outside the solver workspace.",
        ]
    )
    (root / "README.md").write_text("\n".join(lines) + "\n")
    ctx.frozen = root
    ctx.fingerprint = digest(root)
    ctx.holdout = []
    ctx.event("freeze", reference=ctx.valid_solutions[0].name, files=ctx.fingerprint)
