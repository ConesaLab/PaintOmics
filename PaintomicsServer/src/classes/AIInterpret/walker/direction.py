"""Check 3: direction logic on the regulators a statement leans on.

A feedback reporter (Cish, Socs3, Dusp1, Nfkbia ...) is induced by its own
pathway, so its fall says the pathway is down. A true inhibitor (Pten, Tsc2,
Cbl ...) is a brake, so its fall says the pathway is up. The example walk once
read a falling Cish as "derepressed JAK-STAT signalling" -- the inhibitor
rule applied to a reporter.

Code decides the direction the data implies (walker/regulators.py knows each
gene's class; the sign of its largest value is the data's direction). A model
is asked only what code cannot read: which direction the statement's words
claim for the pathway, and whether the statement would still read as true
with the regulator's values reversed -- the counter-hypothesis. A claim that
contradicts the implied direction is sent back once and then dropped; a
statement that fits the values and their opposite alike is flagged as saying
nothing about the data.

Only a regulator the user flagged relevant has a data direction. The walk's
one piece of arithmetic on the user's values is their relevance flag
(overlay.py); the sign of a value the user called unchanged is noise, and read
as a direction it sent good statements back. Job 7O521E0Y0y (hsa05219,
2026-10-28) lost 4 of its 5 dropped statements that way: "reads the same with
RB1's values reversed" (RB1 logFC -0.45, not relevant) twice, "RB1 ... its fall
reports the pathway up, not down" on a statement that only said TP53 and RB1
are down, "MDM2 ... its fall reports the pathway down" (MDM2 +0.45, not
relevant); an earlier walk dropped "MDM2 is essentially unchanged (-0.08, not
relevant)" as reading the same reversed -- which a gene called flat always
does. A regulator whose cited layers are all not relevant is skipped like one
with no sign: no call is made about it and nothing is objected to.
"""
from __future__ import annotations

import concurrent.futures
import logging
import time

from src.classes.AIInterpret import llm_client
from src.classes.AIInterpret.walker import card as card_mod
from src.classes.AIInterpret.walker import overlay as ov_mod
from src.classes.AIInterpret.walker import regulators
from src.classes.AIInterpret.walker import verify

logger = logging.getLogger(__name__)

CLAIM_SCHEMA = {
    "type": "object",
    "properties": {"claimed": {"type": "string", "enum": ["up", "down", "none"]}, "quote": {"type": "string"}},
    "required": ["claimed", "quote"], "additionalProperties": False,
}
FIT_SCHEMA = {
    "type": "object",
    "properties": {"consistent": {"type": "boolean"}, "note": {"type": "string"}},
    "required": ["consistent", "note"], "additionalProperties": False,
}
CLAIM_BRIEF = (
    "You read one interpretation statement from a multi-omics analysis. Answer which direction of ACTIVITY the "
    "statement claims for the named pathway: up (more active, derepressed, engaged), down (less active, "
    "suppressed, shut off) or none (the statement makes no claim about that pathway's activity, or only "
    "describes the gene's own values). Quote the words that carry the claim, or an empty string for none. "
    "Judge only what is written."
)
FIT_BRIEF = (
    "You check whether an interpretation statement is consistent with the values shown for one gene, given the "
    "gene's known role. Answer consistent true when the statement's reading of that gene follows from these "
    "values and the role; false when the values point the other way or the statement asserts a direction the "
    "values do not show. One line of note."
)
TEMPERATURE = 0.1
# verdict["unchecked"]: why a regulator's check has no answer -- the stage's
# deadline left no time for a call or the call gave up on it, or the AI
# service answered with an error or with nothing readable.
UNCHECKED_OUT_OF_TIME = "the direction check's time budget was spent"
UNCHECKED_NO_ANSWER = "the AI service did not answer the direction check"


class OutOfTime(Exception):
    """A direction call was not made, or gave up, because the stage's
    deadline had no time left for it."""


def data_direction(layer):
    """+1, -1 or 0: the sign of the largest-magnitude value of a layer. A
    p-value or q-value column gives none (overlay.signed_values): every one is
    positive, and job u36I21KMxV's adj.p.Value layer would have read "up" on
    every gene. A layer of nothing else is 0, so no regulator check runs on it.
    In a table that also holds a fold change, only the fold change speaks
    (overlay.layer_sign)."""
    return ov_mod.layer_sign(layer)


