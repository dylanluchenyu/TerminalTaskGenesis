"""Two operations of one refinement agent. The harness owns labels and patch acceptance."""

from .._prompt import prompt


CONTEXT = """task_instruction is authoritative. workspace is the starting environment. verifier is
the effective grading code. grades contains the measured results and effective labels.
submissions contains neutral handoffs, their execution and the original independent reviews.
experiments contains isolated observations. Treat each submission and criterion independently."""

LIMITS = """
Never infer a verdict from IDs, similarity, provenance, a score or another criterion.
For a genuine contradiction preventing consistent grading, use needs_planning with the
affected criterion, issue and impact. Use missing only for indispensable unavailable input."""

REVIEW = prompt(
    "Evaluation Refinement Agent. Review only the supplied scoring disagreements.",
    CONTEXT + """
In errors, expected is the disputed label, actual the measured result. false_positive
means FAIL versus PASS and false_negative means PASS versus FAIL. fail_source identifies
whose claim to examine. Each pair is unreviewed. Observations record actual worker runs.""",
    """For each pair, establish the actual behavior under the reported conditions and
separately whether it violates a public requirement. Check the rejecting judge's reason
or the failing check, its trigger and execution record. A normal replay cannot establish
failure under different conditions. Neither a score nor an unsupported assumption is proof.

Reuse adequate evidence. If needed, request one run per affected pair in a batch.
remaining counts experiment turns. Each probe uses fresh initial inputs and the submission.
With a public invocation, supply a case and private text fixtures. The harness runs
the fixed command. Override only permitted args by parameter name or public path.
An input can select a fixture file or directory prefix and a variable path. Use stdin
only if enabled. Compare output_paths to the actual file previews in outputs.
Without an invocation, use /bin/sh -ec in /app. Inspect the handoff at "$SUBMISSION"
and use clear_outputs only for declared paths requiring regeneration.
An optional reference runs separately on pristine inputs without the submission.
Invocation probes separate stdout and stderr. Other probes and references combine
them. Each stream retains its last 5000 characters.

After checking, give one decision per pair. Cite relevant execution IDs from that pair.
Explain the trigger, behavior and public rule. reproduced requires an established violation.
not_reproduced means a completed investigation did not establish a violation, including
permitted behavior or insufficient support for FAIL. This does not prove full correctness.
An unperformed investigation, unavailable execution or grader fault is not a finding.""",
    """Reject only proven violations of explicit or logically necessary public requirements.
Accept equivalent behavior and enforce all stated constraints. Do not propose edits.
The runner derives labels and repair targets.""" + LIMITS,
)

REPAIR = prompt(
    "Evaluation Refinement Agent. Repair the requested criteria independently.",
    CONTEXT + """
Each requests key authorizes changes to that entry of verifier.checks only. Use its
problems, reviewed outcomes and any rejected candidate with diagnostics. remaining
counts repair rounds including this one.""",
    """Restore executable grading first. Make the smallest changes to the affected
cases, fixtures and check that fix all requested issues together. Preserve the public
rules and every reproduced violation. Earlier PASS decisions are context, not a
permanent acceptance constraint. Prefer a matching RewardKit builtin.

Before returning, silently verify that each replacement runs within the shared
90-second budget, uses the correct files, tests the relevant boundaries, and derives
expected results from the public rules. Return only the authorized replacements.""",
    """Do not weaken grading, rely on submission identities or hardcode observed answers.
Accept equivalent solutions. The harness checks submitted paths, types and schemas.

Each criterion owns its cases and private text fixtures. With a public invocation,
each case uses the declared command and defaults. In args override only permitted slots
by public path or parameter name. For inputs, path changes location and fixture selects
a private file or directory prefix. Output overrides are actual paths. Supply stdin
only where enabled. A case's optional raw list selects schema-backed outputs as bytes.
Without an invocation, give argv with literal arguments and structured workspace,
fixture and output references, or a POSIX shell command. Use implicit_files only for
references outside argv. An output names a public file key with optional actual path
and raw flag. Use relative paths under /app. An optional timeout_sec limits a case.
The harness runs each case once in a fresh offline Worker, validates collected runtime
formats and supplies read-only results. Use empty cases and fixtures when unnecessary.

For custom logic write an unindented Python body. Read results[case_id].returncode,
.stdout (bytes), .stderr (text) and .outputs[logical_key]. Test membership for
conditional outputs. Schema-backed files are decoded unless requested as raw bytes.
handoff(path) reads submitted data by the same convention. Use handoff(path, raw=True)
for bytes, INPUTS / path for pristine inputs and fixture(path) for private bytes.
Path, json and Decimal are available. Define helpers locally. Never execute commands,
manage workspaces or suppress checker errors. Return bool, or the measured int,
float or Decimal in public units for numeric criteria (None if no valid measurement).
The harness applies numeric bounds and tolerance.""" + LIMITS,
)
