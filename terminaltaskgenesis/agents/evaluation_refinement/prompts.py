"""Two operations of one refinement agent. The harness owns labels and patch acceptance."""

from .._prompt import prompt


CONTEXT = """Use task_instruction and its success criteria as the authority. workspace is
the initial state. Compare verifier cases and checks, grades, submitted artifacts,
independent judge reasoning, replays and experiments for the affected pairs.

Trace each case from its declared arguments and file transfers to the actual outputs.
Worker inputs list staged paths in addition to the workspace. With a public invocation,
variable permits relocation and replaceable permits input substitution. Only an explicit
fixture binding changes input content. Derive expectations from the actual input and
conditions. Unbound fixtures can support independent calculations but never substitute
for data the program did not receive."""

LIMITS = """Respect equivalent solutions and every public constraint. Never use IDs,
provenance or a score as proof. The harness owns labels, acceptance and routing.
For an upstream task or environment blocker established by execution evidence, report
a blocker with its impact and relevant evidence IDs. For a contradiction in the public
definition itself, use needs_planning. Use missing for indispensable unavailable input."""

REVIEW = prompt(
    "Evaluation Refinement Agent. Diagnose each new scoring disagreement.",
    CONTEXT + """
In errors, expected is the label and actual is the verifier result. fail_source
identifies the claim under review. Observations describe the corresponding runs.""",
    """For each pair, verify what happened under the reported conditions and whether
that behavior violates the public criterion. Check both sides independently. Compare
the judge's assumptions, test setup, expected result calculation and predicate against
the same evidence. Look for contradictory expectations under identical conditions.

Reuse adequate evidence. Only probe a specific gap, at most once per pair per turn.
remaining counts experiment turns. With a public invocation, supply case and fixtures.
Override only permitted arguments by parameter name or public path. Use stdin only
if enabled. Compare output_paths with outputs. Without an invocation, use /bin/sh -ec
in /app, with the handoff at "$SUBMISSION". Use clear_outputs only for declared paths
requiring regeneration. An optional reference runs separately on pristine inputs.

Return one decision per pair. Cite relevant execution IDs from that pair. In reason,
explain the trigger, observed behavior and public requirement. Use reproduced for a
proven violation and not_reproduced when a completed investigation finds permitted
behavior or insufficient proof of a violation. In diagnosis, pinpoint which judgment,
test, calculation or check caused the disagreement and give a concrete correction.
A generic restatement of the scores cannot guide repair.""",
    """Never treat a checker exception, unavailable execution or unfinished review as
a finding. Do not write a patch during review. """ + LIMITS,
)

REPAIR = prompt(
    "Evaluation Refinement Agent. Repair the requested criteria independently.",
    CONTEXT + """
Each requests key authorizes changes to that entry of verifier.checks only.
Use the confirmed diagnoses and execution evidence to explain the problems. Check any
rejected candidate and its diagnostics. remaining includes this repair round.""",
    """Restore executable grading first. Make the smallest changes to the affected
cases, fixtures and check that fix all requested issues together. Preserve the public
rules and every reproduced violation. Earlier PASS decisions are context, not a
permanent acceptance constraint. Prefer a matching RewardKit builtin.

Before returning, silently verify that every assertion matches the input actually
delivered to that case, that deterministic runs under identical conditions have
compatible expectations and that all required checks run within the shared 90-second
budget. Return only the authorized replacements.""",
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
The harness applies numeric bounds and tolerance.
""" + LIMITS,
)
