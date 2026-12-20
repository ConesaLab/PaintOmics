"""The Narrator: one model call that writes a Results section from the kept
statements only, every sentence tagged with its statement and legs; code
checks every number and leg (verify.verify_results). One repair, then the
story is dropped and the statements stand alone.
"""
from __future__ import annotations

import json
import logging
import time

from src.classes.AIInterpret import llm_client
from src.classes.AIInterpret.walker.verify import SENTENCE_RE, is_placeholder

logger = logging.getLogger(__name__)

# No planning field. #203 put a "plan" string first, for the planning
# DeepSeek writes into the first string field under guided JSON decoding (5 of
# 19 stored summaries held it), and it broke large sections in production: on
# 7O521E0Y0y's network walk with 20 kept statements (2026-10-28) the first
# draft wrote a 4,321-character plan and "..." for the summary and all 40
# paragraphs, and the repair a 10,356-character plan and one "..." paragraph
# ("1 words; between 800 and 3000"), so the Results were dropped where the
# 12-statement walk of the same job had passed before #203. The planning that
# still lands in the summary is pruned (verify.drop_meta_sentences), and an
# answer of placeholders is asked again (placeholder_answer).
#
# A cap on every free-text field. Pruning the brief out of the summary bounds
# what a reader sees, not what the model writes: on the final re-walk of
# iwfy4Udv2m (mouse aorta RNA-seq, network walk, 19 statements kept,
# 2026-10-29) the first call ran 95 s and returned 61,216 characters, its
# summary restating the brief in a loop ("We never used the walker's words
# seed, jump or walk; ... We quoted values exactly ...") until the 14,250-token
# cap cut the JSON off unreadable; the retry had 18 s left and the walk stored
# no Results. #204 left the fields uncapped on the guess that guided decoding
# may not honour a maxLength. It does: on the production gateway (CSIC LiteLLM,
# vLLM, DeepSeek-V4-Flash-0731) a strict schema with maxLength 40 and 120 under
# a request for a 400-word summary parsed 2 of 2 times, the summary exactly 120
# characters. The caps sit well above every field of the 53 Results sections
# the 2026-10-28/29 survey stored (title 196, summary 1,146, paragraph 1,708
# characters and 225 words at most) and above a paragraph's share of the word
# budget (service.WORDS_PER_STATEMENT_MAX, 150 words, about 1,150 characters
# at the 7.6 characters a stored word takes with its [eN] and values), and at
# the runaway's 4.3 characters a token a capped field costs at most about 70,
# 470 and 930 tokens of the 2,500 the smallest section is given. A field
# guided decoding stops at its cap ends mid-sentence; narrate() cuts it back
# (trim_at_cap). An endpoint that rejects the schema, caps and all, with a 400
# is asked without one, for the rest of the process (llm_client.complete), and
# has no cap; the caps are read nowhere else.
TITLE_MAX_CHARS = 300
SUMMARY_MAX_CHARS = 2000
PARAGRAPH_MAX_CHARS = 4000
RESULTS_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "maxLength": TITLE_MAX_CHARS},
        "summary": {"type": "string", "maxLength": SUMMARY_MAX_CHARS},
        "paragraphs": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "from_statement": {"type": ["integer", "null"]},
                    "legs": {"type": "array", "items": {"type": "integer"}},
                    "text": {"type": "string", "maxLength": PARAGRAPH_MAX_CHARS},
                },
                "required": ["from_statement", "legs", "text"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["title", "summary", "paragraphs"],
    "additionalProperties": False,
}
BRIEF = (
    "You write the Results section of a paper from a graph walk over a pathway or a whole interaction "
    "network. Facts come only from "
    "the kept statements; compose fresh, original prose strictly from KEPT STATEMENTS and PAPERS without "
    "repeating unkept phrasing or raw wording from outside KEPT STATEMENTS. Write it as a paper reports "
    "results, not as a tour of the "
    "walk: name the genes and proteins (\"Itpr1, Itpr2 and Itpr3\", \"the IP3 receptors\"), never call a "
    "set of genes a cluster, and never use the walker's words seed, jump or the walk; code removes a "
    "sentence that does. Rules:\n"
    "- Exactly %d paragraphs carry facts, one per kept statement, in walk order, each tagged "
    "from_statement = that statement's n, with the legs it rests on. Explain how these genes connect "
    "under the experiment design.\n"
    "- Between them you may add at most %d connective paragraphs of one sentence each, tagged from_statement "
    "null: they may only say what a drawn edge or the design card says, and contain no value and no paper.\n"
    "- Quote values exactly as they appear in the chain, with sign and two decimals, and cite legs as "
    "[eN], layers as [node · layer], papers as [N] only where the statement did. Every paper a statement "
    "cites appears as [N] in its paragraph, next to the claim it supports; PAPERS lists what a reader of "
    "each paper confirmed it states, so give the literature its full weight there.\n"
    "- In the title and summary, match verb strength to STATEMENT TIER GUIDANCE: only genes backed by a "
    "tier \"mechanism\" statement (and the perturbation itself only when anchor mechanism backing is "
    "confirmed) may take mechanistic verbs (drives, activates, represses, induces, inhibits, regulates); "
    "claims and genes backed only by \"association\" statements must use associational/change wording "
    "(rose, fell, accompanied, shifted, was higher/lower).\n"
    "- Write fresh prose solely for what KEPT STATEMENTS record; never mention unkept claims. Past tense, "
    "no hedging words the statements do not use.\n"
    "- An omic the design card lists as unlabeled has no time points: describe its values by column (c1..cN) "
    "and give them no early, late, baseline, peak or over-time word, even in a sentence about another gene.\n"
    "- Length %d to %d words."
)


