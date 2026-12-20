"""The Writers: agent loops that turn one part of the sealed chain each into
statements, grounded in the drawn edges they rest on, with published biology
for what is built on top of them. Several run at once over one walk
(walker/parallel.py), sharing one numbered paper list.

submit_statements is the only way to finish. The Verifier answers every
submission: code checks the evidence, the legs and the wording, and a paper
agent reads every cited paper in full and must find the passage that states
the claim (walker/literature.py). What fails goes back to the Writer.
"""
from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import logging
import re
import time
from dataclasses import dataclass, field

from agents import (Agent, ItemHelpers, MaxTurnsExceeded, ModelBehaviorError, RunConfig, RunContextWrapper, Runner,
                    function_tool)
from agents.models.interface import Model
from openai.types.responses import ResponseOutputMessage, ResponseOutputText

from src.classes.AIInterpret.agent import _model
from src.classes.AIInterpret.walker import anchor as anchor_mod
from src.classes.AIInterpret.walker import literature
from src.classes.AIInterpret.walker import regulators
from src.classes.AIInterpret.walker import verify
from src.classes.AIInterpret.walker.errors import tool_failure
from src.classes.AIInterpret.walker.sdk import finished_when, tool_turns
from src.classes.AIInterpret.walker.walk import sign_glyph

logger = logging.getLogger(__name__)

SEARCH_HITS = 8
MAX_SUBMITS = 3
READ_CHARS = 6000
# The most tokens one Writer turn may produce: five statements as JSON fit in
# well under this; a runaway answer is cut instead of running for minutes.
TURN_MAX_TOKENS = 4000
# Research (search_literature, read_paper) closes once a Writer has read twice
# the papers its brief asks for, searched three times per paper, or spent 60%
# of its time; check_my_citations and submit_statements stay, and read_paper
# then opens only a paper its latest submission cites unread, the one read the
# Verifier asks for. With every turn a tool call a Writer free to research
# never judged it had enough: on the STATegra walk of 2026-10-26 four Writers
# made 30 to 41 searches and 15 to 20 reads each, and none submitted before the
# Writers' deadline.
RESEARCH_READS = 2
RESEARCH_SEARCHES = 3
RESEARCH_SHARE = 0.6
PRESEED_MAX = 6
_PMID_RE = re.compile(r"\b\d{6,9}\b")


@dataclass
class WriterContext:
    walker: object
    card: str
    pubmed: object                      # PubMedClient
    store: object = None                # LiteratureStore shared by every Writer of the walk
    client: object = None               # the paper agent's LLM client; None leaves citations unchecked
    legs: tuple | None = None           # (first, last) leg this Writer covers; None = the whole chain
    count: tuple = (verify.STATEMENT_MIN, verify.STATEMENT_MAX)
    citations: int = 2                  # papers this Writer should cite across its statements
    paper_slots: object = None          # asyncio.Semaphore bounding the paper agents of the walk
    card_ctx: dict | None = None        # {"organism", "system"} of the design, for the context match
    deadline: float | None = None
    started: float | None = None        # when run_writer_async began; research time counts from it
    searches: list = field(default_factory=list)
    submits: int = 0
    kept: list = field(default_factory=list)
    dropped: list = field(default_factory=list)
    last_passing: list = field(default_factory=list)   # what passed on the latest submission
    done: bool = False
    trace: list = field(default_factory=list)
    read: set = field(default_factory=set)          # refs opened with read_paper
    to_read: set = field(default_factory=set)       # refs the latest submission cites without reading
    turns_used: int = 0
    research_turn_cap: int | None = None
    loop_error: str | None = None                   # the model loop ended on this exception

    def __post_init__(self):
        if self.store is None:
            self.store = literature.LiteratureStore()

    @property
    def papers(self):
        return self.store.papers


def _fail(name):
    return tool_failure("writer", name)


def _paper_line(ref, paper):
    return "[%d] %s (%s, %s) PMID %s" % (ref, str(paper.get("title", ""))[:120],
                                          paper.get("year", "?"), str(paper.get("journal", ""))[:40],
                                          paper.get("pmid", "?"))


def _abstract(paper):
    sections = paper.get("sections") or {}
    return sections.get("abstract") or paper.get("abstract") or ""


