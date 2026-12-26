"""Exercise the complete pipeline with literal, trusted shell fixtures. No production fallback."""

import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from terminaltaskgenesis.core import FAIL, PASS, STAGES, digest
from terminaltaskgenesis.pipeline import Pipeline
from terminaltaskgenesis.runtime import Result


def offline_requests(test):
    """Run local fixtures without the real provider's launch delay."""
    from unittest.mock import patch
    from terminaltaskgenesis.model import MODEL_REQUESTS

    interval = patch.object(MODEL_REQUESTS, "min_launch_interval_s", 0)
    interval.start()
    test.addCleanup(interval.stop)


class FixtureRuntime:
    """Only for the fixed commands below. Model code always goes through Docker in production."""

    def build(self, folder, log, fresh=False):
        log.write_text("fixture build")
        return str(folder)

    def execute(self, image, script, *, capture=None, outputs=(), submission=None, experiment=None):
        image = Path(image)
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "app"
            logs = Path(tmp) / "logs"
            if submission is None:
                shutil.copytree(image / "workspace", app)
                assert not (app / "tests").exists()
                assert not (app / "solution").exists()
            else:
                shutil.copytree(submission, app)
                assert script == "sh /tests/test.sh" or script.startswith("sh /tests/comparisons/")
                script = script.replace("/tests/", '"$TESTS_DIR"/')
            env = {
                "APP_DIR": str(app),
                "VERIFIER_LOG_DIR": str(logs),
                "PATH": os.defpath,
            }
            if submission is not None:
                env.update(TESTS_DIR=str(image))
            if experiment is not None:
                assert submission is None
                env["SUBMISSION"] = str(shutil.copytree(experiment, Path(tmp) / "submission"))
            proc = subprocess.run(
                ["/bin/sh", "-ec", script], cwd=app, env=env, timeout=3, text=True, capture_output=True
            )
            if capture:
                capture.mkdir(parents=True)
                for name in outputs:
                    source = app / name
                    dest = capture / name
                    dest.parent.mkdir(exist_ok=True, parents=True)
                    if source.is_dir():
                        shutil.copytree(source, dest)
                    elif source.exists():
                        shutil.copyfile(source, dest)
            if script == 'sh "$TESTS_DIR"/test.sh' and proc.returncode == 0:
                assert (logs / "reward.txt").read_text().strip() in ("0", "1")
            return Result(proc.returncode, proc.stdout + proc.stderr)


class Author:
    def __init__(self):
        self.calls = []
        self.prompts = []
        self.instruction = "Read in/queue and write a daily queue report. Each input line is a record."
        self.files = {"in/queue": "red\nblue\nred\n"}
        self.artifacts = {"out/colors": "Sorted unique colors", "out/count": "Total records"}
        self.rules = {
            "colors": "Sorted unique colors, ignoring empty lines",
            "count": "Decimal line count with optional surrounding whitespace",
        }
        self.edges = {
            "colors": "An empty line versus a line of spaces",
            "count": "Whitespace versus off-by-one",
        }
        self.solve = "mkdir out\nsort -u in/queue > out/colors\nwc -l < in/queue > out/count"
        self.other = "mkdir out\nsort in/queue | uniq > out/colors\nawk 'END{print NR}' in/queue > out/count"
        self.wrong = "mkdir out\ncp in/queue out/colors\necho 3 > out/count"
        self.smoke = "test -s in/queue && test ! -e out"
        self.checks = {
            "colors": """test -f out/colors && sed '/^$/d' out/colors | cmp -s - "$TESTS_DIR/fixtures/colors" """,
            "count": """test -f out/count && awk 'NF != 1 || $1 !~ /^0*3$/ {bad=1} END {exit (bad || NR != 1)}' out/count""",
        }
        self.probes = {
            "colors": """sed '/^$/d' "$1" """,
            "count": """awk 'NF==1 && NR==1 && $1 ~ /^[0-9]+$/ {value=$1+0} END{print value}' "$1" """,
        }
        self.references = {
            "colors": 'sort -u "in/queue"',
            "count": """awk 'END{print NR}' "in/queue" """,
        }
        self.fixture = {"colors": "blue\nred\n"}
        self.initial = self.checks
        self.failures = {}
        self.revisions = 0

    def __call__(self, role, prompt, inputs):
        self.calls.append((role, inputs))
        self.prompts.append((role, prompt))
        if self.failures.get(role):
            self.failures[role] -= 1
            raise ValueError("injected failure")
        if role == "research":
            return {
                "task_idea": "Queue report",
                "initial_rubric": {"R1": {"criterion": "Report the queue accurately", "sources": ["S1"]}},
                "questions": [],
                "materials": [
                    {"id": "S1", "quote": "daily queue", "fact": "Operator needs a daily queue review"}
                ],
            }
        if role == "planning":
            return dict(
                task_specification=dict(
                    instruction=self.instruction,
                    artifacts=self.artifacts,
                    requirements={
                        key: dict(text=self.rules[key], artifact=path, operator="eq")
                        for key, path in zip(self.rules, self.artifacts)
                    },
                ),
                environment_plan=dict(
                    files=dict.fromkeys(self.files, "Required starting file"),
                    dependencies=["POSIX sh and core utilities"],
                    smoke="check initial state",
                ),
                refined_rubric={
                    k: {
                        "from": ["R1"],
                        "artifact": list(self.artifacts)[list(self.rules).index(k)],
                        "observable": text,
                        "operator": "eq",
                        "violation": self.edges[k],
                        "criterion": text,
                        "check": f"Private method for {k}",
                    }
                    for k, text in self.rules.items()
                },
            )
        if role == "environment":
            return dict(base_image="debian:bookworm-slim", install="", files=self.files, smoke=self.smoke)
        if role == "refinement":
            self.revisions += 1
            return dict(
                checks=self.checks,
                fixtures=self.fixture,
                reasons={k: f"Measure {v}" for k, v in self.rules.items()},
                rubric_updates={
                    k: dict(
                        check=f"Verify {v} against the original input",
                        observable=v,
                        violation=self.edges[k],
                    )
                    for k, v in self.rules.items()
                },
            )
        if role == "verifier":
            return dict(checks=self.initial, fixtures=self.fixture)
        if role == "solution":
            if inputs["trial"] == 1 and not inputs["observations"]:
                return {"script": "ls -R", "done": False}
            script = [self.solve, self.other, self.wrong, "exit 1"][(inputs["trial"] - 1) % 4]
            return {"script": script, "done": True}
        if role == "solution_judge":
            if not inputs["experiments"]:
                commands = {}
                for key, script in self.probes.items():
                    commands[key] = dict(script=f"# judge {inputs['judge_id']}\n{script}")
                    if key in self.references:
                        commands[key]["reference"] = self.references[key]
                return {"run": commands}
            votes = {}
            for reading in inputs["experiments"]:
                key = reading["rule"]
                value = reading.get("probe", {}).get("output")
                if reading.get("error"):
                    status = "UNKNOWN"
                elif not reading["present"]:
                    status = FAIL
                elif key == "delay":
                    status = PASS if float(value) <= 10.25 else FAIL
                else:
                    status = PASS if value == reading["reference"]["output"] else FAIL
                votes[key] = dict(
                    status=status, reason=f"Observed {value!r} for {key}", experiment=reading["id"]
                )
            return {"rules": votes}
        if role == "cases":
            cases = self.cases(inputs["split"], inputs["round"])
            return {"cases": {k: cases[k] for k in inputs["targets"]}}
        if role == "judge":
            return {"issues": []}
        raise AssertionError(role)

    def cases(self, split, index):
        n = index + (2 if split == "held" else 1)
        return {
            "colors": dict(edit=f"echo noise{n} >>out/colors", description="Invent a record"),
            "count": dict(edit=f"echo {n + 5} >out/count", description="Double count records"),
        }


