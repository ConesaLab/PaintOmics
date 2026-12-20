#!/usr/bin/env python3
"""Integrated black-box acceptance tests for the evolved M1+M2+M3 AIInterpret
agentic framework (offline, no real network, mocked LLM/PubMed/SDK Runner).

Covers:
  - CSR ``compute_heat`` + ``structure_null`` parity and speed on a
    multi-hundred-node graph with mutual directed edges;
  - ``service.run()`` end-to-end with ``policy="model"`` exercising:
      * ``anchor`` ``"unknown"`` inferred via ``infer_anchor_direction``;
      * ``sdk.run_plan_async()`` pre-scan populated before ``Runner.run``;
      * ``Walker.step(..., note=...)`` in-step observation recording;
      * ``preseed_references`` surfacing curated PMIDs in ``writer_prompt``;
      * jump-boundary ``writer_parts`` & gene-labeled ``others_for``;
      * ``research_turn_cap`` closing research cleanly before ``max_turns``;
      * ``beyond_passage`` quote feedback and clean reworded resubmission;
      * concurrent ``direction_check`` across multiple regulator hits;
      * ``_rewrite_and_recheck`` cache-miss re-verification with ``store.stopped`` set;
      * tier-aware ``narrate`` passing Five Checks gates (``checks["rendered"] is True``).

    cd PaintomicsServer && PYTHONPATH=../scripts/ci/no_network:. python -m src.tests.test_aiinterpret_evolved_integration
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from src.classes.AIInterpret import pubmed_client                         # noqa: E402
from src.classes.AIInterpret.walker import heat as heat_mod               # noqa: E402
from src.classes.AIInterpret.walker import network as net_mod             # noqa: E402
from src.classes.AIInterpret.walker import null as null_mod               # noqa: E402
from src.classes.AIInterpret.walker import overlay as ov_mod              # noqa: E402
from src.classes.AIInterpret.walker import parallel                       # noqa: E402
from src.classes.AIInterpret.walker import sdk                            # noqa: E402
from src.classes.AIInterpret.walker import service                        # noqa: E402
from src.classes.AIInterpret.walker import writer as writer_mod           # noqa: E402
from src.classes.AIInterpret.walker.walk import Walker, params_for        # noqa: E402
from src.tests import walker_fixture as fx                                # noqa: E402


def _build_evolved_data_dir():
    """Synthetic KEGG_DATA organism ``tst`` with two concordant regulatory
    modules (Ikzf1 -> Rag1 -| Pten -| Foxo1 -> Decoy09 and Cish |- Jak2 -| Stat5a -> Bcl2l1)
    plus 16 decoy measured nodes so structure_null, anchor_gate, direction_check,
    and preseed_references all exercise realistic paths offline."""
    root = tempfile.mkdtemp(prefix="aiinterpret_evolved_")
    org = os.path.join(root, "current", "tst")
    os.makedirs(os.path.join(org, "kgml"))
    os.makedirs(os.path.join(org, "mapping"))

    symbols = {
        "1": "Ikzf1", "2": "Rag1", "3": "Pten", "4": "Foxo1",
        "5": "Stat5a", "6": "Cish", "7": "Jak2", "8": "Bcl2l1",
    }
    for i in range(9, 27):
        symbols[str(i)] = "Decoy%02d" % i

    entries = []
    for kid, sym in symbols.items():
        entries.append(
            '  <entry id="%s" name="tst:%s" type="gene">'
            '<graphics name="%s" type="rectangle" x="100" y="100" width="46" height="17"/></entry>'
            % (kid, kid, sym)
        )
    rels = [
        ("1", "2", "GErel", "expression", "--&gt;"),     # Ikzf1 -> Rag1 (+1)
        ("2", "3", "PPrel", "inhibition", "--|"),      # Rag1 -| Pten (-1)
        ("3", "4", "PPrel", "inhibition", "--|"),      # Pten -| Foxo1 (-1)
        ("4", "9", "PPrel", "activation", "--&gt;"),     # Foxo1 -> Decoy09 (tail at d=4)
        ("6", "7", "PPrel", "inhibition", "--|"),      # Cish -| Jak2 (-1)
        ("7", "5", "PPrel", "inhibition", "--|"),      # Jak2 -| Stat5a (-1)
        ("5", "8", "GErel", "expression", "--&gt;"),     # Stat5a -> Bcl2l1 (+1)
    ]
    for i in range(9, 26):
        rels.append((str(i), str(i + 1), "PPrel", "binding/association", "---"))

    rel_xml = [
        '  <relation entry1="%s" entry2="%s" type="%s"><subtype name="%s" value="%s"/></relation>'
        % r for r in rels
    ]
    kgml = (
        '<?xml version="1.0"?>\n'
        '<pathway name="path:tst00001" org="tst" number="00001" title="Evolved test pathway">\n'
        + "\n".join(entries) + "\n" + "\n".join(rel_xml) + "\n</pathway>\n"
    )
    with open(os.path.join(org, "kgml", "tst00001.kgml"), "w") as handle:
        handle.write(kgml)
    with open(os.path.join(org, "pathways.list"), "w") as handle:
        handle.write("path:tst00001\tEvolved test pathway - Test organism (tst)\n")
    with open(os.path.join(org, "mapping", "kegg2genesymbol.list"), "w") as handle:
        for kid, sym in symbols.items():
            handle.write("tst:%s\tCDS\t1:1..2\t%s; evolved test gene\n" % (kid, sym))
    with open(os.path.join(org, "mapping", "uniprot2kegg.list"), "w") as handle:
        handle.write("up:P00001\ttst:1\nup:P00002\ttst:2\n")
    with open(os.path.join(org, "mapping", "tf_targets.tsv"), "w") as handle:
        handle.write("tf\ttarget\tsign\tsource\treferences\n")
        handle.write("Ikzf1\tRag1\t1\tDoRothEA\t21345678\n")
    return root, symbols


def _make_evolved_job(symbols):
    """Multi-omic job where Ikzf1 is strongly induced (+2.8) and the two modules
    move concordantly across Gene expression, DNase-seq, and Proteomics."""
    ge = "Gene expression"
    dn = "DNase-seq"
    pr = "Proteomics"
    genes = {
        "1": fx.FakeFeature("1", [
            fx.FakeOmicValue(ge, "Ikzf1", [True, True, True], [0.0, 2.1, 2.8]),
            fx.FakeOmicValue(dn, "Ikzf1", [True, True, True], [0.0, 1.8, 2.4]),
        ]),
        "2": fx.FakeFeature("2", [
            fx.FakeOmicValue(ge, "Rag1", [True, True, True], [0.0, 1.9, 2.5]),
            fx.FakeOmicValue(dn, "Rag1", [True, True, True], [0.0, 1.4, 2.0]),
        ]),
        "3": fx.FakeFeature("3", [
            fx.FakeOmicValue(ge, "Pten", [True, True, True], [0.0, -1.6, -2.2]),
            fx.FakeOmicValue(pr, "Pten", True, [0.0, -1.3, -1.9]),
        ]),
        "4": fx.FakeFeature("4", [
            fx.FakeOmicValue(ge, "Foxo1", [True, True, True], [0.0, 1.7, 2.3]),
            fx.FakeOmicValue(pr, "Foxo1", True, [0.0, 1.5, 2.1]),
        ]),
        "5": fx.FakeFeature("5", [
            fx.FakeOmicValue(ge, "Stat5a", [True, True, True], [0.0, 1.5, 2.0]),
        ]),
        "6": fx.FakeFeature("6", [
            fx.FakeOmicValue(ge, "Cish", [True, True, True], [0.0, 1.8, 2.4]),
            fx.FakeOmicValue(pr, "Cish", True, [0.0, 1.2, 1.8]),
        ]),
        "7": fx.FakeFeature("7", [
            fx.FakeOmicValue(ge, "Jak2", [True, True, True], [0.0, -1.3, -1.9]),
        ]),
        "8": fx.FakeFeature("8", [
            fx.FakeOmicValue(ge, "Bcl2l1", [True, True, True], [0.0, 1.6, 2.2]),
        ]),
    }
    for i in range(9, 27):
        genes[str(i)] = fx.FakeFeature(str(i), [
            fx.FakeOmicValue(ge, symbols[str(i)], [False, False, False], [0.0, 0.05, -0.04]),
        ])
    headers = {
        ge: ["#geneID", "Ikzf1/Control_0h", "Ikzf1/Control_2h", "Ikzf1/Control_6h"],
        dn: ["#geneID", "Ikzf1/Control_0h", "Ikzf1/Control_2h", "Ikzf1/Control_6h"],
        pr: ["Protein", "Ikzf1/Control_0h", "Ikzf1/Control_2h", "Ikzf1/Control_6h"],
    }
    job = fx.FakeJob(genes, headers=headers)
    job.getJobID = lambda: "EVOLVED1"
    job.getExperimentDesign = lambda: "Ikzf1/Control_0h and Ikzf1/Control_2h and Ikzf1/Control_6h."
    return job


class _NoCSRProxy:
    """Wraps a Network without exposing ``csr_adjacency`` to force compute_heat fallback."""

    def __init__(self, network):
        self._net = network

    @property
    def nodes(self):
        return self._net.nodes

    def neighbours(self, node_id):
        return self._net.neighbours(node_id)


class EvolvedIntegrationTest(unittest.TestCase):
    def test_csr_heat_and_structure_null_parity_and_speed(self):
        net = net_mod.Network("tst")
        n_nodes = 400
        for i in range(n_nodes):
            net.add_node("g:%d" % i, "Gene%d" % i, "gene")
        for i in range(n_nodes):
            j = (i + 1) % n_nodes
            k = (i + 7) % n_nodes
            net.add_edge("g:%d" % i, "g:%d" % j, 1, "KEGG:tst00001", "activation")
            net.add_edge("g:%d" % j, "g:%d" % i, 1, "KEGG:tst00001", "activation")
            net.add_edge("g:%d" % i, "g:%d" % k, -1, "KEGG:tst00001", "inhibition")

        measured = {"g:%d" % i for i in range(n_nodes)}
        relevant = {"g:%d" % i: (i < 40 or i % 11 == 0) for i in range(n_nodes)}

        fast = heat_mod.compute_heat(net, measured, relevant)
        slow = heat_mod.compute_heat(_NoCSRProxy(net), measured, relevant)
        self.assertEqual(set(fast), set(slow))
        for nid in fast:
            self.assertEqual(fast[nid]["n"], slow[nid]["n"], nid)
            self.assertEqual(fast[nid]["x"], slow[nid]["x"], nid)
            self.assertEqual(fast[nid]["degree"], slow[nid]["degree"], nid)
            self.assertAlmostEqual(fast[nid]["p"], slow[nid]["p"], places=12, msg=nid)
            self.assertAlmostEqual(fast[nid]["heat"], slow[nid]["heat"], places=12, msg=nid)

        net.add_node("g:400", "Gene400", "gene")
        net.add_edge("g:0", "g:400", 1, "KEGG:tst00001", "activation")
        self.assertIsNone(net._csr_cache)
        updated = heat_mod.compute_heat(net, measured | {"g:400"}, dict(relevant, **{"g:400": True}))
        self.assertEqual(updated["g:0"]["degree"], fast["g:0"]["degree"] + 1)

        job = fx.FakeJob({
            str(i): fx.FakeFeature(str(i), [
                fx.FakeOmicValue("Gene expression", "Gene%d" % i, [relevant["g:%d" % i]],
                                 [0.0, 2.0 if i % 2 == 0 else -2.0]),
            ])
            for i in range(120)
        }, headers={"Gene expression": ["#geneID", "0h", "6h"]})
        ov = ov_mod.overlay_job(net, job)
        walker = Walker(net, ov, "network", params_for("network"))
        walker.plan_walk(["g:0", "g:10"], 6, "csr null speed test")
        walker.step("g:1", "Gene expression: Gene1 is relevant.", "step 1")
        walker.stop("", "done")
        t0 = time.time()
        gate = null_mod.structure_null(net, ov, params_for("network"), walker, k=10, seed=42)
        elapsed = time.time() - t0
        self.assertEqual(gate["k"], 10)
        self.assertIn("p_modules", gate)
        self.assertLess(elapsed, 5.0)

    def test_integrated_m1_m2_m3_service_run_end_to_end(self):
        data_dir, symbols = _build_evolved_data_dir()
        self.addCleanup(shutil.rmtree, data_dir, True)
        job = _make_evolved_job(symbols)

        passages = {
            "21345678": "Ikzf1 directly binds the Rag1 locus and induces Rag1 transcription in mouse pre-B cells.",
            "9593664": "PTEN dephosphorylates PIP3 at the 3-position and opposes PI3K-AKT-mediated Foxo1 phosphorylation.",
            "9129017": "Cish is an immediate-early cytokine-inducible gene induced by STAT5 that dampens JAK2 signalling.",
        }
        titles = {
            "21345678": "Ikaros activates Rag1 transcription in mouse pre-B cells",
            "9593664": "PTEN lipid phosphatase opposes PI3K-AKT and preserves Foxo1",
            "9129017": "CIS is induced by STAT5 and negatively regulates JAK2",
        }
        observed = {
            "plan_kickoffs": [],
            "step_outputs": [],
            "writer_prompts": [],
            "beyond_feedback": [],
            "research_closed_seen": False,
            "direction_hits_threads": set(),
            "narrate_prompts": [],
            "rewrite_recheck_called": False,
        }

        class _FakePubMed:
            def __init__(self, *args, **kwargs):
                pass

            def search(self, query, max_results=10, sort="relevance"):
                return ["21345678", "9593664", "9129017"]

            def fetch_abstracts(self, pmids):
                out = []
                for pmid in pmids:
                    p = str(pmid)
                    if p in passages:
                        out.append({
                            "pmid": p, "title": titles[p], "year": 2010,
                            "journal": "J Immunol", "abstract": passages[p],
                            "mesh": [],
                            "pub_types": ["Journal Article"], "first_author": "Smith A",
                        })
                return out

            def fetch_papers(self, pmids):
                out = []
                for p in self.fetch_abstracts(pmids):
                    out.append(dict(p, sections={"abstract": p["abstract"]},
                                    full_text_available=False, fetch_tier="abstract_only"))
                return out

        class _MockLLMClient:
            def complete_json(self, messages, name, *args, **kwargs):
                user_text = "\n".join(m.get("content", "") for m in messages if m.get("role") == "user")
                if name == "design_card":
                    return {
                        "perturbation": "Ikzf1 against Control across 0h, 2h, 6h",
                        "perturbed_genes": ["Ikzf1"],
                        "perturbation_direction": "unknown",
                        "value": "log2 fold change",
                        "axis": "0h, 2h, 6h",
                        "axis_kind": "time",
                        "baseline": "0h is zeroed",
                        "relevant": "author-marked features",
                        "organism": "mouse",
                        "system": "pre-B cells",
                        "unlabeled": [],
                    }
                if name == "citation_check":
                    if "during this 6h time course" in user_text:
                        return {
                            "supported": True,
                            "section": "abstract",
                            "quote": passages["21345678"],
                            "note": "Overclaim: during this 6h time course",
                            "beyond_passage": True,
                        }
                    for pmid, text in passages.items():
                        if pmid in user_text or text[:40] in user_text:
                            return {
                                "supported": True,
                                "section": "abstract",
                                "quote": text,
                                "note": "abstract explicitly states the claim",
                                "beyond_passage": False,
                            }
                    return {"supported": False, "section": "abstract", "quote": "", "note": "missing",
                            "beyond_passage": False}
                if name == "direction_claim":
                    observed["direction_hits_threads"].add(threading.get_ident())
                    if "Pten" in user_text:
                        return {"claimed": "up", "quote": "Pten falls and opposes PI3K-AKT, lifting Foxo1"}
                    if "Cish" in user_text:
                        if "revised" in user_text or "tracks STAT5" in user_text:
                            return {"claimed": "up", "quote": "Cish tracks STAT5 activation"}
                        return {"claimed": "down", "quote": "Cish shuts down JAK-STAT"}
                    return {"claimed": "none", "quote": ""}
                if name == "direction_fit":
                    values_block = user_text.split("STATEMENT")[0]
                    ok = any(tok in values_block for tok in ("−2.20", "-2.20", "−1.90", "-1.90", "+2.40", "+1.80"))
                    return {"consistent": ok, "note": "follows measured values"}
                if name == "rewrite":
                    observed["rewrite_recheck_called"] = True
                    return {"statements": [{
                        "n": 2,
                        "claim": "Cish tracks STAT5 activation while Jak2 falls and Stat5a rises",
                        "prose": (
                            "Cish (+2.40) rose in Gene expression while Jak2 (−1.90) fell and "
                            "Stat5a (+2.00) and Bcl2l1 (+2.20) rose. Cish tracks STAT5 activation [2]."
                        ),
                        "cites": [["Cish", "Gene expression"], ["Jak2", "Gene expression"],
                                  ["Stat5a", "Gene expression"], ["Bcl2l1", "Gene expression"]],
                        "legs": [6, 8, 9],
                        "grounded_in": [{"leg": 6, "db": "KEGG"}, {"leg": 8, "db": "KEGG"}, {"leg": 9, "db": "KEGG"}],
                        "beyond": [{"claim": "Cish tracks STAT5 activation", "paper": 2, "hypothesis": False}],
                        "papers": [2],
                    }]}
                if name == "sense_check":
                    ok_v = {"ok": True, "note": ""}
                    return {"verdicts": [
                        {"n": n, "direction": ok_v, "timing": ok_v, "contrast": ok_v,
                         "layers": ok_v, "literature": ok_v}
                        for n in (1, 2)
                    ]}
                if name == "results_section":
                    observed["narrate_prompts"].append(user_text)
                    return {
                        "title": "Ikzf1 activates Rag1-Pten-Foxo1 and Cish-Jak2-Stat5a signalling",
                        "summary": (
                            "Ikzf1 induction drives the Rag1-Pten-Foxo1 cascade across chromatin "
                            "accessibility, transcript, and protein layers while Cish rises "
                            "alongside falling Jak2 and rising Stat5a."
                        ),
                        "paragraphs": [
                            {
                                "from_statement": 1,
                                "legs": [1, 2, 3, 4],
                                "text": (
                                    "Ikzf1 rose across Gene expression (+2.10, +2.80) and DNase-seq "
                                    "(+1.80, +2.40), accompanied by Rag1 induction (+1.90, +2.50), "
                                    "Pten reduction (−1.60, −2.20 in Gene expression; −1.30, −1.90 in "
                                    "Proteomics), and Foxo1 elevation (+1.70, +2.30) [e1, e2, e3, e4]. "
                                    "Ikzf1 directly binds the Rag1 locus and induces Rag1 transcription "
                                    "in mouse pre-B cells [1]. PTEN dephosphorylates PIP3 and opposes "
                                    "PI3K-AKT-mediated Foxo1 phosphorylation [3]."
                                ),
                            },
                            {
                                "from_statement": None,
                                "legs": [],
                                "text": "Downstream cytokine feedback also shifted in the same time course.",
                            },
                            {
                                "from_statement": 2,
                                "legs": [6, 8],
                                "text": (
                                    "Cish (+1.80, +2.40) increased in Gene expression while Jak2 "
                                    "(−1.30, −1.90) fell and Stat5a (+1.50, +2.00) increased [e6, e8]. "
                                    "Cish tracks STAT5 activation in cytokine-stimulated cells [2]."
                                ),
                            },
                        ],
                    }
                raise AssertionError("Unexpected LLM call: %s" % name)

        async def _fake_runner_run(agent, prompt, context=None, max_turns=None, run_config=None):
            if agent.name == "Planner":
                observed["plan_kickoffs"].append(prompt)
                ctx_w = context.walker
                self.assertIsNotNone(ctx_w.ranked, "sdk.run_plan_async must pre-scan before Runner.run")
                self.assertIn("GRAPH SCAN", prompt)
                ctx_w.plan_walk(["g:1", "g:7"], 8, "walk Ikzf1-Rag1-Pten-Foxo1 and Jak2-Cish-Stat5a cascades")
                return types.SimpleNamespace(final_output="plan set")

            if agent.name == "Walker":
                w = context.walker
                if w.current == "g:1":
                    out1 = w.step("g:2", "Gene expression: Rag1 rises +1.90, +2.50 and DNase-seq +1.40, +2.00.",
                                  "follow Ikzf1 transcriptional target",
                                  note="Ikzf1 and Rag1 rise concordantly in expression and chromatin")
                    observed["step_outputs"].append(out1)
                    out2 = w.step("g:3", "Gene expression: Pten falls -1.60, -2.20 and Proteomics -1.30, -1.90.",
                                  "follow Rag1-Pten inhibition")
                    observed["step_outputs"].append(out2)
                    w.step("g:4", "Gene expression: Foxo1 rises +1.70, +2.30 and Proteomics +1.50, +2.10.",
                           "follow Pten-Foxo1 derepression")
                    w.step("g:9", "Gene expression: Decoy09 is not relevant.", "step to tail")
                elif w.current == "g:7":
                    out3 = w.step("g:6", "Gene expression: Cish rises +1.80, +2.40 and Proteomics +1.20, +1.80.",
                                  "follow Jak2-Cish link",
                                  note="Cish induction accompanies Jak2 reduction")
                    observed["step_outputs"].append(out3)
                    w.jump("g:7", "Gene expression: Jak2 falls -1.30, -1.90.", "return to Jak2")
                    w.step("g:5", "Gene expression: Stat5a rises +1.50, +2.00.",
                           "follow Jak2-Stat5a inhibition")
                w.stop("", "segment complete")
                return types.SimpleNamespace(final_output="done")

            if agent.name == "Writer":
                c = context
                observed["writer_prompts"].append(prompt)
                behavior = agent.tool_use_behavior
                dummy_res = [types.SimpleNamespace(output="ok")]
                ref_by_pmid = {p.get("pmid"): r for r, p in c.papers.items()}
                r_ikzf = ref_by_pmid["21345678"]
                r_cish = ref_by_pmid["9129017"]
                r_pten = ref_by_pmid["9593664"]

                if c.legs[0] == 1:
                    c.read.add(r_ikzf)
                    c.read.add(r_pten)
                    for _ in range(c.research_turn_cap):
                        behavior(types.SimpleNamespace(context=c), dummy_res)
                    self.assertFalse(writer_mod.research_open(c))
                    observed["research_closed_seen"] = True

                    bad_stmts = [{
                        "n": 1,
                        "claim": "Ikzf1 induces Rag1 transcription and Pten falls lifting Foxo1",
                        "prose": (
                            "Ikzf1 (+2.80 in Gene expression, +2.40 in DNase-seq) and Rag1 "
                            "(+2.50 in Gene expression, +2.00 in DNase-seq) rose while Pten fell "
                            "(−2.20 in Gene expression, −1.90 in Proteomics) and Foxo1 rose (+2.30). "
                            "Ikzf1 binds Rag1 during this 6h time course [%d]. Pten opposes PI3K-AKT [%d]."
                            % (r_ikzf, r_pten)
                        ),
                        "cites": [["Ikzf1", "Gene expression"], ["Ikzf1", "DNase-seq"],
                                  ["Rag1", "Gene expression"], ["Rag1", "DNase-seq"],
                                  ["Pten", "Gene expression"], ["Pten", "Proteomics"],
                                  ["Foxo1", "Gene expression"]],
                        "legs": [1, 2, 3, 4],
                        "grounded_in": [{"leg": 1, "db": "KEGG"}, {"leg": 2, "db": "KEGG"},
                                        {"leg": 3, "db": "KEGG"}, {"leg": 4, "db": "KEGG"}],
                        "beyond": [
                            {"claim": "Ikzf1 binds Rag1 during this 6h time course", "paper": r_ikzf,
                             "hypothesis": False},
                            {"claim": "PTEN dephosphorylates PIP3 and opposes PI3K-AKT", "paper": r_pten,
                             "hypothesis": False},
                        ],
                        "papers": [r_ikzf, r_pten],
                    }]
                    reply = await writer_mod.submit(c, json.dumps(bad_stmts))
                    observed["beyond_feedback"].append(reply)
                    self.assertIn("passage found (abstract:", reply)
                    self.assertFalse(c.done)

                    clean_stmts = [{
                        "n": 1,
                        "claim": "Ikzf1 activates Rag1 transcription while Pten falls and Foxo1 rises",
                        "prose": (
                            "Ikzf1 (+2.80 in Gene expression, +2.40 in DNase-seq) and Rag1 "
                            "(+2.50 in Gene expression, +2.00 in DNase-seq) rose while Pten fell "
                            "(−2.20 in Gene expression, −1.90 in Proteomics) and Foxo1 rose (+2.30). "
                            "Ikzf1 directly binds the Rag1 locus and induces Rag1 transcription in "
                            "mouse pre-B cells [%d]. PTEN dephosphorylates PIP3 and opposes "
                            "PI3K-AKT-mediated Foxo1 phosphorylation [%d]." % (r_ikzf, r_pten)
                        ),
                        "cites": [["Ikzf1", "Gene expression"], ["Ikzf1", "DNase-seq"],
                                  ["Rag1", "Gene expression"], ["Rag1", "DNase-seq"],
                                  ["Pten", "Gene expression"], ["Pten", "Proteomics"],
                                  ["Foxo1", "Gene expression"]],
                        "legs": [1, 2, 3, 4],
                        "grounded_in": [{"leg": 1, "db": "KEGG"}, {"leg": 2, "db": "KEGG"},
                                        {"leg": 3, "db": "KEGG"}, {"leg": 4, "db": "KEGG"}],
                        "beyond": [
                            {"claim": "Ikzf1 induces Rag1 transcription", "paper": r_ikzf, "hypothesis": False},
                            {"claim": "PTEN dephosphorylates PIP3 and opposes PI3K-AKT", "paper": r_pten,
                             "hypothesis": False},
                        ],
                        "papers": [r_ikzf, r_pten],
                    }]
                    reply2 = await writer_mod.submit(c, json.dumps(clean_stmts))
                    self.assertTrue(reply2.startswith("accepted: 1 kept"), reply2)
                    self.assertTrue(c.done)
                else:
                    c.read.add(r_cish)
                    step_legs = [6, 8]
                    stmts = [{
                        "n": 1,
                        "claim": "Cish rises while Jak2 falls and Stat5a rises",
                        "prose": (
                            "Cish (+2.40) rose in Gene expression while Jak2 (−1.90) fell and "
                            "Stat5a (+2.00) rose. Cish shuts down JAK-STAT [%d]." % r_cish
                        ),
                        "cites": [["Cish", "Gene expression"], ["Jak2", "Gene expression"],
                                  ["Stat5a", "Gene expression"]],
                        "legs": step_legs,
                        "grounded_in": [{"leg": n, "db": "KEGG"} for n in step_legs],
                        "beyond": [{"claim": "Cish is induced by STAT5", "paper": r_cish, "hypothesis": False}],
                        "papers": [r_cish],
                    }]
                    reply = await writer_mod.submit(c, json.dumps(stmts))
                    self.assertTrue(reply.startswith("accepted: 1 kept"), reply)
                    self.assertTrue(c.done)
                return types.SimpleNamespace(final_output="submitted")

            raise AssertionError("Unexpected agent: %s" % agent.name)

        test_plan = dict(parallel.PLANS["pathway"], seed_steps=(4, 6), parts=2, statements=(1, 2),
                         citations=4, walkers=2, writers=2, words=(40, 400))
        saved_kegg = service.KEGG_DATA_DIR
        saved_mongo = service.mongo_for
        saved_llm = service.llm_client
        saved_sdk_run = sdk.Runner.run
        saved_writer_run = writer_mod.Runner.run
        saved_plan_for = parallel.plan_for

        try:
            service.KEGG_DATA_DIR = data_dir
            service.mongo_for = lambda org: None
            service.llm_client = lambda: _MockLLMClient()
            sdk.Runner.run = staticmethod(_fake_runner_run)
            writer_mod.Runner.run = staticmethod(_fake_runner_run)
            parallel.plan_for = lambda tag: test_plan

            with mock.patch.object(pubmed_client, "PubMedClient", _FakePubMed):
                rec, _network, _graph, tag = service.run(
                    job, "EVOLVED1", "pathway:tst00001", policy="model",
                    data_dir=data_dir, use_mongo=False)
        finally:
            service.KEGG_DATA_DIR = saved_kegg
            service.mongo_for = saved_mongo
            service.llm_client = saved_llm
            sdk.Runner.run = saved_sdk_run
            writer_mod.Runner.run = saved_writer_run
            parallel.plan_for = saved_plan_for

        self.assertEqual(tag, "KEGG:tst00001")
        self.assertEqual(rec["checks"]["anchor"]["direction"], "up")
        self.assertEqual(rec["checks"]["anchor"]["direction_source"], "data")
        self.assertEqual(len(observed["plan_kickoffs"]), 1)
        self.assertTrue(any("mech, concordant" in out for out in observed["step_outputs"]))
        self.assertEqual(len(rec["walk"]["notes"]), 2)
        self.assertTrue(any("concordantly" in n["text"] for n in rec["walk"]["notes"]))

        self.assertEqual(rec["checks"]["parts"], [[1, 4], [5, 8]])
        self.assertTrue(any("e1 to e4 (Ikzf1):" in p and "Rag1" in p for p in observed["writer_prompts"]))
        self.assertTrue(any("CURATED REFERENCES ALREADY AVAILABLE" in p for p in observed["writer_prompts"]))
        self.assertTrue(observed["research_closed_seen"])
        self.assertTrue(observed["beyond_feedback"])

        self.assertGreaterEqual(len(observed["direction_hits_threads"]), 1)
        self.assertTrue(observed["rewrite_recheck_called"])
        self.assertTrue(observed["narrate_prompts"])
        self.assertIn("STATEMENT TIER GUIDANCE", observed["narrate_prompts"][0])
        self.assertIn('"tier": "mechanism"', observed["narrate_prompts"][0])
        self.assertIn('"near_anchor": true', observed["narrate_prompts"][0])

        gates = rec["checks"]["gates"]
        self.assertTrue(gates["direction"]["pass"], gates["direction"])
        self.assertTrue(gates["context"]["pass"], gates["context"])
        self.assertTrue(gates["anchor"]["pass"], gates["anchor"])
        self.assertTrue(gates["title"]["pass"], gates["title"])
        self.assertTrue(rec["checks"]["rendered"], gates)
        self.assertIsNotNone(rec["results"], rec["checks"].get("results"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