def research_open(c):
    """Whether search_literature and read_paper are still offered (RESEARCH_*)."""
    if c.research_turn_cap is not None and c.turns_used >= c.research_turn_cap:
        return False
    asked = max(1, c.citations)
    if len(c.read) >= RESEARCH_READS * asked or len(c.searches) >= RESEARCH_SEARCHES * asked:
        return False
    if c.deadline is not None and c.started is not None:
        return time.time() < c.started + RESEARCH_SHARE * (c.deadline - c.started)
    return True


def _budget_footer(c):
    asked = max(1, c.citations)
    closed_note = ("" if research_open(c)
                   else " — RESEARCH CLOSED: call submit_statements now with your JSON array.")
    return "budget: %d/%d searches, %d/%d reads%s" % (
        len(c.searches), RESEARCH_SEARCHES * asked, len(c.read), RESEARCH_READS * asked, closed_note)


def _research_enabled(ctx, _agent):
    return research_open(ctx.context)


def _reading_enabled(ctx, _agent):
    c = ctx.context
    return research_open(c) or bool(c.to_read - c.read)


def closed_reading(c, ref):
    """read_paper's refusal once research has closed and ``ref`` is not a
    paper the latest submission cites unread; None when it may be read."""
    if research_open(c) or ref in c.to_read:
        return None
    return ("Reading is closed; read_paper now opens only a paper your statements cite unread: %s."
            % (", ".join("[%d]" % r for r in sorted(c.to_read - c.read)) or "none"))


@function_tool(name_override="search_literature", failure_error_function=_fail("search_literature"),
               is_enabled=_research_enabled)
async def search_literature(ctx: RunContextWrapper[WriterContext], query: str, topic_tag: str) -> str:
    """Search PubMed for ONE claim that goes beyond what the drawn edges say. Never search a relation the pathway already draws. Returns papers as [N] you may cite. Keep queries broad: two or three gene symbols joined by OR, AND one biological term."""
    c = ctx.context
    c.searches.append({"query": query, "topic_tag": topic_tag})
    try:
        pmids = await asyncio.to_thread(c.pubmed.search, query, SEARCH_HITS, "relevance")
        new = [p for p in pmids if str(p) not in c.store.pmid_to_ref]
        papers = await asyncio.to_thread(c.pubmed.fetch_abstracts, new) if new else []
    except Exception as exc:                                          # noqa: BLE001
        return "Search failed (%s).\n%s" % (exc, _budget_footer(c))
    lines = []
    # In-context papers first, each hit tagged with its organism, system and
    # scope as its MeSH headings give them (check 4).
    for paper in literature.rank_by_context([p for p in papers or [] if str(p.get("pmid", ""))], c.card_ctx or {}):
        ref, added = c.store.add(paper)
        if added:
            tag = literature.context_line(paper.get("context") or {})
            lines.append(_paper_line(ref, paper) + (" [%s]" % tag if tag else ""))
    for pmid in pmids:
        ref = c.store.pmid_to_ref.get(str(pmid))
        if ref and not any(l.startswith("[%d]" % ref) for l in lines):
            lines.append(_paper_line(ref, c.papers[ref]) + " -- already retrieved")
    total = len(pmids)
    c.trace.append({"tool": "search_literature", "query": query, "hits": total, "new": len(lines)})
    logger.debug("[writer] search %r: PubMed matched %d, %d listed", query, total, len(lines))
    if not lines:
        return "no hits for %r (PubMed matched %d). Broaden the query or word the claim as a hypothesis.\n%s" % (
            query, total, _budget_footer(c))
    return "PubMed matched %d; listed:\n%s\n%s" % (total, "\n".join(lines), _budget_footer(c))


@function_tool(name_override="read_paper", failure_error_function=_fail("read_paper"),
               is_enabled=_reading_enabled)
async def read_paper(ctx: RunContextWrapper[WriterContext], ref_index: int, section: str) -> str:
    """Read one section (abstract, introduction, results, discussion) of a retrieved paper [N]. The abstract is instant; other sections fetch full text."""
    c = ctx.context
    ref = int(ref_index)
    paper = c.papers.get(ref)
    if paper is None:
        return "No paper [%s]; cite only indices search_literature returned." % ref_index
    refused = closed_reading(c, ref)
    if refused:
        return refused
    section = str(section or "abstract").lower()
    if section != "abstract" and not (paper.get("sections") or {}).get(section):
        sections_list = await c.store.full_text(c.pubmed, ref)
        if sections_list:
            sections_dict = dict(paper.get("sections") or {})
            for sec_name, sec_text in sections_list:
                sections_dict[sec_name] = sec_text
            paper["sections"] = sections_dict
    text = (paper.get("sections") or {}).get(section) if section != "abstract" else _abstract(paper)
    pmid = str(paper.get("pmid", ""))
    avail_pairs = c.store.full.get(pmid) or literature.paper_sections(paper)
    avail_names = [name for name, _ in avail_pairs]
    avail_note = ("(abstract only)" if not avail_names or avail_names == ["abstract"]
                  else "(available sections: %s)" % ", ".join(avail_names))
    c.read.add(ref)
    c.trace.append({"tool": "read_paper", "ref": ref, "section": section})
    return "[%d] %s %s\n%s\n%s" % (
        ref, section, avail_note, (text or "(section not available)")[:READ_CHARS], _budget_footer(c))


