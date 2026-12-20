"""The Agentic Graph Walk as a server job.

The command line and the queued job share one pipeline, ``run``: the graph and
the job overlay, the design card, the walk, the Writer, the sense check and
the Narrator, sealed into one record. The queued job (``run_job``) stores its
progress, the chain as it grows, and finally a browser-sized view of the record
where /ai_walk_status reads them. The chat's walk tool reads the same view, or
walks a few steps from a gene the user names with no model at all
(``quick_walk``).
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import os
import random
import re
import threading
import time

from src.conf.serverconf import (AI_LLM_PROVIDER, AI_PROVIDERS, KEGG_DATA_DIR, MONGODB_HOST,
                                 MONGODB_PORT)
from src.classes.AIInterpret.llm_client import MIN_CALL_SECONDS
from src.classes.AIInterpret.walker import anchor as anchor_mod
from src.classes.AIInterpret.walker import card as card_mod
from src.classes.AIInterpret.walker import direction as direction_mod
from src.classes.AIInterpret.walker import heat as heat_mod
from src.classes.AIInterpret.walker import literature
from src.classes.AIInterpret.walker import null as null_mod
from src.classes.AIInterpret.walker import tiers
from src.classes.AIInterpret.walker import narrate as narrate_mod
from src.classes.AIInterpret.walker import network as net_mod
from src.classes.AIInterpret.walker import overlay as ov_mod
from src.classes.AIInterpret.walker import policies
from src.classes.AIInterpret.walker import record as record_mod
from src.classes.AIInterpret.walker import sense as sense_mod
from src.classes.AIInterpret.walker import verify
from src.classes.AIInterpret.walker.walk import Walker, params_for

logger = logging.getLogger(__name__)

# "network", or "pathway:" and an id as the Step 4 view names it (KEGG
# mmu04068, Reactome R-MMU-9614085). Anything else never reaches the queue.
SCOPE_RE = re.compile(r"^(?:network|pathway:[A-Za-z0-9][A-Za-z0-9_.\-]{0,63})$")
CARD_FIELDS = ("perturbation", "value", "axis", "baseline", "relevant", "system")
CARD_LIST_FIELDS = ("perturbed_genes",)
CARD_ENUM_FIELDS = {"perturbation_direction": ("up", "down", "unknown")}
CARD_FIELD_MAX = 300
QUICK_STEPS = (3, 12)
SEEN_SHOWN = 30

STAGE_PERCENT = {"network": 5, "card": 10, "walk": 15, "writer": 60, "sense": 80, "narrate": 90}
# A model walk's time budget is parallel.PLANS[...]["run_seconds"]: the
# walkers, the Writers and their paper agents, the sense check and the
# Narrator together, and the transport's retry deadline.
# Seconds the sense check and the Narrator need after the Writers stop.
SENSE_MIN_SECONDS = 70
NARRATE_MIN_SECONDS = 45
# The Narrator's reserve grows with the kept statements (narrate_reserve):
# room for a draft and one repair, each about 15 s plus 2.5 s a statement.
# Narrator calls on the 29 Oct 2026 survey (DeepSeek-V4-Flash, CSIC gateway)
# took 13.6-41 s for 6-24 statements: 41 s for a 17-statement draft
# (1WytoKdgT4), 34 s and 32 s for a 15-statement draft and repair
# (u36I21KMxV). A flat 45 s left a 17-statement walk 26 s after its draft, no
# repair, and the section failed on "2569 words; between 800 and 2550"; on
# sG3755d52w the sense stage ran to 50 s before the deadline and the draft's
# one call timed out at 66 s. Three of the round's four failing walks lost
# their Results to the clock. Three statements keep today's 45 s, seventeen
# get 115 s; the cap is two calls of the largest section seen with a margin,
# past which the sense check would be left nothing in the network's 600 s.
NARRATE_BASE_SECONDS = 30
NARRATE_SECONDS_PER_STATEMENT = 5
NARRATE_MAX_SECONDS = 130
# Between the sense stage's deadline and the Narrator's gate: a call cut off
# at its budget returns a little after it (the connect precedes the read
# timer), and with no margin that little skipped the Narrator.
STAGE_SLACK_SECONDS = 5
# The sense stage is entered when its own deadline is at least this far off.
# 20 s is what the old gate ("SENSE_MIN_SECONDS left in the run", 70 s, with
# a flat 45 s Narrator and 5 s slack after it) left the stage on its own. A
# literal, so retuning the Narrator or the slack does not move this gate.
SENSE_OWN_MIN_SECONDS = 20
# The least a Results section must say per kept statement when the scope's
# own floor would ask for more than the statements hold.
WORDS_PER_STATEMENT = 50
# The most it may say per kept statement when the scope's own ceiling holds
# fewer: one paragraph per statement, quoting its values, legs and papers, and
# the one-sentence bridges between them. Two STATegra 5-omics walks of
# 2026-10-26 kept 21 and 17 statements; the Narrator wrote 2,481 and 2,215
# words, and the 2,000-word ceiling dropped each whole section.
WORDS_PER_STATEMENT_MAX = 150
# checks["results"] when there was no time for a Results section; the page
# tells this apart from a section that failed its checks by "time budget".
RESULTS_OUT_OF_TIME = "no Results section: the time budget was spent"
# ... and when the Narrator's call failed with time left: rate-limited on
# every retry, or no answer at all. The page reads a reason that starts
# "no Results section: " and tells the three apart by the rest.
RESULTS_RATE_LIMITED = "no Results section: the AI service was rate-limiting the Narrator's requests"
RESULTS_NO_ANSWER = "no Results section: the AI service did not answer the Narrator"

HEARTBEAT_SECONDS = 60
# Seconds the direction check needs after the Writers stop (three short
# calls per regulator a statement cites; usually none or a few).
DIRECTION_MIN_SECONDS = 30
# Permutations of the structure null. Fifty on every graph: with twenty the
# smallest attainable p is 1/21, right at the threshold.
NULL_K = 50
GATES = ("artifact", "title", "direction", "context", "anchor")
# Check 1 (not a graph artifact) hides the text only on the network walk. On
# a pathway walk it is advisory: shown, never hiding anything. The user
# opened a map PaintOmics' enrichment test already flagged (Bladder cancer,
# p = 0.018 on job 7O521E0Y0y), and with few relevant genes the check has
# nothing to measure: hsa05219's 4 relevant genes touch no other relevant
# gene (untestable), and on the STATegra FoxO map it withheld every run, real
# ones included (docs/dev/tellme-five-checks.md). It runs the scripted
# walker, not the AI text; the four text checks still decide. D6.1 (3 of 3
# real runs rendered, 18 of 20 permuted withheld) was measured on the network
# walk, which keeps the blocking rule, so that measurement still describes it.
# Only the null's half is advisory: a leg through a currency metabolite (ATP,
# water, NAD; artifact_gate's currency_legs) is a definite artifact, not a
# low-power statistic, and hides a pathway walk's text as it always did.
ADVISORY_ON_PATHWAY = ("artifact",)
# Told to a job on an organism with nothing to draw a graph from. The five species
# AdminTools/customSpeciesInstaller.py put on paintomics.org by 2026-11-06 (nben,
# thaz, tobl, paxi, vsub) were like that, and were told their identifiers "did not
# map"; the installer now writes their KGML, and --rebuild-maps writes it for a
# species installed before. The check reads the organism's files and never the
# job, and a KEGG-built species whose kgml directory came up empty reads the same
# as those five, so these words may not say how the species was added, nor that
# this job's genes mapped: a job whose genes mapped nothing, or that has none,
# reads them too.
NO_GRAPH_MESSAGE = ("This organism has no pathway interaction graph installed, so the AI walk is not available "
                    "for it. That comes from the organism, not from your identifiers. Pathway enrichment and "
                    "the pathway maps are not affected.")


def narrate_reserve(n_statements):
    """Seconds a model walk keeps for the Narrator of a Results section
    retelling ``n_statements``: room for a draft and one repair (the timings
    above NARRATE_BASE_SECONDS), never under NARRATE_MIN_SECONDS nor over
    NARRATE_MAX_SECONDS. Every stage before the Narrator ends this far before
    the run's deadline."""
    need = NARRATE_BASE_SECONDS + NARRATE_SECONDS_PER_STATEMENT * max(0, int(n_statements))
    return min(NARRATE_MAX_SECONDS, max(NARRATE_MIN_SECONDS, need))


def repair_min_seconds(n_statements):
    """Seconds that must be left after the draft for the Narrator's repair
    to be asked: one call's share of the reserve, never more than
    NARRATE_MIN_SECONDS. The reserve is two calls, so a flat 45 s made its
    repair half unreachable for a small section: a 3-statement draft of
    ~20 s left 25 s, refused. Not more than 45 s for a large one either: a
    repair refused is a section lost, one tried and cut costs only time no
    later stage uses, and 15-17-statement calls answered in 32-41 s."""
    return min(NARRATE_MIN_SECONDS, narrate_reserve(n_statements) / 2.0)


def advisory_gates(tag, gates):
    """The gates that inform without hiding the text on a walk of ``tag``
    (the sealed record's scope: "network", or a pathway tag such as
    "KEGG:hsa05219"): check 1 on a pathway walk, unless it ran a leg through
    a currency metabolite. The one place that decides; the seal, renders(),
    apply_render_rule() and the client's ``advisory`` flag all follow it."""
    if not tag or tag == "network":
        return ()
    return tuple(name for name in ADVISORY_ON_PATHWAY if not ((gates or {}).get(name) or {}).get("currency_legs"))


def renders(tag, gates):
    """Whether a walk's text is shown by default: every gate passed, an
    advisory one (advisory_gates) aside. A gate the record does not carry
    (sealed before that gate existed) has nothing to say, as the client reads
    it; at seal time every gate is present."""
    skip = advisory_gates(tag, gates)
    return all(bool((gates.get(name) or {"pass": True}).get("pass")) for name in GATES if name not in skip)


