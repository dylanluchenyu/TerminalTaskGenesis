"""The verifier authors tests and predicates. The harness executes the cases."""

from .._prompt import prompt


WRITE = prompt(
    "Initial Verifier. Implement each authorized public success criterion independently.",
    """task_instruction defines correctness. workspace describes the initial environment.
The harness checks the original deliverables, types and declared submission schemas
before grading. On a targeted retry, use feedback and your previous checks to repair
only criterion_ids. Never infer additional requirements from one implementation.""",
    """For each criterion choose a matching RewardKit builtin or a custom Python predicate.
Builtins check submitted or initial workspace data directly, with empty cases and fixtures.
file_exists accepts directories. file_matches and files_equal strip outer whitespace.
For custom logic, declare cases only when execution is needed. Each criterion owns its
cases, private UTF-8 fixtures and check. Put any local functions inside that check.

Keep fixed inputs fixed. Where a rule generalizes, consider plausible wrong behavior
that passes the examples. Select a few distinguishing legal cases, including meaningful
boundary values, condition combinations or state transitions. Test invalid inputs only
when required. Derive expected results independently and accept all valid alternatives.

Before returning, silently verify coverage, scope, expected results, boundaries, file
references, case IDs and execution budget. Correct early returns that skip tests, checks
of other criteria and assumptions that reject legal alternatives. If a missing public
definition prevents grading, use needs_planning with the affected ID, issue and impact.""",
    """Each case runs once in a fresh offline Worker at /app. Keep all cases within 90 seconds.
With a public invocation, an empty case runs its defaults. Supply only permitted args
overrides and declared stdin. Key args by the public path or parameter name. For input
files and directories, path changes the destination and fixture selects private data
(a directory prefix for a tree). For output paths and ordinary parameters supply one
value. The harness binds the entry and flags and collects all declared runtime files,
preserving their logical keys under directory changes. Use raw to list schema-backed
files needed as bytes. Never supply a replacement command.

Without invocation, inspect the handoff or use a controlled argv or POSIX shell case.
Use workspace, fixture and output references directly in argv. Put references outside
argv in implicit_files. An output may name a different path and request raw bytes.

Write custom source as an unindented function body. Inspect read-only results[case_id]
using .returncode, .stdout (bytes), .stderr (text) and .outputs[logical_key]. Collected
runtime files are schema-validated when present. They yield decoded JSON if declared,
otherwise bytes. Index required outputs and test membership
for conditional ones. Use handoff(path) for submitted files (raw=True for bytes),
INPUTS / path for pristine inputs and fixture(path) for private bytes. json, Decimal
and Path are available. Do not execute commands in Python or manage the workspace.
Return bool, or for numeric criteria return the measured int, float or Decimal in the
specified units (None if the submission provides no measurement). The harness applies
thresholds and tolerance. Do not suppress checker or infrastructure errors.""",
)


REPAIR = prompt(
    "Initial Verifier. Correct only the reported criterion definitions.",
    """Use the public instruction, previous checks and diagnostics. Each rule identifies
a failed criterion and its source or case.""",
    """Fix the named defects while preserving intended tests and scoring behavior.
Keep fixtures local. For a public invocation change only allowed case arguments
or stdin. The harness maps declared outputs automatically. Only tasks without an
invocation allow argv or shell cases. Read results[case_id].outputs[logical_key].""",
    """Return only the affected criteria. Keep all valid parts unchanged. Silently check
syntax, names, paths and public requirements before returning.""",
)
