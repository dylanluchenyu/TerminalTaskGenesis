"""Search public problem reports and documentation, retaining only traceable evidence."""

from datetime import datetime, timezone
from hashlib import sha256
from html import unescape
import json
import re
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
    with request.build_opener(NoRedirect).open(req, timeout=10) as r:
        body = r.read(2_000_001)
        if len(body) > 2_000_000:
            raise ValueError("Response too large")
        return body.decode("utf-8")


def plain(raw):
    raw = re.sub(r"(?is)<(pre|script|style)\b[^>]*>.*?</\1>|\x60{3}.*?\x60{3}", " ", raw)
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", raw)).split())


def read_site(site, url, terms):
    raw = fetch(url)
    if site == "docs":
        chunks = [plain(x) for x in re.findall(r"<p\b[^>]*>(.*?)</p>", raw, re.I | re.S)]
        # Some manuals put their prose in preformatted paragraphs and only the footer in <p>.
        for block in re.findall(r"<pre\b[^>]*>(.*?)</pre>", raw, re.I | re.S):
            if not re.search(r"<code\b", block, re.I):
                chunks.extend(plain(x) for x in re.split(r"\n\s*\n", block))
        chunks = [x for x in chunks if len(x) > 35]
        page = parse.urlsplit(url).path.rsplit("/", 1)[-1].lower()
        keywords = set(terms) - set(re.findall(r"\w+", page)) or terms
        chunks.sort(key=lambda s: -sum(t in s.lower() for t in keywords))
        if chunks:
            yield url, parse.urlsplit(url).hostname, " ".join(chunks[:6])
        return
    for row in json.loads(raw)["items"]:
        if site == "stackoverflow":
            link = f"https://stackoverflow.com/questions/{int(row['question_id'])}"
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


def search(query, documentation="", *, manual_only=False):
    query = normalize_query(query)
    urls = {} if manual_only else {
        "stackoverflow": "https://api.stackexchange.com/2.3/search/advanced?"
        + parse.urlencode(dict(site="stackoverflow", pagesize=5, filter="withbody", q=query)),
        "github": "https://api.github.com/search/issues?"
        + parse.urlencode(dict(q="is:issue " + query, per_page=5)),
    }
    if documentation:
        location = parse.urlsplit(documentation)
        if location.scheme == "https" and location.netloc in DOC_HOSTS:
            urls["docs"] = documentation
    terms = {w for w in query.lower().split() if len(w) >= 3}
    report = {
        "query": query,
        "retrieved": datetime.now(timezone.utc).isoformat(),
        "requests": urls,
        "errors": {},
        "sources": [],
    }
    for site, url in urls.items():
        try:
            for link, title, body in read_site(site, url, terms):
                if benchmark_source(link + " " + title):
                    continue
                excerpt = (title + " — " + body).strip()[: 1100 if site == "docs" else 480]
                report["sources"].append(
                    {
                        "id": f"S{len(report['sources']) + 1}",
                        "site": site,
                        "url": link,
                        "title": title[:180],
                        "text": excerpt,
                        "sha256": sha256(excerpt.encode()).hexdigest(),
                    }
                )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            report["errors"][site] = str(exc)
    return report
