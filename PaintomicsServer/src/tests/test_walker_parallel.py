#!/usr/bin/env python3
"""The walk with agents in parallel, and the paper agent behind every citation.

Offline: the synthetic organism from walker_fixture, scripted walkers in place
of the model, stub LLM and PubMed clients. What is pinned is the contract
around the models:

  * walks from several seeds at once merge into one chain every leg of which
    a walker's tools accepted, numbered once, with no edge walked twice in one
    direction, and a walker past the deadline is stopped;
  * the chain is split into contiguous parts, one per Writer, that cover it;
  * a citation is kept only when the passage the paper agent returns is in
    the paper's own text, and the page learns which section it came from;
  * the Writers share one numbered paper list and their statements are
    numbered once across the walk;
  * the walker's words (cluster, the walk, jumped to) never reach a statement
    or the Results;
  * every model call after the walk gives up by its stage's deadline: a
    paper agent rate-limited near the Writers' deadline once held the
    pipeline 54 s past it, and the walk sealed with no Results section.

    cd PaintomicsServer && PYTHONPATH=. python -m src.tests.test_walker_parallel
"""
import asyncio
import inspect
import json
import os
import shutil
import sys
import time
import types
import unittest
from contextlib import contextmanager

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from src.classes.AIInterpret.walker import literature                 # noqa: E402
from src.classes.AIInterpret.walker import network as net_mod         # noqa: E402
from src.classes.AIInterpret.walker import overlay as ov_mod          # noqa: E402
from src.classes.AIInterpret.walker import parallel                   # noqa: E402
from src.classes.AIInterpret.walker import policies                   # noqa: E402
from src.classes.AIInterpret.walker import record as record_mod       # noqa: E402
from src.classes.AIInterpret.walker import verify                     # noqa: E402
from src.classes.AIInterpret.walker import writer as writer_mod       # noqa: E402
from src.classes.AIInterpret.walker.walk import Walker, params_for    # noqa: E402
from src.tests import walker_fixture as fx                            # noqa: E402

PLAN = dict(parallel.PLANS["pathway"], seed_steps=(2, 4), walkers=2)


class Clock(object):
    """A clock the test moves, standing in for a module's `time`."""

    def __init__(self, t=10000.0):
        self.t = t

    def time(self):
        return self.t


@contextmanager
def patched(*triples):
    """Set (object, attribute, value) for the block, then put each back."""
    saved = [(obj, name, getattr(obj, name)) for obj, name, _ in triples]
    try:
        for obj, name, value in triples:
            setattr(obj, name, value)
        yield
    finally:
        for obj, name, value in saved:
            setattr(obj, name, value)


class ScriptedRunner(object):
    """The planner and the per-seed walkers without a model: every relevant
    node is a candidate, and each walker takes the hottest open neighbour."""

    def __init__(self, pause=0.0):
        self.pause = pause
        self.running, self.most = 0, 0

    async def plan(self, walker):
        walker.params["sep"] = 0
        walker.scan("graph")
        seeds = [r["id"] for r in walker.ranked if r["candidate"]][:3]
        walker.plan_walk(seeds, max(walker.params["min_steps"], 4 * len(seeds)), "scripted plan")

    async def segment(self, walker, opening, others, max_turns):
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            while not walker.done:
                await asyncio.sleep(self.pause)
                pick = policies._pick_greedy(walker.neighbour_rows()) if walker.budget["steps"] > 0 else None
                if pick is None:
                    walker.stop("", "neighbourhood read")
                    break
                walker.step(pick["id"], "Gene expression: %s" % walker.overlay.layer_text(pick["id"]).split("\n")[0],
                            "the hottest relevant neighbour")
                if walker.budget["notes"] > 0 and len(walker.chain) == 1:
                    walker.note("first leg of this seed")
        finally:
            self.running -= 1


class _Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data_dir = fx.make_data_dir()
        cls.net = net_mod.build_network("tst", cls.data_dir)
        cls.ov = ov_mod.overlay_job(cls.net, fx.make_job())

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.data_dir, ignore_errors=True)

    def walk(self, runner=None, seconds=60):
        planner = Walker(self.net, self.ov, "network", params_for("network"))
        runner = runner or ScriptedRunner()
        merged = asyncio.run(parallel.walk_in_parallel(planner, "card", PLAN, time.time() + seconds,
                                                       runner=runner))
        return merged, runner


class MergeTest(_Fixture):
    def test_seeds_walked_at_once_merge_into_one_legal_chain(self):
        merged, runner = self.walk()
        chain = merged.record()["chain"]
        self.assertGreaterEqual(len(merged.segments), 2, "the fixture should give at least two walked seeds")
        self.assertEqual([leg["n"] for leg in chain], list(range(1, len(chain) + 1)))
        steps = [(leg["from"], leg["to"]) for leg in chain if leg["kind"] == "step"]
        self.assertEqual(len(steps), len(set(steps)), "an edge was walked twice in one direction")
        for src, dst in steps:
            self.assertIsNotNone(self.net.edge_between(src, dst)[0], "a step leg has no edge")
        for before, segment in zip(merged.segments, merged.segments[1:]):
            join = chain[segment["first"] - 2]
            self.assertEqual(join["kind"], "jump")
            self.assertEqual(join["to"], segment["seed"])
            self.assertEqual(before["last"] + 1, segment["first"] - 1)
        for note in merged.notes:
            self.assertTrue(1 <= note["after_leg"] <= len(chain))
        self.assertTrue(merged.done)
        self.assertLessEqual(runner.most, PLAN["walkers"])
        self.assertGreater(runner.most, 1, "the seeds were walked one after another, not at once")

    def test_the_merged_walker_carries_what_every_walker_was_shown(self):
        """The Writers, the Verifier and the Narrator read the merged walker:
        dropping the segments' layers_shown cost round heat2 three true
        statements (verify.read_nodes)."""
        planner = Walker(self.net, self.ov, "network", params_for("network"))
        planner.layers_shown, planner.heats_shown = {"g:7"}, {"g:6"}
        subs = []
        for seed in ("g:2", "g:4"):
            sub = Walker(self.net, self.ov, "network", params_for("network"))
            sub.start_at(seed, 3, "test")
            subs.append(sub)
        self.assertTrue(subs[0].layers_shown - subs[1].layers_shown)
        merged = parallel.merge_segments(planner, subs)
        self.assertEqual(merged.layers_shown, {"g:7"} | subs[0].layers_shown | subs[1].layers_shown)
        self.assertEqual(merged.heats_shown, {"g:6"} | subs[0].heats_shown | subs[1].heats_shown)
        self.assertLessEqual(verify.node_tokens(self.ov, "g:4"), verify._record_numbers(merged))

    def test_a_walker_past_the_deadline_is_stopped_at_its_next_turn(self):
        merged, _runner = self.walk(ScriptedRunner(pause=0.2), seconds=0.3)
        self.assertTrue(merged.done)
        self.assertIn("time budget", merged.stop_reason)

    def test_a_planner_that_failed_on_the_gateway_leaves_an_error_not_a_walk(self):
        class _Dead(ScriptedRunner):
            async def plan(self, walker):
                walker.loop_error = "RuntimeError: 401 Malformed API Key"

        merged, _runner = self.walk(_Dead())
        self.assertEqual(merged.chain, [])
        self.assertIn("Malformed", merged.loop_error)

    def test_the_parts_cover_the_chain_in_order(self):
        seg = lambda *bounds: [{"first": f, "last": l} for f, l in bounds]   # noqa: E731
        parts = parallel.writer_parts(seg((1, 6), (8, 12), (14, 20), (22, 23), (25, 40)), 40, 6)
        self.assertEqual(parts[0][0], 1)
        self.assertEqual(parts[-1][1], 40)
        for a, b in zip(parts, parts[1:]):
            self.assertEqual(a[1] + 1, b[0])
        self.assertLessEqual(len(parts), 6)
        self.assertEqual(parallel.writer_parts(seg((1, 60)), 60, 6),
                         [(1, 10), (11, 20), (21, 30), (31, 40), (41, 50), (51, 60)])
        self.assertEqual(parallel.writer_parts(seg((1, 3)), 3, 6), [(1, 3)])
        self.assertEqual(parallel.writer_parts([], 0, 6), [])


class ToolTurnsTest(_Fixture):
    """DeepSeek-V4-Flash wrote its reasoning as text before the tool call and
    ran past the turn's token cap; the SDK took the cut-off text for the final
    answer, so seeds ended "no tool call" and Writers searched nothing
    (STATegra 5-omics, 2026-10-26). Every planner, walker and Writer turn is
    now a tool call, and code ends the loop."""

    def _agents(self, run):
        from src.classes.AIInterpret.walker import sdk
        from src.classes.AIInterpret.walker import writer as writer_mod
        seen = []

        async def _fake(agent, prompt, context=None, max_turns=None, run_config=None):
            seen.append(agent)
            self.run_configs = getattr(self, "run_configs", []) + [run_config]
            return await run(agent, context, max_turns)

        saved = (sdk.Runner.run, writer_mod.Runner.run)
        sdk.Runner.run = writer_mod.Runner.run = staticmethod(_fake)
        return seen, saved

    def _restore(self, saved):
        from src.classes.AIInterpret.walker import sdk
        from src.classes.AIInterpret.walker import writer as writer_mod
        sdk.Runner.run, writer_mod.Runner.run = saved

    def test_every_turn_is_a_tool_call_and_code_ends_the_loop(self):
        from agents import MaxTurnsExceeded
        from src.classes.AIInterpret.walker import sdk

        async def _out_of_turns(agent, context, max_turns):
            raise MaxTurnsExceeded("Max turns (%d) exceeded" % max_turns)

        seen, saved = self._agents(_out_of_turns)
        try:
            planner = Walker(self.net, self.ov, "network", params_for("network"))
            asyncio.run(sdk.run_plan_async(planner, "card", model="stub"))
            walker = Walker(self.net, self.ov, "network", params_for("network"))
            opening = walker.start_at("g:1", 4, "test")
            asyncio.run(sdk.run_segment_async(walker, "card", opening, "", 6, model="stub"))
        finally:
            self._restore(saved)
        for agent in seen:
            self.assertEqual(agent.model_settings.tool_choice, "required", agent.name)
            self.assertFalse(agent.reset_tool_choice, agent.name)
        # Out of turns is a model that never planned or stopped, not a gateway
        # that failed: the planner falls back to the code plan, the seed stops.
        self.assertIsNone(planner.loop_error)
        self.assertIsNone(walker.loop_error)
        self.assertTrue(walker.done)
        self.assertIn("turns spent", walker.stop_reason)

        plan_agent, walk_agent = seen
        result = [types.SimpleNamespace(output="ok")]
        fresh = Walker(self.net, self.ov, "network", params_for("network"))
        ctx = types.SimpleNamespace(context=types.SimpleNamespace(walker=fresh))
        self.assertFalse(plan_agent.tool_use_behavior(ctx, result).is_final_output)
        fresh.scan("graph")
        self.assertFalse(plan_agent.tool_use_behavior(ctx, result).is_final_output, "a scan ended the planner")
        parallel.code_plan(fresh, PLAN, "test")
        self.assertTrue(plan_agent.tool_use_behavior(ctx, result).is_final_output)
        self.assertFalse(walk_agent.tool_use_behavior(ctx, result).is_final_output)
        fresh.stop("done", "test")
        self.assertTrue(walk_agent.tool_use_behavior(ctx, result).is_final_output)

    def test_a_full_context_window_ends_the_segment_not_the_walk(self):
        """y712svrXTf (2026-10-29): a 400 ContextWindowExceededError was a loop
        error, and the walk failed. It now ends the loop as the turn limit
        does, the reason recorded; any other error is still a loop error."""
        from src.classes.AIInterpret import llm_client
        from src.classes.AIInterpret.walker import sdk

        class BadRequestError(Exception):
            pass
        full = BadRequestError("Error code: 400 - {'error': {'message': 'litellm.ContextWindowExceededError: "
                               "litellm.BadRequestError: ... your prompt contains at least 260645 input tokens'}}")
        self.assertTrue(llm_client.context_window_exceeded(full))
        self.assertFalse(llm_client.context_window_exceeded(RuntimeError("Error code: 400 - bad tool schema")))

        def raising(exc):
            async def run(agent, context, max_turns):
                raise exc
            return run

        _seen, saved = self._agents(raising(full))
        try:
            planner = Walker(self.net, self.ov, "network", params_for("network"))
            asyncio.run(sdk.run_plan_async(planner, "card", model="stub"))
            walker = Walker(self.net, self.ov, "network", params_for("network"))
            opening = walker.start_at("g:1", 4, "test")
            asyncio.run(sdk.run_segment_async(walker, "card", opening, "", 6, model="stub"))
        finally:
            self._restore(saved)
        self.assertIsNone(planner.loop_error)
        self.assertIsNone(walker.loop_error)
        self.assertTrue(walker.done)
        self.assertIn("context window", walker.stop_reason)

        _seen, saved = self._agents(raising(RuntimeError("401 Malformed API Key")))
        try:
            walker = Walker(self.net, self.ov, "network", params_for("network"))
            opening = walker.start_at("g:1", 4, "test")
            asyncio.run(sdk.run_segment_async(walker, "card", opening, "", 6, model="stub"))
        finally:
            self._restore(saved)
        self.assertIn("Malformed", walker.loop_error)

    def test_a_writer_turn_is_a_tool_call_and_its_finish_offers_none(self):
        from src.classes.AIInterpret.walker import writer as writer_mod

        async def _no_answer(agent, context, max_turns):
            return types.SimpleNamespace(final_output="", to_input_list=lambda: [])

        merged, _runner = self.walk()
        c = writer_mod.WriterContext(walker=merged, card="card", pubmed=None, legs=(1, len(merged.chain)),
                                     deadline=time.time() + 30)
        seen, saved = self._agents(_no_answer)
        try:
            asyncio.run(writer_mod.run_writer_async(c, max_turns=3, model="stub"))
        finally:
            self._restore(saved)
        main, finish = seen[0], seen[1]
        self.assertEqual(self.run_configs[0].tool_not_found_behavior, "return_error_to_model",
                         "a call to a closed research tool would fail the part")
        self.assertEqual(main.model_settings.tool_choice, "required")
        self.assertFalse(main.reset_tool_choice)
        self.assertEqual(finish.tools, [])
        self.assertIsNone(finish.model_settings.tool_choice, "a finish with no tools still required one")
        ctx = types.SimpleNamespace(context=c)
        self.assertFalse(main.tool_use_behavior(ctx, [types.SimpleNamespace(output="x")]).is_final_output)

    def test_a_writer_researches_until_its_budget_then_can_only_check_and_submit(self):
        """Every turn a tool call, a Writer free to search never judged it had
        enough: four Writers made 30-41 searches and none submitted in time."""
        from src.classes.AIInterpret.walker import writer as writer_mod
        merged, _runner = self.walk()
        now = time.time()
        c = writer_mod.WriterContext(walker=merged, card="card", pubmed=None, citations=3, started=now,
                                     deadline=now + 100)
        self.assertTrue(writer_mod.research_open(c))
        c.read |= {1, 2, 3, 4, 5}
        self.assertTrue(writer_mod.research_open(c))
        c.read.add(6)                                     # twice the 3 papers asked for
        self.assertFalse(writer_mod.research_open(c))
        c.read = set()
        c.searches = [{}] * 9                             # three searches per paper asked for
        self.assertFalse(writer_mod.research_open(c))
        c.searches = []
        c.started, c.deadline = now - 61, now + 39        # 61% of its time gone
        self.assertFalse(writer_mod.research_open(c))
        closed = {t.name for t in writer_mod.WRITER_TOOLS if t.is_enabled is not True}
        self.assertEqual(closed, {"search_literature", "read_paper"})

    def test_after_the_cutoff_a_writer_can_still_read_what_it_cites_unread(self):
        """The Verifier asks for read_paper on a paper cited unread; with
        reading closed the Writer could not, and the statement was dropped
        (7 of 9 drops on the STATegra mmu04060 walk)."""
        from src.classes.AIInterpret.walker import writer as writer_mod
        merged, _runner = self.walk()
        now = time.time()
        c = writer_mod.WriterContext(walker=merged, card="card", pubmed=None, citations=1, started=now - 90,
                                     deadline=now + 10)
        c.store.add({"pmid": "111", "title": "One", "abstract": "One says so."})
        c.store.add({"pmid": "222", "title": "Two", "abstract": "Two says so."})
        tools = {t.name: t for t in writer_mod.WRITER_TOOLS}
        ctx = types.SimpleNamespace(context=c)
        self.assertFalse(writer_mod.research_open(c))
        self.assertFalse(tools["read_paper"].is_enabled(ctx, None))
        asyncio.run(writer_mod.submit(c, json.dumps([{"claim": "x", "prose": "x [1].", "papers": [1]}])))
        self.assertEqual(c.to_read, {1})
        self.assertTrue(tools["read_paper"].is_enabled(ctx, None))
        self.assertFalse(tools["search_literature"].is_enabled(ctx, None))
        self.assertIn("Reading is closed", writer_mod.closed_reading(c, 2))
        self.assertIsNone(writer_mod.closed_reading(c, 1))
        c.read.add(1)                                     # what read_paper records
        self.assertFalse(tools["read_paper"].is_enabled(ctx, None))
        # Cited by its PMID: the Verifier rewrites it to [2] and asks for that read.
        asyncio.run(writer_mod.submit(c, json.dumps([{"claim": "y", "prose": "y.",
                                                      "beyond": [{"claim": "y", "pmid": "222"}]}])))
        self.assertEqual(c.to_read, {2})
        self.assertIsNone(writer_mod.closed_reading(c, 2))
        self.assertTrue(tools["read_paper"].is_enabled(ctx, None))


class _Client(object):
    """The paper agent's gateway: answers from a table keyed by claim."""

    def __init__(self, answers):
        self.answers, self.calls, self.budgets = answers, 0, []

    def complete_json(self, messages, name, schema, parser, max_tokens=0, temperature=0.0, budget_seconds=None):
        self.calls += 1
        self.budgets.append(budget_seconds)
        claim = messages[1]["content"].split("\n")[1]
        answer = self.answers.get(claim)
        if isinstance(answer, Exception):
            raise answer
        return answer or {"supported": False, "section": "", "quote": "", "note": "nothing on this"}


class _PubMed(object):
    def __init__(self, abstract="Aaa is a kinase of the test pathway."):
        self.fetched, self.abstract = [], abstract

    def fetch_papers(self, pmids):
        self.fetched.extend(pmids)
        return [{"pmid": pmids[0], "abstract": self.abstract,
                 "sections": {"abstract": self.abstract,
                              "results": "We show that Aaa “phosphorylates” Bbb   in stimulated cells, "
                                         "which drives its degradation.",
                              "discussion": "Together these data place Aaa upstream of Bbb."}}]