def prune_connectives(results):
    """Drop the connective paragraphs that broke their rule (a value or a paper
    in a paragraph that belongs to no statement). They carry no facts by
    definition, so removing one loses nothing the checks allow, and one stray
    number in a bridge sentence no longer sinks a whole Results section.
    Returns how many were dropped."""
    from src.classes.AIInterpret.walker import verify
    kept, dropped = [], 0
    for paragraph in results.get("paragraphs") or []:
        if not isinstance(paragraph, dict):
            kept.append(paragraph)                # verify_results objects to it
            continue
        text = str(paragraph.get("text") or "")
        if paragraph.get("from_statement") is None and (
                verify.quoted_values(text) or verify.cited_refs(text)):
            dropped += 1
            continue
        kept.append(paragraph)
    results["paragraphs"] = kept
    return dropped


def placeholder_answer(out):
    """Whether at least half of an answer's paragraphs are placeholders
    (verify.is_placeholder): the section was skipped, and the answer is asked
    again. Fewer still fail verify_results, which covers no statement with
    one. No paragraphs at all is the verifier's "no paragraphs", as before."""
    texts = [p.get("text") for p in out.get("paragraphs") or [] if isinstance(p, dict)]
    return bool(texts) and 2 * sum(1 for text in texts if is_placeholder(text)) >= len(texts)


def trim_at_cap(text, cap):
    """``text`` cut back to the end of its last complete sentence when it is
    exactly ``cap`` characters long, or None when no sentence of it is
    complete; any other text comes back as it was, byte for byte.

    Guided decoding never writes past a maxLength, so a field exactly at its
    cap was stopped there, mid-sentence; its last sentence goes. A field over
    its cap came from an endpoint that took no schema (complete_json's
    fallback) and wrote it whole, so it is left to the checks, as before.
    Sentences end where verify.sentences splits them (SENTENCE_RE), and the
    text before the last split is kept as written, spacing included."""
    if not isinstance(text, str) or len(text) != cap:
        return text
    ends = [match.start() for match in SENTENCE_RE.finditer(text)]
    return text[:ends[-1]] if ends else None


def trim_capped_fields(out):
    """Cut the summary and each paragraph text of a parsed answer that reached
    its cap back to its last complete sentence (trim_at_cap), in place. A
    summary with no complete sentence becomes "", which the page shows as no
    summary; such a paragraph is left as it is, for verify_results to refuse
    or the code repair to replace like any other uncovering paragraph. The
    title is not cut: it is one sentence, and the title gate judges it."""
    trimmed = []
    if isinstance(out.get("summary"), str):
        summary = trim_at_cap(out["summary"], SUMMARY_MAX_CHARS)
        if summary != out["summary"]:
            out["summary"] = summary or ""
            trimmed.append("summary")
    for i, paragraph in enumerate(out.get("paragraphs") or [], 1):
        if isinstance(paragraph, dict):
            text = paragraph.get("text")
            cut = trim_at_cap(text, PARAGRAPH_MAX_CHARS)
            if cut != text:
                trimmed.append("paragraph %d" % i)
                if cut is not None:
                    paragraph["text"] = cut
    if trimmed:
        logger.warning("[walker] the Narrator's %s reached its cap; cut back to its last complete sentence "
                       "where it had one", ", ".join(trimmed))


class OutOfTime(Exception):
    """The Narrator's time ran out before it had a readable answer."""


class Unanswered(Exception):
    """The Narrator's call failed with time left -- the gateway refused every
    retry (rate_limited), errored, or timed out on its own: not the clock,
    and not an answer that failed its checks."""

    def __init__(self, message, rate_limited=False):
        super().__init__(message)
        self.rate_limited = rate_limited


def _stmt_genes(stmt):
    if stmt.get("_genes"):
        return [str(g) for g in stmt["_genes"] if g]
    genes = []
    for cite in stmt.get("cites") or []:
        if isinstance(cite, (list, tuple)) and cite and cite[0]:
            genes.append(str(cite[0]))
    return genes


