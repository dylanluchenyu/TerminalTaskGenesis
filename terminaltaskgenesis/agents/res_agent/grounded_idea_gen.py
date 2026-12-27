"""Port of grounded_idea_gen.py, with the original TerminalTaskGenesis citation checks."""

import json
import random

from ...harness.core import Problem, nonempty, require, save
from ...protocols.schemas import InvalidResponse
from .prompts import SELECT
from . import dedup_ideas


def literal_quote(text, quote):
    """Return only an exact, contiguous citation of at most 24 words."""
    return quote if 1 <= len(quote.split()) <= 24 and quote in text else ""


def read_proposal(path):
    """Reuse a recorded Research handoff with its original source excerpts."""
    idea = json.loads(path.read_text(encoding="utf-8"))
    bank = json.loads(path.with_name("research.json").read_text(encoding="utf-8"))
    materials = idea.get("materials") if isinstance(idea, dict) else None
    if not (isinstance(materials, dict) and materials and set(idea) == {"materials", "task_idea"}
            and nonempty(idea["task_idea"])):
        raise ValueError("Expected a Research proposal with a task idea and cited materials")
    sources = {m["id"]: m for m in bank["sources"]}
    sites = set()
    for key, item in materials.items():
        source = sources.get(key)
        if not (source and isinstance(item, dict) and set(item) == {"url", "quote", "fact"}
                and item["url"] == source["url"] and nonempty(item["fact"])
                and nonempty(item["quote"])
                and literal_quote(source["text"], item["quote"])):
            raise ValueError(f"Unverified material {key} in the saved proposal")
        sites.add(source["site"])
    if sites != {"local"} and len(sites) < 2:
        raise ValueError("Expected citations from two sites")
    return idea


def sample_materials(material_bank, grounding_k):
    """Upstream top-2K shuffle, keeping the best anchor and required source diversity."""
    top_materials = material_bank[:int(grounding_k * 2)]
    random.shuffle(top_materials)
    grounding_materials = top_materials[:grounding_k]
    if material_bank[0] not in grounding_materials:
        grounding_materials[-1] = material_bank[0]
    if len({s["site"] for s in grounding_materials}) == 1:
        other = next((s for s in material_bank if s["site"] != material_bank[0]["site"]), None)
        if other and grounding_k > 1:
            replace = 0 if grounding_materials[0] != material_bank[0] else -1
            grounding_materials[replace] = other
    return grounding_materials


def proposal(raw, available, local):
    """Resolve citations against the sampled records. Never take a URL from the model."""
    selected = {}
    for item in raw["materials"]:
        key = item["id"]
        require(key not in selected, "research", f"Duplicate source {key}")
        source = available[key]
        quote = literal_quote(source["text"], item["quote"])
        require(quote, "research", f"Cite a short literal excerpt from the selected source {key}")
        selected[key] = dict(url=source["url"], quote=quote, fact=item["fact"])
    require(local or len({available[k]["site"] for k in selected}) >= 2,
            "research", "Insufficient independent source material")
    return dict(materials=selected, task_idea=dedup_ideas.concatenate_idea(raw))


def remember_ideas(ctx, ideas):
    """Retain identifiable candidates even when a citation fails schema validation."""
    if not isinstance(ideas, list):
        return
    for raw in ideas:
        if isinstance(raw, dict) and all(nonempty(raw.get(k)) for k in ("problem", "initial_state", "operation", "outcome")):
            ctx.idea_history.append(dedup_ideas.concatenate_idea(raw))


def idea_generation(ctx, material_bank):
    """Generate one batch, record all candidates, and hand off only the strongest novel idea."""
    cfg = ctx.research
    sources = sample_materials(material_bank, cfg.top_k)
    available = {s["id"]: s for s in sources}
    require(ctx.sources or len({s["site"] for s in sources}) >= 2, "research",
            "Need two independent web sites. Expand retrieval beyond the current site.")
    existing = list(ctx.idea_history)
    for record in ctx.archived:
        idea = record["idea"]
        text = idea.get("task_idea") if isinstance(idea, dict) else idea
        if text and text not in existing:
            existing.append(text)
    ctx.event("grounding", ids=list(available), previous=len(existing), requested=cfg.ideas_n)
    try:
        reply = ctx.ask(
            "research", SELECT, topic=ctx.topic, sources=sources, ideas_n=cfg.ideas_n,
            existing_ideas=existing, feedback=ctx.repair_reason,
        )
    except InvalidResponse as exc:
        if isinstance(exc.value, dict):
            remember_ideas(ctx, exc.value.get("ideas"))
        raise
    require("infeasible" not in reply, "research", reply.get("infeasible"))
    ideas = reply["ideas"]
    records = dict(grounding=list(available), history=existing, ideas=ideas, rejected={})
    path = ctx.folder / "ideas.json"
    save(path, records)
    candidates = {}
    for i, raw in enumerate(ideas):
        try:
            candidates[i] = proposal(raw, available, bool(ctx.sources))
        except Problem as exc:
            records["rejected"][str(i)] = str(exc)
            ctx.event("invalid_idea", index=i, reason=str(exc))
    remember_ideas(ctx, ideas)
    save(path, records)
    if not candidates:
        raise Problem("research", "No grounded proposal. " + next(iter(records["rejected"].values())))

    def strength(i):
        ids = candidates[i]["materials"]
        return sum(available[k]["score"] for k in ids) / len(ids)

    ranked = sorted(candidates, key=strength, reverse=True)
    texts = [candidates[i]["task_idea"] for i in ranked]
    keep, matrix, threshold = dedup_ideas.deduplicate(ctx, existing, texts)
    retained = [ranked[i] for i in keep]
    records.update(order=ranked, similarity=matrix, threshold=threshold, retained=retained,
                   selected=retained[0] if retained else None)
    save(path, records)
    ctx.event("deduplication", order=ranked, retained=retained, threshold=threshold)
    require(retained, "research", "All candidates duplicate previous ideas. Change the operation or result.")
    return candidates[retained[0]]