def seal_render(tag, gates):
    """At seal (run(), harness.regate): the advisory gates marked
    ``advisory: true`` in place, and whether the text renders."""
    for name in advisory_gates(tag, gates):
        gates[name]["advisory"] = True
    return renders(tag, gates)


def _marked(gate, advisory):
    """``gate`` carrying ``advisory: true`` exactly when ``advisory``; a copy
    when that changes it, so a view never edits the record it came from."""
    if not isinstance(gate, dict) or bool(gate.get("advisory")) == advisory:
        return gate
    gate = dict(gate)
    if advisory:
        gate["advisory"] = True
    else:
        gate.pop("advisory", None)
    return gate


def apply_render_rule(v):
    """The rule above on a view, in place: the advisory gates marked
    ``advisory: true`` (and a stale mark dropped from any other) and
    ``checks.rendered`` recomputed. view() calls it, and so does the status
    route on a viewJSON stored before the rule, so a pathway walk held back
    only by check 1's null shows without a re-walk. A view without gates
    keeps its flag: a walk sealed before them has nothing to withhold.
    Returns ``v``."""
    checks = (v or {}).get("checks")
    gates = (checks or {}).get("gates")
    if not isinstance(gates, dict) or not gates:
        return v
    advisory = advisory_gates(v.get("scope"), gates)
    checks["gates"] = {name: _marked(gate, name in advisory) for name, gate in gates.items()}
    checks["rendered"] = renders(v.get("scope"), checks["gates"])
    return v


def prune_stored_results(v):
    """A stored view's Results as the routes and the chat read it, in place:
    the summary and title without the Narrator's brief
    (verify.drop_meta_sentences). 5 of the 19 summaries sealed before the
    check echo the brief; the stored document is not rewritten. A title this
    empties stays "", which the page shows as "Results". No view holds a
    ``plan``: narrate() drops it from every answer. The draft of a section
    that failed its checks (results_draft) is read the same way. Returns
    ``v``."""
    for key in ("results", "results_draft"):
        section = v.get(key) if isinstance(v, dict) else None
        if isinstance(section, dict):
            verify.drop_meta_sentences(section)
    return v


# A tag the page draws as a chip ([e3], [2]): no word a reader reads, and
# none verify_results counts.
_TAG_RE = re.compile(r"\[[^\]]*\]")
# A leg tag with the whitespace before it, for one that loses every leg.
_SPACED_LEGS_RE = re.compile(r"(\s?)" + verify.LEG_LIST_RE.pattern)
# How the checks' objections name a paragraph: "paragraph 3", "link paragraph
# 3", numbered from 1 over the section's paragraph list (verify_results).
_PARAGRAPH_RE = re.compile(r"\b(link )?paragraph (\d+)\b")


def _legs_on_chain(text, chain_length):
    """``text`` with each [eN] tag holding only the legs on the chain; a tag
    left with none goes, with the space before it. A tag whose legs are all
    on the chain is left as written."""
    def one(match):
        tokens = re.split(r"\s*,\s*", match.group(2))
        legs = [int(token.lstrip("e")) for token in tokens if 1 <= int(token.lstrip("e")) <= chain_length]
        if len(legs) == len(tokens):
            return match.group(0)
        return "%s[%s]" % (match.group(1), ", ".join("e%d" % n for n in legs)) if legs else ""
    return _SPACED_LEGS_RE.sub(one, str(text or ""))


def results_draft(rec):
    """The Results section the checks dropped (checks["results_dropped"]) as
    the page shows it, under a note naming what the checks found: its title,
    summary and paragraphs (each only its text, statement and legs), without
    a paragraph that says nothing once its tags are gone, and a title or
    summary that says nothing emptied (verify.is_placeholder). None when the
    section passed, when none was dropped, or when no paragraph is left.

    Its legs are the ones on the chain: the Narrator's ``legs`` and [eN] tags
    were never cleared ("paragraph 2 tags leg e9, not on the chain"), and the
    page draws each as a button to its leg. ``problems`` is checks["results"]
    with each paragraph named by its place among the paragraphs shown, and
    one the page does not show named as such: the checks number them over the
    section as it was dropped, "..." paragraphs included.

    On job 7O521E0Y0y's hsa05146 walk (sealed 2026-10-29) six statements were
    kept and the Narrator twice answered with "..." paragraphs: the section
    failed on five uncovered statements and its 5 words, and the page said
    "the statements below stand alone" above a closed list, with nothing to
    read. No check cleared this text, so the page shows it marked as such,
    and the chat (stored_walk_text) is told only that it is there and its
    summary, and answers from the statements."""
    if rec.get("results"):
        return None
    dropped = (rec.get("checks") or {}).get("results_dropped")
    if not isinstance(dropped, dict):
        return None
    chain_length = len((rec.get("walk") or {}).get("chain") or [])
    paragraphs, shown_as = [], {}
    for i, p in enumerate(dropped.get("paragraphs") or [], 1):
        if not isinstance(p, dict):
            continue
        text = _legs_on_chain(p.get("text"), chain_length)
        if verify.is_placeholder(_TAG_RE.sub("", text)):
            continue
        legs = p.get("legs") if isinstance(p.get("legs"), (list, tuple)) else []
        legs = [n for n in (verify.leg_number(leg) for leg in legs)
                if isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= chain_length]
        shown_as[i] = len(paragraphs) + 1
        paragraphs.append({"text": text, "from_statement": p.get("from_statement"), "legs": legs})
    if not paragraphs:
        return None

    def renumbered(match):
        n = shown_as.get(int(match.group(2)))
        if n is None:
            return "an empty %sparagraph, not shown," % (match.group(1) or "")
        return "%sparagraph %d" % (match.group(1) or "", n)

    draft = {key: "" if verify.is_placeholder(dropped.get(key)) else str(dropped[key]) for key in ("title", "summary")}
    draft["summary"] = _legs_on_chain(draft["summary"], chain_length)
    draft["paragraphs"] = paragraphs
    draft["problems"] = [_PARAGRAPH_RE.sub(renumbered, str(problem))
                         for problem in (rec.get("checks") or {}).get("results") or []]
    verify.drop_meta_sentences(draft)
    return draft

_MONGO = {"client": None}
_MONGO_LOCK = threading.Lock()


class WalkError(ValueError):
    """A refusal the user can act on: an unknown pathway, a bad scope, a gone job."""


class WalkCancelled(WalkError):
    """The walk's document is gone (its job was deleted): stop, store nothing."""


def check_scope(scope):
    scope = str(scope or "").strip()
    if not SCOPE_RE.match(scope):
        raise WalkError('A walk scope is "network" or "pathway:<id>"; %r is neither.' % scope[:80])
    return scope


def queue_id(job_id, scope):
    """The queue's job id for one walk, so a second click finds the first run."""
    return "walk_%s_%s" % (job_id, re.sub(r"[^A-Za-z0-9]+", "_", scope))


def clean_card(raw):
    """The design card fields a user edited before the walk: a dict of the five
    free-text fields, each trimmed to CARD_FIELD_MAX characters; None when
    nothing usable was sent. Accepts a dict or its JSON text."""
    if isinstance(raw, str):
        if not raw.strip():
            return None
        try:
            raw = json.loads(raw)
        except ValueError:
            raise WalkError("The design card was not readable JSON.")
    if not isinstance(raw, dict):
        return None
    card = {}
    for key in CARD_FIELDS:
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            card[key] = value.strip()[:CARD_FIELD_MAX]
    for key in CARD_LIST_FIELDS:
        value = raw.get(key)
        if isinstance(value, (list, tuple, str)) and value:
            card[key] = [str(g).strip()[:40] for g in card_mod.normalise_genes(value)][:8]
    for key, allowed in CARD_ENUM_FIELDS.items():
        value = raw.get(key)
        if isinstance(value, str) and value.strip().lower() in allowed:
            card[key] = value.strip().lower()
    return card or None


def mongo_for(organism):
    """The organism's database, through one client per process: every walk and
    every chat walk used to open a MongoClient of its own and never close it."""
    try:
        with _MONGO_LOCK:
            if _MONGO["client"] is None:
                from pymongo import MongoClient
                _MONGO["client"] = MongoClient(MONGODB_HOST, MONGODB_PORT, serverSelectionTimeoutMS=2000)
        return _MONGO["client"][organism + "-paintomics"]
    except Exception as exc:                                          # noqa: BLE001
        logger.warning("[walker] no Mongo for OmniPath: %s", exc)
        return None


def resolve_scope(network, scope):
    """'network', or 'pathway:<id>' -> the tag the network carries for that id."""
    if scope == "network":
        return "network"
    wanted = scope.split(":", 1)[-1]
    tags = set()
    for edge in network.edges.values():
        tags.update(edge["tags"])
    for db in ("KEGG", "Reactome", "OmniPath"):
        if "%s:%s" % (db, wanted) in tags:
            return "%s:%s" % (db, wanted)
    raise WalkError("Pathway %s draws no interactions a walk can follow (only KEGG, Reactome and "
                    "OmniPath pathways carry edges; MapMan bins do not)." % wanted)


def no_graph_reason(organism, data_dir=None, use_mongo=True):
    """What to tell a job on an organism with nothing to draw a graph from, or
    None for an organism a walk can run on (see net_mod.has_graph_source)."""
    if net_mod.has_graph_source(organism, data_dir or KEGG_DATA_DIR, mongo_for if use_mongo else None):
        return None
    return NO_GRAPH_MESSAGE


def org_dir_for(job, data_dir=None):
    return os.path.join(data_dir or KEGG_DATA_DIR, "current", job.getOrganism())