@function_tool(name_override="check_my_citations", failure_error_function=_fail("check_my_citations"))
async def check_my_citations(ctx: RunContextWrapper[WriterContext], draft: str) -> str:
    """Optional: verify which [N] in a draft resolve to a retrieved paper (submit_statements already checks every citation automatically)."""
    c = ctx.context
    refs = sorted({int(m) for m in verify.PAPER_RE.findall(str(draft))})
    lines = ["[%d] %s" % (r, "resolves: " + str(c.papers[r].get("title", ""))[:80]
                           if r in c.papers else "UNKNOWN -- never retrieved") for r in refs]
    c.trace.append({"tool": "check_my_citations", "refs": refs})
    return "\n".join(lines) or "no [N] in the draft"


async def confirm_citations(c, checked):
    """Send every citation of the statements code passed to the paper agents,
    at once, and turn each unconfirmed one into an objection. A confirmed one
    becomes the statement's evidence: {ref, claim, quote, section}."""
    if c.client is None:
        return
    if c.paper_slots is None:
        # Made here, inside the running loop: on Python 3.9 a semaphore binds
        # to the loop current when it is created.
        c.paper_slots = asyncio.Semaphore(4)
    jobs = []
    for stmt, problems in checked:
        if problems:
            continue
        stmt["evidence"] = []
        for ref, claim in verify.citation_pairs(stmt):
            jobs.append((stmt, problems, ref, claim))
    verdicts = await asyncio.gather(*(literature.check_citation(
        c.store, c.client, c.pubmed, ref, claim, c.paper_slots, c.deadline,
        sentence=" ".join(verify.citing_sentences(stmt, ref))) for stmt, _p, ref, claim in jobs))
    for (stmt, problems, ref, claim), verdict in zip(jobs, verdicts):
        if verdict.get("supported"):
            stmt["evidence"].append({"ref": ref, "claim": claim, "quote": verdict["quote"],
                                     "section": verdict["section"], "full_text": verdict.get("full_text")})
        elif verdict.get("beyond_passage") and verdict.get("quote"):
            sec = verdict.get("section") or "paper"
            problems.append("[%d] passage found (%s: %r) does not support the full wording of your sentence "
                            "(%s). Reword the sentence citing [%d] to state only what that passage says, or "
                            "word the extra claim as a hypothesis"
                            % (ref, sec, str(verdict["quote"])[:240], str(verdict.get("why") or "")[:200], ref))
        else:
            problems.append("[%d] does not support %r: %s. Cite a paper whose text states it, word the "
                            "claim as a hypothesis, or say no more than the paper does"
                            % (ref, str(claim)[:80], verdict.get("why")))


NEEDS_ARRAY = "submit_statements needs a JSON array of statement objects."