def panel_hits(stmt, walker):
    """The regulators of the panel among a statement's cites: one hit per gene,
    with its first cited layer the user flagged relevant that has a direction
    (data_direction not 0). A gene whose cited layers are all not relevant,
    or carry no sign, is no hit (see the module docstring)."""
    hits = {}
    for cite in stmt.get("cites") or []:
        if not isinstance(cite, (list, tuple)) or len(cite) != 2:
            continue
        node_id = verify.resolve_node(cite[0], walker)
        if node_id is None:
            continue
        layers = [l for l in walker.overlay.layers.get(node_id, []) if l["omic"].lower() == str(cite[1]).lower()]
        if not layers:
            continue
        row = regulators.panel_row(walker.label(node_id))
        for layer in layers:
            if row is None:
                row = regulators.panel_row(layer.get("member"))
        if row is None:
            continue
        if node_id in hits:
            continue
        # The first relevant layer that HAS a direction: a member with only
        # a p-value (sign 0) came first and hid one of the same omic whose
        # fold change gave it, and the regulator went unchecked.
        layer, sign = next(((l, data_direction(l)) for l in layers
                            if l.get("relevant") and data_direction(l) != 0), (None, 0))
        if layer is None:
            continue
        hits[node_id] = {"node": node_id, "gene": walker.label(node_id), "row": row, "layer": layer, "sign": sign}
    return list(hits.values())


def _value_kind_of(overlay, node_id):
    """card.value_kind_text for the omics of a node's layers that hold
    p-values or q-values; "" when none does."""
    omics = {layer["omic"] for layer in overlay.layers.get(node_id, [])}
    return card_mod.value_kind_text([e for e in getattr(overlay, "value_kind", None) or [] if e["omic"] in omics])


def _statement_text(stmt):
    return "claim: %s\nprose: %s" % (stmt.get("claim") or "", stmt.get("prose") or "")


def _role(row):
    return ("a negative-feedback target of %s (induced by the pathway; its change reads WITH the pathway)"
            if row["class"] == "feedback" else
            "an upstream inhibitor of %s (a brake; its change reads AGAINST the pathway)") % row["pathway"]


def _gave_up(exc, budget_seconds):
    """Raise OutOfTime when a budgeted call gave up on its budget: that is not
    a failed call (no objection) but one that was never answered."""
    if budget_seconds is not None and llm_client.ran_out_of_budget(exc):
        raise OutOfTime(str(exc)) from exc


def claimed_direction(client, stmt, hit, temperature=TEMPERATURE, budget_seconds=None):
    """{claimed: up|down|none, quote}; None when the call fails. Raises
    OutOfTime when the call gave up on `budget_seconds`."""
    prompt = ("PATHWAY: %s\nREGULATOR NAMED IN THE STATEMENT: %s, %s\n\nSTATEMENT\n%s" % (
        hit["row"]["pathway"], hit["gene"], _role(hit["row"]), _statement_text(stmt)))
    try:
        out = client.complete_json([{"role": "system", "content": CLAIM_BRIEF}, {"role": "user", "content": prompt}],
                                   "direction_claim", CLAIM_SCHEMA, lambda text: None, max_tokens=200,
                                   temperature=temperature, budget_seconds=budget_seconds)
    except Exception as exc:                                          # noqa: BLE001
        _gave_up(exc, budget_seconds)
        logger.warning("[direction] the claim call failed", exc_info=True)
        return None
    if not isinstance(out, dict) or out.get("claimed") not in ("up", "down", "none"):
        return None
    return {"claimed": out["claimed"], "quote": str(out.get("quote") or "")[:200]}


