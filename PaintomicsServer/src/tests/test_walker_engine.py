#!/usr/bin/env python3
"""The walker engine on a synthetic organism: network, overlay, heat, the two
scans, the six tools' rules, and the scripted policies. Offline; no Mongo.

    cd PaintomicsServer && PYTHONPATH=. python -m src.tests.test_walker_engine
"""
import math
import os
import re
import shutil
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from src.classes.AIInterpret.walker import heat as heat_mod      # noqa: E402
from src.classes.AIInterpret.walker import network as net_mod    # noqa: E402
from src.classes.AIInterpret.walker import overlay as ov_mod     # noqa: E402
from src.classes.AIInterpret.walker import policies              # noqa: E402
from src.classes.AIInterpret.walker import verify                # noqa: E402
from src.classes.AIInterpret.walker.walk import Walker, params_for  # noqa: E402
from src.tests import walker_fixture as fx                       # noqa: E402


class WalkerEngineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data_dir = fx.make_data_dir()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.data_dir, ignore_errors=True)

    def fresh(self, scope="KEGG:tst00001"):
        net = net_mod.build_network("tst", self.data_dir)
        graph = net.filter_pathway(scope) if scope != "network" else net
        ov = ov_mod.overlay_job(graph, fx.make_job())
        return graph, ov

    # ---- network -------------------------------------------------------
    def test_network_reads_signs_tags_and_symbols(self):
        net = net_mod.build_network("tst", self.data_dir)
        self.assertEqual(set(net.nodes), {"g:1", "g:2", "g:3", "g:4", "g:5", "g:6", "g:7"})
        self.assertEqual(net.nodes["g:1"]["label"], "Aaa")
        self.assertEqual(net.edges[("g:1", "g:2")]["sign"], 1)
        self.assertEqual(net.edges[("g:2", "g:3")]["sign"], -1)
        self.assertEqual(net.edges[("g:4", "g:5")]["sign"], 0)
        self.assertEqual(net.edges[("g:1", "g:2")]["tags"], ["KEGG:tst00001"])
        self.assertEqual(sorted(net.nodes["g:1"]["pathways"]), ["KEGG:tst00001", "KEGG:tst00002"])
        self.assertEqual(net.pathway_name("KEGG:tst00001"), "Test pathway one")
        self.assertEqual(net.uniprot_to_kegg["P00002"], "2")

    def test_pathway_filter_keeps_only_that_pathways_edges(self):
        net = net_mod.build_network("tst", self.data_dir)
        one = net.filter_pathway("KEGG:tst00001")
        self.assertEqual(set(one.nodes), {"g:1", "g:2", "g:3", "g:4", "g:5"})
        self.assertNotIn(("g:1", "g:6"), one.edges)

    def test_cache_round_trip(self):
        net = net_mod.load_or_build("tst", self.data_dir)
        again = net_mod.load_or_build("tst", self.data_dir)
        self.assertEqual(net.to_dict()["edges"], again.to_dict()["edges"])
        self.assertTrue(os.path.exists(os.path.join(
            self.data_dir, "current", "tst", "universal_network.v%d.json.gz" % net_mod.CACHE_VERSION)))

    # ---- overlay -------------------------------------------------------
    def test_r_is_the_or_of_a_nodes_own_layers(self):
        graph, ov = self.fresh()
        self.assertTrue(ov.r["g:2"])          # relevant only in the second condition
        self.assertFalse(ov.r["g:3"])
        self.assertTrue(ov.r["g:5"])          # by proteomics alone
        self.assertEqual(ov.N, 5 + 2)         # five genes + two miRNA nodes
        self.assertEqual(ov.K, 4 + 1)         # A, B, D, E + miR-1

    def test_a_locus_tag_gene_id_is_its_own_node(self):
        """A bacterium's or a plant's KEGG gene id is its locus tag, not
        digits (SAUSA300_0001, b2029, AT1G01010): it mapped onto no node, and
        every walk on such an organism failed with "no seed candidate"."""
        net = net_mod.build_network("tst", self.data_dir)
        net.add_node("g:TST_0001", "TST_0001", "gene")
        self.assertEqual(ov_mod.node_for_feature(net, "TST_0001", "gene"), "g:TST_0001")
        self.assertIsNone(ov_mod.node_for_feature(net, "TST_9999", "gene"))
        self.assertEqual(ov_mod.node_for_feature(net, "P00002", "gene"), "g:2")
        self.assertEqual(ov_mod.node_for_feature(net, "4", "gene"), "g:4")

    def test_values_travel_as_text_with_the_users_labels(self):
        graph, ov = self.fresh()
        text = ov.layer_text("g:1")
        self.assertIn("0h +0.10 · 2h +1.50 · 6h +2.20", text)
        self.assertIn("relevant", text)
        self.assertEqual(ov.labels["Gene expression"], ["0h", "2h", "6h"])
        self.assertIsNone(ov.labels["miRNA-seq"])
        self.assertIn("c1 +0.40 · c2 +0.90", ov.layer_text("mir:tst-miR-1"))
        self.assertEqual(sorted(name for name, labels in ov.labels.items() if labels is None), ["miRNA-seq"])

    def test_a_header_stored_as_the_string_none_is_no_header(self):
        self.assertIsNone(ov_mod._shorten_labels("None"))
        self.assertIsNone(ov_mod._shorten_labels(None))
        self.assertIsNone(ov_mod._shorten_labels(["#id"]))
        self.assertEqual(ov_mod._shorten_labels(["#id", "Ikaros/Control_0h", "Ikaros/Control_24h"]), ["0h", "24h"])
        self.assertEqual(ov_mod.values_text([0.5, -1.25], None), "c1 +0.50 · c2 −1.25")

    def test_mirna_rows_become_nodes_with_target_edges(self):
        graph, ov = self.fresh()
        self.assertIn("mir:tst-miR-1", graph.nodes)
        self.assertEqual(graph.nodes["mir:tst-miR-1"]["kind"], "miRNA")
        self.assertEqual(graph.edges[("mir:tst-miR-1", "g:2")]["sign"], -1)
        self.assertEqual(graph.edges[("mir:tst-miR-1", "g:4")]["tags"], ["job:miRNA-seq"])
        self.assertTrue(ov.r["mir:tst-miR-1"])
        self.assertFalse(ov.r["mir:tst-miR-2"])

    # ---- heat ----------------------------------------------------------
    def test_a_degree_one_node_cannot_beat_the_base_rate(self):
        graph, ov = self.fresh()
        ceiling = -math.log10(ov.K / ov.N) + 1e-9
        for node_id, h in ov.heat.items():
            if h["n"] == 1:
                self.assertLessEqual(h["heat"], ceiling + 0.3, node_id)
        self.assertGreater(ov.heat["g:1"]["heat"], ov.heat["g:3"]["heat"])

    def test_vectorised_heat_matches_the_per_node_test(self):
        from scipy.stats import hypergeom
        graph, ov = self.fresh()
        N = ov.N
        K = ov.K
        for node_id, h in ov.heat.items():
            nb = graph.neighbours(node_id)
            n = sum(1 for w in nb if w in ov.measured)
            x = sum(1 for w in nb if w in ov.measured and ov.r.get(w))
            n_total = N - (1 if node_id in ov.measured else 0)
            k_total = K - (1 if (node_id in ov.measured and ov.r.get(node_id)) else 0)
            p = float(hypergeom.sf(x - 1, n_total, k_total, n)) if n else 1.0
            self.assertEqual((h["n"], h["x"], h["degree"]), (n, x, len(nb)), node_id)
            self.assertAlmostEqual(h["p"], p, places=12, msg=node_id)

    def test_a_nan_value_is_unmeasured_not_a_negative_reading(self):
        self.assertEqual(ov_mod.values_text([float("nan"), 1.5, "x", None], ["0h", "2h", "6h", "12h"]), "2h +1.50")

    def test_the_signature_sees_every_file_the_build_reads(self):
        data_dir = fx.make_data_dir()
        try:
            org = os.path.join(data_dir, "current", "tst")
            before = net_mod._signature(org)
            with open(os.path.join(org, "pathways.list"), "a") as handle:
                handle.write("path:tst00003\tA third pathway - Test organism (tst)\n")
            self.assertNotEqual(before, net_mod._signature(org))
        finally:
            shutil.rmtree(data_dir, ignore_errors=True)

    def test_graph_scan_flags_non_adjacent_candidates(self):
        graph, ov = self.fresh()
        rows = heat_mod.scan_graph(graph, ov, sep=1, limit=12)
        cands = [r for r in rows if r["candidate"]]
        self.assertTrue(cands)
        ids = [r["id"] for r in cands]
        for a in ids:
            for b in ids:
                if a != b:
                    self.assertNotIn(b, graph.neighbours(a), "%s and %s are adjacent" % (a, b))
        self.assertTrue(all(r["r"] == 1 for r in cands))
        self.assertEqual(rows, sorted(rows, key=lambda r: (-r["heat"], -r["degree"], r["label"])))

    def test_here_scan_reports_distance_and_first_hop(self):
        graph, ov = self.fresh()
        rows = heat_mod.scan_here(graph, ov, "g:1", 2, {"g:1"})
        by_id = {r["id"]: r for r in rows}
        self.assertEqual(by_id["g:2"]["distance"], 1)
        self.assertEqual(by_id["g:3"]["distance"], 2)
        self.assertEqual(by_id["g:3"]["via"], "Bbb")
        self.assertNotIn("g:1", by_id)

    # ---- the six tools -------------------------------------------------
    def test_plan_refuses_what_the_spec_says(self):
        graph, ov = self.fresh()
        w = Walker(graph, ov, "KEGG:tst00001", params_for("pathway"))
        w.scan("graph")
        cands = [r for r in w.ranked if r["candidate"]]
        non = [r for r in w.ranked if not r["candidate"]]
        self.assertTrue(w.plan_walk([non[0]["label"]], 5).startswith("REFUSED"))
        self.assertTrue(w.plan_walk([], 5).startswith("REFUSED"))
        self.assertTrue(w.plan_walk([cands[0]["label"]], 2).startswith("REFUSED"))
        self.assertTrue(w.plan_walk([cands[0]["label"]], 41).startswith("REFUSED"))
        self.assertFalse(w.plan_walk([cands[0]["label"]], 6).startswith("REFUSED"))
        self.assertTrue(w.plan_walk([cands[0]["label"]], 6).startswith("REFUSED"))   # once
        self.assertEqual(w.budget, {"steps": 6, "jumps": 1, "notes": 3})
        self.assertEqual(w.current, cands[0]["id"])

    def test_step_rules(self):
        graph, ov = self.fresh()
        w = Walker(graph, ov, "KEGG:tst00001", params_for("pathway"))
        self.assertTrue(w.step("Bbb", "x", "").startswith("REFUSED"))        # before plan
        w.scan("graph")
        seed = [r for r in w.ranked if r["candidate"]][0]
        w.plan_walk([seed["label"]], 6)
        first = w.neighbour_rows()[0]
        self.assertTrue(w.step("Ggg", "x", "").startswith("REFUSED"))        # not a neighbour
        self.assertTrue(w.step(first["label"], "no layer named", "").startswith("REFUSED"))
        out = w.step(first["label"], "%s moves" % first["label"], "the first neighbour")
        self.assertTrue(out.startswith("e1 · %s → %s · KEGG · Test pathway one · " % (
            seed["label"], first["label"])), out)
        self.assertEqual(w.budget["steps"], 5)
        back = w.step(seed["label"], "%s again" % seed["label"], "back")     # the other direction
        self.assertTrue(back.startswith("e2"), back)
        self.assertTrue(w.step(first["label"], first["label"], "again").startswith("REFUSED"))  # closed
        self.assertIn((seed["id"], first["id"]), w.closed)
        shown = {r["id"] for r in w.neighbour_rows(seed["id"])}
        self.assertTrue(shown <= set(w.seen))                                  # shown = seen
        self.assertTrue(any(v not in w.visited for v in shown))

    def test_a_move_shows_the_relevant_neighbours_layers(self):
        graph, ov = self.fresh()
        w = Walker(graph, ov, "KEGG:tst00001", params_for("pathway"))
        w.scan("graph")
        seed = [r for r in w.ranked if r["candidate"]][0]
        answer = w.plan_walk([seed["label"]], 6)
        relevant = [r for r in w.neighbour_rows() if r["r"] == 1 and r["open"]]
        if relevant:
            self.assertIn("relevant neighbours' layers:", answer)
            self.assertIn(relevant[0]["label"] + " (r=1", answer)
            self.assertIn(ov.layer_text(relevant[0]["id"]).splitlines()[0].split()[-1], answer)  # a value
        else:
            self.assertNotIn("relevant neighbours' layers:", answer)

    def test_jump_note_stop_rules(self):
        graph, ov = self.fresh()
        w = Walker(graph, ov, "KEGG:tst00001", params_for("pathway"))
        w.scan("graph")
        cands = [r["id"] for r in w.ranked if r["candidate"]]
        w.plan_walk(cands[:2], 6)
        self.assertTrue(w.jump("Ggg", "x", "").startswith("REFUSED"))
        self.assertTrue(w.jump(cands[0], "x", "").startswith("REFUSED"))      # standing on it
        if any(r["r"] == 1 and r["open"] for r in w.neighbour_rows()):
            self.assertIn("Step first", w.jump(cands[1], "next seed", ""))    # neighbourhood not read
            first = next(r for r in w.neighbour_rows() if r["r"] == 1 and r["open"])
            w.step(first["label"], first["label"], "read it")
        self.assertTrue(w.jump(cands[1], "next seed", "").startswith("J"))
        self.assertTrue(w.note("").startswith("REFUSED"))
        self.assertTrue(w.note("x" * 401).startswith("REFUSED"))
        self.assertTrue(w.note("a note").startswith("noted after e%d" % len(w.chain)))
        self.assertTrue(w.stop("done", "enough").startswith("done ·"))
        self.assertTrue(w.done)
        self.assertTrue(w.step("Aaa", "Aaa", "").startswith("REFUSED"))
        rec = w.record()
        self.assertEqual(rec["chain"][-1]["kind"], "jump")
        self.assertEqual(rec["notes"][0]["after_leg"], len(rec["chain"]))
        self.assertEqual(rec["stop_reason"], "enough")

    def test_here_scan_needs_a_plan_and_a_legal_radius(self):
        graph, ov = self.fresh()
        w = Walker(graph, ov, "KEGG:tst00001", params_for("pathway"))
        self.assertTrue(w.scan("here", 2).startswith("REFUSED"))
        w.scan("graph")
        seed = [r for r in w.ranked if r["candidate"]][0]
        w.plan_walk([seed["label"]], 6)
        self.assertTrue(w.scan("here", 7).startswith("REFUSED"))
        self.assertIn("within 2 step(s) of %s" % seed["label"], w.scan("here", 2))
        self.assertEqual(w.scans, 2)

    # ---- policies ------------------------------------------------------
    def test_greedy_is_deterministic_and_stays_legal(self):
        runs = []
        for _ in range(2):
            graph, ov = self.fresh()
            w = policies.greedy(Walker(graph, ov, "KEGG:tst00001", params_for("pathway")))
            self.assertTrue(w.done)
            self.assertEqual(w.refusals, 0)
            runs.append([(l["kind"], l["from"], l["to"]) for l in w.record()["chain"]])
        self.assertEqual(runs[0], runs[1])
        self.assertTrue(runs[0])

    def test_a_policy_returns_the_walker_when_nothing_is_relevant(self):
        graph, ov = self.fresh()
        for node_id in list(ov.r):
            ov.r[node_id] = False
        ov.K = 0
        ov.heat = heat_mod.compute_heat(graph, ov.measured, ov.r)
        for policy in (policies.greedy, policies.random_walk):
            w = policy(Walker(graph, ov, "KEGG:tst00001", params_for("pathway")))
            self.assertIsInstance(w, Walker)
            self.assertTrue(w.done)
            self.assertEqual(w.plan, None)
            self.assertEqual(w.record()["chain"], [])

    def test_the_cache_never_serves_an_omnipath_free_graph_to_a_caller_with_mongo(self):
        data_dir = fx.make_data_dir()
        try:
            without = net_mod.load_or_build("tst", data_dir)                        # no Mongo: cached
            self.assertEqual(without.sources.get("omnipath"), 0)
            self.assertNotIn(("g:1", "g:2"), {k for k, e in without.edges.items() if "OmniPath:opneTestPathway" in e["tags"]})
            with_db = net_mod.load_or_build("tst", data_dir, fx.FakeMongo(fx.OMNIPATH_DOCS))   # must rebuild
            self.assertEqual(with_db.sources.get("omnipath"), 1)
            self.assertIn("OmniPath:opneTestPathway", with_db.edges[("g:1", "g:2")]["tags"])
            again = net_mod.load_or_build("tst", data_dir, fx.FakeMongo(fx.OMNIPATH_DOCS))     # now cached
            self.assertEqual(again.sources.get("omnipath"), 1)
            self.assertEqual(net_mod.load_or_build("tst", data_dir, fx.FakeMongo([])).sources.get("omnipath"), 1)
        finally:
            shutil.rmtree(data_dir, ignore_errors=True)
        data_dir = fx.make_data_dir()
        try:
            empty = net_mod.load_or_build("tst", data_dir, fx.FakeMongo([]))       # asked, got nothing: not cached
            self.assertEqual(empty.sources.get("omnipath"), 0)
            self.assertFalse(os.path.exists(os.path.join(
                data_dir, "current", "tst", "universal_network.v%d.json.gz" % net_mod.CACHE_VERSION)))
            self.assertEqual(net_mod.load_or_build("tst", data_dir, fx.FakeMongo(fx.OMNIPATH_DOCS)).sources.get("omnipath"), 1)
        finally:
            shutil.rmtree(data_dir, ignore_errors=True)

    def test_random_policy_stays_legal(self):
        graph, ov = self.fresh()
        w = policies.random_walk(Walker(graph, ov, "KEGG:tst00001", params_for("pathway")))
        self.assertTrue(w.done)
        self.assertEqual(w.refusals, 0)

    def test_a_scripted_walk_never_runs_the_value_guard(self):
        """A policy's readings are layer lines; the guard on every scripted
        step made the structure null take 335 s on vRmKBo4E60 (heat4)."""
        def boom(*args, **kwargs):
            raise AssertionError("the value guard ran on a scripted walk")
        with mock.patch.object(verify, "invented_values", side_effect=boom) as invented, \
                mock.patch.object(verify, "heats_given_as_values", side_effect=boom) as given:
            for policy in (policies.greedy, policies.random_walk):
                graph, ov = self.fresh()
                w = policy(Walker(graph, ov, "KEGG:tst00001", params_for("pathway")))
                self.assertTrue(w.chain and w.done)
            graph, ov = self.fresh()
            w = policies.greedy_from(Walker(graph, ov, "KEGG:tst00001", params_for("pathway")), "g:1", 3)
            self.assertTrue(w.chain)
        invented.assert_not_called()
        given.assert_not_called()
        graph, ov = self.fresh()
        self.assertTrue(Walker(graph, ov, "KEGG:tst00001", params_for("pathway")).guard_values)   # a model's

    def test_a_scripted_walk_gives_the_walker_its_guard_back(self):
        """The policies turned the guard off for the walker's whole life, so a
        walker used again after a scripted walk ran unguarded (round heat7
        review)."""
        for policy, args in ((policies.greedy, ()), (policies.random_walk, ()), (policies.greedy_from, ("g:1", 3))):
            graph, ov = self.fresh()
            w = Walker(graph, ov, "KEGG:tst00001", params_for("pathway"))
            seen = []
            real = Walker._invented

            def spy(walker, *a, **k):
                seen.append(walker.guard_values)
                return real(walker, *a, **k)
            with mock.patch.object(Walker, "_invented", spy):
                policy(w, *args)
            self.assertTrue(seen and not any(seen), policy.__name__)      # off during the walk
            self.assertTrue(w.guard_values, policy.__name__)                # and back after it
            graph, ov = self.fresh()
            w = Walker(graph, ov, "KEGG:tst00001", params_for("pathway"))
            w.guard_values = False                                          # an owner's own setting stays
            policy(w, *args)
            self.assertFalse(w.guard_values, policy.__name__)

    def test_the_name_pattern_cache_is_bounded(self):
        self.assertEqual(verify._name_pattern.cache_info().maxsize, 8192)

    def test_a_name_is_compiled_once_and_only_when_the_text_holds_it(self):
        verify._name_pattern.cache_clear()
        catalog = [("g:1", "Qzxa1"), ("g:2", "Qzxb2"), ("g:3", "Qzxc3"), ("g:3", "QZXC3-AS")]
        text = "Qzxa1 rises while qzxb2 falls; Qzxa1 again."
        first = verify._mentions(text, catalog)
        self.assertEqual([(m[2], text[m[0]:m[1]]) for m in first],
                         [("g:1", "Qzxa1"), ("g:2", "qzxb2"), ("g:1", "Qzxa1")])
        self.assertEqual(verify._name_pattern.cache_info().misses, 2)        # Qzxc3 and QZXC3-AS: absent
        for _ in range(5):
            self.assertEqual(verify._mentions(text, catalog), first)
        self.assertEqual(verify._name_pattern.cache_info().misses, 2)        # never compiled twice
        self.assertEqual(verify._mentions("nothing named here", catalog), [])
        self.assertEqual(verify._name_pattern.cache_info().misses, 2)
        self.assertEqual([m[2] for m in verify._mentions("mmu-Qzxc3 and Qzxc3x", catalog)], ["g:3"])