async def submit(c, statements_json):
    """The Verifier's answer to one submission (the body of submit_statements)."""
    try:
        statements = json.loads(statements_json)
        assert isinstance(statements, list)
    except (ValueError, AssertionError):
        return NEEDS_ARRAY
    if not any(isinstance(s, dict) for s in statements):
        # "[3]" -- a citation lifted out of a sentence -- carries no statement
        # and must not spend one of the MAX_SUBMITS submissions.
        return NEEDS_ARRAY
    c.submits += 1
    for i, stmt in enumerate(statements, 1):
        if isinstance(stmt, dict):
            stmt["n"] = i
    statements = [s for s in statements if isinstance(s, dict)]
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug("[writer] submission %d: %s", c.submits, json.dumps(
            [{k: s.get(k) for k in ("cites", "legs", "grounded_in", "papers")} for s in statements])[:3000])
    checked, count_problem = verify.verify_statements(statements, c.walker, c.papers, c.read,
                                                      count=c.count, legs=c.legs, names_genes=c.client is None)
    # After the Verifier: it rewrites a paper named by its PMID into its [N] in
    # place, and the [N] is what its "call read_paper on it first" names.
    c.to_read = {ref for s in statements for ref in verify.statement_refs(s) if ref in c.papers} - c.read
    await confirm_citations(c, checked)
    failing = [(s, p) for s, p in checked if p]
    c.last_passing = [copy.deepcopy(dict(s, verifier="pass")) for s, p in checked if not p]
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug("[writer] %s, submission %d: %d passed, %s", _part(c), c.submits, len(c.last_passing),
                     "; ".join("%d: %s" % (s["n"], "; ".join(p)) for s, p in failing)[:3000])
    c.trace.append({"tool": "submit_statements", "attempt": c.submits, "n": len(statements),
                    "failing": len(failing), "count_problem": count_problem})
    if (failing or count_problem) and c.submits < MAX_SUBMITS:
        lines = ["The Verifier objects; fix and resubmit ALL statements (attempt %d of %d):" % (
            c.submits, MAX_SUBMITS)]
        if count_problem:
            lines.append("- " + count_problem)
        for stmt, problems in failing:
            lines.append("- statement %d (%s): %s" % (stmt["n"], str(stmt.get("claim", ""))[:60],
                                                        "; ".join(problems)))
        return "\n".join(lines)
    c.kept = [dict(s, verifier="pass") for s, p in checked if not p]
    c.dropped = [{"n": s["n"], "claim": s.get("claim"), "prose": s.get("prose"), "why": "; ".join(p),
                  "by": "verifier"} for s, p in checked if p]
    c.done = True
    return "accepted: %d kept, %d dropped by the Verifier. Done." % (len(c.kept), len(c.dropped))


@function_tool(name_override="submit_statements", failure_error_function=_fail("submit_statements"))
async def submit_statements(ctx: RunContextWrapper[WriterContext], statements_json: str) -> str:
    """Submit your statements as a JSON array of objects {claim, prose, cites: [[node name, layer], ...] with the node named as the chain writes it ("Fh1", "Malate"), never by a number, legs: [N, ...], grounded_in: [{leg, db}], beyond: [{claim, paper: N or null, hypothesis: true/false}], papers: [N, ...]}. The only way to finish. The Verifier answers, and a paper agent reads every cited paper for the passage that states your claim; fix what they object to and resubmit, at most three times."""
    return await submit(ctx.context, statements_json)


WRITER_TOOLS = [search_literature, read_paper, check_my_citations, submit_statements]

INSTRUCTIONS = """You are a Writer of an Agentic Graph Walk. You receive the design card and one part of the walk: its legs with their edges, the walker's readings and each node's layer values as the user labelled them, plus the notes. That part of the chain is the only data evidence you may use; other Writers cover the other parts.

Write the number of statements the brief asks for, about your legs only. Synthesise multi-omic evidence across 2 to 4 connected legs per statement whenever available (combining chromatin/DNase-seq, gene expression, proteomics, metabolomics or miRNA layers along the cascade). Each statement names its evidence as [node name, layer] pairs (cites) -- the node by its name as the chain writes it ("Fh1", "Malate"), never by a number or position -- the legs it rests on, and:
- grounded_in: the drawn edges on the chain it restates, as {leg, db}. A relation the pathway draws is supported by the pathway: cite the leg, never search for it.
- beyond: what published biology adds to the values -- the established role of these genes, a known regulation or mechanism that explains the direction, what the change means for the cell. Each claim needs a paper found with search_literature or listed under CURATED REFERENCES ALREADY AVAILABLE and read with read_paper, or hypothesis: true and prose worded as a hypothesis. Searches return PubMed's best matches: prefer the study that established the claim over a paper that mentions it in passing.

Distinguish mechanism from association clearly:
- Tier 1 (mechanism): use causal verbs ("drives", "activates", "represses") only when grounded in directed regulatory or catalytic edges whose connected layers change concordantly.
- Tier 2 (association): for binding/undirected edges or discordant changes across layers, describe co-variation ("rose alongside", "shifted with") without claiming causation.

Citations are checked. A paper agent reads every paper you cite, in full, and must find the passage that states your claim; a claim the paper does not state is sent back. Put each literature claim [N] in its own clean sentence separate from the dataset observation sentence, claim only what the paper states, and cite the paper where you read it. Aim for the number of papers the brief asks for across your statements, each on a different claim.

Context matters. Every search hit is tagged with the organism, cell type and scope its indexing gives it, in-context papers first. Prefer a paper from the design's organism and system; when you cite one from another (a human cohort for a mouse cell line, a liver study for B cells), say so in the sentence that cites it ("in human T cells [3]"); code refuses the citation otherwise.

Write like a paper. Name the genes and proteins ("Itpr1, Itpr2 and Itpr3", "the IP3 receptors"); never call a set of genes a cluster, and never use the walker's words seed, jump or the walk. A value is evidence only if its layer is flagged relevant; a non-relevant value may be cited only to say it did not change, and the prose must say "not relevant" next to it. Read timing against the card: a difference already present at the baseline is not a response. An omic the card lists as unlabeled has no time points or order: call its columns c1..cN and never give its values early, late, baseline, peak or over-time words; code refuses them. Where layers disagree, say so; a series that changes sign at every point is noise, not a disagreement.

Searching and reading close once you hit the research budget, read twice the papers the brief asks for, searched three times per paper, or used most of your time; once you have read the papers the brief asks for, call submit_statements (a JSON array) directly -- do not spend a turn calling check_my_citations when your [N] indices came from search_literature or CURATED REFERENCES ALREADY AVAILABLE (submit_statements already checks every citation automatically).
"""