class PaperAgentTest(unittest.TestCase):
    SECTIONS = [("abstract", "Aaa is a kinase of the test pathway."),
                ("results", "We show that Aaa “phosphorylates” Bbb   in stimulated cells, which drives its degradation.")]

    def test_a_passage_is_found_whatever_its_quotes_and_spaces(self):
        def section(quote):
            found = literature.find_passage(quote, self.SECTIONS)
            return found[0] if found else None
        self.assertEqual(section('We show that Aaa "phosphorylates" Bbb in stimulated cells'), "results")
        self.assertEqual(section("We show that Aaa “phosphorylates” ... which drives its degradation"), "results")
        self.assertIsNone(section("Aaa phosphorylates Ccc in resting cells, which stabilises it"),
                          "a passage that is not in the paper")
        self.assertIsNone(section("Aaa is a kinase"), "too short to be evidence")

    def test_the_reader_gets_whole_sentences_as_the_paper_words_them(self):
        sections = [("abstract", "Background. The ITPR1 gene encodes the inositol 1,4,5-trisphosphate (IP3) "
                                 "receptor, a calcium channel. Other results follow.")]
        self.assertEqual(literature.find_passage("The ITPR1 gene encodes the inositol 1,4,5-trisphosphate (IP",
                                                 sections),
                         ("abstract", "The ITPR1 gene encodes the inositol 1,4,5-trisphosphate (IP3) receptor, "
                                      "a calcium channel."))

    def test_pubmed_titles_and_abstracts_keep_their_inline_markup_text(self):
        from src.classes.AIInterpret.pubmed_client import PubMedClient
        xml = ("<PubmedArticleSet><PubmedArticle><PMID>1</PMID><ArticleTitle>Inositol Polyphosphate Multikinase "
               "(<i>IPMK</i>) in ageing</ArticleTitle><Abstract><AbstractText>The (IP<sub>3</sub>) receptor "
               "releases calcium.</AbstractText></Abstract></PubmedArticle></PubmedArticleSet>")
        paper = PubMedClient()._parse_xml(xml)[0]
        self.assertEqual(paper["title"], "Inositol Polyphosphate Multikinase (IPMK) in ageing")
        self.assertEqual(paper["abstract"], "The (IP3) receptor releases calcium.")

    def check(self, store, client, claim, pubmed=None):
        async def go():
            return await literature.check_citation(store, client, pubmed or _PubMed(), 1, claim,
                                                   asyncio.Semaphore(2), time.time() + 60)
        return asyncio.run(go())

    def store(self):
        store = literature.LiteratureStore()
        store.add({"pmid": "111", "title": "Aaa phosphorylates Bbb", "abstract": "Aaa is a kinase of the test pathway."})
        return store

    def test_a_paper_agent_of_an_ended_stage_sends_nothing(self):
        """Its thread outlives the cancelled coroutine: the stage's end
        (store.stopped) stops it before the call, and its pacer wait in the
        call runs under pacing.stopped_by the same event."""
        from src.classes.AIInterpret import pacing
        claim = "Aaa phosphorylates Bbb and drives its degradation"
        seen = []

        class _Watching(_Client):
            def complete_json(self, *args, **kwargs):
                seen.append(pacing.current_stop())
                return _Client.complete_json(self, *args, **kwargs)
        store, client = self.store(), _Watching({})
        self.check(store, client, claim)
        self.assertEqual(seen, [store.stopped], "the call's pacer wait does not end with the stage")
        store.stopped.set()
        verdict = self.check(store, client, "another claim")
        self.assertEqual((verdict["supported"], verdict.get("transient"), client.calls), (False, True, 1))

    def test_a_citation_is_kept_only_with_its_passage_from_the_paper(self):
        claim = "Aaa phosphorylates Bbb and drives its degradation"
        found = {"supported": True, "section": "results",
                 "quote": "We show that Aaa “phosphorylates” Bbb in stimulated cells, which drives its degradation.",
                 "note": "states it"}
        store, pubmed = self.store(), _PubMed()
        client = _Client({claim: found})
        verdict = self.check(store, client, claim, pubmed)
        self.assertTrue(verdict["supported"])
        self.assertEqual(verdict["section"], "results")
        self.assertEqual(verdict["quote"], "We show that Aaa “phosphorylates” Bbb in stimulated cells, "
                                           "which drives its degradation.", "the passage is the paper's own words")
        self.assertTrue(verdict["full_text"])
        self.assertEqual(self.check(store, client, claim, pubmed), verdict)
        self.assertEqual(client.calls, 1, "the same citation was checked twice")
        self.assertEqual(pubmed.fetched, ["111"], "the full text was fetched more than once")

        invented = "Aaa activates Ccc"
        client.answers[invented] = {"supported": True, "section": "results",
                                    "quote": "Aaa activates Ccc in every cell type we examined so far.", "note": ""}
        verdict = self.check(store, client, invented)
        self.assertFalse(verdict["supported"])
        self.assertIn("not in the paper", verdict["why"])

    def test_a_check_that_could_not_run_is_asked_again(self):
        store = self.store()
        client = _Client({"Aaa binds Ddd": RuntimeError("502")})
        self.assertFalse(self.check(store, client, "Aaa binds Ddd")["supported"])
        self.assertIsNone(store.verdict(1, "Aaa binds Ddd"), "a gateway error was cached as a verdict")


class _Throttled(object):
    """requests.Response double: a 429 asking for a long wait."""
    status_code, text = 429, "rate limited"

    def __init__(self, retry_after):
        self.headers = {"Retry-After": str(retry_after)}

    def raise_for_status(self):
        import requests
        err = requests.exceptions.HTTPError("HTTP 429")
        err.response = self
        raise err


class _Budgets(object):
    """A gateway that records the budget of every call and answers nothing."""

    def __init__(self):
        self.budgets = []

    def complete_json(self, messages, name, schema, parser, max_tokens=0, temperature=0.0, budget_seconds=None):
        self.budgets.append(budget_seconds)
        return {}


class StageBudgetTest(unittest.TestCase):
    def test_a_rate_limited_paper_agent_gives_up_by_the_writers_deadline(self):
        # The live failure: the paper agent's call runs on a thread that
        # asyncio.run waits for, and a 429 asked it to sleep 84 s just before
        # the Writers' deadline. With the real client and its real retry loop,
        # no wait may run past the deadline.
        from src.classes.AIInterpret import llm_client as lc
        sleeps, real_post, real_sleep = [], lc.requests.post, lc.time.sleep
        lc.requests.post = lambda *args, **kwargs: _Throttled(80)
        lc.time.sleep = sleeps.append
        try:
            client = lc.LLMClient({"api_base": "https://gateway.example/v1", "api_key": "k", "model": "m",
                                   "fallback_models": []})
            store = PaperAgentTest.store(None)

            async def go():
                return await literature.check_citation(store, client, _PubMed(), 1, "Aaa is a kinase",
                                                       asyncio.Semaphore(1), time.time() + 60)
            verdict = asyncio.run(go())
        finally:
            lc.requests.post, lc.time.sleep = real_post, real_sleep
        self.assertFalse([s for s in sleeps if s >= 60],
                         "a retry slept past the Writers' deadline: %s" % sleeps)
        self.assertFalse(verdict["supported"])
        self.assertTrue(verdict.get("transient"), "a check the gateway refused is not a verdict")

    def test_the_pipeline_does_not_wait_for_a_thread_past_its_deadline(self):
        # A thread cannot be cancelled, and asyncio.run's cleanup waits for it:
        # whatever a paper agent or a PubMed fetch is still doing when the
        # Writers' deadline passes, the sense check and the Narrator start on time.
        import contextvars
        run = contextvars.ContextVar("run", default=None)
        seen = []

        def straggler():
            seen.append(run.get())
            time.sleep(3)

        async def pipeline():
            thread = asyncio.ensure_future(asyncio.to_thread(straggler))
            await parallel._wait([thread], time.time() + 0.2, None)
            return "sealed"

        run.set("this run")
        started = time.time()
        self.assertEqual(parallel.run_pipeline(pipeline()), "sealed")
        self.assertLess(time.time() - started, 1.5, "the pipeline waited for a thread past its deadline")
        self.assertEqual(seen, ["this run"], "the run's context (its deadline) did not reach the thread")

    def test_the_results_length_follows_the_statements_kept(self):
        # A walk that kept 6 statements was refused a 368-word Results section
        # against the plan's 400: the floor asked for padding, the page got none.
        from src.classes.AIInterpret.walker import service

        class Brief(_Budgets):
            def complete_json(self, messages, *args, **kwargs):
                self.briefs = getattr(self, "briefs", []) + [messages[0]["content"]]
                return {}

        def length_rule(n, words):
            client = Brief()
            statements = [{"n": i + 1, "claim": "c%d" % i} for i in range(n)]
            service._narrate(client, "card", "chain", statements, [], None, {}, "pathway:x", {"gates": {}}, words)
            return [line for line in client.briefs[0].splitlines() if line.startswith("- Length")][0]

        self.assertEqual(length_rule(6, (400, 1200)), "- Length 300 to 1200 words.")
        self.assertEqual(length_rule(10, (400, 1200)), "- Length 400 to 1500 words.",
                         "a full set of statements keeps the plan's floor")
        # 21 kept statements, one paragraph each: 2,481 words were dropped twice
        # against the network's 2,000 and the walk had no Results section.
        self.assertEqual(length_rule(21, (800, 2000)), "- Length 800 to 3150 words.")
        self.assertEqual(length_rule(12, (800, 2000)), "- Length 600 to 2000 words.",
                         "a walk with few statements keeps the plan's ceiling")

    def test_the_paper_agent_is_given_the_time_left(self):
        client = _Client({})
        PaperAgentTest.check(None, PaperAgentTest.store(None), client, "Aaa is a kinase")
        self.assertEqual(len(client.budgets), 1)
        self.assertTrue(50 < client.budgets[0] <= 60, client.budgets)

    def test_the_sense_check_leaves_the_narrator_its_time_and_the_narrator_stops_at_the_run_end(self):
        from src.classes.AIInterpret.walker import service
        client = _Budgets()
        service._sense_pass(client, "card", "chain", [{"n": 1, "claim": "c"}], [], None, None, set(), {},
                            deadline=time.time() + 40)
        self.assertEqual(len(client.budgets), 1)
        self.assertTrue(30 < client.budgets[0] <= 40, client.budgets)

        client = _Budgets()
        checks = {"gates": {}}
        service._narrate(client, "card", "chain", [{"n": 1, "claim": "c"}], [], None, {}, "pathway:x", checks,
                         (100, 200), deadline=time.time() + 30)
        self.assertTrue(client.budgets and all(b is not None and 20 < b <= 30 for b in client.budgets),
                        client.budgets)

        from src.classes.AIInterpret.walker import narrate as narrate_mod
        client = _Budgets()
        with self.assertRaises(narrate_mod.OutOfTime):
            narrate_mod.narrate(client, "card", [{"n": 1}], "chain", "", deadline=time.time() - 1)
        self.assertEqual(client.budgets, [], "the Narrator was asked after the run was due")

    def test_a_narrator_that_ran_out_of_time_is_not_reported_as_failing_its_checks(self):
        # The page shows "ran out of time" only for a reason with "time budget"
        # in it; a Narrator that gave up at its deadline used to record "no
        # results", which the page reads as a section that failed its checks.
        import requests
        from src.classes.AIInterpret.walker import service

        class Failing(object):
            def __init__(self, exc):
                self.exc = exc

            def complete_json(self, *args, **kwargs):
                raise self.exc

        def reason(exc, deadline):
            checks = {"gates": {}}
            out = service._narrate(Failing(exc), "card", "chain", [{"n": 1, "claim": "c"}], [], None, {},
                                   "pathway:x", checks, (100, 200), deadline=deadline)
            self.assertIsNone(out)
            return checks["results"]

        def http_error(status, retry_after=2, gave_up=False):
            err = requests.exceptions.HTTPError("HTTP %d" % status)
            err.response = _Throttled(retry_after)
            err.response.status_code = status
            if gave_up:
                err.gave_up_at_deadline = True    # LLMClient: the budget ended the call
            return err

        budget_timeout = requests.exceptions.Timeout("exceeded its budget")
        budget_timeout.gave_up_at_deadline = True
        soon = time.time() + 30
        self.assertEqual(reason(budget_timeout, soon), [service.RESULTS_OUT_OF_TIME])
        self.assertEqual(reason(http_error(429, 80, gave_up=True), soon), [service.RESULTS_OUT_OF_TIME])
        self.assertEqual(reason(http_error(429), time.time() + 400), [service.RESULTS_RATE_LIMITED],
                         "a gateway that kept refusing is neither the clock nor a failed check")
        self.assertEqual(reason(http_error(500), time.time() + 400), [service.RESULTS_NO_ANSWER],
                         "a server error is not rate limiting")
        self.assertEqual(reason(requests.exceptions.Timeout("gateway hung"), time.time() + 400),
                         [service.RESULTS_NO_ANSWER], "a gateway's own timeout with time left is not the clock")
        self.assertEqual(reason(requests.exceptions.Timeout("slow"), None), [service.RESULTS_NO_ANSWER],
                         "without a deadline a timeout is the gateway's, not the run's")

        class Unreadable(object):
            def complete_json(self, *args, **kwargs):
                return {}
        checks = {"gates": {}}
        service._narrate(Unreadable(), "card", "chain", [{"n": 1, "claim": "c"}], [], None, {}, "pathway:x", checks,
                         (100, 200), deadline=soon)
        self.assertEqual(checks["results"], ["no results"], "an unreadable answer is an answer, not a silent AI")

    def test_the_client_marks_only_the_wait_the_budget_refused(self):
        # The mark narrate reads: set when the retry wait would pass the
        # deadline, absent when the retries simply ran out with time left.
        from src.classes.AIInterpret import llm_client as lc
        real_post, real_sleep = lc.requests.post, lc.time.sleep
        lc.time.sleep = lambda seconds: None
        client = lc.LLMClient({"api_base": "https://gateway.example/v1", "api_key": "k", "model": "m",
                               "fallback_models": []})
        try:
            for retry_after, budget, marked in ((80, 30, True), (2, 400, False)):
                lc.requests.post = lambda *args, **kwargs: _Throttled(retry_after)
                with self.assertRaises(lc.requests.exceptions.HTTPError) as raised:
                    client.complete([{"role": "user", "content": "x"}], budget_seconds=budget)
                self.assertEqual(bool(getattr(raised.exception, "gave_up_at_deadline", False)), marked,
                                 "Retry-After %s under a %s s budget" % (retry_after, budget))
        finally:
            lc.requests.post, lc.time.sleep = real_post, real_sleep

    def test_a_throttled_narrator_is_reported_as_rate_limited_on_the_real_client(self):
        # Every request answered 429 with a short Retry-After: the retries fit
        # the budget, run out, and the page must not blame the checks.
        from src.classes.AIInterpret import llm_client as lc
        from src.classes.AIInterpret.walker import service
        real_post, real_sleep = lc.requests.post, lc.time.sleep
        lc.requests.post = lambda *args, **kwargs: _Throttled(2)
        lc.time.sleep = lambda seconds: None
        try:
            client = lc.LLMClient({"api_base": "https://gateway.example/v1", "api_key": "k", "model": "m",
                                   "fallback_models": []})
            checks = {"gates": {}}
            service._narrate(client, "card", "chain", [{"n": 1, "claim": "c"}], [], None, {}, "pathway:x", checks,
                             (100, 200), deadline=time.time() + 400)
        finally:
            lc.requests.post, lc.time.sleep = real_post, real_sleep
        self.assertEqual(checks["results"], [service.RESULTS_RATE_LIMITED])

    def test_a_call_with_no_time_to_answer_is_not_sent(self):
        # Flooring the budget at 1 s sent calls that could only time out, each
        # pushing the stage further past its deadline; 2.5 s is under the
        # minimum a call is sent with, and over the old floor.
        from src.classes.AIInterpret.walker import service
        for left in (1, 2.5):
            client = _Budgets()
            checks = {}
            service._sense_pass(client, "card", "chain", [{"n": 1, "claim": "c"}], [], None, None, set(), checks,
                                deadline=time.time() + left)
            self.assertEqual(client.budgets, [], "the sense check was asked with %s s left" % left)
            self.assertEqual(checks["sense"], "unavailable")

    def test_a_rewrite_with_no_time_left_is_not_sent(self):
        from src.classes.AIInterpret.walker import service
        sent = []
        walker = types.SimpleNamespace(record=lambda: {"chain": []}, overlay=None)
        store = types.SimpleNamespace(papers={}, verdict=lambda *a: None)
        with patched((service, "rewrite_once", lambda *a, **k: sent.append(k) or {}),
                     (service.verify, "verify_statement", lambda *a, **k: [])):
            service._rewrite_and_recheck(None, "card", "chain", [{"n": 1, "claim": "c"}],
                                         {1: {"direction": "x"}}, walker, store, set(),
                                         deadline=time.time() + 2.5)
        self.assertEqual(sent, [], "the rewrite was sent with no time to answer")

    def test_a_sense_recheck_with_no_time_left_is_not_sent_and_the_statement_drops(self):
        from src.classes.AIInterpret.walker import service
        clock = Clock()
        asked = []
        failing = {f: {"ok": True, "note": ""} for f in service.sense_mod.FIELDS}
        failing["timing"] = {"ok": False, "note": "no timing"}

        def sense_check(client, card_text, statements, chain, budget_seconds=None, card=None):
            asked.append(budget_seconds)
            clock.t += 8
            return {s["n"]: dict(failing) for s in statements}

        statements, dropped = [{"n": 1, "claim": "c"}], []
        with patched((service, "time", clock),
                     (service.sense_mod, "sense_check", sense_check),
                     (service, "_rewrite_and_recheck", lambda client, card, chain, bad, *a, **k: {
                         s["n"]: [] for s in bad})):
            service._sense_pass(None, "card", "chain", statements, dropped, None, None, set(), {},
                                deadline=clock.t + 10)
        self.assertEqual(len(asked), 1, "the re-check was sent with no time to answer")
        self.assertEqual([d["n"] for d in dropped], [1])

    CISH = "Cish is a reporter: its fall reports the pathway down"

    def recheck(self, again, first=None):
        """_direction_pass on a stub check: the first pass (`first`, by default
        Cish objecting and Pten not) is sent back, the re-check returns
        `again`; the rewrite answers nothing. Returns the kept and dropped
        statements and the deadline the rewrite was given."""
        from src.classes.AIInterpret.walker import direction as direction_mod
        from src.classes.AIInterpret.walker import service
        first = first or [{"gene": "Cish", "consistent": False, "insensitive": False, "objections": [self.CISH]},
                          {"gene": "Pten", "consistent": True, "insensitive": False}]
        calls, rewrites = [], []

        def check(client, statements, walker, deadline=None):
            calls.append(deadline)
            if len(calls) == 1:
                return {1: first}, {1: [o for v in first for o in v.get("objections", [])]}
            return {1: again}, {}

        def rewrite(client, card, chain, failing, *args, **kwargs):
            rewrites.append(kwargs.get("deadline"))
            return {s["n"]: [] for s in failing}

        statements, dropped, checks = [{"n": 1, "claim": "c"}], [], {"gates": {}}
        deadline = time.time() + 30
        with patched((direction_mod, "direction_check", check), (service, "_rewrite_and_recheck", rewrite)):
            service._direction_pass(None, "card", "chain", statements, dropped, None, None, set(), checks,
                                    deadline=deadline)
        self.assertEqual(calls, [deadline, deadline], "a direction check ran without the stage's deadline")
        self.assertEqual(rewrites, [deadline], "the rewrite ran without the stage's deadline")
        return statements, dropped

    def test_a_statement_the_direction_recheck_did_not_answer_for_is_dropped(self):
        # Sent back for contradicting Cish, and the re-check got no answer for
        # Cish -- no time, or none from the AI service: the objection stands.
        from src.classes.AIInterpret.walker import direction as direction_mod
        for reason in (direction_mod.UNCHECKED_OUT_OF_TIME, direction_mod.UNCHECKED_NO_ANSWER):
            statements, dropped = self.recheck([{"gene": "Pten", "consistent": True, "insensitive": False},
                                                {"gene": "Cish", "consistent": True, "insensitive": False, "unchecked": reason}])
            self.assertEqual(statements, [], reason)
            self.assertIn("Cish was not checked again: " + reason, dropped[0]["why"])
            self.assertIn("Cish is a reporter", dropped[0]["why"], "the objection that stands was lost")

    def test_a_recheck_that_cleared_the_objection_keeps_the_statement(self):
        # Cish answered and agreed; Pten, which never objected, went unanswered.
        from src.classes.AIInterpret.walker import direction as direction_mod
        statements, dropped = self.recheck([{"gene": "Cish", "consistent": True, "insensitive": False},
                                            {"gene": "Pten", "consistent": True, "insensitive": False,
                                             "unchecked": direction_mod.UNCHECKED_OUT_OF_TIME}])
        self.assertEqual([s["n"] for s in statements], [1])
        self.assertEqual(dropped, [])

    def test_an_insensitivity_objection_stands_until_the_recheck_answers(self):
        from src.classes.AIInterpret.walker import direction as direction_mod
        reads_the_same = "the statement reads the same with Cish's values reversed"
        statements, dropped = self.recheck(
            [{"gene": "Cish", "consistent": True, "insensitive": False, "unchecked": direction_mod.UNCHECKED_OUT_OF_TIME}],
            first=[{"gene": "Cish", "consistent": True, "insensitive": True, "objections": [reads_the_same]}])
        self.assertEqual(statements, [], "an unanswered re-check cleared an insensitivity objection")
        self.assertIn(reads_the_same, dropped[0]["why"])

    def test_the_drop_restates_only_the_unanswered_regulators_objection(self):
        # Cbl and Cblb both object; the re-check clears Cblb and leaves Cbl
        # unanswered. "Cbl" is in "Cblb": the reason must not restate Cblb's.
        from src.classes.AIInterpret.walker import direction as direction_mod
        cbl = "Cbl is an upstream inhibitor of RTK: its fall reports the pathway up, not down"
        cblb = "Cblb is an upstream inhibitor of TCR: its fall reports the pathway up, not down"
        statements, dropped = self.recheck(
            [{"gene": "Cbl", "consistent": True, "insensitive": False, "unchecked": direction_mod.UNCHECKED_NO_ANSWER},
             {"gene": "Cblb", "consistent": True, "insensitive": False}],
            first=[{"gene": "Cbl", "consistent": False, "insensitive": False, "objections": [cbl]},
                   {"gene": "Cblb", "consistent": False, "insensitive": False, "objections": [cblb]}])
        self.assertEqual(statements, [])
        self.assertIn(cbl, dropped[0]["why"])
        self.assertNotIn("Cblb", dropped[0]["why"], "the re-check cleared Cblb's objection")

    def test_a_slot_that_frees_too_late_is_not_used_for_a_call(self):
        # The paper agent checks the time before waiting for a slot; one that
        # frees with under a call's worth left must not send a doomed call.
        clock = Clock()

        class LateSlot(object):
            async def __aenter__(self):
                clock.t += 24

            async def __aexit__(self, *exc):
                return False

        client = _Client({})
        with patched((literature, "time", clock)):
            verdict = asyncio.run(literature.check_citation(
                PaperAgentTest.store(None), client, _PubMed(), 1, "Aaa is a kinase", LateSlot(), clock.t + 26))
        self.assertEqual(client.budgets, [], "a call was sent with %s s left" % 2)
        self.assertTrue(verdict.get("transient"))


