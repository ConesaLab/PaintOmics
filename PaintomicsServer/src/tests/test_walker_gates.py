#!/usr/bin/env python3
"""The five gates on a whole run: service.run on the synthetic organism with
the scripted policy seals a record whose checks carry five verdicts, a
rendered flag and the anchor, and the view hands them to the client. The
context gate and the title gate are exercised on hand-built statements and
Results. Offline, no model."""
import json
import os
import shutil
import tempfile
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from src.classes.AIInterpret.walker import network as net_mod     # noqa: E402
from src.classes.AIInterpret.walker import overlay as ov_mod      # noqa: E402
from src.classes.AIInterpret.walker import policies               # noqa: E402
from src.classes.AIInterpret.walker import service                # noqa: E402
from src.classes.AIInterpret.walker import tiers                  # noqa: E402
from src.classes.AIInterpret.walker import verify                 # noqa: E402
from src.classes.AIInterpret.walker.walk import Walker, params_for  # noqa: E402
from src.tests import walker_fixture as fx                        # noqa: E402


class AnchoredJob(fx.FakeJob):
    """The fixture job whose design names Aaa as the induced gene."""

    def getExperimentDesign(self):
        return "Aaa was induced by tamoxifen in a mouse cell line over three time points. Values are log2 fold changes."


class GatesOnARunTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data_dir = fx.make_data_dir()
        org = os.path.join(cls.data_dir, "current", "tst")
        with open(os.path.join(org, "mapping", "tf_targets.tsv"), "w") as handle:
            handle.write("tf\ttarget\tsign\tsource\treferences\nAaa\tEee\t1\tTEST\t1\nAaa\tGgg\t1\tTEST\t2\n")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.data_dir, ignore_errors=True)

    def test_a_greedy_run_carries_the_five_gates(self):
        job = fx.make_job()
        job.__class__ = AnchoredJob
        rec, network, graph, tag = service.run(job, "job1", "pathway:tst00001", policy="greedy",
                                               data_dir=self.data_dir, use_mongo=False)
        checks = rec["checks"]
        self.assertEqual(rec["schema"], 2)
        self.assertEqual(sorted(checks["gates"]), sorted(service.GATES))
        for name in service.GATES:
            self.assertIsInstance(checks["gates"][name]["pass"], bool, name)
        self.assertIn("rendered", checks)
        # a pathway walk: check 1 is advisory and does not decide
        self.assertTrue(checks["gates"]["artifact"]["advisory"])
        self.assertEqual(checks["rendered"], all(checks["gates"][n]["pass"] for n in service.GATES if n != "artifact"))
        # the anchor was read from the design, connected by its target edge, and measured
        anchor = checks["anchor"]
        self.assertEqual(anchor["gene"], "Aaa")
        self.assertEqual(anchor["node"], "g:1")
        self.assertTrue(anchor["in_graph"])
        self.assertIn(("g:1", "g:5"), graph.edges)                # Eee is in pathway one
        self.assertEqual(rec["design_card"]["perturbed_genes"], ["Aaa"])
        self.assertEqual(rec["design_card"]["perturbation_direction"], "up")
        self.assertEqual(rec["design_card"]["organism"], "tst")
        # the artifact gate ran on this walk
        artifact = checks["gates"]["artifact"]
        self.assertEqual(artifact["k"], service.NULL_K)
        self.assertIn("walk", artifact)
        self.assertEqual(artifact["currency_legs"], 0)
        self.assertIn("p_modules", artifact)
        # the anchor gate compares the walk with the measured nodes at large
        gate = checks["gates"]["anchor"]
        self.assertFalse(gate["not_applicable"])
        self.assertIsNotNone(gate["reachability"])
        # every leg carries its tier and every segment its distance
        for leg in rec["walk"]["chain"]:
            if leg["kind"] == "step":
                self.assertIn(leg["edge"]["tier"], (1, 2))
        # no statements were written, so the three model gates are not applicable and pass
        for name in ("title", "direction", "context"):
            self.assertTrue(checks["gates"][name]["not_applicable"])
            self.assertTrue(checks["gates"][name]["pass"])
        view = service.view(rec)
        self.assertEqual(view["checks"]["gates"], checks["gates"])
        self.assertEqual(view["checks"]["anchor"]["gene"], "Aaa")
        self.assertIsInstance(view["checks"]["rendered"], bool)
        self.assertIn("segments", view)
        self.assertEqual(view["design_card"]["system"], "not stated")

    def test_an_unanchored_run_says_so(self):
        rec, _network, _graph, _tag = service.run(fx.make_job(), "job2", "pathway:tst00001", policy="greedy",
                                                  data_dir=self.data_dir, use_mongo=False)
        self.assertIsNone(rec["checks"]["anchor"])
        gate = rec["checks"]["gates"]["anchor"]
        self.assertTrue(gate["not_applicable"])
        self.assertTrue(gate["pass"])
        self.assertEqual(rec["design_card"]["perturbed_genes"], [])

    def test_the_user_card_names_the_gene(self):
        card = service.clean_card({"perturbation": "x", "perturbed_genes": "Alpha, aaa, zzz",
                                   "perturbation_direction": "Down", "system": "B cells"})
        self.assertEqual(card["perturbed_genes"], ["Alpha", "aaa", "zzz"])
        self.assertEqual(card["perturbation_direction"], "down")
        self.assertEqual(card["system"], "B cells")
        self.assertNotIn("perturbation_direction", service.clean_card({"perturbation_direction": "sideways"}) or {})
        rec, _n, _g, _t = service.run(fx.make_job(), "job3", "pathway:tst00001", policy="greedy",
                                      data_dir=self.data_dir, use_mongo=False,
                                      card_override={"perturbed_genes": ["Aaa"], "perturbation_direction": "down"})
        self.assertEqual(rec["checks"]["anchor"]["direction"], "down")
        self.assertEqual(rec["design_card"]["source"], "user")

    def test_a_currency_leg_fails_the_artifact_gate(self):
        data_dir = fx.make_data_dir()
        self.addCleanup(shutil.rmtree, data_dir, True)
        net = net_mod.build_network("tst", data_dir)
        graph = net.filter_pathway("KEGG:tst00001")
        ov = ov_mod.overlay_job(graph, fx.make_job())
        walker = policies.greedy(Walker(graph, ov, "KEGG:tst00001", params_for("pathway")))
        gate = service.artifact_gate(walker)
        self.assertEqual(gate["currency_legs"], 0)
        null_why = gate["why"]
        # forge a leg through ATP onto the sealed chain
        walker.chain[0].src = "c:C00002"
        gate = service.artifact_gate(walker)
        self.assertEqual(gate["currency_legs"], 1)
        self.assertFalse(gate["pass"])
        self.assertIn("currency metabolite", gate["why"])
        # the currency reason is added to the null's own, never put in its place
        self.assertEqual(gate["why"], null_why + ("; " if null_why else "") +
                         "1 leg(s) run through a currency metabolite")

    def test_a_null_failure_keeps_its_reason_beside_a_currency_leg(self):
        net = net_mod.build_network("tst", self.data_dir)
        graph = net.filter_pathway("KEGG:tst00001")
        ov = ov_mod.overlay_job(graph, fx.make_job())
        walker = policies.greedy(Walker(graph, ov, "KEGG:tst00001", params_for("pathway")))
        walker.chain[0].src = "c:C00002"
        failed = {"pass": False, "why": "the null's reason"}
        with mock.patch.object(service.null_mod, "structure_null", return_value=dict(failed)):
            gate = service.artifact_gate(walker)
        self.assertEqual(gate["why"], "the null's reason; 1 leg(s) run through a currency metabolite")

    def test_check_1_decides_on_the_network_walk_only(self):
        # The same failing null on both scopes: advisory on the pathway, a
        # block on the network. The other gates are not applicable here.
        failed = {"pass": False, "untestable": True, "why": "could not be tested on this data"}
        for scope, advisory in (("pathway:tst00001", True), ("network", False)):
            with mock.patch.object(service, "artifact_gate", return_value=dict(failed)):
                rec, _n, _g, tag = service.run(fx.make_job(), "job5", scope, policy="greedy",
                                               data_dir=self.data_dir, use_mongo=False)
            gates = rec["checks"]["gates"]
            self.assertEqual(gates["artifact"].get("advisory", False), advisory, scope)
            self.assertTrue(all(gates[n]["pass"] for n in service.GATES if n != "artifact"), scope)
            self.assertEqual(rec["checks"]["rendered"], advisory, scope)
            self.assertEqual(service.view(rec)["checks"]["rendered"], advisory, scope)

    def test_a_currency_leg_still_hides_a_pathway_walk(self):
        # Only the null's half of check 1 is advisory: a leg through ATP is a
        # definite artifact, untestable null or not.
        failed = {"pass": False, "untestable": True, "currency_legs": 1,
                  "why": "could not be tested on this data; 1 leg(s) run through a currency metabolite"}
        with mock.patch.object(service, "artifact_gate", return_value=dict(failed)):
            rec, _n, _g, _tag = service.run(fx.make_job(), "job6", "pathway:tst00001", policy="greedy",
                                            data_dir=self.data_dir, use_mongo=False)
        self.assertNotIn("advisory", rec["checks"]["gates"]["artifact"])
        self.assertFalse(rec["checks"]["rendered"])
        view = service.view(rec)
        self.assertFalse(view["checks"]["rendered"])
        self.assertNotIn("advisory", view["checks"]["gates"]["artifact"])

    def test_regate_reads_a_pathway_record_with_the_shipped_rule(self):
        from src.classes.AIInterpret.walker import harness
        rec, _n, _g, _tag = service.run(fx.make_job(), "job7", "pathway:tst00001", policy="greedy",
                                        data_dir=self.data_dir, use_mongo=False)
        path = os.path.join(self.data_dir, "regate.json")
        real_build = service.build

        def build(job, scope, data_dir=None, use_mongo=True, card=None, aliases=None):
            return real_build(job, scope, data_dir, False, card, aliases)      # no Mongo in a unit test

        for null, shown in (({"pass": False, "untestable": True, "why": "could not be tested"}, True),
                            ({"pass": False, "currency_legs": 2, "why": "2 leg(s) ..."}, False)):
            harness._save(path, rec)
            with mock.patch.object(service, "build", side_effect=build), \
                    mock.patch.object(service, "artifact_gate", return_value=dict(null)):
                out = harness.regate(path, fx.make_job(), "pathway:tst00001", data_dir=self.data_dir)
            self.assertIs(out["checks"]["rendered"], shown, null)
            self.assertIs(out["checks"]["gates"]["artifact"].get("advisory", False), shown, null)
            self.assertEqual(harness._load(path)["checks"]["rendered"], shown, "saved as computed")


