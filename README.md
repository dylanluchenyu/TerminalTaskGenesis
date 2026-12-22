# TerminalTaskGenesis

TerminalTaskGenesis turns a topic into an original terminal task with instructions, a Docker workspace, a reference solution, and an executable verifier.

**The verifier and three judges evaluate the same submissions independently.** The pipeline compares their results and uses the judges’ experiments to correct grading errors.

## Architecture

The pipeline builds the initial verifier from the private rubric before generating solutions. Solvers and judges work from the public task.

```text
                  User Topic
                      ↓
               Research Agent
               ├── Task Idea
               ├── Materials
               └── Initial Rubric
                      ↓
               Planning Agent
               ├── Task Specification
               ├── Environment Plan
               └── Draft Rubric (private)
                      ↓
                  Env Agent
                      ↓
           Public Task + Workspace
          ┌───────────┴────────────┐
          ↓                        ↓
   Initial Verifier         Solution Agents
          │                 ├── Diverse Solutions
          │                 ├── Targeted Mutations
          │                 └── Boundary Cases
          │                        ↓
          │                3 Independent Judges
          │                Experiments + Voting
          ↓                        ↓
   Verifier Results         Independent Labels
          └───────────┬────────────┘
                      ↓
            Evaluation Refinement
            ├── Revise the Rubric
            └── Repair the Verifier
                      ↓
                  Validation
                      ↓
               Trajectory Judge ──→ Retry or Archive
                      ↓
                   Accepted
```

## The eight-stage pipeline

| Stage | Responsibility |
| --- | --- |
| 1. [Research Agent](terminaltaskgenesis/agents/research.py) | Research real workflows online or in local sources. Propose a task, materials, and an initial rubric. |
| 2. [Planning Agent](terminaltaskgenesis/agents/planning.py) | Define public requirements and thresholds, plan the workspace, and draft a private rubric. |
| 3. [Env Agent](terminaltaskgenesis/agents/environment.py) | Create the files and Docker image. Verify the starting state. |
| 4. [Initial Verifier](terminaltaskgenesis/agents/initial_verifier.py) | Write the first executable checks before generating any solutions. |
| 5. [Solution Agents](terminaltaskgenesis/agents/solutions.py) | Run diverse solutions. After two pass review, generate targeted mistakes and boundary cases from those solutions. |
| 6. [Evaluation Refinement](terminaltaskgenesis/agents/evaluation_refinement.py) | Fix false accepts, false rejects, and missing checks in the rubric and verifier. Keep public requirements fixed. |
| 7. [Validation](terminaltaskgenesis/agents/validation.py) | Rebuild the frozen task, replay solutions, and grade fresh held-out cases twice. |
| 8. [Trajectory Judge](terminaltaskgenesis/agents/trajectory_judge.py) | Accept the task or trace failures back to the responsible stage. Archive unresolved runs after the retry limit. |

## How judges verify a submission

Three [Solution Judges](terminaltaskgenesis/agents/voting.py) review every submission, including mutations and boundary cases. Each sees the public task, script, execution output, and artifact previews. The private rubric, verifier, and other judges’ findings stay hidden.

Each judge can run up to three rounds of [shell experiments](terminaltaskgenesis/agents/evidence.py) on isolated copies. Every `PASS` or `FAIL` must cite a matching experiment. At least two judges must agree on each requirement and on the overall verdict. Inconclusive results stay `UNKNOWN`. Missing criteria go back to Planning.

In the [delay example](tests/test_evidence.py), the limit is 10 seconds with a 0.25-second tolerance. An integer-only check accepts `14` and rejects `10.00`. After refinement, validation confirms that `10.24` passes and `10.26` fails.

## Quick start

Use Python 3.9+, Docker, and a Chat Completions model that supports JSON output. For the default endpoint, set `MODEL` and `OPENAI_API_KEY`, then run from the repository root.

```sh
python3 -m terminaltaskgenesis --topic "Duplicate records after log rotation" --out runs/logs
```

Choose a new output directory for each run. Add `--until planning` for a draft without Docker, or `--judge-models J1 J2 J3` to select three models. By default, the judges use separate calls to the same model and may share biases.

- `run.json` records the outcome and retry history.
- `trajectory.jsonl` traces commands, experiments, votes, and revisions across attempts.
- `accepted/` contains the [Harbor task](terminaltaskgenesis/task.py) after successful validation and review.

Run the offline tests with fixed model responses and real shell commands.

```sh
python3 -m unittest discover -s tests -v
```
