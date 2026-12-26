"""Select a real workflow using search observations, never a benchmark task bank."""

import re

from .. import web
from ..core import nonempty, require, save
from .prompts import SEARCH, SELECT


def literal_quote(text, quote):
    """Recover only omitted pairs of inline Markdown delimiters in a unique prose excerpt."""
    if quote in text:
        return quote
    if "`" not in text or len(quote.split()) > 24:
        return ""
    plain, needle = text.replace("`", ""), quote.replace("`", "")
    start = plain.find(needle)
    if not needle or start < 0 or plain.find(needle, start + 1) >= 0:
        return ""

    # Use the normalized text only to locate a contiguous slice of the actual source.
    positions = [i for i, char in enumerate(text) if char != "`"]
    left, right = positions[start], positions[start + len(needle) - 1] + 1
    if left and text[left - 1] == "`":
        left -= 1
    if text[right : right + 1] == "`":
        right += 1
    excerpt = text[left:right]
    line = text[:left].rsplit("\n", 1)[-1]
    if "``" in text or "~~~" in text or "\n" in excerpt:
        return ""
    if line.count("`") % 2 or line.startswith(("    ", "\t")):
        return ""

    # Each complete inline term may keep both delimiters or lose both. Everything else is literal.
    pieces = re.split(r"(?<![\w\\`])`(\w+(?: \w+)*(?:\(\))?)`(?![\w`])", excerpt)
    pattern = "".join(
        f"(?:`{re.escape(part)}`|{re.escape(part)})" if i % 2 else re.escape(part)
        for i, part in enumerate(pieces)
    )
    return excerpt if re.fullmatch(pattern, quote) else ""


class ResearchAgent:
    def run(self, ctx) -> None:
        """Read local sources or search for ctx.topic and store the cited proposal in ctx.idea."""
        if ctx.sources:
            sources = []
            for i, path in enumerate(ctx.sources, 1):
                text = path.read_text(encoding="utf-8")
                # Saved web excerpts may carry their original link on a separate first line.
                first = text.partition("\n")[0].strip()
                url = first if re.fullmatch(r"https://[\w.-]+(?:/\S*)?", first) else path.name
                sources.append(dict(id=f"S{i}", site="local", url=url, text=text))
            report = {"sources": sources}
        else:
            params = ctx.ask(
                "search",
                SEARCH,
                topic=ctx.topic,
                retired=ctx.archived,
                sites=sorted(web.DOC_HOSTS),
                feedback=ctx.repair_reason,
            )
            require(
                nonempty(params["query"]) and isinstance(params.get("documentation", ""), str),
                "research",
                "Invalid search query or manual URL",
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
        require(
            isinstance(idea["materials"], list)
            and isinstance(idea.get("questions", []), list)
            and all(nonempty(q) for q in idea.get("questions", [])),
            "research",
            "Invalid materials or questions",
        )
        for item in idea["materials"]:
            key = item["id"]
            require(
                key in available and nonempty(item["fact"]) and nonempty(item["quote"]),
                "research",
                f"Unknown source or missing fact for {key}",
            )
            source = available[key]
            quote = literal_quote(source["text"], item["quote"].strip())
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
            nonempty(idea["task_idea"]) and isinstance(rubric, dict) and rubric,
            "research",
            "Missing idea or initial rubric",
        )
        for key, entry in rubric.items():
            ids = entry["sources"]
            require(
                nonempty(key)
                and nonempty(entry["criterion"])
                and isinstance(ids, list)
                and ids
                and set(ids) <= selected.keys(),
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
