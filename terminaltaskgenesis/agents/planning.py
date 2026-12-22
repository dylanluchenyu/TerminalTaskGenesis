"""Define the public contract before creating any workspace files."""

import math
import re

from ..core import nonempty, relative, require, save
from .prompts import PLAN


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def validate_measurement(key, entry, outputs):
    op = entry["operator"]
    ref = entry.get("reference")
    tol = entry.get("tolerance", 0)
    require(
        entry["artifact"] in outputs and nonempty(entry["observable"]) and nonempty(entry["violation"]),
        "planning",
        f"{key} needs a declared artifact, observable and violation",
    )
    require(
        op in ("eq", "le", "ge")
        and (number(ref) or (op == "eq" and ("reference" not in entry or nonempty(ref)))),
        "planning",
        f"Missing or invalid reference for {key}",
    )
    require(
        "tolerance" not in entry
        or (number(ref) and number(tol) and tol >= 0 and nonempty(entry.get("justification"))),
        "planning",
        f"Unjustified tolerance for {key}",
    )


class PlanningAgent:
    def run(self, ctx):
        plan = ctx.ask(
            "planning",
            PLAN,
            research=ctx.idea,
            feedback=ctx.repair_reason,
            previous=ctx.plan if ctx.repair_reason else None,
        )
        save(ctx.folder / "plan.json", plan)
        spec, env = plan["task_specification"], plan["environment_plan"]
        rubric = plan["refined_rubric"]
        initial = ctx.idea["initial_rubric"]
        require(isinstance(rubric, dict) and rubric, "planning", "Missing refined rubric")
        used = set()
        for key, entry in rubric.items():
            parents = entry["from"]
            require(
                re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]*", key)
                and isinstance(parents, list)
                and parents
                and set(parents) <= initial.keys()
                and all(nonempty(entry[field]) for field in ("criterion", "check", "boundary")),
                "planning",
                f"Rule {key} needs initial rubric IDs, a public condition, a check and a boundary",
            )
            validate_measurement(key, entry, spec["artifacts"])
            used.update(parents)
        dropped = plan.get("dropped", {})
        require(
            isinstance(dropped, dict)
            and initial.keys() - used == dropped.keys()
            and all(nonempty(reason) for reason in dropped.values()),
            "planning",
            "Account for every unused initial criterion with a reason",
        )
        inputs, outputs = env["files"], spec["artifacts"]
        require(
            nonempty(spec["instruction"])
            and isinstance(inputs, dict)
            and isinstance(outputs, dict)
            and outputs
            and all(nonempty(text) for text in (*inputs.values(), *outputs.values()))
            and nonempty(env["smoke"])
            and isinstance(env["dependencies"], list)
            and all(nonempty(dep) for dep in env["dependencies"]),
            "planning",
            "Incomplete workspace contract",
        )
        paths = set(inputs) | set(outputs)
        for name in paths:
            relative(name)
        explicit = re.findall(r"/app/([\w./-]+)", spec["instruction"])
        explicit.extend(re.findall(r"`([\w./-]+/[\w.-]+)`", spec["instruction"]))
        for path in explicit:
            path = path.removeprefix("/app/").removeprefix("./").rstrip("./")
            require(
                path in paths
                or any(f.startswith(path + "/") or path.startswith(f + "/") for f in outputs)
                or any(f.startswith(path + "/") for f in inputs),
                "planning",
                f"Unprovided path /app/{path}",
            )
        ctx.plan = plan
        lines = [spec["instruction"], "\nWork in /app. All listed paths are relative to this directory."]
        for title, entries in [
            ("Starting materials", inputs),
            ("Deliverables", outputs),
            ("Acceptance criteria", ctx.criteria),
        ]:
            if entries:
                lines += ["\n## " + title, ""] + [f"- {k} — {v}" for k, v in entries.items()]
        ctx.instruction = "\n".join(lines) + "\n"
        (ctx.folder / "instruction.md").write_text(ctx.instruction)
        ctx.event("contract", files=list(inputs), artifacts=outputs, refined_rubric=rubric, dropped=dropped)
