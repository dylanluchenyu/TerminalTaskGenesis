"""Exercise the complete pipeline with literal, trusted shell fixtures. No production fallback."""

import json
import os
import shutil
import subprocess
import unittest
from decimal import Decimal, InvalidOperation
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory

from terminaltaskgenesis.agents.env_agent import dockerfile, generation_scope
from terminaltaskgenesis.harness.core import FAIL, PASS, STAGES, UNKNOWN, digest
from terminaltaskgenesis.pipeline import Pipeline
from terminaltaskgenesis.protocols.return_format import examples, return_format
from terminaltaskgenesis.harness.runtime import Result, stage_submission
from terminaltaskgenesis.protocols.schemas import response_schema
from terminaltaskgenesis.protocols.wire import encode


def expected_prompt(role, base, inputs):
    return base + "\n\n" + return_format(response_schema(role, inputs))


def offline_requests(test):
    """Run local fixtures without provider delays or a semantic model."""
    from unittest.mock import patch
    from terminaltaskgenesis.llm.model import MODEL_REQUESTS

    interval = patch.object(MODEL_REQUESTS, "min_launch_interval_s", 0)
    interval.start()
    test.addCleanup(interval.stop)
    test.enterContext(patch("terminaltaskgenesis.agents.res_agent.web.communities", return_value={
        "stackoverflow": dict(name="Stack Overflow", site_url="https://stackoverflow.com"),
        "unix": dict(name="Unix & Linux", site_url="https://unix.stackexchange.com"),
    }))
    test.enterContext(patch("terminaltaskgenesis.agents.res_agent.web.fetch", side_effect=AssertionError))
    cosine = patch(
        "terminaltaskgenesis.agents.res_agent.dedup_ideas.cosine_similarity",
        side_effect=lambda directory, texts: [[0.] * len(texts) for _ in texts],
    )
    test.addCleanup(cosine.stop)
    return cosine.start()


def fixture_suite(checks, fixtures, numeric=()):
    """Feed only these trusted, fixed cases to the offline test runtime."""
    typed = {}
    for key, script in checks.items():
        files = dict(fixtures.get(key, {}))
        sample = dict(shell=script, implicit_files=[dict(fixture=p) for p in files])
        source = "return results['sample'].returncode == 0"
        if key in numeric:
            source = "return Decimal(results['sample'].stdout.decode().strip()) if results['sample'].returncode == 0 else None"
        typed[key] = dict(cases=dict(sample=sample), fixtures=files, check=dict(type="custom", source=source))
    return dict(checks=typed)


def disputes(keys):
    """One public observation per criterion, for response-schema round trips."""
    return [dict(solution_id="solution-001", criterion_id=key, expected=FAIL, actual=PASS,
                 error_type="false_positive", fail_source="judge", claim=["Expected result absent"],
                 observations=[], evidence_ids=[f"solution-001/{key}/probe-1"])
            for key in keys]


def review_decisions(errors):
    return dict(decisions=[
        dict(solution_id=e["solution_id"], criterion_id=e["criterion_id"],
             outcome="reproduced" if e["expected"] == FAIL else "not_reproduced",
             reason=f"Compare the observed {e['criterion_id']} with the public requirement",
             diagnosis=dict(issue=f"Check misclassified {e['criterion_id']}",
                            correction="Compute the public condition from the actual input."),
             evidence_ids=[e["evidence_ids"][0]])
        for e in errors
    ])


def retry_review(target, evidence_ids, *, category="task_contradiction", cause="Conflicting requirements"):
    return dict(decision="RETRY", finding=dict(
        target=target, category=category, root_cause=cause, evidence_ids=evidence_ids,
        feedback=dict(issue=cause, correction="Resolve the conflict in the affected task definition."),
    ))


class FixtureRuntime:
    """Only for the fixed commands below. Model code always goes through Docker in production."""

    def build(self, folder, log, fresh=False):
        log.write_text("fixture build")
        return str(folder)

    def compare_value(self, value, bounds):
        low, high = bounds
        try:
            number = Decimal(value)
        except InvalidOperation:
            return 2
        if not number.is_finite():
            return 2
        return int((low is not None and number < Decimal(low)) or (high is not None and number > Decimal(high)))

    def grade_fixture(self, image, script, submission):
        limits = json.loads((image / "limits.json").read_text())
        if script.startswith("sh /tests/test.sh --boundary "):
            _, _, _, key, value = script.split()
            return Result(self.compare_value(value, limits[key]), "")
        assert script == "sh /tests/test.sh"
        cases = json.loads((image / "cases.json").read_text())
        deliverables = json.loads((image / "outputs.json").read_text())["deliverables"]
        stage = stage_submission(deliverables)
        results = []
        for key, tests in cases.items():
            with TemporaryDirectory() as tmp:
                app = shutil.copytree(image / "inputs", Path(tmp) / "app")
                sample = tests["sample"]
                for ref in sample["implicit_files"]:
                    name = ref["fixture"]
                    shutil.copyfile(image / "fixtures" / key / name, app / name)
                proc = subprocess.run(
                    ["/bin/sh", "-ec", stage + 'unset SUBMISSION; exec /bin/sh -c "$1"', "check", sample["shell"]],
                    cwd=app, env=dict(APP_DIR=str(app), SUBMISSION=str(submission), PATH=os.defpath),
                    text=True, capture_output=True, timeout=3,
                )
            rc = proc.returncode
            if rc == 0 and key in limits:
                rc = self.compare_value(proc.stdout.strip(), limits[key])
            if rc not in (0, 1):
                return Result(2, proc.stderr, report={"failed_rule": key})
            results.append(dict(name=key, raw=rc == 0, value=float(rc == 0)))
        score = float(all(row["raw"] for row in results))
        return Result(0, "", report={"reward": {"score": score, "criteria": results}})

    def execute(self, image, script, *, capture=None, outputs=(), submission=None, experiment=None, grading=False,
                capture_on_success=False, capture_outputs=None):
        image = Path(image)
        if submission is not None:
            return self.grade_fixture(image, script, submission)
        with TemporaryDirectory() as tmp:
            app = Path(tmp) / "app"
            logs = Path(tmp) / "logs"
            shutil.copytree(image / "workspace", app)
            assert not (app / "tests").exists()
            assert not (app / "solution").exists()
            env = {
                "APP_DIR": str(app),
                "VERIFIER_LOG_DIR": str(logs),
                "PATH": os.defpath,
            }
            if experiment is not None:
                env["SUBMISSION"] = str(shutil.copytree(experiment, Path(tmp) / "submission"))
                if outputs:
                    script = stage_submission(outputs) + script
            proc = subprocess.run(
                ["/bin/sh", "-ec", script], cwd=app, env=env, timeout=3, text=True, capture_output=True
            )
            if capture and (proc.returncode == 0 or not capture_on_success):
                capture.mkdir(parents=True)
                for name in (outputs if capture_outputs is None else capture_outputs):
                    source = app / name
                    if not source.exists():
                        continue
                    dest = capture / name
                    dest.parent.mkdir(exist_ok=True, parents=True)
                    if source.is_dir():
                        shutil.copytree(source, dest)
                    else:
                        shutil.copyfile(source, dest)
            if capture_outputs is not None:
                return Result(proc.returncode, proc.stdout, stderr=proc.stderr)
            return Result(proc.returncode, proc.stdout + proc.stderr)


def file_spec(description):
    return {"type": "file", "description": description}


def directory_spec(description):
    return {"type": "directory", "description": description}


class Author:
    def __init__(self):
        self.calls = []
        self.prompts = []
        self.instruction = "Read in/queue and write a daily queue report. Each input line is a record."
        self.initial_state = {"in/queue": file_spec("The daily queue.")}
        self.runtime_outputs = {}
        self.files = {"in/queue": "red\nblue\nred\n"}
        self.artifacts = {
            "out/colors": file_spec("Sorted unique colors"), "out/count": file_spec("Total records")
        }
        self.rules = {
            "colors": "Sorted unique colors, ignoring empty lines",
            "count": "Decimal line count with optional surrounding whitespace",
        }
        self.solve = "mkdir out\nsort -u in/queue > out/colors\nwc -l < in/queue > out/count"
        self.other = "mkdir out\nsort in/queue | uniq > out/colors\nawk 'END{print NR}' in/queue > out/count"
        self.wrong = "mkdir out\ncp in/queue out/colors\necho 3 > out/count"
        self.smoke = "test -s in/queue && test ! -e out"
        self.checks = {
            "colors": """test -f out/colors && sed '/^$/d' out/colors | cmp -s - colors""",
            "count": """test -f out/count && awk 'NF != 1 || $1 !~ /^0*3$/ {bad=1} END {exit (bad || NR != 1)}' out/count""",
        }
        self.probes = {
            "colors": """test -f "$SUBMISSION/out/colors" || exit 4
sed '/^$/d' "$SUBMISSION/out/colors" """,
            "count": """test -f "$SUBMISSION/out/count" || exit 4
awk 'NF==1 && NR==1 && $1 ~ /^[0-9]+$/ {value=$1+0} END{print value}' "$SUBMISSION/out/count" """,
        }
        self.references = {
            "colors": 'sort -u "in/queue"',
            "count": """awk 'END{print NR}' "in/queue" """,
        }
        self.fixture = {"colors": {"colors": "blue\nred\n"}}
        self.initial = self.checks
        self.failures = {}
        self.revisions = 0
        self.trials = count()
        self.edits = {}

    def __call__(self, role, prompt, inputs):
        self.calls.append((role, inputs))
        self.prompts.append((role, prompt))
        if self.failures.get(role):
            self.failures[role] -= 1
            raise ValueError("injected failure")
        if role == "material_score":
            return {"scores": {source["id"]: 9 for source in inputs["sources"]}}
        if role == "search":
            if inputs["past_queries"]:
                return {"stop": "sufficient"}
            return {"searches": [
                dict(channel="github", query="queue counters"),
                dict(channel="stackexchange", site="stackoverflow", query="daily queue"),
            ]}
        if role == "research":
            facts = {
                "daily queue": "An operator needs a daily queue review.",
                "missing queue counts": "Queue counts are missing.",
            }
            scenarios = [
                ("The daily report is incomplete.", "Summarize queue records.", "Sorted colors and a total count."),
                ("A queue contains repeats.", "Remove duplicate rows.", "A queue in first-seen order."),
                ("Some records are malformed.", "Quarantine invalid rows.", "A log of rejected records."),
            ]
            return {"ideas": [
                dict(
                    task_idea=dict(
                        problem=problem,
                        initial_state="A text file holds one queue record per line.",
                        operation=operation,
                        outcome=outcome,
                    ),
                    materials=[
                        dict(id=source["id"], quote=quote, fact=fact)
                        for source in inputs["sources"]
                        for quote, fact in facts.items() if quote in source["text"]
                    ],
                )
                for problem, operation, outcome in scenarios[:inputs["ideas_n"]]
            ]}
        if role == "planning":
            return dict(
                task_instruction=dict(
                    objective=self.instruction,
                    initial_state=self.initial_state,
                    deliverables=self.artifacts,
                    runtime_outputs=self.runtime_outputs,
                    success_criteria={key: dict(text=text) for key, text in self.rules.items()},
                ),
            )
        if role == "environment":
            return dict(base_image="debian:bookworm-slim", install="", files=self.files, smoke=self.smoke)
        if role == "refinement":
            if inputs["phase"] == "review":
                return review_decisions(inputs["errors"])
            self.revisions += 1
        if role in ("verifier", "refinement"):
            rules = inputs["task_instruction"]["success_criteria"]
            numeric = {k for k, rule in rules.items() if "reference" in rule}
            if role == "refinement":
                checks = {k: self.checks[k] for k in inputs["requests"]}
            elif "criterion_ids" in inputs:
                checks = {k: self.initial[k] for k in inputs["criterion_ids"]}
            else:
                checks = self.initial
            return fixture_suite(checks, self.fixture, numeric)
        if role == "solution":
            if inputs["observations"]:
                first = inputs["observations"][0]["shell_command"]
                script = self.solve if first == "ls -R" else first
            else:
                script = ["ls -R", self.other, self.wrong, ":"][next(self.trials) % 4]
            return {"shell_command": script, "done": script != "ls -R"}
        if role == "solution_judge":
            if not inputs["experiments"]:
                commands = {}
                for key, script in self.probes.items():
                    commands[key] = dict(script=f"# judge {inputs['judge_id']}\n{script}")
                    if key in self.references:
                        commands[key]["reference"] = self.references[key]
                return {"run": commands}
            results = {}
            for reading in inputs["experiments"]:
                key = reading["rule"]
                value = reading["probe"]["output"]
                if reading["probe"]["exit_code"] == 4:
                    status = FAIL
                elif reading["probe"]["exit_code"]:
                    status = "UNKNOWN"
                elif key == "delay":
                    status = PASS if float(value) <= 10.25 else FAIL
                else:
                    status = PASS if value == reading["reference"]["output"] else FAIL
                results[key] = dict(
                    criterion_id=key, status=status, reason=f"Observed {value!r} for {key}",
                    evidence_ids=[reading["id"]],
                )
            return {"results": list(results.values())}
        if role == "mutation":
            key = inputs["target_criterion_id"]
            index = self.edits.setdefault(key, count())
            mutations = [self.cases(next(index))[key] for _ in range(inputs["count"])]
            return dict(target_criterion_id=key, mutations=mutations)
        if role == "judge":
            acceptance = inputs["acceptance"]
            if acceptance["passed"]:
                return dict(decision="PASS", finding=None)
            failure = acceptance["failure"]
            target = failure.get("target", acceptance["stage"])
            return retry_review(target, [failure["seq"]], category={
                "environment": "environment_violation",
                "verifier": "invalid_evaluation",
                "solutions": "execution_integrity",
                "refinement": "invalid_refinement",
            }.get(target, "task_contradiction"), cause=failure["reason"])
        raise AssertionError(role)

    def cases(self, index):
        n = 2 * index + 1
        return {
            "colors": dict(edit=f"echo noise{n} >>out/colors", description="Invent a record"),
            "count": dict(edit=f"echo {n + 5} >out/count", description="Double count records"),
        }