def build(job, scope, data_dir=None, use_mongo=True, card=None, aliases=None):
    """(network, graph, overlay, tag, anchor, dist): the organism network, the
    walk's graph, the job overlay on it, and -- when ``card`` names a perturbed
    gene the organism knows -- the anchor with its known targets added to the
    graph for this run and every node's distance from it."""
    organism = job.getOrganism()
    data_dir = data_dir or KEGG_DATA_DIR
    t0 = time.time()
    network = net_mod.load_or_build(organism, data_dir, mongo_for(organism) if use_mongo else None)
    tag = resolve_scope(network, scope)
    graph = network if tag == "network" else network.filter_pathway(tag)
    anchor, dist = None, None
    if card:
        org_dir = os.path.join(data_dir, "current", organism)
        aliases = aliases if aliases is not None else anchor_mod.alias_map(org_dir)
        anchor = anchor_mod.resolve_anchor(card, network, org_dir, aliases)
        if anchor is not None:
            anchor_mod.add_anchor_edges(graph, network, anchor, anchor_mod.load_tf_targets(org_dir), aliases)
            dist = anchor_mod.distances(network, anchor["node"]) if anchor["in_graph"] else {}
    ov = ov_mod.overlay_job(graph, job)
    if tag == "network":
        ov_mod.apply_degree_cap(ov, 99)
    logger.info("[walker] graph %s: %d nodes, %d edges, N=%d, K=%d%s in %.1fs", tag, len(graph.nodes),
                len(graph.edges), ov.N, ov.K,
                ", anchored on %s (%d target edges)" % (anchor["gene"], anchor.get("edges_added", 0)) if anchor else "",
                time.time() - t0)
    return network, graph, ov, tag, anchor, dist


def llm_client():
    from src.classes.AIInterpret.llm_client import LLMClient
    return LLMClient(AI_PROVIDERS[AI_LLM_PROVIDER], AI_LLM_PROVIDER)


REWRITE_SCHEMA = {
    "type": "object",
    "properties": {"statements": {"type": "array", "items": {"type": "object"}}},
    "required": ["statements"], "additionalProperties": True,
}


def rewrite_once(client, card_text, chain, failing, verdicts, budget_seconds=None):
    """One rewrite of the statements the sense check objected to."""
    objections = []
    for s in failing:
        v = verdicts.get(s["n"], {})
        objections.append({"n": s["n"], "claim": s.get("claim"), "prose": s.get("prose"), "cites": s.get("cites"),
                           "legs": s.get("legs"), "grounded_in": s.get("grounded_in"), "beyond": s.get("beyond"),
                           "papers": s.get("papers"),
                           "objections": {k: val.get("note") for k, val in v.items() if not val.get("ok")}})
    prompt = ("Rewrite each statement so that every objection is answered, keeping the same n, cites, legs, "
              "grounded_in, beyond and papers unless an objection requires a change. Return {\"statements\": [...]} "
              "with the full objects.\n\nDESIGN CARD\n%s\n\nCHAIN\n%s\n\nSTATEMENTS WITH OBJECTIONS\n%s"
              % (card_text, chain, json.dumps(objections, ensure_ascii=False, indent=1)))
    try:
        out = client.complete_json([{"role": "system", "content": "You revise interpretation statements to answer specific objections."},
                                    {"role": "user", "content": prompt}], "rewrite", REWRITE_SCHEMA,
                                   lambda text: None, max_tokens=max(2500, 700 * len(failing) + 500), temperature=0.2,
                                   budget_seconds=budget_seconds)
    except Exception:                                                 # noqa: BLE001
        return {}
    if not isinstance(out, dict):
        return {}
    rewritten = {}
    for stmt in out.get("statements") or []:
        if not isinstance(stmt, dict) or "n" not in stmt:
            continue
        try:
            rewritten[int(stmt["n"])] = stmt
        except (TypeError, ValueError):
            continue
    return rewritten


def design_card(job, labels, policy, client=None, override=None, aliases=None):
    """The card the walk reads: the user's edits when they made any, else one
    model call for a model walk, else the deterministic card. The axis kind,
    the unlabeled omics and the organism always come from the data, never from
    a model; the perturbed genes are kept only when the organism knows them."""
    conditions = []
    try:
        conditions = list(job.conditionNames or [])
    except (AttributeError, TypeError):
        pass
    design_text = card_mod.design_text_of(job)
    if override:
        card = card_mod.deterministic_card(design_text, conditions, labels, aliases)
        card.update(override)
        card["perturbed_genes"] = card_mod.normalise_genes(card.get("perturbed_genes"), aliases)
        card["source"] = "user"
    elif policy == "model" and client is not None:
        card = card_mod.model_card(client, design_text, conditions, labels, aliases=aliases)
    else:
        card = card_mod.deterministic_card(design_text, conditions, labels, aliases)
    card["axis_kind"] = card_mod.axis_kind(labels, design_text)
    # Read once here, from the design text and the card, for every stage that
    # asks about a perturbation (the sense check's timing question).
    card["perturbation_stated"] = card_mod.perturbation_stated(card, design_text)
    # The omics whose file carried no header: the walker may make no timing
    # claim on them until the user confirms the columns.
    card["unlabeled"] = sorted(name for name, l in labels.items() if l is None)
    # The omics whose values are p-values or q-values, read from the column
    # headers: they carry no direction (walk_card_text says so to every agent).
    card["value_kind"] = card_mod.job_value_kinds(job)
    card["organism"] = card_mod.organism_word(job.getOrganism())
    return card


def walk_card_text(card):
    """The card as the walker, the Writer, the checks and the Narrator read it,
    with what the axis allows (trajectories only on an ordered axis) and, when
    some values are p-values or q-values, that they carry no direction."""
    kind = card.get("axis_kind", "groups")
    allowed = {"time": "time points in order; timing words are allowed",
               "ordered": "ordered values (doses or concentrations); say higher or lower, not earlier or later",
               "groups": "conditions with no order; compare them by name, never as a trajectory",
               "unlabeled": "no labels; make no timing or order claim"}[kind]
    text = card_mod.card_text(card) + "\n%-13s %s" % ("axis kind", allowed)
    significance = card_mod.value_kind_text(card.get("value_kind"))
    if significance:
        text += "\n%-13s %s" % ("value kind", significance)
    return text


def _pct(stage, walker=None):
    if stage == "walk" and walker is not None and walker.plan:
        planned = max(1, walker.plan["steps"])
        used = planned - max(0, walker.budget["steps"])
        return STAGE_PERCENT["walk"] + int(45 * min(1.0, used / planned))
    return STAGE_PERCENT.get(stage, 0)


