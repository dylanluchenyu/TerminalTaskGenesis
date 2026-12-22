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
                assert script == "sh /tests/test.sh"
                script = 'sh "$TEST_RUNNER"'
            env = {
                "APP_DIR": str(app),
                "VERIFIER_LOG_DIR": str(logs),
                "PATH": os.defpath,
            }
            if submission is not None:
                env.update(TEST_RUNNER=str(image / "test.sh"), TESTS_DIR=str(image))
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
            if submission is not None and proc.returncode == 0:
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
                        "boundary": self.edges[k],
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
                        check=f"Check {v} on both sides of the boundary",
                        observable=v,
                        violation=self.edges[k],
                        boundary=self.edges[k],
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
            return {"cases": self.cases(inputs["split"], inputs["round"])}
        if role == "judge":
            return {"issues": []}
        raise AssertionError(role)

    def cases(self, split, index):
        n = index + (2 if split == "held" else 1)
        spaces = " " * n
        off = 4 if split == "dev" else 2
        return {
            "colors": {
                "mutation": dict(edit=f"echo noise{n} >>out/colors", description="Invent a record"),
                "boundary_pass": dict(edit="echo >>out/colors\n" * n, description="Extra blank lines"),
                "boundary_fail": dict(edit=f"echo '{spaces}' >>out/colors", description="Nonempty line"),
            },
            "count": {
                "mutation": dict(edit=f"echo {n + 5} >out/count", description="Double count records"),
                "boundary_pass": dict(edit=f"echo '{spaces}3 ' >out/count", description="Padded number"),
                "boundary_fail": dict(edit=f"echo '{spaces}{off}' >out/count", description="Off by one"),
            },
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
        edit = 'if [ "${#1}" -eq 1 ]; then echo "%s"; exit; fi'

        def prepend(line):
            return f"(echo '{line}'; cat scripts/title.sh) >tmp && mv tmp scripts/title.sh"

        return {
            "upper": {
                "mutation": dict(edit=f"echo 'echo {extra}' >>scripts/title.sh", description="Spurious line"),
                "boundary_pass": dict(
                    edit=prepend('test -n "$1" || exit 1'), description="Accept length one"
                ),
                "boundary_fail": dict(
                    edit=prepend(edit % extra), description="Mishandle single-letter names"
                ),
            }
        }


class PipelineTests(unittest.TestCase):
    def setUp(self):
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
        self.assertEqual(report["held_out"]["invalid"], 4)
        self.assertEqual(report["held_out"]["valid"], 2)
        self.assertEqual(report["discrepancies"], [])
        self.assertEqual(report["grading_passes"], 2)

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
            self.assertNotIn(entry["boundary"], verifier["instruction"])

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

    def test_mutations_boundary_pairs_and_judge_coverage(self):
        from terminaltaskgenesis.agents.trajectory_judge import decide

        self.assertEqual(self.generate()["result"], "accepted")
        ctx = self.pipeline.ctx
        for split, cases, parent in [
            ("dev", [c for c in ctx.candidates if c.parent], ctx.valid_solutions[0]),
            ("held", ctx.holdout, ctx.valid_solutions[1]),
        ]:
            for key in ctx.rules:
                group = {c.role: c for c in cases if c.rule == key}
                self.assertEqual(set(group), {"mutation", "boundary_pass", "boundary_fail"})
                self.assertNotEqual(group["mutation"].outputs, group["boundary_fail"].outputs)
                for role, case in group.items():
                    self.assertEqual((case.parent, case.split), (parent.name, split))
                    self.assertIn(parent.script, case.script)
                    self.assertTrue(case.script.endswith(case.edit + "\n"))
                    self.assertEqual(case.expected[key], PASS if role == "boundary_pass" else FAIL)
                    self.assertEqual(case.exit_code, 0)
        dev, held = [i for k, i in self.author.calls if k == "cases"]
        for request in (dev, held):
            self.assertNotIn("boundaries", request)
            self.assertNotIn("criteria", request)
            self.assertNotIn("feedback", request)
        report = json.loads((ctx.folder / "validation.json").read_text())
        report["cases"] = [r for r in report["cases"] if r["name"] != "held-0-boundary_fail-colors"]
        self.assertEqual(decide(report, [], ctx.rules)["decision"], "retry")

    def test_unconfirmed_mutation_and_wrong_boundary_label_stop_refinement(self):
        base = self.author

        def answer(role, prompt, inputs):
            data = base(role, prompt, inputs)
            if role == "cases":
                if inputs["round"] == 0:
                    data["cases"]["colors"]["mutation"]["edit"] = ":"
                else:
                    data["cases"]["colors"]["boundary_pass"]["edit"] = "echo bad >>out/colors"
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
        self.assertIn("dev-0-boundary_pass-colors", diagnosis["false_negatives"])
        self.assertNotIn("nop", diagnosis["false_positives"])
        self.assertIn("nop", diagnosis["rule_errors"]["count"]["false_positives"])
        after = json.loads((self.out / "attempt-00/after.json").read_text())
        self.assertEqual(after["rule_errors"], {})
        self.assertEqual(after["discrepancies"], [])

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
        self.assertNotIn("held-0-boundary_pass-colors", json.dumps(followup))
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