class ShellFix(Author):
    """A second, unrelated task, without any change in the production pipeline."""

    def __init__(self):
        super().__init__()
        self.files = {"scripts/title.sh": 'echo "$1"\n', "samples/label": "sample\n"}
        self.initial_state = {
            "scripts/title.sh": file_spec("The broken command."), "samples/label": file_spec("Sample label.")
        }
        self.instruction = (
            "Fix scripts/title.sh so that sh scripts/title.sh NAME uppercases the "
            "daily queue label NAME. NAME consists of ASCII letters."
        )
        self.artifacts = {"scripts/title.sh": file_spec("Correct the normalizer")}
        self.rules = {"upper": "Uppercase the first argument"}
        self.solve = "echo 'echo \"$1\" | tr a-z A-Z' > scripts/title.sh"
        self.other = """cat > scripts/title.sh <<'SH'
printf '%s\\n' "$1" | awk '{print toupper($0)}'
SH"""
        self.wrong = "echo 'echo DEMO' >scripts/title.sh"
        self.smoke = 'test "$(sh scripts/title.sh demo)" = demo'
        self.initial = self.checks = {
            "upper": 'test "$(sh scripts/title.sh Zebra)" = ZEBRA && test "$(sh scripts/title.sh a)" = A'
        }
        self.probes = {"upper": 'test -f "$SUBMISSION/scripts/title.sh" || exit 4\n'
                                'sh "$SUBMISSION/scripts/title.sh" purple && sh "$SUBMISSION/scripts/title.sh" b'}
        self.references = {"upper": "printf 'purple\\nb\\n' | tr a-z A-Z"}
        self.fixture = {}

    def cases(self, index):
        extra = f"x{index}"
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

    def generate(self, retries=0, until=None, **options):
        self.pipeline = Pipeline(
            self.out, "Operations", self.author, sources=[self.doc], runtime=FixtureRuntime()
        )
        result = self.pipeline.run(retries, until, **options)
        self.events = [json.loads(s) for s in (self.out / "trajectory.jsonl").read_text().splitlines()]
        return result

    def test_start_from_verified_research_passes_only_public_task_and_workspace(self):
        self.assertEqual(self.generate(until="research")["result"], "draft")
        source = self.pipeline.ctx.folder / "proposal.json"
        original = json.loads(source.read_text())
        self.author.calls.clear()
        replay = Pipeline(self.base / "replay", "Operations", self.author, runtime=FixtureRuntime())
        result = replay.run(0, "verifier", proposal=source)
        self.assertEqual(result["result"], "draft", result)
        planning, env, verifier = self.author.calls
        self.assertEqual([r for r, _ in self.author.calls], ["planning", "environment", "verifier"])
        self.assertEqual(planning[1]["research"], original)
        self.assertEqual(replay.ctx.idea_history, [original["task_idea"]])
        self.assertEqual(env[1], dict(instruction=replay.ctx.plan["task_instruction"],
                                      scope=generation_scope(replay.ctx.plan["task_instruction"]), feedback=None, previous=None))
        self.assertEqual(verifier[1]["task_instruction"], replay.ctx.plan["task_instruction"])
        self.assertEqual(set(verifier[1]), {"task_instruction", "workspace", "previous", "feedback"})
        self.assertEqual(verifier[1]["workspace"]["files"], self.author.files)
        self.assertTrue((replay.ctx.folder / "initial" / "test.sh").is_file())
        self.assertFalse(replay.ctx.candidates)
        source.write_text(json.dumps(dict(original, task_idea="Operation: flattened")))
        with self.assertRaisesRegex(ValueError, "task_idea"):
            Pipeline(self.base / "flattened", "Operations", self.author).run(0, "planning", proposal=source)
        original["materials"]["S1"]["quote"] = "absent quote"
        source.write_text(json.dumps(original))
        with self.assertRaisesRegex(ValueError, "Unverified material"):
            Pipeline(self.base / "invalid", "Operations", self.author).run(0, "planning", proposal=source)

    def test_offline_dependency_setup_replays_in_independent_solution_workspaces(self):
        from terminaltaskgenesis.agents.sol_agent.generation import execute_script
        self.assertEqual(self.generate(until="environment")["result"], "draft")
        ctx = self.pipeline.ctx
        script = """test ! -e local/bin/tool
mkdir -p local/bin out
printf '%s\\n' '#!/bin/sh' 'sort -u "$1"' >local/bin/tool
chmod +x local/bin/tool
PATH="$PWD/local/bin:$PATH" tool in/queue >out/colors
wc -l <in/queue >out/count
"""
        for trial in ("one", "two"):
            result, captured = execute_script(ctx, trial, script)
            self.assertEqual(result.code, 0, result.output)
            self.assertEqual((captured / "out/colors").read_text(), "blue\nred\n")
            self.assertFalse((captured / "local").exists())
        self.assertFalse((ctx.environment / "workspace/local").exists())

    def test_verifier_owns_only_its_staged_copy(self):
        from terminaltaskgenesis.agents.initial_verifier import staging_script

        # Running this fixture as root also exercises a directory uploaded by another UID.
        script = r"""set -eu
bundle=$PWD/tests
work=$PWD/work
SUBMISSION=$PWD/upload
mkdir -p tests/inputs work upload/bundle
printf hello > upload/bundle/data
chmod 600 upload/bundle/data
touch upload/bundle/run
chmod 750 upload/bundle/run
if [ "$(id -u)" = 0 ]; then chown -R 12345:12345 upload/bundle; fi
before=$(ls -ln upload/bundle)
""" + staging_script(["bundle"]) + r"""
test "$before" = "$(ls -ln "$SUBMISSION/bundle")"
cd "$work/base"
test -z "$(find bundle ! -user "$(id -u)" -print)"
test "$(cat bundle/data)" = hello
test -x bundle/run
test -z "$(find bundle/data ! -perm 0600 -print)"
"""
        subprocess.run(["sh", "-ec", script], cwd=self.base, capture_output=True, check=True)

    def test_multifile_handoffs_and_seven_stage_export(self):
        result = self.generate()
        self.assertEqual(result["result"], "exported", result)
        ctx = self.pipeline.ctx
        task = self.out / "exported"
        self.assertEqual(
            set(p.name for p in task.iterdir()),
            {"README.md", "task.toml", "instruction.md", "environment", "solution", "tests"},
        )
        self.assertEqual(digest(task), ctx.fingerprint)
        self.assertEqual(set(digest(task / "environment")), {"Dockerfile", "workspace/in/queue"})
        self.assertIn('"/app/out/count"', (task / "task.toml").read_text())
        self.assertIn('name = "terminaltaskgenesis/', (task / "task.toml").read_text())
        self.assertIn("[metadata]", (task / "task.toml").read_text())
        explanation = (task / "README.md").read_text()
        self.assertIn("## Verification explanation", explanation)
        for key, rule in ctx.criteria.items():
            self.assertIn(f"### `{key}`", explanation)
            self.assertIn(rule["text"], explanation)
            self.assertIn(ctx.grader.files["checks"][key]["check"]["source"].strip(), explanation)
        self.assertIn("\n\nYou have 600 seconds", (task / "instruction.md").read_text())
        self.assertIn('"/app/out"', (task / "tests/Dockerfile").read_text())
        self.assertEqual(set(e["stage"] for e in self.events), set(STAGES))
        self.assertEqual([e["seq"] for e in self.events], list(range(1, len(self.events) + 1)))
        self.assertEqual(len(ctx.valid_solutions), 2)
        self.assertEqual(len([c for c in ctx.candidates if c.role == "original"]), 4)
        trials = [x for k, x in self.author.calls if k == "solution"]
        retry = next(t for t in trials if t["observations"] and t["observations"][0]["shell_command"] == "ls -R")
        self.assertIn("queue", retry["observations"][0]["output"])
        for t in trials:
            self.assertEqual(
                set(t),
                {
                    "task_instruction",
                    "files",
                    "install",
                    "directories",
                    "base_image",
                    "remaining",
                    "observations",
                },
            )
            self.assertEqual(t["task_instruction"], ctx.plan["task_instruction"])
            self.assertEqual(t["files"], self.author.files)
            self.assertEqual(t["directories"], ["in"])
            self.assertEqual(t["install"], "")
        self.assertEqual(STAGES, ("research", "planning", "environment", "verifier", "solutions",
                                  "refinement", "judge"))
        self.assertEqual([e["stage"] for e in self.events if e["action"] == "start"], list(STAGES))
        self.assertFalse((self.out / "accepted").exists())
        report = json.loads((ctx.folder / "evaluation.json").read_text())
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["rounds"], 0)
        self.assertEqual([row["solution_id"] for row in report["cases"]],
                         [f"solution-{i:03}" for i in range(1, len(ctx.collection) + 1)])
        self.assertTrue(all(row["match"] for row in report["cases"]))

    def test_setup_helpers_require_explicit_solver_steps(self):
        self.author.instruction = "First run sh /app/prepare.sh, then report the queue."
        self.author.initial_state["prepare.sh"] = file_spec("Setup helper.")
        self.author.files["prepare.sh"] = "mkdir scratch"
        self.author.smoke = "test ! -e scratch && sh prepare.sh && test -d scratch"
        self.assertEqual(self.generate(until="environment")["result"], "draft")
        ctx = self.pipeline.ctx
        self.assertIn(self.author.instruction, ctx.instruction)
        self.assertEqual(dockerfile(ctx.workspace).splitlines()[-1], "COPY workspace/ /app/")
        # Even a smoke check that runs the helper must leave the solver's copy pristine.
        result = ctx.runtime.execute(ctx.image, "test -f prepare.sh && test ! -e scratch")
        self.assertEqual(result.code, 0, result.output)

    def test_planning_writes_one_instruction_in_one_call(self):
        from terminaltaskgenesis.agents.plan_agent.prompts import PLAN

        self.assertEqual(self.generate(until="planning")["result"], "draft")
        (inputs,) = [x for role, x in self.author.calls if role == "planning"]
        (sent,) = [prompt for role, prompt in self.author.prompts if role == "planning"]
        self.assertEqual(sent, expected_prompt("planning", PLAN, inputs))
        self.assertEqual(sent.count("# Return Format"), 1)
        self.assertEqual(set(inputs), {"research", "feedback", "previous"})
        self.assertIsNone(inputs["previous"])
        ctx = self.pipeline.ctx
        self.assertEqual(set(ctx.plan), {"task_instruction"})
        spec = ctx.plan["task_instruction"]
        self.assertEqual(spec["objective"], self.author.instruction)
        self.assertEqual(ctx.criteria, spec["success_criteria"])
        self.assertEqual(ctx.instruction, (ctx.folder / "instruction.md").read_text())
        self.assertEqual(ctx.instruction.count(spec["objective"]), 1)
        self.assertEqual(spec["runtime_outputs"], {})
        for field in ("initial_state", "deliverables"):
            for path, entry in spec[field].items():
                line = f"- `{path}` ({entry['type']}) — {entry['description']}"
                self.assertEqual(ctx.instruction.count(line), 1)
        self.assertNotIn("## Public requirements", ctx.instruction)
        for criterion in ctx.criteria.values():
            self.assertEqual(ctx.instruction.count(criterion["text"]), 1)

    def test_planning_prompt_example_preserves_the_public_instruction(self):
        from terminaltaskgenesis.agents.plan_agent.prompts import PLAN

        example = examples(response_schema("planning", {}))[0]
        self.assertNotIn("# Return Format", PLAN)
        self.assertEqual(set(example), {"task_instruction"})
        spec = example["task_instruction"]
        criteria = spec["success_criteria"]
        self.assertEqual(set(criteria), {"keys", "counts"})
        self.assertEqual(set(spec["deliverables"]), {"counts.json"})
        self.assertEqual(spec["initial_state"]["words.txt"]["type"], "file")
        self.assertEqual(spec["deliverables"]["counts.json"]["type"], "file")
        self.assertEqual(spec["runtime_outputs"], {})
        self.assertEqual(spec["deliverables"]["counts.json"]["output_schema"]["type"], "object")
        for rule in criteria.values():
            self.assertEqual(set(rule), {"text"})
        base = self.author

        def answer(role, prompt, inputs):
            return example if role == "planning" else base(role, prompt, inputs)

        self.author = answer
        result = self.generate(until="planning")
        self.assertEqual(result["result"], "draft", result)
        ctx = self.pipeline.ctx
        self.assertEqual(ctx.criteria, criteria)
        self.assertEqual(ctx.plan, example)
        self.assertIn(spec["initial_state"]["words.txt"]["description"], ctx.instruction)
        self.assertEqual(json.loads((ctx.folder / "plan.json").read_text()), example)

    def test_directory_child_is_scoped_to_its_declared_deliverable(self):
        self.author.artifacts = {"report": directory_spec("Report directory"), "count": file_spec("Record count")}
        self.author.rules["colors"] = "List sorted colors in /app/report/data/colors."
        self.author.instruction = "Read /app/in/queue and submit the report directory and count."
        result = self.generate(until="environment")
        self.assertEqual(result["result"], "draft", result)
        ctx = self.pipeline.ctx
        self.assertEqual(set(ctx.deliverables), {"report", "count"})
        self.assertFalse((ctx.environment / "workspace/report").exists())

    def test_only_declared_starting_directories_authorize_additional_members(self):
        self.author.initial_state = {"in": directory_spec("Queue files.")}
        for i, (path, accepted) in enumerate((
            ("in/data/new.bin", True), ("in/data/alt/test.bin", True),
            ("data/new.bin", False), ("in-backup/data/new.bin", False),
            ("unknown/new.bin", False), ("out/colors", False),
        )):
            with self.subTest(path=path):
                self.out = self.base / str(i)
                self.author.files = {"in/queue": "red", path: "data"}
                self.author.instruction = f"Inspect /app/{path}."
                result = self.generate(until="environment")
                self.assertEqual(result["result"], "draft" if accepted else "archived", result)
                if not accepted:
                    self.assertEqual(result["history"][0]["target"], "environment")
                    self.assertFalse(any(e["action"] == "build" for e in self.events))
                    self.assertFalse((self.out / "exported").exists())

    def test_extra_directory_must_belong_to_a_starting_directory(self):
        base = self.author
        base.initial_state = {"in": directory_spec("Queue files.")}

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "environment":
                data["directories"] = [path]
            return data

        self.author = answer
        for i, path in enumerate(("in/empty", "other/empty")):
            with self.subTest(path=path):
                self.out = self.base / str(i)
                result = self.generate(until="environment")
                self.assertEqual(result["result"], "draft" if i == 0 else "archived", result)
                if i:
                    self.assertEqual(result["history"][0]["target"], "environment")
                    self.assertFalse(any(e["action"] == "build" for e in self.events))

    def test_malformed_plan_fields_return_to_planning(self):
        base = self.author

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "planning":
                spec = data["task_instruction"]
                if field == "task_instruction":
                    data["task_instruction"] = []
                elif field == "rule":
                    spec["success_criteria"]["count"] = None
                elif field == "metadata":
                    spec["metadata"] = {"tags": "invalid"}
                elif field == "deliverables":
                    spec["deliverables"] = {}
                elif field == "criterion_binding":
                    spec["success_criteria"]["count"]["artifact"] = "unknown"
                elif field.startswith("missing_"):
                    del spec[field.removeprefix("missing_")]
                elif field == "untyped_input":
                    spec["initial_state"] = {"in/queue": "Queue."}
                elif field == "untyped_output":
                    spec["deliverables"] = {key: "Report." for key in spec["deliverables"]}
                elif field == "file_parent":
                    spec["initial_state"] = {"in": file_spec("Parent."), "in/queue": file_spec("Input.")}
                else:
                    spec[field] = []
            return data

        self.author = answer
        for field in (
            "task_instruction", "rule", "metadata", "deliverables", "criterion_binding",
            "objective", "background", "input", "initial_state", "runtime_outputs", "constraints",
            "missing_initial_state", "missing_runtime_outputs", "untyped_input", "untyped_output", "file_parent",
        ):
            with self.subTest(field=field):
                self.out = self.base / field
                result = self.generate(until="planning")
                self.assertEqual(result["result"], "archived", result)
                self.assertEqual(result["history"][0]["target"], "planning")
                self.assertFalse(self.pipeline.ctx.plan)
                self.assertFalse(any(e["stage"] == "environment" for e in self.events))

    def test_invalid_producer_reference_is_corrected_locally(self):
        base = self.author
        base.artifacts = {"process": file_spec("Report generator.")}
        base.instruction = "Implement a generator for the daily report."
        base.runtime_outputs = {"report": dict(file_spec("Report."), producer="unprovided/file.txt")}

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "planning" and inputs["feedback"]:
                return {"task_instruction": {"runtime_outputs": {"report": {"producer": "process"}}}}
            return data

        self.author = answer
        result = self.generate(until="planning")
        self.assertEqual(result["result"], "draft", result)
        self.assertEqual(result["history"], [])
        self.assertEqual([role for role, _ in base.calls], ["material_score", "research", "planning", "planning"])
        retry = base.calls[-1][1]
        self.assertEqual(retry["feedback"]["kind"], "reference")
        self.assertEqual(retry["feedback"]["field"], ["task_instruction", "runtime_outputs", "report", "producer"])
        (error,) = [e for e in self.events if e["action"] == "invalid_response"]
        folder = self.out / "attempt-00"
        rejected = json.loads((folder / f"rejected-{error['seq']}.json").read_text())
        self.assertEqual(retry["previous"], rejected)
        self.assertEqual(retry["feedback"]["options"], ["process"])
        item = rejected["task_instruction"]["runtime_outputs"]["report"]
        self.assertEqual(item["producer"], "unprovided/file.txt")
        item["producer"] = "process"
        self.assertEqual(json.loads((folder / "plan.json").read_text()), rejected)
        self.assertEqual(self.pipeline.ctx.plan, rejected)
        self.assertNotIn("unprovided", self.pipeline.ctx.instruction)

    def test_required_empty_directory_is_available_at_startup(self):
        base = self.author
        base.initial_state["scratch/cache"] = directory_spec("Empty directory.")
        base.smoke += " && test -d scratch/cache && test -z \"$(ls -A scratch/cache)\""

        result = self.generate(until="solutions")
        self.assertEqual(result["result"], "draft", result)
        ctx = self.pipeline.ctx
        self.assertTrue((ctx.environment / "workspace/scratch/cache").is_dir())
        self.assertNotIn("scratch/cache", ctx.deliverables)
        for role, inputs in base.calls:
            if role in ("solution", "solution_judge", "mutation"):
                self.assertEqual(inputs["directories"], ["in", "scratch", "scratch/cache"])

    def test_declared_paths_preserve_spaces_and_punctuation(self):
        self.author.initial_state = {"data/report v2.bin": file_spec("Data."), "out/a+b": file_spec("Value.")}
        self.author.smoke = "test -s 'data/report v2.bin' && test -s out/a+b"
        for i, (first, second, accepted) in enumerate((
            ("data/report v2.bin", "out/a+b", True),
            ("data/report v3.bin", "out/a+b", False),
            ("data/report v2.bin", "out/a+b-extra", False),
        )):
            with self.subTest(first=first, second=second):
                self.out = self.base / str(i)
                self.author.files = {first: "data", second: "value"}
                result = self.generate(until="environment")
                self.assertEqual(result["result"], "draft" if accepted else "archived", result)
                if not accepted:
                    self.assertEqual(result["history"][0]["target"], "environment")
                    self.assertFalse(any(e["action"] == "build" for e in self.events))

    def test_runtime_outputs_are_neither_implicit_inputs_nor_deliverables(self):
        base = self.author
        base.artifacts = {"process": file_spec("Submitted processor")}
        base.files = {"data/source.csv": "x\n1\n"}
        base.initial_state = {"data/source.csv": file_spec("Input table.")}
        base.smoke = "test -s data/source.csv && test ! -e process"
        base.instruction = "Submit /app/process to transform /app/data/source.csv."
        base.rules = {"colors": "The processor writes a summary of the input table."}
        for i, paths in enumerate((
            ["out/result.txt"], ["summary.csv", "out/summary 2.csv"], ["scratch/store.sqlite"], ["runs", "runs/current/item"],
        )):
            with self.subTest(paths=paths):
                self.out = self.base / str(i)
                base.runtime_outputs = {
                    path: dict(
                        directory_spec("Reports") if path == "runs" else file_spec("Report"),
                        producer="process", when="After execution.",
                    )
                    for path in paths
                }
                result = self.generate(until="environment")
                self.assertEqual(result["result"], "draft", result)
                ctx = self.pipeline.ctx
                self.assertEqual(set(ctx.deliverables), {"process"})
                self.assertEqual(ctx.workspace["files"], base.files)
                self.assertEqual(ctx.workspace["runtime_outputs"], base.runtime_outputs)
                self.assertIn("After execution.", ctx.instruction)
                for path in paths:
                    self.assertIn(path, ctx.instruction)
                    self.assertFalse((ctx.environment / "workspace" / path).exists())

    def test_runtime_members_share_their_submitted_tree_producer(self):
        base = self.author
        base.artifacts = {"bundle": directory_spec("Executable directory")}
        base.instruction = "Submit /app/bundle with its processor."
        base.rules = {"colors": "Run /app/bundle/process to create /app/bundle/a and /app/bundle/b."}
        base.runtime_outputs = {p: dict(file_spec("Report."), producer="bundle") for p in ("bundle/a", "bundle/b")}
        result = self.generate(until="environment")
        self.assertEqual(result["result"], "draft", result)
        self.assertEqual(set(self.pipeline.ctx.deliverables), {"bundle"})
        self.assertEqual(self.pipeline.ctx.workspace["runtime_outputs"], base.runtime_outputs)

    def test_direct_outputs_and_in_place_edits_keep_their_roles(self):
        for i, files in enumerate(({}, {"result": "Old result"})):
            with self.subTest(files=files):
                self.out = self.base / str(i)
                self.author.files = files
                self.author.artifacts = {"result": file_spec("Final result")}
                self.author.instruction = "Submit /app/result with the correct value."
                self.author.initial_state = {"result": file_spec("Outdated result.")} if files else {}
                self.author.smoke = "test -s result" if files else "test ! -e result"
                self.author.rules = {"colors": self.author.instruction}
                result = self.generate(until="environment")
                self.assertEqual(result["result"], "draft", result)
                self.assertEqual(set(self.pipeline.ctx.deliverables), {"result"})
                self.assertEqual(self.pipeline.ctx.workspace["files"], files)

    def test_runtime_outputs_require_exact_producers_and_valid_path_records(self):
        base = self.author
        base.artifacts = {"program": file_spec("Processor")}
        base.rules = {"colors": "Run /app/program to create /app/cache/item."}
        output = dict(file_spec("Report."), producer="program")
        for i, declaration in enumerate((
            {"cache/item": dict(output, producer="unknown")},
            {"cache/item": dict(output, producer="colors")},
            {"cache/item": dict(output, producer="program/script")},
            {"cache/item": dict(output, when=" ")},
            {"cache/item": dict(output, description=" ")},
            {"cache/item": dict(output, type="script")},
            {"cache/item": file_spec("Report.")},
            {"cache/item": "program"},
            {"../cache/item": output},
        )):
            with self.subTest(declaration=declaration):
                self.out = self.base / str(i)
                base.runtime_outputs = declaration
                result = self.generate(until="environment")
                self.assertEqual(result["result"], "archived", result)
                self.assertEqual(result["history"][0]["target"], "planning")
                self.assertFalse(any(e["stage"] == "environment" for e in self.events))

    def test_runtime_producer_does_not_exempt_missing_starting_materials(self):
        base = self.author
        base.artifacts = {"render": file_spec("Processor")}
        base.initial_state["data/template"] = file_spec("Template.")
        base.instruction = "Submit /app/render to process the supplied template."
        base.rules = {"colors": "Render the template."}
        base.runtime_outputs = {"data/template": dict(file_spec("Result."), producer="render")}
        result = self.generate(until="environment")
        self.assertEqual(result["result"], "archived", result)
        self.assertEqual(result["history"][0]["target"], "environment")
        self.assertIn("data/template", result["history"][0]["reason"])

    def test_trajectory_can_attribute_an_input_contradiction_to_planning(self):
        from terminaltaskgenesis.agents.trajectory_judge.prompts import REVIEW

        base = self.author
        base.instruction = "Demonstrate handling of a deliberately absent input at /app/not-supplied."
        base.initial_state["not-supplied"] = file_spec("Required at startup.")
        base.files["not-supplied"] = "Starting content"
        base.smoke = "test ! -e not-supplied"

        def answer(role, prompt, inputs):
            if role == "judge":
                self.assertEqual(prompt, expected_prompt("judge", REVIEW, inputs))
                task = inputs["task_instruction"]
                self.assertIn("deliberately absent input", task["objective"])
                self.assertIn("not-supplied", task["initial_state"])
                self.assertCountEqual(task["success_criteria"], base.rules)
                self.assertFalse(inputs["acceptance"]["passed"])
                failure = inputs["acceptance"]["failure"]
                self.assertEqual(failure["stage"], "environment")
                return retry_review("planning", [failure["seq"]], cause="Input must be both supplied and absent.")
            return base(role, prompt, inputs)

        self.author = answer
        result = self.generate()
        self.assertEqual(result["result"], "archived")
        decision, = result["history"]
        self.assertEqual(decision["target"], "planning")
        self.assertEqual(decision["review"]["finding"]["category"], "task_contradiction")
        self.assertFalse((self.out / "exported").exists())

    def test_prose_and_file_contents_do_not_declare_workspace_paths(self):
        self.author.instruction = "Use `--log-dir <DIR>`. Examples include `FIXED/app.log` and /app/unlisted."
        self.author.rules["colors"] += " (see /app/examples/other.txt for a hypothetical path)."
        self.author.files["in/queue"] = "example /app/unused.txt\n"
        result = self.generate(until="environment")
        self.assertEqual(result["result"], "draft", result)
        self.assertEqual(self.pipeline.ctx.workspace["files"], self.author.files)
        self.assertEqual(self.pipeline.ctx.workspace["runtime_outputs"], {})

    def test_numeric_limit_uses_units_only_in_the_description(self):
        from terminaltaskgenesis.agents.plan_agent import public_condition, validate_instruction
        from terminaltaskgenesis.harness.core import Problem

        rule = dict(text="Elapsed time in seconds", operator="le", reference=5)
        task = dict(objective="Measure runtime", initial_state={}, runtime_outputs={},
                    deliverables={"run.sh": file_spec("Executable")}, success_criteria={"duration": rule})
        validate_instruction(task)
        self.assertIn("value <= 5", public_condition(rule))
        rule["reference"] = "5 seconds"
        with self.assertRaises(Problem):
            validate_instruction(task)

    def test_directory_artifact_must_name_a_subdirectory(self):
        from terminaltaskgenesis.harness.core import relative

        self.assertEqual(relative("submission"), "submission")
        with self.assertRaisesRegex(ValueError, "relative workspace path"):
            relative(".")

    def test_quotes_must_be_verbatim_without_recovery(self):
        from terminaltaskgenesis.agents.res_agent import literal_quote

        text = "Use `lookup()` with `null`. Match `ON CONFLICT` against `NULL`."
        self.assertEqual(literal_quote(text * 2, "Use `lookup()`"), "Use `lookup()`")
        for quote in ("lookup() with `null`.", "Match ON CONFLICT against NULL.",
                      "Use  `lookup()`", " Use `lookup()`", "Use `lookup() with null."):
            with self.subTest(quote=quote):
                self.assertFalse(literal_quote(text, quote))
        self.assertFalse(literal_quote("Use ``a`b`` here", "Use ab here"))
        short = " ".join(["word"] * 24)
        self.assertEqual(literal_quote(short, short), short)
        self.assertFalse(literal_quote(short + " extra", short + " extra"))

    def test_quote_checks_the_cited_source_and_length(self):
        base = self.author
        other = self.base / "other.txt"
        other.write_text("Read `missing` here.")
        self.doc.write_text("Read `data` " + "word " * 23)

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "research":
                quote = self.doc.read_text() if inputs["feedback"] else other.read_text()
                for idea in data["ideas"]:
                    idea["materials"] = [dict(id="S1", quote=quote, fact="The record is available.")]
            return data

        pipeline = Pipeline(self.out, "Records", answer, sources=[self.doc, other], runtime=FixtureRuntime())
        result = pipeline.run(1, "research")
        self.assertEqual([item["target"] for item in result["history"]], ["research", "research"])
        self.assertEqual(result["result"], "archived")

    def test_provenance_and_public_contract(self):
        result = self.generate(until="verifier")
        self.assertEqual(result["result"], "draft", result)
        ctx = self.pipeline.ctx
        folder = ctx.folder
        proposal = json.loads((folder / "proposal.json").read_text())
        plan = json.loads((folder / "plan.json").read_text())
        self.assertEqual(next(i for k, i in self.author.calls if k == "planning")["research"], proposal)
        self.assertEqual(proposal["materials"]["S1"]["quote"], "daily queue")
        self.assertEqual(set(proposal), {"task_idea", "materials"})
        self.assertEqual(set(plan), {"task_instruction"})
        self.assertEqual(plan, ctx.plan)
        self.assertEqual(plan["task_instruction"]["deliverables"], self.author.artifacts)
        self.assertNotIn("audit", [k for k, _ in self.author.calls])
        env = next(i for k, i in self.author.calls if k == "environment")
        self.assertEqual(env, {"instruction": plan["task_instruction"], "scope": generation_scope(plan["task_instruction"]),
                               "previous": None, "feedback": None})
        verifier = next(i for k, i in self.author.calls if k == "verifier")
        self.assertEqual(verifier["task_instruction"], plan["task_instruction"])
        self.assertNotIn("instruction", verifier)
        self.assertEqual(set(verifier["workspace"]), {"files", "directories", "base_image", "install"})
        self.assertEqual(verifier["workspace"]["files"], self.author.files)
        self.assertEqual(set(ctx.initial.files["checks"]), set(ctx.criteria))
        for key, rule in ctx.criteria.items():
            self.assertEqual(rule, verifier["task_instruction"]["success_criteria"][key])
            self.assertIn(rule["text"], ctx.instruction)
            script = ctx.initial.files["checks"][key]["cases"]["sample"]["shell"]
            self.assertNotIn(script, json.dumps(verifier["task_instruction"]))
            self.assertNotIn(script, ctx.instruction)

    def test_missing_or_malformed_public_criteria_stop_at_planning(self):
        base = self.author

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "planning":
                criteria = data["task_instruction"]["success_criteria"]
                if defect == "empty":
                    criteria.clear()
                elif defect == "invalid_id":
                    criteria["invalid id"] = criteria.pop("count")
                elif defect == "extra_field":
                    criteria["count"]["check"] = "Use the invented tool"
                elif defect == "missing_reference":
                    criteria["count"]["operator"] = "le"
                elif defect == "missing_operator":
                    criteria["count"]["reference"] = 5
                else:
                    del criteria["count"][defect]
            return data

        self.author = answer
        for defect in ("empty", "invalid_id", "extra_field", "text", "missing_reference", "missing_operator"):
            with self.subTest(defect=defect):
                self.out = self.base / defect
                result = self.generate()
                self.assertEqual(result["result"], "archived", result)
                self.assertEqual(result["history"][0]["target"], "planning")
                self.assertFalse(any(e["stage"] in ("environment", "solutions") for e in self.events))
                self.assertFalse((self.out / "exported").exists())

    def test_unknown_check_stops_at_verifier(self):
        self.author.initial = {**self.author.checks, "invented": "exit 0"}
        result = self.generate()
        self.assertEqual(result["result"], "archived", result)
        self.assertEqual(result["history"][0]["target"], "verifier")
        self.assertFalse(any(e["stage"] == "solutions" for e in self.events))
        self.assertFalse((self.out / "exported").exists())

    def test_missing_initial_check_requires_verifier_retry_before_solving(self):
        base = self.author

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "verifier" and not inputs["feedback"]:
                del data["checks"]["count"]
            return data

        self.author = answer
        result = self.generate(1)
        self.assertEqual(result["result"], "exported", result)
        self.assertEqual([x.get("target") for x in result["history"]], ["verifier", None])
        self.assertFalse(any(e["attempt"] == 0 and e["stage"] == "solutions" for e in self.events))
        ctx = self.pipeline.ctx
        self.assertEqual(list(ctx.criteria), ["colors", "count"])
        self.assertEqual(base.revisions, 0)
        for c in ctx.collection:
            self.assertEqual(set(c.expected), set() if c.precheck else set(ctx.criteria))
        evaluation = json.loads((ctx.folder / "evaluation.json").read_text())
        self.assertEqual(evaluation["errors"], [])
        self.assertEqual(set(ctx.grader.files["checks"]), set(ctx.criteria))
        self.assertEqual((self.out / "exported/instruction.md").read_text(), ctx.instruction)
        self.assertNotIn("invented", (self.out / "exported/README.md").read_text())

    def test_unknown_material_and_empty_criterion_go_back_to_their_authors(self):
        base = self.author

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "research" and not inputs["feedback"]:
                for idea in data["ideas"]:
                    idea["materials"][0]["id"] = "S2"
            elif role == "research":
                self.assertEqual(len(inputs["existing_ideas"]), 3)
                self.assertEqual(inputs["existing_ideas"][0]["operation"], "Summarize queue records.")
                data["ideas"][0]["task_idea"].update(
                    operation="Recover the missing report from a checkpoint.",
                    outcome="Reconstructed output with a provenance record.",
                )
            if role == "planning":
                data["task_instruction"]["success_criteria"]["count"]["text"] = ""
            return data

        self.author = answer
        result = self.generate(1)
        self.assertEqual([item["target"] for item in result["history"]], ["research", "planning"])
        self.assertEqual(result["result"], "archived")

    def test_mutations_and_judge_coverage(self):
        result = self.generate(until="solutions")
        self.assertEqual(result["result"], "draft", result)
        ctx = self.pipeline.ctx
        parents = {s.name: s for s in ctx.valid_solutions}
        originals = [c for c in ctx.collection if c.role == "original"]
        mutations = [c for c in ctx.collection if c.role == "mutation"]
        self.assertEqual(len(originals), 4)
        self.assertEqual(len(mutations), 3 * len(ctx.rules))
        self.assertEqual({c.parent for c in mutations}, parents.keys())
        for rule in ctx.rules:
            edits = [m for m in mutations if m.rule == rule]
            self.assertEqual(len({m.edit for m in edits}), 3)
            self.assertEqual(len({tuple(sorted(m.outputs.items())) for m in edits}), 3)
            for case in edits:
                self.assertIn(parents[case.parent].script, case.script)
                self.assertIn(case.edit, case.script)
                self.assertEqual(case.expected[case.rule], FAIL)
                self.assertEqual(case.exit_code, 0)
        requests = [i for k, i in self.author.calls if k == "mutation"]
        self.assertCountEqual([i["target_criterion_id"] for i in requests], ctx.rules)
        for request in requests:
            self.assertEqual(set(request), {
                "task_instruction", "files", "directories", "base_image", "install",
                "parent", "target_criterion_id", "count",
            })
            self.assertEqual(request["task_instruction"], ctx.plan["task_instruction"])
            self.assertEqual(request["count"], 3)
        self.assertFalse(any(e["stage"] == "solutions" and e.get("image") == ctx.initial.image
                             for e in self.events))

    def test_mixed_collection_retains_correct_mutations_and_hands_off_every_label(self):
        base = self.author
        base.initial = {**base.checks, "count": "exit 0"}

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "mutation" and inputs["count"] == 3 and inputs["target_criterion_id"] == "colors":
                data["mutations"][0]["edit"] = "echo >>out/colors"
            return data

        self.author = answer
        result = self.generate()
        self.assertEqual(result["result"], "exported", result)
        ctx = self.pipeline.ctx
        collection = json.loads((ctx.folder / "solution_collection.json").read_text())
        self.assertEqual(len(collection), 10)
        self.assertEqual(collection, [c.evidence() for c in ctx.collection])
        alternative, = [item for item in collection if item["origin"] == "mutation" and item["label"] == PASS]
        self.assertEqual(alternative["target_criterion_id"], "colors")
        self.assertIn(alternative["parent_id"], {c.name for c in ctx.valid_solutions})
        for case, item in zip(ctx.collection, collection):
            self.assertEqual(item, json.loads((self.out / item["evidence_path"]).read_text()))
            self.assertEqual(item["script"], (self.out / item["execution"]["script_path"]).read_text())
            self.assertEqual(self.out / item["execution"]["artifact_dir"], case.artifacts)
            self.assertEqual({k: v["sha256"] for k, v in item["artifacts"].items() if v["type"] == "file"},
                             digest(case.artifacts))
            self.assertTrue(case.unchanged())
            self.assertIn("output", item["execution"])
            self.assertTrue(item["evidence_ids"])
            if case.precheck:
                self.assertEqual(item["label"], FAIL)
                self.assertEqual(item["precheck"], case.precheck)
                self.assertEqual(item["judge_results"], [])
                self.assertEqual(item["criterion_labels"], {})
            else:
                self.assertEqual(len(item["judge_results"]), 3)
                self.assertEqual(set(item["criterion_labels"]), set(ctx.rules))
        repair = next(i for role, i in base.calls if role == "refinement")
        by_id = {f"solution-{i:03}": item for i, item in enumerate(collection, 1)}
        self.assertEqual(json.loads((ctx.folder / "solution-map.json").read_text()),
                         {name: row["solution_id"] for name, row in by_id.items()})
        disputed = {e["solution_id"] for e in repair["errors"]}
        self.assertEqual({s["solution_id"] for s in repair["submissions"]}, disputed)
        self.assertTrue(disputed <= by_id.keys())
        # These fixtures contain no generated IDs in the actual submissions or observations.
        serialized = json.dumps(repair)
        for item in collection:
            self.assertNotIn(item["solution_id"], serialized)
            if item["origin"] == "mutation":
                self.assertNotIn(item["description"], serialized)
        for shown in repair["submissions"]:
            self.assertEqual(set(shown), {"solution_id", "solution", "artifacts", "criterion_labels",
                                          "overall_label", "judge_results", "execution_evidence"})
            name = shown["solution_id"]
            item = by_id[name]
            self.assertEqual(shown["solution"], item["script"])
            self.assertEqual(shown["execution_evidence"], dict(id=f"{name}/execution",
                             exit_code=item["execution"]["exit_code"], output=item["execution"]["output"]))
            self.assertEqual(shown["criterion_labels"], item["criterion_labels"])
            self.assertEqual(shown["overall_label"], item["label"])
            self.assertEqual(len(shown["judge_results"]), 3)
            for current, source in zip(shown["judge_results"], item["judge_results"]):
                scope = f"{name}/judge-{source['judge_id']}"
                self.assertEqual(current["replay"], dict(source["replay"], id=f"{scope}/replay"))
                for detail, probe in zip(current["experiments"], source["experiments"], strict=True):
                    self.assertEqual(detail, dict(probe, id=f"{scope}/{probe['id']}"))
                for actual, raw in zip(current["results"], source["results"], strict=True):
                    refs = [f"{scope}/{key}" for key in raw["evidence_ids"]]
                    self.assertEqual(actual, dict(raw, evidence_ids=refs))
        report = json.loads((ctx.folder / "evaluation.json").read_text())
        labels = {name: item["criterion_labels"] for name, item in by_id.items()}
        self.assertEqual({r["solution_id"]: r["expected"] for r in report["cases"]}, labels)
        self.assertEqual({r["solution_id"]: r["expected"] for r in repair["grades"]},
                         {name: values for name, values in labels.items() if not by_id[name].get("precheck")})
        self.assertEqual(report["errors"], [])

    def test_unknown_is_audited_but_excluded_from_mutation_and_refinement(self):
        base = self.author
        base.initial = {**base.checks, "count": "exit 0"}

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "solution_judge" and inputs["script"] == base.solve and "results" in data:
                for item in data["results"]:
                    item.update(status="UNKNOWN", reason="Insufficient information", evidence_ids=[])
            return data

        self.author = answer
        result = self.generate(until="refinement")
        self.assertEqual(result["result"], "draft", result)
        repair = next(i for role, i in base.calls if role == "refinement")
        ctx = self.pipeline.ctx
        discarded, = [e for e in self.events if e["action"] == "submission" and e["label"] == UNKNOWN]
        self.assertTrue(discarded["discarded"])
        case = json.loads((self.out / discarded["evidence_path"]).read_text())
        self.assertEqual(case["script"], base.solve)
        self.assertEqual(set(case["criterion_labels"].values()), {UNKNOWN})
        self.assertEqual(len(case["judge_results"]), 3)
        for entry in case["judge_results"]:
            self.assertEqual({item["status"] for item in entry["results"]}, {UNKNOWN})
        self.assertNotIn(case["solution_id"], {c.name for c in ctx.collection})
        self.assertNotIn(case["solution_id"], {c.parent for c in ctx.collection})
        self.assertEqual(len(repair["grades"]), sum(not case.precheck for case in ctx.collection))
        self.assertNotIn(base.solve, {item["solution"] for item in repair["submissions"]})

    def test_failed_submission_keeps_other_unknowns_through_export(self):
        base = self.author

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "solution_judge" and inputs["script"] == base.wrong and "results" in data:
                for item in data["results"]:
                    if item["criterion_id"] == "count":
                        item.update(status=UNKNOWN, reason="Inconclusive", evidence_ids=[])
            return data

        self.author = answer
        result = self.generate()
        self.assertEqual(result["result"], "exported", result)
        ctx = self.pipeline.ctx
        case, = [c for c in ctx.collection if c.script == base.wrong]
        self.assertEqual(case.status, FAIL)
        self.assertEqual(case.expected, {"colors": FAIL, "count": UNKNOWN})
        self.assertFalse(any(role == "refinement" for role, _ in base.calls))
        review = next(i for role, i in base.calls if role == "judge")
        row, = [r for r in review["evaluation"]["cases"] if r["expected"].get("count") == UNKNOWN]
        self.assertEqual(row["expected"], case.expected)
        self.assertEqual(row["actual"], {"colors": False, "count": True})
        self.assertTrue(row["match"])

    def test_refinement_only_grades_existing_submissions(self):
        result = self.generate(until="refinement")
        self.assertEqual(result["result"], "draft", result)
        ctx = self.pipeline.ctx
        mutations = [i for k, i in self.author.calls if k == "mutation"]
        self.assertCountEqual([i["target_criterion_id"] for i in mutations], ctx.rules)
        self.assertEqual([i["count"] for i in mutations], [3, 3])
        self.assertFalse(any(e["stage"] == "refinement" and e["action"] == "request" for e in self.events))
        self.assertFalse(any(e["action"] == "freeze" for e in self.events))
        self.assertFalse((self.out / "exported").exists())
        self.assertFalse((self.out / "accepted").exists())

    def test_mutations_can_violate_other_or_multiple_criteria(self):
        base = self.author
        edits = ["echo 99 >out/count", "echo missing >>out/colors\necho 77 >out/count", "echo 55 >out/count"]

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "mutation" and inputs["target_criterion_id"] == "colors":
                for item, script in zip(data["mutations"], edits):
                    item["edit"] = script
            return data

        self.author = answer
        result = self.generate(until="refinement")
        self.assertEqual(result["result"], "draft", result)
        cases = [c for c in self.pipeline.ctx.collection if c.rule == "colors"]
        self.assertEqual([c.expected["colors"] for c in cases], [PASS, FAIL, PASS])
        self.assertEqual([c.expected["count"] for c in cases], [FAIL, FAIL, FAIL])
        self.assertTrue(all(c.status == FAIL for c in cases))
        self.assertFalse(any(role == "refinement" for role, _ in base.calls))

    def test_non_python_edited_artifact(self):
        self.author = ShellFix()
        result = self.generate()
        self.assertEqual(result["result"], "exported", result)
        task = self.out / "exported"
        self.assertIn("/app/scripts/title.sh", (task / "task.toml").read_text())
        self.assertIn(self.pipeline.ctx.valid_solutions[0].script, (task / "solution/solve.sh").read_text())

    def test_refinement_skips_missing_outputs_and_reviews_both_error_directions(self):
        # One duplicate-free report adds a legal blank line. Another miscounts records.
        self.author.wrong = "mkdir out\nsort -u in/queue > out/colors\necho 9 >out/count"
        self.author.solve += "\necho >>out/colors"
        self.author.initial = {
            "colors": 'test -f out/colors && cmp -s out/colors colors',
            "count": "exit 0",
        }
        result = self.generate()
        self.assertEqual(result["result"], "exported", result)
        self.assertEqual(self.author.revisions, 1)
        request = next(x for k, x in self.author.calls if k == "refinement")
        self.assertNotIn("plan", request)
        self.assertNotIn("instruction", request)
        self.assertEqual(request["task_instruction"], self.pipeline.ctx.plan["task_instruction"])
        self.assertEqual(request["verifier"], self.pipeline.ctx.initial.files)
        cases = {f"solution-{i:03}": c for i, c in enumerate(self.pipeline.ctx.collection, 1)}
        missing = next(name for name, c in cases.items() if c.script == ":")
        self.assertEqual(cases[missing].exit_code, 0)
        self.assertEqual(cases[missing].status, FAIL)
        self.assertEqual(cases[missing].judge_results, [])
        self.assertEqual(cases[missing].expected, {})
        self.assertEqual(cases[missing].precheck["kind"], "missing")
        for group in ("grades", "submissions", "errors"):
            self.assertNotIn(missing, {c["solution_id"] for c in request[group]})
        wrong = next(name for name, c in cases.items() if c.script == self.author.wrong)
        exemplar = next(name for name, c in cases.items() if c.script == self.author.solve)
        errors = {(e["solution_id"], e["criterion_id"]): e["error_type"] for e in request["errors"]}
        self.assertEqual(errors[wrong, "count"], "false_positive")
        self.assertEqual(errors[exemplar, "colors"], "false_negative")
        self.assertTrue(any(errors.get((name, "count")) == "false_positive"
                            for name, c in cases.items() if c.rule == "count"))
        self.assertTrue(all(e["evidence_ids"] for e in request["errors"]))
        after = json.loads((self.pipeline.ctx.folder / "evaluation.json").read_text())
        self.assertEqual(after["errors"], [])
        self.assertTrue(all(row["match"] for row in after["cases"]))

    def test_checks_restore_inputs_and_original_outputs_in_either_order(self):
        from terminaltaskgenesis.agents.initial_verifier import compile_suite, grade
        from terminaltaskgenesis.harness.core import write_files

        self.author.files["out/count"] = "starter"
        self.author.initial_state["out/count"] = file_spec("Stale value.")
        self.author.smoke = "test -s in/queue"
        self.assertEqual(self.generate(until="environment")["result"], "draft")
        ctx = self.pipeline.ctx
        artifacts = ctx.folder / "submitted"
        write_files(artifacts, {"out/colors": "wrong\n", "out/count": "3\n"})
        checks = {
            "count": """set -e
test "$(cat out/count)" = 3
test -f private
sort -u in/queue > out/colors
cmp out/colors private
rm in/queue private
touch .leftover""",
            "colors": """test -s in/queue && test ! -e .leftover && test -s private || exit 2
cmp -s out/colors private""",
        }
        for label, order in (("forward", checks), ("reverse", dict(reversed(list(checks.items()))))):
            spec = fixture_suite(order, {k: {"private": "blue\nred\n"} for k in order})
            suite = compile_suite(ctx, spec, label)
            self.assertEqual(grade(ctx, suite, artifacts, label), {"count": True, "colors": False})
        self.assertEqual((artifacts / "out/colors").read_text(), "wrong\n")

    def test_targeted_verifier_retry_uses_only_its_own_original_and_safe_feedback(self):
        from terminaltaskgenesis.agents.initial_verifier import InitialVerifier

        self.assertEqual(self.generate(until="verifier")["result"], "draft")
        ctx = self.pipeline.ctx
        previous = ctx.initial
        ctx.event("checker_error", rule="count", exit_code=2, output="TTG_ERROR count 2\nprivate-note")
        ctx.feedback = dict(target="verifier", criterion_ids=["count"], feedback=dict(
            issue="The count check aborted.", correction="Rebuild the check using the public criterion.",
        ))
        ctx.attempt += 1
        ctx.folder.mkdir()
        InitialVerifier().run(ctx)
        request = self.author.calls[-1][1]
        self.assertEqual(request["criterion_ids"], ["count"])
        self.assertEqual(request["previous"], dict(checks={"count": previous.files["checks"]["count"]}))
        self.assertEqual(request["feedback"], ctx.feedback["feedback"])
        self.assertNotIn("private-note", json.dumps(request))
        self.assertTrue(previous.folder.is_dir())

    def test_failed_final_check_retries_only_affected_id_and_keeps_accepted_peer(self):
        base = self.author
        base.initial = dict(colors="test -f out/colors", count=(
            'test 3 -eq "$(cat out/count)" || { echo private-diagnostic >&2; exit 2; }'))
        original = fixture_suite(base.initial, base.fixture)["checks"]["count"]

        def answer(role, prompt, inputs):
            if role == "verifier" and inputs.get("criterion_ids"):
                base.initial = base.checks
            response = base(role, prompt, inputs)
            if role == "refinement" and inputs["phase"] == "repair":
                edits = response["checks"]
                if "colors" in edits:
                    edits["colors"]["cases"]["sample"]["shell"] += "\n# downstream-only"
                if "count" in edits:
                    edits["count"]["cases"]["sample"]["shell"] = "echo private-repair >&2; exit 2"
            return response

        self.author = answer
        result = self.generate(1)
        self.assertEqual(result["result"], "exported", result)
        first, accepted = result["history"]
        self.assertEqual(first["target"], "verifier")
        self.assertEqual(first["criterion_ids"], ["count"])
        self.assertNotIn("review", first)
        self.assertEqual(accepted["decision"], "exported")
        initial, retry = [request for role, request in base.calls if role == "verifier"]
        self.assertEqual(retry["task_instruction"], initial["task_instruction"])
        self.assertEqual(retry["criterion_ids"], first["criterion_ids"])
        self.assertEqual(retry["previous"], dict(checks=dict(count=original)))
        self.assertEqual(retry["feedback"], first["feedback"])
        self.assertTrue(first["feedback"]["issue"] and first["feedback"]["correction"])
        self.assertNotIn("private-repair", json.dumps(retry))
        self.assertNotIn("downstream-only", json.dumps(retry))
        self.assertNotIn("judge_results", json.dumps(retry))
        self.assertEqual(sum(e["action"] == "solution_collection" for e in self.events), 1)
        self.assertEqual(base.revisions, 5)
        self.assertEqual(sum(role == "judge" for role, _ in base.calls), 1)
        checks = self.pipeline.ctx.grader.files["checks"]
        self.assertIn("downstream-only", checks["colors"]["cases"]["sample"]["shell"])
        self.assertEqual(checks["count"]["cases"]["sample"]["shell"], base.checks["count"])
        exported = json.loads((self.out / "exported/tests/cases.json").read_text())
        self.assertEqual(exported, {k: entry["cases"] for k, entry in checks.items()})

    def test_verifier_retry_excludes_private_diagnosis_and_solution_evidence(self):
        base = self.author
        feedback = dict(issue="The count check rejects permitted whitespace.",
                        correction="Accept surrounding whitespace when comparing the record count.")

        def answer(role, prompt, inputs):
            if role == "judge" and self.pipeline.ctx.attempt == 0:
                event = next(e for e in inputs["trajectory"] if e["action"] == "solution_collection")
                private = next(c for c in self.pipeline.ctx.collection if c.rule == "count")
                leak = "private-note: private-probe " + json.dumps(private.evidence())
                review = retry_review("verifier", [event["seq"]], category="invalid_evaluation", cause=leak)
                review["finding"]["feedback"] = feedback
                return review
            return base(role, prompt, inputs)

        self.author = answer
        result = self.generate(1)
        self.assertEqual(result["result"], "exported", result)
        first, retry = [i for role, i in base.calls if role == "verifier"]
        self.assertEqual(first["task_instruction"], retry["task_instruction"])
        self.assertEqual(retry["feedback"], feedback)
        diagnosis = json.dumps(result["history"][0]["review"])
        for token in ("private-note", "private-probe", "judge_results", "experiments", "submission.json"):
            self.assertIn(token, diagnosis)
            self.assertNotIn(token, json.dumps(retry))
        self.assertEqual(sum(e["action"] == "solution_collection" for e in self.events), 1)

    def test_invalid_revision_cannot_trigger_another_solution_review(self):
        base = self.author
        base.initial = {**base.checks, "count": "exit 0"}
        requests = []

        def answer(role, prompt, inputs):
            if role == "refinement" and not requests:
                case = next(c for c in self.pipeline.ctx.collection if c.rule == "count")
                requests.append(case.evidence())
                return {"solution_id": case.name, "criterion_labels": {"count": PASS}}
            return base(role, prompt, inputs)

        self.author = answer
        result = self.generate(until="refinement")
        self.assertEqual(result["result"], "draft", result)
        (original,) = requests
        current = next(c for c in self.pipeline.ctx.collection if c.name == original["solution_id"])
        self.assertEqual(current.evidence(), original)
        calls = [e["role"] for e in self.events if e["stage"] == "refinement" and e["action"] == "request"]
        self.assertEqual(calls, ["refinement"] * 3)
        self.assertTrue(any(e["action"] == "invalid_response" for e in self.events))

    def test_saved_source_retains_https_provenance(self):
        url = "https://example.org/issues/17"
        self.doc.write_text(url + "\nReview the daily queue")
        self.generate(until="research")
        self.assertEqual(self.pipeline.ctx.idea["materials"]["S1"]["url"], url)

    def test_no_correct_original_restarts_only_solutions(self):
        base = self.author
        trials = count()

        def answer(role, prompt, inputs):
            if role == "solution":
                return dict(shell_command=base.wrong if next(trials) < 4 else base.solve, done=True)
            return base(role, prompt, inputs)

        self.author = answer
        result = self.generate(until="solutions")
        self.assertEqual(result["result"], "draft", result)
        self.assertEqual(result["history"], [])
        self.assertEqual(next(trials), 8)
        self.assertEqual(sum(role == "mutation" for role, _ in base.calls), len(base.rules))
        for stage in ("research", "planning", "environment", "verifier"):
            self.assertEqual(sum(e["action"] == "start" and e["stage"] == stage for e in self.events), 1)
        originals = [c for c in self.pipeline.ctx.collection if c.role == "original"]
        self.assertEqual(len({c.name for c in originals}), 4)
        self.assertEqual({c.script for c in originals}, {base.solve})

    def test_single_correct_parent_and_wrong_original_are_sufficient(self):
        base = self.author
        trials = count()

        def answer(role, prompt, inputs):
            if role == "solution":
                return dict(shell_command=base.solve if next(trials) == 0 else base.wrong, done=True)
            data = base(role, prompt, inputs)
            if role == "mutation":
                scripts = {
                    "colors": [
                        "echo >>out/colors",
                        "echo >>out/colors; echo >>out/colors",
                        "echo | cat - out/colors >tmp; mv tmp out/colors",
                    ],
                    "count": ["echo 03 >out/count", "echo ' 3 ' >out/count", "echo 0003 >out/count"],
                }
                for item, edit in zip(data["mutations"], scripts[inputs["target_criterion_id"]]):
                    item["edit"] = edit
            return data

        self.author = answer
        result = self.generate(until="solutions")
        self.assertEqual(result["result"], "draft", result)
        ctx = self.pipeline.ctx
        parent, = ctx.valid_solutions
        self.assertEqual(parent.script, base.solve)
        self.assertEqual(next(trials), 4)
        mutations = [c for c in ctx.collection if c.role == "mutation"]
        self.assertEqual(len(mutations), 6)
        self.assertTrue(all(c.parent == parent.name and c.status == PASS for c in mutations))
        self.assertEqual(sum(c.status == FAIL for c in ctx.collection), 3)

    def test_checker_errors_are_repaired_without_regenerating_trials(self):
        base = self.author
        base.initial = {**base.checks, "count": "test -f out/count || exit 1; exit 2"}
        result = self.generate()
        self.assertEqual(result["result"], "exported", result)
        self.assertEqual(sum(role == "verifier" for role, _ in base.calls), 1)
        self.assertEqual(sum(e["action"] == "solution_collection" for e in self.events), 1)
        (request,) = [i for k, i in base.calls if k == "refinement"]
        self.assertEqual(request["phase"], "repair")
        self.assertTrue(any(e["error_type"] == "checker_error" for e in request["requests"]["count"]["problems"]))
        self.assertTrue(all(e["attempt"] == 0 for e in self.events))

    def test_rejected_edits_keep_the_active_version_and_disagreements_allow_export(self):
        base = self.author
        base.initial = {**base.checks, "count": "exit 0"}

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "refinement" and inputs["phase"] == "repair":
                data["checks"]["count"]["cases"]["sample"]["shell"] = f"true # attempt {base.revisions}"
            return data

        self.author = answer
        result = self.generate()
        self.assertEqual(result["result"], "exported", result)
        ctx = self.pipeline.ctx
        history = json.loads((ctx.folder / "refinement.json").read_text())["history"]
        self.assertEqual([row["base_version"] for row in history], [0] * 5)
        self.assertEqual(ctx.grader.files, ctx.initial.files)
        self.assertTrue(all(row["errors_after"] and "count" in row["rejected"] for row in history))
        self.assertEqual(sum(e["action"] == "rescore" for e in self.events), 5)
        self.assertEqual(base.revisions, 5)
        review, = [i for k, i in base.calls if k == "judge"]
        self.assertTrue(review["acceptance"]["passed"])
        self.assertIsNone(review["acceptance"]["failure"])
        self.assertEqual(review["evaluation"], json.loads((ctx.folder / "evaluation.json").read_text()))
        self.assertEqual(review["evaluation"]["rounds"], 5)
        self.assertTrue(review["evaluation"]["errors"])
        self.assertEqual(review["verifier"], ctx.grader.files)
        self.assertTrue((self.out / "exported").exists())

    def test_followup_repairs_the_current_version_even_when_it_introduces_new_errors(self):
        base = self.author
        base.initial = {**base.checks, "count": "exit 0"}

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "refinement" and inputs["phase"] == "repair" and base.revisions == 1:
                data["checks"]["count"]["cases"]["sample"]["shell"] = "exit 1"
            return data

        self.author = answer
        result = self.generate()
        self.assertEqual(result["result"], "exported", result)
        ctx = self.pipeline.ctx
        first, followup = [i for k, i in base.calls if k == "refinement" and i["phase"] == "review"]
        self.assertEqual(first["verifier"]["checks"]["count"]["cases"]["sample"]["shell"], "exit 0")
        self.assertEqual(followup["verifier"]["checks"]["count"]["cases"]["sample"]["shell"], "exit 1")
        self.assertEqual({e["error_type"] for e in first["errors"]}, {"false_positive"})
        self.assertEqual({e["error_type"] for e in followup["errors"]}, {"false_negative"})
        self.assertTrue({e["solution_id"] for e in first["errors"]}.isdisjoint(
            e["solution_id"] for e in followup["errors"]))
        self.assertEqual([r["solution_id"] for r in followup["grades"]], [r["solution_id"] for r in first["grades"]])
        for case in ctx.collection:
            self.assertNotIn(case.name, json.dumps(followup))
        history = json.loads((ctx.folder / "refinement.json").read_text())["history"]
        self.assertEqual([row["base_version"] for row in history], [0, 1])
        self.assertEqual(history[-1]["errors_after"], [])
        self.assertEqual(ctx.grader.files["checks"]["count"]["cases"]["sample"]["shell"], base.checks["count"])
        self.assertEqual(sum(k == "verifier" for k, _ in base.calls), 1)
        self.assertEqual(sum(k == "mutation" for k, _ in base.calls), len(base.rules))

    def test_stage_retries_and_archive(self):
        self.author.failures = {"research": 1, "planning": 1, "environment": 1, "solution": 4}
        result = self.generate(3, max_tasks=1)
        self.assertEqual(
            [x["target"] for x in result["history"]], ["research", "planning", "environment", "solutions"]
        )
        self.assertEqual(result["result"], "archived")
        self.assertFalse((self.out / "exported").exists())
        self.assertTrue((self.out / "archive.json").exists())
        self.assertEqual({e["attempt"] for e in self.events}, {0, 1, 2, 3})
        self.assertEqual([item["decision"] for item in result["history"]], ["retry"] * 3 + ["archived"])

    def test_draft_never_accepted(self):
        self.assertEqual(self.generate(until="planning")["result"], "draft")
        self.assertTrue((self.out / "attempt-00/plan.json").exists())
        self.assertFalse((self.out / "exported").exists())

    def test_relabelled_parent_keeps_its_children_and_cannot_be_exported(self):
        base = self.author
        base.solve += "\necho 4 >out/count"

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "solution_judge" and inputs["script"] == base.solve and "results" in data:
                # The judge misreads a real observation. Keep the original probe intact.
                for item in data["results"]:
                    if item["criterion_id"] == "count":
                        item.update(status=PASS, reason="Count interpreted as correct")
            if role == "refinement":
                error, = inputs["errors"]
                self.assertEqual((error["criterion_id"], error["expected"], error["actual"]), ("count", PASS, FAIL))
                key = dict(solution_id=error["solution_id"], criterion_id="count")
                return dict(
                    decisions=[dict(**key, outcome="reproduced", reason="Four reported for three input records",
                                    diagnosis=dict(issue="Judge ignored the extra record.",
                                                   correction="Compare the counts."),
                                    evidence_ids=error["evidence_ids"])],
                )
            return data

        self.author = answer
        result = self.generate()
        self.assertEqual(result["result"], "exported", result)
        ctx = self.pipeline.ctx
        original, = [c for c in ctx.collection if c.script == base.solve]
        self.assertEqual(original.status, PASS)
        self.assertEqual(json.loads(ctx.collection_path.read_text()), [c.evidence() for c in ctx.collection])
        final = {c.name: c for c in ctx.candidates}
        self.assertEqual(final[original.name].expected, {"colors": PASS, "count": FAIL})
        self.assertEqual(final[original.name].judge_results, original.judge_results)
        children = [c for c in ctx.collection if c.parent == original.name]
        self.assertEqual(len(children), 3)
        for child in children:
            self.assertEqual(child.evidence(), final[child.name].evidence())
        review, = [i for role, i in base.calls if role == "judge"]
        updated, = [r for r in review["submissions"] if r["solution_id"] == original.name]
        self.assertEqual(updated["label"], PASS)
        self.assertEqual(updated["criterion_labels"], original.expected)
        self.assertEqual(updated["effective_label"], FAIL)
        self.assertEqual(updated["effective_labels"], final[original.name].expected)
        self.assertEqual(ctx.initial.files, ctx.grader.files)
        self.assertEqual([c.script for c in ctx.valid_solutions], [base.other])
        reference = (self.out / "exported/solution/solve.sh").read_text()
        self.assertIn(base.other, reference)
        self.assertNotIn(base.solve, reference)

    def test_export_freezes_final_verifier_only_after_trajectory_review(self):
        self.author.initial = {**self.author.checks, "count": "exit 0"}
        result = self.generate()
        self.assertEqual(result["result"], "exported", result)
        ctx = self.pipeline.ctx
        (review,) = [i for k, i in self.author.calls if k == "judge"]
        self.assertEqual(review["task_instruction"], ctx.plan["task_instruction"])
        self.assertNotIn("instruction", review)
        self.assertNotIn("plan", review)
        self.assertTrue(review["acceptance"]["passed"])
        self.assertEqual(review["initial_verifier"], ctx.initial.files)
        self.assertEqual(review["verifier"], ctx.grader.files)
        self.assertEqual(result["history"][-1]["review"], dict(decision="PASS", finding=None))
        self.assertEqual(review["evaluation"], json.loads((ctx.folder / "evaluation.json").read_text()))
        actions = [event["action"] for event in self.events]
        self.assertLess(actions.index("review"), actions.index("freeze"))
        self.assertEqual(digest(self.out / "exported/tests"), digest(ctx.grader.folder))
        self.assertNotEqual(digest(ctx.initial.folder), digest(ctx.grader.folder))
        self.assertFalse((self.out / "accepted").exists())

    def test_environment_prompt_example_builds_the_described_files(self):
        from terminaltaskgenesis.agents.env_agent.prompts import CREATE

        base = self.author
        base.instruction = "Sort the names in ascending order."
        base.initial_state = {"parts.txt": file_spec("One lowercase name per line.")}
        base.artifacts = {"sorted.txt": file_spec("Sorted names.")}
        base.rules = {"colors": "Write each name once per occurrence in ascending order."}
        examples_used = []

        def answer(role, prompt, inputs):
            if role != "environment":
                return base(role, prompt, inputs)
            self.assertEqual(set(inputs), {"instruction", "scope", "previous", "feedback"})
            self.assertIsNone(inputs["previous"])
            self.assertIsNone(inputs["feedback"])
            spec = inputs["instruction"]
            self.assertEqual(spec["initial_state"], base.initial_state)
            self.assertEqual(spec["deliverables"], base.artifacts)
            self.assertEqual(spec["runtime_outputs"], {})
            self.assertEqual(prompt, expected_prompt(role, CREATE, inputs))
            work = examples(response_schema(role, inputs))[0]
            self.assertEqual(work["files"], {"parts.txt": "x"})
            self.assertEqual(work["smoke"], "test -d .")
            self.assertNotIn("runtime_outputs", work)
            self.assertIn(json.dumps(work, ensure_ascii=False, separators=(",", ":")), prompt)
            examples_used.append(work)
            return work

        self.author = answer
        result = self.generate(until="environment")
        self.assertEqual(result["result"], "draft", result)
        (work,) = examples_used
        folder = self.pipeline.ctx.environment / "workspace"
        self.assertEqual((folder / "parts.txt").read_text(), work["files"]["parts.txt"])
        self.assertFalse((folder / "sorted.txt").exists())

    def test_verifier_clarification_rebuilds_changed_inputs_and_preserves_other_criteria(self):
        for explicit_rebuild in (False, True):
            with self.subTest(explicit_rebuild=explicit_rebuild):
                self.out = self.base / f"run-{explicit_rebuild}"
                base = Author()
                request = {"needs_planning": [dict(
                    criterion="count", issue="How are blank lines counted?",
                    impact="The total depends on whether blanks represent records.",
                )]}
                updated = "red\n\nblue\nred\n"

                def answer(role, prompt, inputs):
                    if role == "verifier" and self.pipeline.ctx.attempt == 0:
                        return request
                    if role == "planning" and self.pipeline.ctx.attempt:
                        self.assertEqual(inputs["feedback"], request)
                        count = inputs["previous"]["task_instruction"]["success_criteria"]["count"]
                        patch = dict(success_criteria={"count": dict(count, text="Count only nonblank lines.")})
                        if not explicit_rebuild:
                            patch["initial_state"] = {"in/queue": dict(file_spec("Queue with a blank."), content=updated)}
                        return dict(task_instruction=patch, rebuild_environment=explicit_rebuild)
                    data = base(role, prompt, inputs)
                    if role == "environment" and self.pipeline.ctx.attempt:
                        data["files"] = {"in/queue": updated} if explicit_rebuild else {}
                    return data

                self.author = answer
                result = self.generate(1, until="verifier")
                self.assertEqual(result["result"], "draft", result)
                self.assertEqual([row["target"] for row in result["history"]], ["planning"])
                self.assertEqual(sum(role == "environment" for role, _ in base.calls), 2)
                original = json.loads((self.out / "attempt-00/plan.json").read_text())["task_instruction"]
                ctx = self.pipeline.ctx
                self.assertEqual(ctx.rules, list(original["success_criteria"]))
                self.assertEqual(ctx.criteria["colors"], original["success_criteria"]["colors"])
                self.assertEqual(ctx.criteria["count"]["text"], "Count only nonblank lines.")
                self.assertEqual((ctx.initial.folder / "inputs/in/queue").read_text(), updated)
                self.assertFalse(ctx.candidates)

    def test_environment_ambiguity_routes_to_planning_without_a_local_repair(self):
        base = self.author
        question = "Which queue file is authoritative?"
        requests = []

        def answer(role, prompt, inputs):
            if role == "environment":
                requests.append(inputs)
                if len(requests) == 1:
                    return {"needs_planning": question}
            data = base(role, prompt, inputs)
            if role == "planning" and inputs["feedback"]:
                self.assertIn(question, inputs["feedback"])
                data["task_instruction"]["constraints"] = "Only /app/in/queue is authoritative."
            return data

        self.author = answer
        result = self.generate(1, until="environment")
        self.assertEqual(result["result"], "draft", result)
        self.assertEqual([item["target"] for item in result["history"]], ["planning"])
        self.assertEqual(len(requests), 2)
        self.assertTrue(all(i["feedback"] is None and i["previous"] is None for i in requests))
        self.assertIn("Only /app/in/queue is authoritative.", requests[1]["instruction"]["constraints"])
        self.assertFalse(any(e["action"] == "environment_failure" for e in self.events))

    def test_failed_build_is_repaired_locally_with_only_the_prior_environment_and_safe_error(self):
        class BrokenBuild(FixtureRuntime):
            def build(self, folder, log, fresh=False):
                if (folder / "workspace/in/queue").read_text() == "broken draft":
                    raise RuntimeError(f"package unavailable in {folder} token=private-value")
                return super().build(folder, log, fresh)

        base = self.author

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "environment" and not inputs["previous"]:
                data["files"] = {"in/queue": "broken draft"}
            return data

        pipeline = Pipeline(self.out, "Queue", answer, sources=[self.doc], runtime=BrokenBuild())
        result = pipeline.run(0, "environment")
        self.assertEqual(result["result"], "draft", result)
        self.assertEqual(result["history"], [])
        first, repair = [x for role, x in base.calls if role == "environment"]
        self.assertEqual(first, dict(instruction=pipeline.ctx.plan["task_instruction"],
                                     scope=generation_scope(pipeline.ctx.plan["task_instruction"]), previous=None, feedback=None))
        self.assertEqual(set(first), set(repair))
        self.assertEqual(first["instruction"], repair["instruction"])
        self.assertEqual(repair["previous"]["files"]["in/queue"], "broken draft")
        self.assertEqual(repair["feedback"]["kind"], "build")
        self.assertEqual(repair["feedback"]["field"], ["install"])
        self.assertIn("package unavailable", repair["feedback"]["actual"])
        self.assertNotIn("private-value", json.dumps(repair["feedback"]))
        self.assertNotIn(str(self.out), json.dumps(repair["feedback"]))
        self.assertEqual((pipeline.ctx.environment / "workspace/in/queue").read_text(), base.files["in/queue"])
        self.assertEqual(pipeline.ctx.workspace["files"], base.files)
        failures = [e for e in pipeline.ctx.history if e["action"] == "environment_failure"]
        self.assertEqual([(e["phase"], e["retry"]) for e in failures], [("build", True)])
        self.assertFalse(any(k == "judge" for k, _ in base.calls))

    def test_smoke_repair_rebuilds_cleanly_before_continuing(self):
        base = self.author

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "environment" and not inputs["previous"]:
                data["files"] = {"in/queue": ""}
                data["smoke"] = "test -s in/queue || { echo empty-queue; exit 1; }"
            return data

        self.author = answer
        result = self.generate()
        self.assertEqual(result["result"], "exported", result)
        self.assertEqual(len(result["history"]), 1)
        first, repair = [x for role, x in base.calls if role == "environment"]
        self.assertEqual(set(first), {"instruction", "scope", "previous", "feedback"})
        self.assertEqual(repair["previous"]["files"], {"in/queue": ""})
        self.assertEqual(repair["feedback"]["kind"], "smoke")
        self.assertEqual(repair["feedback"]["field"], ["smoke"])
        self.assertIn("empty-queue", repair["feedback"]["actual"])
        self.assertEqual((self.out / "exported/environment/workspace/in/queue").read_text(), base.files["in/queue"])
        failures = [e for e in self.events if e["action"] == "environment_failure"]
        self.assertEqual([(e["phase"], e["retry"]) for e in failures], [("smoke", True)])

    def test_debug_stop_routes_failed_smoke_without_running_trajectory_review(self):
        base = self.author

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "environment" and self.pipeline.ctx.attempt == 0:
                data["smoke"] = "echo still-broken; exit 1"
            return data

        self.author = answer
        result = self.generate(retries=1, until="environment")
        self.assertEqual(result["result"], "draft", result)
        (decision,) = result["history"]
        self.assertEqual((decision["decision"], decision["target"]), ("retry", "environment"))
        failures = [e for e in self.events if e["action"] == "environment_failure"]
        self.assertEqual([(e["phase"], e["retry"]) for e in failures], [("smoke", True), ("smoke", False)])
        failure = next(e for e in self.events if e["action"] == "failure")
        self.assertIn(failure["seq"], decision["evidence_seq"])
        first, repair, fresh = [i for role, i in base.calls if role == "environment"]
        self.assertIn("still-broken", repair["feedback"]["actual"])
        self.assertEqual(first, fresh)
        self.assertIsNone(fresh["previous"])
        self.assertIsNone(fresh["feedback"])
        self.assertFalse(any(role == "judge" for role, _ in base.calls))

    def test_missing_material_is_rejected_by_environment_before_smoke_or_verification(self):
        base = self.author

        def answer(role, prompt, inputs):
            result = base(role, prompt, inputs)
            if role == "environment" and self.pipeline.ctx.attempt == 0:
                result["files"] = {}
            return result

        self.author = answer
        result = self.generate(1)
        self.assertEqual(result["result"], "exported", result)
        self.assertEqual([x.get("target") for x in result["history"]], ["environment", None])
        self.assertIn("in/queue", result["history"][0]["reason"])
        self.assertEqual(sum(role == "planning" for role, _ in base.calls), 1)
        self.assertFalse(any(
            e["attempt"] == 0 and (e["action"] == "build" or e["stage"] == "verifier") for e in self.events
        ))

    def test_invalid_review_is_repaired_locally_and_preserves_original_failure(self):
        base = self.author
        base.smoke = "echo not-ready; exit 1"
        reviews = []

        def answer(role, prompt, inputs):
            if role != "judge":
                return base(role, prompt, inputs)
            reviews.append(inputs)
            if len(reviews) == 1:
                return retry_review("environment", [], category="environment_violation")
            self.assertEqual(inputs["correction"]["previous"]["finding"]["evidence_ids"], [])
            return dict(decision="RESEARCH", finding=None)

        self.author = answer
        result = self.generate()
        self.assertEqual(result["result"], "archived")
        self.assertEqual(len(reviews), 2)
        self.assertEqual(reviews[0]["acceptance"], reviews[1]["acceptance"])
        self.assertEqual(reviews[0]["trajectory"], reviews[1]["trajectory"])
        decision, = result["history"]
        self.assertEqual(decision["target"], "research")
        self.assertEqual(decision["review"], dict(decision="RESEARCH", finding=None))
        self.assertEqual(decision["reason"], reviews[0]["acceptance"]["failure"]["reason"])
        self.assertFalse((self.out / "exported").exists())

    def test_review_cannot_waive_a_confirmed_failure_even_after_correction(self):
        from terminaltaskgenesis.protocols.schemas import InvalidResponse

        base = self.author
        base.smoke = "exit 1"
        reviews = []

        def answer(role, prompt, inputs):
            if role != "judge":
                return base(role, prompt, inputs)
            reviews.append(inputs)
            return dict(decision="PASS", finding=None)

        self.author = answer
        with self.assertRaises(InvalidResponse):
            self.generate()
        self.assertEqual(len(reviews), 2)
        self.assertFalse(reviews[0]["acceptance"]["passed"])
        self.assertEqual(reviews[0]["acceptance"]["stage"], "environment")
        self.assertEqual(reviews[1]["correction"]["previous"], dict(decision="PASS", finding=None))
        self.assertFalse((self.out / "exported").exists())
        self.assertFalse(any(e["stage"] == "refinement" for e in self.pipeline.ctx.history))

    def test_judge_can_veto_and_route_to_earlier_stage(self):
        base = self.author
        base.instruction += " The colors must be in descending order."
        base.rules["colors"] = "Sorted unique colors in ascending order."

        def answer(role, prompt, inputs):
            if role != "judge":
                return base(role, prompt, inputs)
            self.assertTrue(inputs["acceptance"]["passed"])
            contract = next(e for e in inputs["trajectory"] if e["action"] == "contract")
            return retry_review("planning", [contract["seq"]], cause="Opposite orderings are required.")

        self.author = answer
        result = self.generate()
        decision, = result["history"]
        self.assertEqual(decision["target"], "planning")
        self.assertEqual(decision["review"]["decision"], "RETRY")
        self.assertEqual(decision["reason"], "Opposite orderings are required.")
        contract = next(e for e in self.events if e["action"] == "contract")
        self.assertEqual(decision["review"]["finding"]["evidence_ids"], [contract["seq"]])
        self.assertIn(contract["seq"], decision["evidence_seq"])
        self.assertFalse((self.out / "exported").exists())

    def test_web_to_plan_uses_real_model_envelope(self):
        import io
        from unittest.mock import patch

        from terminaltaskgenesis.agents.res_agent import web
        from terminaltaskgenesis.llm.model import Model

        def fetch(url):
            if "api.stackexchange.com" in url:
                return json.dumps(
                    {"items": [{"question_id": 1, "title": "Queue work", "body": "daily queue",
                                "link": "https://stackoverflow.com/questions/1/queue-work"}]}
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

        roles = []

        def respond(req, timeout):
            self.assertNotIn("Authorization", req.headers)
            body = json.loads(req.data)
            self.assertEqual(body["model"], "writer")
            self.assertEqual(len(body["messages"]), 2)
            self.assertIn("# Role", body["messages"][0]["content"])
            self.assertEqual(body["messages"][0]["content"].count("# Return Format"), 1)
            self.assertEqual(body["response_format"]["type"], "json_schema")
            self.assertIs(body["response_format"]["json_schema"]["strict"], True)
            self.assertNotIn("missing queue counts", body["messages"][0]["content"])
            inputs = json.loads(body["messages"][1]["content"])
            self.assertIsInstance(inputs, dict)
            if "past_queries" in inputs:
                role = "search"
            elif "ideas_n" in inputs:
                role = "research"
            elif "research" in inputs:
                role = "planning"
            else:
                role = "material_score"
            roles.append(role)
            reply = self.author(role, body["messages"][0]["content"], inputs)
            msg = {"content": json.dumps(encode(reply, response_schema(role, inputs)))}
            return io.BytesIO(json.dumps({"choices": [{"message": msg}]}).encode())

        with (
            patch.object(web, "fetch", fetch),
            patch("terminaltaskgenesis.llm.model.request.urlopen", respond),
            patch.dict(os.environ, {"OPENAI_API_KEY": "unused"}, clear=True),
        ):
            client = Model("writer", base_url="http://localhost:4040/v1")
            task = Pipeline(self.out, "Queues", client)
            self.assertEqual(task.run(0, "planning")["result"], "draft")
            self.assertEqual(len(task.ctx.idea["materials"]), 2)
            self.assertEqual(roles, ["search", "material_score", "search", "research", "planning"])
            first, second = [data for role, data in self.author.calls if role == "search"]
            self.assertFalse(first["past_queries"])
            self.assertEqual(first["communities"]["stackoverflow"], "Stack Overflow")
            self.assertEqual({item["site"] for item in second["grounding_materials"]},
                             {"stackoverflow.com", "github.com"})
            self.assertNotIn("unused", (self.out / "trajectory.jsonl").read_text())