def preseed_references(store, pubmed, walker, card_ctx=None, org_dir=None):
    """Pre-seed up to PRESEED_MAX curated PMIDs matching walked regulators or
    anchor TF targets so Writers start with established references on Turn 0."""
    if store is None or pubmed is None or getattr(pubmed, "fetch_abstracts", None) is None:
        return []
    rec = walker.record() if hasattr(walker, "record") else {"chain": []}
    chain = rec.get("chain") or []
    walked_ids = []
    seen_ids = set()
    for leg in chain:
        for nid in (leg.get("from"), leg.get("to")):
            if nid and nid not in seen_ids:
                seen_ids.add(nid)
                walked_ids.append(nid)
    if not walked_ids:
        return []

    names_of = {}
    symbol_to_node = {}
    net_nodes = getattr(getattr(walker, "network", None), "nodes", None) or {}
    ov_layers = getattr(getattr(walker, "overlay", None), "layers", None) or {}
    for node_id in walked_ids:
        names = []
        if hasattr(walker, "label"):
            lbl = walker.label(node_id)
            if lbl:
                names.append(lbl)
        net_lbl = (net_nodes.get(node_id) or {}).get("label")
        if net_lbl and net_lbl not in names:
            names.append(net_lbl)
        for layer in ov_layers.get(node_id) or []:
            member = layer.get("member")
            if member and member not in names:
                names.append(member)
        names_of[node_id] = names
        for name in names:
            for part in re.split(r"[,;]", str(name)):
                sym = part.strip(" .\t").upper()
                if sym and sym not in symbol_to_node:
                    symbol_to_node[sym] = node_id

    pmids = []
    pmid_to_nodes = {}
    for node_id in walked_ids:
        for name in names_of[node_id]:
            row = regulators.panel_row(name)
            if not row:
                continue
            pmid = str(row.get("pmid") or "").strip()
            if not pmid or pmid in store.pmid_to_ref:
                continue
            if pmid not in pmid_to_nodes:
                if len(pmids) >= PRESEED_MAX:
                    continue
                pmids.append(pmid)
            pmid_to_nodes.setdefault(pmid, set()).add(node_id)

    anchor = getattr(walker, "anchor", None)
    if len(pmids) < PRESEED_MAX and org_dir and isinstance(anchor, dict) and anchor.get("gene"):
        anchor_gene = str(anchor["gene"]).strip().upper()
        try:
            tf_rows = anchor_mod.load_tf_targets(org_dir)
        except Exception as exc:                                      # noqa: BLE001
            logger.debug("[writer] preseed load_tf_targets failed: %s", exc)
            tf_rows = []
        for row in tf_rows:
            if str(row.get("tf") or "").strip().upper() != anchor_gene:
                continue
            target_node = symbol_to_node.get(str(row.get("target") or "").strip().upper())
            if not target_node:
                continue
            for pmid in _PMID_RE.findall(str(row.get("references") or "")):
                if pmid in store.pmid_to_ref:
                    continue
                if pmid not in pmid_to_nodes:
                    if len(pmids) >= PRESEED_MAX:
                        break
                    pmids.append(pmid)
                pmid_to_nodes.setdefault(pmid, set()).add(target_node)
            if len(pmids) >= PRESEED_MAX:
                break

    if not pmids:
        return []
    try:
        papers = pubmed.fetch_abstracts(pmids)
        ranked = literature.rank_by_context(
            [p for p in (papers or []) if str(p.get("pmid", ""))], card_ctx or {})
        added = []
        for paper in ranked:
            pmid = str(paper.get("pmid", ""))
            enriched = dict(paper, curated_nodes=sorted(pmid_to_nodes.get(pmid, ())))
            ref, is_new = store.add(enriched)
            if is_new:
                added.append(ref)
        return added
    except Exception as exc:                                          # noqa: BLE001
        logger.debug("[writer] preseed fetch_abstracts failed: %s", exc)
        return []