class BudgetEdgesTest(unittest.TestCase):
    """Where the budget ends: decided by the clock, never below a call's worth
    of time, and never blamed for what the gateway did with time to spare."""

    def client(self):
        from src.classes.AIInterpret import llm_client as lc
        return lc.LLMClient({"api_base": "https://gateway.example/v1", "api_key": "k", "model": "m",
                             "fallback_models": []})

    def test_a_gateway_timeout_with_time_left_is_not_the_budget(self):
        from src.classes.AIInterpret import llm_client as lc

        def hung(*args, **kwargs):
            raise lc.requests.exceptions.ConnectTimeout("gateway unreachable")
        with patched((lc.requests, "post", hung), (lc.time, "sleep", lambda seconds: None)):
            for budget, marked in ((400, False), (2, True)):
                with self.assertRaises(lc.requests.exceptions.Timeout) as raised:
                    self.client().complete([{"role": "user", "content": "x"}], budget_seconds=budget)
                self.assertEqual(lc.ran_out_of_budget(raised.exception), marked, "budget %s" % budget)

    def test_a_backoff_that_leaves_no_time_for_the_retry_is_refused(self):
        # A wait ending 0.5 s before the deadline used to be slept through,
        # and the retry sent with half a second to answer.
        from src.classes.AIInterpret import llm_client as lc
        sleeps = []
        with patched((lc.requests, "post", lambda *a, **k: _Throttled(9)), (lc.time, "sleep", sleeps.append),
                     (lc.random, "uniform", lambda a, b: 0.0)):
            with self.assertRaises(lc.requests.exceptions.HTTPError) as raised:
                self.client().complete([{"role": "user", "content": "x"}], budget_seconds=10)
        self.assertEqual(sleeps, [], "slept into the last seconds of the budget")
        self.assertTrue(lc.ran_out_of_budget(raised.exception))

    def fake_clock(self):
        clock = types.SimpleNamespace(t=1000.0)
        clock.monotonic = clock.time = lambda: clock.t
        clock.sleep = lambda seconds: setattr(clock, "t", clock.t + seconds)
        return clock

    def response(self, status, retry_after=None):
        response = _Throttled(retry_after if retry_after is not None else 0)
        response.status_code = status
        if retry_after is None:
            response.headers = {}
        return response

    def test_a_rung_that_fails_with_under_a_calls_worth_left_ends_the_call(self):
        # Model m answers 404 after 28 s of a 30 s budget: no second rung is
        # sent a 2 s call, the error carries the clock's mark -- and m is
        # marked down all the same, because the gateway said it is not served.
        from src.classes.AIInterpret import llm_client as lc
        from src.classes.AIInterpret import model_fallback
        clock, posts = self.fake_clock(), []

        def post(url, json=None, **kwargs):
            posts.append(json["model"])
            clock.t += 28
            return self.response(404)
        client = lc.LLMClient({"api_base": "https://gw.example/v1", "api_key": "k", "model": "m",
                               "fallback_models": ["m2"]})
        model_fallback.reset()
        try:
            with patched((lc.requests, "post", post), (lc, "time", clock), (model_fallback, "time", clock)):
                with self.assertRaises(lc.requests.exceptions.HTTPError) as raised:
                    client.complete([{"role": "user", "content": "x"}], budget_seconds=30)
                down = model_fallback.is_down("https://gw.example/v1", "m")
        finally:
            model_fallback.reset()
        self.assertEqual(posts, ["m"], "a rung was sent a call with 2 s left")
        self.assertTrue(lc.ran_out_of_budget(raised.exception))
        self.assertTrue(down, "a model the gateway reported as not served was not marked down")

    def test_a_timeout_the_budget_cut_short_does_not_mark_the_model_down(self):
        from src.classes.AIInterpret import llm_client as lc
        from src.classes.AIInterpret import model_fallback
        clock = self.fake_clock()

        def post(url, json=None, **kwargs):
            clock.t += kwargs["timeout"][1]            # the read runs to the budget
            raise lc.requests.exceptions.ReadTimeout("read timed out")
        model_fallback.reset()
        try:
            with patched((lc.requests, "post", post), (lc, "time", clock), (model_fallback, "time", clock)):
                with self.assertRaises(lc.requests.exceptions.Timeout) as raised:
                    self.client().complete([{"role": "user", "content": "x"}], budget_seconds=20)
                down = model_fallback.is_down("https://gateway.example/v1", "m")
        finally:
            model_fallback.reset()
        self.assertTrue(lc.ran_out_of_budget(raised.exception))
        self.assertFalse(down, "the budget, not the model, ended the call")

    def test_a_last_retry_that_fails_with_under_a_calls_worth_left_is_the_budgets(self):
        # 429 on every attempt; the waits fit, and the last answer comes with
        # 2 s left: the clock decides, so the Narrator reports running out of
        # time rather than rate limiting.
        from src.classes.AIInterpret import llm_client as lc
        clock = self.fake_clock()

        def post(url, json=None, **kwargs):
            clock.t += 5 if clock.t < 1024 else 3
            return self.response(429, 2)
        with patched((lc.requests, "post", post), (lc, "time", clock), (lc.random, "uniform", lambda a, b: 0.0)):
            with self.assertRaises(lc.requests.exceptions.HTTPError) as raised:
                self.client().complete([{"role": "user", "content": "x"}], budget_seconds=30)
        self.assertLess(1030 - clock.t, lc.MIN_CALL_SECONDS)
        self.assertTrue(lc.ran_out_of_budget(raised.exception))

    def test_the_immediate_retries_obey_the_call_minimum(self):
        # A 500 (retried streamed) or a 400 to a schema (retried without it)
        # after 8.5 s of a 10 s budget: the retry would have 1.5 s. Not sent.
        from src.classes.AIInterpret import llm_client as lc
        for status in (500, 400):
            clock, posts = self.fake_clock(), []

            def post(url, json=None, **kwargs):
                posts.append(kwargs["timeout"])
                clock.t += 8.5
                return self.response(status)
            client = self.client()
            with patched((lc.requests, "post", post), (lc, "time", clock),
                         (lc.LLMClient, "supports_schema", lambda self: True),
                         (lc.LLMClient, "_demote_schema", lambda self: None)):
                with self.assertRaises(lc.requests.exceptions.HTTPError) as raised:
                    client.complete([{"role": "user", "content": "x"}], budget_seconds=10,
                                    response_format={"type": "json_object"})
            self.assertEqual(len(posts), 1, "HTTP %d: a retry went out with 1.5 s left" % status)
            self.assertTrue(lc.ran_out_of_budget(raised.exception))

    def test_rewrite_once_forwards_its_budget(self):
        from src.classes.AIInterpret.walker import service
        client = _Budgets()
        service.rewrite_once(client, "card", "chain", [{"n": 1, "claim": "c"}],
                             {1: {"direction": {"ok": False, "note": "x"}}}, budget_seconds=12.5)
        self.assertEqual(client.budgets, [12.5])

    def test_the_sense_rewrite_gets_the_stage_deadline(self):
        from src.classes.AIInterpret.walker import service
        failing = {f: {"ok": True, "note": ""} for f in service.sense_mod.FIELDS}
        failing["timing"] = {"ok": False, "note": "no timing"}
        seen, deadline = [], time.time() + 30
        with patched((service.sense_mod, "sense_check",
                      lambda client, card_text, statements, chain, budget_seconds=None, card=None: {
                          s["n"]: dict(failing) for s in statements}),
                     (service, "_rewrite_and_recheck", lambda client, card, chain, bad, *a, **k: seen.append(
                         k.get("deadline")) or {s["n"]: [] for s in bad})):
            service._sense_pass(None, "card", "chain", [{"n": 1, "claim": "c"}], [], None, None, set(), {},
                                deadline=deadline)
        self.assertEqual(seen, [deadline])

    def test_a_paper_agent_call_that_waited_for_a_thread_gets_only_the_time_left(self):
        # PubMed fetches share the executor; a call queued behind them starts
        # late, and its budget is read when it starts, not when it was queued.
        clock = Clock()
        real_to_thread = asyncio.to_thread

        async def late_thread(fn, *args, **kwargs):
            if not isinstance(getattr(fn, "__self__", None), _PubMed):
                clock.t += 24                          # the paper agent waited 24 s for a free worker
            return await real_to_thread(fn, *args, **kwargs)
        client = _Client({})
        with patched((literature, "time", clock), (literature.asyncio, "to_thread", late_thread)):
            verdict = asyncio.run(literature.check_citation(
                PaperAgentTest.store(None), client, _PubMed(), 1, "Aaa is a kinase", asyncio.Semaphore(1),
                clock.t + 26))
        self.assertEqual(client.budgets, [], "a call was sent with 2 s left")
        self.assertTrue(verdict.get("transient"))

    def test_the_narrator_is_not_asked_with_under_a_calls_worth(self):
        from src.classes.AIInterpret.walker import narrate as narrate_mod
        client = _Budgets()
        with self.assertRaises(narrate_mod.OutOfTime):
            narrate_mod.narrate(client, "card", [{"n": 1}], "chain", "", deadline=time.time() + 2.5)
        self.assertEqual(client.budgets, [])

    def test_an_unreadable_second_answer_is_not_blamed_on_the_first_failure(self):
        import requests
        from src.classes.AIInterpret.walker import narrate as narrate_mod

        class Client(object):
            calls = 0

            def complete_json(self, *args, **kwargs):
                Client.calls += 1
                if Client.calls == 1:
                    err = requests.exceptions.HTTPError("HTTP 429")
                    err.response = _Throttled(2)
                    raise err
                return {}
        self.assertIsNone(narrate_mod.narrate(Client(), "card", [{"n": 1}], "chain", "",
                                              deadline=time.time() + 400))

    def test_the_rewrite_and_the_sense_recheck_are_given_the_time_left(self):
        from src.classes.AIInterpret.walker import service
        sent = []
        walker = types.SimpleNamespace(record=lambda: {"chain": []}, overlay=None)
        store = types.SimpleNamespace(papers={}, verdict=lambda *a: None)
        with patched((service, "rewrite_once", lambda *a, **k: sent.append(k["budget_seconds"]) or {}),
                     (service.verify, "verify_statement", lambda *a, **k: [])):
            service._rewrite_and_recheck(None, "card", "chain", [{"n": 1, "claim": "c"}], {1: {"direction": "x"}},
                                         walker, store, set(), deadline=time.time() + 30)
        self.assertTrue(len(sent) == 1 and 20 < sent[0] <= 30, sent)

        clock = Clock()
        asked = []
        failing = {f: {"ok": True, "note": ""} for f in service.sense_mod.FIELDS}
        failing["timing"] = {"ok": False, "note": "no timing"}

        def sense_check(client, card_text, statements, chain, budget_seconds=None, card=None):
            asked.append(budget_seconds)
            clock.t += 1
            return {s["n"]: dict(failing) for s in statements}
        with patched((service, "time", clock), (service.sense_mod, "sense_check", sense_check),
                     (service, "_rewrite_and_recheck", lambda client, card, chain, bad, *a, **k: {
                         s["n"]: [] for s in bad})):
            service._sense_pass(None, "card", "chain", [{"n": 1, "claim": "c"}], [], None, None, set(), {},
                                deadline=clock.t + 30)
        self.assertEqual(asked, [30, 29], "the sense check and its re-check each get the time left")


class NarratorRepairTest(_Fixture):
    def test_a_repair_the_ai_service_refused_keeps_the_draft_and_its_failed_checks(self):
        # The draft was written and failed its checks; the repair was refused.
        # The page must say the section failed, not that none was written.
        import requests
        from src.classes.AIInterpret.walker import service
        walker, _ = self.walk()

        class Client(object):
            calls = 0

            def complete_json(self, *args, **kwargs):
                Client.calls += 1
                if Client.calls == 1:
                    return {"title": "Results", "summary": "s.", "paragraphs": [{"text": "Too short.", "legs": [1]}]}
                err = requests.exceptions.HTTPError("HTTP 429")
                err.response = _Throttled(2)
                raise err
        checks = {"gates": {}}
        out = service._narrate(Client(), "card", "chain", [{"n": 1, "claim": "c", "prose": "p", "legs": [1]}], [],
                               walker, {}, "pathway:x", checks, (100, 200), deadline=time.time() + 400)
        self.assertIsNone(out)
        self.assertIsNotNone(checks.get("results_dropped"))
        self.assertEqual(checks["results"][-1],
                         "the repair was not made: the AI service was rate-limiting the Narrator's requests")
        self.assertFalse([r for r in checks["results"] if r.startswith("no Results section: ")],
                         "a draft that was written is not 'no Results section'")


