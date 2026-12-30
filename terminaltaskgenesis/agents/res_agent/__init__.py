"""Research stage. Adapted from NoviScl/AI-Researcher, MIT, Copyright (c) 2024 Chenglei Si.

https://github.com/NoviScl/AI-Researcher/tree/e5dd05a90bcadb436c07283c2f429367c6e525d3/ai_researcher/src
"""

from ...harness.core import save
from ...protocols.schemas import validate
from .grounded_idea_gen import idea_generation, literal_quote, read_proposal
from .lit_review import collect_materials
from .schema import TASK_IDEA

__all__ = ["ResearchAgent", "literal_quote", "read_proposal"]


class ResearchAgent:
    @staticmethod
    def configure(ctx, research, previous_ideas):
        if research is not None:
            ctx.research = research
        if not ctx.sources and min(ctx.research.top_k, ctx.research.max_materials) < 2:
            raise ValueError("Web research needs room for at least two different sites")
        for idea in previous_ideas:
            validate(TASK_IDEA, idea)
            ctx.idea_history.append(idea)

    def run(self, ctx) -> None:
        """Retrieve evidence, generate and deduplicate ideas, then hand off one proposal."""
        materials = collect_materials(ctx)
        ctx.idea = idea_generation(ctx, materials)
        save(ctx.folder / "proposal.json", ctx.idea)
        ctx.event("evidence", **ctx.idea)
