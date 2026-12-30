"""Offline protocol checks for the research channels."""

from hashlib import sha256
import json
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from terminaltaskgenesis.agents.res_agent import web


class WebTests(unittest.TestCase):
    def test_site_directory_is_paginated_cached_on_disk_and_refreshed_daily(self):
        directory = {
            "unix": dict(name="Unix & Linux", site_url="https://unix.stackexchange.com"),
            "superuser": dict(name="Super User", site_url="https://superuser.com"),
        }
        pages = [
            json.dumps(dict(items=[dict(api_site_parameter=site, **record)], has_more=site == "unix"))
            for site, record in directory.items()
        ]
        with TemporaryDirectory() as folder, patch.object(web.tempfile, "gettempdir", return_value=folder), \
                patch.object(web, "fetch", side_effect=pages + [pages[-1]]) as fetch:
            self.assertEqual(web.communities(), directory)
            self.assertEqual(web.communities(), directory)
            self.assertEqual(fetch.call_count, 2)
            self.assertIn("/2.3/sites?", fetch.call_args.args[0])
            self.assertIn("page=2", fetch.call_args.args[0])
            with patch.object(web.time, "time", return_value=web.time.time() + 86401):
                self.assertEqual(web.communities(), {"superuser": directory["superuser"]})
            self.assertEqual(fetch.call_count, 3)

    def test_requested_communities_only_and_partial_failure(self):
        sites = {site: {"site_url": "https://" + site + ".stackexchange.com"} for site in ("dba", "stats")}
        searches = [dict(channel="stackexchange", site=site, query="sample data")
                    for site in ("invalid", "dba", "stats", "stats")]
        response = json.dumps({"items": [dict(question_id=21, title="A question", body="<p>Original text</p>")]})
        with patch.object(web, "fetch", side_effect=[response, TimeoutError("timeout"), response]) as fetch:
            report = web.search(searches, sites)
        self.assertEqual(len(report["errors"]), 2)
        self.assertEqual(len(report["requests"]), 3)
        self.assertEqual(fetch.call_count, 3)
        for call, site in zip(fetch.call_args_list, ("dba", "stats", "stats")):
            url = urlsplit(call.args[0])
            self.assertEqual(url.path, "/2.3/search/advanced")
            params = parse_qs(url.query)
            self.assertEqual(params["site"], [site])
            self.assertEqual(params["filter"], ["withbody"])
            self.assertEqual(params["q"], ["sample data"])
        self.assertEqual([s["site"] for s in report["sources"]], ["dba.stackexchange.com", "stats.stackexchange.com"])
        for s in report["sources"]:
            self.assertEqual(s["url"], "https://" + s["site"] + "/questions/21")
            self.assertEqual(s["channel"], "stackexchange")
            self.assertIn("Original text", s["text"])
            self.assertEqual(s["sha256"], sha256(s["text"].encode()).hexdigest())

    def test_crossref_prefers_real_abstracts_and_canonicalizes_doi(self):
        rows = [
            dict(title=["Title only"], DOI="10.1000/B", URL="http://dx.doi.org/10.1000/B"),
            dict(title=["Missing identifier"]),
            dict(title=["Original"], DOI="10.1000/A", URL="https://doi.org/10.1000/A",
                 abstract="<jats:p>Evidence &amp; limitations.</jats:p>"),
            dict(title=["Duplicate"], DOI="10.1000/a", URL="http://dx.doi.org/10.1000/a"),
        ]
        with patch.object(web, "fetch", return_value=json.dumps(dict(message=dict(items=rows)))) as fetch:
            report = web.search([dict(channel="crossref", query="measurement")], {})
        fetch.assert_called_once()
        self.assertEqual(urlsplit(fetch.call_args.args[0]).netloc, "api.crossref.org")
        first, second = report["sources"]
        self.assertEqual((first["id"], first["site"], first["channel"]), ("S1", "doi.org", "crossref"))
        self.assertEqual(first["doi"], "10.1000/a")
        self.assertEqual(first["url"], "https://doi.org/10.1000/a")
        self.assertEqual(first["abstract"], "Evidence & limitations.")
        self.assertIn(first["abstract"], first["text"])
        self.assertEqual(second["abstract"], "")
        self.assertEqual(second["text"], "Title only")

    def test_github_issues_only_and_normalized_document_host(self):
        links = ["https://github.com/org/tool/issues/42", "https://github.com/org/tool/pull/42",
                 "https://example.org/org/tool/issues/42", "https://github.com/org/benchmark/issues/42"]
        github = json.dumps(dict(items=[dict(html_url=url, title="Investigation", body="Steps") for url in links]))
        manual = "<p>A sufficiently long paragraph from a documentation page.</p>"
        with patch.object(web, "fetch", side_effect=[github, manual]):
            report = web.search([
                dict(channel="github", query="collation"),
                dict(channel="docs", url="https://www.postgresql.org/docs/current/collation.html", query="collation"),
            ], {})
        issue, doc = report["sources"]
        self.assertEqual((issue["url"], issue["site"]), (links[0], "github.com"))
        self.assertEqual((doc["channel"], doc["site"]), ("docs", "postgresql.org"))