class NarratorRepairCasesTest(_Fixture):
    """The Narrator's one repair: given the run's deadline, refused or out of
    time without losing the draft's own verdict, and marked when made."""
    STATEMENT = [{"n": 1, "claim": "c", "prose": "p", "legs": [1]}]
    SHORT = {"title": "Results", "summary": "s.", "paragraphs": [{"text": "Too short.", "legs": [1]}]}

    def narrate(self, answers, patches=()):
        import requests
        from src.classes.AIInterpret.walker import service
        walker, _ = self.walk()
        budgets = []

        class Client(object):
            def complete_json(self, *args, **kwargs):
                budgets.append(kwargs.get("budget_seconds"))
                answer = answers[min(len(budgets), len(answers)) - 1]
                if isinstance(answer, requests.exceptions.RequestException):
                    raise answer
                return answer
        checks = {"gates": {}}
        with patched(*patches):
            out = service._narrate(Client(), "card", "chain", self.STATEMENT, [], walker, {}, "pathway:x", checks,
                                   (100, 200), deadline=time.time() + 400)
        return out, checks, budgets

    def throttled(self, retry_after=2, gave_up=False):
        import requests
        err = requests.exceptions.HTTPError("HTTP 429")
        err.response = _Throttled(retry_after)
        if gave_up:
            err.gave_up_at_deadline = True
        return err

    def test_the_repair_is_given_the_run_deadline(self):
        out, checks, budgets = self.narrate([self.SHORT, {}])
        self.assertGreater(len(budgets), 1, "no repair was asked")
        self.assertTrue(all(b is not None and b <= 400 for b in budgets), budgets)

    def test_a_repair_that_ran_out_of_time_keeps_the_drafts_objections(self):
        out, checks, _ = self.narrate([self.SHORT, self.throttled(80, gave_up=True)])
        self.assertIsNone(out)
        self.assertIsNotNone(checks.get("results_dropped"))
        self.assertEqual(checks["results"][-1], "the repair was not made: the time budget was spent")

    def test_a_title_only_draft_keeps_its_section_when_the_repair_is_refused(self):
        from src.classes.AIInterpret.walker import service
        titles = iter([["the title claims a mechanism"]] + [[]] * 10)
        draft = {"title": "X activates Y", "summary": "s.",
                 "paragraphs": [{"text": "Body.", "legs": [1], "from_statement": 1}]}
        out, checks, _ = self.narrate(
            [draft, self.throttled()],
            [(service.verify, "verify_results", lambda *a, **k: []),
             (service.tiers, "title_outruns_body", lambda *a, **k: next(titles)),
             (service.tiers, "drop_mechanistic_sentences", lambda results: 0)])
        self.assertIsNotNone(out, "a draft whose only fault was its title lost its section: %s" % checks.get("results"))
        self.assertTrue(checks["gates"]["title"].get("fallback"))

    def test_the_repair_is_told_why_a_cited_sentence_went(self):
        """Told only "paragraph 1 drops [5]", the Narrator re-sent the sentence
        the pruner had removed, which already had [5], and the section was lost
        (hsa05219, 2026-10-28)."""
        import copy
        from src.classes.AIInterpret.walker import service
        walker, _ = self.walk()
        statement = [{"n": 1, "claim": "c", "prose": "p [5]", "legs": [1], "papers": [5],
                      "evidence": [{"ref": 5, "claim": "exclusive (p = 0.001)", "quote": "exclusive (p = 0.001)"}]}]
        draft = {"title": "Results", "summary": "s.", "paragraphs": [
            {"from_statement": 1, "legs": [1],
             "text": "Aaa and Bbb move together [e1]. Aaa and Bbb were exclusive (p = 0.004) [5]."}]}
        prompts = []

        class Client(object):
            def complete_json(self, messages, *args, **kwargs):
                prompts.append(messages[-1]["content"])
                return copy.deepcopy(draft) if len(prompts) == 1 else {}
        service._narrate(Client(), "card", "chain", statement, [], walker, {}, "pathway:x", {"gates": {}},
                         (100, 200), deadline=time.time() + 400)
        self.assertGreater(len(prompts), 1, "no repair was asked")
        self.assertIn('paragraph 1 (from statement 1): the sentence "Aaa and Bbb were exclusive (p = 0.004) [5]." '
                      'citing [5] was removed because it quotes 0.004', prompts[1])
        # [5] went with the claim it supported: the note says so, and it is not owed.
        self.assertNotIn("drops [5]", prompts[1])

    # Stored on hsa05219 on 2026-10-28, less its "(−1.58)": this walk records
    # no such value, and the unrecorded-value pruner would take that sentence first.
    BRIEF_ECHO = ("Then TP53 and back through MDM2, CDKN2A, CDK4, CDKN1A. The kept statements are about "
                  "CDKN1A down and CDKN2A/MDM2 unchanged.")

    def narrate_drafts(self, drafts, verdicts):
        """_narrate on scripted drafts and scripted verify_results answers;
        (results, checks, prompts)."""
        import copy
        from src.classes.AIInterpret.walker import service
        walker, _ = self.walk()
        prompts, verdicts = [], iter(verdicts)

        class Client(object):
            def complete_json(self, messages, *args, **kwargs):
                prompts.append(messages[-1]["content"])
                return copy.deepcopy(drafts[min(len(prompts), len(drafts)) - 1])
        checks = {"gates": {}}
        with patched((service.verify, "verify_results", lambda *a, **k: next(verdicts)),
                     (service.tiers, "title_outruns_body", lambda *a, **k: [])):
            out = service._narrate(Client(), "card", "chain", self.STATEMENT, [], walker, {}, "pathway:x", checks,
                                   (100, 200), deadline=time.time() + 400)
        return out, checks, prompts

    def test_a_leaked_summary_alone_asks_for_no_repair(self):
        """Pruned and kept: a re-narration for the summary alone put a draft
        that had passed at risk."""
        draft = {"title": "Results", "summary": self.BRIEF_ECHO,
                 "paragraphs": [{"text": "Body.", "legs": [1], "from_statement": 1}]}
        out, checks, prompts = self.narrate_drafts([draft, dict(draft, summary="Cdkn1a fell.")], [[]])
        self.assertEqual(len(prompts), 1, "the leaked summary alone asked for a repair")
        self.assertEqual((out["summary"], out["paragraphs"][0]["text"]), ("", "Body."))
        self.assertEqual(checks["results"], [])
        self.assertFalse(checks["gates"]["title"]["rewritten"])
        self.assertEqual(checks["meta_sentences_dropped"], 2)

    def test_a_repair_the_problems_ask_for_is_told_what_the_summary_lost(self):
        draft = {"title": "Results", "summary": self.BRIEF_ECHO,
                 "paragraphs": [{"text": "Body.", "legs": [1], "from_statement": 1}]}
        out, checks, prompts = self.narrate_drafts([draft, dict(draft, summary="Cdkn1a fell.")],
                                                   [["paragraph 1 is too short"], []])
        self.assertEqual(len(prompts), 2)
        self.assertIn("- paragraph 1 is too short\n", prompts[1])
        self.assertIn("- code removed 2 sentences of your summary or title that restated your instructions", prompts[1])
        self.assertEqual(out["summary"], "Cdkn1a fell.")
        self.assertTrue(checks["gates"]["title"]["rewritten"])

    def test_a_title_in_the_briefs_words_or_none_takes_the_neutral_title(self):
        from src.classes.AIInterpret.walker import tiers
        for title in ("The kept statements in walk order", "", "...", "…"):
            draft = {"title": title, "summary": "Cdkn1a fell.",
                     "paragraphs": [{"text": "Body.", "legs": [1], "from_statement": 1}]}
            out, checks, prompts = self.narrate_drafts([draft], [[]])
            self.assertEqual(len(prompts), 1, title)
            self.assertEqual(out["title"], tiers.neutral_title("Results", {}, None), title)
            self.assertEqual(checks["gates"]["title"]["fallback"], "neutral", "the record says code wrote it")
            self.assertEqual(out["summary"], "Cdkn1a fell.")
        draft["title"] = "Cdkn1a fell in the knockout"
        out, checks, _ = self.narrate_drafts([draft], [[]])
        self.assertEqual((out["title"], checks["gates"]["title"]["fallback"]), ("Cdkn1a fell in the knockout", False))

    def test_the_answer_has_no_planning_field_and_the_prose_budget(self):
        """#203's "plan" field took the whole answer on a 20-statement network
        walk and left "..." in every field a reader sees (2026-10-28)."""
        from src.classes.AIInterpret.walker import narrate as narrate_mod
        self.assertNotIn("plan", narrate_mod.RESULTS_SCHEMA["properties"])
        self.assertNotIn("plan", narrate_mod.RESULTS_SCHEMA["required"])
        self.assertNotIn("`plan`", narrate_mod.BRIEF)
        draft = {"plan": "I must produce exactly 1 fact paragraph.", "title": "Results", "summary": "Cdkn1a fell.",
                 "paragraphs": [{"text": "Body.", "legs": [1], "from_statement": 1}]}
        asked = {}

        class Client(object):
            def complete_json(self, messages, *args, **kwargs):
                asked.update(kwargs)
                return dict(draft)
        out = narrate_mod.narrate(Client(), "card", [{"n": 1}], "chain", "", words=(150, 450))
        self.assertEqual(asked["max_tokens"], 2500)
        self.assertEqual(sorted(out), ["paragraphs", "summary", "title"], "a key the schema does not name was kept")

    def test_an_answer_of_placeholders_is_asked_again_and_never_kept(self):
        """7O521E0Y0y, 20 kept statements: "..." for the summary and all 40 paragraphs."""
        from src.classes.AIInterpret.walker import narrate as narrate_mod
        dots = {"title": "Results", "summary": "...", "paragraphs": [
            {"from_statement": 1, "legs": [1], "text": "..."}, {"from_statement": None, "legs": [], "text": "…"}]}
        good = {"title": "Results", "summary": "...",
                "paragraphs": [{"from_statement": 1, "legs": [1], "text": "Cdkn1a fell [e1]."}]}
        calls = []

        class Client(object):
            def __init__(self, replies):
                self.replies = list(replies)

            def complete_json(self, *args, **kwargs):
                calls.append(1)
                return dict(self.replies.pop(0))
        out = narrate_mod.narrate(Client([dots, good]), "card", [{"n": 1}], "chain", "")
        self.assertEqual((len(calls), out["paragraphs"][0]["text"]), (2, "Cdkn1a fell [e1]."))
        self.assertEqual(out["summary"], "", "a placeholder summary is shown as none")
        # Two placeholder answers are no answer, not a section that failed its checks.
        del calls[:]
        with self.assertRaisesRegex(narrate_mod.Unanswered, "placeholders"):
            narrate_mod.narrate(Client([dots, dots]), "card", [{"n": 1}], "chain", "")
        self.assertEqual(len(calls), 2)
        # Half the paragraphs are enough to ask again; a missing summary stays missing.
        half = {"title": "Results", "paragraphs": [{"from_statement": 1, "legs": [1], "text": "Cdkn1a fell [e1]."},
                                                   {"from_statement": None, "legs": [], "text": "..."}]}
        no_summary = {"title": "Results", "paragraphs": good["paragraphs"]}
        del calls[:]
        out = narrate_mod.narrate(Client([half, no_summary]), "card", [{"n": 1}], "chain", "")
        self.assertEqual(len(calls), 2)
        self.assertNotIn("summary", out)

    def test_placeholder_answers_read_as_no_answer_on_the_page(self):
        from src.classes.AIInterpret.walker import service
        dots = {"title": "Results", "summary": "...", "paragraphs": [{"from_statement": 1, "legs": [1], "text": "..."}]}
        out, checks, budgets = self.narrate([dots])
        self.assertIsNone(out)
        self.assertEqual(checks["results"], [service.RESULTS_NO_ANSWER])
        self.assertEqual(len(budgets), 2, "asked once more, as for an unreadable answer")

    def test_a_repair_that_passes_is_kept_whatever_it_retells(self):
        """Master's rule: the repair replaces a draft that failed. A guard that
        counted retold statements its own way threw away a repair that had
        passed every check."""
        from src.classes.AIInterpret.walker import service
        statements = [{"n": 1, "claim": "c", "prose": "p", "legs": [1]}, {"n": 2, "claim": "d", "prose": "q", "legs": [1]}]
        draft = {"title": "Results", "summary": "s.", "paragraphs": [
            {"text": "Cdkn1a fell in the knockout.", "legs": [1], "from_statement": 1},
            {"text": "Foxo1 rose in the knockout.", "legs": [1], "from_statement": 2}]}
        repaired = {"title": "Results", "summary": "s.", "paragraphs": [
            {"text": "Cdkn1a fell while Foxo1 rose in the knockout.", "legs": [1], "from_statement": 1}]}
        answers, verdicts = iter([draft, repaired]), iter([["paragraph 2 cites leg e9, not on the chain"], []])
        walker, _ = self.walk()

        class Client(object):
            def complete_json(self, *args, **kwargs):
                return next(answers)
        checks = {"gates": {}}
        with patched((service.verify, "verify_results", lambda *a, **k: next(verdicts)),
                     (service.tiers, "title_outruns_body", lambda *a, **k: [])):
            out = service._narrate(Client(), "card", "chain", statements, [], walker, {}, "pathway:x", checks,
                                   (100, 200), deadline=time.time() + 400)
        self.assertEqual([p["text"] for p in out["paragraphs"]], ["Cdkn1a fell while Foxo1 rose in the knockout."])
        self.assertTrue(checks["gates"]["title"]["rewritten"])

    def test_a_title_only_repair_that_breaks_the_body_is_not_kept(self):
        """Asked for because of its title alone, a repair that fails the body's
        checks would cost a section that had none: the draft stands, with the
        title code writes, and the gate says the repair was not kept."""
        from src.classes.AIInterpret.walker import service
        draft = {"title": "X activates Y", "summary": "Cdkn1a fell.",
                 "paragraphs": [{"text": "Cdkn1a fell in the knockout.", "legs": [1], "from_statement": 1}]}
        worse = {"title": "Results", "summary": "Cdkn1a fell. The kept statements are about Cdkn1a.",
                 "paragraphs": [{"text": "The map draws this edge.", "legs": [], "from_statement": None}]}
        titles = iter([["the title claims a mechanism"]] + [[]] * 10)
        verdicts = iter([[], ["statement 1 is not covered"], []])
        out, checks, _ = self.narrate(
            [draft, worse],
            [(service.verify, "verify_results", lambda *a, **k: next(verdicts)),
             (service.tiers, "title_outruns_body", lambda *a, **k: next(titles)),
             (service.tiers, "drop_mechanistic_sentences", lambda results: 0)])
        self.assertEqual(out["paragraphs"][0]["text"], "Cdkn1a fell in the knockout.")
        self.assertEqual(out["title"], service.tiers.neutral_title("Results", {}, None))
        gate = checks["gates"]["title"]
        self.assertEqual((gate["rewritten"], gate["repair_kept"], gate["repair_problems"], gate["fallback"]),
                         (False, False, ["statement 1 is not covered"], True))
        self.assertNotIn("meta_sentences_dropped", checks, "the discarded repair's pruning is not on the record")

    # Eight words, no value, no timing word: what every check passes.
    TOGETHER = "Aaa and Bbb change together in this experiment [e1]. "
    # 7O521E0Y0y's one-statement capture (staging, 2026-10-28): [80]'s
    # confirmed passage gives no hazard ratio, so the value check removes it.
    SURVIVIN = ("In a meta-analysis of 13 studies covering 1,963 bladder cancer patients, positive survivin "
                "expression was associated with poor recurrence-free survival (HR 1.83), disease-specific "
                "survival (HR 1.72) and overall survival (HR 1.75) [%d].")

    def narrate_cited(self, texts, ref=5):
        """_narrate, every check real, on paragraphs ``texts`` all retelling one
        statement that cites [ref], whose confirmed passage holds no number;
        the repair is the same answer again. (out, checks, prompts)."""
        import copy
        from src.classes.AIInterpret.walker import service
        walker, _ = self.walk()
        statement = [{"n": 1, "claim": "c", "prose": "p [%d]" % ref, "legs": [1], "papers": [ref],
                      "evidence": [{"ref": ref, "claim": "Aaa marks poor survival", "quote": "Aaa marks poor survival"}]}]
        draft = {"title": "Results", "summary": "s.",
                 "paragraphs": [text if isinstance(text, dict) else {"from_statement": 1, "legs": [1], "text": text}
                                for text in texts]}
        prompts = []

        class Client(object):
            def complete_json(self, messages, *args, **kwargs):
                prompts.append(messages[-1]["content"])
                return copy.deepcopy(draft)
        checks = {"gates": {}}
        out = service._narrate(Client(), "card", "chain", statement, [], walker, {}, "pathway:x", checks,
                               (100, 200), deadline=time.time() + 400)
        return out, checks, prompts

    def test_a_citation_let_go_in_one_paragraph_is_still_owed_by_another(self):
        """Statement 1 told in two paragraphs: the first loses its only [5]
        sentence to the value check, the second never wrote [5]."""
        out, checks, prompts = self.narrate_cited([self.TOGETHER * 4 + "Aaa marked poor survival (HR 1.83) [5].",
                                                   self.TOGETHER * 4])
        self.assertIsNone(out)
        self.assertEqual(checks["results"], ["paragraph 2 drops [5], which its statement cites"])
        self.assertIn('paragraph 1 (from statement 1): the sentence "Aaa marked poor survival (HR 1.83) [5]." '
                      'citing [5] was removed', prompts[1])

    def test_a_citation_let_go_in_one_paragraph_and_kept_in_another_passes(self):
        out, checks, prompts = self.narrate_cited([self.TOGETHER * 4 + "Aaa marks poor survival [5].",
                                                   self.TOGETHER * 4 + "Aaa marked poor survival (HR 1.83) [5]."])
        self.assertEqual((checks["results"], len(prompts)), ([], 1))
        self.assertEqual([p["text"] for p in out["paragraphs"]],
                         [self.TOGETHER * 4 + "Aaa marks poor survival [5].", (self.TOGETHER * 4).strip()])
        self.assertEqual(checks["citations_with_pruned_sentence"], {"1": [5]})

    def test_a_citation_another_pruner_took_is_still_owed(self):
        """Only a misquoted value lets a citation go: the walker's own words and
        a stray [9] beside an owed [5] fail as on master."""
        for gone_with in ("Along the walk, Aaa marks poor survival [5].", "Aaa marks poor survival [5] [9]."):
            with self.subTest(gone_with=gone_with):
                out, checks, _ = self.narrate_cited([self.TOGETHER * 7 + gone_with])
                self.assertIsNone(out)
                self.assertEqual(checks["results"], ["paragraph 1 drops [5], which its statement cites"])
                self.assertNotIn("citations_with_pruned_sentence", checks)

    def test_the_only_sentence_citing_80_goes_and_the_section_stays(self):
        """One pruned sentence must not cost the section: master refused this
        one for lacking [80]. The record says what was let go."""
        out, checks, prompts = self.narrate_cited([self.TOGETHER * 7 + self.SURVIVIN % 80], ref=80)
        self.assertEqual((checks["results"], len(prompts)), ([], 1))
        self.assertEqual(out["paragraphs"][0]["text"], (self.TOGETHER * 7).strip())
        self.assertEqual(checks["citations_with_pruned_sentence"], {"1": [80]})
        self.assertEqual(checks["misquoted_sentences_dropped"], 1)

    def test_a_mark_never_leaves_the_checks_and_no_answer_sets_one(self):
        """The marks are the checks' own state: not in the section returned,
        the record or a dropped draft. A paragraph that wrote one itself still
        owes [5]."""
        out, checks, _ = self.narrate_cited([self.TOGETHER * 7 + self.SURVIVIN % 5])
        self.assertIsNotNone(out)
        self.assertNotIn(verify.LET_GO, json.dumps([out, checks]))
        _, checks, _ = self.narrate_cited([{"from_statement": 1, "legs": [1], "text": self.TOGETHER * 7,
                                            verify.LET_GO: [5]}])
        self.assertEqual(checks["results"], ["paragraph 1 drops [5], which its statement cites"])
        self.assertIsNotNone(checks.get("results_dropped"))
        self.assertNotIn(verify.LET_GO, json.dumps(checks))

    def test_a_repaired_section_says_it_was_rewritten(self):
        from src.classes.AIInterpret.walker import service
        verdicts = iter([["paragraph 1 is too short"], [], [], []])
        draft = {"title": "Results", "summary": "s.",
                 "paragraphs": [{"text": "Body.", "legs": [1], "from_statement": 1}]}
        out, checks, _ = self.narrate(
            [draft],
            [(service.verify, "verify_results", lambda *a, **k: next(verdicts)),
             (service.tiers, "title_outruns_body", lambda *a, **k: [])])
        self.assertIsNotNone(out)
        self.assertTrue(checks["gates"]["title"]["rewritten"])

    # ---- a statement no paragraph retells gets its own prose ----------------
    # M3vf2UD7Ed (S. mutans network, 2026-10-29): draft and repair both failed
    # on "statement 6 is not covered" alone, and the 15-statement walk lost
    # its Results section.
    def narrate_uncovered(self, paragraphs, prose2=None, repair=None):
        """_narrate, every check real but the title's, on two statements and a
        draft of ``paragraphs`` (the repair answers the same, or raises
        ``repair``, or answers ``repair``'s paragraphs). (out, checks, prompts)."""
        import copy
        from src.classes.AIInterpret.walker import service
        walker, _ = self.walk()
        statements = [{"n": 1, "claim": "c1", "prose": self.TOGETHER * 4, "legs": [1]},
                      {"n": 2, "claim": "c2", "prose": prose2 or self.TOGETHER * 4, "legs": [1]}]
        draft = {"title": "Results", "summary": "s.", "paragraphs": paragraphs}
        prompts = []

        class Client(object):
            def complete_json(self, messages, *args, **kwargs):
                prompts.append(messages[-1]["content"])
                if len(prompts) > 1 and isinstance(repair, Exception):
                    raise repair
                if len(prompts) > 1 and repair is not None:
                    return copy.deepcopy(dict(draft, paragraphs=repair))
                return copy.deepcopy(draft)
        checks = {"gates": {}}
        with patched((service.tiers, "title_outruns_body", lambda *a, **k: [])):
            out = service._narrate(Client(), "card", "chain", statements, [], walker, {}, "pathway:x", checks,
                                   (100, 200), deadline=time.time() + 400)
        return out, checks, prompts

    def test_an_uncovered_statement_gets_its_own_prose_and_the_section_stays(self):
        out, checks, prompts = self.narrate_uncovered(
            [{"from_statement": 1, "legs": [1], "text": self.TOGETHER * 13},
             {"from_statement": None, "legs": [], "text": "The map then turns to the next gene."}])
        self.assertEqual(len(prompts), 2, "the model repair is asked first")
        self.assertIsNotNone(out, checks.get("results"))
        self.assertEqual(checks["results"], [])
        self.assertEqual(checks["results_repaired"], [{"statement": 2, "action": "inserted its own prose"}])
        # after statement 1's paragraph, so the link still leads to what follows it
        self.assertEqual([p["from_statement"] for p in out["paragraphs"]], [1, 2, None])
        inserted = out["paragraphs"][1]
        self.assertEqual((inserted["from_statement"], inserted["legs"], inserted["text"].strip()),
                         (2, [1], (self.TOGETHER * 4).strip()))

    def test_an_uncovered_statement_is_inserted_when_the_repair_could_not_be_had(self):
        out, checks, _ = self.narrate_uncovered([{"from_statement": 1, "legs": [1], "text": self.TOGETHER * 13}],
                                                repair=self.throttled())
        self.assertIsNotNone(out, checks.get("results"))
        self.assertEqual(checks["results"], [])
        self.assertEqual([p["from_statement"] for p in out["paragraphs"]], [1, 2])

    def test_uncovered_beside_another_problem_still_drops_the_section(self):
        out, checks, _ = self.narrate_uncovered(
            [{"from_statement": 1, "legs": [1], "text": self.TOGETHER * 13 + "Then Ccc follows [e99]."}])
        self.assertIsNone(out)
        self.assertIn("statement 2 is not covered", checks["results"])
        self.assertTrue(any("e99" in problem for problem in checks["results"]), checks["results"])
        self.assertNotIn("results_repaired", checks)

    def test_inserted_prose_that_fails_a_check_drops_the_section(self):
        out, checks, _ = self.narrate_uncovered([{"from_statement": 1, "legs": [1], "text": self.TOGETHER * 13}],
                                                prose2=self.TOGETHER * 4 + "Then Ccc follows [e99].")
        self.assertIsNone(out)
        self.assertEqual(checks["results"], ["statement 2 is not covered"])
        self.assertNotIn("results_repaired", checks)
        self.assertEqual([p["from_statement"] for p in checks["results_dropped"]["paragraphs"]], [1],
                         "the dropped draft is the Narrator's, not the patched copy")

    def test_inserted_prose_goes_through_the_draft_pruners(self):
        """A sentence of the statement's prose the jargon pruner removes goes,
        and is counted, exactly as in a draft."""
        out, checks, _ = self.narrate_uncovered([{"from_statement": 1, "legs": [1], "text": self.TOGETHER * 13}],
                                                prose2=self.TOGETHER * 4 + "The walk then reached Ccc.")
        self.assertIsNotNone(out, checks.get("results"))
        self.assertEqual(out["paragraphs"][1]["text"], (self.TOGETHER * 4).strip())
        self.assertEqual(checks["jargon_sentences_dropped"], 1)

    # ---- ... and a section short only for want of those paragraphs ----------
    # vRmKBo4E60 re-run (mmu00230, 2026-10-29): dropped on statements 3 and 4
    # not covered and "290 words; between 300 and 1200 are required". Here the
    # range is (100, 300) and TOGETHER counts 9 words.
    WORD_COUNT = r"^\d+ words; between 100 and 300 are required$"

    def test_an_uncovered_statement_in_a_short_section_is_inserted_and_the_length_resolved(self):
        out, checks, prompts = self.narrate_uncovered([{"from_statement": 1, "legs": [1],
                                                        "text": self.TOGETHER * 10}])
        self.assertEqual(len(prompts), 2, "the model repair is asked first")
        self.assertIsNotNone(out, checks.get("results"))
        self.assertEqual(checks["results"], [])
        self.assertEqual([p["from_statement"] for p in out["paragraphs"]], [1, 2])
        repaired = checks["results_repaired"]
        self.assertEqual(repaired[0], {"statement": 2, "action": "inserted its own prose"})
        self.assertEqual(len(repaired), 2, repaired)
        self.assertEqual(repaired[1]["action"], "resolved by the inserted paragraphs")
        self.assertRegex(repaired[1]["problem"], self.WORD_COUNT)
        self.assertLess(int(repaired[1]["problem"].split()[0]), 100)

    def test_an_uncovered_statement_in_a_long_section_drops_it(self):
        """Inserting prose cannot shorten a section: too many words is never
        mended, so it is dropped with its problems as the checks wrote them,
        and no prose is inserted to find that out."""
        from src.classes.AIInterpret.walker import service
        inserted = []
        own_prose = service.own_prose_paragraphs
        with patched((service, "own_prose_paragraphs", lambda *a: inserted.append(a) or own_prose(*a))):
            out, checks, _ = self.narrate_uncovered([{"from_statement": 1, "legs": [1],
                                                      "text": self.TOGETHER * 34}])
        self.assertEqual(inserted, [])
        self.assertIsNone(out)
        self.assertEqual(checks["results"][0], "statement 2 is not covered")
        self.assertEqual(len(checks["results"]), 2, checks["results"])
        self.assertRegex(checks["results"][1], self.WORD_COUNT)
        self.assertGreater(int(checks["results"][1].split()[0]), 300)
        self.assertNotIn("results_repaired", checks)

    def test_inserted_prose_that_leaves_the_section_short_drops_it(self):
        out, checks, _ = self.narrate_uncovered([{"from_statement": 1, "legs": [1], "text": self.TOGETHER * 6}])
        self.assertIsNone(out)
        self.assertEqual(checks["results"][0], "statement 2 is not covered")
        self.assertEqual(len(checks["results"]), 2, checks["results"])
        self.assertRegex(checks["results"][1], self.WORD_COUNT)
        self.assertNotIn("results_repaired", checks)
        self.assertEqual([p["from_statement"] for p in checks["results_dropped"]["paragraphs"]], [1],
                         "the dropped draft is the Narrator's, not the patched copy")

    def test_only_a_count_under_the_fewest_words_reads_as_too_few(self):
        from src.classes.AIInterpret.walker import verify
        self.assertTrue(verify.too_few_words("290 words; between 300 and 1200 are required"))
        self.assertFalse(verify.too_few_words("1300 words; between 300 and 1200 are required"))
        self.assertFalse(verify.too_few_words("statement 3 is not covered"))
        self.assertFalse(verify.too_few_words("290 words; between 300 and 1200 are required, and more"))
        self.assertEqual(verify.WORD_COUNT % (290, 300, 1200), "290 words; between 300 and 1200 are required",
                         "the text the page shows is unchanged")

    # ---- a paragraph from a statement not kept goes; a worse repair does not
    # u36I21KMxV (human, adj.p.Value, network walk, 2026-10-29): the draft's
    # one problem was "paragraph 28 comes from statement 15, which was not
    # kept", the repair came back with 22, it was adopted, and the 15-statement
    # walk lost its Results.
    NOT_KEPT_DRAFT = [{"from_statement": 1, "legs": [1], "text": TOGETHER * 7},
                      {"from_statement": 2, "legs": [1], "text": TOGETHER * 6},
                      {"from_statement": 15, "legs": [1], "text": TOGETHER * 2}]
    # statement 2 not covered and a leg off the chain: two problems
    WORSE_REPAIR = [{"from_statement": 1, "legs": [1], "text": TOGETHER * 13 + "Then Ccc follows [e99]."}]
    NOT_KEPT = "paragraph 3 comes from statement 15, which was not kept"

    def test_a_repair_worse_than_the_draft_is_not_kept_and_the_unkept_paragraph_goes(self):
        out, checks, prompts = self.narrate_uncovered(self.NOT_KEPT_DRAFT, repair=self.WORSE_REPAIR)
        self.assertEqual(len(prompts), 2, "the model repair is asked first")
        self.assertIsNotNone(out, checks.get("results"))
        self.assertEqual(checks["results"], [])
        self.assertEqual([p["from_statement"] for p in out["paragraphs"]], [1, 2])
        self.assertEqual(checks["results_repaired"],
                         [{"paragraph": 3, "action": "removed: its statement was not kept"}])
        not_kept = checks["results_repair_not_kept"]
        self.assertEqual(not_kept["draft_problems"], [self.NOT_KEPT])
        self.assertEqual(len(not_kept["repair_problems"]), 2, not_kept)
        self.assertIn("statement 2 is not covered", not_kept["repair_problems"])
        gate = checks["gates"]["title"]
        self.assertEqual((gate["pass"], gate["rewritten"], gate["repair_kept"]), (True, False, False))

    def test_a_repair_with_fewer_problems_than_the_draft_is_kept(self):
        out, checks, _ = self.narrate_uncovered(self.WORSE_REPAIR, repair=self.NOT_KEPT_DRAFT)
        self.assertIsNotNone(out, checks.get("results"))
        self.assertEqual([p["from_statement"] for p in out["paragraphs"]], [1, 2])
        self.assertTrue(checks["gates"]["title"]["rewritten"])
        self.assertNotIn("repair_kept", checks["gates"]["title"])
        self.assertNotIn("results_repair_not_kept", checks)
        self.assertEqual(checks["results_repaired"],
                         [{"paragraph": 3, "action": "removed: its statement was not kept"}])

    def test_a_repair_with_as_many_problems_as_the_draft_is_kept(self):
        from src.classes.AIInterpret.walker import service
        repair = [{"from_statement": 1, "legs": [1], "text": "The repair's paragraph."}]
        verdicts = iter([["paragraph 1 cites leg e9, not on the chain"],
                         ["paragraph 1 cites leg e8, not on the chain"]])
        with patched((service.verify, "verify_results", lambda *a, **k: next(verdicts))):
            out, checks, _ = self.narrate_uncovered([{"from_statement": 1, "legs": [1], "text": "The draft's."}],
                                                    repair=repair)
        self.assertIsNone(out)
        self.assertEqual(checks["results"], ["paragraph 1 cites leg e8, not on the chain"])
        self.assertEqual(checks["results_dropped"]["paragraphs"][0]["text"], "The repair's paragraph.")
        self.assertNotIn("results_repair_not_kept", checks)

    def test_a_paragraph_not_kept_beside_another_problem_drops_the_section(self):
        first = dict(self.NOT_KEPT_DRAFT[0], text=self.TOGETHER * 7 + "Then Ccc follows [e99].")
        draft = [first] + self.NOT_KEPT_DRAFT[1:]
        out, checks, _ = self.narrate_uncovered(draft)
        self.assertIsNone(out)
        self.assertIn(self.NOT_KEPT, checks["results"])
        self.assertTrue(any("e99" in problem for problem in checks["results"]), checks["results"])
        self.assertNotIn("results_repaired", checks)
        self.assertEqual([p["from_statement"] for p in checks["results_dropped"]["paragraphs"]], [1, 2, 15],
                         "the dropped draft is the Narrator's, not the patched copy")

    def test_what_code_mends_is_read_from_the_problems_the_checks_write(self):
        from src.classes.AIInterpret.walker import verify
        self.assertEqual(verify.NOT_KEPT % (28, 15), "paragraph 28 comes from statement 15, which was not kept",
                         "the text the page shows is unchanged")
        short = verify.WORD_COUNT % (90, 100, 300)
        self.assertEqual(verify.mendable_by_code([verify.NOT_KEPT % (28, 15), verify.NOT_KEPT % (3, "S1"),
                                                  verify.UNCOVERED % 12, short]),
                         {"uncovered": [12], "not_kept": [28, 3], "short": [short]})
        self.assertIsNone(verify.mendable_by_code([verify.NOT_KEPT % (28, 15), "paragraph 1 drops [2], which its "
                                                   "statement cites"]))
        self.assertIsNone(verify.mendable_by_code([short]), "nothing to insert or remove")
        self.assertIsNone(verify.mendable_by_code([]))