def run(job, job_id, scope, policy="greedy", data_dir=None, writer=True, use_mongo=True,
        progress=None, card_override=None, cancelled=None, permutation=None):
    """The whole pipeline. Returns (record, network, graph, tag).

    ``permutation`` (an integer seed) runs the pipeline on the job with its
    measurements moved among the measured nodes of the walked graph -- the
    null of check 1, used by the offline harness only.

    ``progress(stage, percent, detail, walker)`` is called at every stage and
    after every walker turn; it must not raise into the walk.
    ``cancelled()`` says the walk is no longer wanted: the walker is stopped
    at its next turn and WalkCancelled is raised before the next stage, so a
    deleted job stops spending the gateway and PubMed."""
    def halt_if_cancelled():
        if cancelled is not None and cancelled():
            raise WalkCancelled("The walk for job %s was cancelled." % job_id)

    def on_turn(w):
        if cancelled is not None and cancelled() and not w.done:
            # Every walker tool refuses once the walk is sealed, so the model
            # loop ends within a turn or two instead of running its budget.
            w.stop("", "cancelled: the job was deleted")
            return
        report("walk", "Walking: %s" % w.counts_line(), w)
    def report(stage, detail, walker=None):
        if progress is None:
            return
        try:
            progress(stage, _pct(stage, walker), detail, walker)
        except Exception:                                             # noqa: BLE001
            logger.warning("[walker] progress callback failed", exc_info=True)

    # Before the design card: on a model walk that is a call to the gateway,
    # with the user's design in it, for a walk that cannot happen.
    reason = no_graph_reason(job.getOrganism(), data_dir, use_mongo)
    if reason:
        raise WalkError(reason)
    timings = {}
    checks = {"gates": {}}
    client = llm_client() if policy == "model" else None
    t0 = time.time()
    report("card", "Reading the experiment design")
    org_dir = org_dir_for(job, data_dir)
    aliases = anchor_mod.alias_map(org_dir)
    card = design_card(job, card_mod.labels_by_omic(job), policy, client, card_override, aliases)
    timings["card"] = round(time.time() - t0, 1)
    halt_if_cancelled()
    t0 = time.time()
    report("network", "Reading the network and laying the job's values over it")
    network, graph, ov, tag, anchor, dist = build(job, scope, data_dir, use_mongo, card, aliases)
    if permutation is not None:
        ov = null_mod.permute_flags(graph, ov, random.Random(permutation))
        checks["permutation"] = permutation
    anchor_mod.infer_anchor_direction(anchor, ov)
    timings["build"] = round(time.time() - t0, 1)
    checks["anchor"] = anchor
    # A walk seeds on relevant measured nodes. Without one it cannot start,
    # and "no seed candidate ... Start it again" sent people to retry a job
    # whose data could never seed (2026-10: 22 of 28 failed walks).
    if tag != "network" and not ov.K:
        raise WalkError("No feature of this job in pathway %s is %s, so a walk of it has no seed. Walk the "
                        "network, or a pathway that holds relevant features.%s"
                        % (tag.split(":", 1)[-1], "marked relevant" if ov.N else "measured",
                           card_mod.relevance_hint(card.get("value_kind")) if ov.N else ""))
    # Two causes, one message: job Q5APyBNMH3 (Neisseria gonorrhoeae, ngo,
    # 2026-10-28) was told its identifiers did not map, yet NGO_0500 and
    # NGO_1374 had mapped to KEGG genes; those genes are on no ngo KGML map
    # and in no gene2pathway.list row, so no graph holds them as nodes.
    if not ov.N:
        raise WalkError("None of this job's features is on the organism's graph, so the walk has nowhere to "
                        "start: either their identifiers did not map onto the organism's genes or compounds, "
                        "or the genes they map to are on no KEGG, Reactome or OmniPath pathway with drawn "
                        "interactions (common for bacterial genes outside every pathway map).")
    if not ov.K:
        raise WalkError("None of the %d features of this job on the graph is marked relevant, so the walk has "
                        "no seed. In Step 1, mark relevant features (a Relevant features file per omic) whose "
                        "identifiers map onto the organism's genes or compounds, and run the job again.%s"
                        % (ov.N, card_mod.relevance_hint(card.get("value_kind"))))
    params = params_for("network" if tag == "network" else "pathway")
    # A seed is also a relevant node with a measured neighbour that is neither a
    # hub nor a currency metabolite. Without one the planner, made to call a
    # tool every turn, spent all its turns on refused plans to reach the same
    # "no seed candidate".
    if not any(row["candidate"] for row in heat_mod.scan_graph(graph, ov, params["sep"], params["candidates"])):
        raise WalkError("None of the %d relevant features of this job on the graph has a measured neighbour "
                        "(hubs and currency metabolites aside), so the walk has no seed. A walk starts from "
                        "relevant genes or metabolites that connect to other measured features." % ov.K)
    halt_if_cancelled()
    card_text = walk_card_text(card)
    walker = Walker(graph, ov, tag, params)
    walker.dist, walker.anchor = dist, anchor
    statements, dropped, results, papers = [], [], None, {}
    t0 = time.time()
    model_used = "none (scripted %s policy)" % policy
    if policy == "model":
        walker, statements, dropped, results, papers = _model_walk(
            walker, tag, card, card_text, client, writer, report, halt_if_cancelled, cancelled, timings, checks,
            org_dir=org_dir)
        model_used = AI_PROVIDERS[AI_LLM_PROVIDER]["model"]
    else:
        walker.on_turn = on_turn
        report("walk", "Scanning the graph for seeds", walker)
        if policy == "random":
            policies.random_walk(walker)
        else:
            policies.greedy(walker)
        walker.on_turn = None
        timings["walk"] = round(time.time() - t0, 1)
        halt_if_cancelled()
    anchor_mod.label_segments(walker, dist or {})
    gates = checks["gates"]
    if "artifact" not in gates:
        t0 = time.time()
        gates["artifact"] = artifact_gate(walker)
        timings["null"] = round(time.time() - t0, 1)
    gates["anchor"] = anchor_mod.anchor_gate(anchor, walker, ov, dist or {}, network=network)
    for name in GATES:
        gates.setdefault(name, {"pass": True, "not_applicable": True, "why": "no statements were written"})
    checks["rendered"] = seal_render(tag, gates)
    if papers:
        papers = record_mod.renumber_citations(statements, dropped, results, papers,
                                               draft=checks.get("results_dropped"),
                                               problems=checks.get("results"))
        attach_evidence(statements, papers)
    rec = record_mod.seal(job_id, tag, graph, ov, walker, card, statements, dropped, results, papers,
                          model_used, timings, checks)
    # Labels for the plan's seeds and the nodes seen but not walked: the record's
    # node table holds only the chain, and a seed the walk never reached would
    # otherwise show as its id.
    rec["labels"] = {node_id: walker.label(node_id) for node_id in
                     list((walker.plan or {}).get("seeds") or []) + [r["id"] for r in rec["walk"]["seen"][:60]]}
    return rec, network, graph, tag


def artifact_gate(walker):
    """Check 1 at request time: the structure null on the walk's own graph and
    parameters, and no leg through a currency metabolite."""
    gate = null_mod.structure_null(walker.network, walker.overlay, walker.params, walker, k=NULL_K)
    currency = sum(1 for leg in walker.chain if leg.kind == "step"
                   and (tiers.is_currency(leg.src) or tiers.is_currency(leg.dst)))
    gate["currency_legs"] = currency
    if currency:
        gate["pass"] = False
        # Appended to the null's own reason: this line used to replace it,
        # leaving a walk that failed both halves with "; 1 leg(s) ..." alone.
        gate["why"] += ("; " if gate["why"] else "") + "%d leg(s) run through a currency metabolite" % currency
    return gate


def _model_walk(walker, tag, card, card_text, client, writer, report, halt_if_cancelled, cancelled, timings,
                checks, org_dir=None):
    """The model walk (walker/parallel.py), then the checks and the Narrator,
    inside the scope's time budget. Returns (walker, statements, dropped,
    results, papers)."""
    from src.classes.AIInterpret.agent import set_run_deadline
    from src.classes.AIInterpret.pubmed_client import PubMedClient
    from src.classes.AIInterpret.walker import parallel
    from src.classes.AIInterpret.walker import writer as writer_mod

    plan = parallel.plan_for(tag)
    started = time.time()
    run_deadline = started + plan["run_seconds"]
    # Bounds the transport's retries: without it a gateway outage retries every
    # call for its full budget. Armed before run_pipeline, whose tasks copy it.
    set_run_deadline(run_deadline)
    walker.params.update({"max_seeds": plan["max_seeds"], "steps_per_seed": plan["seed_steps"][0],
                          "ceiling": plan["max_seeds"] * plan["seed_steps"][1]})
    statements, dropped, papers = [], [], {}
    gates = checks["gates"]
    anchor = walker.anchor
    card_ctx = {"organism": card.get("organism"), "system": card.get("system")}
    pubmed = PubMedClient()

    def preview(merged):
        report("walk", "Walking: %s" % merged.counts_line(), merged)

    async def pipeline():
        report("walk", "Scanning the graph for seeds", walker)
        merged = await parallel.walk_in_parallel(walker, card_text, plan, started + plan["walk_seconds"],
                                                 cancelled, preview)
        timings["walk"] = round(time.time() - started, 1)
        if not merged.chain:
            # A gateway that failed, or a walk whose time budget went before its
            # first step, is not a walk that found nothing: stored as done, the
            # empty walk was final -- no Retry, and initiate answered
            # already_finished for ever.
            raise WalkError("The AI service failed before the walk took a step (%s). Start it again."
                            % (merged.loop_error or merged.stop_reason or "the time budget was spent"))
        halt_if_cancelled()
        t0 = time.time()
        report("walk", "Checking the walk against permuted data", merged)
        gates["artifact"] = artifact_gate(merged)
        timings["null"] = round(time.time() - t0, 1)
        if not (writer and merged.chain):
            return merged, None
        report("writer", "Writing statements and reading every cited paper", merged)
        t0 = time.time()
        # No statement exists yet: the Narrator's reserve is set for the
        # statements this walk's Writers are expected to keep
        # (parallel.expected_statements). Not the cap: on a pathway walk,
        # which keeps about six statements, 130 s against 70 s could end the
        # Writers a minute early for a reserve the Narrator never needs.
        # Writers that keep more than expected grow the reserve the later
        # stages count from the kept statements: 21 kept against 18 expected
        # is 130 s against 120 s, 10 s taken first from the direction
        # check's window (its deadline is reached first), then from the
        # sense stage's, never from the Narrator.
        writer_deadline = min(time.time() + plan["writer_seconds"],
                              run_deadline - SENSE_MIN_SECONDS - DIRECTION_MIN_SECONDS
                              - narrate_reserve(parallel.expected_statements(merged, plan)))
        written = await parallel.write_in_parallel(
            merged, card_text, pubmed, client, plan, writer_deadline, cancelled,
            lambda detail: report("writer", detail, merged), card_ctx=card_ctx, org_dir=org_dir)
        timings["writer"] = round(time.time() - t0, 1)
        return merged, written

    walker, written = parallel.run_pipeline(pipeline())
    halt_if_cancelled()
    if written is None:
        return walker, statements, dropped, None, papers
    statements, dropped, store, contexts = written
    if not statements and contexts and all(c.loop_error for c in contexts):
        raise WalkError("The AI service failed while writing the statements (%s). Start the walk again."
                        % contexts[0].loop_error)
    papers = {ref: {"pmid": p.get("pmid"), "title": p.get("title"), "year": p.get("year"),
                    "journal": p.get("journal"), "context": p.get("context")} for ref, p in store.papers.items()}
    checks["writer_trace"] = [entry for c in contexts for entry in c.trace]
    checks["paper_agent"] = {"checked": store.checks, "trace": store.trace}
    checks["parts"] = [list(c.legs) for c in contexts]
    chain = writer_mod.chain_text(walker)
    read = set()
    for c in contexts:
        read |= c.read
    chain_record = walker.record()["chain"]
    # A leg whose ends move against the drawn arrow supports no mechanism: the
    # statement that rests on it is an association whatever the edge says.
    discordant = {leg["n"] for leg in chain_record
                  if leg["kind"] == "step" and null_mod.leg_concordance(leg, walker.overlay) is False}
    checks["discordant_legs"] = sorted(discordant)
    for s in statements:
        s["tier"] = tiers.statement_tier(s, chain_record, discordant)
        s["discordant_legs"] = sorted(n for n in (s.get("legs") or []) if n in discordant)
    results = None
    # The stage is entered only when its own deadline leaves time for a call:
    # the sense check's and the Narrator's time is not the direction check's.
    direction_deadline = run_deadline - SENSE_MIN_SECONDS - narrate_reserve(len(statements))
    if statements and not _due(direction_deadline):
        report("sense", "Checking the direction of every regulator the statements lean on", walker)
        t0 = time.time()
        try:
            _direction_pass(client, card_text, chain, statements, dropped, walker, store, read, checks,
                            deadline=direction_deadline, pubmed=pubmed, client_for_papers=client)
        except Exception:                                             # noqa: BLE001
            logger.warning("[walker] the direction check failed", exc_info=True)
            gates["direction"] = {"pass": True, "not_applicable": True, "why": "the direction check could not run"}
        timings["direction"] = round(time.time() - t0, 1)
    elif statements:
        gates["direction"] = {"pass": True, "not_applicable": True, "why": "skipped: the time budget was spent"}
    gates["context"] = context_gate(statements, store.papers)
    halt_if_cancelled()
    # Counted after the direction check, which only drops statements: the
    # sense check drops, never adds, so this reserve covers the Narrator's.
    # The gate asks SENSE_OWN_MIN_SECONDS before the stage's own deadline: a
    # small walk is gated as it was, a large one that much earlier.
    sense_deadline = run_deadline - narrate_reserve(len(statements)) - STAGE_SLACK_SECONDS
    if statements and sense_deadline - time.time() >= SENSE_OWN_MIN_SECONDS:
        report("sense", "Checking each statement against the design and the values", walker)
        t0 = time.time()
        try:
            _sense_pass(client, card_text, chain, statements, dropped, walker, store, read, checks,
                        deadline=sense_deadline, card=card, pubmed=pubmed, client_for_papers=client)
        except Exception:                                             # noqa: BLE001
            # A malformed model answer drops this stage, not the walk: the
            # statements it rewrote are set aside, the rest stay as the Writers
            # and the paper agents passed them.
            logger.warning("[walker] the sense check failed", exc_info=True)
            checks["sense"] = "failed"
            for s in [s for s in statements if s.get("rewritten")]:
                statements.remove(s)
                dropped.append({"n": s["n"], "claim": s.get("claim"), "prose": s.get("prose"),
                                "why": "the sense check's rewrite could not be read", "by": "sense check"})
        timings["sense"] = round(time.time() - t0, 1)
    elif statements:
        checks["sense"] = "skipped: the time budget was spent"
    if checks.get("paper_agent") is not None:
        checks["paper_agent"]["checked"] = store.checks
    halt_if_cancelled()
    scope_name = "The whole network" if tag == "network" else walker.network.pathway_name(tag)
    # Entered on a call's worth whatever the section's size: a draft that
    # passes needs no repair, and a stage skipped is a section lost.
    if statements and run_deadline - time.time() >= NARRATE_MIN_SECONDS:
        report("narrate", "Writing the Results section", walker)
        t0 = time.time()
        try:
            results = _narrate(client, card_text, chain, statements, dropped, walker, papers, tag, checks,
                               plan["words"], run_deadline, anchor=anchor, card=card, scope_name=scope_name)
        except Exception:                                             # noqa: BLE001
            logger.warning("[walker] the Narrator's answer could not be checked", exc_info=True)
            checks["results"] = ["the Narrator's answer could not be read"]
            results = None
        timings["narrate"] = round(time.time() - t0, 1)
    elif statements:
        checks["results"] = [RESULTS_OUT_OF_TIME]
    if results is None:
        gates.setdefault("title", {"pass": True, "not_applicable": True, "why": "no Results section to check"})
    timings["total"] = round(time.time() - started, 1)
    return walker, statements, dropped, results, papers


