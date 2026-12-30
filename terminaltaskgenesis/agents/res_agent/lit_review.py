"""Multi-round technical review, ported from lit_review.py and lit_review_tools.py."""

import re
from collections import Counter
from hashlib import sha256

from . import web
from ...harness.core import Problem, nonempty, require, save
from .prompts import MATERIAL_SCORE, SEARCH


def next_query(ctx, communities):
    return ctx.ask(
        "search", SEARCH, topic=ctx.topic, grounding_materials=ranked(ctx.material_bank)[:ctx.research.top_k],
        past_queries=list(ctx.queries), sites=sorted(web.DOC_HOSTS), feedback=ctx.repair_reason,
        communities={key: item["name"] for key, item in communities.items()},
    )


def search_key(item):
    if item["channel"] == "docs":
        return item["channel"], item["url"]
    try:
        query = web.normalize_query(item["query"])
    except ValueError:
        # The search runner records invalid queries without dropping the other requests.
        query = item["query"]
    return item["channel"], item.get("site"), query.casefold()


def dedup_material_bank(sorted_material_bank):
    """Keep the first record per work, independent of the route used to find it."""
    kept, seen = [], set()
    for item in sorted_material_bank:
        keys = {("url", item["url"].strip()), ("text", item["text"])}
        if item.get("doi"):
            keys.add(("doi", item["doi"].casefold()))
        if item.get("channel") in ("github", "stackexchange", "crossref") and item.get("title"):
            keys.add(("title", item["site"], "".join(item["title"].casefold().split())))
        if not seen.intersection(keys):
            kept.append(item)
            seen.update(keys)
    return kept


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
        seen = {search_key(item) for q in all_queries for item in q["searches"]}
        communities = {}
        if not ctx.sources and len(bank) < cfg.max_materials:
            try:
                communities = web.communities()
            except (OSError, ValueError, KeyError, TypeError) as exc:
                ctx.event("search_catalog_error", channel="stackexchange", error=str(exc))
        for _ in range(cfg.max_rounds):
            if len(bank) >= cfg.max_materials:
                reason = "material_limit"
                break
            if ctx.sources:
                report = {"sources": local_materials(ctx.sources)}
            else:
                request = next_query(ctx, communities)
                if "stop" in request:
                    reason = request["stop"]
                    break
                searches = []
                for item in request["searches"]:
                    key = search_key(item)
                    if key not in seen:
                        seen.add(key)
                        searches.append(item)
                if not searches:
                    reason = "duplicate_query"
                    break
                report = web.search(searches, communities)
                observation = dict(
                    searches=searches, retrieved=report.get("retrieved"),
                    requests=report.get("requests", {}), errors=report.get("errors", {}),
                    counts=dict(Counter(m["site"] for m in report["sources"])), new_ids=[],
                )
                all_queries.append(observation)
                ctx.event(
                    "search", searches=searches,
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
        ))
        ctx.event("retrieval_stop", reason=reason, size=len(bank))
    require(sorted_data, "research", "No usable material was retrieved")
    return sorted_data