class ShellFix(Author):
    """A second, unrelated task, without any change in the production pipeline."""

    def __init__(self):
        super().__init__()
        self.files = {"scripts/title.sh": 'echo "$1"\n', "samples/label": "sample\n"}
        self.instruction = (
            "Fix scripts/title.sh so that sh scripts/title.sh NAME uppercases the "
            "daily queue label NAME. NAME consists of ASCII letters."
        )
        self.artifacts = {"scripts/title.sh": "Correct the normalizer"}
        self.rules = {"upper": "Uppercase the first argument"}
        self.edges = {"upper": "Single-letter names must work too"}
        self.solve = "echo 'echo \"$1\" | tr a-z A-Z' > scripts/title.sh"
        self.other = """cat > scripts/title.sh <<'SH'
printf '%s\\n' "$1" | awk '{print toupper($0)}'
SH"""
        self.wrong = "echo 'echo DEMO' >scripts/title.sh"
        self.smoke = 'test "$(sh scripts/title.sh demo)" = demo'
        self.initial = self.checks = {
            "upper": 'test "$(sh scripts/title.sh Zebra)" = ZEBRA && test "$(sh scripts/title.sh a)" = A'
        }
        self.probes = {"upper": 'sh "$1" purple && sh "$1" b'}
        self.references = {"upper": "printf 'purple\\nb\\n' | tr a-z A-Z"}
        self.fixture = {}

    def cases(self, split, index):
        extra = "x" if split == "dev" else "y"
        return {"upper": dict(edit=f"echo 'echo {extra}' >>scripts/title.sh", description="Spurious line")}