def direction_gate(statements, dropped):
    """Check 3 over the kept statements' direction verdicts, with the
    statements the check dropped counted."""
    kept = {int(s["n"]): s["direction"] for s in statements if s.get("direction")}
    return direction_mod.gate(kept, sum(1 for d in dropped if d.get("by") == "direction check"))


def context_gate(statements, papers):
    """Check 4 summarised over the kept statements: every citation's paper has
    a confirmed passage, and every out-of-context paper is named as such in
    the sentence that cites it (the Verifier objected to any that was not)."""
    if not statements:
        return {"pass": True, "not_applicable": True, "cited": 0, "why": "no statements were written"}
    cited = in_context = qualified = unqualified = unconfirmed = 0
    for stmt in statements:
        confirmed = {item.get("ref") for item in stmt.get("evidence") or []}
        for ref in verify.statement_refs(stmt):
            sentence = " ".join(verify.citing_sentences(stmt, ref))
            cited += 1
            if ref not in confirmed:
                unconfirmed += 1
            paper = papers.get(ref) or {}
            match = (paper.get("context") or {}).get("match") or {}
            if "other" not in (match.get("organism"), match.get("system")):
                in_context += 1
            elif verify.context_named(sentence, paper.get("context")):
                qualified += 1
            else:
                unqualified += 1
    gate = {"pass": unqualified == 0 and unconfirmed == 0, "not_applicable": False, "cited": cited,
            "in_context": in_context, "qualified": qualified, "unqualified_other": unqualified,
            "unconfirmed": unconfirmed, "why": ""}
    if not gate["pass"]:
        parts = []
        if unqualified:
            parts.append("%d citation(s) lean on a paper from another organism or system without saying so" % unqualified)
        if unconfirmed:
            parts.append("%d citation(s) have no passage a paper agent confirmed" % unconfirmed)
        gate["why"] = "; ".join(parts)
    return gate


def attach_evidence(statements, papers):
    """Each cited paper carries the passages the paper agents found in it, with
    the claim each supports and the statement that makes it."""
    for ref, paper in papers.items():
        seen, evidence = set(), []
        for stmt in statements:
            for item in stmt.get("evidence") or []:
                key = (item.get("claim"), item.get("quote"))
                if item.get("ref") == ref and key not in seen:
                    seen.add(key)
                    evidence.append({"claim": item.get("claim"), "quote": item.get("quote"),
                                     "section": item.get("section"), "full_text": item.get("full_text"),
                                     "statement": stmt.get("n")})
        paper["evidence"] = evidence


def _due(deadline):
    """True when `deadline` leaves too little time for a model call; the
    call is then not made rather than sent with a budget it cannot meet."""
    return deadline is not None and deadline - time.time() < MIN_CALL_SECONDS


def _left(deadline):
    """Seconds until `deadline`, or None when there is none. Ask only once
    _due is False: complete() reads a budget of 0 as no budget at all."""
    return None if deadline is None else deadline - time.time()


