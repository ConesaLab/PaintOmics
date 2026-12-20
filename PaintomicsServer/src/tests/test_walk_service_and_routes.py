#!/usr/bin/env python3
"""The walk as a server job: the shared pipeline, the stored progress and
view, the chat's walk tool, the Reactome expansion, and the two routes.

Offline: the synthetic organism from walker_fixture, scripted policies only,
an in-memory stand-in for aiWalkCollection and for the queue. What the model
says is not under test here; the contract around it is -- a refusal is stored
where the browser reads it, a second click never files a second walk, a walk
never starts without consent, and the chain reaches the browser while the walk
is still running. A walk whose job is deleted stops and leaves nothing behind;
a read-only job's walk is its owner's to replace; walks are capped per job and
across the server so the analyses keep a worker.

    cd PaintomicsServer && PYTHONPATH=. python -m src.tests.test_walk_service_and_routes
"""
import glob
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from src.classes.AIInterpret.walker import network as net_mod    # noqa: E402
from src.classes.AIInterpret.walker import policies              # noqa: E402
from src.classes.AIInterpret.walker import service               # noqa: E402
from src.classes.AIInterpret.walker import overlay as ov_mod     # noqa: E402
from src.classes.AIInterpret.walker.walk import Walker, params_for  # noqa: E402
from src.tests import walker_fixture as fx                       # noqa: E402


def narrated(answer):
    """The Results section narrate() returns for the Narrator's ``answer``:
    the only producer of what a record, a view and the routes hold."""
    from src.classes.AIInterpret.walker import narrate as narrate_mod

    class Client(object):
        def complete_json(self, *args, **kwargs):
            return dict(answer)
    return narrate_mod.narrate(Client(), "card", [{"n": 1}], "chain", "")


class FakeWalkDAO(object):
    """aiWalkCollection in a dict, shared by every instance like the real one."""
    store = {}

    def save_progress(self, job_id, scope, data):
        doc = FakeWalkDAO.store.setdefault((job_id, scope), {"jobID": job_id, "scope": scope})
        doc.update(data)
        doc["updatedAt"] = datetime.utcnow()

    def update_existing(self, job_id, scope, data):
        doc = FakeWalkDAO.store.get((job_id, scope))
        if doc is None:
            return False
        doc.update(data)
        doc["updatedAt"] = datetime.utcnow()
        return True

    def find(self, job_id, scope):
        doc = FakeWalkDAO.store.get((job_id, scope))
        return dict(doc) if doc else None

    def closeConnection(self):
        return True


def _no_graph_data_dir(organism="tst"):
    """What customSpeciesInstaller.py left on disk for a species before it wrote
    KGML (every species it installed by 2026-11-06, until --rebuild-maps): the
    metagene script's gene2pathway.list and nothing else. Caller removes it."""
    root = tempfile.mkdtemp(prefix="walker-no-graph-")
    org_dir = os.path.join(root, "current", organism)
    os.makedirs(org_dir)
    with open(os.path.join(org_dir, "gene2pathway.list"), "w") as handle:
        handle.write("%s:1\tpath:%s00010\n" % (organism, organism))
    return root


class _OmniPathCollection(object):
    def __init__(self, docs=()):
        self.docs = docs

    def find_one(self, *args):
        return self.docs[0] if self.docs else None


def _job_with_id(job_id="J1"):
    job = fx.make_job()
    job.getJobID = lambda: job_id
    return job


class ServiceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data_dir = fx.make_data_dir()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.data_dir, ignore_errors=True)

    def setUp(self):
        FakeWalkDAO.store = {}

    def test_the_scope_rule_admits_pathway_ids_and_nothing_else(self):
        for scope in ("network", "pathway:mmu04068", "pathway:R-MMU-9614085", "pathway:opneBcellreceptorBCR"):
            self.assertEqual(service.check_scope(scope), scope)
        for scope in ("", "pathway:", "pathway:../x", "KEGG:mmu04068", "pathway:a b", "network2"):
            with self.assertRaises(service.WalkError, msg=scope):
                service.check_scope(scope)
        self.assertNotEqual(service.queue_id("J", "network"), service.queue_id("J", "pathway:mmu04068"))

    def test_a_card_edit_keeps_the_five_fields_trimmed(self):
        card = service.clean_card(json.dumps({"perturbation": "  Ikaros on  ", "axis": "x" * 400,
                                              "columns": "not editable", "value": 3}))
        self.assertEqual(card, {"perturbation": "Ikaros on", "axis": "x" * service.CARD_FIELD_MAX})
        self.assertIsNone(service.clean_card(""))
        self.assertIsNone(service.clean_card("{}"))
        with self.assertRaises(service.WalkError):
            service.clean_card("{not json")

    def test_the_pipeline_reports_every_stage_and_the_growing_chain(self):
        events = []

        def progress(stage, percent, detail, walker):
            events.append((stage, percent, len(walker.chain) if walker is not None else None))

        rec, _network, _graph, tag = service.run(_job_with_id(), "J1", "pathway:tst00001", policy="greedy",
                                                 data_dir=self.data_dir, use_mongo=False, progress=progress)
        self.assertEqual(tag, "KEGG:tst00001")
        stages = [e[0] for e in events]
        for stage in ("network", "card", "walk"):
            self.assertIn(stage, stages)
        legs = [e[2] for e in events if e[0] == "walk" and e[2] is not None]
        self.assertEqual(legs, sorted(legs), "the chain shown while walking went backwards")
        self.assertEqual(legs[-1], len(rec["walk"]["chain"]))
        self.assertTrue(all(0 <= e[1] <= 100 for e in events))
        view = service.view(rec)
        json.dumps(view)
        self.assertEqual(view["design_card"]["axis_kind"], "time")
        self.assertEqual(view["design_card"]["unlabeled"], ["miRNA-seq"])
        first = view["chain"][0]
        self.assertTrue(first["from_label"] and first["to_label"])
        for leg in view["chain"]:
            self.assertIn(leg["to"], view["nodes"])

    def test_a_user_edit_of_the_card_reaches_the_walk(self):
        rec, *_ = service.run(_job_with_id(), "J1", "pathway:tst00001", policy="greedy", data_dir=self.data_dir,
                              use_mongo=False, card_override={"perturbation": "drug X against vehicle"})
        self.assertEqual(rec["design_card"]["perturbation"], "drug X against vehicle")
        self.assertEqual(rec["design_card"]["source"], "user")

    def _run_job(self, scope, job=None, filed=True, dao=FakeWalkDAO, policy="greedy"):
        """run_job as the queue calls it; ``filed`` stands for the route's
        queued document, which exists before any worker starts."""
        import src.common.DAO.AIWalkDAO as dao_module
        import src.common.JobInformationManager as jim_module
        saved = (dao_module.AIWalkDAO, jim_module.JobInformationManager, service.KEGG_DATA_DIR, service.mongo_for)

        class _JIM(object):
            def loadJobInstance(self, job_id):
                return job

        if filed:
            FakeWalkDAO().save_progress("J1", scope, {"status": "queued", "percent": 0})
        dao_module.AIWalkDAO = dao
        jim_module.JobInformationManager = _JIM
        service.KEGG_DATA_DIR = self.data_dir
        service.mongo_for = lambda organism: None
        try:
            service.run_job("J1", scope, None, policy)
        finally:
            (dao_module.AIWalkDAO, jim_module.JobInformationManager, service.KEGG_DATA_DIR,
             service.mongo_for) = saved
        return FakeWalkDAO.store.get(("J1", scope))

    # The message a job on a species that HAS a graph reads when its features fall
    # outside it (Q5APyBNMH3, ngo), word for word: the no-graph case must not touch it.
    OFF_THE_GRAPH = ("None of this job's features is on the organism's graph, so the walk has nowhere to "
                     "start: either their identifiers did not map onto the organism's genes or compounds, "
                     "or the genes they map to are on no KEGG, Reactome or OmniPath pathway with drawn "
                     "interactions (common for bacterial genes outside every pathway map).")

    def _no_graph_dir(self):
        data_dir = _no_graph_data_dir()
        self.addCleanup(shutil.rmtree, data_dir, True)
        return data_dir

    def test_an_organism_with_no_graph_is_told_so_and_its_identifiers_are_not_blamed(self):
        """All five annotation species, 2026-11-06: "either their identifiers
        did not map ...", on jobs whose identifiers had mapped, because the
        organism has no kgml directory and so nothing to put them on."""
        data_dir = self._no_graph_dir()
        for scope in ("network", "pathway:tst00010"):
            with self.subTest(scope=scope):
                with self.assertRaises(service.WalkError) as raised:
                    service.run(_job_with_id(), "J1", scope, policy="greedy", data_dir=data_dir, use_mongo=False)
                said = str(raised.exception)
                self.assertNotIn("did not map", said)
                self.assertNotIn("draws no interactions", said)
                self.assertIn("no pathway interaction graph installed", said)
                self.assertIn("AI walk is not available", said)
                self.assertIn("comes from the organism, not from your identifiers", said)
                self.assertIn("Pathway enrichment and the pathway maps are not affected", said)

    def test_the_message_claims_nothing_the_check_did_not_look_at(self):
        """It is decided from the organism's files, with the job unread, and the
        files do not say how the species was added. So the same words go to a job
        whose genes mapped nothing, to a job with no genes, and to a species built
        from KEGG whose kgml directory came up empty, and they have to be true of
        each: "your mapped genes are fine" and "added from a gene annotation" were
        not."""
        annotation = self._no_graph_dir()
        kegg_built = self._no_graph_dir()
        org_dir = os.path.join(kegg_built, "current", "tst")
        os.makedirs(os.path.join(org_dir, "kgml"))
        for name in ("pathways.list", "pathways_network.json"):
            open(os.path.join(org_dir, name), "w").close()
        mapped_nothing = fx.FakeJob({"NOPE_1": fx.FakeFeature("NOPE_1", [fx.FakeOmicValue(
            "Gene expression", "Nope", [True], [1.0, 2.0, 3.0])])})
        for label, job, data_dir in (("genes that mapped nothing", mapped_nothing, annotation),
                                     ("no genes", fx.FakeJob({}), annotation),
                                     ("empty kgml on a KEGG-built species", _job_with_id(), kegg_built)):
            with self.subTest(label):
                with self.assertRaises(service.WalkError) as raised:
                    service.run(job, "J1", "network", policy="greedy", data_dir=data_dir, use_mongo=False)
                self.assertEqual(str(raised.exception), service.NO_GRAPH_MESSAGE)
        for claim in ("mapped genes", "are fine", "gene annotation", "added from"):
            self.assertNotIn(claim, service.NO_GRAPH_MESSAGE)

    def test_a_species_with_a_graph_keeps_its_message_word_for_word(self):
        outside = fx.FakeJob({"NOPE_1": fx.FakeFeature("NOPE_1", [fx.FakeOmicValue(
            "Gene expression", "Nope", [True], [1.0, 2.0, 3.0])])})
        outside.getJobID = lambda: "J2"
        with self.assertRaises(service.WalkError) as raised:
            service.run(outside, "J2", "network", policy="greedy", data_dir=self.data_dir, use_mongo=False)
        self.assertEqual(str(raised.exception), self.OFF_THE_GRAPH)

    def test_no_model_is_asked_about_a_walk_that_cannot_happen(self):
        """The design card is a gateway call with the user's design in it, and
        it comes before the graph is read."""
        def no_model():
            raise AssertionError("a model client was built for a walk with no graph to run on")
        saved = service.llm_client
        service.llm_client = no_model
        try:
            with self.assertRaises(service.WalkError) as raised:
                service.run(_job_with_id(), "J1", "network", policy="model", data_dir=self._no_graph_dir(),
                            use_mongo=False)
        finally:
            service.llm_client = saved
        self.assertIn("AI walk is not available", str(raised.exception))

    def test_the_job_stores_a_view_when_done(self):
        doc = self._run_job("pathway:tst00001", _job_with_id())
        self.assertEqual(doc["status"], "done")
        self.assertIsNone(doc["liveJSON"])
        view = json.loads(doc["viewJSON"])
        self.assertTrue(view["chain"])
        self.assertIn("legs walked", doc["detail"])

    def test_a_refusal_is_stored_where_the_browser_reads_it(self):
        doc = self._run_job("pathway:tst99999", _job_with_id())
        self.assertEqual(doc["status"], "error")
        self.assertIn("tst99999", doc["detail"])
        gone = self._run_job("network", None)
        self.assertEqual(gone["status"], "error")
        self.assertIn("no longer exists", gone["detail"])

    def test_a_job_that_cannot_seed_says_why_instead_of_asking_for_a_retry(self):
        """No relevant feature, or no feature on the graph, can never seed a
        walk: "no seed candidate ... Start it again" sent people to retry it."""
        job = _job_with_id()
        for feature in job.getInputGenesData().values():
            for omic in feature.getOmicsValues():
                omic._rel = False
        for scope, says in (("network", "Relevant features file"), ("pathway:tst00001", "Walk the network")):
            with self.assertRaises(service.WalkError) as raised:
                service.run(job, "J1", scope, policy="greedy", data_dir=self.data_dir, use_mongo=False)
            self.assertIn("marked relevant", str(raised.exception))
            self.assertIn(says, str(raised.exception))
            self.assertNotIn("Start it again", str(raised.exception))
        unmapped = fx.FakeJob({"NOPE_1": fx.FakeFeature("NOPE_1", [fx.FakeOmicValue(
            "Gene expression", "Nope", [True], [1.0, 2.0, 3.0])])})
        unmapped.getJobID = lambda: "J2"
        with self.assertRaises(service.WalkError) as raised:
            service.run(unmapped, "J2", "network", policy="greedy", data_dir=self.data_dir, use_mongo=False)
        self.assertIn("did not map", str(raised.exception))
        # Q5APyBNMH3 (ngo): its genes mapped, and are on no pathway map. The
        # one message names both causes, not the identifiers alone.
        self.assertIn("or the genes they map to are on no KEGG, Reactome or OmniPath pathway",
                      str(raised.exception))
        # Relevant and measured, but no neighbour is: no seed candidate either.
        lone = fx.FakeJob({"6": fx.FakeFeature("6", [fx.FakeOmicValue(
            "Gene expression", "Fff", [True], [1.0, 2.0, 3.0])])})
        lone.getJobID = lambda: "J3"
        with self.assertRaises(service.WalkError) as raised:
            service.run(lone, "J3", "network", policy="greedy", data_dir=self.data_dir, use_mongo=False)
        self.assertIn("measured neighbour", str(raised.exception))

    def test_a_job_with_p_values_and_no_relevant_feature_is_told_how_to_seed(self):
        """Job laW30Q7bYU (2026-10-27): a raw limma table, adj.p.Value in it,
        no Relevant features file, and only the generic refusal."""
        job = _job_with_id()
        job._headers["Gene expression"] = ["#geneID", "logFC", "p.Value", "adj.p.Value"]
        for feature in job.getInputGenesData().values():
            for omic in feature.getOmicsValues():
                omic._rel = False
        for scope in ("network", "pathway:tst00001"):
            with self.assertRaises(service.WalkError) as raised:
                service.run(job, "J1", scope, policy="greedy", data_dir=self.data_dir, use_mongo=False)
            self.assertIn("Your values include adj.p.Value: a Relevant features file listing the features with "
                          "adj.p.Value below 0.05 would give the walk its seeds.", str(raised.exception))

    def test_the_card_says_p_values_carry_no_direction_even_when_the_user_edits_it(self):
        job = _job_with_id()
        job._headers["Gene expression"] = ["#geneID", "adj.p.Value_0h", "adj.p.Value_2h", "adj.p.Value_6h"]
        labels = service.card_mod.labels_by_omic(job)
        for override in (None, {"perturbation": "the user's own words", "value": "fold change"}):
            card = service.design_card(job, labels, "greedy", override=override)
            self.assertEqual([e["omic"] for e in card["value_kind"]], ["Gene expression"])
            self.assertEqual(card["value_kind"][0]["kind"], "significance")
            text = service.walk_card_text(card)
            self.assertIn("\nvalue kind    Gene expression: p-values or q-values (0 to 1)", text)
            self.assertIn("a value near 0 is the strongest difference, not the absence of one", text)
        self.assertNotIn("value kind", service.walk_card_text(service.design_card(_job_with_id(), labels, "greedy")))

    def test_the_card_reads_a_design_without_its_leaked_reasoning(self):
        job = _job_with_id()
        job.getExperimentDesign = lambda: ("The user asks for a description. Let's craft.</think>Livers of "
                                           "treated mice against controls. Values are adjusted p-values.")
        card = service.design_card(job, service.card_mod.labels_by_omic(job), "greedy")
        self.assertEqual(card["perturbation"], "Livers of treated mice against controls.")

        class Card(object):
            def complete_json(self, messages, *args, **kwargs):
                seen.append(messages[-1]["content"])
                return None
        seen = []
        service.design_card(job, service.card_mod.labels_by_omic(job), "model", client=Card())
        self.assertNotIn("Let's craft", seen[0])
        self.assertIn("Livers of treated mice", seen[0])

    def test_a_gateway_that_fails_is_an_error_the_user_can_retry(self):
        """A model loop that died on the transport is not a walk that found
        nothing: stored as done it was final, with no Retry and chat on an
        empty record."""
        from src.classes.AIInterpret.walker import sdk

        class _DeadClient(object):
            def complete_json(self, *args, **kwargs):
                raise RuntimeError("401 Malformed API Key")

        async def _refused(*args, **kwargs):
            raise RuntimeError("401 Malformed API Key")

        saved = (sdk.Runner.run, service.llm_client)
        sdk.Runner.run = staticmethod(_refused)
        service.llm_client = lambda: _DeadClient()
        try:
            doc = self._run_job("pathway:tst00001", _job_with_id(), policy="model")
        finally:
            sdk.Runner.run, service.llm_client = saved
        self.assertEqual(doc["status"], "error", doc.get("detail"))
        self.assertIn("AI service failed", doc["detail"])
        self.assertIn("Malformed API Key", doc["detail"])

    def test_a_walk_that_took_no_step_is_an_error_the_user_can_retry(self):
        """A model that answers but never steps (a runaway answer spent the
        walk's budget) leaves an empty chain: a refusal with Retry, not a
        finished walk with nothing in it."""
        from src.classes.AIInterpret.walker import sdk

        class _SilentClient(object):
            def complete_json(self, *args, **kwargs):
                return None

        async def _never_steps(*args, **kwargs):
            return None

        saved = (sdk.Runner.run, service.llm_client)
        sdk.Runner.run = staticmethod(_never_steps)
        service.llm_client = lambda: _SilentClient()
        try:
            doc = self._run_job("pathway:tst00001", _job_with_id(), policy="model")
        finally:
            sdk.Runner.run, service.llm_client = saved
        self.assertEqual(doc["status"], "error", doc.get("detail"))
        self.assertIn("before the walk took a step", doc["detail"])

    def test_a_walk_whose_document_is_gone_writes_nothing(self):
        self.assertIsNone(self._run_job("pathway:tst00001", _job_with_id(), filed=False),
                          "the worker re-created a walk document nobody filed")

    def test_a_job_deleted_mid_walk_stops_the_walk_and_stays_deleted(self):
        class _DeletedMidWalk(FakeWalkDAO):
            writes = 0

            def update_existing(self, job_id, scope, data):
                _DeletedMidWalk.writes += 1
                if _DeletedMidWalk.writes == 3:       # the user deletes the job
                    FakeWalkDAO.store.pop((job_id, scope), None)
                return FakeWalkDAO.update_existing(self, job_id, scope, data)

        self.assertIsNone(self._run_job("pathway:tst00001", _job_with_id(), dao=_DeletedMidWalk))
        self.assertLess(_DeletedMidWalk.writes, 8, "the walk kept writing after its document was deleted")

    def test_a_cancelled_walk_stops_at_its_next_turn(self):
        full, *_ = service.run(_job_with_id(), "J1", "network", policy="greedy", data_dir=self.data_dir,
                               use_mongo=False)
        self.assertGreater(len(full["walk"]["chain"]), 1)
        seen = {}

        def progress(stage, percent, detail, walker):
            if walker is not None:
                seen["walker"] = walker

        with self.assertRaises(service.WalkCancelled):
            service.run(_job_with_id(), "J1", "network", policy="greedy", data_dir=self.data_dir,
                        use_mongo=False, progress=progress,
                        cancelled=lambda: "walker" in seen and len(seen["walker"].chain) >= 1)
        walker = seen["walker"]
        self.assertTrue(walker.done)
        self.assertIn("cancelled", walker.stop_reason)
        self.assertLess(len(walker.chain), len(full["walk"]["chain"]))

    def test_the_chat_walks_from_a_named_gene_with_no_model(self):
        job = _job_with_id()
        out = service.quick_walk(job, "Aaa", 4, data_dir=self.data_dir, use_mongo=False)
        self.assertIn("Aaa", out)
        self.assertIn("layers", out)
        self.assertIn("No node named", service.quick_walk(job, "Nope", 4, data_dir=self.data_dir, use_mongo=False))

    def test_a_walk_can_start_from_a_node_that_is_not_a_seed_candidate(self):
        net = net_mod.build_network("tst", self.data_dir)
        ov = ov_mod.overlay_job(net, fx.make_job())
        walker = Walker(net, ov, "network", params_for("network"))
        policies.greedy_from(walker, "g:6", 500)
        self.assertEqual(walker.plan["seeds"], ["g:6"])
        self.assertEqual(walker.plan["steps"], walker.params["ceiling"], "steps are not clamped to the ceiling")
        self.assertTrue(walker.done)
        refused = Walker(net, ov, "network", params_for("network"))
        self.assertIn("REFUSED", refused.start_at("g:nope", 3))

    def test_the_stored_walk_reads_as_chat_text_in_every_state(self):
        self.assertIn("No universal walk", service.stored_walk_text(None))
        self.assertIn("still running", service.stored_walk_text({"status": "running", "stage": "walk", "percent": 40}))
        self.assertIn("failed", service.stored_walk_text({"status": "error", "detail": "boom"}))
        rec, *_ = service.run(_job_with_id(), "J1", "pathway:tst00001", policy="greedy", data_dir=self.data_dir,
                              use_mongo=False)
        text = service.stored_walk_text({"status": "done", "viewJSON": json.dumps(service.view(rec))})
        self.assertIn("LEGS:", text)
        self.assertIn("Test pathway one", text)

    def test_neither_the_record_nor_its_view_carries_the_plan(self):
        rec, *_ = service.run(_job_with_id(), "J1", "pathway:tst00001", policy="greedy", data_dir=self.data_dir,
                              use_mongo=False)
        rec["results"] = narrated({"plan": "Notes on the rules.", "title": "Results", "summary": "Bbb rose.",
                                   "paragraphs": [{"from_statement": 1, "legs": [1], "text": "Bbb rose [e1]."}]})
        self.assertNotIn("plan", rec["results"])
        self.assertNotIn("Notes on the rules", json.dumps(service.view(rec)))

    def test_the_chat_reads_a_held_back_walk_as_hidden_by_default(self):
        # The page opens a held-back interpretation on a click, under a
        # warning: the chat must read its Results, labelled with the checks
        # it did not clear, and must not tell the user they cannot see them.
        def stored(gates, rendered):
            view = {"checks": {"gates": gates, "rendered": rendered, "anchor": None},
                    "results": {"summary": "Foxo1 rises.", "paragraphs": [{"text": "Foxo1 rises with Pten [e1]."}]},
                    "statements": [{"n": 1, "claim": "Foxo1 rises.", "legs": [1]}], "papers": {}, "chain": []}
            return service.stored_walk_text({"status": "done", "viewJSON": json.dumps(view)})

        passed = {name: {"pass": True} for name in service.GATES}
        held = dict(passed, artifact={"pass": False, "untestable": True, "why": "could not be tested"},
                    anchor={"pass": False, "why": "far from the anchor"})
        text = stored(held, False)
        self.assertIn("FAILED artifact (could not be tested on this data), anchor -- the Results and statements "
                      "are hidden from the user by default; the user can open them under a warning", text)
        self.assertIn("RESULTS (did not clear the checks: artifact (could not be tested on this data), anchor): "
                      "Foxo1 rises.", text)
        self.assertIn("- Foxo1 rises with Pten [e1].", text)
        self.assertIn("STATEMENT 1: Foxo1 rises.", text)
        self.assertNotIn("not shown to the user", text)
        self.assertNotIn("RESULTS (checked)", text)
        text = stored(passed, True)
        self.assertIn("CHECKS: all five passed", text)
        self.assertIn("RESULTS (checked): Foxo1 rises.", text)
        self.assertNotIn("did not clear", text)
        # a currency leg failed check 1 outright: not "could not be tested"
        text = stored(dict(passed, artifact={"pass": False, "untestable": True, "currency_legs": 1,
                                             "why": "1 leg(s) run through a currency metabolite"}), False)
        self.assertIn("FAILED artifact -- the Results", text)
        self.assertIn("RESULTS (did not clear the checks: artifact): ", text)
        self.assertNotIn("could not be tested", text)

    def sealed_with_dropped(self, dropped):
        """A sealed pathway walk whose Results section the checks dropped, as
        _narrate leaves it: no ``results``, the section in checks."""
        rec, *_ = service.run(_job_with_id(), "J1", "pathway:tst00001", policy="greedy", data_dir=self.data_dir,
                              use_mongo=False)
        rec["results"] = None
        rec["checks"]["results"] = ["statement 2 is not covered", "5 words; between 300 and 1200 are required"]
        rec["checks"]["results_dropped"] = dropped
        return rec

    def test_a_dropped_section_reaches_the_page_as_a_draft_without_its_placeholders(self):
        # 7O521E0Y0y's hsa05146 walk (2026-10-29): the Narrator answered "..."
        # for most paragraphs, the section was dropped, and the page had
        # nothing to read. What the draft says is kept; what says nothing goes.
        rec = self.sealed_with_dropped({
            "title": "...", "summary": "…",
            "paragraphs": [{"from_statement": 1, "legs": [1], "text": "Bbb rose 2.1-fold [e1].", "kind": "fact"},
                           {"from_statement": 2, "legs": [2], "text": "..."},
                           {"from_statement": 3, "legs": [3], "text": "[e3]"},
                           "not a paragraph",
                           {"from_statement": 4, "legs": [1], "text": "Ccc fell."}]})
        view = service.view(rec)
        self.assertEqual(view["results_draft"], {
            "title": "", "summary": "",
            "paragraphs": [{"text": "Bbb rose 2.1-fold [e1].", "from_statement": 1, "legs": [1]},
                           {"text": "Ccc fell.", "from_statement": 4, "legs": [1]}],
            "problems": ["statement 2 is not covered", "5 words; between 300 and 1200 are required"]})
        self.assertIsNone(view["results"], "the draft never stands in for the checked section")
        self.assertEqual(view["checks"]["results"][0], "statement 2 is not covered")
        self.assertNotIn("results_dropped", view["checks"])
        json.dumps(view)

    def test_no_draft_when_nothing_is_left_to_read_or_the_section_passed(self):
        placeholders = {"title": "Results", "summary": "Bbb rose.",
                        "paragraphs": [{"from_statement": 1, "legs": [1], "text": "..."},
                                       {"from_statement": 2, "legs": [2], "text": " … [e2]"}]}
        self.assertIsNone(service.view(self.sealed_with_dropped(placeholders))["results_draft"])
        # out of time, or the AI did not answer: no section was dropped
        self.assertIsNone(service.view(self.sealed_with_dropped(None))["results_draft"])
        rec = self.sealed_with_dropped({"title": "Draft", "summary": "",
                                        "paragraphs": [{"from_statement": 1, "legs": [1], "text": "Bbb rose."}]})
        rec["results"] = narrated({"title": "Results", "summary": "Bbb rose.",
                                   "paragraphs": [{"from_statement": 1, "legs": [1], "text": "Bbb rose [e1]."}]})
        self.assertIsNone(service.view(rec)["results_draft"], "a section that passed has no draft beside it")
        # a view stored before the draft was kept reads as it always did
        stored = service.view(rec)
        del stored["results_draft"]
        self.assertNotIn("results_draft", service.prune_stored_results(stored))

    def test_the_drafts_problems_name_its_paragraphs_as_the_page_shows_them(self):
        # The checks number paragraphs over the section as it was dropped,
        # "..." ones included; the page shows it without them.
        rec = self.sealed_with_dropped({
            "title": "Draft", "summary": "",
            "paragraphs": [{"from_statement": 9, "legs": [1], "text": "..."},
                           {"from_statement": 1, "legs": [1], "text": "Bbb rose 9.9-fold [e1]."},
                           {"from_statement": None, "legs": [1], "text": "Then Ccc."}]})
        reasons = ["paragraph 1 comes from statement 9, which was not kept",
                   "paragraph 2 quotes 9.9, not in the record", "link paragraph 3 quotes a value",
                   "statement 2 is not covered"]
        rec["checks"]["results"] = list(reasons)
        view = service.view(rec)
        self.assertEqual(view["results_draft"]["problems"], [
            "an empty paragraph, not shown, comes from statement 9, which was not kept",
            "paragraph 1 quotes 9.9, not in the record", "link paragraph 2 quotes a value",
            "statement 2 is not covered"])
        self.assertEqual(view["checks"]["results"], reasons, "the record's own reasons are left as they were")

    def test_the_drafts_legs_are_the_ones_on_the_chain(self):
        # The Narrator's legs were never cleared: "paragraph 1 tags leg e9,
        # not on the chain" would leave the page a button to no leg.
        rec = self.sealed_with_dropped(None)
        off = len(rec["walk"]["chain"]) + 5
        rec["checks"]["results_dropped"] = {
            "title": "Draft", "summary": "Bbb rose [e%d] early." % off,
            "paragraphs": [{"from_statement": 1, "legs": [1, off, 0, True, "e1"],
                            "text": "Bbb rose [e1, e%d] and Ccc fell [e%d]." % (off, off)},
                           {"from_statement": 2, "legs": None, "text": "Ccc fell [e1]."},
                           {"from_statement": 3, "legs": [off], "text": "[e%d]" % off}]}
        draft = service.view(rec)["results_draft"]
        self.assertEqual(draft["summary"], "Bbb rose early.")
        self.assertEqual(draft["paragraphs"], [
            {"text": "Bbb rose [e1] and Ccc fell.", "from_statement": 1, "legs": [1, 1]},
            {"text": "Ccc fell [e1].", "from_statement": 2, "legs": []}])

    def test_the_draft_is_read_without_the_narrators_brief_and_the_chat_is_told_of_it(self):
        brief = ("Then TP53 (−1.58) and back through MDM2. The kept statements are about CDKN1A down and "
                 "CDKN2A/MDM2 unchanged.")
        view = service.view(self.sealed_with_dropped({
            "title": "Results", "summary": brief,
            "paragraphs": [{"from_statement": 1, "legs": [1], "text": "Draft-only words about Bbb."}]}))
        self.assertEqual(view["results_draft"]["summary"], "", "the view was sealed with the brief in it")
        view["results_draft"]["summary"] = brief
        self.assertEqual(service.prune_stored_results(json.loads(json.dumps(view)))["results_draft"]["summary"], "",
                         "a draft stored with the brief is read without it")
        # The chat's walk (stored_walk_text, also the chat's walk tool) is told
        # the user can see a draft, and its summary, never its paragraphs: no
        # check cleared them, and it answers from the statements.
        view["results_draft"]["summary"] = "Bbb rose in the draft."
        text = service.stored_walk_text({"status": "done", "viewJSON": json.dumps(dict(view, scope="network"))})
        self.assertIn("RESULTS (a draft that failed its checks -- shown to the user marked unchecked; answer from "
                      "the statements): Bbb rose in the draft.", text)
        self.assertNotIn("RESULTS (checked)", text)
        self.assertNotIn("Draft-only words", text)
        self.assertIn("LEGS:", text)