class PipelineTests(unittest.TestCase):
    def setUp(self):
        offline_requests(self)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.doc = self.base / "notes.txt"
        self.doc.write_text("Review the daily queue")
        self.out = self.base / "run"
        self.author = Author()

    def generate(self, retries=0, until=None):
        self.pipeline = Pipeline(
            self.out, "Operations", self.author, sources=[self.doc], runtime=FixtureRuntime()
        )
        result = self.pipeline.run(retries, until)
        self.events = [json.loads(s) for s in (self.out / "trajectory.jsonl").read_text().splitlines()]
        return result

    def test_verifier_owns_only_its_staged_copy(self):
        from terminaltaskgenesis.agents.initial_verifier import wrapper

        # Running this fixture as root also exercises a directory uploaded by another UID.
        script = r"""set -eu
mkdir -p tests/inputs tests/checks upload/bundle
printf hello > upload/bundle/data
chmod 600 upload/bundle/data
touch upload/bundle/run
chmod 750 upload/bundle/run
if [ "$(id -u)" = 0 ]; then chown -R 12345:12345 upload/bundle; fi
before=$(ls -ln upload/bundle)
cat > tests/checks/owner.sh <<'CHECK'
test -z "$(find bundle ! -user "$(id -u)" -print)" &&
test "$(cat bundle/data)" = hello &&
test -x bundle/run && test -z "$(find bundle/data ! -perm 0600 -print)"
CHECK
cat > tests/test.sh <<'RUNNER'
""" + wrapper(["owner"], ["bundle"]) + """RUNNER
APP_DIR="$PWD/upload" VERIFIER_LOG_DIR="$PWD/logs" sh tests/test.sh
test "$before" = "$(ls -ln upload/bundle)"
test "$(cat logs/reward.txt)" = 1
"""
        subprocess.run(["sh", "-ec", script], cwd=self.base, capture_output=True, check=True)

    def test_multifile_handoffs_and_replay(self):
        result = self.generate()
        self.assertEqual(result["result"], "accepted", result)
        ctx = self.pipeline.ctx
        task = self.out / "accepted"
        self.assertEqual(
            set(p.name for p in task.iterdir()),
            {"README.md", "task.toml", "instruction.md", "environment", "solution", "tests"},
        )
        self.assertEqual(digest(task), ctx.fingerprint)
        self.assertEqual(set(digest(task / "environment")), {"Dockerfile", "workspace/in/queue"})
        self.assertIn('"/app/out/count"', (task / "task.toml").read_text())
        self.assertIn('name = "terminaltaskgenesis/', (task / "task.toml").read_text())
        self.assertIn("[metadata]", (task / "task.toml").read_text())
        self.assertIn("## Verification explanation", (task / "README.md").read_text())
        self.assertIn("\n\nYou have 600 seconds", (task / "instruction.md").read_text())
        self.assertIn('"/app/out"', (task / "tests/Dockerfile").read_text())
        self.assertEqual(set(e["stage"] for e in self.events), set(STAGES))
        self.assertEqual([e["seq"] for e in self.events], list(range(1, len(self.events) + 1)))
        self.assertEqual(len(ctx.valid_solutions), 2)
        self.assertEqual(len([c for c in ctx.candidates if c.role == "solution"]), 4)
        trials = [x for k, x in self.author.calls if k == "solution"]
        retry = next(t for t in trials if t["trial"] == 1 and t["observations"])
        self.assertIn("queue", retry["observations"][0]["output"])
        for t in trials:
            self.assertEqual(
                set(t),
                {
                    "instruction",
                    "files",
                    "dependencies",
                    "base_image",
                    "approach",
                    "trial",
                    "remaining",
                    "observations",
                },
            )
            self.assertEqual(t["files"], self.author.files)
        report = json.loads((self.out / "attempt-00/validation.json").read_text())
        self.assertEqual(report["held_out"]["invalid"], 2)
        self.assertEqual(report["held_out"]["valid"], 0)
        self.assertEqual(report["discrepancies"], [])
        self.assertEqual(report["grading_passes"], 2)

    def test_setup_helpers_require_explicit_solver_steps(self):
        from terminaltaskgenesis.agents.prompts import PLAN, CREATE
        from terminaltaskgenesis.runtime import dockerfile

        workspace = dict(base_image="debian:bookworm-slim", install="", files={"init": "mkdir state"})
        self.assertEqual(dockerfile(workspace).splitlines()[-1], "COPY workspace/ /app/")
        for prompt in (PLAN, CREATE):
            self.assertIn("Setup code in a plan is a draft", prompt)
            self.assertIn("preserve intentional starter defects", prompt)
            self.assertIn("No setup helper runs automatically", prompt)
            self.assertIn("smoke changes are discarded", prompt)
        self.assertIn("including the full directory prefix", PLAN)

    def test_planning_checks_the_original_instruction_in_one_call(self):
        from terminaltaskgenesis.agents.prompts import PLAN

        self.assertEqual(self.generate(until="planning")["result"], "draft")
        calls = [prompt for role, prompt in self.author.prompts if role == "planning"]
        self.assertEqual(calls, [PLAN])
        original = self.pipeline.ctx.plan["task_specification"]["instruction"]
        self.assertEqual(original, self.author.instruction)
        self.assertEqual(self.pipeline.ctx.instruction.count("## Public requirements"), 1)
        self.assertTrue(self.pipeline.ctx.instruction.startswith(original + "\n"))
        self.assertLess(PLAN.index("Complete the Task Instruction"), PLAN.index("Extract Public Requirements"))
        self.assertLess(PLAN.index("Extract Public Requirements"), PLAN.index("Check both directions"))
        for phrase in (
            "original task_specification.instruction",
            "before the runner appends",
            "Completeness", "Faithfulness", "Consistency", "No extra constraints",
            "prohibitions and conditional obligations",
            "a final state cannot prove what happened throughout execution",
            "could meet all IDs while violating the instruction",
            "a fact about the starting workspace",
            "persistent state and metadata",
            "before emitting any JSON",
            "sentence by sentence",
            "required first steps, action limits and failure conditions",
            "correct the Public Requirements first",
            "Never rewrite the original instruction",
        ):
            self.assertIn(phrase, PLAN)
        self.assertIn(PLAN, (Path(__file__).resolve().parents[1] / "README.md").read_text())

    def test_planning_prompt_example_passes_unchanged(self):
        from terminaltaskgenesis.agents.prompts import PLAN

        example = json.loads(PLAN[PLAN.index("\n{") : PLAN.index("\nFor any other blocker")])
        self.assertEqual(set(example), {"task_specification", "environment_plan", "refined_rubric", "dropped"})
        self.assertEqual(set(example["task_specification"]), {"instruction", "metadata", "artifacts", "requirements"})
        spec = example["task_specification"]
        requirements = spec["requirements"]
        self.assertGreater(len(requirements), 1)
        self.assertEqual(requirements.keys(), example["refined_rubric"].keys())
        for key, rule in requirements.items():
            self.assertIn(rule["text"], spec["instruction"])
            self.assertEqual(example["refined_rubric"][key]["criterion"], rule["text"])
            self.assertEqual(example["refined_rubric"][key]["from"], ["R1"])
        base = self.author

        def answer(role, prompt, inputs):
            return example if role == "planning" else base(role, prompt, inputs)

        self.author = answer
        self.assertEqual(self.generate(until="planning")["result"], "draft")
        self.assertEqual(json.loads((self.pipeline.ctx.folder / "plan.json").read_text()), example)
        env = example["environment_plan"]
        self.assertEqual(set(env["files"]), {"words.txt"})
        self.assertEqual(set(example["task_specification"]["artifacts"]), {"counts.json"})
        self.assertIn("word list", env["smoke"])
        self.assertNotIn("counts.json", env["smoke"])

    def test_directory_child_listed_in_setup_is_resolved_under_the_deliverable(self):
        self.author.artifacts = {"report": "Report directory", "count": "Record count"}
        self.author.instruction = "Run setup.sh. In the report directory, read `data/colors`."
        base = self.author

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "planning":
                data["environment_plan"]["files"] = {"setup.sh": "mkdir -p report/data\necho red > report/data/colors\n"}
            return data

        self.author = answer
        self.assertEqual(self.generate(until="planning")["result"], "draft")

    def test_verification_paths_stay_scoped_to_one_declared_subtree(self):
        base = self.author
        base.artifacts = {"bundle": "Submitted directory", "second": "Second directory"}
        setup = {"setup.sh": "Create bundle/data/start and second/data/start"}

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "planning":
                data["environment_plan"]["files"] = setup
            return data

        self.author = answer
        base.rules["colors"] = "In the bundle inspect data/new.bin and data/alt/test.bin."
        base.rules["colors"] += " Also compare data/shared.bin and unknown/new.bin."
        base.rules["count"] = "Use data/shared.bin in the second directory."
        for i, (path, accepted) in enumerate((
            ("data/new.bin", True), ("data/alt/test.bin", True),
            ("/app/data/new.bin", False), ("data/missing.bin", False),
            ("unknown/new.bin", False), ("data/shared.bin", False),
        )):
            with self.subTest(path=path):
                self.out = self.base / str(i)
                base.instruction = f"Use `{path}` as a verification argument."
                result = self.generate(until="planning")
                self.assertEqual(result["result"], "draft" if accepted else "archived")
                if not accepted:
                    self.assertIn("Unprovided path", result["history"][0]["reason"])

    def test_malformed_plan_fields_return_to_planning(self):
        base = self.author

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "planning":
                spec = data["task_specification"]
                if field == "specification":
                    data["task_specification"] = []
                elif field == "rule":
                    spec["requirements"]["count"] = None
                elif field == "metadata":
                    spec["metadata"] = {"tags": "invalid"}
                else:
                    data["environment_plan"]["reproduction_steps"] = []
            return data

        self.author = answer
        for field in ("specification", "rule", "metadata", "reproduction_steps"):
            with self.subTest(field=field):
                self.out = self.base / field
                result = self.generate(until="planning")
                self.assertEqual(result["result"], "archived")
                self.assertEqual(result["history"][0]["target"], "planning")
                self.assertFalse(self.pipeline.ctx.plan)

    def test_rejected_plan_is_shown_to_review_and_retry_only(self):
        base = self.author

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "planning" and not inputs["feedback"]:
                data["task_specification"]["instruction"] += " Read /app/unprovided/file.txt."
            return data

        self.author = answer
        result = self.generate(retries=1, until="planning")
        rejected = json.loads((self.out / "attempt-00/plan.json").read_text())
        review = next(x for k, x in base.calls if k == "judge")
        retry = next(x for k, x in base.calls if k == "planning" and x["feedback"])
        self.assertEqual(review["plan"], rejected)
        self.assertEqual(review["instruction"], rejected["task_specification"]["instruction"])
        self.assertEqual(retry["previous"], rejected)
        self.assertEqual(result["result"], "draft")
        self.assertNotIn("unprovided", self.pipeline.ctx.instruction)

    def test_declared_directory_child_can_be_named_relative_to_its_container(self):
        self.author.artifacts = {"report": "Report directory", "count": "Total records"}
        base = self.author

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "planning":
                child = "data/colors" if inputs["feedback"] else "/app/data/colors"
                data["task_specification"]["instruction"] += (
                    f" Submit `report/data/colors`. Inside the report, read `{child}`."
                )
            return data

        self.author = answer
        result = self.generate(retries=1, until="planning")
        self.assertEqual(result["history"][0]["reason"], "Unprovided path /app/data/colors")
        self.assertEqual(result["result"], "draft")

    def test_absolute_paths_preserve_spaces_and_punctuation(self):
        self.author.files = {"data/report v2.bin": "data", "out/a+b": "value"}
        for i, (path, declared) in enumerate((
            ("data/report v2.bin", True), ("out/a+b", True),
            ("data/report v3.bin", False), ("out/a+b-extra", False),
        )):
            with self.subTest(path=path):
                self.out = self.base / str(i)
                self.author.instruction = f"Read /app/{path} and inspect `/app/{path}`."
                result = self.generate(until="planning")
                if declared:
                    self.assertEqual(result["result"], "draft", result)
                else:
                    self.assertEqual(result["history"][0]["target"], "planning")
                    self.assertIn("Unprovided path", result["history"][0]["reason"])

    def test_runtime_outputs_are_neither_implicit_inputs_nor_deliverables(self):
        from terminaltaskgenesis.agents.environment import unplanned

        base = self.author
        base.artifacts = {"process": "Submitted processor"}
        base.files = {"data/source.csv": "x\n1\n"}
        cases = [
            ["out/result.txt"],
            ["summary.csv", "out/summary 2.csv"],
            ["scratch/store.sqlite"],
            ["runs", "runs/current/item"],
            ["data/source.csv"],
        ]

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "planning":
                data["environment_plan"]["runtime_outputs"] = {p: "colors" for p in paths}
            return data

        self.author = answer
        for i, paths in enumerate(cases):
            with self.subTest(paths=paths):
                self.out = self.base / str(i)
                outputs = ", ".join(f"`/app/{path}`" for path in paths)
                clause = f"On invocation, /app/process reads /app/data/source.csv and produces {outputs}."
                if len(paths) > 1 and paths[0] == "runs":
                    clause += "Create one file per item at `/app/runs/<ITEM>`."
                base.instruction = clause
                base.rules = {"colors": clause}
                result = self.generate(until="planning")
                self.assertEqual(result["result"], "draft", result)
                ctx = self.pipeline.ctx
                self.assertEqual(ctx.artifacts, ["process"])
                self.assertEqual(set(ctx.plan["environment_plan"]["files"]), set(base.files))
                self.assertEqual(unplanned(ctx, paths[0]).target, "environment")

    def test_runtime_members_can_share_their_submitted_tree_requirement(self):
        base = self.author
        base.artifacts = {"bundle": "Executable and its generated files"}
        base.instruction = "Run /app/bundle/process to create /app/bundle/a and /app/bundle/b. Submit /app/bundle."
        base.rules = {"colors": "In /app/bundle run the processor to create both listed files."}

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "planning":
                data["environment_plan"]["runtime_outputs"] = {"bundle/a": "colors", "bundle/b": "colors"}
            return data

        self.author = answer
        self.assertEqual(self.generate(until="planning")["result"], "draft")
        self.assertEqual(self.pipeline.ctx.artifacts, ["bundle"])

    def test_direct_outputs_and_in_place_edits_keep_their_roles(self):
        for i, files in enumerate(({}, {"result": "Old result"})):
            with self.subTest(files=files):
                self.out = self.base / str(i)
                self.author.files = files
                self.author.artifacts = {"result": "Final result"}
                self.author.instruction = "Submit /app/result with the correct value."
                self.author.rules = {"colors": self.author.instruction}
                result = self.generate(until="planning")
                self.assertEqual(result["result"], "draft", result)
                self.assertEqual(self.pipeline.ctx.artifacts, ["result"])
                self.assertEqual(set(self.pipeline.ctx.plan["environment_plan"]["files"]), set(files))

    def test_runtime_output_does_not_exempt_missing_inputs_or_ambiguous_paths(self):
        base = self.author
        base.artifacts = {"program": "Processor"}
        base.rules = {"colors": "Run /app/program to create /app/cache/item."}

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "planning":
                data["environment_plan"]["runtime_outputs"] = declaration
            return data

        self.author = answer
        for i, (declaration, extra) in enumerate((
            ({"cache/item": "colors"}, "Read /app/cache/source first."),
            ({"cache/item": "colors"}, "Read /app/cache/item/missing."),
            ({"cache/item": "colors"}, "Read /app/cache/item.bak."),
            ({"cache/item": "unknown"}, ""),
            ({"cache/other": "colors"}, ""),
            ({"../cache/item": "colors"}, ""),
            ([], ""),
            ({}, ""),
        )):
            with self.subTest(declaration=declaration, extra=extra):
                self.out = self.base / str(i)
                base.instruction = base.rules["colors"] + " " + extra
                result = self.generate(until="planning")
                self.assertEqual(result["history"][0]["target"], "planning")
                self.assertFalse(self.pipeline.ctx.plan)

    def test_legacy_output_needs_a_bound_creation_rule_and_reproduction_order(self):
        base = self.author
        base.artifacts = {"render": "Processor"}

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "planning":
                data["environment_plan"]["reproduction_steps"] = steps
            return data

        self.author = answer
        generated = "The invocation must create the new file `/app/out/first`, create `/app/out/second`."
        run = "Run /app/render. Inspect /app/out/first and /app/out/second."
        for i, (clause, steps, accepted) in enumerate((
            (generated, run, True),
            (generated, "Check /app/out/first before invoking /app/render.", False),
            ("The invocation must read `/app/out/first`.", run, False),
            ("The invocation must create the report from `/app/out/first`.", run, False),
            ("The invocation must not create `/app/out/first`.", run, False),
        )):
            with self.subTest(clause=clause, steps=steps):
                self.out = self.base / str(i)
                base.instruction = "Submit /app/render. " + clause
                base.rules = {"colors": clause}
                result = self.generate(until="planning")
                self.assertEqual(result["result"], "draft" if accepted else "archived", result)

    def test_trajectory_can_retire_an_intentionally_missing_input_task(self):
        from terminaltaskgenesis.agents.prompts import REVIEW

        base = self.author
        base.instruction = "Demonstrate handling of a deliberately absent input at /app/not-supplied."

        def answer(role, prompt, inputs):
            if role == "judge":
                self.assertEqual(prompt, REVIEW)
                self.assertIn("deliberately absent input", prompt)
                failure = next(e for e in inputs["trajectory"] if e["action"] == "failure")
                return {"issues": [dict(
                    target="research", reason="Missing input is the task itself.", rules=[],
                    events=[failure["seq"]], counterevidence="No output is produced at this path.",
                    next_experiment="Select a different task."
                )]}
            return base(role, prompt, inputs)

        self.author = answer
        result = self.generate()
        self.assertEqual(result["result"], "archived")
        self.assertEqual(result["history"][0]["target"], "research")
        self.assertEqual(len(self.pipeline.ctx.archived), 1)

    def test_runtime_parameter_and_undeclared_fixed_path(self):
        base = self.author

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "planning":
                path = "<DIR>" if inputs["feedback"] else "FIXED"
                data["task_specification"]["instruction"] += f" Use `--log-dir <DIR>` to read `{path}/app.log`."
            return data

        self.author = answer
        result = self.generate(retries=1, until="planning")
        self.assertEqual(result["history"][0]["reason"], "Unprovided path /app/FIXED/app.log")
        self.assertEqual(result["result"], "draft")

    def test_numeric_limit_uses_units_only_in_the_description(self):
        from terminaltaskgenesis.agents.planning import public_condition, validate_measurement
        from terminaltaskgenesis.core import Problem

        rule = dict(text="Elapsed time in seconds", artifact="run.sh", operator="le", reference=5)
        validate_measurement("duration", rule, {"run.sh"})
        self.assertIn("value <= 5", public_condition(rule))
        with self.assertRaisesRegex(Problem, "invalid reference"):
            validate_measurement("duration", dict(rule, reference="5 seconds"), {"run.sh"})

    def test_directory_artifact_must_name_a_subdirectory(self):
        from terminaltaskgenesis.core import relative

        self.assertEqual(relative("submission"), "submission")
        with self.assertRaisesRegex(ValueError, "relative workspace path"):
            relative(".")

    def test_inline_code_quotes_preserve_exact_source(self):
        from terminaltaskgenesis.agents.research import literal_quote

        text = "Use `lookup()` with `null`. Match `ON CONFLICT` against `NULL`."
        self.assertEqual(literal_quote(text, "Use `lookup()`"), "Use `lookup()`")
        self.assertEqual(literal_quote(text, "lookup() with `null`."), "`lookup()` with `null`.")
        self.assertEqual(literal_quote(text, "Match ON CONFLICT against NULL."), text.split(". ")[1])
        self.assertFalse(literal_quote(text * 2, "Use lookup()"))
        self.assertFalse(literal_quote(text, "Use lookup with null."))
        self.assertFalse(literal_quote(text, "Use `lookup() with null."))
        self.assertFalse(literal_quote("Use ``a`b`` here", "Use ab here"))

    def test_quote_recovery_checks_source_and_length(self):
        base = self.author
        other = self.base / "other.txt"
        other.write_text("Read `missing` here.")
        self.doc.write_text("Read `data` " + "word " * 23)

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "research":
                quote = "Read data " + "word " * 23 if inputs["feedback"] else "Read missing here."
                data["materials"][0]["quote"] = quote
            return data

        pipeline = Pipeline(self.out, "Records", answer, sources=[self.doc, other], runtime=FixtureRuntime())
        result = pipeline.run(1, "research")
        self.assertEqual([item["target"] for item in result["history"]], ["research", "research"])
        self.assertEqual(result["result"], "archived")

    def test_provenance_and_public_contract(self):
        self.assertEqual(self.generate(until="verifier")["result"], "draft")
        folder = self.out / "attempt-00"
        proposal = json.loads((folder / "proposal.json").read_text())
        plan = json.loads((folder / "plan.json").read_text())
        self.assertEqual(next(i for k, i in self.author.calls if k == "planning")["research"], proposal)
        self.assertEqual(proposal["materials"]["S1"]["quote"], "daily queue")
        self.assertEqual(proposal["initial_rubric"]["R1"]["sources"], ["S1"])
        self.assertEqual(set(plan["environment_plan"]["files"]), set(self.author.files))
        self.assertEqual(plan["task_specification"]["artifacts"], self.author.artifacts)
        self.assertNotIn("audit", [k for k, _ in self.author.calls])
        verifier = next(i for k, i in self.author.calls if k == "verifier")
        self.assertEqual(verifier["refined_rubric"], plan["refined_rubric"])
        for entry in plan["refined_rubric"].values():
            self.assertEqual(entry["from"], ["R1"])
            self.assertIn(entry["criterion"], verifier["instruction"])
            self.assertNotIn(entry["check"], verifier["instruction"])
            self.assertNotIn(entry["violation"], verifier["instruction"])

    def test_missing_and_extra_draft_rules_do_not_define_solution_labels(self):
        base = self.author
        base.initial = {"colors": base.checks["colors"], "invented": "exit 0"}

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "planning":
                draft = data["refined_rubric"]
                draft["invented"] = dict(draft.pop("count"), criterion="Use the invented tool")
            if role == "refinement":
                data["reasons"]["invented"] = "Unpublished implementation restriction"
            return data

        self.author = answer
        result = self.generate()
        self.assertEqual(result["result"], "accepted", result)
        ctx = self.pipeline.ctx
        self.assertEqual(ctx.rules, ["colors", "count"])
        self.assertNotIn("invented", ctx.instruction)
        for c in ctx.candidates + ctx.holdout:
            self.assertEqual(set(c.expected), set(ctx.rules))
        before = json.loads((ctx.folder / "before.json").read_text())
        self.assertEqual(
            before["contract_gaps"],
            {
                "missing_rules": ["count"],
                "extra_rules": ["invented"],
                "missing_checks": ["count"],
                "extra_checks": ["invented"],
            },
        )
        change = json.loads((ctx.folder / "revision.json").read_text())
        self.assertIsNone(change["rubric_diff"]["invented"]["after"])
        self.assertIsNone(change["rubric_diff"]["count"]["before"])
        self.assertEqual(set(ctx.rubric), set(ctx.rules))
        self.assertEqual(set(ctx.grader.files["checks"]), set(ctx.rules))
        self.assertNotIn("invented", (self.out / "accepted/README.md").read_text())

    def test_untraceable_rubrics_go_back_to_their_authors(self):
        base = self.author

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "research" and not inputs["feedback"]:
                data["initial_rubric"]["R1"]["sources"] = ["S2"]
            if role == "planning":
                data["refined_rubric"]["count"]["from"] = ["R2"]
            return data

        self.author = answer
        result = self.generate(1)
        self.assertEqual([item["target"] for item in result["history"]], ["research", "planning"])
        self.assertEqual(result["result"], "archived")

    def test_mutations_and_judge_coverage(self):
        from terminaltaskgenesis.agents.trajectory_judge import decide

        self.assertEqual(self.generate()["result"], "accepted")
        ctx = self.pipeline.ctx
        for split, cases in [
            ("dev", [c for c in ctx.candidates if c.parent]),
            ("held", ctx.holdout),
        ]:
            self.assertEqual({c.parent for c in cases}, {s.name for s in ctx.valid_solutions})
            self.assertEqual(len(cases), len(ctx.rules))
            self.assertEqual({c.rule for c in cases}, set(ctx.rules))
            for case in cases:
                self.assertEqual(case.role, "mutation")
                parent = next(s for s in ctx.valid_solutions if s.name == case.parent)
                self.assertEqual(case.split, split)
                self.assertIn(parent.script, case.script)
                self.assertTrue(case.script.endswith(case.edit + "\n"))
                self.assertEqual(case.expected[case.rule], FAIL)
                self.assertEqual(case.exit_code, 0)
        requests = [i for k, i in self.author.calls if k == "cases"]
        self.assertEqual(len(requests), 4)
        for request in requests:
            self.assertNotIn("boundaries", request)
            self.assertNotIn("criteria", request)
            self.assertNotIn("feedback", request)
        report = json.loads((ctx.folder / "validation.json").read_text())
        report["cases"] = [r for r in report["cases"] if r["name"] != "held-0-mutation-colors"]
        self.assertEqual(decide(report, [], ctx.rules)["decision"], "retry")

    def test_mixed_batch_preserves_alternatives_and_hands_off_only_confirmed_labels(self):
        base = self.author
        base.initial = {**base.checks, "count": "exit 0"}

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "solution_judge" and inputs["script"] == "exit 1" and "rules" in data:
                for item in data["rules"].values():
                    item.update(status="UNKNOWN", reason="Inconclusive execution")
            if role == "cases" and inputs["round"] == 0 and "colors" in inputs["targets"]:
                data["cases"]["colors"]["edit"] = "echo >>out/colors"
            return data

        self.author = answer
        result = self.generate(1)
        self.assertEqual(result["result"], "accepted", result)
        requests = [i for role, i in base.calls if role == "cases" and i["split"] == "dev"]
        self.assertEqual(
            [(i["round"], i["targets"]) for i in requests], [(0, ["colors"]), (0, ["count"]), (1, ["colors"])]
        )
        self.assertNotEqual(requests[0]["parent"], requests[1]["parent"])
        self.assertNotEqual(requests[0]["parent"], requests[2]["parent"])
        self.assertFalse(any(e["attempt"] and e.get("role") == "solution" for e in self.events))

        ctx = self.pipeline.ctx
        groups = json.loads((ctx.folder / "labeled_submissions.json").read_text())
        ids = {key: {s["name"] for s in items} for key, items in groups.items()}
        self.assertEqual(ids["positive"], {"trial-0-1", "trial-0-2", "dev-0-mutation-colors"})
        self.assertEqual(ids["negative"], {"trial-0-3", "dev-0-mutation-count", "dev-1-mutation-colors"})
        self.assertEqual(ids["uncertain"], {"trial-0-4"})
        self.assertEqual(ids["controls"], {"nop"})
        for group in groups.values():
            for case in group:
                self.assertEqual(case["split"], "dev")
                self.assertEqual(case, json.loads((self.out / case["evidence_path"]).read_text()))
                self.assertEqual(case["script"], (self.out / case["script_path"]).read_text())
                self.assertEqual(digest(self.out / case["artifact_dir"]), case["outputs"])
                self.assertIn("output", case)
                self.assertEqual(len(case["vote"]["ballots"]), 3)

        repair = next(i for role, i in base.calls if role == "refinement")
        confirmed = groups["positive"] + groups["negative"]
        self.assertCountEqual(repair["submissions"], confirmed)
        self.assertEqual(repair["controls"], groups["controls"])
        self.assertNotIn("trial-0-4", json.dumps(repair))
        self.assertNotIn("held-", json.dumps(repair))
        for filename in ("before.json", "after.json", "validation.json"):
            report = json.loads((ctx.folder / filename).read_text())
            rows = {r["name"]: r["expected"] for r in report["cases"]}
            self.assertNotIn("trial-0-4", rows)
            for c in confirmed:
                self.assertEqual(rows[c["name"]], c["expected"])

    def test_uncertain_edit_does_not_skip_other_reviews_or_leak_into_refinement(self):
        base = self.author
        base.initial = {**base.checks, "count": "exit 0"}

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "solution_judge" and "echo noise1" in inputs["script"] and "rules" in data:
                data["rules"]["colors"]["status"] = "UNKNOWN"
            return data

        self.author = answer
        result = self.generate(1)
        self.assertEqual(result["result"], "accepted", result)
        ctx = self.pipeline.ctx
        groups = json.loads((ctx.folder / "labeled_submissions.json").read_text())
        self.assertEqual([c["name"] for c in groups["uncertain"]], ["dev-0-mutation-colors"])
        self.assertIn("dev-0-mutation-count", {c["name"] for c in groups["negative"]})
        repair = next(i for role, i in base.calls if role == "refinement")
        self.assertNotIn("dev-0-mutation-colors", json.dumps(repair))
        self.assertNotIn("echo noise1", json.dumps(repair))
        self.assertNotIn("dev-1-mutation-count", json.dumps(repair))
        self.assertIn("dev-1-mutation-colors", repair["incorrect"])

    def test_partial_holdout_retries_only_missing_target_without_reopening_development(self):
        base = self.author

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "cases" and inputs["split"] == "held" and inputs["round"] == 0:
                if "colors" in inputs["targets"]:
                    data["cases"]["colors"]["edit"] = "echo >>out/colors"
            return data

        self.author = answer
        result = self.generate(1)
        self.assertEqual(result["result"], "accepted", result)
        self.assertEqual(result["history"][0]["target"], "validation")
        requests = [i["targets"] for k, i in base.calls if k == "cases" and i["split"] == "held"]
        self.assertEqual(requests, [["colors"], ["count"], ["colors"]])
        self.assertEqual(sum(e["action"] == "labeled_submissions" for e in self.events), 1)
        ctx = self.pipeline.ctx
        self.assertEqual(
            {c.name for c in ctx.holdout},
            {"held-0-mutation-colors", "held-0-mutation-count", "held-1-mutation-colors"},
        )
        self.assertNotIn("held-", (self.out / "attempt-00/labeled_submissions.json").read_text())
        self.assertFalse(any(c.split == "held" for c in ctx.development))

    def test_unconfirmed_and_mistargeted_mutations_stop_refinement(self):
        base = self.author

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "cases" and "colors" in inputs["targets"]:
                if inputs["round"] == 0:
                    data["cases"]["colors"]["edit"] = ":"
                else:
                    data["cases"]["colors"]["edit"] = "echo 99 >out/count"
            return data

        self.author = answer
        result = self.generate(1)
        self.assertEqual([item["target"] for item in result["history"]], ["solutions", "solutions"])
        self.assertFalse(any(e["stage"] == "refinement" for e in self.events))
        self.assertFalse((self.out / "accepted").exists())

    def test_non_python_edited_artifact(self):
        self.author = ShellFix()
        result = self.generate()
        self.assertEqual(result["result"], "accepted", result)
        task = self.out / "accepted"
        self.assertIn("/app/scripts/title.sh", (task / "task.toml").read_text())
        self.assertIn("tr a-z", (task / "solution/solve.sh").read_text())

    def test_refinement_sees_failed_trials_without_held_out_cases(self):
        # Keep the valid blank line on the colors parent so the count mutant isolates the false accept.
        self.author.solve += "\necho >>out/colors"
        self.author.initial = {
            "colors": 'test -f out/colors && cmp -s out/colors "$TESTS_DIR/fixtures/colors"',
            "count": "exit 0",
        }
        result = self.generate()
        self.assertEqual(result["result"], "accepted", result)
        self.assertEqual(self.author.revisions, 1)
        request = next(x for k, x in self.author.calls if k == "refinement")
        self.assertTrue(any(c["exit_code"] == 1 for c in request["submissions"]))
        self.assertTrue(any(not row["match"] for row in request["grades"]))
        self.assertFalse(any(c["split"] == "held" for c in request["submissions"]))

        diagnosis = request["diagnosis"]
        self.assertIn("dev-0-mutation-count", diagnosis["false_positives"])
        self.assertIn("trial-0-1", diagnosis["false_negatives"])
        self.assertNotIn("nop", diagnosis["false_positives"])
        self.assertIn("nop", diagnosis["rule_errors"]["count"]["false_positives"])
        after = json.loads((self.out / "attempt-00/after.json").read_text())
        self.assertEqual(after["rule_errors"], {})
        self.assertEqual(after["discrepancies"], [])

    def test_checks_restore_inputs_and_original_outputs_in_either_order(self):
        from terminaltaskgenesis.agents.initial_verifier import compile_suite, grade
        from terminaltaskgenesis.core import write_files

        self.author.files["out/count"] = "starter"
        self.author.smoke = "test -s in/queue"
        self.assertEqual(self.generate(until="environment")["result"], "draft")
        ctx = self.pipeline.ctx
        artifacts = ctx.folder / "submitted"
        write_files(artifacts, {"out/colors": "wrong\n"})
        checks = {
            "count": """set -e
test ! -e out/count
test ! -e private
sort -u in/queue > out/colors
cmp out/colors "$TESTS_DIR/fixtures/private"
rm in/queue "$TESTS_DIR/fixtures/private"
touch .leftover""",
            "colors": """test -s in/queue && test ! -e .leftover && test -s "$TESTS_DIR/fixtures/private" || exit 2
cmp -s out/colors "$TESTS_DIR/fixtures/private" """,
        }
        for label, order in (("forward", checks), ("reverse", dict(reversed(list(checks.items()))))):
            suite = compile_suite(ctx, dict(checks=order, fixtures={"private": "blue\nred\n"}), label)
            self.assertEqual(grade(ctx, suite, artifacts, label), {"count": True, "colors": False})
        self.assertEqual((artifacts / "out/colors").read_text(), "wrong\n")

    def test_crashed_checker_is_not_supplied_as_a_template_for_its_retry(self):
        from terminaltaskgenesis.agents.initial_verifier import InitialVerifier

        self.assertEqual(self.generate(until="verifier")["result"], "draft")
        ctx = self.pipeline.ctx
        previous = ctx.initial
        ctx.event("checker_error", rule="count", exit_code=2, output="TTG_ERROR count 2\nprivate-note")
        ctx.feedback = dict(target="verifier", reason="private-note", rules=["count"])
        ctx.attempt += 1
        ctx.folder.mkdir()
        InitialVerifier().run(ctx)
        request = self.author.calls[-1][1]
        self.assertIsNone(request["previous"])
        self.assertIn("count", request["feedback"])
        self.assertNotIn("private-note", json.dumps(request))
        self.assertTrue(previous.folder.is_dir())

    def test_initial_verifier_only_receives_public_regression_hints(self):
        from terminaltaskgenesis.agents.initial_verifier import InitialVerifier
        from terminaltaskgenesis.core import Submission

        self.assertEqual(self.generate(until="verifier")["result"], "draft")
        ctx = self.pipeline.ctx
        private = Submission("private-name", "private-solution", ctx.folder, {"count": FAIL}, {}, 0,
                             "mutation", split="regression", rule="count", artifact_dir="private-path/artifacts",
                             vote={"status": FAIL, "experiments": [{"script": "private-probe"}]})
        ctx.regressions.append(private)
        ctx.feedback = dict(target="verifier", reason=json.dumps(private.evidence()), rules=["count", "secret"])
        ctx.attempt += 1
        ctx.folder.mkdir()
        InitialVerifier().run(ctx)
        request = self.author.calls[-1][1]
        self.assertEqual(request["regressions"], ["count"])
        self.assertIn("count", request["feedback"])
        for token in ("private-", "secret", "vote", "FAIL", "experiments", "submission.json"):
            self.assertNotIn(token, json.dumps(request))
        self.assertEqual(ctx.regressions[0].evidence()["vote"]["experiments"][0]["script"], "private-probe")

    def test_disputed_submission_is_reviewed_again_without_generating_an_unrelated_edit(self):
        base = self.author
        base.initial = {**base.checks, "count": "exit 0"}
        requests = []

        def answer(role, prompt, inputs):
            if role == "refinement" and not requests:
                requests.append(inputs)
                return {"need_evidence": "count", "submission": "dev-0-mutation-count"}
            return base(role, prompt, inputs)

        self.author = answer
        result = self.generate(1)
        self.assertEqual(result["result"], "accepted", result)
        votes = [e for e in self.events if e["action"] == "vote" and e["name"] == "dev-0-mutation-count"]
        self.assertEqual([e["attempt"] for e in votes], [0, 1])
        self.assertEqual(votes[0]["ballots"][0]["replay"]["outputs"], votes[1]["ballots"][0]["replay"]["outputs"])
        self.assertFalse(any(e.get("name") == "dev-1-mutation-count" for e in self.events))

    def test_saved_source_retains_https_provenance(self):
        url = "https://example.org/issues/17"
        self.doc.write_text(url + "\nReview the daily queue")
        self.generate(until="research")
        self.assertEqual(self.pipeline.ctx.idea["materials"]["S1"]["url"], url)

    def test_solution_retry_still_requests_all_missing_trials(self):
        base = self.author

        def answer(role, prompt, inputs):
            if role == "solution" and not self.pipeline.ctx.attempt:
                return dict(script=base.wrong, done=True)
            if role == "judge" and not self.pipeline.ctx.attempt:
                return {"issues": [dict(target="solutions", reason="duplicate trials", rules=[],
                                       events=[1], counterevidence="no correct solution",
                                       next_experiment="Generate distinct methods")]}
            return base(role, prompt, inputs)

        self.author = answer
        result = self.generate(1, until="solutions")
        trials = [e for e in self.events if e["attempt"] == 1 and e["action"] == "trial"]
        self.assertGreaterEqual(len(trials), 3, result)

    def test_retry_for_diversity_requires_a_new_solution(self):
        base = self.author

        def answer(role, prompt, inputs):
            if role == "judge" and self.pipeline.ctx.attempt == 0:
                return {"issues": [dict(target="solutions", reason="same algorithm", rules=[],
                                       events=[1], counterevidence="different scripts",
                                       next_experiment="Use a different method")]}
            if role == "solution" and self.pipeline.ctx.attempt:
                return dict(script="mkdir out\nawk '!seen[$0]++' in/queue | sort >out/colors\n"
                                   "sed -n '$=' in/queue >out/count", done=True)
            return base(role, prompt, inputs)

        self.author = answer
        result = self.generate(1)
        self.assertEqual(result["result"], "accepted", result)
        self.assertTrue(any(e["attempt"] == 1 and e["action"] == "trial" for e in self.events))
        self.assertTrue(any(c.name.startswith("trial-1-") for c in self.pipeline.ctx.valid_solutions))

    def test_judge_feedback_cannot_export_live_holdout_details(self):
        base = self.author
        secret = "private-holdout-command"

        def answer(role, prompt, inputs):
            if role == "judge" and self.pipeline.ctx.attempt == 0:
                held = self.pipeline.ctx.holdout[0]
                return {"issues": [dict(target="refinement", reason=held.name, rules=["colors"],
                                       events=[1], counterevidence="earlier pass", next_experiment=secret)]}
            return base(role, prompt, inputs)

        self.author = answer
        result = self.generate(1)
        self.assertEqual(result["result"], "accepted", result)
        request = next(x for k, x in base.calls if k == "refinement")
        self.assertIn("colors", request["feedback"])
        self.assertNotIn("held-0-", json.dumps(request))
        self.assertNotIn(secret, json.dumps(request))
        self.assertIn(secret, json.dumps(self.events))

    def test_grader_retry_reuses_artifacts(self):
        self.author.initial = {**self.author.checks, "count": "exit 2"}
        base = self.author

        def answer(role, prompt, inputs):
            if role == "verifier" and inputs["feedback"]:
                base.initial = base.checks
            return base(role, prompt, inputs)

        self.author = answer
        result = self.generate(1)
        self.assertEqual(result["result"], "accepted", result)
        self.assertEqual(result["history"][0]["target"], "verifier")
        self.assertTrue(any(e["action"] == "reuse" for e in self.events))
        self.assertFalse(any(e["attempt"] and e.get("role") == "solution" for e in self.events))

    def test_judge_can_inspect_a_revision_that_failed_rescoring(self):
        base = self.author
        base.initial = {**base.checks, "count": "exit 0"}

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "refinement":
                data["checks"] = {**base.checks, "count": "exit 1"}
            return data

        self.author = answer
        result = self.generate()
        self.assertEqual(result["history"][0]["target"], "refinement")
        judge = next(i for k, i in base.calls if k == "judge")
        self.assertEqual(judge["verifier"]["checks"]["count"], "exit 1")
        self.assertIs(self.pipeline.ctx.grader, self.pipeline.ctx.initial)
        self.assertEqual(self.pipeline.ctx.rubric, self.pipeline.ctx.draft)
        self.assertNotEqual(judge["rubric"], self.pipeline.ctx.draft)
        self.assertTrue(any(e["action"] == "rollback" for e in self.events))
        self.assertFalse((self.out / "accepted").exists())

    def test_rollback_regression_and_new_holdout(self):
        self.author.initial = {**self.author.checks, "count": "exit 0"}
        base = self.author

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "refinement" and base.revisions == 1:
                data["checks"] = {
                    **base.checks,
                    "count": 'if grep -q "^7" out/count; then exit 0; fi\n' + base.checks["count"],
                }
            return data

        self.author = answer
        result = self.generate(1)
        self.assertEqual(result["result"], "accepted", result)
        self.assertEqual(result["history"][0]["target"], "refinement")
        self.assertTrue(any(e["action"] == "rollback" for e in self.events))
        ctx = self.pipeline.ctx
        self.assertEqual([c.name for c in ctx.regressions], ["held-0-mutation-count"])
        followup = [i for k, i in base.calls if k == "refinement"][-1]
        self.assertEqual(
            [c["name"] for c in followup["submissions"] if c["split"] == "regression"],
            ["held-0-mutation-count"],
        )
        self.assertNotIn("held-0-mutation-colors", json.dumps(followup))
        self.assertTrue(any(e["action"] == "revision" for e in followup["previous_refinements"]))
        self.assertEqual({c.split for c in ctx.regressions}, {"regression"})
        self.assertTrue({c.name for c in ctx.holdout}.isdisjoint(c.name for c in ctx.regressions))

    def test_held_out_v0_disagreement_is_repaired_without_replacing_v0(self):
        self.author.initial = {
            **self.author.checks,
            "count": 'if grep -q "^7" out/count; then exit 0; fi\n' + self.author.checks["count"],
        }
        result = self.generate(1)
        self.assertEqual(result["result"], "accepted", result)
        self.assertEqual(result["history"][0]["target"], "refinement")
        self.assertEqual(result["history"][0]["rules"], ["count"])
        self.assertEqual(sum(k == "verifier" for k, _ in self.author.calls), 1)
        self.assertEqual([c.name for c in self.pipeline.ctx.regressions], ["held-0-mutation-count"])

    def test_stage_retries_and_archive(self):
        self.author.failures = {"research": 1, "planning": 1, "environment": 1, "solution": 4}
        result = self.generate(3)
        self.assertEqual(
            [x["target"] for x in result["history"]], ["research", "planning", "environment", "solutions"]
        )
        self.assertEqual(result["result"], "archived")
        self.assertFalse((self.out / "accepted").exists())
        self.assertTrue((self.out / "archive.json").exists())
        self.assertEqual({e["attempt"] for e in self.author.calls[-1][1]["trajectory"]}, {0, 1, 2, 3})

    def test_draft_never_accepted(self):
        self.assertEqual(self.generate(until="planning")["result"], "draft")
        self.assertTrue((self.out / "attempt-00/plan.json").exists())
        self.assertFalse((self.out / "accepted").exists())

    def test_frozen_replay_on_inconsistent_grades(self):
        from unittest.mock import patch

        from terminaltaskgenesis.agents import validation

        compare = validation.compare
        once = True

        def flaky(ctx, suite, cases, target):
            nonlocal once
            rows = compare(ctx, suite, cases, target)
            if once:
                rows[0]["match"] = False
                once = False
            return rows

        with patch.object(validation, "compare", flaky):
            result = self.generate(1)
        self.assertEqual(result["history"][0]["target"], "validation")
        self.assertEqual(result["result"], "accepted", result)
        self.assertEqual(
            (self.out / "attempt-00/held-out.json").read_bytes(),
            (self.out / "attempt-01/held-out.json").read_bytes(),
        )
        self.assertEqual(digest(self.out / "attempt-00/frozen"), digest(self.out / "accepted"))
        self.assertFalse(any(e["attempt"] and e.get("role") == "cases" for e in self.events))

    def test_environment_prompt_example_builds_the_described_files(self):
        from terminaltaskgenesis.agents.prompts import CREATE

        request, work = [json.loads(line) for line in CREATE.splitlines() if line.startswith("{")]
        base = self.author

        def answer(role, prompt, inputs):
            if role == "environment":
                return work
            result = base(role, prompt, inputs)
            if role == "planning":
                result["environment_plan"] = request["environment_plan"]
            return result

        self.author = answer
        self.assertEqual(self.generate(until="environment")["result"], "draft")
        self.assertEqual((self.pipeline.ctx.environment / "workspace/parts.txt").read_text(), "washer\nbolt\n")

    def test_environment_gap_routing(self):
        from terminaltaskgenesis.agents.environment import EnvAgent
        from terminaltaskgenesis.core import Problem

        self.author.files["config.ini"] = "mode=slow"
        self.author.instruction += " Use the additional in/queue.backup file and jq."
        self.generate(until="planning")
        ctx = self.pipeline.ctx
        ctx.stage = "environment"
        for report, target, clue in [
            ("in/queue", "environment", "already planned"),
            ("POSIX sh and core utilities", "environment", "install"),
            ("in/queue and config.ini contents", "environment", "every listed file"),
            ("pinned public Linux image with /bin/sh", "environment", "base image"),
            ("missing dependency", "environment", "one exact name"),
            ("out/count", "environment", "deliverable"),
            ("in/queue.backup", "planning", "in/queue.backup"),
            ("jq", "planning", "jq"),
        ]:
            with self.subTest(report=report):
                ctx.model = lambda role, prompt, inputs: {"unplanned": report}
                with self.assertRaises(Problem) as caught:
                    EnvAgent().run(ctx)
                self.assertEqual(caught.exception.target, target)
                self.assertIn(clue, str(caught.exception))

    def test_environment_retry_keeps_failure_and_one_consistent_judge_hint(self):
        base = self.author
        hint = "Create in/queue and check the initial rows."
        received = []

        def answer(role, prompt, inputs):
            if role == "environment":
                received.append(inputs["feedback"])
                if len(received) == 1:
                    return {"unplanned": "in/queue"}
            if role == "judge":
                event = next(e for e in inputs["trajectory"] if e["action"] == "failure")
                issue = dict(
                    target="environment", reason="Incomplete setup", rules=[],
                    events=[event["seq"]], counterevidence="Input described",
                )
                hints = ["Add extra.ini and rerun smoke.", "Skip in/queue.", hint, hint]
                return {"issues": [dict(issue, next_experiment=advice) for advice in hints]}
            return base(role, prompt, inputs)

        self.author = answer
        result = self.generate(retries=1, until="environment")
        self.assertEqual(result["result"], "draft")
        (decision,) = result["history"]
        self.assertEqual((decision["decision"], decision["target"]), ("retry", "environment"))
        failure = next(e for e in self.events if e["action"] == "failure")
        self.assertIn(failure["seq"], decision["evidence_seq"])
        self.assertEqual(received, [None, decision["reason"]])
        self.assertIn(failure["reason"], received[1])
        self.assertEqual(received[1].count(hint), 1)
        self.assertNotIn("extra.ini", received[1])

    def test_missing_material_detected_at_earliest_stage(self):
        base = self.author

        def answer(role, prompt, inputs):
            result = base(role, prompt, inputs)
            if role == "planning" and not inputs["feedback"]:
                result["task_specification"]["instruction"] = "Reconcile /app/undelivered/events.dat"
            if role == "environment" and not inputs["feedback"]:
                result["files"] = {}
            return result

        self.author = answer
        result = self.generate(2)
        self.assertEqual(result["result"], "accepted", result)
        self.assertEqual([x.get("target") for x in result["history"]], ["planning", "environment", None])

    def test_invalid_review_discards_all_issues_and_preserves_failure(self):
        base = self.author
        base.failures["planning"] = 1

        def answer(role, prompt, inputs):
            if role == "judge":
                issue = dict(
                    target="research", reason="Missing premise", rules=[], events=[1],
                    counterevidence="Source present", next_experiment="Recheck source",
                )
                return {"issues": [issue, dict(issue, events=[])]}
            return base(role, prompt, inputs)

        self.author = answer
        result = self.generate()
        self.assertTrue(any(e["action"] == "review_error" for e in self.events))
        self.assertEqual(result["history"][0]["target"], "planning")
        self.assertEqual(result["history"][0]["reason"], "injected failure")

    def test_judge_can_veto_and_route_to_earlier_stage(self):
        base = self.author

        def answer(role, prompt, inputs):
            if role == "judge":
                return {
                    "issues": [
                        dict(
                            target="solutions",
                            reason="same approach",
                            rules=[],
                            events=[1],
                            counterevidence="different commands",
                            next_experiment="try a third approach",
                        ),
                        dict(
                            target="planning",
                            reason="ambiguous ordering",
                            rules=["colors"],
                            events=[
                                next(e["seq"] for e in inputs["trajectory"] if e["action"] == "contract")
                            ],
                            counterevidence="both use sort",
                            next_experiment="specify ordering",
                        ),
                    ]
                }
            return base(role, prompt, inputs)

        self.author = answer
        result = self.generate()
        self.assertEqual(result["history"][0]["target"], "planning")
        self.assertEqual(result["history"][0]["rules"], ["colors"])
        self.assertIn(
            next(e["seq"] for e in self.events if e["action"] == "contract"),
            result["history"][0]["evidence_seq"],
        )
        self.assertFalse((self.out / "accepted").exists())

    def test_web_to_plan_uses_real_model_envelope(self):
        import io
        from unittest.mock import patch

        from terminaltaskgenesis import web
        from terminaltaskgenesis.model import Model

        def fetch(url):
            if "api.stackexchange.com" in url:
                return json.dumps(
                    {"items": [{"question_id": 1, "title": "Queue work", "body": "daily queue"}]}
                )
            if "api.github.com" in url:
                return json.dumps(
                    {
                        "items": [
                            {
                                "html_url": "https://github.com/example/project/issues/2",
                                "title": "Queue logs",
                                "body": "missing queue counts",
                            }
                        ]
                    }
                )
            self.fail(url)

        replies = [
            {"query": "queue logs"},
            {
                "task_idea": "Queue report",
                "initial_rubric": {"R1": {"criterion": "Report the queue accurately", "sources": ["S1"]}},
                "materials": [
                    {"id": "S1", "quote": "daily queue", "fact": "daily summary"},
                    {"id": "S2", "quote": "missing queue counts", "fact": "need counts"},
                ],
            },
            self.author("planning", "", {}),
        ]

        def respond(req, timeout):
            self.assertNotIn("Authorization", req.headers)
            body = json.loads(req.data)
            self.assertEqual(body["model"], "writer")
            self.assertEqual(len(body["messages"]), 2)
            self.assertIn("# Role", body["messages"][0]["content"])
            self.assertNotIn("missing queue counts", body["messages"][0]["content"])
            self.assertIsInstance(json.loads(body["messages"][1]["content"]), dict)
            msg = {"content": json.dumps(replies.pop(0))}
            return io.BytesIO(json.dumps({"choices": [{"message": msg}]}).encode())

        with (
            patch.object(web, "fetch", fetch),
            patch("terminaltaskgenesis.model.request.urlopen", respond),
            patch.dict(os.environ, {"OPENAI_API_KEY": "unused"}, clear=True),
        ):
            client = Model("writer", base_url="http://localhost:4040/v1")
            task = Pipeline(self.out, "Queues", client)
            self.assertEqual(task.run(0, "planning")["result"], "draft")
            self.assertEqual(len(task.ctx.idea["materials"]), 2)
            self.assertFalse(replies)
            self.assertNotIn("unused", (self.out / "trajectory.jsonl").read_text())
