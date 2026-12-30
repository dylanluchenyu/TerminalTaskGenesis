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
    """instruction addresses the solver after setup. scope defines what you must create now.
On repair, previous is your prior reply and feedback identifies the problem.""",
    """1. Author every file in scope.files from its initial_state description. These UTF-8
contents become the originals supplied to the solver and the baseline for preservation.
Preserve intentional defects. Put extra starter data only under scope.directories.
Use exact paths relative to /app.
2. Choose a versioned public image with /bin/sh and bash. Use noninteractive POSIX sh
to install missing tools before the runner copies the workspace. Skip unnecessary installs.
3. Use the public invocation, when present, to identify required tools and starter
inputs. In a POSIX sh smoke test exercise those tools and verify the starting data and
expected defects offline in /app without depending on a submitted program. On repair,
return the complete corrected proposal.""",
    """The runner writes fixed content verbatim, including empty files, and creates declared
directories and parents. Omit these from your reply. Use directories only for additional
empty subdirectories. The files collection may be empty when scope.files is empty.
Prepare deliverables or runtime outputs only where initial_state declares a starter.
Never create or require future outputs in smoke.
Keep solutions, hidden tests and answer generation out of the image. Use needs_planning
only when a missing or contradictory requirement prevents constructing the initial state.""",
)
