"""The walk: six tools, the rules code enforces, and the log that makes a run
replayable.

The model (or a scripted policy) calls ``scan``, ``plan``, ``step``, ``jump``,
``note`` and ``stop`` on a ``Walker``. Every call is logged as a turn with the
exact answer text; every neighbour shown is logged as *seen*; a refusal costs
nothing and repeats what the caller may choose from. Candidate order is
deterministic (r, heat, label), so the same inputs print the same text and a
replayed transcript reproduces the chain.
"""
from __future__ import annotations

import logging
from collections import OrderedDict
from dataclasses import dataclass, field

from src.classes.AIInterpret.walker import heat as heat_mod
from src.classes.AIInterpret.walker import verify
from src.classes.AIInterpret.walker.heat import ANCHOR_RADIUS
from src.classes.AIInterpret.walker.overlay import layer_sign
from src.classes.AIInterpret.walker.tiers import edge_tier, is_currency

logger = logging.getLogger(__name__)

# steps_per_seed: the least a plan may give each seed. The universal walk is
# the job's interpretation, and its first model run planned 12 steps for 12
# seeds -- a tour of seeds with one step each, not a walk.
PATHWAY_PARAMS = {"sep": 1, "max_seeds": 8, "candidates": 12, "ceiling": 40,
                  "names_shown": 30, "degree_cap": None, "min_steps": 3, "steps_per_seed": 1}
NETWORK_PARAMS = {"sep": 2, "max_seeds": 16, "candidates": 40, "ceiling": 120,
                  "names_shown": 30, "degree_cap": 99, "min_steps": 3, "steps_per_seed": 3}
NOTE_MAX_CHARS = 400
SCAN_RADII = (1, 2, 3)


def sign_glyph(sign):
    """+, − or ? for an edge sign; the one definition every module prints."""
    return "+" if sign > 0 else ("−" if sign < 0 else "?")


def _short(label):
    label = str(label).replace("mmu-", "")
    return label if len(label) <= 28 else label[:26] + "…"


@dataclass
class Leg:
    n: int
    kind: str                      # "step" | "jump"
    src: str
    dst: str
    reading: str
    reason: str
    edge: dict | None = None       # {db, pathway, name, subtype, sign, dir}

    def to_dict(self):
        return {"n": self.n, "kind": self.kind, "from": self.src, "to": self.dst,
                "reading": self.reading, "reason": self.reason, "edge": self.edge}