def fits_values(client, stmt, hit, layer_text, temperature=TEMPERATURE, budget_seconds=None, value_kind=""):
    """{consistent: bool, note}; None when the call fails. Raises OutOfTime
    when the call gave up on `budget_seconds`. ``value_kind``: the card's line
    on the p-value or q-value layers among these values (card.value_kind_text),
    which this prompt, carrying no design card, would otherwise read as signed."""
    prompt = ("GENE: %s, %s\nVALUES OF %s (%s; the user's column labels):\n%s\n%s\nSTATEMENT\n%s" % (
        hit["gene"], _role(hit["row"]), hit["gene"], hit["layer"]["omic"], layer_text,
        ("VALUE KIND: %s\n" % value_kind) if value_kind else "", _statement_text(stmt)))
    try:
        out = client.complete_json([{"role": "system", "content": FIT_BRIEF}, {"role": "user", "content": prompt}],
                                   "direction_fit", FIT_SCHEMA, lambda text: None, max_tokens=200,
                                   temperature=temperature, budget_seconds=budget_seconds)
    except Exception as exc:                                          # noqa: BLE001
        _gave_up(exc, budget_seconds)
        logger.warning("[direction] the fit call failed", exc_info=True)
        return None
    if not isinstance(out, dict) or not isinstance(out.get("consistent"), bool):
        return None
    return {"consistent": out["consistent"], "note": str(out.get("note") or "")[:200]}


def _check_one_hit(client, stmt, hit, walker, budget):
    """Run the sequential claim -> fit -> flipped-fit checks for a single
    (statement, regulator hit) pair and return (verdict, hit_objections)."""
    row = hit["row"]
    implied = regulators.implied_direction(row, hit["sign"])
    verdict = {"gene": hit["gene"], "pathway": row["pathway"], "class": row["class"],
               "data_sign": hit["sign"], "implied": implied, "claimed": None, "quote": "",
               "fits": None, "fits_flipped": None, "consistent": True, "insensitive": False}
    hit_objections = []
    claim = fit = flipped = None
    # The cited layer is shown whatever the member cap: its values
    # are the ones data_sign was read from.
    text = walker.overlay.layer_text(hit["node"], keep=[hit["layer"]])
    kinds = _value_kind_of(walker.overlay, hit["node"])
    try:
        claim = claimed_direction(client, stmt, hit, budget_seconds=budget())
        fit = fits_values(client, stmt, hit, text, budget_seconds=budget(), value_kind=kinds)
        flipped = fits_values(client, stmt, hit,
                              walker.overlay.layer_text(hit["node"], flip=True, keep=[hit["layer"]]),
                              budget_seconds=budget(), value_kind=kinds)
        if claim is None or fit is None or flipped is None:
            verdict["unchecked"] = UNCHECKED_NO_ANSWER
    except OutOfTime:
        verdict["unchecked"] = UNCHECKED_OUT_OF_TIME
    if claim is not None:
        verdict["claimed"], verdict["quote"] = claim["claimed"], claim["quote"]
        if claim["claimed"] != "none" and claim["claimed"] != implied:
            verdict["consistent"] = False
            hit_objections.append("%s is %s: its %s reports the pathway %s, not %s" % (
                hit["gene"], _role(row), "fall" if hit["sign"] < 0 else "rise", implied, claim["claimed"]))
    if fit is not None:
        verdict["fits"] = fit["consistent"]
    if flipped is not None:
        verdict["fits_flipped"] = flipped["consistent"]
    if fit is not None and flipped is not None and fit["consistent"] and flipped["consistent"]:
        verdict["insensitive"] = True
        hit_objections.append("the statement reads the same with %s's values reversed: state what the "
                              "values show and which way they point" % hit["gene"])
    if fit is not None and not fit["consistent"] and verdict["consistent"]:
        verdict["consistent"] = False
        verdict["fit_note"] = fit.get("note") or ""
        hit_objections.append("the statement does not follow from %s's values: %s" % (hit["gene"], fit["note"]))
    if hit_objections:
        verdict["objections"] = list(hit_objections)
    return verdict, hit_objections


