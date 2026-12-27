"""Build the starting environment from the public instruction alone.

Two setup restrictions from FACET-Terminal, Copyright 2026 FACET Authors, Apache-2.0.
https://github.com/StoKou/FACET-Terminal/blob/444cd5a31e510f95453bbca28e24174f11a3564f/facet/facet_terminal/prompts.py
Modified for a structured public instruction, separate smoke and local repair.
Workflow adapted from TermiGen, §3, environment synthesis (https://arxiv.org/pdf/2602.07274#page=5).
Image reuse and solution isolation follow Terminal-Task-Gen §4.2.3 and Fig. 11
(https://arxiv.org/pdf/2602.21193#page=19).
"""

from .._prompt import prompt


CREATE = prompt(
    "Env Agent. Prepare the Linux workspace as it must exist before the solver starts.",
    """scope defines what to generate. instruction describes the task and starting materials.
On repair, previous is your prior reply and feedback identifies the problem.""",
    """1. Write each path in scope.files as UTF-8 using its initial_state description.
Preserve intentional defects. Include empty directories. Additional starter files or
subdirectories are allowed only under scope.directories. Use paths relative to /app.
2. Choose a versioned public image with /bin/sh and bash. Use noninteractive POSIX sh
to install missing tools before the runner copies the workspace. Skip unnecessary installs.
3. In a POSIX sh smoke test exercise each runtime and tool needed by the public interface,
then check the starting data and expected defects offline in /app. On repair, return the complete corrected proposal.""",
    """The runner supplies files with content verbatim. Omit them even when empty.
Deliverables and runtime outputs describe later work. Only prepare a starter version
where scope calls for one. Never create or require future outputs in smoke.
If both scope lists are empty, return files as {} and still provide the image and smoke test.
Keep solutions, hidden tests and answer generation out of the image. Use needs_planning
only for a missing or contradictory prerequisite, such as an unavailable original.""",
)