@dataclass
class Walker:
    """One walk over one graph. Construct, then call the tool methods."""
    network: object
    overlay: object
    scope: str                                   # "network" or a pathway tag
    params: dict = field(default_factory=lambda: dict(PATHWAY_PARAMS))
    ranked: list | None = None                   # rows of the graph scan
    plan: dict | None = None
    current: str | None = None
    chain: list = field(default_factory=list)
    closed: set = field(default_factory=set)     # (src, dst) walked
    visited: set = field(default_factory=set)
    seen: OrderedDict = field(default_factory=OrderedDict)   # id -> [after leg n, ...]
    notes: list = field(default_factory=list)
    turns: list = field(default_factory=list)
    budget: dict = field(default_factory=lambda: {"steps": 0, "jumps": 0, "notes": 0})
    stop_reason: str | None = None
    stop_reading: str | None = None
    loop_error: str | None = None                # the model loop ended on this exception
    done: bool = False
    scans: int = 0
    refusals: int = 0
    steps_here: int = 0                          # steps taken since the last plan or jump
    segments: list = field(default_factory=list)  # one per seed walked by its own walker: seed, legs
    on_turn: object = None                       # called with the walker after every logged turn
    dist: dict | None = None                     # node -> steps from the anchor, when the run is anchored
    anchor: dict | None = None                   # {gene, node, direction, ...} or None
    # Per walker, never shared as ``visited`` is: the nodes whose layers an
    # answer printed (_show_node), and whose heat any answer printed (_show_node
    # and both scans). _invented reads values from the first, heats from both.
    layers_shown: set = field(default_factory=set)
    heats_shown: set = field(default_factory=set)
    # False while a scripted policy runs (policies._scripted), whose readings
    # are layer lines it copied: nothing for _invented to catch, and on a
    # network walk's catalog the check is what made the structure null take
    # 335 s (heat4). The policy puts it back when it returns.
    guard_values: bool = True

    # ------------------------------------------------------------ helpers
    def label(self, node_id):
        node = self.network.nodes.get(node_id)
        return _short(node["label"]) if node else node_id

    def _log(self, tool, args, answer, refused=False):
        self.turns.append({"t": len(self.turns), "tool": tool, "args": args,
                           "answer": answer, "refused": refused})
        if refused:
            self.refusals += 1
        if self.on_turn is not None:
            try:
                self.on_turn(self)
            except Exception:                                         # noqa: BLE001
                logger.warning("[walker] on_turn callback failed", exc_info=True)
        return answer

    def _refuse(self, tool, args, why):
        return self._log(tool, args, "REFUSED · " + why + " Nothing spent.", refused=True)

    def _resolve(self, name, pool):
        """A node id or label (case-insensitive, with or without the mmu- prefix)
        among ``pool`` ids; None when nothing matches."""
        wanted = str(name or "").strip()
        if not wanted:
            return None
        if wanted in pool:
            return wanted
        low = wanted.lower().replace("mmu-", "")
        for node_id in pool:
            node = self.network.nodes.get(node_id, {})
            label = str(node.get("label", "")).lower().replace("mmu-", "")
            if label == low or node_id.lower() == low or node_id.split(":", 1)[-1].lower() == low:
                return node_id
        # a box label like "Foxo6, Foxo4, Foxo1" may be given by one member
        for node_id in pool:
            label = str(self.network.nodes.get(node_id, {}).get("label", "")).lower()
            if low in [part.strip() for part in label.split(",")]:
                return node_id
        return None

    def neighbour_rows(self, node_id=None):
        """The neighbours of a node (hubs excluded), ordered r, heat, label,
        each with the edge's sign, direction and whether it is still open."""
        node_id = node_id or self.current
        rows = []
        for w in self.network.neighbours(node_id):
            if w in self.overlay.capped or is_currency(w):
                continue
            edge, direction = self.network.edge_between(node_id, w)
            h = self.overlay.heat.get(w, {})
            rows.append({"id": w, "label": self.label(w),
                         "r": int(bool(self.overlay.r.get(w))) if w in self.overlay.measured else None,
                         "heat": round(h.get("heat", 0.0), 2), "sign": edge["sign"],
                         "dir": direction, "open": (node_id, w) not in self.closed,
                         "visited": w in self.visited,
                         "dist": self.dist.get(w) if self.dist else None})
        rows.sort(key=lambda r: (-(r["r"] or 0), -r["heat"], r["label"]))
        return rows

    def _edge_record(self, src, dst):
        edge, direction = self.network.edge_between(src, dst)
        tag = edge["tags"][0] if edge["tags"] else "?"
        db, _, pathway = tag.partition(":")
        record = {"db": db, "pathway": pathway, "name": self.network.pathway_name(tag),
                  "subtype": edge["subtype"], "sign": edge["sign"], "dir": direction,
                  "tags": len(edge["tags"])}
        record["tier"] = edge_tier(record)
        return record

    def _budget_line(self):
        return "budget · %d steps · %d jumps · %d notes left" % (
            self.budget["steps"], self.budget["jumps"], self.budget["notes"])

    def _show_node(self):
        """What a move answers with: the node's layers and its neighbours by
        name. Everything listed is logged as seen."""
        node_id = self.current
        h = self.overlay.heat.get(node_id, {})
        head = "%s · r=%s · heat %.2f (%d of %d neighbours relevant)" % (
            self.label(node_id),
            int(bool(self.overlay.r.get(node_id))) if node_id in self.overlay.measured else "—",
            h.get("heat", 0.0), h.get("x", 0), h.get("n", 0))
        rows = self.neighbour_rows(node_id)
        after = len(self.chain)
        for row in rows:
            self.seen.setdefault(row["id"], []).append(after)
        shown = rows[:self.params["names_shown"]]
        self.layers_shown.add(node_id)
        self.heats_shown.update([node_id] + [row["id"] for row in shown])
        cur_dir = layer_sign(*[l for l in self.overlay.layers.get(node_id, []) if l.get("relevant")])
        has_near_unread = bool(self.dist and any(
            r["r"] == 1 and r["open"] and not r["visited"]
            and r.get("dist") is not None and r["dist"] <= ANCHOR_RADIUS
            for r in rows))

        def _row_tags(row):
            tier = "mech" if self._edge_record(node_id, row["id"])["tier"] == 1 else "assoc"
            tags = ["%s %s" % (sign_glyph(row["sign"]), tier)]
            nb_layers = self.overlay.layers.get(row["id"], [])
            if cur_dir and row["sign"] in (1, -1):
                nb_dir = layer_sign(*[l for l in nb_layers if l.get("relevant")])
                if nb_dir:
                    tags.append("concordant" if row["sign"] == cur_dir * nb_dir else "discordant")
            rel_omics = len({l["omic"] for l in nb_layers if l.get("relevant")})
            if rel_omics:
                tags.append("%d omic%s" % (rel_omics, "" if rel_omics == 1 else "s"))
            if has_near_unread and (row.get("dist") is None or row["dist"] > ANCHOR_RADIUS):
                tags.append("out of anchor radius")
            if not row["open"]:
                tags.append("closed")
            if row["visited"]:
                tags.append("walked")
            return ", ".join(tags)

        # "heat 2.43", never a bare number beside the name: an r=0 neighbour
        # shows no layers, and a reading stepping onto one quoted the number
        # it had as the node's value (invented_values).
        names = " · ".join("%s r=%s heat %.2f%s [%s]" % (
            row["label"], "—" if row["r"] is None else row["r"], row["heat"],
            "" if row.get("dist") is None else " d=%d" % row["dist"],
            _row_tags(row)) for row in shown)
        more = "" if len(rows) <= len(shown) else " · %d more" % (len(rows) - len(shown))
        # The layers of the relevant open neighbours, so a reading can quote a
        # node's values BEFORE stepping onto it (the protocol's "candidates with
        # full layer text"); the rest are known by name, r and heat only.
        detail = []
        detail_limit = min(12, self.params["candidates"])
        for row in [r for r in rows if r["r"] == 1 and r["open"]][:detail_limit]:
            self.layers_shown.add(row["id"])
            self.heats_shown.add(row["id"])
            detail.append("  %s (r=1, heat %.2f):\n%s" % (
                row["label"], row["heat"], _indent(self.overlay.layer_text(row["id"]), "    ")))
        return "%s\nlayers:\n%s\nneighbours (%d): %s%s\n%s%s" % (
            head, _indent(self.overlay.layer_text(node_id)), len(rows), names, more,
            ("relevant neighbours' layers:\n" + "\n".join(detail) + "\n") if detail else "",
            self._budget_line())

    # ------------------------------------------------------------- tools
    def scan(self, scope="graph", radius=2):
        """The one scoring tool. scope="graph": every measured node ranked by
        heat with the seed candidates flagged. scope="here": the nodes within
        ``radius`` steps of the current node, with distance and first hop."""
        args = {"scope": scope, "radius": radius}
        if self.done:
            return self._refuse("scan", args, "The walk is over.")
        if scope == "graph":
            self.ranked = heat_mod.scan_graph(self.network, self.overlay,
                                              self.params["sep"], self.params["candidates"], self.dist)
            self.scans += 1
            cands = [r for r in self.ranked if r["candidate"]]
            lines = ["%d measured nodes ranked by heat; %d seed candidates (relevant, not "
                     "within %d edge(s) of a hotter candidate); ceiling %d steps" % (
                         len(self.ranked), len(cands), self.params["sep"], self.params["ceiling"])]
            for i, row in enumerate(cands, 1):
                lines.append("  candidate %d  %s · r=1 · heat %.2f (%d of %d) · degree %d%s" % (
                    i, row["label"], row["heat"], row["x"], row["n"], row["degree"],
                    "" if row.get("dist") is None else " · d=%d from %s" % (
                        row["dist"], (self.anchor or {}).get("gene", "the anchor"))))
            hot = [r for r in self.ranked if not r["candidate"]][:8]
            self.heats_shown.update(row["id"] for row in cands + hot)
            if hot:
                lines.append("  not candidates, hottest: " + " · ".join(
                    "%s r=%d heat %.2f%s" % (r["label"], r["r"], r["heat"],
                                        " (adjacent to %s)" % r["skipped"] if r["skipped"]
                                        else (" (hub)" if r["hub"] else "")) for r in hot))
            return self._log("scan", args, "\n".join(lines))
        if scope != "here":
            return self._refuse("scan", args, 'scope must be "graph" or "here".')
        if self.plan is None:
            return self._refuse("scan", args, 'scan(scope="here") needs a plan first.')
        try:
            radius = int(radius)
        except (TypeError, ValueError):
            radius = 0
        if radius not in SCAN_RADII:
            return self._refuse("scan", args, "radius must be 1, 2 or 3.")
        rows = heat_mod.scan_here(self.network, self.overlay, self.current, radius, self.visited)
        self.scans += 1
        lines = ["%d measured nodes within %d step(s) of %s, hottest first:" % (
            len(rows), radius, self.label(self.current))]
        self.heats_shown.update(row["id"] for row in rows[:12])
        for row in rows[:12]:
            lines.append("  %s · r=%d · heat %.2f (%d of %d) · %d step%s%s%s" % (
                row["label"], row["r"], row["heat"], row["x"], row["n"], row["distance"],
                "s" if row["distance"] > 1 else "",
                " via %s" % _short(row["via"]) if row["distance"] > 1 else "",
                " · walked" if row["walked"] else ""))
        return self._log("scan", args, "\n".join(lines))

    def plan_walk(self, seeds, steps, reason=""):
        """Fix the seeds, their order and the step budget; one jump per seed
        and one note per two steps follow; place the walker on the first seed."""
        args = {"seeds": list(seeds or []), "steps": steps, "reason": reason}
        if self.done:
            return self._refuse("plan", args, "The walk is over.")
        if self.plan is not None:
            return self._refuse("plan", args, "The plan is fixed; plan is called once.")
        if self.ranked is None:
            self.scan("graph")
        candidates = {r["id"]: r for r in self.ranked if r["candidate"]}
        chosen = []
        for name in seeds or []:
            node_id = self._resolve(name, candidates)
            if node_id is None:
                return self._refuse("plan", args, "%r is not a seed candidate; candidates are %s."
                                    % (name, ", ".join(candidates[c]["label"] for c in candidates)))
            if node_id not in chosen:
                chosen.append(node_id)
        if not chosen:
            return self._refuse("plan", args, "Choose at least one seed.")
        if len(chosen) > self.params["max_seeds"]:
            return self._refuse("plan", args, "At most %d seeds here." % self.params["max_seeds"])
        if self.dist:
            # anchored: the walk starts in the perturbed gene's neighbourhood
            distances = {c: candidates[c].get("dist") for c in candidates if candidates[c].get("dist") is not None}
            if distances:
                nearest = min(distances.values())
                first = distances.get(chosen[0])
                if first is None or first > nearest:
                    return self._refuse("plan", args, "The first seed must be a candidate nearest %s (d=%d): %s." % (
                        (self.anchor or {}).get("gene", "the anchor"), nearest,
                        ", ".join(candidates[c]["label"] for c, d in distances.items() if d == nearest)))
        try:
            steps = int(steps)
        except (TypeError, ValueError):
            return self._refuse("plan", args, "steps must be a number.")
        floor = min(self.params["ceiling"],
                    max(self.params["min_steps"], self.params.get("steps_per_seed", 1) * len(chosen)))
        if steps < floor or steps > self.params["ceiling"]:
            return self._refuse("plan", args, "steps must be between %d (%d per seed, %d seeds) and the ceiling %d."
                                % (floor, self.params.get("steps_per_seed", 1), len(chosen), self.params["ceiling"]))
        self.plan = {"seeds": chosen, "steps": steps, "reason": reason}
        self.budget = {"steps": steps, "jumps": len(chosen), "notes": max(1, steps // 2)}
        self.current = chosen[0]
        self.visited.add(self.current)
        answer = "plan set · %d steps · %d jumps · %d notes · standing on seed 1:\n%s" % (
            steps, len(chosen), self.budget["notes"], self._show_node())
        return self._log("plan", args, answer)

    def start_at(self, node_id, steps, reason=""):
        """Code-only opening for a walk from a node the user named (the chat's
        walk tool): one seed that need not be a candidate, and ``steps`` within
        the ceiling. Not a model tool; the model plans from the scan."""
        args = {"seed": node_id, "steps": steps, "reason": reason}
        if self.plan is not None or self.done:
            return self._refuse("plan", args, "The plan is fixed; plan is called once.")
        if node_id not in self.network.nodes:
            return self._refuse("plan", args, "%r is not a node of this graph." % node_id)
        steps = max(self.params["min_steps"], min(self.params["ceiling"], int(steps)))
        self.plan = {"seeds": [node_id], "steps": steps, "reason": reason}
        self.budget = {"steps": steps, "jumps": 1, "notes": max(1, steps // 2)}
        self.current = node_id
        self.visited.add(node_id)
        return self._log("plan", args, "plan set · %d steps · standing on %s:\n%s" % (
            steps, self.label(node_id), self._show_node()))

    def _move_guard(self, tool, args):
        if self.done:
            return self._refuse(tool, args, "The walk is over.")
        if self.plan is None:
            return self._refuse(tool, args, "Plan first: scan the graph and call plan.")
        return None

    def _reading_ok(self, node_id, reading):
        """The reading must name a layer the node has (an omic name or a member)."""
        text = str(reading or "").lower()
        if not text.strip():
            return False
        for layer in self.overlay.layers.get(node_id, []):
            if layer["omic"].lower() in text or layer["member"].lower() in text \
                    or layer["omic"].split("-")[0].lower() in text:
                return True
        node = self.network.nodes.get(node_id, {})
        return any(part.strip().lower() in text for part in str(node.get("label", "")).split(","))

    def _readable(self, target=None):
        """The nodes whose layers a text may quote values from: the target of
        the move, then the Verifier's set (verify.read_nodes) over this
        walker's chain: every chain node and every node whose layers an
        answer printed (layers_shown: where the walker stands, a relevant
        neighbour read two moves back). Not ``visited``: parallel walkers
        share it. Not every neighbour: an r=0 neighbour's layers are never
        printed, and a value the guard took from one the Verifier dropped
        from the statement (review of c8214f62)."""
        chain = [n for leg in self.chain for n in (leg.src, leg.dst)]
        nodes = [target, self.current] + verify.read_nodes(self, list(dict.fromkeys(chain)))
        return [n for n in dict.fromkeys(nodes) if n is not None]

    def _invented(self, tool, args, texts, target=None):
        """The refusal for texts (name -> text) quoting a value as data that no
        layer the walker could have read holds (verify.invented_values), or
        giving a node a value that is its printed heat and not its own
        (verify.heats_given_as_values), with what to quote instead; None
        otherwise.

        On the zebrafish job 74Qe0uN7n6 (re-run 2026-10-31) the neighbour list
        printed "rrm1 r=0 2.43", an r=0 neighbour's layers were shown nowhere,
        and the reading stepping onto it wrote "Gene expression on rrm1 shows
        log2FC +2.43 (relevant)": 2.43 was rrm1's heat, its layer reads +0.12,
        not relevant. Two kept statements quoted it on."""
        if not self.guard_values:
            return None
        # each text's values, found once; its name mentions only when needed
        texts = OrderedDict((name, str(text or "")) for name, text in texts.items())
        values = {name: verify.data_values(text) for name, text in texts.items()}
        if not any(values.values()):
            return None
        nodes = self._readable(target)
        # A heat any answer printed, the scans' included, is a number the
        # walker may misread as a value; only the layers' tokens are values.
        named = verify.heat_nodes(self, nodes)
        heats = verify.heats_of(self.overlay, named)
        numbers = verify.node_numbers(self.overlay, nodes)
        # value -> the texts quoting it; ``quoted``: its first place, for the snippet
        found, given, quoted = OrderedDict(), OrderedDict(), {}
        labels = verify.measure_labels(self.overlay)
        # each text's names, found once: a list item's key (verify.list_gap)
        # and a value's owner (verify.heats_given_as_values)
        catalog = verify.name_catalog(self, named)
        mentions = {name: verify._mentions(text, catalog) if values[name] else [] for name, text in texts.items()}
        for name, text in texts.items():
            for value, at in verify.invented_values(text, numbers, heats, labels=labels, values=values[name],
                                                    mentions=mentions[name]):
                found.setdefault(value, []).append(name)
                quoted.setdefault(value, verify.snippet(text, at, at + len(value)))
        # Then, over every text, a value another node holds given to the node
        # whose heat it is (Pkm, heat2) -- never one already reported above,
        # in any spelling, so a reading and a reason cannot say both.
        unheld = {verify._norm(value) for value in found}
        for name, text in texts.items():
            if not values[name]:
                continue
            for value, at, node_id in verify.heats_given_as_values(text, catalog, heats, self.overlay,
                                                                   values=values[name], mentions=mentions[name]):
                if verify._norm(value) in unheld:
                    continue
                names = given.setdefault((value, node_id), [])
                if name not in names:                # never "the reading and the reading give"
                    names.append(name)
                quoted.setdefault((value, node_id), verify.snippet(text, at, at + len(value)))
        if not found and not given:
            return None
        why, owners = [], []
        if found:
            where = list(dict.fromkeys(name for names in found.values() for name in names))
            why.append("The %s %s %s, which no layer you can read holds." % (
                " and the ".join(where), "quotes" if len(where) == 1 else "quote",
                ", ".join("%s (\"%s\")" % (value, quoted[value]) for value in found)))
        for (value, node_id), names in given.items():
            why.append("The %s %s %s %s (\"%s\"), which its layers do not hold: %s is %s's heat, not a "
                       "measured value." % (" and the ".join(names), "gives" if len(names) == 1 else "give",
                                            self.label(node_id), value, quoted[(value, node_id)],
                                            verify._norm(value).lstrip("+−"), self.label(node_id)))
            owners.append(node_id)
        for value in found:
            mine = verify.heat_owners(value, heats)
            if mine:
                why.append("%s is the heat of %s, not a measured value." % (
                    verify._norm(value).lstrip("+−"), ", ".join(self.label(n) for n in mine)))
                owners += mine
        why.append("The number after \"heat\" beside a neighbour's name is how surprising its neighbourhood's "
                   "relevant count is; a node's values are only those its layers block prints.")
        for node_id in [n for n in dict.fromkeys([target] + owners) if n is not None][:3]:
            # Printed now, so quoted next: a node whose layers an answer printed
            # is one the walk read (layers_shown). Left out, the retry quoting
            # them was refused again (review of c8214f62).
            self.layers_shown.add(node_id)
            why.append("%s's layers:\n%s" % (self.label(node_id), _indent(self.overlay.layer_text(node_id))))
        why.append("Quote those values, or describe the node without numbers.")
        return self._refuse(tool, args, "\n".join(why))

    def step(self, to, reading, reason="", note=""):
        """Move one edge to a neighbour, with or against the arrow; close that
        edge in that direction; append a leg with the reading and the reason,
        and optionally pin a note to the new leg."""
        args = {"to": to, "reading": reading, "reason": reason}
        note_text = str(note or "").strip()
        if note_text:
            args["note"] = note_text
        guard = self._move_guard("step", args)
        if guard:
            return guard
        if self.budget["steps"] <= 0:
            return self._refuse("step", args, "Steps are spent; jump, note or stop.")
        rows = self.neighbour_rows()
        target = self._resolve(to, [r["id"] for r in rows])
        if target is None:
            return self._refuse("step", args, "%r is not a neighbour of %s; neighbours are %s." % (
                to, self.label(self.current), ", ".join(r["label"] for r in rows[:20])))
        if (self.current, target) in self.closed:
            return self._refuse("step", args, "The edge %s → %s was already walked that way." % (
                self.label(self.current), self.label(target)))
        if self.dist and (self.dist.get(target) is None or self.dist[target] > ANCHOR_RADIUS):
            # anchored: the perturbation's neighbourhood is read before the walk
            # leaves it -- a step outward is refused while a relevant neighbour
            # inside it is still unread
            near = [r for r in rows if r["r"] == 1 and r["open"] and not r["visited"]
                    and r.get("dist") is not None and r["dist"] <= ANCHOR_RADIUS]
            if near:
                return self._refuse("step", args, "Stay within %d steps of %s while a relevant neighbour there is "
                                    "unread: %s." % (ANCHOR_RADIUS, (self.anchor or {}).get("gene", "the anchor"),
                                                     ", ".join(r["label"] for r in near[:8])))
        if not self._reading_ok(target, reading):
            return self._refuse("step", args, "The reading must name a layer or member of %s: %s"
                                % (self.label(target), ", ".join(sorted({
                                    l["omic"] for l in self.overlay.layers.get(target, [])})) or "unmeasured"))
        if note_text and len(note_text) > NOTE_MAX_CHARS:
            return self._refuse("step", args, "Notes are at most %d characters." % NOTE_MAX_CHARS)
        texts = {"reading": reading, "reason": reason}
        if note_text:
            texts["note"] = note_text
        refused = self._invented("step", args, texts, target)
        if refused:
            return refused
        self.closed.add((self.current, target))
        self.budget["steps"] -= 1
        self.steps_here += 1
        edge = self._edge_record(self.current, target)
        leg = Leg(len(self.chain) + 1, "step", self.current, target, str(reading), str(reason), edge)
        self.chain.append(leg)
        self.current = target
        self.visited.add(target)
        note_suffix = ""
        if note_text:
            if self.budget["notes"] > 0:
                self.budget["notes"] -= 1
                self.notes.append({"after_leg": len(self.chain), "node": self.current, "text": note_text})
                note_suffix = " · noted"
            else:
                note_suffix = " · note skipped (notes budget spent)"
        head = "e%d · %s → %s · %s · %s · %s %s · %s the arrow%s" % (
            leg.n, self.label(leg.src), self.label(leg.dst), edge["db"], edge["name"],
            edge["subtype"] or "edge", sign_glyph(edge["sign"]), edge["dir"], note_suffix)
        return self._log("step", args, head + "\n" + self._show_node())

    def jump(self, to, reading, reason=""):
        """Teleport to an unvisited seed or a node on the chain; a leg without an edge."""
        args = {"to": to, "reading": reading, "reason": reason}
        guard = self._move_guard("jump", args)
        if guard:
            return guard
        if self.budget["jumps"] <= 0:
            return self._refuse("jump", args, "Jumps are spent; step, note or stop.")
        pool = [s for s in self.plan["seeds"] if s not in self.visited] + \
               [n for n in dict.fromkeys([l.src for l in self.chain] + [l.dst for l in self.chain])]
        target = self._resolve(to, pool)
        if target is None:
            return self._refuse("jump", args, "%r is neither an unvisited seed nor on the chain." % to)
        if target == self.current:
            return self._refuse("jump", args, "Already standing on %s." % self.label(target))
        if self.steps_here == 0 and any(r["r"] == 1 and r["open"] and not r["visited"]
                                        for r in self.neighbour_rows()):
            return self._refuse("jump", args, "Step first: %s still has a relevant unvisited neighbour. "
                                "A jump is for an exhausted neighbourhood." % self.label(self.current))
        refused = self._invented("jump", args, {"reading": reading, "reason": reason}, target)
        if refused:
            return refused
        self.budget["jumps"] -= 1
        self.steps_here = 0
        leg = Leg(len(self.chain) + 1, "jump", self.current, target, str(reading), str(reason), None)
        self.chain.append(leg)
        self.current = target
        self.visited.add(target)
        return self._log("jump", args, "J%d · at %s\n%s" % (leg.n, self.label(target), self._show_node()))

    def note(self, text):
        """An observation pinned to the last leg; reaches the Writer, never cited."""
        args = {"text": text}
        if self.done:
            return self._refuse("note", args, "The walk is over.")
        text = str(text or "").strip()
        if not text:
            return self._refuse("note", args, "An empty note.")
        if len(text) > NOTE_MAX_CHARS:
            return self._refuse("note", args, "Notes are at most %d characters." % NOTE_MAX_CHARS)
        if self.budget["notes"] <= 0:
            return self._refuse("note", args, "Notes are spent.")
        refused = self._invented("note", args, {"note": text})
        if refused:
            return refused
        self.budget["notes"] -= 1
        self.notes.append({"after_leg": len(self.chain), "node": self.current, "text": text})
        return self._log("note", args, "noted after e%d · %d notes left" % (
            len(self.chain), self.budget["notes"]))

    def stop(self, reading="", reason=""):
        """Record the final reading and the stop reason; seal the walk."""
        args = {"reading": reading, "reason": reason}
        if self.done:
            return self._refuse("stop", args, "The walk is over.")
        refused = self._invented("stop", args, {"reading": reading, "reason": reason})
        if refused:
            return refused
        self.done = True
        self.stop_reason = str(reason or "")
        self.stop_reading = str(reading or "")
        return self._log("stop", args, "done · %s · chain sealed" % self.counts_line())

    # ------------------------------------------------------------ record
    def counts_line(self):
        steps = sum(1 for l in self.chain if l.kind == "step")
        return "%d steps, %d jumps, %d notes, %d scans · %d nodes seen, not walked" % (
            steps, len(self.chain) - steps, len(self.notes), self.scans,
            len(self.seen_not_walked()))

    def seen_not_walked(self):
        return [v for v in self.seen if v not in self.visited]

    def record(self):
        return {
            "scope": self.scope, "params": dict(self.params),
            "ranked": self.ranked or [], "plan": self.plan,
            "chain": [l.to_dict() for l in self.chain],
            "seen": [{"id": v, "label": self.label(v),
                      "r": int(bool(self.overlay.r.get(v))) if v in self.overlay.measured else None,
                      "heat": round(self.overlay.heat.get(v, {}).get("heat", 0.0), 2),
                      "after_legs": legs} for v, legs in self.seen.items() if v not in self.visited],
            "notes": list(self.notes), "stop_reason": self.stop_reason,
            "stop_reading": self.stop_reading, "budget_left": dict(self.budget),
            "turns": list(self.turns), "refusals": self.refusals, "scans": self.scans,
            "done": self.done, "segments": list(self.segments),
        }


def _indent(text, pad="  "):
    return "\n".join(pad + line for line in str(text).splitlines())


def params_for(scope):
    return dict(NETWORK_PARAMS if scope == "network" else PATHWAY_PARAMS)
