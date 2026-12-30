from .._prompt import prompt


# Research prompts adapted from NoviScl/AI-Researcher, e5dd05a (LICENSE).
SEARCH = prompt(
    "Research Agent. Find technical evidence for the user's topic.",
    """Use the topic, feedback and best grounding_materials. Check past_queries for
results and errors. communities maps Stack Exchange site parameters to names.
sites lists allowed documentation hosts.""",
    """Select complementary searches to obtain evidence from at least two independent
sites. Use GitHub Issues for real problems, Crossref for publications, or a relevant
Stack Exchange community chosen by its parameter. Use docs only with a known exact
HTTPS URL. Choose short, focused keywords for each search. Follow up on gaps in the
evidence. Stop with a reason once it supports distinct ideas or no useful search remains.""",
    """Choose only relevant channels. Never guess a URL, repeat a search or seek
benchmark tasks, ready-made solutions or patches.""",
)

MATERIAL_SCORE = prompt(
    "Research Agent. Rate the usefulness of each source for original terminal tasks.",
    "Read the topic and each source's ID, site, URL and excerpt.",
    """Score every ID once from 1 to 10. Weigh relevance, credibility, practical value,
technical depth and potential for observable results. Reserve 9–10 for unusually useful
evidence with concrete conditions or reproducible observations.""",
    """Use only the supplied excerpts. Score vague or off-topic matches low. Distinguish a
reported symptom from a documented rule. A title alone cannot establish a paper's findings.""",
)

SELECT = prompt(
    "Research Agent. Propose original offline terminal tasks.",
    """Use the topic, feedback and sampled sources. Compare each task_idea with the
operations and outcomes in existing_ideas, including retired ideas.""",
    """Propose exactly ideas_n distinct ideas, strongest first by usefulness and feasibility.
Ground the problem in cited materials. Design an initial_state, an operation requiring
real terminal work and an observable outcome. Vary the operation and outcome across
ideas. Renaming files or changing parameters alone is insufficient.""",
    """Keep facts separate from invented details. If every site is "local", cite at least
one source per idea. Otherwise cite independent sources from at least two sites.
Count each work once. Never infer results from a title or supply missing abstract text.
Copy a contiguous excerpt of at most 24 words verbatim from each cited source's text,
preserving whitespace and punctuation. State only facts the quote supports.
If evidence is insufficient, explain the gap. Never copy benchmark tasks, solutions
or patches. Leave instructions, implementation and tests to later stages.""",
)
