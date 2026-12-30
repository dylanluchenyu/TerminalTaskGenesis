"""Research control flow with recorded-style inputs. No external calls or model weights."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_pipeline import Author, offline_requests

from terminaltaskgenesis.agents.res_agent import web
from terminaltaskgenesis.agents.plan_agent.prompts import PLAN
from terminaltaskgenesis.agents.res_agent import dedup_ideas, lit_review, prompts
from terminaltaskgenesis.agents.res_agent.grounded_idea_gen import read_proposal, sample_materials
from terminaltaskgenesis.harness.core import ResearchConfig, Run
from terminaltaskgenesis.pipeline import Pipeline


def record(site, name):
    return dict(id="S1", site=site, title=name, url=f"https://example.org/{name}", text=name)


def idea(operation):
    return dict(problem="A problem.", initial_state="Input.", operation=operation, outcome="Result.")


class EmbeddingTests(unittest.TestCase):
    @patch.object(dedup_ideas, "_encoder")
    def test_only_operation_and_outcome_form_the_embedding(self, encoder):
        item = dict(idea("Keep\nOperation: literal"), problem="Ignore\nOperation: decoy",
                    initial_state="State\nOutcome: decoy", outcome="One\nOutcome: two")
        dedup_ideas.cosine_similarity("", [item, idea("Sort")])
        encoder.return_value.encode.assert_called_once_with(
            ["Keep\nOperation: literal\nOutcome: One\nOutcome: two", "Sort\nOutcome: Result."],
            show_progress_bar=False,
        )


class ResearchTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.author = Author()
        self.calls = []
        self.cosine = offline_requests(self)

    def model(self, role, prompt, inputs):
        self.calls.append((role, inputs))
        return self.author(role, prompt, inputs)

    def test_query_history_top_k_scoring_and_two_field_handoff(self):
        a, b = record("github", "daily queue"), record("docs", "missing queue counts")
        low = record("github", "unrelated")
        rounds = [
            [dict(channel="github", query="queue counters"), dict(channel="crossref", query="queue loss")],
            [dict(channel="github", query="queue loss"),
             dict(channel="docs", query="queues", url="https://man7.org/example")],
        ]
        reports = [
            dict(sources=[low, a], errors={"crossref": "timeout"},
                 retrieved="2026-12-28T01:00:00Z", requests={"github": "https://api.github.com/search/issues"}),
            dict(sources=[dict(a), b]),
        ]

        def model(role, prompt, inputs):
            reply = self.model(role, prompt, inputs)
            if role == "material_score" and "S1" in reply["scores"]:
                reply["scores"]["S1"] = 1
            if role == "search" and len(inputs["past_queries"]) < len(rounds):
                return {"searches": rounds[len(inputs["past_queries"])]}
            return reply

        pipeline = Pipeline(self.root / "run", "Queue", model, research=ResearchConfig(top_k=2))
        with patch.object(web, "search", side_effect=reports) as search:
            result = pipeline.run(0, "planning")
        self.assertEqual(result["result"], "draft", result)
        self.assertEqual([call.args[0] for call in search.call_args_list], rounds)
        first, second, last = [x for role, x in self.calls if role == "search"]
        self.assertEqual(first["past_queries"], [])
        self.assertEqual(first["grounding_materials"], [])
        self.assertEqual(first["communities"]["unix"], "Unix & Linux")
        self.assertIn("man7.org", first["sites"])
        self.assertEqual([q["searches"] for q in last["past_queries"]], rounds)
        history, = second["past_queries"]
        for field in ("errors", "requests", "retrieved"):
            self.assertEqual(history[field], reports[0][field])
        self.assertEqual([m["id"] for m in last["grounding_materials"]], ["S2", "S3"])
        scores = [[m["id"] for m in x["sources"]] for r, x in self.calls if r == "material_score"]
        self.assertEqual(scores, [["S1", "S2"], ["S3"]])
        proposal = json.loads((pipeline.ctx.folder / "proposal.json").read_text())
        self.assertEqual(set(proposal), {"task_idea", "materials"})
        self.assertEqual(set(proposal["task_idea"]), {"problem", "initial_state", "operation", "outcome"})
        records = json.loads((pipeline.ctx.folder / "ideas.json").read_text())
        self.assertEqual(records["ideas"][records["selected"]]["task_idea"], proposal["task_idea"])
        self.assertEqual(pipeline.ctx.idea_history, [c["task_idea"] for c in records["ideas"]])
        self.assertEqual(set(proposal["materials"]), {"S2", "S3"})
        planning = next(x for role, x in self.calls if role == "planning")
        self.assertEqual(set(planning), {"research", "feedback", "previous"})
        self.assertEqual(proposal, planning["research"])
        self.assertEqual(set(pipeline.ctx.plan), {"task_instruction"})
        self.assertEqual(json.loads((pipeline.ctx.folder / "research.json").read_text())["stop_reason"],
                         "sufficient")
        self.assertFalse((pipeline.ctx.root / "accepted").exists())

    def test_one_site_retry_expands_instead_of_resetting(self):
        def model(role, prompt, inputs):
            if role == "search":
                if not inputs["past_queries"]:
                    return {"searches": [dict(channel="github", query="queue counters")]}
                self.assertEqual(inputs["past_queries"][0]["counts"], {"github": 1})
                self.assertTrue(inputs["feedback"])
                return {"searches": [dict(channel="docs", query="queue reports", url="https://man7.org/example")]}
            return self.model(role, prompt, inputs)

        pipeline = Pipeline(self.root / "run", "Queues", model, research=ResearchConfig(max_rounds=1))
        with patch.object(web, "search", side_effect=[
            {"sources": [record("github", "daily queue")]},
            {"sources": [record("docs", "missing queue counts")]},
        ]):
            result = pipeline.run(1, "research")
        self.assertEqual(result["result"], "draft", result)
        self.assertEqual(len(pipeline.ctx.queries), 2)
        self.assertEqual(len(pipeline.ctx.material_bank), 2)
        self.assertEqual(sum(role == "research" for role, x in self.calls), 1)

    def test_repeated_query_does_not_issue_another_request(self):
        def model(role, prompt, inputs):
            if role == "search":
                query = "  QuEuEs!  " if inputs["past_queries"] else "queues"
                return {"searches": [dict(channel="github", query=query)]}
            return self.model(role, prompt, inputs)

        pipeline = Pipeline(self.root / "run", "Queues", model)
        with patch.object(web, "search", return_value={"sources": []}) as search:
            result = pipeline.run(0, "research")
        self.assertEqual(result["result"], "archived")
        search.assert_called_once()
        self.assertEqual(search.call_args.args[0], [dict(channel="github", query="queues")])
        report = json.loads((pipeline.ctx.folder / "research.json").read_text())
        self.assertEqual(report["stop_reason"], "duplicate_query")

    def test_repeated_terms_can_target_new_communities_and_manual_pages(self):
        exchange = dict(channel="stackexchange", site="stackoverflow", query="queues")
        unix = dict(exchange, site="unix")
        manual = dict(channel="docs", query="queues", url="https://man7.org/first")
        second = dict(manual, url="https://man7.org/second")
        rounds = [
            [exchange, manual],
            [exchange, unix, dict(manual, query="other terms"), second],
            [unix, second],
        ]

        def model(role, prompt, inputs):
            if role == "search":
                return {"searches": rounds[len(inputs["past_queries"])]}
            return self.model(role, prompt, inputs)

        pipeline = Pipeline(self.root / "run", "Queues", model)
        with patch.object(web, "search", return_value=dict(sources=[])) as search:
            result = pipeline.run(0, "research")
        self.assertEqual(result["result"], "archived")
        self.assertEqual([call.args[0] for call in search.call_args_list], [[exchange, manual], [unix, second]])

    def test_scoring_error_retains_sources_and_retries_only_unscored_ids(self):
        def model(role, prompt, inputs):
            if role == "material_score" and not any(r == role for r, _ in self.calls):
                self.calls.append((role, inputs))
                return {"scores": {"S1": True, "S2": 11}}
            return self.model(role, prompt, inputs)

        pipeline = Pipeline(self.root / "run", "Queues", model, research=ResearchConfig(max_materials=2))
        with patch.object(web, "search", return_value={"sources": [
            record("github", "daily queue"), record("github", "noise"), record("docs", "missing queue counts"),
        ]}) as search:
            result = pipeline.run(1, "research")
        self.assertEqual(result["result"], "draft", result)
        self.assertEqual(search.call_count, 1)
        self.assertEqual(len(pipeline.ctx.material_bank), 2)
        self.assertEqual([r for r, _ in self.calls].count("material_score"), 2)
        self.assertEqual(json.loads((pipeline.ctx.folder / "research.json").read_text())["stop_reason"],
                         "material_limit")

    def test_scores_reject_nonfinite_json_numbers(self):
        from terminaltaskgenesis.protocols.schemas import InvalidResponse, response_schema, validate

        schema = response_schema("material_score", {"sources": [{"id": "S1"}]})
        with self.assertRaises(InvalidResponse):
            validate(schema, {"scores": {"S1": float("nan")}})

    def test_web_citations_require_distinct_sources_and_sites(self):
        def model(role, prompt, inputs):
            reply = self.model(role, prompt, inputs)
            if role == "research":
                first, second, _ = reply["ideas"]
                first["materials"].append(dict(first["materials"][0]))
                second["materials"] = second["materials"][:1]
            return reply

        pipeline = Pipeline(self.root / "run", "Queue", model)
        with patch.object(web, "search", return_value={"sources": [
            record("github", "daily queue"), record("docs", "missing queue counts"),
        ]}):
            result = pipeline.run(0, "research")
        self.assertEqual(result["result"], "draft", result)
        record_log = json.loads((pipeline.ctx.folder / "ideas.json").read_text())
        self.assertEqual(set(record_log["rejected"]), {"0", "1"})
        self.assertEqual(record_log["selected"], 2)
        self.assertEqual(len(pipeline.ctx.idea_history), 3)
        self.assertEqual(set(pipeline.ctx.idea["materials"]), {"S1", "S2"})

    def test_same_work_at_two_sites_is_not_two_independent_sources(self):
        source = dict(record("doi.org", "Abstract"), doi="10.1234/Example", channel="crossref")
        mirror = dict(record("publisher.org", "Full text"), id="S2", doi="10.1234/example")
        self.assertEqual(lit_review.dedup_material_bank([source, mirror]), [source])
        proposal = self.root / "proposal.json"
        records = [source, mirror]
        materials = {m["id"]: dict(url=m["url"], quote=m["text"], fact="Observation") for m in records}
        proposal.write_text(json.dumps(dict(task_idea=idea("Explore"), materials=materials)))
        (self.root / "research.json").write_text(json.dumps(dict(sources=records)))
        with self.assertRaisesRegex(ValueError, "two sites"):
            read_proposal(proposal)

    def test_local_bad_citation_does_not_discard_valid_siblings(self):
        path = self.root / "evidence"
        path.write_text("https://example.org/original\nThe daily queue has `records`.")

        def model(role, prompt, inputs):
            reply = self.model(role, prompt, inputs)
            if role == "research":
                self.assertEqual(inputs["sources"][0]["site"], "local")
                self.assertIn('If every site is "local"', prompt)
                reply["ideas"][0]["materials"][0]["quote"] = "daily queue has records."
                reply["ideas"][1]["materials"][0]["quote"] = "daily queue has `records`."
            return reply

        pipeline = Pipeline(self.root / "run", "Queues", model, sources=[path])
        with patch.object(web, "search", side_effect=AssertionError), patch.object(
            web, "communities", side_effect=AssertionError
        ):
            self.assertEqual(pipeline.run(0, "research")["result"], "draft")
        self.assertEqual(pipeline.ctx.idea["materials"]["S1"]["url"], "https://example.org/original")
        record = json.loads((pipeline.ctx.folder / "ideas.json").read_text())
        self.assertIn("0", record["rejected"])
        self.assertEqual(record["retained"], [1, 2])
        self.assertEqual(record["selected"], 1)
        proposal = json.loads((pipeline.ctx.folder / "proposal.json").read_text())
        self.assertEqual(proposal["materials"]["S1"]["quote"], "daily queue has `records`.")

    def test_history_and_retired_ideas_veto_cosmetic_rewrites(self):
        path = self.root / "notes"
        path.write_text("Review the daily queue")

        prior, retired = idea("Produce counts"), idea("Remove repeats")

        def model(role, prompt, inputs):
            if role == "research":
                self.assertEqual(inputs["existing_ideas"], [prior, retired])
            return self.model(role, prompt, inputs)

        scores = [[0.] * 5 for _ in range(5)]
        scores[0][2] = scores[2][0] = .92
        scores[1][3] = scores[3][1] = .97
        self.cosine.side_effect = None
        self.cosine.return_value = scores
        p = Pipeline(self.root / "run", "Queue", model, sources=[path], previous_ideas=[prior])
        p.ctx.archived.append({"idea": {"task_idea": retired}, "reason": "old"})
        self.assertEqual(p.run(0, "research")["result"], "draft")
        self.assertIn("Quarantine", p.ctx.idea["task_idea"]["operation"])
        self.assertEqual(self.cosine.call_args.args[1][:2], [prior, retired])
        self.assertEqual(len(p.ctx.idea_history), 4)
        record_log = json.loads((p.ctx.folder / "ideas.json").read_text())
        self.assertEqual(record_log["retained"], [2])
        self.assertEqual(record_log["history"], [prior, retired])

    def test_previous_ideas_must_be_complete_objects(self):
        for invalid in ("Operation: flattened", {"operation": "Sort"}, dict(idea("Sort"), outcome=" ")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                Pipeline(self.root / "bad", "Example", self.author, previous_ideas=[invalid])

    def test_minilm_batch_threshold_and_greedy_order_without_model_calls(self):
        ctx = Run(self.root, "example", None, None, research=ResearchConfig(similarity_threshold=.85))
        self.cosine.side_effect = None
        self.cosine.return_value = [[0, .93, .85], [.93, 0, .9], [.85, .9, 0]]
        candidates = [idea(op) for op in ("first", "similar", "third")]
        keep, matrix, threshold = dedup_ideas.deduplicate(ctx, [], candidates)
        self.assertEqual(keep, [0, 2])
        self.assertEqual(matrix, self.cosine.return_value)
        self.assertEqual(threshold, .85)
        self.cosine.assert_called_once_with("", candidates)
        self.assertEqual(ctx.history, [])

    def test_preformatted_manual_prose_is_available_for_literal_quotes(self):
        raw = (
            "<p>Publisher of the example manual. Visit example for more example projects.</p>"
            "<pre>Transfer modes\n\nThe <b>reader</b> retains its offset when reopened.\n\n"
            "This paragraph explains other administrative options.</pre>"
            "<pre><code>reader reader reader irrelevant listing</code></pre>"
        )
        with patch.object(web, "fetch", return_value=raw):
            _, _, excerpt = next(web.read_site("docs", "https://man7.org/example.1.html", {"example", "reader"}))
        self.assertTrue(excerpt.startswith("The reader retains its offset when reopened."))
        self.assertNotIn("irrelevant listing", excerpt)

    def test_sampling_without_replacement_and_different_manual_pages(self):
        items = [record("docs", f"page{i}") for i in range(8)]
        for m in items:
            m["title"] = "same.host"
        original = list(items)
        self.assertEqual(lit_review.dedup_material_bank(items + [dict(items[0])]), original)
        with patch("random.shuffle", side_effect=lambda x: x.reverse()):
            subset = sample_materials(items, 3)
        self.assertEqual(items, original)
        self.assertEqual(len({m["url"] for m in subset}), 3)
        self.assertIn(items[0], subset)
        self.assertIn(items[5], subset)
        self.assertNotIn(items[6], subset)

    def test_reserved_benchmark_and_document_hosts_remain_restricted(self):
        with self.assertRaises(ValueError):
            web.normalize_query("some benchmark")
        with patch.object(web, "fetch", return_value='{"items":[]}') as fetch:
            report = web.search([
                dict(channel="github", query="some benchmark"),
                dict(channel="docs", query="unrelated", url="https://example.org/untrusted"),
            ], {})
            fetch.assert_not_called()
        self.assertFalse(report["sources"])
        self.assertEqual(len(report["errors"]), 2)

    def test_prompts_and_limits(self):
        readme = (Path(__file__).parents[1] / "README.md").read_text()
        for text in (prompts.SEARCH, prompts.MATERIAL_SCORE, prompts.SELECT, PLAN):
            self.assertIn(text, readme)
        for bad in ({"max_rounds": 0}, {"max_materials": -1}, {"top_k": True}, {"ideas_n": 1},
                    {"similarity_threshold": -1}, {"similarity_threshold": 1.01}):
            with self.assertRaises(ValueError):
                ResearchConfig(**bad)
