"""Select a real workflow using search observations, never a benchmark task bank."""

from .. import web
from ..core import require, save

SEARCH = """Propose a search for a real workflow or documented failure matching the topic.
Return {"query":"2-5 concrete English keywords","documentation":"optional relevant HTTPS manual URL"}.
Choose a supported documentation host or omit the URL. Change focus after a failed search."""

SELECT = """Derive a challenging, reproducible original terminal task from the evidence.
Use the behavior, invent fresh data and a new scenario. Do not copy a task or its solution.
Return {"task_idea":"original scenario and objective",
"materials":[{"id":"S1","quote":"short exact phrase","fact":"what this supports"}],
"initial_rubric":{"R1":{"criterion":"proposed observable outcome","sources":["S1"]}},
"questions":["open question"]}. Ground each provisional criterion in selected materials.
Identify useful behavior, not a required implementation. Use two sites for web research. Avoid retired ideas.
For an infeasible direction return {"infeasible":"specific missing information"}."""


class ResearchAgent:
    def run(self, ctx):
        if ctx.sources:
            report = {
                "sources": [
                    {
                        "id": f"S{i}",
                        "site": "local",
                        "url": path.name,
                        "text": path.read_text(encoding="utf-8"),
                    }
                    for i, path in enumerate(ctx.sources, 1)
                ]
            }
        else:
            params = ctx.ask(
                "search",
                SEARCH,
                topic=ctx.topic,
                retired=ctx.archived,
                sites=sorted(web.DOC_HOSTS),
                feedback=ctx.repair_reason,
            )
            report = web.search(params["query"], params.get("documentation"))
        save(ctx.folder / "research.json", report)
        items = report["sources"]
        ctx.event(
            "search",
            query=report.get("query"),
            sources=[s["url"] for s in items],
            errors=report.get("errors", {}),
        )
        require(items, "research", "No usable material was retrieved")
        idea = ctx.ask(
            "research",
            SELECT,
            topic=ctx.topic,
            sources=items,
            retired=ctx.archived,
            feedback=ctx.repair_reason,
        )
        require("infeasible" not in idea, "research", idea.get("infeasible"))
        available = {s["id"]: s for s in items}
        selected = {}
        for item in idea["materials"]:
            key = item["id"]
            require(
                key in available and item["fact"].strip(),
                "research",
                f"Unknown source or missing fact for {key}",
            )
            source = available[key]
            quote = item["quote"].strip()
            require(
                quote and quote in source["text"] and len(quote.split()) <= 24,
                "research",
                "Cite a short literal excerpt from the selected source",
            )
            selected[key] = dict(url=source["url"], quote=quote, fact=item["fact"])
        require(
            selected and (ctx.sources or len({available[k]["site"] for k in selected}) >= 2),
            "research",
            "Insufficient independent source material",
        )
        rubric = idea["initial_rubric"]
        require(
            idea["task_idea"].strip() and isinstance(rubric, dict) and rubric,
            "research",
            "Missing idea or initial rubric",
        )
        for key, entry in rubric.items():
            ids = entry["sources"]
            require(
                entry["criterion"].strip() and isinstance(ids, list) and ids and set(ids) <= selected.keys(),
                "research",
                f"Initial criterion {key} needs a description and selected source IDs",
            )
        ctx.idea = dict(
            task_idea=idea["task_idea"],
            materials=selected,
            initial_rubric=rubric,
            questions=idea.get("questions", []),
        )
        save(ctx.folder / "proposal.json", ctx.idea)
        ctx.event("evidence", **ctx.idea)
