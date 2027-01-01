# TerminalTaskGenesis

TerminalTaskGenesis turns a topic into an original terminal task with a Docker workspace, a reference solution and an executable verifier. The public **Task Instruction** defines correctness. Independent judges and a private verifier assess the same submissions against it.

## Pipeline

```text
                             Topic
                               ↓
                       1. Research Agent
                               ↓
                       2. Planning Agent
                               ↓
                         3. Env Agent
                               ↓
                Public instruction + workspace
                 ┌─────────────┴─────────────┐
                 ↓                           ↓
        4. Initial Verifier          5. Solution Agents
                 ↓                           ↓
          Private verifier           Submissions, labels
                 V0                     and evidence
                 └─────────────┬─────────────┘
                               ↓
                   6. Evaluation Refinement
                               ↓
                     7. Trajectory Judge
                               ↓ PASS
                         Harbor export
```

[Pipeline.run()](terminaltaskgenesis/pipeline.py) executes the stages in order. The split shows **information flow**. Stage 4 finishes before Stage 5, but solvers and judges never see the verifier or private tests. Stage 6 compares the two assessments.

| Stage | Responsibility | Output |
| --- | --- | --- |
| 1. [Research Agent](terminaltaskgenesis/agents/res_agent/prompts.py) | Find real technical problems and propose an original task. | One idea and verified citations |
| 2. [Planning Agent](terminaltaskgenesis/agents/plan_agent/prompts.py) | Define the starting state, required work and observable success conditions. | Structured Task Instruction |
| 3. [Env Agent](terminaltaskgenesis/agents/env_agent/prompts.py) | Build and test the solver's starting environment. | Docker image, workspace and manifest |
| 4. [Initial Verifier](terminaltaskgenesis/agents/initial_verifier/prompts.py) | Implement one executable check per success criterion. | Private verifier V0 |
| 5. [Solution Agents](terminaltaskgenesis/agents/sol_agent/prompts.py) | Solve the task, generate targeted variants and independently judge both. | Labeled submissions and execution evidence |
| 6. [Evaluation Refinement](terminaltaskgenesis/agents/evaluation_refinement/prompts.py) | Investigate disagreements and repair affected checks. | Final verifier, labels and scores |
| 7. [Trajectory Judge](terminaltaskgenesis/agents/trajectory_judge/prompts.py) | Audit the recorded run for serious unresolved defects. | Export approval or a routing decision |

Stage names link to the prompts. [Schemas](terminaltaskgenesis/protocols/) define each reply and generate its return format. The [harness](terminaltaskgenesis/harness/) validates replies, executes commands, scores submissions and records evidence.

## Inside each stage

### 1. Research Agent

```text
Topic → Search → Deduplicate and rank sources → Sample materials
          ↑                │                         ↓
          └── Next query ──┘                  Generate candidates
                                                     ↓
                      Select one ← MiniLM ← Verify citations
```

The model chooses queries and sources across GitHub Issues, Stack Exchange communities, Crossref and official documentation. Each round uses the best evidence and query history to fill gaps. Use `--source` for local materials instead.

A web proposal needs verbatim quotes from at least two independent sites. MiniLM compares each idea's operation and outcome against other candidates and past ideas. [Selection](terminaltaskgenesis/agents/res_agent/grounded_idea_gen.py) passes the highest-ranked surviving idea and its materials to Planning.

### 2. Planning Agent

```text
Idea + materials → Define inputs, outputs and invocation
                                  ↓
                  Specify success criteria → Check consistency → Publish
```

Planning distinguishes what exists at startup (`initial_state`), what the solver submits (`deliverables`) and what a submitted program produces later (`runtime_outputs`). A path can serve multiple roles, as in an in-place edit.

When a task specifies a command, Planning defines the public [invocation](terminaltaskgenesis/harness/invocation.py) and which arguments may vary. Output schemas define formats. Each observable success criterion has a stable ID. The harness renders `instruction.md` from the same [structured instruction](terminaltaskgenesis/agents/plan_agent/schema.json).

### 3. Env Agent

```text
Initial state ┬─ Harness writes fixed files and creates directories
              └─ Env generates remaining files and selects dependencies
                                  ↓
                       Build image → Smoke test
```

The harness writes fixed content and creates directories. Env supplies missing starter content, chooses the base image and dependencies, and writes the smoke test. The [Docker runtime](terminaltaskgenesis/harness/runtime.py) checks the actual starting paths and types, then runs the test. A setup failure gives Env one local repair attempt with diagnostics.

### 4. Initial Verifier

```text
Criterion → Cases + fixtures + check → Compile → Build → Test numeric bounds
```

Each criterion owns its test data and uses a built-in RewardKit check or a custom Python predicate. The harness validates references and syntax, requests local repairs, and tests numeric comparisons at their limits. Private cases can vary only what the public invocation permits.