class ReactomeExpansionTest(unittest.TestCase):
    def setUp(self):
        self.data_dir = fx.make_data_dir()
        org = os.path.join(self.data_dir, "current", "tst")
        os.makedirs(os.path.join(org, "reactome"))
        graph = {
            "dbId": 1, "stId": "R-TST-1", "nodes": [
                {"dbId": 11, "schemaClass": "EntityWithAccessionedSequence", "identifier": "P00001"},
                {"dbId": 12, "schemaClass": "EntityWithAccessionedSequence", "identifier": "P00002"},
                {"dbId": 20, "schemaClass": "Complex", "children": [21]},
                {"dbId": 21, "schemaClass": "DefinedSet", "children": [11, 20]},     # a cycle back to 20
                {"dbId": 30, "schemaClass": "CandidateSet", "children": [12]},
            ],
            "edges": [
                {"dbId": 100, "schemaClass": "Reaction", "inputs": [20], "outputs": [30]},
            ],
        }
        inhibited = {"dbId": 2, "stId": "R-TST-2", "nodes": graph["nodes"],
                     "edges": [{"dbId": 101, "schemaClass": "Reaction", "inputs": [], "inhibitors": [30],
                                "outputs": [20]}]}
        for name, g in (("R-TST-1", graph), ("R-TST-2", inhibited)):
            with open(os.path.join(org, "reactome", name + ".graph.json"), "w") as handle:
                json.dump(g, handle)

    def tearDown(self):
        shutil.rmtree(self.data_dir, ignore_errors=True)

    def test_a_complex_and_a_set_are_read_as_their_proteins(self):
        net = net_mod.build_network("tst", self.data_dir)
        edge = net.edges.get(("g:1", "g:2"))
        self.assertIsNotNone(edge, "the complex's protein never reached the set's protein")
        self.assertIn("Reactome:R-TST-1", edge["tags"])
        self.assertEqual(edge["sign"], 1)
        back = net.edges.get(("g:2", "g:1"))
        self.assertIsNotNone(back)
        self.assertEqual(back["sign"], -1)
        self.assertIn("Reactome:R-TST-2", back["tags"])

    def test_a_reaction_over_the_fan_cap_adds_nothing(self):
        saved = net_mod.REACTOME_FAN_MAX
        net_mod.REACTOME_FAN_MAX = 0
        try:
            net = net_mod.build_network("tst", self.data_dir)
        finally:
            net_mod.REACTOME_FAN_MAX = saved
        self.assertFalse([e for e in net.edges.values() if any(t.startswith("Reactome:") for t in e["tags"])])

    def test_the_cache_is_written_whole_under_its_own_name(self):
        net_mod.load_or_build("tst", self.data_dir)
        org = os.path.join(self.data_dir, "current", "tst")
        self.assertTrue(os.path.isfile(os.path.join(org, "universal_network.v%d.json.gz" % net_mod.CACHE_VERSION)))
        self.assertEqual(glob.glob(os.path.join(org, "*.tmp")), [])