def _gates(*failing):
    """The five gates, those named failing and the rest passed."""
    return {name: ({"pass": False, "why": "failed"} if name in failing else {"pass": True}) for name in service.GATES}


def _sealed(scope, gates, rendered):
    """The least of a sealed record view() reads."""
    return {"schema": 2, "job": "J1", "scope": scope, "sealed_at": "2026-10-20T10:00:00",
            "walk": {"chain": [], "seen": []}, "results": {"summary": "S", "paragraphs": [{"text": "P"}]},
            "checks": {"gates": gates, "rendered": rendered}}


class RenderRuleTest(unittest.TestCase):
    """Check 1 hides the text only on the network walk; on a pathway walk it is
    advisory. The other four always decide."""

    def test_the_rule_on_both_scopes(self):
        self.assertTrue(service.renders("KEGG:hsa05219", _gates("artifact")))
        self.assertFalse(service.renders("network", _gates("artifact")))
        self.assertFalse(service.renders("KEGG:hsa05219", _gates("artifact", "context")))
        self.assertFalse(service.renders("Reactome:R-HSA-1", _gates("anchor")))
        self.assertTrue(service.renders("network", _gates()))
        self.assertEqual(service.advisory_gates("network", _gates("artifact")), ())
        self.assertEqual(service.advisory_gates("KEGG:hsa05219", _gates("artifact")), ("artifact",))
        self.assertEqual(service.advisory_gates("KEGG:hsa05219", {}), ("artifact",))
        # a leg through a currency metabolite is not the null's low power: it blocks
        currency = _gates("artifact")
        currency["artifact"]["currency_legs"] = 1
        self.assertEqual(service.advisory_gates("KEGG:hsa05219", currency), ())
        self.assertFalse(service.renders("KEGG:hsa05219", currency))

    def test_a_pathway_walk_sealed_before_the_rule_renders_now(self):
        # job 7O521E0Y0y's hsa05219 walk: held back by check 1 alone
        gates = _gates("artifact")
        gates["artifact"]["untestable"] = True
        rec = _sealed("KEGG:hsa05219", gates, False)
        v = service.view(rec)
        self.assertTrue(v["checks"]["rendered"])
        self.assertTrue(v["checks"]["gates"]["artifact"]["advisory"])
        self.assertNotIn("advisory", rec["checks"]["gates"]["artifact"], "view() leaves the record as sealed")
        # the network walk keeps the blocking rule, and another gate still decides
        v = service.view(_sealed("network", _gates("artifact"), False))
        self.assertFalse(v["checks"]["rendered"])
        self.assertNotIn("advisory", v["checks"]["gates"]["artifact"])
        self.assertFalse(service.view(_sealed("KEGG:hsa05219", _gates("artifact", "title"), False))["checks"]["rendered"])

    def test_a_view_stored_before_the_rule_is_read_with_it(self):
        stored = json.loads(json.dumps({"scope": "KEGG:hsa05219",
                                        "checks": {"gates": _gates("artifact"), "rendered": False}}))
        self.assertTrue(service.apply_render_rule(stored)["checks"]["rendered"])
        # a walk sealed before the gates keeps its flag; a view with no checks is left alone
        self.assertTrue(service.apply_render_rule({"scope": "KEGG:x", "checks": {"gates": {}, "rendered": True}})
                        ["checks"]["rendered"])
        self.assertTrue(service.view(_sealed("KEGG:hsa05219", {}, True))["checks"]["rendered"])
        self.assertEqual(service.apply_render_rule({"chain": []}), {"chain": []})
        # a view marked advisory although a currency leg failed it (sealed
        # before the currency half kept blocking) loses the mark and hides
        stale = _gates("artifact")
        stale["artifact"].update(currency_legs=1, advisory=True)
        v = service.apply_render_rule({"scope": "KEGG:hsa05219", "checks": {"gates": stale, "rendered": True}})
        self.assertFalse(v["checks"]["rendered"])
        self.assertNotIn("advisory", v["checks"]["gates"]["artifact"])
        self.assertTrue(stale["artifact"]["advisory"], "the stored gate is copied, not edited")