def _tier_guidance(kept, anchor):
    mech = [s for s in kept if (s.get("tier") or "association") == "mechanism"]
    if not mech:
        return ("No kept statement has mechanism backing. In the title and summary, use strictly "
                "associational or change wording (rose, fell, accompanied, shifted, was higher/lower); "
                "do not use mechanistic verbs (drives, activates, represses, induces, inhibits, regulates).")
    mech_genes = sorted({g for s in mech for g in _stmt_genes(s)})
    assoc_only_genes = sorted({g for s in kept if (s.get("tier") or "association") != "mechanism"
                               for g in _stmt_genes(s)} - set(mech_genes))
    has_anchor_mech = bool(anchor and anchor.get("in_graph") and any(s.get("near_anchor") for s in mech))
    lines = []
    anchor_gene = (anchor or {}).get("gene")
    if has_anchor_mech and anchor_gene:
        lines.append("Perturbation (%s): mechanism backing near the anchor is present — mechanistic verbs "
                     "describing what %s perturbation did are permitted." % (anchor_gene, anchor_gene))
    else:
        target = anchor_gene or "the perturbation"
        lines.append("Perturbation (%s): NO mechanism backing touches the anchor — in the title and summary, "
                     "describe what changed after %s (rose, fell, shifted, accompanied) rather than saying "
                     "the perturbation drove, activated, repressed, induced, or caused anything."
                     % (target, target))
    if mech_genes:
        lines.append("Genes with mechanism backing (mechanistic verbs like drives/activates/represses allowed): %s."
                     % ", ".join(mech_genes))
    if assoc_only_genes:
        lines.append("Genes with association-only backing (use rose, fell, accompanied, shifted — NOT "
                     "mechanistic verbs — in title and summary): %s." % ", ".join(assoc_only_genes))
    return "\n".join(lines)


def narrate(client, card_text, kept, chain_text, papers_text, words=(150, 450),
            objections=None, temperature=0.3, deadline=None, anchor=None):
    """The Results dict, or None when the call fails. Raises OutOfTime when
    `deadline` passed, or the call gave up on it, before a readable answer,
    and Unanswered when the last attempt's call failed with time left, or
    when the answers it had were placeholders.

    The token budget follows the word budget: a network Results section of up to
    900 words is about 1,300 tokens of prose plus the JSON around it, and the
    2,500-token budget the pathway section needs cut one off mid-object, which
    left the job with no Results at all.

    An answer half of whose paragraphs are placeholders is asked again
    (placeholder_answer); a placeholder summary comes back empty; keys the
    schema does not name (a "plan") are dropped; a summary or paragraph cut
    at its cap is cut back to its last complete sentence (trim_capped_fields)."""
    prompt = ("DESIGN CARD\n%s\n\nCHAIN\n%s\n\nKEPT STATEMENTS\n%s\n\n"
              "STATEMENT TIER GUIDANCE\n%s\n\nPAPERS\n%s" % (
                  card_text, chain_text,
                  json.dumps([{"n": s["n"], "tier": s.get("tier") or "association",
                               "near_anchor": bool(s.get("near_anchor")),
                               "claim": s.get("claim"), "prose": s.get("prose"),
                               "legs": s.get("legs"), "cites": s.get("cites"), "papers": s.get("papers")}
                              for s in kept], ensure_ascii=False, indent=1),
                  _tier_guidance(kept, anchor),
                  papers_text or "none"))
    if objections:
        prompt += "\n\nYOUR PREVIOUS DRAFT FAILED THESE CHECKS; fix every one:\n- " + "\n- ".join(objections)
    max_tokens = max(2500, int(words[1] * 5))
    max_connectives = min(5, max(0, len(kept) - 1))
    per_para = max(55, min(115, int(words[1] * 0.80 / max(1, len(kept)))))
    brief = (BRIEF % (len(kept), max_connectives, words[0], words[1])) + (
        "\n- Keep each statement paragraph concise (around %d words or fewer, preserving every cited "
        "[eN], [node · layer], exact signed value, and [N] paper) so the total stays strictly under %d words."
        % (per_para, words[1])
    )
    failure, placeholders = None, 0
    for _attempt in range(2):                 # one more try when the reply is unreadable
        budget = None if deadline is None else deadline - time.time()
        if budget is not None and budget < llm_client.MIN_CALL_SECONDS:
            raise OutOfTime("the run was due before the Narrator could answer")
        try:
            out = client.complete_json(
                [{"role": "system", "content": brief}, {"role": "user", "content": prompt}],
                "results_section", RESULTS_SCHEMA, llm_client.embedded_json, max_tokens=max_tokens,
                temperature=temperature, budget_seconds=budget)
            failure = None
        except Exception as exc:                                      # noqa: BLE001
            out, failure = None, exc
        if isinstance(out, dict) and isinstance(out.get("paragraphs"), list):
            if placeholder_answer(out):
                logger.warning("[walker] the Narrator answered with placeholder paragraphs; asking again")
                out, placeholders = None, placeholders + 1
                continue
            out = {key: out[key] for key in RESULTS_SCHEMA["properties"] if key in out}
            trim_capped_fields(out)
            if "summary" in out and is_placeholder(out["summary"]):
                out["summary"] = ""
            return out
    if failure is not None and deadline is not None and llm_client.ran_out_of_budget(failure):
        raise OutOfTime("the Narrator's call gave up at the run's deadline")
    if failure is None and placeholders:
        # Not "failed its checks": nothing was written to check.
        raise Unanswered("the Narrator answered with placeholders")
    if failure is not None:
        raise Unanswered("the Narrator's call failed: %s" % failure, rate_limited=llm_client.rate_limited(failure))
    return None