def chain_text(walker, legs=None):
    """The chain as the Writers, the sense check and the Narrator read it;
    ``legs`` = (first, last) keeps one part of it, numbered as in the whole."""
    rec = walker.record()
    chosen = [leg for leg in rec["chain"] if legs is None or legs[0] <= leg["n"] <= legs[1]]
    lines = []
    for leg in chosen:
        if leg["kind"] == "step":
            e = leg["edge"]
            lines.append("e%d · %s → %s · %s · %s · %s %s · %s the arrow" % (
                leg["n"], walker.label(leg["from"]), walker.label(leg["to"]), e["db"], e["name"],
                e["subtype"] or "edge", sign_glyph(e["sign"]), e["dir"]))
        else:
            lines.append("J%d · jump → %s" % (leg["n"], walker.label(leg["to"])))
        lines.append("   reading: %s" % leg["reading"])
        lines.append("   reason: %s" % leg["reason"])
        lines.append("   layers of %s:\n%s" % (walker.label(leg["to"]),
                                                "\n".join("      " + l for l in walker.overlay.layer_text(leg["to"]).splitlines())))
    if chosen:
        first = chosen[0]["from"]
        lines.insert(0, "start: %s\n   layers:\n%s" % (walker.label(first), "\n".join(
            "      " + l for l in walker.overlay.layer_text(first).splitlines())))
    return "\n".join(lines)


def seen_text(walker, limit=20, legs=None):
    rows = [r for r in walker.record()["seen"]
            if legs is None or any(legs[0] - 1 <= a <= legs[1] for a in r["after_legs"])]
    rows = sorted(rows, key=lambda r: -r["heat"])[:limit]
    return "\n".join("%s · r=%s · heat %.2f · offered after e%s" % (
        r["label"], "—" if r["r"] is None else r["r"], r["heat"],
        ",e".join(str(x) for x in r["after_legs"][:4])) for r in rows) or "none"


def writer_prompt(c, others=""):
    """The brief one Writer starts from: its legs, the notes on them, what the
    other Writers cover, and how many statements and papers to write."""
    walker, legs = c.walker, c.legs
    rec = walker.record()
    notes = [n for n in rec["notes"] if legs is None or legs[0] - 1 <= n["after_leg"] <= legs[1]]
    part = "legs e%d to e%d" % legs if legs else "the whole chain"
    chosen = [leg for leg in rec["chain"] if legs is None or legs[0] <= leg["n"] <= legs[1]]
    part_nodes = {leg["from"] for leg in chosen} | {leg["to"] for leg in chosen}
    curated_lines = []
    for ref, paper in sorted(c.papers.items()):
        if set(paper.get("curated_nodes") or ()) & part_nodes:
            tag = literature.context_line(paper.get("context") or {})
            curated_lines.append(_paper_line(ref, paper) + (" [%s]" % tag if tag else ""))
    curated_block = ("CURATED REFERENCES ALREADY AVAILABLE (call read_paper(N, 'abstract') before citing)\n%s\n\n"
                     % "\n".join(curated_lines)) if curated_lines else ""
    return ("BRIEF\nWrite %d to %d statements about %s, citing about %d papers across them.\n\n"
            "DESIGN CARD\n%s\n\nYOUR PART OF THE WALK (%s)\n%s\n\nSEEN FROM THESE LEGS, NOT WALKED (hottest)\n%s\n\n"
            "NOTES\n%s\n\n%sOTHER PARTS, WRITTEN BY OTHER WRITERS\n%s\n\nSTOP: %s" % (
                c.count[0], c.count[1], part, c.citations, c.card, part, chain_text(walker, legs),
                seen_text(walker, legs=legs),
                "\n".join("after e%d: %s" % (n["after_leg"], n["text"]) for n in notes) or "none",
                curated_block, others or "none", rec["stop_reason"]))