class AnswerCountTest(unittest.TestCase):
    def test_every_answer_is_counted_per_model(self):
        from src.classes.AIInterpret import model_fallback
        before = model_fallback.ANSWERS.get(("http://x", "m"), 0)
        model_fallback.mark_down("http://x", "m", "boom")
        model_fallback.mark_up("http://x", "m")
        model_fallback.mark_up("http://x", "m")
        self.assertEqual(model_fallback.ANSWERS[("http://x", "m")], before + 2)
        self.assertFalse(model_fallback.is_down("http://x", "m"))


class DirectionGateTest(unittest.TestCase):
    def test_a_dropped_contradiction_does_not_fail_the_gate(self):
        kept = [{"n": 1, "direction": [{"gene": "Inpp5d", "pathway": "PI3K-AKT", "class": "inhibitor", "data_sign": -1,
                                       "implied": "up", "claimed": "up", "consistent": True, "insensitive": False}]},
                {"n": 2, "direction": None}]
        dropped = [{"n": 3, "claim": "Cish derepresses", "by": "direction check"}, {"n": 4, "claim": "x", "by": "verifier"}]
        gate = service.direction_gate(kept, dropped)
        self.assertTrue(gate["pass"])
        self.assertEqual((gate["checked"], gate["consistent"], gate["dropped"]), (1, 1, 1))
        kept[0]["direction"][0]["consistent"] = False
        kept[0]["direction"][0]["claimed"] = "down"
        self.assertFalse(service.direction_gate(kept, dropped)["pass"])
        self.assertTrue(service.direction_gate([{"n": 1}], [])["not_applicable"])