class LayerCapTest(unittest.TestCase):
    """A node's layer text costs the model at most MEMBERS_SHOWN members of
    one omic. On y712svrXTf (2026-10-29) one gene carried 241 "miRNA unmapped"
    layers, 28,473 characters, and the walk overflowed the model's window."""
    MIRNA = "miRNA unmapped"
    HIDDEN = "−7.77"           # the value of member 0, which is not relevant

    @classmethod
    def setUpClass(cls):
        cls.data_dir = fx.make_data_dir()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.data_dir, ignore_errors=True)

    @classmethod
    def member(cls, i):
        """Member i: relevant every sixth (40 of 241), value (i + 1) / 10."""
        values = [-7.77] if i == 0 else [(i + 1) / 10.0]
        return {"omic": cls.MIRNA, "member": "mmu-miR-%d" % i, "relevant": i % 6 == 1, "values": values,
                "text": ov_mod.values_text(values, None), "significance": [], "signed": None}

    def fresh(self):
        graph = net_mod.build_network("tst", self.data_dir)
        ov = ov_mod.overlay_job(graph, fx.make_job())
        ov.layers["g:1"].extend(self.member(i) for i in range(241))
        return graph, ov

    def mirna_lines(self, text):
        return [line for line in text.splitlines() if line.startswith(self.MIRNA)]

    def test_241_members_of_one_omic_render_in_a_few_lines_relevant_first(self):
        _graph, ov = self.fresh()
        text = ov.layer_text("g:1")
        lines = self.mirna_lines(text)
        self.assertEqual(len(text.splitlines()), 1 + ov_mod.MEMBERS_SHOWN + 1, text)
        shown, more = lines[:-1], lines[-1]
        self.assertEqual({line.split()[3] for line in shown}, {"relevant"}, shown)   # never "not"
        # the largest relevant values first: members 235, 229, ...
        self.assertEqual([line.split()[2] for line in shown],
                         ["mmu-miR-%d" % i for i in range(235, 235 - 6 * ov_mod.MEMBERS_SHOWN, -6)])
        self.assertTrue(more.endswith("… and 233 more members (32 relevant)"), more)
        self.assertEqual(verify.quoted_values(more), [], "the summary line must quote no value")
        self.assertIn("0h +0.10 · 2h +1.50 · 6h +2.20", text, "the other omic is untouched")
        self.assertLess(len(text), 2000)
        self.assertEqual(len(ov.layer_text("g:1", limit=None).splitlines()), 242)

    def test_a_node_with_few_layers_renders_unchanged(self):
        graph = net_mod.build_network("tst", self.data_dir)
        ov = ov_mod.overlay_job(graph, fx.make_job())
        for node_id in ov.layers:
            self.assertEqual(ov.layer_text(node_id), ov.layer_text(node_id, limit=None), node_id)
        self.assertEqual(ov.layer_text("g:1").splitlines()[0].split()[:3], ["Gene", "expression", "Aaa"])

    def test_a_p_value_column_does_not_decide_the_largest_member(self):
        _graph, ov = self.fresh()
        rows = [[0.01, 0.99]] + [[0.1 * k, 0.001] for k in range(1, 9)]
        ov.layers["g:2"] = [{"omic": "Limma", "member": "m%d" % k, "relevant": False, "values": values,
                             "text": ov_mod.values_text(values, ["logFC", "P.Value"]), "significance": [1],
                             "signed": [0]} for k, values in enumerate(rows)]
        text = ov.layer_text("g:2")
        self.assertNotIn(" m0 ", text, "a p-value of 0.99 ranked a logFC of 0.01 as the largest")
        self.assertTrue(text.endswith("… and 1 more member (0 relevant)"), text)

    def test_a_kept_layer_is_shown_whatever_the_cap(self):
        _graph, ov = self.fresh()
        hidden = next(layer for layer in ov.layers["g:1"] if layer.get("member") == "mmu-miR-0")
        self.assertNotIn(self.HIDDEN, ov.layer_text("g:1"))
        text = ov.layer_text("g:1", keep=[hidden])
        self.assertIn(self.HIDDEN, text)
        self.assertEqual(len(self.mirna_lines(text)), ov_mod.MEMBERS_SHOWN + 1)

    def test_the_walkers_answer_carries_the_capped_text(self):
        graph, ov = self.fresh()
        opening = Walker(graph, ov, "network", params_for("network")).start_at("g:1", 4, "test")
        self.assertLessEqual(opening.count("mmu-miR-"), ov_mod.MEMBERS_SHOWN)
        self.assertIn("… and 233 more members", opening)

    def test_verify_reads_a_member_the_text_no_longer_shows(self):
        graph, ov = self.fresh()
        walker = policies.greedy_from(Walker(graph, ov, "network", params_for("network")), "g:1", 2)
        self.assertIn("g:1", verify.chain_nodes(walker.record()["chain"]))
        self.assertNotIn(self.HIDDEN, ov.layer_text("g:1"))
        numbers = verify._record_numbers(walker)
        self.assertIn(verify._norm(self.HIDDEN), numbers)
        self.assertEqual(verify.unrecorded_values("miR-0 read %s on Aaa." % self.HIDDEN, numbers), [])
        self.assertEqual(verify.unrecorded_values("miR-0 read −7.78 on Aaa.", numbers), ["−7.78"])

    def test_the_chat_tools_cap_a_genes_layers_too(self):
        from src.classes.AIInterpret import tools
        gene = fx.FakeFeature("1", [fx.FakeOmicValue(self.MIRNA, "mmu-miR-%d" % i, i % 6 == 1, [(i + 1) / 10.0])
                                    for i in range(241)], name="Aaa")
        lines = tools._format_gene_omics(gene, {}).splitlines()
        self.assertEqual(len(lines), ov_mod.MEMBERS_SHOWN + 1)
        self.assertTrue(lines[-1].endswith("… and 233 more members (32 relevant)"), lines[-1])


