"""Multi-round technical review, ported from lit_review.py and lit_review_tools.py."""

import re
from collections import Counter
from hashlib import sha256

from . import web
from ...harness.core import Problem, nonempty, require, save
from .prompts import MATERIAL_SCORE, SEARCH


def initial_search(topic_description):
    """The upstream topic mode uses the topic itself to seed the bank."""
    return {"query": web.normalize_query(topic_description.lower().strip())}


def next_query(ctx, grounding_materials, past_queries):
    return ctx.ask(
        "search", SEARCH, topic=ctx.topic, grounding_materials=grounding_materials,
        past_queries=list(past_queries), sites=sorted(web.DOC_HOSTS), feedback=ctx.repair_reason,
    )


def dedup_material_bank(sorted_material_bank):
    """Keep each distinct record once. Documentation titles are hostnames."""
    idx_to_remove = set()
    for i in reversed(range(len(sorted_material_bank))):
        for j in range(i):
            a, b = sorted_material_bank[i], sorted_material_bank[j]
            if a["url"].strip() == b["url"].strip() or a["text"] == b["text"]:
                idx_to_remove.add(i)
                break
            if a["site"] == b["site"] and a["site"] in ("github", "stackoverflow") and a.get("title"):
                if "".join(a["title"].lower().split()) == "".join(b.get("title", "").lower().split()):
                    idx_to_remove.add(i)
                    break
    return [material for i, material in enumerate(sorted_material_bank) if i not in idx_to_remove]


def local_materials(paths):
    """Read supplied excerpts without contacting their original sites."""
    records = []
    for path in paths:
        text = path.read_text(encoding="utf-8")
        first = text.partition("\n")[0].strip()
        url = first if re.fullmatch(r"https://[\w.-]+(?:/\S*)?", first) else path.name
        require(not web.benchmark_source(url), "research", "Choose sources outside benchmark collections")
        records.append(dict(site="local", url=url, text=text, sha256=sha256(text.encode()).hexdigest()))
    return records


def ranked(bank):
    return sorted(bank.values(), key=lambda x: x.get("score", 0), reverse=True)


def score_new(ctx):
    # Keep the bank intact when scoring fails. A retry only scores pending IDs.
    fresh = [m for m in ctx.material_bank.values() if "score" not in m]
    if fresh:
        scores = ctx.ask("material_score", MATERIAL_SCORE, topic=ctx.topic, sources=fresh)["scores"]
        for key, value in scores.items():
            ctx.material_bank[key]["score"] = value
        ctx.event("material_scores", scores=scores)


def collect_materials(ctx):
    """Expand a per-run bank, carrying observations and scores across pipeline retries."""
    cfg = ctx.research
    bank, all_queries = ctx.material_bank, ctx.queries
    reason = "round_limit"
    try:
        score_new(ctx)
        for _ in range(cfg.max_rounds):
            if len(bank) >= cfg.max_materials:
                reason = "material_limit"
                break
            if ctx.sources:
                report = {"sources": local_materials(ctx.sources)}
            else:
                if not all_queries:
                    request = initial_search(ctx.topic)
                else:
                    grounding_materials = ranked(bank)[:cfg.top_k]
                    request = next_query(ctx, grounding_materials, all_queries)
                if "stop" in request:
                    reason = request["stop"]
                    break
                query = web.normalize_query(request["query"])
                manual = request.get("documentation", "").strip()
                previous = {q["query"].casefold() for q in all_queries}
                if manual and manual in {q["documentation"] for q in all_queries}:
                    manual = ""
                if query.casefold() in previous:
                    if not manual:
                        reason = "duplicate_query"
                        break
                    report = web.search(query, manual, manual_only=True)
                else:
                    report = web.search(query, manual)
                observation = dict(
                    query=query, documentation=manual, retrieved=report.get("retrieved"),
                    requests=report.get("requests", {}), errors=report.get("errors", {}),
                    counts=dict(Counter(m["site"] for m in report["sources"])), new_ids=[],
                )
                all_queries.append(observation)
                ctx.event(
                    "search", query=query, documentation=manual,
                    sources=[s["url"] for s in report["sources"]], errors=observation["errors"],
                )

            # The APIs restart their numbering each round. Assign stable bank IDs before scoring.
            incoming = [dict(m) for m in report["sources"] if nonempty(m["text"])]
            distinct = dedup_material_bank([*bank.values(), *incoming])
            fresh = distinct[len(bank):]
            # Keep a slot for a second site even when the first API fills a small budget.
            if not ctx.sources and distinct:
                site = distinct[0]["site"]
                other = next((m for m in fresh if m["site"] != site), None)
                if other and not any(m["site"] != site for m in bank.values()):
                    fresh.remove(other)
                    fresh.insert(0 if bank else 1, other)
                if not any(m["site"] != site for m in distinct):
                    fresh = fresh[:cfg.max_materials - len(bank) - 1]
            fresh = fresh[:cfg.max_materials - len(bank)]
            for i, material in enumerate(fresh, len(bank) + 1):
                material["id"] = f"S{i}"
            bank.update({material["id"]: material for material in fresh})
            if not ctx.sources:
                observation["new_ids"] = [m["id"] for m in fresh]
            score_new(ctx)
            if ctx.sources:
                reason = "local_sources"
                break
            if len(bank) >= cfg.max_materials:
                reason = "material_limit"
                break
    except (Problem, ValueError, LookupError, TypeError, RuntimeError, OSError) as exc:
        reason = str(exc)
        raise
    finally:
        sorted_data = ranked(bank)
        save(ctx.folder / "research.json", dict(
            queries=all_queries, sources=sorted_data, stop_reason=reason,
            query=all_queries[-1]["query"] if all_queries else None,
        ))
        ctx.event("retrieval_stop", reason=reason, size=len(bank))
    require(sorted_data, "research", "No usable material was retrieved")
    return sorted_data
