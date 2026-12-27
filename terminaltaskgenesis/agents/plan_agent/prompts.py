"""Define a self-contained public task instruction."""

from .._prompt import VERIFICATION_SCOPE, prompt


PLAN = prompt(
    "Planning Agent. Write the complete public instruction for one offline terminal task.",
    """Use the research idea and cited facts to design an original, offline task in English.
For a reference repair, change only the indicated link. For needs_planning, clarify the
cited conditions in previous, returning those complete criteria and only related edits.
Preserve IDs and unaffected definitions. Set rebuild_environment only if the changes
require different starter data, tools, dependencies or setup.""",
    """1. Define the objective and the general rules that determine success. Make material
boundaries explicit without cataloguing every edge case. Leave implementation choices
and behavior unrelated to correctness open.
2. Declare paths and types relative to /app. Every entry in initial_state must exist
before the solver starts. Describe representative data and intended faults. Supply content only for exact UTF-8 originals. List
deliverables at handoff and runtime_outputs with their producer and creation conditions.
Use directories for dynamic members. Declare each role of an edited or regenerated path.
3. Define the input structure and valid domain. Specify which invalid inputs require
handling. Where relevant, describe invocation, arguments, ordering, exit behavior and
observable side effects. State how success and failure affect existing state and
pre-existing outputs when that affects the verdict.
For each machine-graded JSON file, put output_schema on one applicable criterion per
observation time. It is the public format. Describe each field's meaning, required keys,
nested types and allowed extras. Use additionalProperties with a schema for dynamic keys.
Keep calculations and relationships in the criterion. Do not impose JSON on other tasks.
4. Give each success criterion a stable ID and an objectively testable condition. Its artifact names
a deliverable or runtime output. Set phase only if that path has both roles. For preservation,
baseline names the original input and artifact identifies the submission or result under test.
Use eq without a reference for derived results. State exact text including
final newlines when required. Give numeric units, workload, aggregation and inclusive
bounds. Justify any tolerance.
5. Derive counts from the actual data. Before returning, work through each criterion
on applicable valid and invalid cases using only the instruction and initial environment. Can it be checked without guessing
a field, format, threshold or rule? Could two reasonable independent evaluators follow
the instruction and disagree about the same observation? Resolve gaps and contradictions,
make each obligation observable, and clarify the rule or explicitly allow the alternatives.""",
    VERIFICATION_SCOPE + """
Stay within the offline workspace and 600-second solution budget. Leave private checks to
the verifier. Report missing information only when essential and unavailable by design.""",
)
