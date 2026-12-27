from .._prompt import prompt


# Research prompts adapted from NoviScl/AI-Researcher, e5dd05a (LICENSE).
SEARCH = prompt(
    "Research Agent. Find technical evidence for the user's topic.",
    """Read the topic, feedback and highest-scoring grounding_materials. Check past_queries
for prior searches, manuals, source counts and errors. The sites list names allowed manual hosts.""",
    """Choose a concise query that addresses a missing fact, unexplained symptom or missing
source. The runner searches GitHub Issues and Stack Overflow. For documented behavior,
include a manual only when you know its exact HTTPS URL. Seek a second site if needed.
Stop and explain why once the evidence supports distinct ideas or no useful query remains.""",
    "Stay on topic. Never guess a URL, repeat a search or seek benchmark tasks or ready-made solutions.",
)

MATERIAL_SCORE = prompt(
    "Research Agent. Rate the usefulness of each source for original terminal tasks.",
    "Read the topic and each source's ID, site, URL and excerpt.",
    """Score every ID once from 1 to 10. Weigh relevance, credibility, practical value,
technical depth and potential for observable results. Reserve 9–10 for unusually useful
evidence with concrete conditions or reproducible observations.""",
    """Use only the supplied excerpts. Score vague or off-topic matches low. Distinguish a
reported symptom from a documented rule.""",
)

SELECT = prompt(
    "Research Agent. Propose original offline terminal tasks.",
    """Use the topic, feedback and sampled sources. Review existing_ideas for previous
and retired proposals.""",
    """Propose exactly ideas_n distinct ideas, strongest first by usefulness and feasibility.
Ground each problem in source facts. Invent a starting state, an operation requiring
real terminal work and an observable outcome. Vary the operation and outcome across
ideas and prior proposals. Renaming files or changing parameters alone is insufficient.""",
    """Keep facts separate from invented details. If every site is "local", cite at least
one source per idea. Otherwise cite at least two distinct sites per idea. Use each ID
only once per idea. Copy a contiguous excerpt of at most 24 words verbatim from that
source's text, preserving whitespace and punctuation. State only facts the quote supports.
If evidence is insufficient, explain the gap. Never copy benchmark tasks, solutions
or patches. Leave instructions, implementation and tests to later stages.""",
)
