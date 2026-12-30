"""Search public problem reports, documentation and literature, retaining only traceable evidence."""

from datetime import datetime, timezone
from hashlib import sha256
from html import unescape
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import tempfile
import time
from urllib import parse, request


def benchmark_source(text):
    # Keep the search focused on real reports, not existing task collections.
    return re.search(r"bench(?:mark)?s?\b|基准测试|评测集", text, re.I)


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch(url):
    # Only the fixed HTTPS endpoints built below are reachable. Never follow page links.
    req = request.Request(
        url, headers={"User-Agent": "TerminalTaskGenesis/0.2 Research", "Accept-Encoding": "identity"}
    )
    try:
        with request.build_opener(NoRedirect).open(req, timeout=10) as r:
            body = r.read(2_000_001)
    except HTTPException as exc:
        raise OSError(str(exc)) from exc
    if len(body) > 2_000_000:
        raise ValueError("Response too large")
    return body.decode("utf-8")


def plain(raw):
    raw = re.sub(r"(?is)<(pre|script|style)\b[^>]*>.*?</\1>|\x60{3}.*?\x60{3}", " ", raw)
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", raw)).split())


def communities():
    """Cache the Stack Exchange directory across runs for at least one day."""
    cache = Path(tempfile.gettempdir()) / f"terminaltaskgenesis-sites-{os.getuid()}.json"
    cached = {}
    try:
        cached = json.loads(cache.read_text(encoding="utf-8"))
        if cached and time.time() - cache.stat().st_mtime < 86400:
            return cached
    except (OSError, ValueError):
        pass

    sites = {}
    page = 1
    try:
        while True:
            # /sites permits an unbounded pagesize, normally just one request.
            data = json.loads(fetch(f"https://api.stackexchange.com/2.3/sites?pagesize=1000&page={page}"))
            for site in data["items"]:
                sites[site["api_site_parameter"]] = {
                    "name": unescape(site["name"]), "site_url": site["site_url"]
                }
            if not data["has_more"]:
                break
            if "backoff" in data:
                time.sleep(data["backoff"])
            page += 1
    except (OSError, ValueError, KeyError, TypeError):
        if cached:
            return cached
        raise
    with tempfile.NamedTemporaryFile(mode="w", dir=cache.parent, delete=False, encoding="utf-8") as f:
        json.dump(sites, f)
    Path(f.name).replace(cache)
    return sites


def read_site(site, url, terms, site_url=None):
    if site == "docs":
        location = parse.urlsplit(url)
        if location.scheme != "https" or location.netloc not in DOC_HOSTS:
            raise ValueError("Unsupported documentation URL")
        raw = fetch(url)
        chunks = [plain(x) for x in re.findall(r"<p\b[^>]*>(.*?)</p>", raw, re.I | re.S)]
        # Some manuals put their prose in preformatted paragraphs and only the footer in <p>.
        for block in re.findall(r"<pre\b[^>]*>(.*?)</pre>", raw, re.I | re.S):
            if not re.search(r"<code\b", block, re.I):
                chunks.extend(plain(x) for x in re.split(r"\n\s*\n", block))
        chunks = [x for x in chunks if len(x) > 35]
        page = location.path.rsplit("/", 1)[-1].lower()
        keywords = set(terms) - set(re.findall(r"\w+", page)) or terms
        chunks.sort(key=lambda s: -sum(t in s.lower() for t in keywords))
        if chunks:
            yield url, location.hostname, " ".join(chunks[:6])
        return
    for row in json.loads(fetch(url))["items"]:
        if site == "stackexchange":
            link = f"{site_url.rstrip('/')}/questions/{int(row['question_id'])}"
        else:
            link = row["html_url"]
            if not re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+/issues/\d+", link):
                continue
        yield link, plain(row["title"]), plain(row.get("body") or "")


DOC_HOSTS = {
    "docs.python.org",
    "www.postgresql.org",
    "sqlite.org",
    "www.sqlite.org",
    "developer.mozilla.org",
    "www.gnu.org",
    "git-scm.com",
    "www.rfc-editor.org",
    "docs.docker.com",
    "kubernetes.io",
    "man7.org",
    "nodejs.org",
}


def normalize_query(query):
    query = " ".join(re.findall(r"[\w#+.-]+", query))[:100]
    if benchmark_source(query):
        raise ValueError("Choose a workflow to research, not a benchmark")
    if not query:
        raise ValueError("Empty search query")
    return query


def search_url(item, query, communities):
    channel = item["channel"]
    if channel == "github":
        return "https://api.github.com/search/issues?" + parse.urlencode(dict(q="is:issue " + query, per_page=5))
    if channel == "stackexchange":
        if item["site"] not in communities:
            raise ValueError(f"Unknown Stack Exchange site: {item['site']}")
        return "https://api.stackexchange.com/2.3/search/advanced?" + parse.urlencode(
            dict(site=item["site"], pagesize=5, filter="withbody", q=query)
        )
    if channel == "docs":
        return item["url"]
    if channel == "crossref":
        return "https://api.crossref.org/works?" + parse.urlencode(
            {"query.bibliographic": query, "rows": 10, "select": "DOI,URL,title,abstract"}
        )
    raise ValueError(f"Unknown search channel: {channel}")


def works(url):
    rows = json.loads(fetch(url))["message"]["items"]
    # Prefer abstracts within the relevant results, preserving rank within each group.
    for row in sorted(rows, key=lambda r: not r.get("abstract")):
        if not row.get("title") or not row.get("DOI"):
            continue
        doi = row["DOI"].strip().lower()
        title = plain(row["title"][0])
        abstract = plain(row.get("abstract") or "")
        link = "https://doi.org/" + parse.quote(doi, safe="/:;()")
        yield link, title, abstract, {"doi": doi, "abstract": abstract}


def search(searches, communities):
    """Execute only the selected requests, preserving partial results on failure."""
    report = {
        "retrieved": datetime.now(timezone.utc).isoformat(),
        "requests": {},
        "errors": {},
        "sources": [],
    }
    seen = set()
    for index, item in enumerate(searches, 1):
        channel = item["channel"]
        key = channel
        if key in report["requests"] or key in report["errors"]:
            key = f"{channel}:{index}"
        try:
            query = normalize_query(item["query"])
            url = search_url(item, query, communities)
            report["requests"][key] = url
            if channel == "crossref":
                records = works(url)
            else:
                terms = {w for w in query.lower().split() if len(w) >= 3}
                site_url = communities[item["site"]]["site_url"] if channel == "stackexchange" else None
                records = ((*row, {}) for row in read_site(channel, url, terms, site_url))
            count = 0
            for link, title, body, extra in records:
                if link in seen or benchmark_source(link + " " + title):
                    continue
                seen.add(link)
                excerpt = title + " — " + body if body else title
                if channel != "crossref":
                    excerpt = excerpt[:1100 if channel == "docs" else 480]
                    title = title[:180]
                report["sources"].append({
                    "id": f"S{len(report['sources']) + 1}",
                    "channel": channel,
                    "site": parse.urlsplit(link).hostname.removeprefix("www."),
                    "url": link,
                    "title": title,
                    "text": excerpt,
                    "sha256": sha256(excerpt.encode()).hexdigest(),
                    **extra,
                })
                count += 1
                if count == 5:
                    break
        except (OSError, ValueError, KeyError, TypeError) as exc:
            report["errors"][key] = str(exc)
    return report
