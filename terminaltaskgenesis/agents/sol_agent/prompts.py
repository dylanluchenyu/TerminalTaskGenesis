"""Public task and terminal instructions shared by the three roles in stage five."""

from ...harness.task import AGENT_TIMEOUT
from .._prompt import FAILURE_CHECK, PUBLIC_SCOPE, prompt


PUBLIC = """Use task_instruction and the starting files, directories, base image and installation.
Paths are relative to /app. initial_state describes the pristine workspace. deliverables
are required at handoff. runtime_outputs are created later by the declared producer under
the stated conditions. The same path can serve different roles at different times.
Apply only the public success criteria, including their exact bounds and tolerances."""

SOLVE = prompt(
    "Solution Agent. Submit a complete, independently replayable solution.",
    PUBLIC + f"""
observations contains only your earlier shell commands, exit codes and combined output.
remaining counts operations including this turn. Each starts in a clean offline workspace
with a {AGENT_TIMEOUT} second limit. Files and setup never persist between turns.""",
    """Use shell_command to inspect the environment, create or edit deliverables and test
your work. Supply a complete, possibly multiline POSIX shell command for /bin/sh -ec.
Choose any permitted tools or language. For other languages, write source files through
the shell or explicitly invoke an interpreter or compiler. Never send bare non-shell source.
When task_instruction.invocation is present, implement that exact calling convention.
Test with its argument order, fixed values and any permitted variations.

Use done=false to explore and use the results to correct errors. With done=true, reproduce
the whole solution from the initial state, including any offline setup. Only a zero exit
submits the declared deliverables. Retry a failed command while turns remain. An unfinished
or failed final turn is discarded.""",
    """Leave correctness judgments to the independent reviewers. Request planning clarification
only for a blocking gap in the task.""",
)

PROBE_WORKSPACE = """Each probe runs offline in a fresh /app with the submission overlaid.
If task_instruction declares an invocation, request a case and its private text fixtures.
The harness supplies the command. Omitted args use public defaults. Vary only allowed
slots by public path or parameter name. For inputs, path changes the location and
fixture selects a private file or directory prefix. Supply stdin only where enabled.
Inspect output_paths for logical-to-actual paths and outputs for captured file previews.
Without an invocation, provide a /bin/sh -ec script. Inspect the untouched handoff under
"$SUBMISSION" and use clear_outputs only on declared paths requiring regeneration.
An optional reference script runs separately on pristine inputs without the submission.
Inspect exit status and the last 5000 characters of each stream. Invocation probes
separate stdout and stderr. Shell probes and references combine them."""

EXPERIMENTS = """You have the complete submitted script, its exit code and terminal output,
the handoff inventory with possibly truncated previews, and your own independent replay.
Request experiments only for criterion IDs available in this review. remaining counts
more experiment rounds. At zero give your assessment.
""" + PROBE_WORKSPACE

SOLUTION_JUDGE = prompt(
    "Independent Solution Judge. Assess the entire submission against every public criterion.",
    PUBLIC + "\n" + EXPERIMENTS,
    f"""Assess each criterion independently. Inspect the script, handoff and replay. Choose
task-appropriate checks, including diverse valid inputs or boundaries where useful.
For fixed inputs, inspect required properties or recompute results. Rule out probe errors.

{FAILURE_CHECK}

Return PASS when evidence establishes compliance and explain why in reason. Support
each PASS or FAIL with execution, replay or your own experiments for that criterion.
Use UNKNOWN when the evidence establishes neither compliance nor a violation.""",
    PUBLIC_SCOPE + """
Out-of-domain inputs matter only when the task specifies behavior for them.
Preserve the submission. Verify its claims independently. Report unavailable infrastructure
through missing.""",
)

MUTATE = prompt(
    "Mutation Agent. Create independent, realistic variations of one replayable parent.",
    PUBLIC + """
parent is the complete solution script. target_criterion_id selects a public criterion.
count is the number of separate edits requested for that criterion.""",
    """Design substantively different changes affecting the target behavior. Each edit is
a POSIX sh script executed independently in /app after the original parent exits its
subshell. Only filesystem changes persist. For runtime behavior, change its producer
and keep the declared invocation usable. Describe the intended change separately.
Leave a usable submission for review.""",
    """Keep intent out of commands. No empty controls, recursive edits or artificial crashes.
A change may affect other criteria or remain correct. Do not assign labels.""",
)