# What a Writer that searched and read for all its turns without an accepted
# submission is told. It answers with the array submit_statements takes.
FINISH_NOW = ("Your turns for searching and reading are used up. Reply now with your statements as a JSON "
              "array and nothing else -- the array submit_statements takes. Cite only papers you read with "
              "read_paper, and word every other claim as a hypothesis (hypothesis: true). The Verifier still "
              "answers; fix what it objects to and reply with the whole array again.")


def _history(exc, opening):
    """The conversation a Writer had when its run ended early (its turns ran
    out, or it called a tool that closed during the turn), as the input of the
    next run; the opening brief alone when the SDK kept none. On a closed
    tool openai-agents 0.24 keeps the turns before the failing one, never its
    unanswered call."""
    data = getattr(exc, "run_data", None)
    if data is None:
        return [{"role": "user", "content": opening}]
    return (ItemHelpers.input_to_new_input_list(data.input)
            + [item.to_input_item() for item in data.new_items])


def _json_array(text):
    """The JSON array in a model's reply, without the fences or words around
    it. It starts at the first "[{" -- an array of statement objects -- so a
    citation such as "[3]" in a preamble is not taken for it."""
    text = str(text or "")
    objects = re.search(r"\[\s*\{", text)
    start, end = (objects.start() if objects else text.find("[")), text.rfind("]")
    return text[start:end + 1] if 0 <= start < end else text


# The argument that carries the statements, per tool a finishing Writer calls anyway.
_ANSWER_FIELDS = {"submit_statements": "statements_json", "check_my_citations": "draft"}


class _AnswersOnly(Model):
    """The finish's view of the Writer's model: a reply that comes back as a
    tool call is read as text. The gateway makes a tool call of one the model
    writes as text even when no tools are offered (2026-09-30: a Writer with
    none answered with check_my_citations, and the SDK failed the part on a
    tool it did not have). A submit_statements call is read as the statements
    it carries and a check_my_citations call as its draft -- the model checks
    the array it is about to send; any other call as no answer, which the
    Verifier sends back."""

    def __init__(self, inner):
        self.inner = inner

    @staticmethod
    def _carried(item):
        field_name = _ANSWER_FIELDS.get(getattr(item, "name", ""))
        try:
            return str(json.loads(item.arguments or "{}").get(field_name) or "") if field_name else ""
        except (ValueError, AttributeError):
            return ""

    @staticmethod
    def _message(text, item_id):
        return ResponseOutputMessage(id=item_id or "answer", role="assistant", status="completed", type="message",
                                     content=[ResponseOutputText(text=text, type="output_text", annotations=[])])

    async def get_response(self, *args, **kwargs):
        response = await self.inner.get_response(*args, **kwargs)
        calls = [item for item in response.output if getattr(item, "type", "") == "function_call"]
        carried = [(item, self._carried(item)) for item in calls]
        carried = [(item, text) for item, text in carried if text]
        if carried:
            # The statements a call carries are the answer, whatever text came
            # with them: the SDK would take the last message as the reply.
            item, text = carried[0]
            output = [self._message(text, getattr(item, "id", None))]
        else:
            output = [self._message("", getattr(item, "id", None)) if item in calls else item
                      for item in response.output]
        return dataclasses.replace(response, output=output)

    def stream_response(self, *args, **kwargs):
        return self.inner.stream_response(*args, **kwargs)


