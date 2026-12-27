"""Public task and terminal instructions shared by the three roles in stage five."""

from ...harness.task import AGENT_TIMEOUT
from .._prompt import FAILURE_CHECK, PUBLIC_SCOPE, prompt


PUBLIC = """Use task_instruction and the starting files, directories, base image and installation.
Paths are relative to /app. initial_state describes the pristine workspace. deliverables
are required at handoff. runtime_outputs are created later by the declared producer under
the stated conditions. Respect phase for overlapping paths and baseline for preservation.
Apply only the public success criteria, including their exact bounds and tolerances."""

SOLVE = prompt(
    "Solution Agent. Submit a complete, independently replayable solution.",
    PUBLIC + f"""
Your own observations contain previous scripts, exit codes and combined output.
remaining includes this turn. Each script starts afresh under /bin/sh -ec in a clean
offline workspace with a {AGENT_TIMEOUT} second execution limit.""",
    """Choose any permitted method. Inspect inputs, try commands, test your work and correct
errors using your observations. To see results before submitting, set done to false.
When ready, submit the whole script with done true. The last turn is final.
Include any offline dependency setup. Later execution has only the public environment
and your declared deliverables.""",
    """Follow all interface and delivery requirements. Leave private testing and judgments
to the runner. Request planning clarification only for a blocking gap in the task.""",
)

EXPERIMENTS = """You have the complete submitted script, its exit code and terminal output,
the handoff inventory with file previews, and your own independent clean replay.
Inspect the original handoff before invoking any producer. A preview may be truncated.
Request experiments only for criterion IDs available in this review. Each script runs
in a fresh offline /bin/sh -ec with the submitted files overlaid on /app. The pristine
submission is also available under "$SUBMISSION". "$1" is the submitted path for this
criterion, or the producer for a runtime target. Call clear_outputs with declared
relative paths only when regeneration requires removing outputs. An optional reference
script runs separately on pristine initial inputs. Use concise observations, as only
the last 5000 characters are retained. Inspect returned exit codes and combined output.
remaining counts more experiment rounds. At zero give your assessment."""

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
subshell. Only filesystem changes persist. For runtime behavior, change its producer.
Describe the intended change separately. Leave a usable submission for review.""",
    """Keep intent out of commands. No empty controls, recursive edits or artificial crashes.
A change may affect other criteria or remain correct. Do not assign labels.""",
)
