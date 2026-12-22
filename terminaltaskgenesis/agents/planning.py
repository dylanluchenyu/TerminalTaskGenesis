"""Define the public contract before creating any workspace files."""

import json
import math
import re
from decimal import Decimal

from ..core import nonempty, relative, require, save
from .prompts import PLAN


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def validate_measurement(key, entry, outputs):
    op = entry.get("operator")
    ref = entry.get("reference")
    tol = entry.get("tolerance", 0)
    require(
        entry.get("artifact") in outputs,
        "planning",
        f"{key} needs a declared artifact",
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


def numeric_limits(rule):
    """Inclusive bounds shared by the published instruction and the evidence checks."""
    ref = Decimal(str(rule["reference"]))
    tol = Decimal(str(rule.get("tolerance", 0)))
    lower = None if rule["operator"] == "le" else ref - tol
    upper = None if rule["operator"] == "ge" else ref + tol
    return lower, upper


def accepts_number(rule, value):
    lower, upper = numeric_limits(rule)
    return (lower is None or value >= lower) and (upper is None or value <= upper)


def public_condition(rule):
    description = f"{rule['text']} (artifact `{rule['artifact']}`)"
    target = rule.get("reference")
    if not number(target):
        expected = (
            json.dumps(target, ensure_ascii=False)
            if target is not None
            else "the result derived from the starting materials"
        )
        return f"{description}. The result must equal {expected}."

    lower, upper = numeric_limits(rule)
    if lower is None:
        condition = f"value <= {upper:f}"
    elif upper is None:
        condition = f"value >= {lower:f}"
    elif lower == upper:
        condition = f"value = {lower:f}"
    else:
        condition = f"{lower:f} <= value <= {upper:f}"
    if "tolerance" in rule:
        description += f". Target {target}, absolute tolerance {rule['tolerance']}"
    return f"{description}. Pass if `{condition}`."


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
        requirements = spec.get("requirements")
        require(isinstance(requirements, dict) and requirements, "planning", "Missing public requirements")
        for key, rule in requirements.items():
            require(
                re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]*", key) and nonempty(rule.get("text")),
                "planning",
                f"Missing public condition for {key}",
            )
            validate_measurement(key, rule, spec["artifacts"])
        used = set()
        for key, entry in rubric.items():
            parents = entry["from"]
            require(
                re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]*", key)
                and isinstance(parents, list)
                and parents
                and set(parents) <= initial.keys()
                and all(
                    nonempty(entry[field]) for field in ("criterion", "check", "observable", "violation")
                ),
                "planning",
                f"Rule {key} needs initial rubric IDs, a public condition, an observable, a check and a violation",
            )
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
        description = "\n".join([spec["instruction"]] + [r["text"] for r in requirements.values()])
        explicit = re.findall(r"/app/([\w./-]+)", description)
        explicit.extend(re.findall(r"`([\w./-]+/[\w.-]+)`", description))
        for path in explicit:
            path = path.removeprefix("/app/").removeprefix("./").rstrip("./")
            require(
                path in paths
                or any(f.startswith(path + "/") or path.startswith(f + "/") for f in outputs)
                or any(f.startswith(path + "/") for f in inputs),
                "planning",
                f"Unprovided path /app/{path}",
            )
        ctx.reset_submissions()
        ctx.plan = plan
        ctx.final_rubric = {}
        lines = [spec["instruction"], "\nWork in /app. All listed paths are relative to this directory."]
        for title, entries in [
            ("Starting materials", inputs),
            ("Deliverables", outputs),
            (
                "Public requirements (all must hold)",
                {key: public_condition(r) for key, r in requirements.items()},
            ),
        ]:
            if entries:
                lines += ["\n## " + title, ""] + [f"- {k} — {v}" for k, v in entries.items()]
        ctx.instruction = "\n".join(lines) + "\n"
        (ctx.folder / "instruction.md").write_text(ctx.instruction)
        ctx.event(
            "contract",
            files=list(inputs),
            artifacts=outputs,
            requirements=requirements,
            draft=rubric,
            dropped=dropped,
        )
