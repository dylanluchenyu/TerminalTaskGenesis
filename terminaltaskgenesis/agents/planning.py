"""Define the public contract before creating any workspace files."""

import json
import math
import re
from decimal import Decimal
from typing import Collection, Optional

from ..core import Problem, Run, nonempty, relative, require, save
from ..task import AGENT_TIMEOUT
from .prompts import PLAN


def number(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def validate_measurement(key: str, entry: dict, outputs: Collection[str]) -> None:
    """Reject a public condition without a declared artifact or a usable comparison."""
    op = entry.get("operator")
    ref = entry.get("reference")
    tol = entry.get("tolerance", 0)
    require(
        nonempty(entry.get("artifact")) and entry["artifact"] in outputs,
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


def numeric_limits(rule: dict) -> tuple[Optional[Decimal], Optional[Decimal]]:
    """Inclusive bounds shared by the published instruction and the evidence checks."""
    ref = Decimal(str(rule["reference"]))
    tol = Decimal(str(rule.get("tolerance", 0)))
    lower = None if rule["operator"] == "le" else ref - tol
    upper = None if rule["operator"] == "ge" else ref + tol
    return lower, upper


def accepts_number(rule: dict, value: Decimal) -> bool:
    lower, upper = numeric_limits(rule)
    return (lower is None or value >= lower) and (upper is None or value <= upper)


def public_condition(rule: dict) -> str:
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


def runtime_outputs(spec: dict, env: dict) -> dict:
    """Map paths produced on invocation to the public rules for their producers."""
    rules = spec["requirements"]
    outputs = env.get("runtime_outputs", {})
    require(isinstance(outputs, dict), "planning", "runtime_outputs must map paths to public IDs")
    if "runtime_outputs" not in env:
        # Older plans have no path roles. Require an explicit creation clause in both
        # public texts and a reproduction sequence that invokes its artifact first.
        steps = env.get("reproduction_steps", "")
        creation = (
            r"(?:\bmust|,)\s+(?:create|generate|write|produce)\s+"
            r"(?:(?:a|an|the)\s+(?:(?!from\b|using\b|with\b)[\w-]+\s+)*)?`/app/([^`]+)`"
        )
        for key, rule in rules.items():
            producer = re.search(rf"/app/{re.escape(rule['artifact'])}(?![\w/+-]|\.\w)", steps)
            if not producer:
                continue
            for match in re.finditer(creation, rule["text"]):
                path = match[1]
                observed = re.search(rf"/app/{re.escape(path)}(?![\w/+-]|\.\w)", steps)
                if match[0] in spec["instruction"] and observed and observed.start() >= producer.end():
                    require(path not in outputs or outputs[path] == key, "planning", f"Ambiguous producer for {path}")
                    outputs[path] = key

    for path, key in outputs.items():
        require(
            nonempty(path) and nonempty(key) and key in rules,
            "planning",
            f"runtime_outputs[{path!r}] must be one public requirement ID without explanation",
        )
        relative(path)
        token = rf"(?<![\w./+-])(?:/app/)?{re.escape(path)}/?(?![\w/+-]|\.\w)"
        require(
            re.search(token, spec["instruction"])
            and (path.startswith(rules[key]["artifact"] + "/") or re.search(token, rules[key]["text"])),
            "planning",
            f"Clarify when {rules[key]['artifact']} produces {path} under {key}",
        )
    return outputs


class PlanningAgent:
    def run(self, ctx: Run) -> None:
        """Turn ctx.idea and retry feedback into ctx.plan and the public ctx.instruction.

        Keep a rejected proposal in ctx.proposed_plan for review and the next attempt.
        """
        plan = ctx.ask(
            "planning",
            PLAN,
            research=ctx.idea,
            feedback=ctx.repair_reason,
            previous=(ctx.proposed_plan or ctx.plan) if ctx.repair_reason else None,
        )
        ctx.proposed_plan = plan
        save(ctx.folder / "plan.json", plan)
        spec, env = plan["task_specification"], plan["environment_plan"]
        rubric = plan["refined_rubric"]
        initial = ctx.idea["initial_rubric"]
        require(isinstance(spec, dict), "planning", "Expected a task_specification object")
        require(isinstance(env, dict), "planning", "Expected an environment_plan object")
        if "metadata" in spec:
            meta = spec["metadata"]
            require(
                isinstance(meta, dict)
                and nonempty(meta.get("category"))
                and nonempty(meta.get("subcategory"))
                and isinstance(meta.get("tags"), list)
                and all(nonempty(tag) for tag in meta["tags"]),
                "planning",
                "Metadata needs a category, subcategory and a list of text tags",
            )
        require(
            "reproduction_steps" not in env or nonempty(env["reproduction_steps"]),
            "planning",
            "Expected reproduction_steps to be nonempty text",
        )
        require(isinstance(rubric, dict) and rubric, "planning", "Missing refined rubric")
        requirements = spec.get("requirements")
        require(isinstance(requirements, dict) and requirements, "planning", "Missing public requirements")
        for key, rule in requirements.items():
            require(
                re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]*", key)
                and isinstance(rule, dict)
                and nonempty(rule.get("text")),
                "planning",
                f"Missing public condition for {key}",
            )
        used = set()
        for key, entry in rubric.items():
            require(isinstance(entry, dict), "planning", f"Expected an object for rubric item {key}")
            parents = entry.get("from")
            require(
                re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]*", key)
                and isinstance(parents, list)
                and parents
                and all(nonempty(parent) and parent in initial for parent in parents)
                and all(
                    nonempty(entry.get(field)) for field in ("criterion", "check", "observable", "violation")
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
        for key, rule in requirements.items():
            validate_measurement(key, rule, outputs)
        paths = set(inputs) | set(outputs)
        try:
            for name in paths:
                relative(name)
            generated = runtime_outputs(spec, env)
        except ValueError as exc:
            raise Problem("planning", str(exc)) from exc
        paths.update(generated)
        description = "\n".join([spec["instruction"]] + [r["text"] for r in requirements.values()])
        # Match a whole declared path before splitting prose at spaces. Keep unknown
        # references for validation, including names that extend a declared prefix.
        declared = "|".join(map(re.escape, sorted(paths, key=len, reverse=True)))
        boundary = r"""(?=[.,;:!?]?(?:$|[\s`'"()\[\]{}]))"""
        explicit = re.findall(
            rf"/app/(?:{declared}){boundary}" + r"""|/app/[^\s`'"<>()\[\]{}]+""", description
        )
        explicit.extend(re.findall(r"`([\w./-]+/[\w.-]+)`", description))
        mentioned = {p.removeprefix("/app/").removeprefix("./").rstrip("./") for p in explicit}
        # Setup scripts may be the only place spelling out a directory child's full path.
        for body in inputs.values():
            mentioned.update(re.findall(r"(?<![\w./-])(?:[\w.-]+/)+[\w.-]+", body))
        for raw in explicit:
            path = raw.removeprefix("/app/").removeprefix("./")
            if path not in paths:
                path = path.rstrip("./,;:!?")
            # A child named in full may also be cited relative to its enclosing deliverable.
            if raw == path and ".." not in path.split("/"):
                roots = {root for root in outputs if f"{root}/{path}" in mentioned}
                if not roots:
                    # A public check may name a new path inside a submitted tree.
                    # Require both a unique rule binding and evidence of that subtree.
                    token = rf"(?<![\w./-]){re.escape(path)}(?![\w/-]|\.\w)"
                    owners = {r["artifact"] for r in requirements.values() if re.search(token, r["text"])}
                    if len(owners) == 1:
                        subtree = f"{next(iter(owners))}/{path.split('/', 1)[0]}"
                        if any(p == subtree or p.startswith(subtree + "/") for p in mentioned):
                            continue
                elif len(roots) == 1:
                    continue
            require(
                path in paths
                or any(f.startswith(path + "/") for f in paths)
                or any(path.startswith(f + "/") for f in outputs),
                "planning",
                f"Unprovided path /app/{path}",
            )
        ctx.reset_submissions()
        ctx.plan = plan
        ctx.proposed_plan = {}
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
        lines += [
            "",
            f"You have {AGENT_TIMEOUT} seconds to complete this task. "
            "Do not cheat by using online solutions or hints specific to this task.",
        ]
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
