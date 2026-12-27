"""Resolve all outstanding disagreements together, with optional isolated observations."""

from .._prompt import CHECK_EXITS, CHECK_METHOD, CHECK_WORKSPACE, FAILURE_CHECK, VERIFICATION_SCOPE, prompt


REPAIR = prompt(
    "Evaluation Refinement Agent. Reconcile independent judgments and executable checks.",
    """task_instruction and its success_criteria define correctness. workspace is the initial
environment. verifier contains the current checks, helpers and private fixtures. grades covers
all retained solutions, with effective labels, measured results and verifier failure records.
errors identifies disputed items and their legal evidence IDs. false_positive means label FAIL
and verifier PASS. false_negative means label PASS and verifier FAIL. Both are provisional.
submissions supplies the relevant scripts, artifacts, execution evidence and original judgments.
previous_refinements records prior decisions and edits. experiments holds supplemental observations.""",
    f"""Evaluate each submission independently. For every disagreement, examine the specific
claim from the side reporting FAIL. Assess the evidence and read the public requirement
independently of both the judge and the verifier.

{FAILURE_CHECK}

Batch targeted experiments in run, at most one per disputed pair per turn. remaining
counts available experiment turns. Each script runs in a fresh offline /bin/sh -ec in /app
with the handoff overlaid. "$SUBMISSION" holds the untouched submission and "$1" its target
or producer. clear_outputs accepts declared relative paths. An optional reference script
runs separately on pristine inputs. Inspect exit codes and combined output.

If a genuine ambiguity prevents grading, return needs_planning with the affected criterion,
the ambiguity and its impact. Otherwise give one decision per error, explaining the evidence
and any edit in reason and citing the relevant evidence_ids.

For a scoring disagreement, reproduced means at least one public violation is established
(FAIL). Reproducing a permitted behavior does not qualify. Use not_reproduced (PASS)
only when completed verification rules out the alleged violations and supports compliance.
Use unresolved for insufficient evidence and checker_error when a faulty check blocks
verification. A failed experiment or unavailable infrastructure cannot establish compliance.
For a reported checker, contract or review issue, use repair or unresolved.

Act only on a supported verdict. If the effective label is wrong, update that pair
in label_updates and cite execution, replay or a targeted probe beyond the score.
This includes a judge rejecting a compliant solution for an unstated requirement.
If the verifier is wrong, repair the check and remove any extra requirement it imposed.
Never change a label or check merely to force agreement.

Omit verifier_patch when unnecessary. Include only affected checks, leaving checks empty
for a shared-only edit. Replace helpers or fixtures in full only when needed. Preserve
unrelated content. The runner computes overall labels and rescores the entire collection.""",
    "\n\n".join((VERIFICATION_SCOPE, """Never infer correctness from origin, identity, ancestry or similarity. Do not grade by
ID, hash, solution fingerprint, hardcoded answers or expected verdicts. Keep the task,
environment, submissions and original observations fixed. Preserve required checks,
bounds and tolerances. Do not propagate failures across criteria or suppress errors.

For public JSON schemas use the validated output at handoff or call output(result) after
requesting the runtime file from the Worker. The declaring criterion always enforces its
full schema. For independent siblings on the same artifact and phase, use output_scope
criterion when full validation would couple unrelated conditions. The reader still parses
JSON and requires observation. Check every field, type and relation needed by that ID.""",
        CHECK_METHOD, CHECK_WORKSPACE, CHECK_EXITS)),
)
