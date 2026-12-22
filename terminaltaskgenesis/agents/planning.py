"""Define the public contract before creating any workspace files."""

import re
from ..core import relative, require, save

PLAN = """Design one self-contained offline task performed in a Linux terminal working in /app.
Choose the workflow, languages, tools, filenames and deliverables from the evidence. Write a precise
public specification, with constraints, schemas or tolerances and a reproducible starting symptom
where relevant. Provide every input, code file, fixture and document the solver needs. Do not
require an unavailable service. Artifacts may be edited inputs, new files or directories.
All paths in the maps are relative to /app. The verifier sees only artifacts and pristine inputs,
so make every required outcome independently observable. Include real alternatives and plausible
single-rule failures. Resolve the research questions. Split or merge initial criteria as needed,
tracing each refined criterion to the initial rubric. Map each unused initial criterion ID to
a reason in "dropped". Leave this map empty if all initial criteria are covered.
Specify one meaningful edge per rule, including a passing and a failing example.
Keep every condition needed to solve the task public. Return
{"task_specification":{"instruction":"public Markdown task","artifacts":{"path":"what to submit"}},
"environment_plan":{"files":{"path":"public starting contents and purpose"},
"dependencies":["tool and version"],"smoke":"what the initial-state check must establish"},
"refined_rubric":{"rule_id":{"from":["R1"],"criterion":"precise public acceptance condition",
"check":"private method to check it","boundary":"private examples around a public condition"}},
"dropped":{}}.
Use simple ASCII criterion IDs. Explain necessary facts in the public files, keep answers and
grading methods private. Design a fresh task when prior feedback indicates a contradiction."""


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
                and all(entry[field].strip() for field in ("criterion", "check", "boundary")),
                "planning",
                f"Rule {key} needs initial rubric IDs, a public condition, a check and a boundary",
            )
            used.update(parents)
        dropped = plan.get("dropped", {})
        require(
            isinstance(dropped, dict)
            and initial.keys() - used == dropped.keys()
            and all(reason.strip() for reason in dropped.values()),
            "planning",
            "Account for every unused initial criterion with a reason",
        )
        inputs, outputs = env["files"], spec["artifacts"]
        require(
            spec["instruction"].strip()
            and isinstance(inputs, dict)
            and isinstance(outputs, dict)
            and outputs
            and env["smoke"]
            and isinstance(env["dependencies"], list),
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