def _mongo_reachable():
    try:
        from pymongo import MongoClient
        from src.conf.serverconf import MONGODB_HOST, MONGODB_PORT
        MongoClient(MONGODB_HOST, MONGODB_PORT, serverSelectionTimeoutMS=1500).admin.command("ping")
        return True
    except Exception:                                                 # noqa: BLE001
        return False


class WalkDAODriverTest(unittest.TestCase):
    """The DAO's writes as the real driver sees them. FakeWalkDAO stands in for
    it everywhere else, and it once accepted an update whose "$set" had been
    lost: pymongo refused every progress write of a live walk with "update
    only works with $ operators", and the walk never stored its result."""

    class _Collection(object):
        def __init__(self):
            self.calls = []

        def update_one(self, query, update, upsert=False):
            from pymongo.common import validate_ok_for_update
            validate_ok_for_update(update)
            self.calls.append((query, update, upsert))
            return type("Result", (), {"matched_count": 1})()

    class _Manager(object):
        def __init__(self, collection):
            self.collection = collection

        def getCollection(self, name):
            return self.collection

        def closeConnection(self):
            return True

    def test_both_writes_are_update_documents_and_only_filing_upserts(self):
        from src.common.DAO.AIWalkDAO import AIWalkDAO
        collection = self._Collection()
        dao = AIWalkDAO(dbManager=self._Manager(collection))
        dao.save_progress("J1", "network", {"status": "queued"})
        self.assertTrue(dao.update_existing("J1", "network", {"status": "running"}))
        (_, filed, filed_upsert), (_, update, update_upsert) = collection.calls
        self.assertTrue(filed_upsert)
        self.assertFalse(update_upsert, "the worker's write may never create a walk")
        self.assertEqual(update["$set"]["status"], "running")

    @unittest.skipUnless(_mongo_reachable(), "MongoDB not reachable")
    def test_against_mongodb_an_update_never_recreates_a_deleted_walk(self):
        from src.common.DAO.AIWalkDAO import AIWalkDAO
        dao, job = AIWalkDAO(), "test-walk-dao-%d" % os.getpid()
        collection = dao.dbManager.getCollection(dao.collectionName)
        try:
            self.assertFalse(dao.update_existing(job, "network", {"status": "running"}))
            self.assertIsNone(dao.find(job, "network"), "an update created a walk")
            dao.save_progress(job, "network", {"status": "queued", "percent": 0})
            self.assertTrue(dao.update_existing(job, "network", {"status": "running", "percent": 40}))
            doc = dao.find(job, "network")
            self.assertEqual((doc["status"], doc["percent"]), ("running", 40))
            self.assertIn("createdAt", doc)
            collection.delete_many({"jobID": job})             # the job is deleted
            self.assertFalse(dao.update_existing(job, "network", {"status": "done"}))
            self.assertIsNone(dao.find(job, "network"))
        finally:
            collection.delete_many({"jobID": job})
            dao.closeConnection()