async def _finish(agent, c, history):
    """A Writer free to search and read for all its turns that never decided
    it had enough (default/llm on 2026-09-30: 42 searches, 25 of them empty,
    or 35 reads, and no submission in 30 turns -- every Writer, every walk)
    writes up what it has.

    It is asked for the statements as its reply, with no tools at all. A
    forced tool choice did not hold on this gateway: with submit_statements
    required, one turn in six came back as search_literature calls, and with
    check_my_citations still listed nine turns in ten were citation checks.
    Without tools the reply is text, and the tool call the gateway still makes
    of one now and then is read as text (_AnswersOnly). Code submits each
    answer to the Verifier and hands back its objections, up to MAX_SUBMITS
    submissions.
    """
    logger.info("[writer] %s: turns used up after %d searches and %d reads without an accepted "
                "submission; asking for it", _part(c), len(c.searches),
                sum(1 for t in c.trace if t.get("tool") == "read_paper"))
    # No tools, so no tool required either: the Writer's tool_turns setting
    # with an empty tool list is a request the gateway refuses.
    writer = agent.clone(tools=[], model=_AnswersOnly(agent.model) if isinstance(agent.model, Model)
                         else agent.model,
                         model_settings=dataclasses.replace(agent.model_settings, tool_choice=None))
    messages = history + [{"role": "user", "content": FINISH_NOW}]
    try:
        for _attempt in range(2 * MAX_SUBMITS):       # room for an answer that is no array before each
            if c.deadline is not None and time.time() >= c.deadline:
                c.loop_error = "FinishError: the Writers' time ran out before an accepted submission"
                return
            result = await Runner.run(writer, messages, context=c, max_turns=1)
            answer = await submit(c, _json_array(result.final_output))
            if c.done:
                return
            messages = result.to_input_list() + [{"role": "user", "content": answer}]
        c.loop_error = "FinishError: the Writer never answered with statements the Verifier could read"
    except Exception as exc:                                          # noqa: BLE001
        logger.warning("[writer] the loop ended early: %s", exc)
        c.loop_error = "%s: %s" % (type(exc).__name__, str(exc)[:200])


def _part(c):
    return "legs e%d-e%d" % c.legs if c.legs else "the whole chain"


def _writer_behavior():
    done_check = finished_when(lambda c: c.done)

    def behavior(ctx, results):
        ctx.context.turns_used += 1
        return done_check(ctx, results)

    return behavior


async def run_writer_async(c, others="", max_turns=30, model=None, temperature=0.3):
    """Run one Writer to its accepted submission, its turn limit or an error;
    returns the context, whose kept/last_passing say what survived. A Writer
    whose turns ran out before an accepted submission is asked for one
    (_finish) rather than dropped with everything it read."""
    # Every turn a tool call (sdk.tool_turns): a Writer that deliberated in
    # text ran out of tokens on its first turn and went to _finish with no
    # paper searched or read. It ends on an accepted submission.
    c.turns_used = 0
    c.research_turn_cap = max(8, max_turns - 8)
    agent = Agent[WriterContext](name="Writer", model=model or _model(),
                                 instructions=INSTRUCTIONS + "\n" + regulators.reading_rule(),
                                 model_settings=tool_turns(temperature, TURN_MAX_TOKENS), tools=WRITER_TOOLS,
                                 reset_tool_choice=False, tool_use_behavior=_writer_behavior())
    opening = writer_prompt(c, others)
    c.started = time.time()
    try:
        # A call to a tool the turn did not offer goes back to the model as an
        # error; one to a research tool that closed during the turn raises
        # (below).
        result = await Runner.run(agent, opening, context=c, max_turns=max_turns,
                                  run_config=RunConfig(tool_not_found_behavior="return_error_to_model"))
        if not c.done:
            # It answered in text instead of submitting: the same finish.
            await _finish(agent, c, result.to_input_list())
    except MaxTurnsExceeded as exc:
        if not c.done:
            await _finish(agent, c, _history(exc, opening))
    except ModelBehaviorError as exc:
        # A research tool offered when the turn began and closed by the time
        # its call runs (research_open closes on its share of the time, and the
        # model can take that long to answer): openai-agents 0.24 raises this,
        # where a tool closed before the turn reads as not found and goes back
        # to the model. On staging (7O521E0Y0y's network walk, 2026-10-28)
        # "Tool search_literature is currently disabled for agent Writer"
        # failed the whole walk. Asked for its statements like a Writer whose
        # turns ran out -- with any other misbehaviour too, since the finish
        # offers no tool at all.
        logger.warning("[writer] %s: %s; asking for the statements", _part(c), exc)
        if not c.done:
            await _finish(agent, c, _history(exc, opening))
    except Exception as exc:                                          # noqa: BLE001
        logger.warning("[writer] the loop ended early: %s", exc)
        c.loop_error = "%s: %s" % (type(exc).__name__, str(exc)[:200])
    logger.info("[writer] %s, asked for %d-%d statements and %d papers: %d searches (%d found nothing "
                "new), %d reads, %d submits, %s", _part(c), c.count[0], c.count[1], c.citations,
                len(c.searches),
                sum(1 for t in c.trace if t.get("tool") == "search_literature" and not t.get("new")),
                sum(1 for t in c.trace if t.get("tool") == "read_paper"), c.submits,
                "accepted" if c.done else "not accepted")
    return c