class ContextGateTest(unittest.TestCase):
    def test_a_rewrite_that_drops_the_panel_gene_drops_its_old_verdict(self):
        failing = [{"n": 4, "direction": [{"consistent": False, "insensitive": True}]},
                   {"n": 5, "direction": [{"consistent": False, "insensitive": False}]}]
        verdicts = {4: failing[0]["direction"], 5: failing[1]["direction"], 6: [{"consistent": True}]}
        again = {5: [{"consistent": True, "insensitive": False}]}          # the rewrite of 4 cites no panel gene
        service._refresh_direction(failing, again, verdicts)
        self.assertIsNone(failing[0]["direction"])
        self.assertEqual(failing[1]["direction"], again[5])
        self.assertEqual(set(verdicts), {5, 6})
        # and the gate over the kept statements passes
        self.assertTrue(service.direction_gate(failing, [])["pass"])

    def test_the_five_check_cli_passes_the_scope_it_was_given(self):
        """--scope network used to be rewritten to the example pathway, so the
        network interpretation could not be measured at all. The harness is
        imported inside main(), so the patch goes on the module it imports."""
        from unittest import mock
        from src.classes.AIInterpret.walker import cli, harness
        out = tempfile.mkdtemp()
        try:
            for asked, expected in (("network", "network"), ("pathway:mmu04068", "pathway:mmu04068")):
                with mock.patch.object(harness, "run_five", return_value={}) as run_five, \
                        mock.patch.object(harness, "report", return_value=""):
                    cli.main(["--job", "J", "--scope", asked, "--five-checks", "--only", "artifact", "--out", out])
                self.assertEqual(run_five.call_args.kwargs["scope"], expected)
        finally:
            shutil.rmtree(out, ignore_errors=True)

    def test_the_harness_reads_only_run_files_and_reports_without_a_decoy(self):
        from src.classes.AIInterpret.walker import harness
        self.assertEqual(harness._record_key("real", "pathway_mmu04068_2.json"), ("pathway_mmu04068", "2"))
        self.assertEqual(harness._record_key("anchor_example", "decoy-Nr0b1_0.json"), ("decoy-Nr0b1", "0"))
        self.assertIsNone(harness._record_key("context", "labels.json"))
        self.assertIsNone(harness._record_key("real", "summary.json"))
        self.assertIsNone(harness._record_key("real", "notes.txt"))
        run = {"reachability": 0.9, "enrichment": {"p": 0.001}, "summary": {"statements": 3, "modules": 2}}
        summary = {"job": "j", "scope": "network", "repeats": 1,
                   "anchor": {"gene": "Ikzf1", "decoy": None, "targets": 30, "pass": True,
                              "arms": {"anchored": [run], "unanchored": [dict(run, reachability=0.2)]},
                              "rank_p": {"reachability": {"unanchored": 0.05}, "enrichment": {"unanchored": 0.05}}}}
        text = harness.report(summary)
        self.assertIn("decoy arm was not run", text)
        self.assertIn("0.05 (unanchored)", text)
        self.assertNotIn("(decoy)", text)

    def test_the_gate_counts_qualified_and_unqualified_citations(self):
        papers = {1: {"context": {"organism": "mouse", "system": "B-Lymphocytes",
                                  "match": {"organism": "same", "system": "same"}}},
                  2: {"context": {"organism": "human", "system": "Hepatocytes",
                                  "match": {"organism": "other", "system": "other"}}},
                  3: {"context": {"organism": "human", "system": "unknown",
                                  "match": {"organism": "other", "system": "unknown"}}}}
        kept = [{"n": 1, "claim": "c", "prose": "Foxo1 rose [1]. In human hepatocytes Foxo1 does the same [2].",
                 "papers": [1, 2], "evidence": [{"ref": 1}, {"ref": 2}]},
                {"n": 2, "claim": "c2", "prose": "Cish is a SOCS protein [3].", "papers": [3], "evidence": [{"ref": 3}]}]
        gate = service.context_gate(kept, papers)
        self.assertEqual((gate["cited"], gate["in_context"], gate["qualified"], gate["unqualified_other"]), (3, 1, 1, 1))
        self.assertFalse(gate["pass"])
        self.assertIn("another organism", gate["why"])
        kept[1]["prose"] = "In human cells, Cish is a SOCS protein [3]."
        gate = service.context_gate(kept, papers)
        self.assertEqual(gate["unqualified_other"], 0)
        self.assertTrue(gate["pass"])
        kept[1]["evidence"] = []
        gate = service.context_gate(kept, papers)
        self.assertEqual(gate["unconfirmed"], 1)
        self.assertFalse(gate["pass"])
        self.assertTrue(service.context_gate([], papers)["not_applicable"])

    def test_citing_sentences_and_context_named(self):
        stmt = {"claim": "the claim", "prose": "Foxo1 rose to +2.13 [e3]. FoxO drives Bim [2, 5]. Bim is pro-apoptotic.",
                "beyond": [{"claim": "Bim is a FoxO target", "paper": 2}, {"claim": "x", "paper": 9}]}
        self.assertEqual(verify.citing_sentences(stmt, 2), ["FoxO drives Bim [2, 5]."])
        self.assertEqual(verify.citing_sentences(stmt, 5), ["FoxO drives Bim [2, 5]."])
        self.assertEqual(verify.citing_sentences(stmt, 9), ["x"])
        self.assertEqual(verify.citing_sentences(stmt, 7), ["the claim"])
        ctx = {"organism": "human", "system": "T-Lymphocytes", "match": {"organism": "other", "system": "other"}}
        self.assertTrue(verify.context_named("as shown in human T cells [3]", ctx))
        self.assertTrue(verify.context_named("in patients' lymphocytes [3]", ctx))
        self.assertFalse(verify.context_named("Cish is a SOCS protein [3]", ctx))
        # the same organism, another system: the phrase a Writer uses for the heading names it
        same = {"organism": "mouse", "system": "T-Lymphocytes", "match": {"organism": "same", "system": "other"}}
        self.assertTrue(verify.context_named("in mouse T cells [3]", same))
        self.assertTrue(verify.context_named("in T-cells [3]", same))
        self.assertFalse(verify.context_named("in mouse B cells [3]", same))
        liver = {"organism": "mouse", "system": "Hepatocytes", "match": {"organism": "same", "system": "other"}}
        self.assertTrue(verify.context_named("in mouse liver [2]", liver))
        # a system named only by generic words ("HL-60 Cells" -> "HL-60") is not satisfied by "cells"
        hl60 = {"organism": "human", "system": "HL-60 Cells", "match": {"organism": "same", "system": "other"}}
        self.assertFalse(verify.context_named("in these cells Tspan3 falls [2]", hl60))
        self.assertTrue(verify.context_named("in HL-60 cells Tspan3 falls [2]", hl60))
        generic = {"organism": "mouse", "system": "Cells, Cultured", "match": {"organism": "same", "system": "other"}}
        self.assertTrue(verify.context_named("anything", generic))
        self.assertTrue(verify.context_named("anything", {"match": {"organism": "same"}}))
        self.assertTrue(verify.context_named("anything", None))

    def test_an_out_of_context_citation_needs_its_qualifier(self):
        data_dir = fx.make_data_dir()
        try:
            net = net_mod.build_network("tst", data_dir)
            graph = net.filter_pathway("KEGG:tst00001")
            ov = ov_mod.overlay_job(graph, fx.make_job())
            walker = policies.greedy(Walker(graph, ov, "KEGG:tst00001", params_for("pathway")))
            leg = walker.record()["chain"][0]
            node = leg["to"]
            layer = ov.layers[node][0]
            papers = {4: {"pmid": "4", "title": "t", "abstract": "%s in liver" % walker.label(node),
                          "context": {"organism": "human", "system": "Hepatocytes",
                                      "match": {"organism": "other", "system": "other"}}}}
            stmt = {"n": 1, "claim": "a claim", "prose": "%s moves; it is a hub [4]." % walker.label(node),
                    "cites": [[walker.label(node), layer["omic"]]], "legs": [1],
                    "grounded_in": [{"leg": 1, "db": "KEGG"}], "beyond": [], "papers": [4]}
            if not layer["relevant"]:
                stmt["prose"] += " (not relevant)"
            problems = verify.verify_statement(stmt, walker, papers, read={4}, names_genes=False)
            self.assertTrue(any("is a human Hepatocytes paper" in p for p in problems), problems)
            stmt["prose"] = stmt["prose"].replace("it is a hub [4]", "in human hepatocytes it is a hub [4]")
            problems = verify.verify_statement(stmt, walker, papers, read={4}, names_genes=False)
            self.assertFalse(any("paper; say so" in p for p in problems), problems)
        finally:
            shutil.rmtree(data_dir, ignore_errors=True)