class FakeQueueJob(object):
    def __init__(self, status):
        self.status = status


class FakeQueue(object):
    def __init__(self):
        self.jobs, self.filed, self.taken = {}, [], []

    def fetch_job(self, job_id):
        return self.jobs.get(job_id)

    def enqueue(self, fn, args, job_id="", timeout=600):
        from src.common.PySiQ import JobStatus
        self.filed.append((fn, args, job_id, timeout))
        self.jobs[job_id] = FakeQueueJob(JobStatus.QUEUED)

    def get_result(self, job_id, remove=True):
        self.taken.append(job_id)
        self.jobs.pop(job_id, None)

    def count_active(self, prefix=""):
        from src.common.PySiQ import JobStatus
        return sum(1 for job_id, job in self.jobs.items()
                   if job_id.startswith(prefix) and job.status in (JobStatus.QUEUED, JobStatus.STARTED))


class _Request(object):
    def __init__(self, form=None, cookies=None):
        self.form, self.cookies = form or {}, cookies or {}


class RouteTest(unittest.TestCase):
    def setUp(self):
        import src.servlets.AIInterpretServlet as servlet
        self.servlet = servlet
        FakeWalkDAO.store = {}
        self.consent, self.read_only, self.pathways = True, False, None
        test = self

        class _Job(object):
            def getAIConsent(self):
                return test.consent

            def getReadOnly(self):
                return test.read_only

            def getUserID(self):
                return "owner"

            def getMatchedPathways(self):
                return test.pathways

            def getOrganism(self):
                return "tst"

        class _Sessions(object):
            def isValidUser(self, *args):
                return True

        self.saved = {name: getattr(servlet, name) for name in (
            "AIWalkDAO", "_requireJobAccess", "_requireLLMCredentials", "UserSessionManager",
            "AI_INTERPRETATION_ENABLED")}
        self.saved_card = servlet.card_mod.job_card
        servlet.AIWalkDAO = FakeWalkDAO
        servlet._requireJobAccess = lambda jobID, userID: _Job()
        servlet._requireLLMCredentials = lambda: None
        servlet.UserSessionManager = _Sessions
        servlet.AI_INTERPRETATION_ENABLED = True
        servlet.card_mod.job_card = lambda job: {"axis_kind": "time", "perturbation": "p"}
        self.queue = FakeQueue()

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(self.servlet, name, value)
        self.servlet.card_mod.job_card = self.saved_card

    def _response(self):
        from src.paintomicsserver import Response
        return Response()

    def start(self, user=None, **form):
        cookies = {"userID": user} if user else {}
        return self.servlet.aiWalkStart(_Request(dict(form), cookies), self._response(), self.queue).content

    def status(self, **form):
        return self.servlet.aiWalkStatus(_Request(dict(form)), self._response(), self.queue).content

    def _on_an_organism_with_no_graph(self):
        """The server's data directory holds only what customSpeciesInstaller.py
        wrote before it wrote KGML, and the organism's database no OmniPath."""
        data_dir = _no_graph_data_dir()
        self.addCleanup(shutil.rmtree, data_dir, True)
        service_mod = self.servlet.walk_service
        saved = (service_mod.KEGG_DATA_DIR, service_mod.mongo_for)

        def restore():
            service_mod.KEGG_DATA_DIR, service_mod.mongo_for = saved
        self.addCleanup(restore)
        service_mod.KEGG_DATA_DIR = data_dir
        service_mod.mongo_for = lambda organism: {"omnipath_network": _OmniPathCollection()}

    def interpret_status(self, **form):
        return self.servlet.aiInterpretStatus(_Request(dict(form)), self._response(), self.queue).content

    def initiate(self, **form):
        return self.servlet.aiInterpretInitiate(_Request(dict(form)), self._response(), self.queue).content

    def test_no_walk_is_filed_on_an_organism_with_no_graph(self):
        """Step 2 files one the moment a job lands: a queue slot and a gateway
        call on every job, on all five annotation species, to fail every time."""
        self._on_an_organism_with_no_graph()
        saved_dao = self.servlet.AIInterpretDAO

        class _Chats(object):
            def clear_chat(self, job_id):
                pass

            def closeConnection(self):
                pass
        self.servlet.AIInterpretDAO = _Chats
        try:
            for out in (self.initiate(jobID="J1"), self.start(jobID="J1", scope="network"),
                        self.start(jobID="J1", scope="pathway:tst00010"),
                        self.start(jobID="J1", scope="network", restart="true")):
                self.assertEqual(self.queue.filed, [], "a walk that cannot run took a queue slot")
                self.assertTrue(out["success"])
                self.assertEqual(out["status"], "unavailable")
                self.assertIn("AI walk is not available", out["detail"])
        finally:
            self.servlet.AIInterpretDAO = saved_dao
        self.assertEqual(FakeWalkDAO.store, {}, "a walk document was stored for a walk that was never filed")

    def test_the_status_of_an_organism_with_no_graph_offers_no_retry(self):
        """"error" and "not_started" both put a button on the page; "unavailable"
        is the status the page draws without one. A walk stored as failed before
        this answer existed reads the same."""
        self._on_an_organism_with_no_graph()
        for stored in (None, {"status": "error", "detail": "None of this job's features is on the organism's graph"}):
            if stored:
                FakeWalkDAO().save_progress("J1", "network", stored)
            for out in (self.interpret_status(jobID="J1"), self.status(jobID="J1", scope="network")):
                self.assertEqual(out["status"], "unavailable")
                self.assertIn("AI walk is not available", out["detail"])
                self.assertNotIn("card", out, "the design card is the form that starts a walk")

    def test_only_an_organism_with_no_graph_source_at_all_is_told_so(self):
        """Any one source is a graph, and a fault is not a verdict: the message
        says the organism has no graph installed, so it has to be true."""
        self._on_an_organism_with_no_graph()
        service_mod = self.servlet.walk_service
        org_dir = os.path.join(service_mod.KEGG_DATA_DIR, "current", "tst")
        said = lambda: self.interpret_status(jobID="J1")["status"]
        self.assertEqual(said(), "unavailable")
        os.makedirs(os.path.join(org_dir, "kgml"))
        self.assertEqual(said(), "unavailable", "a kgml directory with no map in it draws nothing")
        open(os.path.join(org_dir, "kgml", "tst00010.kgml"), "w").close()
        self.assertEqual(said(), "not_started")
        os.remove(os.path.join(org_dir, "kgml", "tst00010.kgml"))
        os.makedirs(os.path.join(org_dir, "reactome"))
        open(os.path.join(org_dir, "reactome", "R-TST-1.graph.json"), "w").close()
        self.assertEqual(said(), "not_started")
        os.remove(os.path.join(org_dir, "reactome", "R-TST-1.graph.json"))
        self.assertEqual(said(), "unavailable")
        service_mod.mongo_for = lambda organism: {"omnipath_network": _OmniPathCollection([{"_id": 1}])}
        self.assertEqual(said(), "not_started")

        class Down(object):
            def __getitem__(self, name):
                raise OSError("Mongo is not answering")
        service_mod.mongo_for = lambda organism: Down()
        self.assertEqual(said(), "not_started", "Mongo not answering read as an organism with no graph")
        service_mod.KEGG_DATA_DIR = os.path.join(service_mod.KEGG_DATA_DIR, "not-installed-here")
        self.assertEqual(said(), "not_started", "no install to judge read as an organism with no graph")

    def test_a_species_with_a_graph_files_and_reports_as_before(self):
        data_dir = fx.make_data_dir()
        self.addCleanup(shutil.rmtree, data_dir, True)
        service_mod = self.servlet.walk_service
        saved = service_mod.KEGG_DATA_DIR
        self.addCleanup(setattr, service_mod, "KEGG_DATA_DIR", saved)
        service_mod.KEGG_DATA_DIR = data_dir
        self.assertEqual(self.interpret_status(jobID="J1")["status"], "not_started")
        self.assertEqual(self.start(jobID="J1", scope="network")["status"], "queued")
        self.assertEqual(len(self.queue.filed), 1)
        FakeWalkDAO().save_progress("J1", "network", {"status": "error", "detail": "the walk's own failure"})
        self.queue.jobs.clear()
        out = self.interpret_status(jobID="J1")
        self.assertEqual((out["status"], out["detail"]), ("error", "the walk's own failure"))

    def test_a_bad_scope_is_refused_before_anything_is_filed(self):
        out = self.start(jobID="J1", scope="pathway:../../etc")
        self.assertFalse(out["success"])
        self.assertIn("scope", out["message"])
        self.assertEqual(self.queue.filed, [])

    def test_no_consent_no_walk(self):
        self.consent = False
        out = self.start(jobID="J1", scope="network")
        self.assertFalse(out["success"])
        self.assertIn("AI interpretation was not enabled", out["message"])
        self.assertEqual(self.queue.filed, [])

    def test_a_second_click_never_files_a_second_walk(self):
        first = self.start(jobID="J1", scope="pathway:mmu04068", card=json.dumps({"axis": "0h · 24h"}))
        self.assertEqual(first["status"], "queued")
        fn, args, job_id, _timeout = self.queue.filed[0]
        self.assertIs(fn, self.servlet.walk_service.run_job)
        self.assertEqual(args, ("J1", "pathway:mmu04068", {"axis": "0h · 24h"}, "model"))
        self.assertEqual(job_id, self.servlet.walk_service.queue_id("J1", "pathway:mmu04068"))
        self.assertEqual(self.start(jobID="J1", scope="pathway:mmu04068")["status"], "already_running")
        self.assertEqual(len(self.queue.filed), 1)

    def test_a_finished_walk_is_kept_unless_restarted(self):
        FakeWalkDAO().save_progress("J1", "network", {"status": "done", "viewJSON": "{}"})
        self.assertEqual(self.start(jobID="J1", scope="network")["status"], "already_finished")
        self.assertEqual(self.queue.filed, [])
        self.assertEqual(self.start(jobID="J1", scope="network", restart="true")["status"], "queued")
        self.assertEqual(len(self.queue.filed), 1)

    def test_a_read_only_viewer_cannot_replace_or_steer_a_walk(self):
        self.read_only = True
        FakeWalkDAO().save_progress("J1", "network", {"status": "done", "viewJSON": "{\"chain\": [1]}"})
        out = self.start(user="viewer", jobID="J1", scope="network", restart="true")
        self.assertFalse(out["success"])
        self.assertIn("read-only", out["message"])
        out = self.start(user="viewer", jobID="J1", scope="pathway:mmu04068", card=json.dumps({"axis": "x"}))
        self.assertFalse(out["success"])
        self.assertEqual(self.queue.filed, [])
        self.assertEqual(FakeWalkDAO.store[("J1", "network")]["viewJSON"], "{\"chain\": [1]}",
                         "a viewer's request wiped the owner's walk")
        self.assertEqual(self.start(user="viewer", jobID="J1", scope="pathway:mmu04068")["status"], "queued",
                         "a first walk on the owner's own design is not a rewrite")
        self.assertEqual(self.start(user="owner", jobID="J1", scope="network", restart="true")["status"], "queued")

    def test_a_pathway_the_job_never_matched_is_refused_before_the_queue(self):
        self.pathways = {"mmu04068": object()}
        out = self.start(jobID="J1", scope="pathway:mmu99999")
        self.assertFalse(out["success"])
        self.assertIn("mmu99999", out["message"])
        self.assertEqual(self.queue.filed, [])
        self.assertEqual(self.start(jobID="J1", scope="pathway:mmu04068")["status"], "queued")
        self.assertEqual(self.start(jobID="J1", scope="network")["status"], "queued")

    def test_walks_are_capped_per_job_and_across_the_server(self):
        from src.common.PySiQ import JobStatus
        self.assertEqual(self.start(jobID="J1", scope="network")["status"], "queued")
        self.assertEqual(self.start(jobID="J1", scope="pathway:mmu04068")["status"], "queued")
        out = self.start(jobID="J1", scope="pathway:mmu04010")
        self.assertFalse(out["success"])
        self.assertIn("already has 2 walks", out["message"])
        self.assertEqual(len(self.queue.filed), 2)
        self.queue.jobs.clear()
        saved = self.servlet.AI_WALK_MAX_ACTIVE
        self.servlet.AI_WALK_MAX_ACTIVE = 2
        try:
            for other in ("J2", "J3"):
                self.queue.jobs[self.servlet.walk_service.queue_id(other, "network")] = FakeQueueJob(JobStatus.STARTED)
            self.queue.jobs["J4"] = FakeQueueJob(JobStatus.STARTED)      # an analysis, not a walk
            out = self.start(jobID="J1", scope="pathway:mmu04010")
            self.assertFalse(out["success"])
            self.assertIn("free worker", out["message"])
            self.assertNotIn(("J1", "pathway:mmu04010"), FakeWalkDAO.store, "a refused walk left a queued document")
        finally:
            self.servlet.AI_WALK_MAX_ACTIVE = saved
        self.assertGreaterEqual(self.servlet.AI_WALK_MAX_ACTIVE, 1)

    def test_the_queue_counts_only_live_jobs_under_a_prefix(self):
        from src.common.PySiQ import Queue, JobStatus
        queue = Queue()
        queue.enqueue(fn=len, args=([],), job_id="walk_A_network")
        queue.enqueue(fn=len, args=([],), job_id="walk_A_pathway_mmu04068")
        queue.enqueue(fn=len, args=([],), job_id="A")
        self.assertEqual(queue.count_active("walk_A_"), 2)
        self.assertEqual(queue.count_active("walk_B_"), 0)
        self.assertEqual(queue.count_active("walk_"), 2)
        queue.fetch_job("walk_A_network").status = JobStatus.FINISHED
        self.assertEqual(queue.count_active("walk_"), 1)

    def test_status_before_a_walk_offers_the_card(self):
        out = self.status(jobID="J1", scope="pathway:mmu04068")
        self.assertTrue(out["success"])
        self.assertEqual(out["status"], "not_started")
        self.assertEqual(out["card"]["axis_kind"], "time")

    def test_status_carries_the_live_chain_then_the_view(self):
        dao = FakeWalkDAO()
        dao.save_progress("J1", "network", {"status": "running", "stage": "walk", "percent": 30,
                                            "liveJSON": json.dumps({"chain": [{"n": 1}]})})
        out = self.status(jobID="J1", scope="network")
        self.assertEqual(out["live"]["chain"], [{"n": 1}])
        self.assertNotIn("walk", out)
        dao.save_progress("J1", "network", {"status": "done", "liveJSON": None,
                                            "viewJSON": json.dumps({"chain": [{"n": 1}, {"n": 2}]})})
        from src.common.PySiQ import JobStatus
        queue_id = self.servlet.walk_service.queue_id("J1", "network")
        self.queue.jobs[queue_id] = FakeQueueJob(JobStatus.FINISHED)
        out = self.status(jobID="J1", scope="network")
        self.assertEqual(len(out["walk"]["chain"]), 2)
        self.assertNotIn("live", out)
        self.assertEqual(self.queue.taken, [queue_id], "a finished walk's queue entry was left behind")

    def test_a_pathway_view_stored_before_the_advisory_rule_shows_its_text(self):
        # Stored at seal time with check 1 alone failing and rendered false
        # (job 7O521E0Y0y's hsa05219 walk): the route reads it with today's
        # rule, so it shows without a re-walk. The network walk still blocks.
        gates = {name: {"pass": True} for name in self.servlet.walk_service.GATES}
        gates["artifact"] = {"pass": False, "untestable": True, "why": "could not be tested on this data"}
        for scope, tag, shown in (("pathway:hsa05219", "KEGG:hsa05219", True), ("network", "network", False)):
            FakeWalkDAO().save_progress("J1", scope, {"status": "done", "viewJSON": json.dumps(
                {"scope": tag, "chain": [], "checks": {"gates": gates, "rendered": False}})})
            walk = self.status(jobID="J1", scope=scope)["walk"]
            self.assertIs(walk["checks"]["rendered"], shown, scope)
            self.assertIs(walk["checks"]["gates"]["artifact"].get("advisory", False), shown, scope)
        # a leg through a currency metabolite still hides a pathway walk, even
        # one stored with the advisory mark before that half kept blocking
        gates["artifact"] = {"pass": False, "untestable": True, "currency_legs": 1, "advisory": True,
                             "why": "1 leg(s) run through a currency metabolite"}
        FakeWalkDAO().save_progress("J1", "pathway:hsa05219", {"status": "done", "viewJSON": json.dumps(
            {"scope": "KEGG:hsa05219", "chain": [], "checks": {"gates": gates, "rendered": True}})})
        walk = self.status(jobID="J1", scope="pathway:hsa05219")["walk"]
        self.assertFalse(walk["checks"]["rendered"])
        self.assertNotIn("advisory", walk["checks"]["gates"]["artifact"])

    def test_a_summary_sealed_with_the_narrators_brief_is_read_without_it(self):
        # 7O521E0Y0y's hsa05219 walk, sealed 2026-10-28: the summary was the
        # Narrator's planning. It is read without it; the document is not rewritten.
        brief = ("Then TP53 (−1.58) and back through MDM2, CDKN2A, CDK4, CDKN1A. The kept statements are about "
                 "CDKN1A down and CDKN2A/MDM2 unchanged.")
        paragraphs = [{"from_statement": 1, "legs": [1], "text": "CDKN1A fell (−1.20) [e1]."}]
        # Sealed as narrate() returns it, from an answer with a planning field.
        stored = {"scope": "KEGG:hsa05219", "chain": [],
                  "results": narrated({"plan": "I must write 1 fact paragraph.", "title": "Results",
                                       "summary": brief, "paragraphs": paragraphs})}
        FakeWalkDAO().save_progress("J1", "pathway:hsa05219", {"status": "done", "viewJSON": json.dumps(stored)})
        walk = self.status(jobID="J1", scope="pathway:hsa05219")["walk"]
        self.assertEqual(walk["results"], {"title": "Results", "summary": "", "paragraphs": paragraphs})
        self.assertEqual(json.loads(FakeWalkDAO.store[("J1", "pathway:hsa05219")]["viewJSON"])["results"]["summary"],
                         brief, "the stored document was rewritten")
        # ...and so does the chat, which reads the stored network walk.
        text = service.stored_walk_text({"status": "done", "viewJSON": json.dumps(dict(stored, scope="network"))})
        self.assertNotIn("kept statements", text)
        self.assertNotIn("I must write", text)
        self.assertIn("CDKN1A fell (−1.20) [e1].", text)

    def test_the_status_route_carries_a_dropped_sections_draft_without_the_brief(self):
        # The Walk column reads the draft from here; it is pruned as the
        # checked section is.
        brief = "Then TP53 (−1.58) and back through MDM2. The kept statements are about CDKN1A down."
        draft = {"title": "Results", "summary": brief,
                 "paragraphs": [{"from_statement": 1, "legs": [1], "text": "CDKN1A fell (−1.20)."}]}
        FakeWalkDAO().save_progress("J1", "pathway:hsa05146", {"status": "done", "viewJSON": json.dumps(
            {"scope": "KEGG:hsa05146", "chain": [], "results": None, "results_draft": draft,
             "checks": {"results": ["statement 2 is not covered"]}})})
        walk = self.status(jobID="J1", scope="pathway:hsa05146")["walk"]
        self.assertIsNone(walk["results"])
        self.assertEqual(walk["results_draft"], dict(draft, summary=""))

    def test_rewrite_recheck_confirms_cache_miss_citation_via_paper_agent(self):
        import asyncio
        from unittest import mock
        from src.classes.AIInterpret.walker import literature

        data_dir = fx.make_data_dir()
        self.addCleanup(shutil.rmtree, data_dir, True)
        net = net_mod.build_network("tst", data_dir)
        graph = net.filter_pathway("KEGG:tst00001")
        ov = ov_mod.overlay_job(graph, fx.make_job())
        walker = policies.greedy(Walker(graph, ov, "KEGG:tst00001", params_for("pathway")))
        leg = walker.record()["chain"][0]
        node = leg["to"]
        label = walker.label(node)
        omic = ov.layers[node][0]["omic"]
        store = literature.LiteratureStore()
        passage = "%s directly promotes transcription of downstream targets in mouse pre-B cells." % label
        ref, _ = store.add({"pmid": "12345678", "title": "%s regulation" % label, "abstract": passage})
        store.full["12345678"] = [("abstract", passage)]
        store.stopped.set()  # simulates Stage 4 having finished

        class _Client(object):
            def complete_json(self, messages, name, *args, **kwargs):
                if name == "rewrite":
                    return {"statements": [{"n": 1, "claim": "%s activates targets" % label,
                                            "prose": "%s moves; %s activates targets [1]." % (label, label),
                                            "cites": [[label, omic]], "legs": [1],
                                            "grounded_in": [{"leg": 1, "db": "KEGG"}],
                                            "beyond": [{"claim": "%s activates targets" % label,
                                                        "paper": 1, "hypothesis": False}],
                                            "papers": [1]}]}
                if name == "citation_check":
                    return {"supported": True, "section": "abstract", "quote": passage,
                            "note": "supported", "beyond_passage": False}
                raise AssertionError(name)

        class _PubMed(object):
            def fetch_papers(self, pmids):
                return []

        stmt = {"n": 1, "claim": "old", "prose": "%s moves." % label, "cites": [[label, omic]],
                "legs": [1], "grounded_in": [{"leg": 1, "db": "KEGG"}], "beyond": [], "papers": [1]}
        if not ov.layers[node][0]["relevant"]:
            stmt["prose"] += " (not relevant)"

        # Also test that calling inside a running event loop works via _run_async fallback
        async def run_inside_loop():
            return service._rewrite_and_recheck(
                _Client(), "card", "chain", [dict(stmt)], {1: {"direction": "fix"}},
                walker, store, {ref}, pubmed=_PubMed(), client_for_papers=_Client())

        failing_stmt = dict(stmt)
        problems = service._rewrite_and_recheck(
            _Client(), "card", "chain", [failing_stmt], {1: {"direction": "fix"}},
            walker, store, {ref}, pubmed=_PubMed(), client_for_papers=_Client())
        self.assertEqual(problems[1], [])
        self.assertEqual(len(failing_stmt["evidence"]), 1)
        self.assertEqual(failing_stmt["evidence"][0]["quote"], passage)

        # Fresh cache-miss check from inside an active asyncio event loop
        store.verdicts.clear()
        with mock.patch.object(literature, "check_citation", wraps=literature.check_citation) as wrapped:
            problems_loop = asyncio.run(run_inside_loop())
        self.assertEqual(problems_loop[1], [])
        self.assertEqual(wrapped.call_count, 1)


    def test_a_walk_that_stopped_writing_progress_is_marked_interrupted(self):
        FakeWalkDAO().save_progress("J1", "network", {"status": "running", "stage": "writer"})
        FakeWalkDAO.store[("J1", "network")]["updatedAt"] = datetime.utcnow() - timedelta(minutes=11)
        out = self.status(jobID="J1", scope="network")
        self.assertEqual(out["status"], "error")
        self.assertIn("interrupted", out["detail"])


if __name__ == "__main__":
    unittest.main()