At grading time, the [runner](terminaltaskgenesis/agents/initial_verifier/runner.py) checks deliverable presence, types and declared schemas first. A failed precheck returns reward 0 and no criterion scores. Otherwise, the harness runs each case once and supplies read-only results. RewardKit awards 1 only when every check passes. Checker errors stay separate from submission failures.

### 5. Solution Agents

```text
Independent solvers → Originals → Precheck → Three judges → Labels
                                                             ↓
                                                Replayable passing originals
                                                             ↓
             Mutation labels ← Three judges ← Precheck ← Targeted mutations
```

By default, four solvers each get five shell commands. Every command starts in a clean container. Solvers see the public task and workspace plus their own command history. Only `done=true` with exit code 0 submits a solution. Unfinished attempts are discarded.

Precheck failures skip judging and count as FAIL. Otherwise three [judges](terminaltaskgenesis/agents/sol_agent/judge.py) use the same prompt, replay independently and run their own experiments as needed.

- **Criterion** — Any FAIL takes priority. Otherwise, one PASS suffices. Three UNKNOWNs yield UNKNOWN.
- **Submission** — Any FAIL fails the submission. All criteria must pass for a PASS. Remaining submissions are UNKNOWN and stay only in the audit trail.

Replayable passing originals supply the parents for targeted mutations, three per criterion by default. The same review process applies to mutations. The collection needs at least one replayable passing original and one failing submission.

### 6. Evaluation Refinement

```text
Score → Compare by criterion → Review new disputes → Update labels
  ↑                                                        ↓
  └── Accept or revert each change ← Test repairs ← Group by criterion
```

With no disputes, errors or requested repairs, refinement skips model calls. Each disputed submission–criterion pair gets at most one completed review per collection. The reviewer traces the actual inputs and outputs to the expected result, diagnoses the cause and suggests a correction. It can request up to two rounds of recorded experiments. The harness maps a confirmed violation to FAIL and a completed review without proof of violation to PASS.

The harness groups diagnoses and evidence by criterion. If a mismatch or checker error remains, [repair](terminaltaskgenesis/agents/evaluation_refinement/evaluation.py) can change only the authorized criterion's cases, fixtures and check. A change must run on all applicable submissions, fix the targeted errors and preserve previously confirmed failures. After at most five rounds, the harness grades with the last valid verifier and records remaining disagreements.

### 7. Trajectory Judge

```text
Recorded evidence → In-order audit  ┬─ PASS     → Freeze and export
                                    ├─ RETRY    → Return to the responsible stage
                                    └─ RESEARCH → Retire the blocked idea
```

Export requires an eligible original that passes every final check. Only such an original can serve as Oracle. If none passes, the judge must attribute the blocker or return RESEARCH.

The judge audits stages in order and stops at the first proven serious task contradiction, environment violation, execution integrity problem, invalid evaluation or invalid refinement. One private experiment round can clarify a specific concern. The decision cites existing events and sends scoped feedback to the stage that introduced the defect. Ordinary disagreements alone do not block export.

The pipeline allows up to three rollbacks per task. Planning can return an infeasible idea to Research. Refinement can return incomplete checks to Stage 4 or an insufficient collection to Stage 5. These direct returns share the same budget.

## Quick start

Use Python 3.12 and a model that supports strict JSON Schema output. Set `OPENAI_API_KEY` and `MODEL` in your shell. Docker is required from Stage 3 onward.

```sh
python3 -m pip install sentence-transformers==5.7.0 'jsonschema>=4.18' harbor==0.31.0
python3 -m terminaltaskgenesis --topic "Log rotation" --out runs/example --max-tasks 1
```

Use a new output directory for each run. Add `--until planning` to inspect the public task before building an image. The default [OpenAI adapter](terminaltaskgenesis/llm/model.py) uses Chat Completions. Python callers can also pass [CodexCLI](terminaltaskgenesis/llm/codex_cli.py) to `Pipeline`.

`run.json` records the outcome and `trajectory.jsonl` traces decisions and retries. A successful review produces a [Harbor package](terminaltaskgenesis/harness/task.py) in `exported/`. Acceptance requires separate Harbor trials with **Oracle reward 1** and **NOP reward 0**.

## Attribution

Research adapts [AI-Researcher](https://github.com/NoviScl/AI-Researcher/tree/e5dd05a90bcadb436c07283c2f429367c6e525d3/ai_researcher/src) ([MIT](terminaltaskgenesis/agents/res_agent/LICENSE)). Environment setup adapts [FACET-Terminal](https://github.com/StoKou/FACET-Terminal/blob/444cd5a31e510f95453bbca28e24174f11a3564f/facet/facet_terminal/prompts.py) ([Apache 2.0](terminaltaskgenesis/agents/env_agent/LICENSE)). The solver loop adapts [mini-SWE-agent](https://github.com/SWE-agent/mini-swe-agent/blob/eea7bc9f9c5eed05a176203c4eb8734c95d26e1e/src/minisweagent/agents/default.py) ([MIT](terminaltaskgenesis/agents/sol_agent/LICENSE.mini-swe-agent)).
