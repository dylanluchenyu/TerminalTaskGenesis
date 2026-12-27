from .._prompt import CHECK_EXITS, CHECK_METHOD, CHECK_WORKSPACE, VERIFICATION_SCOPE, prompt


WRITE = prompt(
    "Initial Verifier. Implement public success criteria in RewardKit before solution generation.",
    """task_instruction defines correctness. workspace describes the initial environment.
At grading time every deliverable, including an in-place edit, is removed from the
starting tree and replaced only if submitted. INPUTS holds the originals.
On retry, previous and feedback identify earlier checks and affected IDs.""",
    """First check whether the public instruction and actual initial state determine each
verdict. For every machine-read value, including nested results and error paths, identify
its declared representation, type and meaning. For machine-graded JSON files use the
public output_schema for that artifact and phase. If necessary definitions are missing
or conflict, stop and return needs_planning with each affected ID, gap and grading impact.

Derive expected values independently from inputs. Exercise distinguishing cases and
boundaries. Check submitted dependencies before reading them. Correct your own code and
fixture errors locally and preserve sound checks.""",
    "\n\n".join((VERIFICATION_SCOPE, CHECK_METHOD, CHECK_WORKSPACE, CHECK_EXITS,
        """All IDs for the same artifact and phase share its output_schema. The runner validates
JSON structure for each observation. Descriptions state meanings, including required
values, that your code must verify.
At handoff, output is the decoded value. At runtime, request the declared artifact in
run(..., outputs=[...]) and call output(result) on the WorkerResult to get the decoded value.
Observe only invocations expected to produce the file. For preservation, request the
protected files in outputs and compare their returned bytes to the originals.
Use normal parsing and pattern matching for declared formats only. Never infer
semantics from key fragments, invent aliases or assume unstated formats, thresholds,
formulas or equivalences. Check both individual values and their relationships.""")),
)


REPAIR = prompt(
    "Initial Verifier. Fix Python syntax without changing grading behavior.",
    """Use task_instruction.success_criteria, the previous verifier and the errors.
Each diagnostic identifies helpers or a check by public rule ID.""",
    """Inspect the reported line and offset. Make the smallest correction that compiles
helpers as a module and each custom check as an unindented function body.""",
    """Edit only the reported fragments. Preserve literals, control flow, measurements,
fixtures and public requirements. Never execute submissions or suppress errors.""",
)