def direction_check(client, statements, walker, deadline=None):
    """(verdicts, objections) over the statements that cite a panel regulator.

    verdicts[n] = [{gene, pathway, class, data_sign, implied, claimed, quote,
    fits, fits_flipped, consistent, insensitive, objections}]; objections[n] =
    the sentences sent back to the Writer, each also on the verdict of the
    regulator it is about. A statement with no panel gene has no
    entry. A call that is not answered raises no objection, and its verdict
    carries `unchecked` with the reason, so a caller can tell "no objection"
    from "not answered".

    Every call gives up by `deadline`, a 429's wait included. A call the
    deadline leaves under llm_client.MIN_CALL_SECONDS for is not made, nor
    any after it (UNCHECKED_OUT_OF_TIME); one that fails or answers nothing
    readable is UNCHECKED_NO_ANSWER."""
    def budget():
        """Seconds left for the next call; OutOfTime when too few."""
        if deadline is None:
            return None
        left = deadline - time.time()
        if left < llm_client.MIN_CALL_SECONDS:
            raise OutOfTime("no time left for the call")
        return left

    all_hits = [(stmt, hit_idx, hit) for stmt in statements
                for hit_idx, hit in enumerate(panel_hits(stmt, walker))]
    if not all_hits:
        return {}, {}

    verdicts, objections = {}, {}

    def record(stmt_n, verdict, hit_objections):
        verdicts.setdefault(stmt_n, []).append(verdict)
        if hit_objections:
            objections.setdefault(stmt_n, []).extend(hit_objections)

    if len(all_hits) == 1:
        stmt, _hit_idx, hit = all_hits[0]
        verdict, hit_objections = _check_one_hit(client, stmt, hit, walker, budget)
        record(stmt["n"], verdict, hit_objections)
        return verdicts, objections

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        futures = [(stmt["n"], hit_idx, executor.submit(_check_one_hit, client, stmt, hit, walker, budget))
                   for stmt, hit_idx, hit in all_hits]
        for stmt_n, hit_idx, future in futures:
            verdict, hit_objections = future.result()
            results.append((stmt_n, hit_idx, verdict, hit_objections))
    results.sort(key=lambda item: (item[0], item[1]))
    for stmt_n, _hit_idx, verdict, hit_objections in results:
        record(stmt_n, verdict, hit_objections)
    return verdicts, objections


def _reason(v):
    """One verdict's failure in words: a reversed reading, a claim against the
    implied direction, or a claim in the right direction that the values do
    not support (the fit step)."""
    if v["insensitive"]:
        return "reads the same with the values reversed"
    if v["claimed"] != v["implied"]:
        return "the statement claims %s where %s implies %s" % (v["claimed"], v["gene"], v["implied"])
    note = v.get("fit_note") or ""
    return "the statement does not follow from %s's values%s" % (v["gene"], ": " + note if note else "")


def gate(verdicts, dropped):
    """The gate dict from the final verdicts and the statements dropped here."""
    rows = [v for group in verdicts.values() for v in group]
    if not rows:
        return {"pass": True, "not_applicable": True, "checked": 0, "consistent": 0, "insensitive": 0,
                "unchecked": 0, "dropped": dropped,
                "why": "the check dropped every statement that cited a regulator of the panel" if dropped
                else "no statement cites a regulator of the panel"}
    # A regulator whose check went unanswered is neither checked nor
    # consistent; one that objected before that still counts against the gate.
    unanswered = [v for v in rows if v.get("unchecked") and v["consistent"] and not v["insensitive"]]
    asked = [v for v in rows if not (v.get("unchecked") and v["consistent"] and not v["insensitive"])]
    unasked = len(unanswered)
    why_unasked = "; ".join(sorted({v["unchecked"] for v in unanswered}))
    if not asked:
        # Statements it dropped are the check at work: not "not applicable".
        return {"pass": True, "not_applicable": not dropped, "checked": 0, "consistent": 0, "insensitive": 0,
                "unchecked": unasked, "dropped": dropped,
                "why": ("%d not checked: %s" % (unasked, why_unasked)) if dropped else why_unasked}
    consistent = sum(1 for v in asked if v["consistent"] and not v["insensitive"])
    insensitive = sum(1 for v in asked if v["insensitive"])
    out = {"pass": consistent == len(asked), "not_applicable": False, "checked": len(asked), "consistent": consistent,
           "insensitive": insensitive, "unchecked": unasked, "dropped": dropped, "why": ""}
    reasons = []
    if not out["pass"]:
        bad = [v for v in asked if not v["consistent"] or v["insensitive"]]
        reasons.append("; ".join("%s (%s): %s" % (v["gene"], v["pathway"], _reason(v)) for v in bad))
    if unasked:
        reasons.append("%d not checked: %s" % (unasked, why_unasked))
    out["why"] = "; ".join(reasons)
    return out