class HeatIsNotAValueTest(unittest.TestCase):
    """The walker printed a neighbour as "rrm1 r=0 2.43", showed an r=0
    neighbour's layers nowhere, and a reading stepping onto it wrote "log2FC
    +2.43 (relevant)": the heat, quoted as the user's value (74Qe0uN7n6,
    2026-10-31). Here Ccc plays rrm1: r=0, heat 2.43, values +0.05 +0.02 −0.10."""

    @classmethod
    def setUpClass(cls):
        cls.data_dir = fx.make_data_dir()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.data_dir, ignore_errors=True)

    def walker(self, heats=None):
        graph = net_mod.build_network("tst", self.data_dir).filter_pathway("KEGG:tst00001")
        ov = ov_mod.overlay_job(graph, fx.make_job())
        for node_id, heat in dict({"g:2": 1.11, "g:3": 2.43}, **(heats or {})).items():
            ov.heat[node_id] = dict(ov.heat[node_id], heat=heat)
        w = Walker(graph, ov, "KEGG:tst00001", params_for("pathway"))
        opening = w.start_at("g:2", 6, "test")                     # standing on Bbb; Ccc is a neighbour
        return w, opening

    def test_a_neighbours_heat_is_labelled_heat(self):
        w, opening = self.walker()
        self.assertIn("Ccc r=0 heat 2.43 [", opening)
        self.assertIsNone(re.search(r"r=[\d—] \d", opening), opening)
        w.ranked = None
        scan = w.scan("graph")
        if "not candidates, hottest:" in scan:
            self.assertIsNone(re.search(r"r=\d \d", scan), scan)
            self.assertIn(" heat ", scan.split("not candidates, hottest:")[1])

    def test_a_reading_quoting_the_heat_as_a_value_is_refused_with_the_layers(self):
        w, _opening = self.walker()
        for reading in ("Gene expression on Ccc shows log2FC +2.43 (relevant), a strong induction",
                        "Ccc Gene expression rises to 2.43"):
            answer = w.step("Ccc", reading, "the hottest neighbour")
            self.assertTrue(answer.startswith("REFUSED"), answer)
            self.assertIn("2.43 is the heat of Ccc, not a measured value", answer)
            self.assertIn("Ccc's layers:", answer)
            self.assertIn(w.overlay.layer_text("g:3").splitlines()[0].split()[-1], answer)   # its real value
            self.assertTrue(answer.endswith("Nothing spent."), answer)
        answer = w.step("Ccc", "Ccc Gene expression stays flat", "Bbb's neighbour at +3.10")
        self.assertTrue(answer.startswith("REFUSED"), answer)        # the reason is read too
        self.assertIn("The reason quotes +3.10", answer)
        self.assertEqual((w.chain, w.budget["steps"], w.refusals), ([], 6, 3))

    def test_a_reading_quoting_a_layers_value_or_the_heat_as_heat_is_accepted(self):
        for reading in ("Ccc Gene expression 0h +0.05 · 6h −0.10, not relevant",          # the target's
                        "Ccc Gene expression is flat while Bbb sits at −1.20 at 2h",         # where it stands
                        "Ccc Gene expression is not relevant; heat 2.43 comes from its neighbours",
                        "Ccc Gene expression is not relevant, with a heat of 2.43"):
            w, _opening = self.walker()
            answer = w.step("Ccc", reading, "the hottest neighbour (heat 2.43)")
            self.assertTrue(answer.startswith("e1"), (reading, answer))
        w.step("Eee", "Eee Proteomics 2h +2.10 · 6h +2.50", "on")
        answer = w.step("Ddd", "Ddd Gene expression 0h -2.00, as Bbb fell to -1.20", "a chain node's value")
        self.assertTrue(answer.startswith("e3"), answer)
        self.assertEqual(w.refusals, 0)

    def test_a_heat_given_its_count_or_called_hottest_is_not_refused(self):
        """55 of 1846 legs in the final3 records (2026-10-31) wrote a heat this
        way, without the word "heat"; each refusal would have cost a turn."""
        for reason in ("Ccc is the hottest 1-step node from Bbb (2.43, 2 of 19 relevant)",
                       "Ccc sits on the hottest branch (Bbb at 1.11, Ccc at 2.43)"):
            w, _opening = self.walker()
            answer = w.step("Ccc", "Ccc Gene expression 6h −0.10, not relevant", reason)
            self.assertTrue(answer.startswith("e1"), (reason, answer))
        for reason in ("Ccc (+2.43, 2 of 19)", "the hottest neighbour; Ccc shows 2.43",
                       "Ccc, the hottest node, rises 2.43-fold"):
            w, _opening = self.walker()
            answer = w.step("Ccc", "Ccc Gene expression 6h −0.10, not relevant", reason)
            self.assertTrue(answer.startswith("REFUSED"), (reason, answer))

    def test_layers_shown_moves_ago_may_still_be_quoted(self):
        """Aaa's layers were printed at Bbb as a relevant neighbour's; two
        moves on, Aaa is neither adjacent nor on the chain."""
        w, opening = self.walker()
        self.assertIn("Aaa (r=1", opening)
        w.step("Ccc", "Ccc Gene expression 6h −0.10, not relevant", "read it")
        answer = w.step("Eee", "Eee Proteomics 2h +2.10, as Aaa reached +2.20 at 6h", "on")
        self.assertTrue(answer.startswith("e2"), answer)
        self.assertNotIn("g:1", w.network.neighbours("g:3"))              # not adjacent to Ccc
        self.assertNotIn("g:1", {n for leg in w.chain for n in (leg.src, leg.dst)})   # nor on the chain
        self.assertIn("g:1", w.layers_shown)

    def test_a_detail_blocks_values_stand_two_steps_on_in_a_note_and_the_stop(self):
        """74Qe0uN7n6, round heat1 (2026-10-31): pkmb's "relevant neighbours'
        layers" showed gapdhs +0.92, eno1a +0.79, ldha +0.84; five steps on, a
        note and the stop quoting those true values were refused."""
        w, opening = self.walker()
        self.assertIn("relevant neighbours' layers:", opening)
        self.assertIn("6h +2.20", opening.split("relevant neighbours' layers:")[1])   # Aaa's, in the block
        w.step("Ccc", "Ccc Gene expression 6h −0.10, not relevant", "read it")
        w.step("Eee", "Eee Proteomics 2h +2.10", "on")
        self.assertNotIn("g:1", w.network.neighbours(w.current))
        self.assertTrue(w.note("Aaa +2.20 (relevant) and Eee +2.50 rise together").startswith("noted"))
        self.assertTrue(w.note("Nodes hot without their own change: Ccc heat 2.43, Bbb 1.11").startswith("noted"))
        self.assertTrue(w.stop("Aaa 2h +1.50 · 6h +2.20 (relevant) leads; Eee 6h +2.50", "done").startswith("done ·"))
        self.assertEqual(w.refusals, 0)

    def test_a_heat_a_scan_printed_is_held_to_the_heat_check(self):
        w, _opening = self.walker()
        w.overlay.heat["g:5"] = dict(w.overlay.heat["g:5"], heat=3.15)   # Eee: two steps from Bbb
        reason = "Eee rises 3.15 two steps out"
        self.assertNotIn("g:5", w._readable("g:3"))
        self.assertIn("Eee", w.scan("here", 2))
        self.assertIn("g:5", w.heats_shown)
        answer = w.step("Ccc", "Ccc Gene expression 6h −0.10, not relevant", reason)
        self.assertTrue(answer.startswith("REFUSED"), answer)
        self.assertIn("3.15 is the heat of Eee", answer)
        self.assertIn("Eee's layers:", answer)
        self.assertIn("g:5", w._readable("g:3"))       # its layers, printed by the refusal: read now (R1)

    def test_a_heat_given_to_its_node_is_refused_though_another_node_holds_it(self):
        """Bgm0v4EU01, round heat2 (2026-10-31): "Pkm ... shows Control +0.52,
        up like Ranbp9 (+0.52)"; Pkm reads +0.04, heat 0.52, and Ranbp9's
        +0.52 put the value in the pool. Here Ccc is Pkm (heat 1.50) and Aaa
        Ranbp9 (2h +1.50)."""
        w, _opening = self.walker({"g:3": 1.50, "g:1": 0.77})
        answer = w.step("Ccc", "Ccc Gene expression is not relevant and shows 2h +1.50, up like Aaa (+1.50)", "on")
        self.assertTrue(answer.startswith("REFUSED"), answer)
        self.assertIn('The reading gives Ccc +1.50 ("', answer)
        self.assertIn("shows 2h +1.50, up like", answer)                       # the words around it
        self.assertIn('"), which its layers do not hold: 1.50 is Ccc\'s heat, not a measured value.', answer)
        self.assertIn("Ccc's layers:", answer)
        self.assertNotIn("which no layer you can read holds", answer)
        self.assertEqual(w.chain, [])

    def test_a_heat_attribution_needs_the_value_given_to_that_node(self):
        cases = (
            # +1.50 sits after Aaa, not Ccc (Gli1 (+1.77) ... Gli2 (+1.75), Gli2's heat 1.77)
            ({"g:3": 1.50, "g:1": 0.77}, "Ccc Gene expression 6h −0.10, while Aaa (+1.50) rises"),
            # Ccc's own layers hold a value equal to its heat
            ({"g:3": 0.05}, "Ccc Gene expression 0h +0.05, not relevant"),
            # written as heats
            ({"g:3": 0.35}, "Ccc Gene expression is flat, its neighbours' heat 0.42–0.35"),
            ({"g:3": 3.54}, "Ccc Gene expression is flat; Ccc, the hottest (3.54), is not relevant"),
        )
        for heats, reading in cases:
            w, _opening = self.walker(heats)
            answer = w.step("Ccc", reading, "on")
            self.assertTrue(answer.startswith("e1"), (reading, answer))

    def test_a_value_after_a_group_of_names_is_not_given_to_the_nearest(self):
        """"Ranbp9 and Pkm both rise (+0.52, +0.04)" is a true reading: the
        values go to the names in order. Ccc is Pkm (heat 1.50), Aaa Ranbp9."""
        for reading in ("Aaa and Ccc both move in Gene expression (+1.50, −0.10)",
                        "Gene expression of Aaa and Ccc (+1.50)"):
            w, _opening = self.walker({"g:3": 1.50, "g:1": 0.77})
            answer = w.step("Ccc", reading, "on")
            self.assertTrue(answer.startswith("e1"), (reading, answer))

    def test_a_heat_hyphened_to_its_word_passes_the_guard(self):
        """"M1CVD2, the remaining heat-1.32 sibling, is two steps away" was
        refused in round heat5 (2026-10-31): the heat, read as a value."""
        w, _opening = self.walker()
        answer = w.step("Ccc", "Ccc Gene expression 6h −0.10, not relevant",
                        "Ccc, the remaining heat-2.43 sibling, is next")
        self.assertTrue(answer.startswith("e1"), answer)

    def test_a_heat_referred_to_by_its_size_alone_passes(self):
        """The reason 1WytoKdgT4's walker re-sent 23 times (round heat6):
        "...; M1D1P2 is the other 0.96 neighbour", M1D1P2's heat 0.96. Aaa is
        M1D1P2 here (heat 2.43, as Ccc's)."""
        w, _opening = self.walker({"g:1": 2.43})
        reason = ("Ccc is a direct neighbour of Bbb (heat 1.11, 2 of 11 relevant) and its value matches the "
                  "chain; Aaa is the other 2.43 neighbour, but its layers are flat")
        answer = w.step("Ccc", "Ccc Gene expression 6h −0.10, not relevant", reason)
        self.assertTrue(answer.startswith("e1"), answer)
        w, _opening = self.walker({"g:1": 2.43})
        answer = w.step("Ccc", "Ccc Gene expression 6h −0.10, not relevant", "Aaa shows Log2FC of 2.43 here")
        self.assertTrue(answer.startswith("REFUSED"), answer)
        self.assertIn('The reason quotes 2.43 ("…shows Log2FC of 2.43 here")', answer)   # the words, quoted

    def test_a_value_is_reported_once_whichever_text_quotes_it(self):
        w, _opening = self.walker()
        answer = w.step("Ccc", "Ccc Gene expression shows +2.43", "Ccc at +2.43 leads")
        self.assertTrue(answer.startswith("REFUSED"), answer)
        self.assertIn('The reading and the reason quote +2.43 ("…expression shows +2.43"), which no layer '
                      'you can read holds.', answer)                         # the first text's words
        self.assertNotIn("gives Ccc", answer)
        self.assertEqual(answer.count("2.43 is the heat of"), 1, answer)

    def test_a_heat_quoted_in_scientific_form_is_named_as_printed(self):
        w, _opening = self.walker({"g:3": 0.52})
        answer = w.step("Ccc", "Ccc Gene expression shows +5.2e-1", "on")
        self.assertTrue(answer.startswith("REFUSED"), answer)
        self.assertIn("0.52 is the heat of Ccc", answer)
        self.assertNotIn("5.2e-1 is the heat", answer)

    def test_a_name_standing_alone_after_another_still_owns_its_heat(self):
        """F1 (round heat7 review): any earlier name counted as a group, so
        the Pkm misread passed again after "From Bbb," or "Like Aaa,". Ccc is
        Pkm (heat 1.50), Aaa Ranbp9 (2h +1.50)."""
        for reading in ("From Bbb, Ccc Gene expression shows +1.50",
                        "Like Aaa, Ccc Gene expression shows +1.50"):
            w, _opening = self.walker({"g:3": 1.50, "g:1": 0.77})
            answer = w.step("Ccc", reading, "on")
            self.assertTrue(answer.startswith("REFUSED"), (reading, answer))
            self.assertIn("gives Ccc +1.50", answer)
        for reading in ("Aaa/Ccc in Gene expression at +1.50", "Aaa & Ccc Gene expression (+1.50)"):
            w, _opening = self.walker({"g:3": 1.50, "g:1": 0.77})
            self.assertTrue(w.step("Ccc", reading, "on").startswith("e1"), reading)   # a list: no owner

    def test_a_heat_copied_bare_beside_a_layer_word_is_refused(self):
        """F2: "Ccc (2.43, relevant)" and "Ccc Gene expression 2.43" (Ccc's
        heat, no layer holds 2.43) passed as heat references."""
        for reading, reason in (("Ccc Gene expression 2.43", "on"),
                                ("Ccc Gene expression is next", "Ccc (2.43, relevant) next")):
            w, _opening = self.walker()
            answer = w.step("Ccc", reading, reason)
            self.assertTrue(answer.startswith("REFUSED"), (reading, reason, answer))
            self.assertIn("2.43 is the heat of Ccc", answer)
        w, _opening = self.walker()
        self.assertTrue(w.step("Ccc", "Ccc Gene expression 6h −0.10, not relevant",
                               "the other 2.43 neighbour is Ccc").startswith("e1"))

    def test_a_heat_continuing_a_measured_list_is_refused(self):
        """F3 (round heat7 review): only a list's first value was read as
        measured, so in "Log2FC of 0.10 and 2.43" Ccc's heat 2.43 passed. A
        heat word or "hottest" between the two ends the list."""
        for reading in ("Ccc Gene expression has Log2FC of 0.10 and 2.43",
                        "Ccc Gene expression rises (+0.05, then 2.43)"):
            w, _opening = self.walker()
            answer = w.step("Ccc", reading, "on")
            self.assertTrue(answer.startswith("REFUSED"), (reading, answer))
            self.assertIn("2.43 is the heat of Ccc", answer)
        for reason in ("Bbb falls to −1.20, and Ccc is the hottest neighbour at 2.43",
                       "Ccc sits on the hottest branch (Bbb at 1.11, Ccc at 2.43)"):
            w, _opening = self.walker()
            answer = w.step("Ccc", "Ccc Gene expression 6h −0.10, not relevant", reason)
            self.assertTrue(answer.startswith("e1"), (reason, answer))

    def test_a_heat_after_other_nodes_names_ends_the_list(self):
        """Round heat8 (1WytoKdgT4, sot00630, t23): the stop's reason "...hub
        around M1A0B7 (relevant, −0.90) with its r=0 companions
        M0ZSL5/M1AP15/M1CL70/M1CL86/gdcsP (0.41) and GCVT/LPD2/SHMT" was
        refused, 0.41 read as continuing M1A0B7's −0.90; it is the companions'
        heat. Here Bbb is M1A0B7 and Ccc/Ddd the companions (heat 2.43)."""
        w, _opening = self.walker({"g:4": 2.43})
        self.assertTrue(w.step("Ccc", "Ccc Gene expression 6h −0.10, not relevant", "read it").startswith("e1"))
        reason = ("The walk read the neighbourhood: the seed Aaa is read; the hot signal is the "
                  "glycine-cleavage/serine-hydroxymethyl hub around Bbb (relevant, −1.20) with its r=0 "
                  "companions Ccc/Ddd (2.43) and Eee. Budget is spent.")
        answer = w.stop("Bbb Gene expression 2h −1.20, relevant", reason)
        self.assertTrue(answer.startswith("done ·"), answer)

    def test_heat_as_biology_is_not_the_score(self):
        """F4: "under heat (+9.99)" hid an invented signed value, and "Log2FC
        of 2.43 heat-shock induction" read 2.43 as a heat."""
        for reading in ("Ccc Gene expression rises under heat (+9.99)",
                        "Ccc Gene expression Log2FC of 2.43 heat-shock induction",
                        "Ccc Gene expression shows Log2FC 2.43 heat stress response"):
            w, _opening = self.walker()
            answer = w.step("Ccc", reading, "on")
            self.assertTrue(answer.startswith("REFUSED"), (reading, answer))
        for reason in ("Ccc, the remaining heat-2.43 sibling, is next",
                       "Ccc is a neighbour of Bbb (heat -0.00, r=0): its own heat is printed"):
            w, _opening = self.walker()
            answer = w.step("Ccc", "Ccc Gene expression 6h −0.10, not relevant", reason)
            self.assertTrue(answer.startswith("e1"), (reason, answer))

    def test_the_guard_reads_each_texts_values_and_names_once(self):
        """F9: _invented ran data_values and _mentions again inside
        heats_given_as_values for every text."""
        w, _opening = self.walker({"g:3": 1.50, "g:1": 0.77})
        with mock.patch.object(verify, "_mentions", wraps=verify._mentions) as mentions, \
                mock.patch.object(verify, "data_values", wraps=verify.data_values) as values, \
                mock.patch.object(verify, "heats_given_as_values", wraps=verify.heats_given_as_values) as given:
            w.step("Ccc", "Ccc Gene expression shows 2h +1.50", "like Aaa (+1.50)")
        self.assertEqual(values.call_count, 2)                    # reading and reason, once each
        self.assertEqual(mentions.call_count, 2)
        for call in given.call_args_list:
            self.assertIsNotNone(call.kwargs.get("values"))
            self.assertIsNotNone(call.kwargs.get("mentions"))

    def test_layers_a_refusal_prints_may_be_quoted_on_the_retry(self):
        """R1 (review of c8214f62): a refusal printed the layers of the node
        whose heat was quoted and said "Quote those values", but the node
        never entered layers_shown, so the retry quoting them was refused
        again, the loop 1WytoKdgT4's walker ran 23 times (round heat6). Eee's
        heat (3.15) was printed by a scan only."""
        w, _opening = self.walker()
        w.overlay.heat["g:5"] = dict(w.overlay.heat["g:5"], heat=3.15)
        w.scan("here", 2)
        answer = w.step("Ccc", "Ccc Gene expression 6h −0.10, not relevant", "Eee rises 3.15 two steps out")
        self.assertTrue(answer.startswith("REFUSED"), answer)
        self.assertIn("Eee's layers:", answer)
        answer = w.step("Ccc", "Ccc Gene expression 6h −0.10, not relevant",
                        "Eee's Proteomics reaches +2.50 at 6h two steps out")
        self.assertTrue(answer.startswith("e1"), answer)

    def test_a_neighbour_never_shown_is_no_value_source(self):
        """R3: the guard read every neighbour of the current node as a value
        source, its layers printed or not; the Verifier reads the chain and
        the nodes an answer printed the layers of (read_nodes), so a value
        the guard took could be dropped from a statement. Ccc is Bbb's r=0
        neighbour, its layers never printed."""
        w, _opening = self.walker()
        self.assertNotIn("g:3", w.layers_shown)
        answer = w.note("Ccc sits at +0.05 at 0h, flat")
        self.assertTrue(answer.startswith("REFUSED"), answer)
        w.step("Ccc", "Ccc Gene expression 6h −0.10, not relevant", "read it")
        chain = [n for leg in w.chain for n in (leg.src, leg.dst)]
        self.assertEqual(set(w._readable()), set(verify.read_nodes(w, chain)))

    def test_a_heat_named_with_a_comma_a_value_or_about_passes(self):
        """R5: "heat, 2.43", "heat value of 2.43" and "heat of about 2.43"
        name the heat, and were refused as a measured value."""
        for reason in ("Ccc shows the highest heat, 2.43", "Ccc has a heat value of 2.43",
                       "Ccc shows a heat of about 2.43"):
            w, _opening = self.walker()
            answer = w.step("Ccc", "Ccc Gene expression 6h −0.10, not relevant", reason)
            self.assertTrue(answer.startswith("e1"), (reason, answer))

    def test_a_dose_or_a_time_point_is_never_a_reading(self):
        """R6: a design's dose or time point the size of a printed heat, "0.25
        mM", was refused as that node's misread heat."""
        for reason in ("Ccc is next after the 0.25 mM treatment", "Ccc rises by 0.25 h after the treatment"):
            w, _opening = self.walker({"g:3": 0.25})
            answer = w.step("Ccc", "Ccc Gene expression 6h −0.10, not relevant", reason)
            self.assertTrue(answer.startswith("e1"), (reason, answer))
        w, _opening = self.walker({"g:3": 0.25})
        self.assertTrue(w.step("Ccc", "Ccc Gene expression 6h −0.10, not relevant",
                               "Ccc shows Log2FC of 0.25").startswith("REFUSED"))

    def test_a_value_given_twice_names_its_text_once(self):
        """R7: "The reading and the reading give Ccc +1.50"."""
        w, _opening = self.walker({"g:3": 1.50, "g:1": 0.77})
        answer = w.step("Ccc", "Ccc Gene expression shows +1.50; later Ccc reads +1.50 again", "on")
        self.assertTrue(answer.startswith("REFUSED"), answer)
        self.assertIn("The reading gives Ccc +1.50", answer)
        self.assertNotIn("reading and the reading", answer)

    def test_a_name_whose_own_value_follows_takes_no_later_value(self):
        """Round heat10, vRmKBo4E60 t107: "Ctss +1.19, the H2 MHC-II genes
        +0.78" refused as giving Ctss its heat. Ccc plays Ctss (heat 1.50),
        Aaa holds +1.50."""
        reason = "the other relevant neighbours (Bbb −1.20, Ccc +0.05, the H2 MHC-II genes +1.50 to +2.20, Aaa +0.10)"
        w, _opening = self.walker({"g:3": 1.50, "g:1": 0.77})
        answer = w.step("Ccc", "Ccc Gene expression 6h −0.10, not relevant", reason)
        self.assertTrue(answer.startswith("e1"), answer)
        w, _opening = self.walker({"g:3": 1.50, "g:1": 0.77})
        answer = w.step("Ccc", "Ccc Gene expression shows 0h +0.05 and +1.50", "on")       # its own list
        self.assertTrue(answer.startswith("REFUSED"), answer)
        self.assertIn("gives Ccc +1.50", answer)

    def test_a_list_keyed_by_names_continues_the_measurement(self):
        """Round heat11 (vRmKBo4E60): "(Vegfc +1.94, Vegfd 1.93, ...)", heats
        quoted as values after each node's own name, passed the guard."""
        w, _opening = self.walker()
        answer = w.note("Bbb's neighbourhood (Bbb \u22121.20, Ccc 2.43, Aaa +2.20) moves together")
        self.assertTrue(answer.startswith("REFUSED"), answer)
        self.assertIn("2.43 is the heat of Ccc", answer)

    def test_a_heat_of_p_one_is_printed_unsigned(self):
        """A node whose neighbours hold no relevant one has p = 1, and
        -log10(1) is -0.0: printed "heat -0.00" 4,751 times in rounds heat6
        and heat7, and a walker copying it bare, "C00064 (\u22120.00)", was
        refused (round heat11, 1WytoKdgT4 sot00630 t75)."""
        class Line(object):
            nodes = {"a": {}, "b": {}, "c": {}}

            def neighbours(self, node_id):
                return {"a": ["b"], "b": ["a", "c"], "c": ["b"]}[node_id]
        heat = heat_mod.compute_heat(Line(), {"a", "b", "c"}, {"a": False, "b": False, "c": True})
        self.assertEqual(heat["c"]["n"], 1)
        self.assertEqual("%.2f" % heat["c"]["heat"], "0.00")
        self.assertEqual(math.copysign(1.0, heat["c"]["heat"]), 1.0)

    def test_note_stop_and_jump_are_held_to_the_layers_too(self):
        w, _opening = self.walker()
        answer = w.note("Ccc +2.43 (relevant) leads this neighbourhood")
        self.assertTrue(answer.startswith("REFUSED"), answer)
        self.assertIn("2.43 is the heat of Ccc", answer)
        self.assertIn("Ccc's layers:", answer)
        self.assertEqual((w.notes, w.budget["notes"]), ([], 3))
        self.assertTrue(w.note("Ccc has heat 2.43 but its own values are flat").startswith("noted"))
        w.step("Ccc", "Ccc Gene expression 6h −0.10, not relevant", "read it")
        answer = w.jump("Bbb", "Bbb Gene expression +2.43", "back")
        self.assertTrue(answer.startswith("REFUSED"), answer)
        self.assertIn("Bbb's layers:", answer)                    # the target's, to quote instead
        self.assertIn("−1.20", answer)
        self.assertTrue(w.jump("Bbb", "Bbb Gene expression 2h −1.20", "back").startswith("J2"))
        answer = w.stop("Ccc rises +2.43", "done")
        self.assertTrue(answer.startswith("REFUSED") and not w.done, answer)
        self.assertTrue(w.stop("Bbb 2h −1.20 and Ccc flat (heat 2.43)", "done").startswith("done ·"))
        self.assertEqual(w.refusals, 3)




class M1AccelerationAndWalkTagsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data_dir = fx.make_data_dir()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.data_dir, ignore_errors=True)

    def test_csr_cache_lifecycle_deduplicates_mutual_edges_and_handles_empty_graphs(self):
        # Empty graph and 0-edge graph
        empty = net_mod.Network("tst")
        self.assertIsNone(empty._csr_cache)
        self.assertEqual(heat_mod.compute_heat(empty, set(), {}), {})
        self.assertIsNotNone(empty._csr_cache)

        empty.add_node("g:1", "A", "gene")
        self.assertIsNone(empty._csr_cache)
        h0 = heat_mod.compute_heat(empty, {"g:1"}, {"g:1": True})
        self.assertEqual(h0["g:1"]["degree"], 0)
        self.assertEqual(h0["g:1"]["n"], 0)

        # Mutual directed edges (g:1 -> g:2 and g:2 -> g:1) must count once, not twice
        net = net_mod.Network("tst")
        for i in range(1, 5):
            net.add_node("g:%d" % i, "G%d" % i, "gene")
        net.add_edge("g:1", "g:2", 1, "KEGG:tst", "activation")
        net.add_edge("g:2", "g:1", 1, "KEGG:tst", "activation")
        net.add_edge("g:2", "g:3", -1, "KEGG:tst", "inhibition")
        net.add_edge("g:3", "g:4", 1, "KEGG:tst", "activation")
        measured = {"g:1", "g:2", "g:3", "g:4"}
        relevant = {"g:1": True, "g:2": True, "g:3": False, "g:4": True}
        csr_heat = heat_mod.compute_heat(net, measured, relevant)
        self.assertEqual(csr_heat["g:1"]["degree"], 1)
        self.assertEqual(csr_heat["g:2"]["degree"], 2)
        self.assertEqual(csr_heat["g:2"]["n"], 2)
        self.assertEqual(csr_heat["g:2"]["x"], 1)

        # Compare bit-for-bit against non-CSR fallback and verify from_dict/add_edge reset
        class _FallbackNet(object):
            def __init__(self, inner):
                self.nodes = inner.nodes

            def neighbours(self, v):
                return inner_net.neighbours(v)

        inner_net = net
        fallback_heat = heat_mod.compute_heat(_FallbackNet(net), measured, relevant)
        self.assertEqual(csr_heat, fallback_heat)

        reloaded = net_mod.Network.from_dict(net.to_dict())
        self.assertIsNone(reloaded._csr_cache)
        self.assertEqual(heat_mod.compute_heat(reloaded, measured, relevant), csr_heat)
        reloaded.add_edge("g:1", "g:4", 1, "KEGG:tst", "activation")
        self.assertIsNone(reloaded._csr_cache)

    def test_show_node_tags_tier_concordance_omics_radius_and_caps_detail_at_12(self):
        from src.classes.AIInterpret.walker import anchor as anchor_mod
        net = net_mod.Network("tst")
        net.add_node("g:0", "Anchor", "gene")
        net.add_node("g:1", "Seed", "gene")
        net.add_edge("g:0", "g:1", 1, "KEGG:tst1", "activation")
        # Add 15 relevant open neighbours on g:1, plus discordant/assoc/out-of-radius cases
        ov = ov_mod.Overlay()
        ov.measured.update({"g:0", "g:1"})
        ov.r["g:0"] = True
        ov.r["g:1"] = True
        ov.layers["g:0"] = [{"omic": "Gene expression", "member": "Anchor", "relevant": True,
                             "values": [2.0], "text": "0h +2.00"}]
        ov.layers["g:1"] = [{"omic": "Gene expression", "member": "Seed", "relevant": True,
                             "values": [2.0], "text": "0h +2.00"}]
        for i in range(2, 17):
            nid = "g:%d" % i
            net.add_node(nid, "N%02d" % i, "gene")
            if i == 2:
                # 2 relevant omics, concordant mech (+1, both up)
                net.add_edge("g:1", nid, 1, "KEGG:tst1", "activation")
                ov.layers[nid] = [
                    {"omic": "Gene expression", "member": "N02", "relevant": True,
                     "values": [1.8], "text": "0h +1.80"},
                    {"omic": "Proteomics", "member": "N02", "relevant": True,
                     "values": [1.5], "text": "0h +1.50"},
                ]
            elif i == 3:
                # assoc discordant (+1 edge, Seed up, N03 down)
                net.add_edge("g:1", nid, 1, "KEGG:tst1", "binding/association")
                ov.layers[nid] = [{"omic": "Gene expression", "member": "N03", "relevant": True,
                                   "values": [-1.9], "text": "0h −1.90"}]
            else:
                net.add_edge("g:1", nid, 1, "KEGG:tst1", "activation")
                ov.layers[nid] = [{"omic": "Gene expression", "member": "N%02d" % i, "relevant": True,
                                   "values": [1.2], "text": "0h +1.20"}]
            ov.measured.add(nid)
            ov.r[nid] = True
        # Out-of-radius neighbour of g:2 (dist=3 from anchor g:0)
        net.add_node("g:99", "FarNode", "gene")
        net.add_edge("g:2", "g:99", 1, "KEGG:tst1", "activation")
        ov.measured.add("g:99")
        ov.r["g:99"] = True
        ov.layers["g:99"] = [{"omic": "Gene expression", "member": "FarNode", "relevant": True,
                              "values": [1.1], "text": "0h +1.10"}]
        ov.heat = heat_mod.compute_heat(net, ov.measured, ov.r)
        w = Walker(net, ov, "network", params_for("network"))
        w.dist = anchor_mod.distances(net, "g:0")
        w.anchor = {"gene": "Anchor", "node": "g:0", "direction": "up", "in_graph": True}
        opening = w.start_at("g:1", 6, "test")
        self.assertIn("N02 r=1 heat", opening)
        self.assertIn("[+ mech, concordant, 2 omics", opening)
        self.assertIn("[+ assoc, discordant, 1 omic", opening)
        # Anchor g:0 is at dist 0, N02..N16 are at dist 2 (within ANCHOR_RADIUS=2)
        self.assertNotIn("out of anchor radius", opening)
        # Detailed blocks capped at min(12, candidates=40) == 12
        detail_part = opening.split("relevant neighbours' layers:")[1]
        self.assertEqual(detail_part.count("(r=1, heat "), 12)
        # Stepping onto g:2 (which has a dist=1/2 unread neighbour g:1? g:1 is visited,
        # so attach an unread near neighbour to g:2 to verify out of anchor radius tag)
        net.add_node("g:98", "NearUnread", "gene")
        net.add_edge("g:0", "g:98", 1, "KEGG:tst1", "activation")
        net.add_edge("g:2", "g:98", 1, "KEGG:tst1", "activation")
        ov.measured.add("g:98")
        ov.r["g:98"] = True
        ov.layers["g:98"] = [{"omic": "Gene expression", "member": "NearUnread", "relevant": True,
                              "values": [1.3], "text": "0h +1.30"}]
        ov.heat = heat_mod.compute_heat(net, ov.measured, ov.r)
        w.dist = anchor_mod.distances(net, "g:0")
        step_out = w.step("N02", "N02 Gene expression +1.80", "follow concordant mech")
        self.assertIn("FarNode", step_out)
        self.assertIn("out of anchor radius", step_out)
        # No bare decimals in bracket tags -> verify.data_values finds only real values
        self.assertEqual(verify.data_values("[+ mech, concordant, 2 omics, out of anchor radius]"), [])

    def test_step_with_inline_note_validates_before_mutating_and_respects_budget(self):
        graph = net_mod.build_network("tst", self.data_dir).filter_pathway("KEGG:tst00001")
        ov = ov_mod.overlay_job(graph, fx.make_job())
        ov.heat["g:3"] = dict(ov.heat["g:3"], heat=2.43)
        w = Walker(graph, ov, "KEGG:tst00001", params_for("pathway"))
        w.start_at("g:2", 4, "test")

        # Note over char limit refuses BEFORE mutating steps/closed/chain
        bad_len = w.step("Ccc", "Ccc Gene expression 6h −0.10", "read", note="x" * 401)
        self.assertTrue(bad_len.startswith("REFUSED"), bad_len)
        self.assertEqual((len(w.chain), w.budget["steps"], len(w.closed), w.notes), (0, 4, 0, []))

        # Note quoting an invented value refuses BEFORE mutating steps/closed/chain
        bad_val = w.step("Ccc", "Ccc Gene expression 6h −0.10", "read", note="Ccc is +9.99 here")
        self.assertTrue(bad_val.startswith("REFUSED"), bad_val)
        self.assertEqual((len(w.chain), w.budget["steps"], len(w.closed), w.notes), (0, 4, 0, []))

        # Valid inline note records note and decrements note budget
        ok = w.step("Ccc", "Ccc Gene expression 6h −0.10", "read", note="Bbb −1.20 connects to Ccc −0.10")
        self.assertTrue(ok.startswith("e1"), ok)
        self.assertEqual(len(w.notes), 1)
        self.assertEqual(w.notes[0]["after_leg"], 1)
        self.assertEqual(w.notes[0]["node"], "g:3")
        self.assertEqual(w.budget, {"steps": 3, "jumps": 1, "notes": 1})

        # Exhaust notes budget, then step(..., note=...) must NOT refuse the step
        w.budget["notes"] = 0
        ok2 = w.step("Eee", "Eee Proteomics 2h +2.10", "next", note="Eee rises +2.10")
        self.assertTrue(ok2.startswith("e2"), ok2)
        self.assertEqual(len(w.notes), 1)
        self.assertEqual(w.budget["steps"], 2)

    def test_sdk_run_plan_async_prescans_graph_before_runner(self):
        import asyncio
        import types
        from src.classes.AIInterpret.walker import sdk

        graph = net_mod.build_network("tst", self.data_dir).filter_pathway("KEGG:tst00001")
        ov = ov_mod.overlay_job(graph, fx.make_job())
        planner = Walker(graph, ov, "KEGG:tst00001", params_for("pathway"))
        prompts = []

        async def _fake_run(agent, prompt, context=None, max_turns=None, run_config=None):
            prompts.append(prompt)
            return types.SimpleNamespace(final_output="", to_input_list=lambda: [])

        saved = sdk.Runner.run
        sdk.Runner.run = staticmethod(_fake_run)
        try:
            asyncio.run(sdk.run_plan_async(planner, "CARD", model="stub"))
        finally:
            sdk.Runner.run = saved
        self.assertIsNotNone(planner.ranked)
        self.assertEqual(planner.scans, 1)
        self.assertIn("GRAPH SCAN", prompts[0])
        self.assertIn("candidate 1", prompts[0])


if __name__ == "__main__":
    unittest.main()