class TitleGateOnResultsTest(unittest.TestCase):
    def test_tiers_are_the_verbs_licence(self):
        chain = [{"n": 1, "kind": "step", "from": "a", "to": "b", "edge": {"db": "KEGG", "subtype": "activation", "tier": 1}}]
        self.assertEqual(tiers.statement_tier({"legs": [1]}, chain), "mechanism")
        results = {"title": "Results", "summary": "Foxo1 rose."}
        self.assertEqual(tiers.mechanistic_verbs(results["title"] + " " + results["summary"]), [])


    def test_narrator_receives_tier_near_anchor_and_gene_guidance(self):
        from src.classes.AIInterpret.walker import narrate
        data_dir = fx.make_data_dir()
        self.addCleanup(shutil.rmtree, data_dir, True)
        net = net_mod.build_network("tst", data_dir)
        graph = net.filter_pathway("KEGG:tst00001")
        ov = ov_mod.overlay_job(graph, fx.make_job())
        walker = policies.greedy(Walker(graph, ov, "KEGG:tst00001", params_for("pathway")))
        chain = walker.record()["chain"]
        first_node = chain[0]["from"]
        second_node = chain[0]["to"]
        val = ov.layer_text(second_node).split("·")[0].split()[-1]
        anchor = {"gene": walker.label(first_node), "node": first_node, "direction": "up", "in_graph": True}
        statements = [
            {"n": 1, "claim": "%s activates %s" % (walker.label(first_node), walker.label(second_node)),
             "prose": "%s read %s [e1]." % (walker.label(second_node), val),
             "cites": [[walker.label(first_node), "Gene expression"], [walker.label(second_node), "Gene expression"]],
             "legs": [1], "tier": "mechanism"},
            {"n": 2, "claim": "Eee shifted", "prose": "Eee shifted.", "cites": [["Eee", "Gene expression"]],
             "legs": [1], "tier": "association"},
        ]
        prompts = []

        class _Client(object):
            def complete_json(self, messages, *args, **kwargs):
                prompts.append((messages[0]["content"], messages[1]["content"]))
                return {"title": "%s pathway changes" % walker.label(first_node),
                        "summary": "%s rose." % walker.label(second_node),
                        "paragraphs": [
                            {"from_statement": 1, "legs": [1],
                             "text": ("%s read %s [e1]. " % (walker.label(second_node), val)) * 12},
                            {"from_statement": 2, "legs": [1],
                             "text": ("%s read %s [e1]. " % (walker.label(second_node), val)) * 12},
                        ]}

        checks = {"gates": {}}
        service._narrate(_Client(), "card", "chain", statements, [], walker, {}, "pathway:tst00001",
                         checks, (10, 5000), anchor=anchor)
        system_msg, user_msg = prompts[0]
        self.assertIn("STATEMENT TIER GUIDANCE", system_msg)
        self.assertIn("KEPT STATEMENTS", system_msg)
        self.assertIn('"tier": "mechanism"', user_msg)
        self.assertIn('"tier": "association"', user_msg)
        self.assertIn('"near_anchor": true', user_msg)
        self.assertIn("Genes with mechanism backing", user_msg)
        self.assertIn("Genes with association-only backing", user_msg)
        self.assertIn("Eee", user_msg.split("Genes with association-only backing")[1])

        # Without any mechanism statement, narrate() instructs associational wording only
        prompts.clear()
        narrate.narrate(_Client(), "card", [{"n": 1, "tier": "association", "claim": "Bbb fell",
                                             "cites": [["Bbb", "Gene expression"]]}],
                        "chain", "", anchor=anchor)
        self.assertIn("No kept statement has mechanism backing", prompts[0][1])


    def test_unknown_anchor_direction_is_inferred_from_data_in_service_run(self):
        data_dir = fx.make_data_dir()
        self.addCleanup(shutil.rmtree, data_dir, True)
        rec, _n, _g, _t = service.run(
            fx.make_job(), "job-infer", "pathway:tst00001", policy="greedy",
            data_dir=data_dir, use_mongo=False,
            card_override={"perturbed_genes": ["Aaa"], "perturbation_direction": "unknown"})
        self.assertEqual(rec["checks"]["anchor"]["gene"], "Aaa")
        self.assertEqual(rec["checks"]["anchor"]["direction"], "up")
        self.assertEqual(rec["checks"]["anchor"]["direction_source"], "data")


    def test_narrator_caps_connectives_and_adds_per_paragraph_word_budget(self):
        from src.classes.AIInterpret.walker import narrate
        prompts = []

        class _Client(object):
            def complete_json(self, messages, *args, **kwargs):
                prompts.append(messages[0]["content"])
                return {"title": "Results", "summary": "Genes changed.",
                        "paragraphs": [{"from_statement": i + 1, "legs": [1], "text": "Gene shifted."}
                                       for i in range(20)]}

        kept = [{"n": i + 1, "tier": "association", "claim": "G%d fell" % i,
                 "cites": [["G%d" % i, "Gene expression"]]} for i in range(20)]
        narrate.narrate(_Client(), "card", kept, "chain", "", words=(800, 3000))
        system_msg = prompts[0]
        self.assertIn("at most 5 connective paragraphs", system_msg)
        self.assertIn("around 115 words or fewer", system_msg)
        self.assertIn("strictly under 3000 words", system_msg)


if __name__ == "__main__":
    unittest.main()