def _run_async(coro):
    """Run ``coro`` on a fresh event loop, using a worker thread if called
    from inside an already-running event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(asyncio.run, coro).result()


def _check_rewrite_citation(store, client_for_papers, pubmed, ref, claim, deadline, sentence):
    """Run a single paper-agent check for a rewritten statement whose
    citation missed the LiteratureStore cache."""
    async def _ask():
        return await literature.check_citation(
            store, client_for_papers, pubmed, ref, claim, asyncio.Semaphore(1), deadline,
            sentence=sentence, stop_event=threading.Event())

    try:
        return _run_async(_ask())
    except Exception:                                                 # noqa: BLE001
        logger.warning("[walker] rewrite citation re-check for [%s] failed", ref, exc_info=True)
        return None


def _rewrite_and_recheck(client, card_text, chain, failing, notes, walker, store, read, deadline=None,
                         pubmed=None, client_for_papers=None):
    """One rewrite of the failing statements, re-verified by code and with
    every citation checked against the paper agents' verdicts. ``notes`` is
    {n: {field: note}}; returns {n: [problems]} for the rewritten statements.
    The rewrite gives up by ``deadline``."""
    verdicts = {n: {field: {"ok": False, "note": note} for field, note in fields.items()}
                for n, fields in notes.items()}
    rewritten = {} if _due(deadline) else rewrite_once(client, card_text, chain, failing, verdicts,
                                                       budget_seconds=_left(deadline))
    for s in failing:
        new = rewritten.get(s["n"])
        if new:
            for key in ("claim", "prose", "cites", "legs", "grounded_in", "beyond", "papers"):
                if key in new:
                    s[key] = new[key]
            s["rewritten"] = True
    problems = {s["n"]: verify.verify_statement(s, walker, store.papers, read, names_genes=False) for s in failing}
    for s in failing:
        # A rewrite may not bring in a citation no paper agent confirmed.
        evidence = []
        for ref, claim in verify.citation_pairs(s):
            sentence = " ".join(verify.citing_sentences(s, ref))
            verdict = store.verdict(ref, claim, sentence) or store.verdict(ref, claim)
            if (verdict is None and client_for_papers is not None and pubmed is not None
                    and hasattr(store, "full_text") and not _due(deadline)):
                verdict = _check_rewrite_citation(store, client_for_papers, pubmed, ref, claim, deadline, sentence)
            if verdict and verdict.get("supported"):
                evidence.append({"ref": ref, "claim": claim, "quote": verdict["quote"],
                                 "section": verdict["section"], "full_text": verdict.get("full_text")})
            else:
                problems[s["n"]].append("the rewrite cites [%d] for a claim no paper agent confirmed" % ref)
        s["evidence"] = evidence
        chain_record = walker.record()["chain"]
        discordant = {leg["n"] for leg in chain_record
                      if leg["kind"] == "step" and null_mod.leg_concordance(leg, walker.overlay) is False}
        s["tier"] = tiers.statement_tier(s, chain_record, discordant)
        s["discordant_legs"] = sorted(n for n in (s.get("legs") or []) if n in discordant)
    return problems


def _direction_pass(client, card_text, chain, statements, dropped, walker, store, read, checks, deadline=None,
                    pubmed=None, client_for_papers=None):
    """Check 3 on the kept statements: objections go back to the Writer once,
    then the statement drops. Fills checks["gates"]["direction"]."""
    verdicts, objections = direction_mod.direction_check(client, statements, walker, deadline=deadline)
    for s in statements:
        s["direction"] = verdicts.get(s["n"])
    failing = [s for s in statements if objections.get(s["n"])]
    if failing:
        # Each regulator that objected, with its own objections, before the
        # re-check's verdicts replace the first ones.
        objected = {}
        for s in failing:
            genes = objected[s["n"]] = {}
            for v in verdicts.get(s["n"], []):
                if not v.get("consistent", True) or v.get("insensitive"):
                    genes.setdefault(v.get("gene"), []).extend(v.get("objections") or [])
        problems = _rewrite_and_recheck(client, card_text, chain, failing,
                                        {s["n"]: {"direction": "; ".join(objections[s["n"]])} for s in failing},
                                        walker, store, read, deadline=deadline,
                                        pubmed=pubmed, client_for_papers=client_for_papers)
        again, again_objections = direction_mod.direction_check(client, failing, walker, deadline=deadline)
        _refresh_direction(failing, again, verdicts)
        for s in failing:
            # A statement sent back keeps a regulator's objection until the
            # re-check answers for that regulator: one left unanswered (no
            # time, or no answer from the AI service) has not cleared it.
            unanswered = {}
            for v in again.get(s["n"], []):
                if v.get("unchecked") and v.get("gene") in objected[s["n"]]:
                    unanswered.setdefault(v.get("gene"), v["unchecked"])
            stands = [o for gene in unanswered for o in objected[s["n"]][gene]] + [
                "%s was not checked again: %s" % (gene, why) for gene, why in unanswered.items()]
            if problems[s["n"]] or again_objections.get(s["n"]) or stands:
                statements.remove(s)
                dropped.append({"n": s["n"], "claim": s.get("claim"), "prose": s.get("prose"),
                                "why": "; ".join(problems[s["n"]] + again_objections.get(s["n"], []) + stands),
                                "by": "direction check"})
    # The gate judges what the reader will see: a contradiction that was
    # dropped is the check working, not the check failing.
    checks["gates"]["direction"] = direction_gate(statements, dropped)


def _refresh_direction(failing, again, verdicts):
    """After a rewrite, a statement's verdict is the rewrite's, and none when
    the rewrite no longer cites a panel gene: the old failing verdict would
    otherwise fail the gate for a statement that no longer makes the claim."""
    for s in failing:
        s["direction"] = again.get(s["n"])
        if s["n"] in again:
            verdicts[s["n"]] = again[s["n"]]
        else:
            verdicts.pop(s["n"], None)


def _sense_pass(client, card_text, chain, statements, dropped, walker, store, read, checks, deadline=None,
                card=None, pubmed=None, client_for_papers=None):
    # Each call gives up by `deadline`: a rate-limited sense check that slept
    # through its retries used to take the time the Narrator was promised.
    verdicts = None if _due(deadline) else sense_mod.sense_check(client, card_text, statements, chain,
                                                                 budget_seconds=_left(deadline), card=card)
    if verdicts is None:
        for s in statements:
            s["sense"] = None
        checks["sense"] = "unavailable"
        return
    for s in statements:
        s["sense"] = verdicts.get(s["n"])
    failing = [s for s in statements if sense_mod.failed_fields(s.get("sense"))]
    if not failing:
        return
    problems = _rewrite_and_recheck(
        client, card_text, chain, failing,
        {s["n"]: {k: verdicts[s["n"]][k]["note"] for k in sense_mod.failed_fields(s["sense"])} for s in failing},
        walker, store, read, deadline=deadline, pubmed=pubmed, client_for_papers=client_for_papers)
    # Unasked, each failing statement keeps the verdict it failed and drops.
    again = {} if _due(deadline) else sense_mod.sense_check(client, card_text, failing, chain,
                                                            budget_seconds=_left(deadline), card=card) or {}
    for s in failing:
        s["sense"] = again.get(s["n"], s["sense"])
        if problems[s["n"]] or sense_mod.failed_fields(s.get("sense")):
            statements.remove(s)
            dropped.append({"n": s["n"], "claim": s.get("claim"), "prose": s.get("prose"),
                            "why": "; ".join(problems[s["n"]] + [
                                "%s: %s" % (k, s["sense"][k]["note"]) for k in sense_mod.failed_fields(s["sense"])]),
                            "by": "sense check"})


def _no_results_reason(exc):
    """checks["results"] for a Narrator whose call was not answered."""
    if isinstance(exc, narrate_mod.OutOfTime):
        return RESULTS_OUT_OF_TIME
    return RESULTS_RATE_LIMITED if getattr(exc, "rate_limited", False) else RESULTS_NO_ANSWER


def own_prose_paragraphs(statements, numbers):
    """A paragraph per statement in ``numbers``, in statement order: its own
    verified prose, tagged with it and the legs it rests on."""
    wanted = set(numbers)
    return [{"from_statement": int(s["n"]), "legs": list(s.get("legs") or []), "text": str(s.get("prose") or "")}
            for s in statements if int(s["n"]) in wanted]


def with_paragraphs(results, statements, added):
    """A copy of ``results`` with each statement paragraph of ``added`` placed
    after the last paragraph of an earlier statement (statement order), so a
    link paragraph leading into a later statement still leads into it."""
    order = {int(s["n"]): i for i, s in enumerate(statements)}

    def rank(paragraph):
        try:
            return order.get(int(paragraph.get("from_statement")))
        except (AttributeError, TypeError, ValueError):
            return None

    paragraphs = list(results.get("paragraphs") or [])
    for new in added:
        at = 0
        for i, paragraph in enumerate(paragraphs):
            here = rank(paragraph)
            if here is not None and here < order[new["from_statement"]]:
                at = i + 1
        paragraphs.insert(at, new)
    return dict(results, paragraphs=paragraphs)


def _narrate(client, card_text, chain, statements, dropped, walker, papers, tag, checks, words, deadline=None,
             anchor=None, card=None, scope_name="Results"):
    kind = "network" if tag == "network" else "pathway"
    # The word range follows the statements: a Results section retelling six
    # statements cannot honestly reach 800 words, one retelling twenty-one
    # cannot honestly stay under 2,000, and one dropped for its length left
    # the reader with nothing.
    words = (min(words[0], WORDS_PER_STATEMENT * len(statements)),
             max(words[1], WORDS_PER_STATEMENT_MAX * len(statements)))
    # Only the papers the kept statements cite, each with the claim a paper
    # agent confirmed in it: the Narrator retells statements, and a retrieved
    # paper no statement cites was never checked for the claim.
    confirmed = {}
    for s in statements:
        for item in s.get("evidence") or []:
            confirmed.setdefault(item["ref"], []).append(item["claim"])
    cited = {ref for s in statements for ref in verify.statement_refs(s)}
    papers_text = "\n".join("[%d] %s (%s) PMID %s%s" % (
        r, p.get("title"), p.get("year"), p.get("pmid"),
        "".join("\n    states: %s" % claim for claim in confirmed.get(r, [])))
        for r, p in sorted(papers.items()) if r in cited)
    title_gate = {"pass": True, "not_applicable": False, "verbs_found": [], "rewritten": False, "fallback": False,
                  "why": ""}

    def pruned(results, removed):
        """Every pruner a draft's sentences go through, in place: (what each
        removed, the meta sentences that went)."""
        counts = {"connectives_pruned": narrate_mod.prune_connectives(results)}
        counts["misquoted_sentences_dropped"] = verify.drop_unrecorded_sentences(results, walker, statements,
                                                                                 removed)
        counts["uncited_sentences_dropped"] = verify.drop_uncited_sentences(results, statements)
        counts["jargon_sentences_dropped"] = verify.drop_jargon_sentences(results)
        # The summary and title sentences in the brief's own words.
        meta = verify.drop_meta_sentences(results)
        counts["meta_sentences_dropped"] = len(meta)
        return counts, meta

    def covered_by_code(results, problems):
        """(results, problems, title problems) once each statement the only
        problems say is "not covered" has its own prose as its paragraph
        (own_prose_paragraphs), pruned as a draft's paragraphs are, and each
        paragraph they say comes from a statement that was not kept is
        removed, all recorded in checks["results_repaired"]; None when any
        other problem remains, or when the section still fails, and no other
        fault is mended here. A section under its fewest words beside them is
        let through too: the missing paragraphs are the words it lacks, and
        verify_results, run again, says whether they were enough. One over
        its most words is not: inserting prose can only lengthen it.

        A paragraph retelling a statement that was not kept retells what the
        checks threw out, and nothing a kept statement owes rests on it (only
        a kept statement's paragraph covers it). On job u36I21KMxV (human,
        adj.p.Value, network walk, 2026-10-29) the draft's one problem was
        "paragraph 28 comes from statement 15, which was not kept"; the repair
        came back with 22 and the 15-statement walk lost its Results.

        On job M3vf2UD7Ed (S. mutans network, 2026-10-29) draft and repair both
        failed on "statement 6 is not covered" alone and the 15-statement walk
        lost its Results. (STATegra 1dh162k57a, 10-28, had "statement 8 is not
        covered" beside a citation problem: still dropped.) On a re-run of
        vRmKBo4E60 (mmu00230, mouse Sirt1 RNA-seq and metabolomics, 10-29)
        six statements were kept and the section was dropped on statements 3
        and 4 not covered and "290 words; between 300 and 1200 are required":
        ten words short for want of the two paragraphs this inserts. The prose
        inserted is the statement's own verified text: the
        Verifier checked it, and the pruners and verify_results check it again
        here as they check the Narrator's."""
        mend = verify.mendable_by_code(problems)
        if mend is None or results is None:
            return None
        added = {"paragraphs": own_prose_paragraphs(statements, mend["uncovered"]), "summary": ""}
        counts, _meta = pruned(added, [])
        # A copy: the Narrator's draft is what checks["results_dropped"] keeps
        # when this does not clear the checks.
        gone = set(mend["not_kept"])
        remaining = [p for i, p in enumerate(results.get("paragraphs") or [], 1) if i not in gone]
        patched = with_paragraphs(dict(results, paragraphs=remaining), statements, added["paragraphs"])
        fixed = verify.verify_results(patched, statements, dropped, walker, kind, words)
        if fixed:
            logger.warning("[walker] mending the Results section in code did not clear the checks: %s", fixed[:5])
            return None
        keep({"counts": counts, "fallback": title_gate["fallback"]})
        checks["results_repaired"] = ([{"statement": n, "action": "inserted its own prose"} for n in mend["uncovered"]]
                                      + [{"paragraph": i, "action": "removed: its statement was not kept"}
                                         for i in sorted(gone)]
                                      + [{"problem": p, "action": "resolved by the inserted paragraphs"}
                                         for p in mend["short"]])
        return patched, fixed, tiers.title_outruns_body(patched, statements, walker, anchor, scope_name)

    def checked(results):
        """(problems, title problems, effects) for one draft, pruned in place.
        What the pruners counted and the title state reach checks and the gate
        only through keep(effects), and the repair notes only from the draft
        that needs the repair, so a repair that is not kept leaves none."""
        if results is None:
            return ["no results"], [], {}
        # Why the draft lost a sentence that carried its statement's citation:
        # the repair round is told, not only that the citation is gone.
        removed = []
        counts, meta = pruned(results, removed)
        # None written, only the brief's words or "...": the title code writes
        # when the Narrator's cannot stand (the title gate's fallback), and the
        # gate's record says so. Each draft decides it anew.
        fallback = False
        if verify.is_placeholder(results.get("title")):
            results["title"] = tiers.neutral_title(scope_name, card or {}, anchor)
            fallback = "neutral"
        title = tiers.title_outruns_body(results, statements, walker, anchor, scope_name)
        return (verify.verify_results(results, statements, dropped, walker, kind, words), title,
                {"counts": counts, "fallback": fallback,
                 "notes": removed + ([verify.meta_note(meta)] if meta else [])})

    def keep(effects):
        """A kept draft's pruning counts into checks, its title state into the gate."""
        for key, n in (effects.get("counts") or {}).items():
            if n:
                checks[key] = checks.get(key, 0) + n
        title_gate["fallback"] = effects.get("fallback", False)

    chain_record = walker.record()["chain"] if walker is not None else []
    narrate_kept = []
    for s in statements:
        item = dict(s)
        item["tier"] = s.get("tier") or (tiers.statement_tier(s, chain_record) if chain_record else "association")
        item["near_anchor"] = (tiers._near_anchor(s, walker, anchor)
                               if (walker is not None and anchor and hasattr(walker, "network")) else False)
        if walker is not None and hasattr(walker, "label"):
            item["_genes"] = sorted(walker.label(n) for n in tiers._statement_nodes(s, walker))
        narrate_kept.append(item)

    try:
        results = narrate_mod.narrate(client, card_text, narrate_kept, chain, papers_text, words,
                                      deadline=deadline, anchor=anchor)
    except (narrate_mod.OutOfTime, narrate_mod.Unanswered) as exc:
        # Not "no results": the page would say the section failed its checks.
        checks["results"] = [_no_results_reason(exc)]
        checks["gates"]["title"] = {"pass": True, "not_applicable": True, "why": "no Results section to check"}
        return None
    problems, title_problems, effects = checked(results)
    keep(effects)
    title_gate["first_objections"] = list(title_problems)
    if results is not None:
        title_gate["verbs_found"] = sorted(set(tiers.mechanistic_verbs(
            " ".join([str(results.get("title") or ""), str(results.get("summary") or "")]))))
    # A summary that restated the brief is pruned, silently, and asks for no
    # repair of its own: a re-narration put a draft that had passed at risk.
    # When the section's problems ask for one, the repair is told what went.
    unmade = None
    if (problems or title_problems) and results is not None and (
            deadline is None or deadline - time.time() >= repair_min_seconds(len(statements))):
        try:
            repaired = narrate_mod.narrate(client, card_text, narrate_kept, chain, papers_text, words,
                                           objections=problems + effects["notes"] + title_problems,
                                           deadline=deadline, anchor=anchor)
            repaired_problems, repaired_title, repaired_effects = checked(repaired)
            if len(repaired_problems) > len(problems):
                # The repair is further from passing than the draft, both
                # counted after the same pruning: the draft stands, with its
                # problems and its effects, for the code repairs below. On
                # job u36I21KMxV (2026-10-29) the draft failed on one
                # paragraph from a statement not kept, the repair on 22
                # problems, and adopting the repair lost the Results. Repaired
                # for its title alone (no problems), its title goes to the
                # code-title fallback below. A tie keeps the repair. The gate
                # says a repair was tried and not kept; checks says it too,
                # since a section dropped after all gets a gate of its own.
                logger.warning("[walker] the Narrator's repair has %d problems, the draft %d; keeping the draft",
                               len(repaired_problems), len(problems))
                title_gate.update({"repair_kept": False, "repair_problems": repaired_problems})
                checks["results_repair_not_kept"] = {"draft_problems": list(problems),
                                                     "repair_problems": list(repaired_problems)}
            else:
                results, problems, title_problems = repaired, repaired_problems, repaired_title
                keep(repaired_effects)
                title_gate["rewritten"] = True
        except (narrate_mod.OutOfTime, narrate_mod.Unanswered) as exc:
            # The draft failed its checks; the repair could not be had. A
            # title that outran the body is still repaired in code below.
            unmade = "the repair was not made: %s" % _no_results_reason(exc)[len("no Results section: "):]
    # Last, a statement no paragraph retells gets its own prose and a
    # paragraph retelling a statement not kept goes, with the repair made or
    # not: the faults code can mend without a model.
    covered = covered_by_code(results, problems)
    if covered is not None:
        results, problems, title_problems = covered
    if problems and unmade:
        problems = problems + [unmade]
    if title_problems and results is not None and not problems:
        # Check 2's last word: the title code writes, and the summary without
        # the sentences that still outran the body.
        title_gate.update({"fallback": True, "objections": list(title_problems)})
        results["title"] = tiers.neutral_title(scope_name, card or {}, anchor)
        title_gate["sentences_dropped"] = tiers.drop_mechanistic_sentences(results)
        title_problems = tiers.title_outruns_body(results, statements, walker, anchor, scope_name)
        if title_problems:
            # the card's own words carried a verb: the bare scope name cannot
            results["title"], results["summary"] = scope_name, ""
            title_gate["fallback"] = "scope"
            title_problems = tiers.title_outruns_body(results, statements, walker, anchor, scope_name)
        problems = verify.verify_results(results, statements, dropped, walker, kind, words)
    # The kept draft's marks, read and removed: the record lists what they let
    # go, and neither the record nor a view ever holds a mark.
    let_go = verify.pop_let_go(results)
    if let_go:
        checks["citations_with_pruned_sentence"] = let_go
    checks["results"] = problems
    if results is None or problems:
        checks["gates"]["title"] = {"pass": True, "not_applicable": True, "why": "no Results section to check"}
    else:
        title_gate["pass"] = not title_problems
        title_gate["why"] = "; ".join(title_problems)
        checks["gates"]["title"] = title_gate
    if problems:
        checks["results_dropped"] = results
        return None
    return results


# --------------------------------------------------------------------- views
def _leg_view(leg, labels):
    edge = leg.get("edge") or None
    return {"n": leg["n"], "kind": leg["kind"], "from": leg["from"], "to": leg["to"],
            "from_label": labels(leg["from"]), "to_label": labels(leg["to"]),
            "reading": leg["reading"], "reason": leg["reason"],
            "edge": ({"db": edge.get("db"), "pathway": edge.get("pathway"), "name": edge.get("name"),
                      "subtype": edge.get("subtype"), "sign": edge.get("sign"), "dir": edge.get("dir")}
                     if edge else None)}


def _plan_view(plan, labels):
    if not plan:
        return None
    return {"seeds": [{"id": s, "label": labels(s)} for s in plan.get("seeds") or []],
            "steps": plan.get("steps"), "reason": plan.get("reason")}


def live_view(walker):
    """What the browser shows while the model walks: the plan and the chain so
    far, each chain node with every layer, as the sealed record shows it."""
    rec = walker.record()
    return {"scope": walker.scope, "plan": _plan_view(rec["plan"], walker.label),
            "chain": [_leg_view(leg, walker.label) for leg in rec["chain"]],
            "notes": rec["notes"], "counts": walker.counts_line(), "done": rec["done"],
            "nodes": {node_id: {"label": walker.label(node_id), "text": walker.overlay.layer_text(node_id, limit=None)}
                      for leg in rec["chain"] for node_id in (leg["from"], leg["to"])}}


def view(rec):
    """The sealed record trimmed to what the Walk column, the report widget and
    the chat render. The full record (turns, every scan) stays on the server
    log side; the view keeps every value a sentence quotes."""
    walk = rec["walk"]
    nodes = rec.get("nodes") or {}

    extra = rec.get("labels") or {}

    def labels(node_id):
        return (nodes.get(node_id) or {}).get("label") or extra.get(node_id) or node_id

    seen = sorted(walk.get("seen") or [], key=lambda r: -(r.get("heat") or 0))[:SEEN_SHOWN]
    steps = sum(1 for leg in walk["chain"] if leg["kind"] == "step")
    card = rec.get("design_card") or {}
    return apply_render_rule({
        "schema": rec.get("schema"), "job": rec.get("job"), "scope": rec.get("scope"),
        "sealed_at": rec.get("sealed_at"), "graph": rec.get("graph"),
        "design_card": {k: card.get(k) for k in CARD_FIELDS + ("columns", "source", "axis_kind", "unlabeled")},
        "plan": _plan_view(walk.get("plan"), labels),
        "chain": [_leg_view(leg, labels) for leg in walk["chain"]],
        "notes": walk.get("notes") or [], "stop_reason": walk.get("stop_reason"),
        "stop_reading": walk.get("stop_reading"),
        "counts": {"steps": steps, "jumps": len(walk["chain"]) - steps, "notes": len(walk.get("notes") or []),
                   "segments": len(walk.get("segments") or []),
                   "scans": walk.get("scans"), "refusals": walk.get("refusals"),
                   "seen_not_walked": len(walk.get("seen") or [])},
        "seen": [{"id": r["id"], "label": r["label"], "r": r["r"], "heat": r["heat"]} for r in seen],
        "nodes": {node_id: {"label": n.get("label"), "kind": n.get("kind"), "r": n.get("r"),
                            "heat": n.get("heat"), "text": n.get("text")} for node_id, n in nodes.items()},
        "segments": [dict(s) for s in walk.get("segments") or []],
        "statements": [{k: s.get(k) for k in ("n", "claim", "prose", "cites", "legs", "grounded_in", "beyond",
                                               "papers", "evidence", "sense", "rewritten", "tier", "direction",
                                               "discordant_legs")}
                       for s in rec.get("statements") or []],
        "dropped": [{k: d.get(k) for k in ("n", "claim", "why", "by")} for d in rec.get("dropped") or []],
        "results": rec.get("results"),
        "results_draft": results_draft(rec),
        "papers": {str(ref): p for ref, p in (rec.get("papers") or {}).items()},
        "checks": {"results": (rec.get("checks") or {}).get("results"),
                   "sense": (rec.get("checks") or {}).get("sense"),
                   "gates": (rec.get("checks") or {}).get("gates") or {},
                   # a record sealed before the gates existed has nothing to withhold
                   "rendered": bool((rec.get("checks") or {}).get("rendered", True)),
                   "anchor": (rec.get("checks") or {}).get("anchor")},
        "model_used": rec.get("model_used"), "timings": rec.get("timings"),
    })


# ----------------------------------------------------------------- the job
def run_job(job_id, scope, card_override=None, policy="model"):
    """The queued function behind /ai_walk_start. Never raises: every outcome,
    a refusal included, is stored where /ai_walk_status reads it."""
    from src.common.DAO.AIWalkDAO import AIWalkDAO
    from src.common.JobInformationManager import JobInformationManager

    dao = AIWalkDAO()
    last = {"t": 0.0, "legs": -1}
    # The Writer and the checks can run for minutes without a new leg; a
    # heartbeat keeps the status poll from reading that silence as a dead walk.
    stop_beat = threading.Event()
    # Set when a write finds the walk's document gone: its job was deleted.
    # Every write here updates and never inserts (the route filed the
    # document before queueing), so a deleted walk stays deleted.
    cancelled = threading.Event()

    def write(fields):
        if not dao.update_existing(job_id, scope, fields):
            cancelled.set()

    def beat():
        while not stop_beat.wait(HEARTBEAT_SECONDS):
            try:
                write({})
            except Exception:                                         # noqa: BLE001
                logger.warning("[walker] heartbeat failed for %s %s", job_id, scope, exc_info=True)

    threading.Thread(target=beat, daemon=True, name="walk-heartbeat-%s" % job_id).start()

    def progress(stage, percent, detail, walker=None):
        fields = {"status": "running", "stage": stage, "percent": int(percent), "detail": detail}
        if walker is not None:
            legs = len(walker.chain)
            now = time.time()
            # every new leg is written; turns that add none at most once a second
            if legs == last["legs"] and now - last["t"] < 1.0 and stage == "walk":
                return
            last["t"], last["legs"] = now, legs
            fields["liveJSON"] = json.dumps(live_view(walker), ensure_ascii=False)
        write(fields)

    try:
        job = JobInformationManager().loadJobInstance(job_id)
        if job is None:
            raise WalkError("The job %s no longer exists." % job_id)
        rec, _network, _graph, _tag = run(job, job_id, scope, policy=policy, progress=progress,
                                          card_override=card_override, cancelled=cancelled.is_set)
        kept, walked = len(rec["statements"]), len(rec["walk"]["chain"])
        detail = "%d legs walked, %d statements kept%s" % (
            walked, kept, ", Results section written" if rec.get("results") else "")
        write({"status": "done", "stage": "done", "percent": 100, "detail": detail,
               "viewJSON": json.dumps(view(rec), ensure_ascii=False), "liveJSON": None})
    except WalkCancelled:
        logger.info("[walker] walk %s %s stopped: its document is gone", job_id, scope)
    except WalkError as exc:
        write({"status": "error", "stage": "error", "percent": 0, "detail": str(exc), "liveJSON": None})
    except Exception as exc:                                          # noqa: BLE001
        logger.exception("[walker] walk %s %s failed", job_id, scope)
        write({"status": "error", "stage": "error", "percent": 0,
               "detail": "The walk stopped with an internal error (%s)." % type(exc).__name__,
               "liveJSON": None})
    finally:
        stop_beat.set()
        dao.closeConnection()


# ----------------------------------------------------------------- the chat
def quick_walk(job, symbol, steps=8, data_dir=None, use_mongo=True):
    """A scripted walk of a few steps from one gene over the universal network:
    the hottest relevant unvisited neighbour each time, with every node's
    layers. No model and no literature; the chat model reads the text."""
    try:
        steps = int(steps)
    except (TypeError, ValueError):
        steps = 8
    steps = max(QUICK_STEPS[0], min(QUICK_STEPS[1], steps))
    network, graph, ov, tag, _anchor, _dist = build(job, "network", data_dir, use_mongo)
    walker = Walker(graph, ov, tag, params_for("network"))
    node_id = walker._resolve(symbol, sorted(ov.measured)) or walker._resolve(symbol, list(graph.nodes))
    if node_id is None:
        return "No node named %s in the %s network." % (symbol, job.getOrganism())
    policies.greedy_from(walker, node_id, steps)
    from src.classes.AIInterpret.walker import writer as writer_mod
    rec = walker.record()
    lines = ["A scripted walk of %d step(s) from %s over KEGG, Reactome and OmniPath edges (no model; the "
             "hottest relevant unvisited neighbour each time). Legs name their pathway; values are the user's."
             % (len([leg for leg in rec["chain"] if leg["kind"] == "step"]), walker.label(node_id))]
    lines.append(writer_mod.chain_text(walker) if rec["chain"] else
                 "start: %s\n   layers:\n%s\n(no relevant neighbour to step to)" % (
                     walker.label(node_id), "\n".join("      " + l for l in ov.layer_text(node_id).splitlines())))
    lines.append("stopped: %s" % (rec["stop_reason"] or "budget spent"))
    lines.append("seen, not walked (hottest): %s" % (writer_mod.seen_text(walker, limit=10).replace("\n", " | ")))
    return "\n".join(lines)


def stored_walk_text(doc, limit_legs=40):
    """The stored universal walk as chat text: the Results section (labelled
    with the checks it did not clear, when the gates held it back), else the
    summary of a draft that failed its checks (results_draft), labelled as
    one, the kept statements, and the legs with their pathways. A held-back
    walk is hidden from the user by default, not withheld: the page opens it
    on a click, under a warning, so the chat model must know what the user
    can read."""
    if not doc:
        return ("No universal walk has run for this job yet. It is the job's interpretation and "
                "starts when the analysis finishes; name a gene to walk a few steps from it instead.")
    status = doc.get("status")
    if status != "done":
        if status == "error":
            return "The universal walk for this job failed: %s" % doc.get("detail", "")
        return "The universal walk for this job is still running (%s, %s%%)." % (
            doc.get("stage", "queued"), doc.get("percent", 0))
    try:
        v = prune_stored_results(json.loads(doc.get("viewJSON") or "{}"))
    except ValueError:
        return "The stored universal walk could not be read."
    lines = []
    checks = v.get("checks") or {}
    gates = checks.get("gates") or {}
    failed = []
    if gates:
        for name in GATES:
            gate = gates.get(name) or {}
            if not gate.get("pass"):
                # untestable says why the null failed; a currency leg failed it outright
                failed.append(name + (" (could not be tested on this data)"
                                      if gate.get("untestable") and not gate.get("currency_legs") else ""))
        anchor = checks.get("anchor") or {}
        lines.append("CHECKS: %s%s" % (
            "all five passed" if not failed else "FAILED %s -- the Results and statements are hidden from the user "
            "by default; the user can open them under a warning to read them as hypotheses, not findings"
            % ", ".join(failed),
            "; perturbation %s (%s)" % (anchor.get("gene"), anchor.get("direction")) if anchor else "; no perturbed gene named"))
    results = v.get("results") or {}
    if results.get("paragraphs"):
        lines.append("RESULTS (checked): %s" % results.get("summary", "") if checks.get("rendered", True)
                     else "RESULTS (did not clear the checks%s): %s" % (
                         ": " + ", ".join(failed) if failed else "", results.get("summary", "")))
        for p in results["paragraphs"]:
            lines.append("- %s" % p.get("text", ""))
    elif (v.get("results_draft") or {}).get("paragraphs"):
        # The page shows a section that failed its checks, marked as such
        # (results_draft): the chat is told it is there, and its summary,
        # but answers from the statements, which passed.
        lines.append("RESULTS (a draft that failed its checks -- shown to the user marked unchecked; answer from "
                     "the statements): %s" % v["results_draft"].get("summary", ""))
    for s in v.get("statements") or []:
        lines.append("STATEMENT %s: %s (legs %s)" % (s.get("n"), s.get("claim"), s.get("legs")))
    papers = v.get("papers") or {}
    if papers:
        lines.append("PAPERS: " + "; ".join("[%s] %s PMID %s" % (ref, p.get("title"), p.get("pmid"))
                                            for ref, p in sorted(papers.items(), key=lambda kv: int(kv[0]))))
    lines.append("LEGS:")
    for leg in (v.get("chain") or [])[:limit_legs]:
        edge = leg.get("edge") or {}
        where = ("%s %s (%s:%s)" % (edge.get("db"), edge.get("name"), edge.get("db"), edge.get("pathway"))
                 if edge else "jump")
        lines.append("e%s %s -> %s · %s · %s" % (leg["n"], leg["from_label"], leg["to_label"], where,
                                                 leg.get("reading", "")))
    return "\n".join(lines)