class _Gateway(object):
    """requests.Response double for a 200 carrying ``content``, or an error status."""
    headers = {}

    def __init__(self, content="", status=200):
        self.status_code, self.text, self._content = status, content, content

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            err = requests.exceptions.HTTPError("HTTP %d" % self.status_code)
            err.response = self
            raise err

    def json(self):
        return {"choices": [{"message": {"content": self._content}}]}


class NarratorFieldCapsTest(unittest.TestCase):
    """iwfy4Udv2m's final re-walk (19 statements, 2026-10-29): the summary
    restated the brief for 61,216 characters, the JSON was cut off at the
    token cap and the walk stored no Results. Each free-text field is capped
    in the schema, and one cut at its cap loses only its unfinished sentence."""

    # Whole sentences as stored sections write them, spacing included: what
    # comes before the cut must survive byte for byte.
    WHOLE = "Cdkn1a fell (−1.20) [e1].  Ccl2 rose (+0.84) [e2].\nTnf rose at 6 h [e3]."
    UNFINISHED = "Bbb fell while Ccc rose and Ddd held "

    def cut_at(self, cap, whole=WHOLE):
        """``whole`` then a sentence that never ends, exactly ``cap`` characters."""
        return (whole + " " + self.UNFINISHED * (cap // len(self.UNFINISHED) + 1))[:cap]

    def narrate(self, draft):
        """narrate()'s answer to one stub reply, and the schema it was asked with."""
        from src.classes.AIInterpret.walker import narrate as narrate_mod
        asked = []

        class Client(object):
            def complete_json(self, messages, name, schema, parser, **kwargs):
                asked.append(schema)
                return json.loads(json.dumps(draft))
        return narrate_mod.narrate(Client(), "card", [{"n": 1}, {"n": 2}], "chain", ""), asked[0]

    def paragraphs(self, *texts):
        return [{"from_statement": n, "legs": [n], "text": text} for n, text in enumerate(texts, 1)]

    def test_the_schema_caps_every_free_text_field(self):
        from src.classes.AIInterpret.walker import narrate as narrate_mod
        _, schema = self.narrate({"title": "t", "summary": "s.", "paragraphs": self.paragraphs("A.", "B.")})
        self.assertIs(schema, narrate_mod.RESULTS_SCHEMA)
        props = schema["properties"]
        self.assertEqual((props["title"]["maxLength"], props["summary"]["maxLength"],
                          props["paragraphs"]["items"]["properties"]["text"]["maxLength"]),
                         (narrate_mod.TITLE_MAX_CHARS, narrate_mod.SUMMARY_MAX_CHARS,
                          narrate_mod.PARAGRAPH_MAX_CHARS))
        # above the longest field the 2026-10-28/29 survey stored (196, 1,146, 1,708)
        self.assertGreater(narrate_mod.TITLE_MAX_CHARS, 196)
        self.assertGreater(narrate_mod.SUMMARY_MAX_CHARS, 1146)
        self.assertGreater(narrate_mod.PARAGRAPH_MAX_CHARS, 2 * 1708)

    def test_a_summary_cut_at_its_cap_keeps_its_complete_sentences(self):
        from src.classes.AIInterpret.walker import narrate as narrate_mod
        summary = self.cut_at(narrate_mod.SUMMARY_MAX_CHARS)
        self.assertEqual(len(summary), narrate_mod.SUMMARY_MAX_CHARS)
        out, _ = self.narrate({"title": "t", "summary": summary, "paragraphs": self.paragraphs("A.", "B.")})
        self.assertEqual(out["summary"], self.WHOLE)

    def test_a_summary_at_its_cap_with_no_complete_sentence_is_none(self):
        from src.classes.AIInterpret.walker import narrate as narrate_mod
        summary = (self.UNFINISHED * 100)[:narrate_mod.SUMMARY_MAX_CHARS]
        out, _ = self.narrate({"title": "t", "summary": summary, "paragraphs": self.paragraphs("A.", "B.")})
        self.assertEqual(out["summary"], "")

    def test_a_paragraph_cut_at_its_cap_keeps_its_complete_sentences(self):
        from src.classes.AIInterpret.walker import narrate as narrate_mod
        cap = narrate_mod.PARAGRAPH_MAX_CHARS
        hopeless = (self.UNFINISHED * 200)[:cap]
        out, _ = self.narrate({"title": "t", "summary": "Tnf rose.",
                               "paragraphs": self.paragraphs(self.cut_at(cap), hopeless, "Il6 rose [e4].")})
        self.assertEqual([p["text"] for p in out["paragraphs"]], [self.WHOLE, hopeless, "Il6 rose [e4]."],
                         "a paragraph with no complete sentence is left for the verifier")
        self.assertEqual([p["from_statement"] for p in out["paragraphs"]], [1, 2, 3])

    def test_fields_under_or_over_the_cap_are_untouched(self):
        """Under it: the model finished the field, even mid-sentence. Over it:
        an endpoint that took no schema wrote it whole."""
        from src.classes.AIInterpret.walker import narrate as narrate_mod
        for summary_len, text_len in ((narrate_mod.SUMMARY_MAX_CHARS - 1, narrate_mod.PARAGRAPH_MAX_CHARS - 1),
                                      (narrate_mod.SUMMARY_MAX_CHARS + 1, narrate_mod.PARAGRAPH_MAX_CHARS + 1),
                                      (len(self.WHOLE) + 20, len(self.WHOLE) + 20)):
            draft = {"title": "t", "summary": self.cut_at(summary_len),
                     "paragraphs": self.paragraphs(self.cut_at(text_len), "Il6 rose [e4].")}
            out, _ = self.narrate(draft)
            self.assertEqual(out, draft, (summary_len, text_len))

    def test_a_title_at_its_cap_is_left_to_the_title_gate(self):
        from src.classes.AIInterpret.walker import narrate as narrate_mod
        title = self.cut_at(narrate_mod.TITLE_MAX_CHARS)
        out, _ = self.narrate({"title": title, "summary": "Tnf rose.", "paragraphs": self.paragraphs("A.", "B.")})
        self.assertEqual(out["title"], title)

    def test_a_normal_answer_passes_through_as_before(self):
        draft = {"title": "Cdkn1a fell in the knockout", "summary": self.WHOLE,
                 "paragraphs": [{"from_statement": 1, "legs": [1], "text": self.WHOLE},
                                {"from_statement": None, "legs": [], "text": "The map draws Ccl2 activating Tnf."},
                                {"from_statement": 2, "legs": [2, 3], "text": "Tnf rose at 6 h [e3]."}]}
        out, _ = self.narrate(draft)
        self.assertEqual(out, draft)

    def test_an_endpoint_that_rejects_the_capped_schema_still_answers(self):
        """complete_json's fallback: a 400 to the schema is asked again with
        none, and the free reply, a summary over the cap included, is read
        by the embedded-JSON parser and kept whole."""
        from src.classes.AIInterpret import llm_client as lc
        from src.classes.AIInterpret.walker import narrate as narrate_mod
        api_base = "https://caps-rejected.example/v1"
        summary = (self.WHOLE + " ") * (narrate_mod.SUMMARY_MAX_CHARS // len(self.WHOLE) + 1) + "Il6 rose."
        draft = {"title": "t", "summary": summary, "paragraphs": self.paragraphs("Ccl2 rose [e2].", "Tnf rose [e3].")}
        posts = []

        def post(url, **kwargs):
            posts.append(kwargs["json"])
            if "response_format" in kwargs["json"]:
                return _Gateway("maxLength is not supported", status=400)
            return _Gateway("Here is the section:\n```json\n%s\n```" % json.dumps(draft))
        client = lc.LLMClient({"api_base": api_base, "api_key": "k", "model": "m", "fallback_models": []})
        try:
            with patched((lc.requests, "post", post)):
                out = narrate_mod.narrate(client, "card", [{"n": 1}, {"n": 2}], "chain", "")
        finally:
            with lc._SCHEMA_SUPPORT_LOCK:
                lc._SCHEMA_SUPPORT.pop(api_base, None)
        self.assertEqual(posts[0]["response_format"]["json_schema"]["schema"]["properties"]["summary"]["maxLength"],
                         narrate_mod.SUMMARY_MAX_CHARS)
        self.assertNotIn("response_format", posts[1])
        self.assertGreater(len(summary), narrate_mod.SUMMARY_MAX_CHARS)
        self.assertEqual(out, draft)


class PipelineCleanupTest(unittest.TestCase):
    """run_pipeline returns at once, yet leaves nothing half-unwound."""

    def test_a_task_left_pending_is_cancelled_not_awaited(self):
        async def pipeline():
            asyncio.ensure_future(asyncio.sleep(3))
            return "sealed"
        started = time.time()
        self.assertEqual(parallel.run_pipeline(pipeline()), "sealed")
        self.assertLess(time.time() - started, 1.5)

    def test_a_cancelled_task_finishes_unwinding(self):
        cleaned = []

        async def straggler():
            try:
                await asyncio.sleep(30)
            finally:
                await asyncio.sleep(0.01)          # an unwind of more than one step (closing a stream)
                cleaned.append(True)

        async def pipeline():
            asyncio.ensure_future(straggler())
            await asyncio.sleep(0)
            return "sealed"
        parallel.run_pipeline(pipeline())
        self.assertEqual(cleaned, [True])

    def test_an_unfinished_async_generator_is_closed(self):
        closed = []

        async def gen():
            try:
                yield 1
                yield 2
            finally:
                closed.append(True)

        async def pipeline():
            agen = gen()
            await agen.__anext__()
            pipeline.agen = agen                   # alive past the loop
            return "sealed"
        parallel.run_pipeline(pipeline())
        self.assertEqual(closed, [True])

    def test_the_loop_is_closed(self):
        loops = []

        async def pipeline():
            loops.append(asyncio.get_running_loop())
            return "sealed"
        parallel.run_pipeline(pipeline())
        self.assertTrue(loops[0].is_closed())


class ResultsNoteWiringTest(unittest.TestCase):
    """The note under a missing Results section names "Walk again" only where
    that button is drawn: the Step 4 column for a user who may edit, never
    the AI panel, which has no such control."""
    VIEWS = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../PaintomicsClient/public_html/app/view/"
                                                                    "PathwayAcquisitionViews"))

    def source(self, name):
        with open(os.path.join(self.VIEWS, name), encoding="utf-8") as handle:
            return handle.read()

    def test_the_hint_follows_the_button(self):
        walk = self.source("PA_Step4WalkView.js")
        self.assertIn('(rerun ? "; Walk again to try for one." : ".")', walk)
        self.assertIn("var rerun = !!(options && options.canRerun);", walk)
        # The Results reach the page only through paWalkAppendText, shown or
        # opened on request, with the call site's options.
        self.assertIn("parent.appendChild(paWalkResultsNode(view, options));", walk)
        self.assertEqual(walk.count("paWalkResultsNode("), 2, "one definition, one call (paWalkAppendText)")
        self.assertIn("var textOptions = {onLeg: onLeg, canRerun: this.canEdit()};", walk)
        self.assertIn("if (this.canEdit()) {\n\t\t\tvar again = paWalkEl(\"a\", \"button btn-default pa-walk-again\"",
                      walk, "the button and the hint no longer share one condition")
        self.assertEqual(walk.count("Walk again to try for one"), 1, "the hint is built once, under canRerun")
        self.assertEqual(walk.count("+ standAlone"), 3, "every no-section note ends with the same rerun hint")
        panel = self.source("PA_AIInterpretView.js")
        calls = [line for line in panel.splitlines()
                 if ("paWalkAppendText(" in line or "paWalkBlockedNode(" in line) and "typeof" not in line]
        self.assertEqual(len(calls), 2)
        self.assertFalse([line for line in calls if "canRerun" in line], "the AI panel has no Walk again button")

    def test_a_held_back_walk_opens_on_request_at_both_call_sites(self):
        walk = self.source("PA_Step4WalkView.js")
        panel = self.source("PA_AIInterpretView.js")
        # Each call site: the passing branch and the held-back one hand the
        # same options to the shared helpers. The Walk column, which
        # re-renders, also hands a map it keeps, so a re-render of the same
        # walk keeps it open; the AI panel builds its bubble once and keeps none.
        self.assertIn("\t\t\tpaWalkAppendText(root, view, textOptions);\n\t\t} else {\n"
                      "\t\t\troot.appendChild(paWalkBlockedNode(view, textOptions, this.revealed));", walk)
        self.assertIn("this.revealed = {};", walk)
        self.assertIn("            paWalkAppendText(bubble, view, {onLeg: focusLeg});\n        } else {\n", panel)
        self.assertIn("            bubble.appendChild(paWalkBlockedNode(view, {onLeg: focusLeg}));", panel)
        self.assertNotIn("revealedWalks", panel)
        self.assertIn("paWalkAppendText", panel.splitlines()[0], "listed in the /* global */ header")
        # The revealed branch is the same helper, behind a real button, and
        # the key is one sealed walk.
        self.assertIn("paWalkAppendText(box, view, options);", walk)
        self.assertIn('paWalkEl("button", "button btn-default pa-walk-reveal", "Show the interpretation anyway");', walk)
        self.assertIn('reveal.type = "button";', walk)
        self.assertIn('warning.setAttribute("role", "note");', walk)
        self.assertIn("[view.job, view.scope, view.sealed_at]", walk)
        # An untestable check is its own chip state and counts as not cleared
        # where it blocks (the network walk).
        self.assertIn('if (gate.untestable === true) { return "untested"; }', walk)
        self.assertIn('return state === "fail" || (state === "untested" && gate.advisory !== true);', walk)
        # ...and its reason line wears the chip's amber, not a failure's red.
        self.assertIn('"pa-walk-gate-why" + (line.state === "fail" ? "" : " is-" + line.state)', walk)
        with open(os.path.join(self.VIEWS, "../../../resources/css/graph-walk.css"), encoding="utf-8") as handle:
            self.assertRegex(handle.read(), r"\.pa-walk-gate-why\.is-untested,\s*\.pa-walk-gate-why\.is-advisory "
                                            r"\{\s*color: var\(--pa-walk-caution-ink\);")
        for source in (walk, panel):
            self.assertNotRegex(source, r"\b(alert|confirm|prompt)\(", "a modal dialog blocks the page")

    def test_an_advisory_check_is_a_caveat_that_hides_nothing(self):
        # Check 1 on a pathway walk (service.advisory_gates): an amber "!"
        # chip, a reason line that says it hid nothing, and no part in the
        # "Not shown by default" note. The AI panel (network) has no such gate.
        walk = self.source("PA_Step4WalkView.js")
        self.assertIn('return gate.advisory === true ? "advisory" : "fail";', walk)
        self.assertIn('var caveat = (state === "untested" || state === "advisory") && gate.advisory === true;', walk)
        self.assertIn('(caveat ? "Advisory on a pathway walk, hides nothing. " : "")', walk)
        self.assertIn('(caveat ? " (advisory on a pathway walk, hides nothing)" : "")', walk)
        self.assertIn('if (state === "fail" || state === "untested" || state === "advisory") {', walk)
        # the blocked note counts only the gates that held the text back
        self.assertIn("\t\treturn paWalkGateBlocks(gates[entry[0]]);", walk)
        self.assertEqual(walk.count("paWalkFailedGates(view)"), 2, "one definition, one caller: the blocked note")
        with open(os.path.join(self.VIEWS, "../../../resources/css/graph-walk.css"), encoding="utf-8") as handle:
            css = handle.read()
        self.assertRegex(css, r"\.pa-walk-gate\.is-untested,\s*\.pa-walk-gate\.is-advisory \{\s*"
                              r"background: var\(--pa-walk-caution-bg\);")
        self.assertRegex(css, r'\.pa-walk-gate\.is-advisory::before \{\s*content: "!";')

    def test_a_currency_leg_is_a_plain_failure_whatever_else_the_gate_says(self):
        # A leg through ATP, water or NAD fails check 1 outright: red, and on
        # a pathway walk still a block. The currency test comes before the
        # untestable and advisory ones, so neither can turn it amber.
        walk = self.source("PA_Step4WalkView.js")
        body = walk[walk.index("function paWalkGateState(gate) {"):walk.index("function paWalkGateBlocks(gate) {")]
        currency = body.index('if (Number(gate.currency_legs) > 0) { return "fail"; }')
        self.assertLess(currency, body.index('if (gate.untestable === true) { return "untested"; }'))
        self.assertLess(currency, body.index('return gate.advisory === true ? "advisory" : "fail";'))
        # a "fail" always blocks, advisory flag or not
        self.assertIn('return state === "fail" || (state === "untested" && gate.advisory !== true);', walk)

    def test_the_untested_hover_says_which_case_it_is(self):
        walk = self.source("PA_Step4WalkView.js")
        self.assertIn('return "Could not be tested: " + (typeof gate.relevant === "number" && '
                      'gate.relevant < PA_WALK_MODULE_MIN', walk)
        self.assertIn('? "fewer than " + PA_WALK_MODULE_MIN + " relevant nodes are on this graph"', walk)
        self.assertIn(': "no " + PA_WALK_MODULE_MIN + " relevant nodes are connected to one another on this graph")',
                      walk)
        from src.classes.AIInterpret.walker import null as null_mod
        self.assertIn("var PA_WALK_MODULE_MIN = %d;" % null_mod.MODULE_MIN_RELEVANT, walk)

    def test_the_notes_read_the_servers_reasons(self):
        from src.classes.AIInterpret.walker import service
        walk = self.source("PA_Step4WalkView.js")
        for reason, pattern in ((service.RESULTS_OUT_OF_TIME, "/^no Results section: .*time budget/"),
                                (service.RESULTS_RATE_LIMITED, "/^no Results section: .*rate-limiting/"),
                                (service.RESULTS_NO_ANSWER, "/^no Results section: .*did not answer/")):
            self.assertIn("said(%s)" % pattern, walk)
            self.assertRegex(reason, pattern.strip("/"))
        # The regulators the direction check did not answer for say so.
        self.assertIn('" not checked" : ""', walk)
        self.assertIn('" · not checked: " + String(verdict.unchecked)', walk)


class ModelWalkStagesTest(unittest.TestCase):
    """The gates between the stages after the Writers, on a clock the test
    moves: each stage runs only on time it was given, and a stage that uses
    all of its budget still leaves the next one its turn."""

    def walk(self, left_after_writers, sense_overrun=1.0, n_statements=1, pipeline=None):
        """``pipeline`` (walk seconds, chain length, segments) runs the
        walk and Writer stages on stubs, recording the Writers' deadline;
        without it they are skipped and the Writers leave
        ``left_after_writers``."""
        from src.classes.AIInterpret import agent
        from src.classes.AIInterpret.walker import service
        clock = Clock()
        run_deadline = clock.t + parallel.plan_for("network")["run_seconds"]
        seen = {"direction": [], "sense": [], "narrate": 0, "narrate_left": [], "writer": []}
        walker = types.SimpleNamespace(params={}, anchor=None, record=lambda: {"chain": []}, overlay=None)
        store = types.SimpleNamespace(papers={}, checks=0, trace=[])
        context = types.SimpleNamespace(loop_error=None, trace=[], legs=[], read=set())
        statements = [{"n": n, "claim": "c", "prose": "p", "legs": []} for n in range(1, n_statements + 1)]
        written = (statements, [], store, [context])
        real_run_pipeline = parallel.run_pipeline
        # read by name: the stub stands in for _narrate while it runs
        narrate_signature = inspect.signature(service._narrate)

        def run_pipeline(coro):
            if pipeline:
                return real_run_pipeline(coro)
            coro.close()
            clock.t = run_deadline - left_after_writers
            return walker, written

        async def walk_in_parallel(*args, **kwargs):
            walk_seconds, legs, segments = pipeline
            clock.t += walk_seconds
            walker.chain, walker.segments = list(range(legs)), segments
            return walker

        async def write_in_parallel(merged, card_text, pubmed, client, plan, deadline, *args, **kwargs):
            seen["writer"].append(deadline)
            clock.t = run_deadline - left_after_writers
            return written

        def direction_pass(*args, **kwargs):
            seen["direction"].append(kwargs["deadline"])
            args[8]["gates"]["direction"] = {"pass": True}

        def sense_pass(*args, **kwargs):
            seen["sense"].append(kwargs["deadline"])
            clock.t = kwargs["deadline"] + sense_overrun      # a call cut at its budget returns a little late

        def narrate(*args, **kwargs):
            seen["narrate"] += 1
            deadline = narrate_signature.bind(*args, **kwargs).arguments["deadline"]
            seen["narrate_left"].append(deadline - clock.t)

        checks = {"gates": {}}
        with patched((parallel, "run_pipeline", run_pipeline),
                     (parallel, "walk_in_parallel", walk_in_parallel),
                     (parallel, "write_in_parallel", write_in_parallel),
                     (service, "artifact_gate", lambda merged: {"pass": True}),
                     (agent, "set_run_deadline", lambda when: None),
                     (writer_mod, "chain_text", lambda w: "chain"),
                     (service, "time", clock),
                     (service, "_direction_pass", direction_pass),
                     (service, "_sense_pass", sense_pass),
                     (service, "_narrate", narrate)):
            service._model_walk(walker, "network", {}, "card", None, True, lambda *a, **k: None,
                                lambda: None, lambda: False, {}, checks)
        return seen, checks

    def test_the_direction_stage_is_skipped_when_its_own_deadline_has_passed(self):
        seen, checks = self.walk(left_after_writers=105)
        self.assertEqual(seen["direction"], [], "the direction check ran past its own deadline")
        self.assertIn("time budget", checks["gates"]["direction"]["why"])

    def test_a_sense_call_cut_at_its_budget_still_leaves_the_narrator_its_turn(self):
        from src.classes.AIInterpret.walker import service
        for overrun in (1.0, 4.0):
            seen, checks = self.walk(left_after_writers=200, sense_overrun=overrun)
            self.assertEqual(len(seen["sense"]), 1)
            self.assertEqual(seen["narrate"], 1, "the Narrator was skipped after a %s s overrun: %s"
                             % (overrun, checks.get("results")))
        run_deadline = 10000.0 + parallel.plan_for("network")["run_seconds"]
        self.assertEqual(seen["direction"], [run_deadline - service.SENSE_MIN_SECONDS - service.NARRATE_MIN_SECONDS],
                         "the direction check was given time kept for the sense check or the Narrator")
        seen, checks = self.walk(left_after_writers=200, sense_overrun=4.5)
        self.assertEqual(seen["narrate"], 1, "a 4.5 s overrun, inside the 5 s slack, skipped the Narrator")

    def test_the_direction_stage_needs_a_calls_worth_past_its_own_deadline(self):
        from src.classes.AIInterpret.walker import service
        seen, checks = self.walk(left_after_writers=service.SENSE_MIN_SECONDS + service.NARRATE_MIN_SECONDS + 2)
        self.assertEqual(seen["direction"], [])
        self.assertIn("time budget", checks["gates"]["direction"]["why"])

    def test_a_skipped_narrator_is_reported_as_out_of_time(self):
        from src.classes.AIInterpret.walker import service
        seen, checks = self.walk(left_after_writers=40)
        self.assertEqual(seen["narrate"], 0)
        self.assertEqual(checks["results"], [service.RESULTS_OUT_OF_TIME])

    def test_a_slow_sense_stage_leaves_a_large_section_its_scaled_reserve(self):
        """sG3755d52w (E. coli, 17 statements, 2026-10-29): the sense stage
        ran to 50 s before the deadline and the draft timed out at 66 s."""
        from src.classes.AIInterpret.walker import service
        run_deadline = 10000.0 + parallel.plan_for("network")["run_seconds"]
        seen, checks = self.walk(left_after_writers=200, n_statements=17)
        self.assertEqual(seen["direction"], [run_deadline - service.SENSE_MIN_SECONDS - service.narrate_reserve(17)])
        self.assertEqual(seen["sense"], [run_deadline - service.narrate_reserve(17) - service.STAGE_SLACK_SECONDS])
        self.assertEqual(seen["narrate"], 1)
        self.assertGreaterEqual(seen["narrate_left"][0], service.narrate_reserve(17),
                                "the sense stage spent the time a 17-statement section needs")

    def test_a_large_walk_skips_the_sense_stage_before_the_narrators_reserve(self):
        from src.classes.AIInterpret.walker import service
        seen, checks = self.walk(left_after_writers=130, n_statements=17)
        self.assertEqual(seen["sense"], [], "the sense stage was entered on the Narrator's reserve")
        self.assertIn("time budget", checks["sense"])
        self.assertEqual((seen["narrate"], seen["narrate_left"]), (1, [130]))
        # the same time left on a small walk still checks the statements
        seen, checks = self.walk(left_after_writers=130, n_statements=3)
        self.assertEqual(len(seen["sense"]), 1)
        self.assertGreaterEqual(seen["narrate_left"][0], service.NARRATE_MIN_SECONDS)

    def test_a_small_walk_is_gated_as_before(self):
        from src.classes.AIInterpret.walker import service
        run_deadline = 10000.0 + parallel.plan_for("network")["run_seconds"]
        for n in (1, 3):
            seen, _ = self.walk(left_after_writers=200, n_statements=n)
            self.assertEqual(seen["direction"], [run_deadline - service.SENSE_MIN_SECONDS - 45])
            self.assertEqual(seen["sense"], [run_deadline - 45 - service.STAGE_SLACK_SECONDS])
            # entered with SENSE_MIN_SECONDS left in the run, as before; not a second less
            seen, checks = self.walk(left_after_writers=service.SENSE_MIN_SECONDS, n_statements=n)
            self.assertEqual(len(seen["sense"]), 1)
            seen, checks = self.walk(left_after_writers=service.SENSE_MIN_SECONDS - 1, n_statements=n)
            self.assertEqual(seen["sense"], [])
            self.assertEqual(seen["narrate"], 1)

    def test_the_writers_deadline_keeps_the_reserve_the_walk_is_expected_to_need(self):
        from src.classes.AIInterpret.walker import service
        plan = parallel.plan_for("network")
        run_deadline = 10000.0 + plan["run_seconds"]
        six = [{"first": 4 * i + 1, "last": 4 * i + 4, "label": "s%d" % i} for i in range(6)]
        # six parts -> 18 statements expected -> 120 s, not 45: the Writers
        # stop at 380 s, not at walk + 250 = 420 s
        seen, _ = self.walk(left_after_writers=230, n_statements=17, pipeline=(170, 24, six))
        self.assertEqual(seen["writer"], [run_deadline - service.SENSE_MIN_SECONDS - service.DIRECTION_MIN_SECONDS
                                          - service.narrate_reserve(18)])
        self.assertEqual(service.narrate_reserve(18), 120)
        # one short part -> 3 statements -> today's 45 s
        one = [{"first": 1, "last": 4, "label": "s0"}]
        seen, _ = self.walk(left_after_writers=200, pipeline=(300, 4, one))
        self.assertEqual(seen["writer"], [run_deadline - service.SENSE_MIN_SECONDS - service.DIRECTION_MIN_SECONDS
                                          - service.NARRATE_MIN_SECONDS])
        # a short walk: the plan's own writer_seconds bind, as before
        seen, _ = self.walk(left_after_writers=200, pipeline=(100, 24, six))
        self.assertEqual(seen["writer"], [10000.0 + 100 + plan["writer_seconds"]])


class NarrateReserveTest(unittest.TestCase):
    """The Narrator's reserve follows the kept statements: a draft and one
    repair (job 1WytoKdgT4, 17 statements, 2026-10-29: a 41 s draft, 26 s
    left, no repair, no Results)."""

    def test_the_reserve_grows_with_the_statements_between_its_bounds(self):
        from src.classes.AIInterpret.walker import service
        self.assertEqual([service.narrate_reserve(n) for n in (0, 1, 2, 3, 4, 6, 15, 17, 20, 24, 40)],
                         [45, 45, 45, 45, 50, 60, 105, 115, 130, 130, 130])
        self.assertEqual(service.narrate_reserve(3), service.NARRATE_MIN_SECONDS)
        # room for the 41 s draft and a 41 s repair of a 17-statement section
        self.assertGreaterEqual(service.narrate_reserve(17), 41 + 41 + service.NARRATE_MIN_SECONDS / 2.0)
        reserves = [service.narrate_reserve(n) for n in range(60)]
        self.assertEqual(reserves, sorted(reserves))

    def test_the_repair_needs_one_calls_share_never_more_than_today(self):
        from src.classes.AIInterpret.walker import service
        self.assertEqual([service.repair_min_seconds(n) for n in (1, 3, 4, 12, 17, 24)],
                         [22.5, 22.5, 25.0, 45, 45, 45])

    def test_the_expected_statements_follow_the_walks_parts(self):
        network, pathway = parallel.plan_for("network"), parallel.plan_for("pathway")
        six = types.SimpleNamespace(chain=list(range(24)), segments=[
            {"first": 4 * i + 1, "last": 4 * i + 4, "label": "s%d" % i} for i in range(6)])
        self.assertEqual(parallel.expected_statements(six, network), 18)
        self.assertEqual(parallel.expected_statements(six, pathway), 6)     # joined into three parts
        one = types.SimpleNamespace(chain=list(range(4)), segments=[{"first": 1, "last": 4, "label": "s0"}])
        self.assertEqual(parallel.expected_statements(one, network), 3)


class NarratorRepairGateTest(unittest.TestCase):
    """The repair is asked when one call's share of the reserve is left
    after the draft: 26 s is hopeless for 17 statements and refused as
    before, 30 s after a 3-statement draft is now a repair."""
    SHORT = {"title": "Results", "summary": "s.", "paragraphs": [{"text": "Too short.", "legs": [1]}]}

    def calls(self, n_statements, left_after_draft, draft_seconds=40):
        from src.classes.AIInterpret.walker import service
        clock = Clock()
        deadline = clock.t + draft_seconds + left_after_draft
        asked = []

        class Client(object):
            def complete_json(self, *args, **kwargs):
                asked.append(kwargs.get("budget_seconds"))
                clock.t += draft_seconds if len(asked) == 1 else 1
                return json.loads(json.dumps(NarratorRepairGateTest.SHORT))
        statements = [{"n": n, "claim": "c", "prose": "p", "legs": [1]} for n in range(1, n_statements + 1)]
        walker = types.SimpleNamespace(record=lambda: {"chain": []}, overlay=None)
        checks = {"gates": {}}
        with patched((service, "time", clock), (service.narrate_mod, "time", clock),
                     (service.verify, "verify_results", lambda *a, **k: ["120 words; between 800 and 2550"]),
                     (service.verify, "mendable_by_code", lambda problems: None),
                     (service.verify, "drop_unrecorded_sentences", lambda *a, **k: 0),
                     (service.verify, "drop_uncited_sentences", lambda *a, **k: 0),
                     (service.verify, "drop_jargon_sentences", lambda *a, **k: 0),
                     (service.verify, "drop_meta_sentences", lambda *a, **k: []),
                     (service.tiers, "title_outruns_body", lambda *a, **k: []),
                     (service.tiers, "mechanistic_verbs", lambda text: [])):
            service._narrate(Client(), "card", "chain", statements, [], walker, {}, "network", checks,
                             (800, 2000), deadline=deadline)
        return asked

    def test_a_large_section_with_26_s_left_is_not_repaired(self):
        self.assertEqual(len(self.calls(17, 26)), 1)

    def test_a_large_section_with_60_s_left_is_repaired(self):
        asked = self.calls(17, 60)
        self.assertEqual(len(asked), 2)
        self.assertEqual(asked[1], 60)

    def test_a_small_section_repairs_on_its_own_share(self):
        self.assertEqual(len(self.calls(3, 30, draft_seconds=15)), 2, "a 3-statement repair with 30 s was refused")
        self.assertEqual(len(self.calls(3, 20, draft_seconds=15)), 1)


class WriterTest(_Fixture):
    def setUp(self):
        self.merged, _ = self.walk()
        chain = self.merged.record()["chain"]
        self.leg = next(leg for leg in chain if leg["kind"] == "step" and self.ov.r.get(leg["to"]))
        self.label = self.merged.label(self.leg["to"])
        self.omic = next(layer["omic"] for layer in self.ov.layers[self.leg["to"]] if layer["relevant"])

    def statement(self, claim_beyond, paper=1):
        return {"claim": "%s rises" % self.label, "prose": "%s rises [%d]." % (self.label, paper),
                "cites": [[self.label, self.omic]], "legs": [self.leg["n"]], "grounded_in": [],
                "beyond": [{"claim": claim_beyond, "paper": paper, "hypothesis": False}], "papers": [paper]}

    def context(self, answers):
        store = literature.LiteratureStore()
        store.add({"pmid": "111", "title": "%s in the test pathway" % self.label,
                   "abstract": "%s is a kinase of the test pathway." % self.label})
        abstract = "%s is a kinase of the test pathway that marks stimulated cells." % self.label
        c = writer_mod.WriterContext(walker=self.merged, card="card", pubmed=_PubMed(abstract), store=store,
                                     client=_Client(answers), count=(1, 4), deadline=time.time() + 60)
        c.read.add(1)
        return c

    def test_an_unsupported_citation_goes_back_to_the_writer_and_a_supported_one_keeps_its_passage(self):
        good = "%s is a kinase of the test pathway" % self.label
        c = self.context({good: {"supported": True, "section": "abstract",
                                 "quote": "%s is a kinase of the test pathway that marks stimulated cells." % self.label,
                                 "note": ""}})
        answer = asyncio.run(writer_mod.submit(c, json.dumps([self.statement(good), self.statement("it cures cancer")])))
        self.assertIn("does not support", answer)
        self.assertEqual(len(c.last_passing), 1)
        evidence = c.last_passing[0]["evidence"]
        self.assertEqual([(e["ref"], e["section"]) for e in evidence], [(1, "abstract")])
        self.assertFalse(c.done)

    def test_the_writers_share_one_paper_list_and_number_statements_once(self):
        async def write_one(c):
            ref, _ = c.store.add({"pmid": "111", "title": "%s in the test pathway" % self.label,
                                  "abstract": "%s is a kinase of the test pathway." % self.label})
            c.read.add(ref)
            first = c.legs[0]
            leg = next(l for l in self.merged.record()["chain"] if l["n"] >= first and l["kind"] == "step")
            label = self.merged.label(leg["to"])
            layer = self.ov.layers[leg["to"]][0]["omic"]
            stmt = {"claim": "%s moves" % label, "prose": "%s moves, not relevant" % label,
                    "cites": [[label, layer]], "legs": [leg["n"]], "grounded_in": [], "beyond": [], "papers": []}
            await writer_mod.submit(c, json.dumps([stmt]))

        plan = dict(PLAN, statements=(1, 3))
        kept, dropped, store, contexts = asyncio.run(parallel.write_in_parallel(
            self.merged, "card", _PubMed(), None, plan, time.time() + 60, write_one=write_one))
        self.assertGreaterEqual(len(contexts), 1)
        self.assertTrue(store.stopped.is_set(), "the stage ended without telling its paper agents")
        self.assertEqual(len(store.papers), 1, "two Writers numbered the same paper twice")
        self.assertEqual([s["n"] for s in kept], list(range(1, len(kept) + 1)))
        covered = [c.legs for c in contexts]
        self.assertEqual(covered[0][0], 1)
        self.assertEqual(covered[-1][1], len(self.merged.chain))

    def test_a_writer_is_never_asked_for_more_papers_than_statements(self):
        """A one-part walk once briefed its only Writer "3 to 5 statements,
        citing about 24 papers" -- the whole network quota. On default/llm
        (2026-09-30) that Writer searched 48 times in 30 turns and never
        submitted, and the walk failed with MaxTurnsExceeded."""
        async def write_one(c):
            return None

        def briefed(plan, parts):
            real = parallel.writer_parts
            parallel.writer_parts = lambda segments, n_legs, _parts: parts
            try:
                return asyncio.run(parallel.write_in_parallel(
                    self.merged, "card", _PubMed(), None, plan, time.time() + 60, write_one=write_one))[3]
            finally:
                parallel.writer_parts = real

        network = dict(parallel.PLANS["network"], writers=6)
        n = len(self.merged.chain)
        one = briefed(network, [(1, n)])
        self.assertEqual([c.citations for c in one], [network["statements"][1]])
        # The split the plan is sized for keeps its share: 24 papers over 6 parts.
        six = briefed(network, [(i, i) for i in range(1, 7)])
        self.assertEqual([c.citations for c in six], [4] * 6)

    def test_a_writer_that_never_submits_is_asked_to_when_its_turns_run_out(self):
        """default/llm (2026-09-30) searched and read for all 30 turns of every
        Writer and never submitted, so every walk failed with MaxTurnsExceeded
        and lost what it had read. The conversation now goes on without tools:
        the Writer answers with its statements, code submits them, and the
        Verifier's objections come back until it accepts."""
        from agents.items import ModelResponse
        from agents.models.interface import Model
        from agents.usage import Usage
        from openai.types.responses import ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText

        layer = self.ov.layers[self.leg["to"]][0]["omic"]
        passing = [{"claim": "%s moves" % self.label, "prose": "%s moves, not relevant" % self.label,
                    "cites": [[self.label, layer]], "legs": [self.leg["n"]], "grounded_in": [],
                    "beyond": [], "papers": []}]
        # The walker's own word: the Verifier objects, and the Writer must answer again.
        objected = [dict(passing[0], claim="The %s cluster moves" % self.label)]

        class Stubborn(Model):
            """Searches on every turn it has tools for. Without them it answers
            as the gateway let default/llm answer (2026-09-30): with tool calls
            it was not offered -- check_my_citations on a draft that is no
            array, then on one carrying a statement the Verifier objects to,
            submit_statements with the same -- and at last with text, inside a
            fence and a sentence, carrying one it accepts."""
            def __init__(self):
                self.calls = []

            async def get_response(self, *_args, **kwargs):          # the SDK passes keywords
                tools = kwargs["tools"]
                self.calls.append({"tools": sorted(t.name for t in tools), "input": kwargs["input"]})
                n = len(self.calls)
                if tools:
                    item = ResponseFunctionToolCall(
                        arguments=json.dumps({"query": "q%d" % n, "topic_tag": "t"}), call_id="c%d" % n,
                        name="search_literature", type="function_call", id="f%d" % n)
                elif sum(1 for call in self.calls if not call["tools"]) < 4:
                    name, args = [("check_my_citations", {"draft": "x"}),
                                  ("check_my_citations", {"draft": json.dumps(objected)}),
                                  ("submit_statements", {"statements_json": json.dumps(objected)})][
                        sum(1 for call in self.calls if not call["tools"]) - 1]
                    item = ResponseFunctionToolCall(arguments=json.dumps(args), call_id="c%d" % n, name=name,
                                                    type="function_call", id="f%d" % n)
                else:
                    text = "Here are my statements:\n```json\n%s\n```" % json.dumps(passing)
                    item = ResponseOutputMessage(
                        id="m%d" % n, role="assistant", status="completed", type="message",
                        content=[ResponseOutputText(text=text, type="output_text", annotations=[])])
                return ModelResponse(output=[item], usage=Usage(), response_id=None)

            def stream_response(self, *args, **kwargs):
                raise NotImplementedError

        model = Stubborn()
        c = writer_mod.WriterContext(walker=self.merged, card="card", pubmed=_PubMed(), count=(1, 4),
                                     legs=(1, len(self.merged.chain)), deadline=time.time() + 60)
        asyncio.run(writer_mod.run_writer_async(c, max_turns=3, model=model))

        self.assertTrue(c.done, c.loop_error)
        self.assertIsNone(c.loop_error)
        self.assertEqual(len(c.kept), 1)
        self.assertEqual(c.submits, 3, "a draft with no array is no submission; a draft or a submit "
                                       "call with one is")
        self.assertEqual([bool(call["tools"]) for call in model.calls], [True] * 3 + [False] * 4)
        # The same conversation, not a fresh one: the three searches are in it,
        # then the request for the statements.
        finish = model.calls[3]["input"]
        self.assertEqual([item.get("name") for item in finish if item.get("type") == "function_call"],
                         ["search_literature"] * 3)
        self.assertEqual(finish[-1], {"role": "user", "content": writer_mod.FINISH_NOW})
        # An answer with no array is asked again; an objection comes back to be fixed.
        self.assertIn("needs a JSON array", str(model.calls[4]["input"][-1].get("content")))
        self.assertIn("The Verifier objects", str(model.calls[5]["input"][-1].get("content")))
        self.assertIn("The Verifier objects", str(model.calls[6]["input"][-1].get("content")))



    def _replying(self, replies):
        """A model that answers turn by turn from ``replies``: ("text", str) or
        ("calls", [(name, args), ...], trailing text or None)."""
        from agents.items import ModelResponse
        from agents.models.interface import Model
        from agents.usage import Usage
        from openai.types.responses import ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText

        def message(text, n):
            return ResponseOutputMessage(id="m%d" % n, role="assistant", status="completed", type="message",
                                         content=[ResponseOutputText(text=text, type="output_text",
                                                                     annotations=[])])

        class Replying(Model):
            def __init__(self):
                self.calls = []

            async def get_response(self, *_args, **kwargs):          # the SDK passes keywords
                self.calls.append(sorted(tool.name for tool in kwargs["tools"]))
                n = len(self.calls)
                reply = replies[min(n, len(replies)) - 1]
                if reply[0] == "text":
                    output = [message(reply[1], n)]
                else:
                    output = [ResponseFunctionToolCall(arguments=json.dumps(args), call_id="c%d%d" % (n, i),
                                                       name=name, type="function_call", id="f%d%d" % (n, i))
                              for i, (name, args) in enumerate(reply[1])]
                    if reply[2]:
                        output.append(message(reply[2], n))
                return ModelResponse(output=output, usage=Usage(), response_id=None)

            def stream_response(self, *args, **kwargs):
                raise NotImplementedError

        return Replying()

    def _passing(self):
        layer = self.ov.layers[self.leg["to"]][0]["omic"]
        return [{"claim": "%s moves" % self.label, "prose": "%s moves, not relevant" % self.label,
                 "cites": [[self.label, layer]], "legs": [self.leg["n"]], "grounded_in": [],
                 "beyond": [], "papers": []}]

    def _writer(self, deadline=60):
        return writer_mod.WriterContext(walker=self.merged, card="card", pubmed=_PubMed(), count=(1, 4),
                                        legs=(1, len(self.merged.chain)), deadline=time.time() + deadline)

    def test_a_writer_that_answers_in_text_is_finished_and_a_carried_submission_wins(self):
        """A run that ends in text is finished like one whose turns ran out; in
        the finish, the statements a call carries beat the text sent with it."""
        model = self._replying([
            ("text", "I have what I need; the statements follow in my next message."),
            ("calls", [("submit_statements", {"statements_json": json.dumps(self._passing())})], "Done."),
        ])
        c = self._writer()
        asyncio.run(writer_mod.run_writer_async(c, max_turns=5, model=model))
        self.assertTrue(c.done, c.loop_error)
        self.assertEqual(len(c.kept), 1)
        self.assertEqual([bool(tools) for tools in model.calls], [True, False])

    def test_a_writer_that_calls_a_closed_tool_is_asked_for_its_statements(self):
        """openai-agents 0.24 raises ModelBehaviorError when a tool offered at
        the start of a turn is disabled when the call runs -- research closing
        on its time share while the model answers: "Tool search_literature is
        currently disabled for agent Writer" lost a whole walk on staging
        (7O521E0Y0y, 2026-10-28). The Writer goes to its finish instead."""
        from agents.items import ModelResponse
        from agents.models.interface import Model
        from agents.usage import Usage
        from openai.types.responses import ResponseFunctionToolCall

        passing = self._passing()
        c = self._writer()

        class Closing(Model):
            """Offered search_literature, it searches; research closes while it
            answers. Asked for the statements, it submits them."""
            def __init__(self):
                self.calls = []

            async def get_response(self, *_args, **kwargs):          # the SDK passes keywords
                self.calls.append({"tools": sorted(t.name for t in kwargs["tools"]), "input": kwargs["input"]})
                n = len(self.calls)
                if n == 1:
                    c.searches.extend([{"query": "q", "topic_tag": "t"}] * writer_mod.RESEARCH_SEARCHES
                                      * max(1, c.citations))
                name, args = (("search_literature", {"query": "Foxo1 OR Cdkn1b", "topic_tag": "t"}) if n == 1
                              else ("submit_statements", {"statements_json": json.dumps(passing)}))
                item = ResponseFunctionToolCall(arguments=json.dumps(args), call_id="c%d" % n, name=name,
                                                type="function_call", id="f%d" % n)
                return ModelResponse(output=[item], usage=Usage(), response_id=None)

            def stream_response(self, *args, **kwargs):
                raise NotImplementedError

        model = Closing()
        asyncio.run(writer_mod.run_writer_async(c, max_turns=5, model=model))
        self.assertIn("search_literature", model.calls[0]["tools"], "research was closed before the turn")
        self.assertIsNone(c.loop_error)
        self.assertTrue(c.done)
        self.assertEqual(len(c.kept), 1)
        self.assertEqual(model.calls[1]["tools"], [], "the finish offers no tool")
        finish = model.calls[1]["input"]
        called = {item.get("call_id") for item in finish if item.get("type") == "function_call"}
        answered = {item.get("call_id") for item in finish if item.get("type") == "function_call_output"}
        self.assertLessEqual(called, answered, "a tool call without its result went back to the gateway")
        self.assertEqual(finish[-1], {"role": "user", "content": writer_mod.FINISH_NOW})

    def test_a_citation_is_no_submission(self):
        """A draft "Fh1 rises [3]." once reduced to "[3]", a JSON array, and
        spent one of the three submissions on nothing."""
        c = self._writer()
        self.assertEqual(asyncio.run(writer_mod.submit(c, "[3]")), writer_mod.NEEDS_ARRAY)
        self.assertEqual(c.submits, 0)
        self.assertEqual(writer_mod._json_array('As [3] shows:\n```json\n[{"a": [1]}]\n```'), '[{"a": [1]}]')

    def test_the_finish_stops_at_the_writers_deadline(self):
        model = self._replying([("text", "no statements yet")])
        c = self._writer(deadline=-1)
        asyncio.run(writer_mod.run_writer_async(c, max_turns=5, model=model))
        self.assertFalse(c.done)
        self.assertIn("time ran out", c.loop_error)
        self.assertEqual(len(model.calls), 1, "no finish attempt is started past the deadline")

class WordingAndRecordTest(_Fixture):
    def test_the_walkers_words_never_reach_the_reader(self):
        merged, _ = self.walk()
        leg = merged.record()["chain"][0]
        label = merged.label(leg["to"])
        stmt = {"claim": "The %s cluster is induced" % label, "prose": "%s rises" % label, "cites": [],
                "legs": [1], "grounded_in": [], "beyond": [], "papers": []}
        self.assertTrue(any("cluster" in p for p in verify.verify_statement(stmt, merged, {})))
        results = {"title": "Results", "summary": "The walk then jumped to Foxo1. Foxo1 rose.", "paragraphs": [
            {"from_statement": 1, "legs": [1], "text": "The calcium cluster read led to Syk via a jump. Syk rose, a jump at 12h."}]}
        self.assertEqual(verify.drop_jargon_sentences(results), 2)
        self.assertEqual(results["summary"], "Foxo1 rose.")
        self.assertEqual(results["paragraphs"][0]["text"], "Syk rose, a jump at 12h.")
        # Seen in sealed walks on 2026-09-15: the Narrator's summary and a
        # Writer's statement narrated the walk without saying "the walk".
        biology = ("Its seed region pairs with the Prkcz 3' UTR. Seed storage proteins accumulate late. "
                   "Seed miRNAs regulate dormancy. Kinesin-1 walks along the microtubule. "
                   "Myosin V walked from one actin filament to the next. Clusterin (Clu) rose late. "
                   "Metagene clustering grouped the clustered genes. The walkway protein is unrelated.")
        results = {"title": "Results", "paragraphs": [], "summary": (
            "A network walk from the seed miRNA miR-151-3p reveals a repression module. "
            "The seed miRNA mmu-miR-3074-1-3p falls. " + biology)}
        self.assertEqual(verify.drop_jargon_sentences(results), 2)
        self.assertEqual(results["summary"], biology,
                         "a miRNA's seed region, a plant's seeds and a walking motor protein are biology")

    def test_renumbering_carries_each_passage_to_its_new_reference(self):
        from src.classes.AIInterpret.walker import service
        statements = [{"n": 1, "claim": "c [7]", "prose": "p", "papers": [7],
                       "evidence": [{"ref": 7, "claim": "c", "quote": "the passage", "section": "results"},
                                    {"ref": 9, "claim": "d", "quote": "uncited", "section": "abstract"}]}]
        papers = record_mod.renumber_citations(statements, [], None, {7: {"pmid": "77"}, 9: {"pmid": "99"}})
        service.attach_evidence(statements, papers)
        self.assertEqual(list(papers), [1])
        self.assertEqual(statements[0]["evidence"], [{"ref": 1, "claim": "c", "quote": "the passage", "section": "results"}])
        self.assertEqual(papers[1]["evidence"][0]["quote"], "the passage")
        self.assertEqual(papers[1]["evidence"][0]["statement"], 1)


class M2ImprovementsTest(_Fixture):
    def test_beyond_passage_returns_quote_and_confirm_citations_surfaces_it(self):
        merged, _ = self.walk()
        leg = next(l for l in merged.record()["chain"] if l["kind"] == "step" and self.ov.r.get(l["to"]))
        label = merged.label(leg["to"])
        omic = next(layer["omic"] for layer in self.ov.layers[leg["to"]] if layer["relevant"])
        quote = "We show that %s phosphorylates Bbb in stimulated cells." % label
        store = literature.LiteratureStore()
        store.add({"pmid": "111", "title": "%s study" % label, "abstract": quote})

        class _OverclaimClient(object):
            def complete_json(self, *_args, **_kwargs):
                return {"supported": True, "section": "abstract", "quote": quote,
                        "note": "Overclaim: drives apoptosis", "beyond_passage": True}

        verdict = asyncio.run(literature.check_citation(
            store, _OverclaimClient(), _PubMed(quote), 1, "%s phosphorylates Bbb" % label,
            asyncio.Semaphore(1), time.time() + 60, sentence="%s drives apoptosis [1]." % label))
        self.assertFalse(verdict["supported"])
        self.assertTrue(verdict["beyond_passage"])
        self.assertEqual(verdict["quote"], quote)

        c = writer_mod.WriterContext(walker=merged, card="card", pubmed=_PubMed(quote), store=store,
                                     client=_OverclaimClient(), count=(1, 4), deadline=time.time() + 60)
        c.read.add(1)
        stmt = {"claim": "%s moves" % label, "prose": "%s drives apoptosis [1]." % label,
                "cites": [[label, omic]], "legs": [leg["n"]], "grounded_in": [],
                "beyond": [{"claim": "%s phosphorylates Bbb" % label, "paper": 1, "hypothesis": False}],
                "papers": [1]}
        answer = asyncio.run(writer_mod.submit(c, json.dumps([stmt])))
        self.assertIn("passage found (abstract:", answer)
        self.assertIn(quote, answer)
        self.assertIn("Reword the sentence citing [1]", answer)

    def test_stop_event_overrides_store_stopped_and_fetching_cleared(self):
        import threading
        store = literature.LiteratureStore()
        store.add({"pmid": "111", "title": "t", "abstract": "Aaa is a kinase of the test pathway."})
        store.stopped.set()
        claim = "Aaa phosphorylates Bbb and drives its degradation"
        client = _Client({claim: {"supported": True, "section": "results",
                                  "quote": "We show that Aaa “phosphorylates” Bbb in stimulated cells, which drives its degradation.",
                                  "note": "ok", "beyond_passage": False}})
        verdict = asyncio.run(literature.check_citation(
            store, client, _PubMed(), 1, claim, asyncio.Semaphore(1), time.time() + 60,
            stop_event=threading.Event()))
        self.assertTrue(verdict["supported"])

        merged, _ = self.walk()

        async def write_one(c):
            c.store.fetching["111"] = asyncio.Lock()

        _, _, stage_store, _ = asyncio.run(parallel.write_in_parallel(
            merged, "card", _PubMed(), None, PLAN, time.time() + 60, write_one=write_one))
        self.assertTrue(stage_store.stopped.is_set())
        self.assertEqual(stage_store.fetching, {})

    def test_read_paper_uses_store_full_text_lists_sections_and_footer(self):
        merged, _ = self.walk()
        store = literature.LiteratureStore()
        store.add({"pmid": "111", "title": "Aaa kinase", "abstract": "Aaa is a kinase."})
        pubmed = _PubMed("Aaa is a kinase.")
        from agents.tool_context import ToolContext
        c = writer_mod.WriterContext(walker=merged, card="card", pubmed=pubmed, store=store,
                                     citations=1, started=time.time(), deadline=time.time() + 60)
        args = json.dumps({"ref_index": 1, "section": "results"})
        ctx = ToolContext(context=c, tool_name="read_paper", tool_call_id="call_1", tool_arguments=args)
        out = asyncio.run(writer_mod.read_paper.on_invoke_tool(ctx, args))
        self.assertIn("(available sections: abstract, results, discussion)", out)
        self.assertIn("budget: 0/3 searches, 1/2 reads", out)
        self.assertEqual(pubmed.fetched, ["111"])
        self.assertIn("results", c.papers[1]["sections"])

        # Subsequent check_citation reuses store.full without calling fetch_papers again.
        client = _Client({"Aaa phosphorylates Bbb": {
            "supported": True, "section": "results",
            "quote": "We show that Aaa “phosphorylates” Bbb in stimulated cells, which drives its degradation.",
            "note": "ok", "beyond_passage": False}})
        verdict = asyncio.run(literature.check_citation(
            store, client, pubmed, 1, "Aaa phosphorylates Bbb", asyncio.Semaphore(1), time.time() + 60))
        self.assertTrue(verdict["supported"])
        self.assertEqual(pubmed.fetched, ["111"])

    def test_preseed_references_and_writer_prompt(self):
        merged, _ = self.walk()
        # Inject a regulator from regulators.PANEL onto the first leg's dst label
        first_leg = merged.chain[0]
        saved_label = merged.network.nodes[first_leg.dst]["label"]
        merged.network.nodes[first_leg.dst]["label"] = "Cish"
        merged.anchor = {"gene": "Aaa", "node": first_leg.src, "direction": "up", "in_graph": True}
        org_dir = os.path.join(self.data_dir, "current", "tst")
        tf_path = os.path.join(org_dir, "mapping", "tf_targets.tsv")
        os.makedirs(os.path.dirname(tf_path), exist_ok=True)
        second_label = merged.label(merged.chain[-1].dst)
        with open(tf_path, "w", encoding="utf-8") as handle:
            handle.write("tf\ttarget\tsign\tsource\treferences\n"
                         "Aaa\t%s\t1\tTEST\tPMID:1234567; 2345678\n" % second_label)

        class _BatchPubMed(object):
            def __init__(self):
                self.batches = []

            def fetch_abstracts(self, pmids):
                self.batches.append(list(pmids))
                return [{"pmid": p, "title": "Paper %s" % p, "abstract": "Text %s" % p,
                         "year": "2020", "journal": "J Test",
                         "mesh": ["Animals", "Mice", "B-Lymphocytes"], "pub_types": ["Journal Article"]}
                        for p in pmids]

        try:
            store = literature.LiteratureStore()
            pubmed = _BatchPubMed()
            added = writer_mod.preseed_references(
                store, pubmed, merged, card_ctx={"organism": "mouse", "system": "pre-B"}, org_dir=org_dir)
            self.assertEqual(len(pubmed.batches), 1)
            self.assertIn("9129017", pubmed.batches[0])
            self.assertIn("1234567", pubmed.batches[0])
            self.assertGreaterEqual(len(added), 2)
            c = writer_mod.WriterContext(walker=merged, card="card", pubmed=pubmed, store=store,
                                         legs=(1, len(merged.chain)), deadline=time.time() + 60)
            prompt = writer_mod.writer_prompt(c)
            self.assertIn("CURATED REFERENCES ALREADY AVAILABLE (call read_paper(N, 'abstract') before citing)",
                          prompt)
            self.assertIn("9129017", prompt)
            self.assertIn("mouse · B-Lymphocytes", prompt)

            # Offline mock without fetch_abstracts never fails.
            self.assertEqual(writer_mod.preseed_references(
                literature.LiteratureStore(), _PubMed(), merged, org_dir=org_dir), [])
        finally:
            merged.network.nodes[first_leg.dst]["label"] = saved_label
            if os.path.isfile(tf_path):
                os.remove(tf_path)

    def test_coherent_part_splitting_and_others_for_dedup(self):
        # 6 segments with one large segment (15 legs) and parts=6 -> split at jump boundaries only
        # (never cutting the 15-leg segment 26..41 mid-cascade).
        segs = [{"first": 1, "last": 5}, {"first": 7, "last": 10}, {"first": 12, "last": 15},
                {"first": 17, "last": 20}, {"first": 22, "last": 25}, {"first": 27, "last": 41}]
        parts = parallel.writer_parts(segs, 41, 6)
        self.assertEqual(parts, [(1, 10), (11, 20), (21, 41)])

        # others_for includes top 4 distinct gene labels walked in each sibling part.
        merged, _ = self.walk()
        seen_others = []

        async def write_one(c):
            return None

        orig_run = writer_mod.run_writer_async

        async def capture(c, others="", max_turns=24, **kwargs):
            seen_others.append(others)
            c.done = True
            return c

        writer_mod.run_writer_async = capture
        try:
            asyncio.run(parallel.write_in_parallel(merged, "card", _PubMed(), None, PLAN, time.time() + 60))
        finally:
            writer_mod.run_writer_async = orig_run
        if len(seen_others) > 1:
            self.assertTrue(any("(" in line and "): " in line for line in seen_others[0].splitlines()),
                            seen_others)

    def test_research_turn_cap_reserves_submit_turns_and_instructions_tuned(self):
        from agents.items import ModelResponse
        from agents.models.interface import Model
        from agents.usage import Usage
        from openai.types.responses import ResponseFunctionToolCall

        merged, _ = self.walk()
        leg = next(l for l in merged.record()["chain"] if l["kind"] == "step" and self.ov.r.get(l["to"]))
        label = merged.label(leg["to"])
        layer = self.ov.layers[leg["to"]][0]["omic"]
        passing = [{"claim": "%s moves" % label, "prose": "%s moves, not relevant" % label,
                    "cites": [[label, layer]], "legs": [leg["n"]], "grounded_in": [],
                    "beyond": [], "papers": []}]

        class _TurnCapped(Model):
            def __init__(self):
                self.calls = []

            async def get_response(self, *_args, **kwargs):
                tools = sorted(t.name for t in kwargs["tools"])
                self.calls.append(tools)
                n = len(self.calls)
                if "search_literature" in tools:
                    item = ResponseFunctionToolCall(
                        arguments=json.dumps({"query": "q%d" % n, "topic_tag": "t"}),
                        call_id="c%d" % n, name="search_literature", type="function_call", id="f%d" % n)
                else:
                    item = ResponseFunctionToolCall(
                        arguments=json.dumps({"statements_json": json.dumps(passing)}),
                        call_id="c%d" % n, name="submit_statements", type="function_call", id="f%d" % n)
                return ModelResponse(output=[item], usage=Usage(), response_id=None)

            def stream_response(self, *args, **kwargs):
                raise NotImplementedError

        c = writer_mod.WriterContext(walker=merged, card="card", pubmed=_PubMed(), citations=5, count=(1, 4),
                                     legs=(1, len(merged.chain)), deadline=time.time() + 60)
        model = _TurnCapped()
        asyncio.run(writer_mod.run_writer_async(c, max_turns=16, model=model))
        self.assertTrue(c.done)
        self.assertEqual(c.research_turn_cap, 8)
        self.assertEqual(c.turns_used, 9)
        self.assertIn("search_literature", model.calls[7])
        self.assertNotIn("search_literature", model.calls[8])
        self.assertIn("submit_statements", model.calls[8])

        self.assertNotIn("Use check_my_citations before it.", writer_mod.INSTRUCTIONS)
        self.assertIn("check_my_citations", [t.name for t in writer_mod.WRITER_TOOLS])
        self.assertIn("Optional:", writer_mod.check_my_citations.description)
        self.assertIn("submit_statements already checks every citation automatically",
                      writer_mod.check_my_citations.description)
        self.assertEqual(parallel.WRITER_TURNS, 24)
        self.assertEqual(parallel.PLANS["network"]["max_seeds"], 8)
        self.assertEqual(parallel.PLANS["network"]["seed_steps"], (5, 7))
        self.assertEqual(parallel.PLANS["network"]["walk_seconds"], 160)
        self.assertEqual(parallel.PLANS["network"]["writer_seconds"], 220)


if __name__ == "__main__":
    unittest.main()
