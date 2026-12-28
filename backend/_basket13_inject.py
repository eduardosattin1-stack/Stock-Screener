#!/usr/bin/env python3
"""Basket 13 — Catalyst sleeve: append-only event-resolution tracker (the calibration loop).

Sidecar _basket13_tracker.json — deliberately NOT the rebalance/NAV trackers
(_update_apex_tracking / methodology_tracking): those chain a daily equal-weight NAV and
overwrite positions in place, which fights per-name resolution stamps. Catalyst positions
RESOLVE, they do not rebalance: every entry is stamped once at entry and later carries exactly
ONE resolution stamp; non-selections are recorded too (selection calibration needs the
counterfactuals). This is the loop that re-fits the • dials (entry edge thresholds 2.5/1.5,
lane tilt 0.12, lane priors, and the cap dials below) against realized outcomes — quarterly.

STAMP HONESTY RULES (2026-06-11 review):
  * entry_price = the LIVE price the CRO verified (parsed from its live check, or the
    structured live_price field on newer runs) — NEVER the dossier reference price. The
    expected metrics are live recomputes, so the bases must match or realized-vs-expected
    is incoherent. entry_price_source records which basis was used.
  * A CRO entry-limit condition is enforced at stamp time: live > limit -> the position is
    stamped PENDING_LIMIT (a resting limit order, not held; fills via the daily mark when
    the close trades through the limit). No fiction fills.
  * A hedge leg in the CRO conditions (e.g. "short 0.7720 CTAS per UNF") is recorded on the
    entry; the daily mark computes hedge-aware returns.
  * Driver re-tags (Director driver != board driver) are logged on the run record.
  * risk_to_floor_pct is COMPUTED and stored per entry, never quoted from the memo.
  * CLUSTER-CAP BASIS (pinned): <=40 weight-POINTS of NAV per super-cluster (i.e. 40% of
    NAV). Not "% of invested weight" — that basis is unstable: excluding one small seat
    shrinks the denominator and can flip unrelated clusters into breach. The review doc
    reports both bases. Pending entries count toward all caps as-if-filled.

Modes:
  python _basket13_inject.py <workflow_output.json> [--force] [--entry-date YYYY-MM-DD]
                             [--restamp] [--exclude SYM=reason ...]
  python _basket13_inject.py resolve SYMBOL --type FIRED_WIN --price 12.3 [--date YYYY-MM-DD] [--notes "..."]
  python _basket13_inject.py wl-resolve SYMBOL --type EXPIRED [--date YYYY-MM-DD] [--notes "..."]   # on-deck-only name
  python _basket13_inject.py report

The on-deck WATCHLIST is a PERSISTENT book: a re-debate carries un-resolved names forward, ADDS the
Director's fresh nominations, and FLAGS (never erases) names he no longer backs as de_prioritized.
A name leaves the watchlist ONLY on catalyst resolution (its most-recent entry carries a resolution,
or `wl-resolve` for a never-seated name) or graduation into the held basket. Every stance change is
logged to watchlist_history with a rationale (the Director's, or a CAP_TRIMMED/no-rationale tag).

PAPER basket only — no orders are ever placed; expression/size are recorded for calibration.
"""
import json, os, re, sys, argparse, datetime, statistics

BASE = os.path.dirname(os.path.abspath(__file__))
TRK  = os.path.join(BASE, "_basket13_tracker.json")
CAND = os.path.join(BASE, "_basket13_candidates.json")

RES_TYPES = ["FIRED_WIN", "FIRED_LOSS", "SLIPPED", "THESIS_BROKEN", "EDGE_GONE", "EXPIRED"]

# ---- cap dials (•) — re-fit from realized outcomes (see `report`); NOT constants ----
# 2026-08-11 (Bruno): ALL count/type caps REMOVED — no per-driver cap, no super-cluster
# cap, no lane cap, for any driver or sector. The lift arrived in three steps (bio/FDA
# drivers 07-20, the FDA/biotech cluster 07-28, everything 08-11); the terminal state is
# that quality gates (dossier/CRO/skeptic/weekly diagnosis) and equal-weight dilution are
# the ONLY filters on what enters the book. None = uncapped; the validate() checks below
# no-op on None so `report` can still re-fit a number here if the realized outcomes ever
# argue for one.
MAX_PER_DRIVER     = None    # was 2 (FDA drivers already exempt since 2026-07-20)
UNCAPPED_DRIVERS   = {"FDA_clinical_readout", "FDA_approval_decision", "FDA_pathway_feedback"}
MAX_SUPER_PTS      = None    # was 40.0 NAV weight-points (FDA/biotech already exempt since 2026-07-28)
UNCAPPED_CLUSTERS  = {"FDA/biotech"}
MAX_PER_LANE       = {}      # bio_convergence 5-name lane cap LIFTED 2026-07-20 (was {"bio_convergence": 5})

# ---- SIZING (2026-07-28, Bruno) — EQUAL WEIGHT, NO HEAD-COUNT CAP ----------------------
# The Director no longer sizes. He SELECTS and chooses EXPRESSION; the weight is mechanical:
# every unresolved seat carries INVESTED_PCT/n. Adding a seat dilutes every other seat — that
# dilution IS the discipline that replaced the old 8-20 head-count cap (same move the apex book
# made when EQUAL_WEIGHT_BOOKS went in: conviction carried no predictive signal, so sizing on it
# was noise). Weights re-equalize at each STAMP (a run), never intra-cycle: positions still
# RESOLVE rather than rebalance between runs.
#
# INVESTED_PCT is the part-invested sleeve (Bruno's call, 2026-07-28): the cash remainder is the
# shock absorber. It matters because ~8 of the current seats are binary_prob readouts whose
# premium goes to ZERO on a miss — the retired BINARY_PREMIUM_PCT=2.0 cap was structural, not
# conviction sizing, and full 1/n deployment would have raised per-binary loss ~4.5x. At 50%
# with 12 seats a binary risks ~4.2% of NAV instead of 2.0% (deliberate, ~2x) rather than ~9.1%.
EQUAL_WEIGHT       = True
INVESTED_PCT       = 50.0    # • target deployed capital; 100 - this stays in cash
MAX_WATCHLIST      = 10        # • on-deck watchlist length (shown below the basket)
MAX_WATCHLIST_PER_DRIVER = 5   # • per-driver diversity cap on the on-deck watchlist — one abundant
                               #   driver (e.g. FDA_clinical_readout) can't crowd out the queue
# RETIRED as WEIGHT checks 2026-07-28 (equal weight made them un-actionable — a breach would be
# the arithmetic's fault, not the Director's). Kept as REPORTED diagnostics so the risk they
# measured stays visible, and the STRUCTURAL half survives as a hard gate: a binary must still be
# expressed defined-risk (see validate) — that is now the Director's only downside lever.
RISK_TO_FLOOR_PCT  = 1.5     # informational: weight_pct * (live-floor)/live per ratio name
BINARY_PREMIUM_PCT = 2.0     # informational: premium-at-risk per binary seat
MAX_MILESTONE_DAYS = 183     # • 2026-12-08 (Bruno): fast-return sleeve — a NEW seat's dated milestone
                             #   must land within six months. Replaces "within 2026" (2026-07-20), which
                             #   would have blocked every new seat from January. NEW picks only.
TOL = 1e-3                   # float tolerance on cap checks

HEADER = ("Basket 13 catalyst sleeve — append-only event-resolution tracker. Positions RESOLVE, "
          "they do not rebalance. Every entry must eventually carry exactly one resolution; "
          "non-selections are recorded for selection calibration. Entry prices are the CRO-verified "
          "LIVE prices (entry_price_source on each stamp); CRO entry limits are enforced at stamp "
          "time (PENDING_LIMIT, no fiction fills). The • dials (entry edge thresholds 2.5/1.5, lane "
          "tilt 0.12, lane priors, and the cap dials in _basket13_inject.py) are STARTING VALUES, "
          "re-fit QUARTERLY from the realized analytics emitted by `report` — not constants.")


def load_tracker():
    if os.path.exists(TRK):
        return json.load(open(TRK, encoding="utf-8"))
    return {"header": HEADER, "entries": [], "non_selections": [], "runs": [], "marks": []}


def save_tracker(t):
    t["header"] = HEADER
    json.dump(t, open(TRK, "w", encoding="utf-8"), indent=1, ensure_ascii=False)


def open_entry(t, sym):
    """Most-recent OPEN (unresolved) entry for sym, or None."""
    for e in reversed(t["entries"]):
        if e["symbol"] == sym and not e.get("resolution"):
            return e
    return None


# ------------------------------------------------------- CRO-text deterministic parsers
def cro_live_price(v, sym):
    """The live price the CRO verified. Prefer the structured field (newer runs); else parse
    the live_edge_check text: symbol-prefixed 'SYM live $X' first (disambiguates multi-leg
    checks like UNF/CTAS), then the leading 'Live $X'."""
    if isinstance(v.get("live_price"), (int, float)) and v["live_price"] > 0:
        return float(v["live_price"]), "cro_structured"
    txt = v.get("live_edge_check") or ""
    m = re.search(rf"{re.escape(sym)}\s+live\s+(?:\$|EUR\s*)?([\d,]+(?:\.\d+)?)", txt, re.I)
    if not m:
        m = re.search(r"\blive\s+(?:\$|EUR\s*)?([\d,]+(?:\.\d+)?)", txt, re.I)
    if m:
        return float(m.group(1).replace(",", "")), "cro_live_check"
    return None, None


def entry_limit_of(conditions):
    """Parse a CRO entry-limit condition ('enter UNF <= ~$267', 'Entry limit <= $4.80')."""
    for c in conditions or []:
        m = re.search(r"(?:enter|entry)[^<>]*?<=\s*~?\$?\s*([\d]+(?:\.\d+)?)", c, re.I)
        if m:
            return float(m.group(1))
    return None


def hedge_of(v):
    """Parse a hedge leg from CRO conditions ('short 0.7720 CTAS per ...') + its reference
    price from the live check ('CTAS live $179.87')."""
    for c in v.get("conditions") or []:
        m = re.search(r"short\s+([\d.]+)\s+([A-Z]{1,6})\s+per", c, re.I)
        if m:
            ratio, hsym = float(m.group(1)), m.group(2).upper()
            pm = re.search(rf"{hsym}\s+live\s+\$?([\d,]+(?:\.\d+)?)", v.get("live_edge_check") or "", re.I)
            return {"symbol": hsym, "ratio": -ratio,
                    "price_at_entry": float(pm.group(1).replace(",", "")) if pm else None,
                    "basis": c}
    return None


def rtf_pct(weight, live, floor):
    """Computed risk-to-floor: % of NAV lost if the name trades to its floor."""
    if isinstance(live, (int, float)) and isinstance(floor, (int, float)) and live > 0 and live > floor:
        return round(weight * (live - floor) / live, 3)
    return None


def intended_expression(c):
    """The instrument the Director WOULD use if this on-deck name were seated, by his own
    EXPRESSION rule (see _basket13_gen.py): a binary -> defined-risk debit_spread; a dated
    catalyst <= ~6 months -> defined_risk_option; else equity. Intended, not placed (no expiry)."""
    if c.get("valuation_method") == "binary_prob":
        return {"type": "debit_spread"}
    dtm = c.get("days_to_milestone")
    if isinstance(dtm, (int, float)) and dtm <= 183:
        return {"type": "defined_risk_option"}
    return {"type": "equity"}


def cap_watchlist(wl, bysym):
    """Per-driver diversity cap on the on-deck watchlist, preserving the Director's priority order.
    Keep at most MAX_WATCHLIST_PER_DRIVER names per resolution_driver, then trim to MAX_WATCHLIST,
    so one abundant driver can't monopolize the queue and other-driver names surface. The Director
    prompt enforces this too (so it fills freed slots with diverse names when the pool allows); this
    is the deterministic backstop."""
    seen, out = {}, []
    for w in wl:
        drv = (bysym.get(w["symbol"], {}) or {}).get("resolution_driver") or w.get("resolution_driver") or "?"
        if seen.get(drv, 0) >= MAX_WATCHLIST_PER_DRIVER:
            continue
        seen[drv] = seen.get(drv, 0) + 1
        out.append(w)
        if len(out) >= MAX_WATCHLIST:
            break
    return out


# display fields cached on watchlist_state so a CARRIED name still renders fully even when it
# falls off the freshly re-swept board (a bysym miss — e.g. CLVT/PVLA dropped in a re-sweep).
_WL_DISPLAY_KEYS = ("lane_canon", "resolution_driver", "super_cluster", "valuation_method",
                    "ev_pct", "computed_rr", "dated_milestone")


def build_watchlist(t, director, passed, bysym, cro_by, stamp_date):
    """PERSISTENT on-deck watchlist (the bug fix — see git d71f00a3..fa6648f7 for the regression).

    A re-debate CARRIES every un-resolved on-deck name forward, ADDS the Director's fresh
    nominations, and FLAGS (never erases) a carried name the Director no longer backs as
    de_prioritized — it stays tracked. A name leaves the watchlist ONLY when:
      (a) its catalyst RESOLVES — its MOST-RECENT entry in t['entries'] carries a resolution
          (read off the most-recent entry, NOT 'any entry ever': a name seated+resolved long ago
          can re-surface as a fresh on-deck nomination and must NOT be pruned by the stale stamp), or
      (b) it GRADUATES into the held basket (becomes a live held seat this run or earlier).
    Every stance change is logged to t['watchlist_history'] (the on-deck continuity ledger,
    mirroring _decision_history.json) with a rationale: the Director's own when he changes stance,
    or a deterministic code-authored tag (CAP_TRIMMED / DEPRIORITIZED_NO_RATIONALE) otherwise.

    CAP INTENT (load-bearing): carried/de-prioritized/cap-trimmed names are UNCAPPED until
    resolution — only FRESH Director nominations pass through cap_watchlist(). (new|carry|trim) is
    NEVER re-fed through the cap, or carry-forward would silently drop the very names we promised
    to track. A fresh nomination CAN be CAP_TRIMMED (de-prioritized, logged) while older carried
    names stay — visible in the ledger, acceptable under 'never silently drop'."""
    old_state = dict(t.get("watchlist_state", {}))
    old_syms = set(old_state)
    was_deprio = {s: bool(old_state[s].get("de_prioritized")) for s in old_state}   # PRIOR-STATE snapshot

    # driver lookup for cap_watchlist: a re-nominated name that fell off the current board file
    # (bysym miss) must keep its REAL driver from the persistent display cache — otherwise every
    # off-board re-nomination lands in one shared "?" bucket and gets spuriously CAP_TRIMMED
    # (bites single-name promotion runs, where 8 of 9 re-nominations are off-board by design).
    bysym = {**{s: {"resolution_driver": (old_state.get(s) or {}).get("resolution_driver")}
                for s in old_state}, **bysym}

    # most-recent entry per symbol -> resolved / held / pending (append order => last wins)
    last = {}
    for e in t.get("entries", []):
        last[e["symbol"]] = e
    resolved_syms = {s for s, e in last.items() if e.get("resolution")}
    held_syms     = {s for s, e in last.items() if not e.get("resolution") and e.get("status") != "PENDING_LIMIT"}
    pending_syms  = {s for s, e in last.items() if not e.get("resolution") and e.get("status") == "PENDING_LIMIT"}
    live_syms = held_syms | pending_syms          # any live position — never also an on-deck row

    dir_wl = director.get("watchlist") or []
    raw_director_wl = {w["symbol"] for w in dir_wl} - live_syms        # PRE-cap (excl. live positions)
    new_syms = {w["symbol"] for w in cap_watchlist(dir_wl, bysym)} - live_syms   # POST-cap fresh noms
    passed_because = {p["symbol"]: p.get("passed_because") for p in (passed or [])}
    passed_syms = set(passed_because)
    wl_rationale = {w["symbol"]: w.get("stance_change_rationale") for w in dir_wl}

    graduated_syms = old_syms & held_syms                              # was on-deck, now a held seat
    cap_trimmed = (raw_director_wl - new_syms) - resolved_syms - graduated_syms - pending_syms
    carry_set   = old_syms - new_syms - resolved_syms - graduated_syms - pending_syms - cap_trimmed
    keep_set = new_syms | carry_set | cap_trimmed                      # rendered + state-kept (UNCAPPED)

    def deprio_reason(sym):
        """(event, rationale) for a name that is NOT a fresh nomination this run."""
        if sym in cap_trimmed:
            return ("CAP_TRIMMED", f"trimmed by watchlist cap (Director still nominated; rank exceeded "
                                   f"MAX_WATCHLIST={MAX_WATCHLIST}/per-driver={MAX_WATCHLIST_PER_DRIVER})")
        if sym in passed_syms and passed_because.get(sym):
            return ("PASSED_OFF_DECK", passed_because[sym])            # Director demoted on merit
        if wl_rationale.get(sym):
            return ("DEPRIORITIZED", wl_rationale[sym])                # Director kept on-deck but de-prioritized
        prior = (old_state.get(sym) or {}).get("deprioritization_rationale")
        if prior:
            return ("DEPRIORITIZED", prior)                           # already-de-prioritized, unchanged reason
        return ("DEPRIORITIZED_NO_RATIONALE",
                "auto-carried: Director did not re-nominate this run (no explicit reason given)")

    hist = t.setdefault("watchlist_history", [])
    def log(sym, event, prior, new, rationale=None):
        hist.append({"date": stamp_date, "symbol": sym, "event": event,
                     "prior_status": prior, "new_status": new, "rationale": rationale})

    wl_state = dict(old_state)
    capped = cap_watchlist(dir_wl, bysym)
    # render order: fresh Director order (capped), then carried, then cap_trimmed, then stragglers
    order = [w["symbol"] for w in capped if w["symbol"] in new_syms]
    order += [s for s in old_state if s in carry_set and s not in order]
    order += [w["symbol"] for w in dir_wl if w["symbol"] in cap_trimmed and w["symbol"] not in order]
    order += [s for s in keep_set if s not in order]

    rows = []
    for sym in order:
        if sym not in keep_set:
            continue
        c = bysym.get(sym) or {}
        first_appearance = sym not in old_state
        if first_appearance:
            st = {"entry_price": c.get("live_price"), "entry_date": stamp_date, "first_seen_date": stamp_date,
                  "expected_pct": round((c.get("ev_pct") or 0) * 100, 1) if c.get("ev_pct") is not None else None,
                  "de_prioritized": False, "deprioritization_rationale": None}
        else:
            st = dict(wl_state[sym])
            st.setdefault("first_seen_date", st.get("entry_date"))     # legacy backfill into persistent state
            st.setdefault("de_prioritized", False)
            st.setdefault("deprioritization_rationale", None)
        # refresh the display cache when on the board this run; carry the Director's row fields
        if c:
            for k in _WL_DISPLAY_KEYS:
                st[k] = c.get(k)
            st["cro_conditions"] = (cro_by.get(sym) or {}).get("conditions") or []
            st["expression"] = intended_expression(c)
        dw = next((w for w in dir_wl if w["symbol"] == sym), None)
        if dw:
            st["blocked_by"] = dw.get("blocked_by", st.get("blocked_by", ""))
            st["would_enter_if"] = dw.get("would_enter_if", st.get("would_enter_if", ""))
            st["intended_weight_pct"] = dw.get("intended_weight_pct", st.get("intended_weight_pct"))
            st["note"] = dw.get("note", st.get("note", ""))

        if sym in new_syms:                                            # fresh / re-championed -> clears de-prio
            if first_appearance:
                log(sym, "ADDED", None, "watchlisted", wl_rationale.get(sym))
            elif was_deprio.get(sym):
                log(sym, "RE_CHAMPIONED", "deprioritized", "watchlisted", wl_rationale.get(sym))
            else:
                log(sym, "CARRIED", "watchlisted", "watchlisted", None)
            st["de_prioritized"] = False
            st["deprioritization_rationale"] = None
        else:                                                          # carried / cap-trimmed -> de-prioritized
            event, rationale = deprio_reason(sym)
            if not was_deprio.get(sym):                                # log only on stance CHANGE
                log(sym, event, "watchlisted", "deprioritized", rationale)
            st["de_prioritized"] = True
            st["deprioritization_rationale"] = rationale

        wl_state[sym] = st
        src = c if c else st                                           # off-board carried -> stored cache
        rows.append({
            "symbol": sym, "blocked_by": st.get("blocked_by", ""), "would_enter_if": st.get("would_enter_if", ""),
            "intended_weight_pct": st.get("intended_weight_pct"), "note": st.get("note", ""),
            "score": c.get("score"), "edge_grade": c.get("edge_grade"),
            "lane_canon": src.get("lane_canon"), "resolution_driver": src.get("resolution_driver"),
            "super_cluster": src.get("super_cluster"), "valuation_method": src.get("valuation_method"),
            "ev_pct": src.get("ev_pct"), "computed_rr": src.get("computed_rr"), "dated_milestone": src.get("dated_milestone"),
            "entry_price": st.get("entry_price"), "entry_date": st.get("entry_date"),
            "first_seen_date": st.get("first_seen_date", st.get("entry_date")), "expected_pct": st.get("expected_pct"),
            "cro_conditions": st.get("cro_conditions") or ((cro_by.get(sym) or {}).get("conditions") or []),
            "expression": st.get("expression") or (intended_expression(c) if c else {"type": "equity"}),
            "expression_intended": True,
            "de_prioritized": st.get("de_prioritized", False),
            "deprioritization_rationale": st.get("deprioritization_rationale"),
            "stance_change_rationale": wl_rationale.get(sym),
        })

    for sym in sorted(graduated_syms):                                 # left on-deck because it graduated
        log(sym, "GRADUATED", ("deprioritized" if was_deprio.get(sym) else "watchlisted"), "held", None)
    for sym in sorted((old_syms & resolved_syms) - new_syms):          # left on-deck because its catalyst fired
        log(sym, "RESOLVED", ("deprioritized" if was_deprio.get(sym) else "watchlisted"), "resolved", None)

    t["watchlist"] = rows
    # SELECTIVE prune: keep kept names + pending state (re-surface if a limit cancels); drop only
    # resolved + graduated. NEVER prune by 'not in current watchlist' (that was the bug).
    t["watchlist_state"] = {s: v for s, v in wl_state.items() if s in keep_set or s in pending_syms}
    return {"new": sorted(new_syms), "carried": sorted(carry_set), "cap_trimmed": sorted(cap_trimmed),
            "graduated": sorted(graduated_syms), "resolved_off_deck": sorted((old_syms & resolved_syms) - new_syms)}


# --------------------------------------------------------------- cap validation
def _milestone_date(text):
    """Earliest date a dated_milestone can mean: "2027-03-31", "2027-03", "2027-Q2", "2027-H2",
    "2027-mid", "2027". None when it does not start with a year (undated = not judged here)."""
    m = re.match(r"\s*(20\d\d)(?:-(\d\d)(?:-(\d\d))?(?!\d))?[\s-]*(Q[1-4]|H[12]|mid|late)?", text or "", re.I)
    if not m:
        return None
    y, mo, d, part = m.groups()
    month = int(mo) if mo else {"Q2": 4, "Q3": 7, "Q4": 10, "H2": 7, "MID": 6, "LATE": 10}.get((part or "").upper(), 1)
    try:
        return datetime.date(int(y), month, int(d or 1))
    except ValueError:
        return None


def validate(picks, bysym, live_px=None, held_syms=None):
    """Deterministic hard-cap assertion on the Director output. Returns a list of violations.
    live_px: {SYM: stamped/limit price} — caps are checked at the price the book actually
    carries. Pending (resting-limit) picks count toward every cap as-if-filled.
    held_syms: LOCKED held seats — they consume headroom in every AGGREGATE cap (count,
    driver, super-cluster, lane) but are exempt from the PER-SEAT gates (staging half-weight,
    expression, risk-to-floor, binary premium, weekly-diagnosis) — a held seat was validated
    at its own stamp time and runs to resolution; new adds must never re-litigate it (the
    staging half-normal denominator grows with n, so re-testing held rows would let every
    add retroactively breach seats that were legal when stamped)."""
    live_px = live_px or {}
    held_syms = held_syms or set()
    _notes = []                            # informational risk lines (never block a stamp)
    v, n = [], len(picks)
    # HEAD-COUNT CAP REMOVED 2026-07-28 (Bruno): book size is the Director's free call. Equal
    # weight makes every add self-limiting — a new seat shrinks every existing one — so the
    # discipline is arithmetic rather than a number someone had to defend.
    # Count/type caps no-op while their dials are None (all removed 2026-08-11, Bruno) —
    # the loops stay so a re-fitted number in the dials becomes binding again with no
    # code change, and so concentration keeps being COMPUTED even while it can't veto.
    bydrv = {}
    for p in picks:
        bydrv.setdefault(p.get("resolution_driver"), []).append(p["symbol"])
    for drv, syms in bydrv.items():
        if MAX_PER_DRIVER is not None and drv not in UNCAPPED_DRIVERS and len(syms) > MAX_PER_DRIVER:
            v.append(f"DRIVER {drv}: {len(syms)} names ({','.join(syms)}) > {MAX_PER_DRIVER}")
    bysc = {}
    for p in picks:
        sc = p.get("super_cluster") or bysym.get(p["symbol"], {}).get("super_cluster")
        bysc[sc] = bysc.get(sc, 0.0) + (p.get("weight_pct") or 0)
    for sc, w in bysc.items():
        if MAX_SUPER_PTS is None or sc in UNCAPPED_CLUSTERS:
            continue
        if w > MAX_SUPER_PTS + TOL:
            v.append(f"SUPER_CLUSTER {sc}: {w:.1f} NAV weight-points > {MAX_SUPER_PTS}")
    bylane = {}
    for p in picks:
        ln = (bysym.get(p["symbol"]) or {}).get("lane_canon")
        bylane[ln] = bylane.get(ln, 0) + 1
    for ln, cap in MAX_PER_LANE.items():
        if bylane.get(ln, 0) > cap:
            v.append(f"LANE {ln}: {bylane[ln]} names > {cap}")
    for p in picks:
        if p["symbol"] in held_syms:           # locked seat — per-seat gates ran at ITS stamp
            continue
        c = bysym.get(p["symbol"], {})
        if c.get("_dossier_dead"):             # Phase-0 deep dossier: catalyst FIRED/BROKEN
            v.append(f"{p['symbol']} BLOCKED by deep dossier: catalyst {c['_dossier_dead']} — edge spent/invalidated")
        w = p.get("weight_pct") or 0
        exp = (p.get("expression") or {}).get("type")
        vm, staging = c.get("valuation_method"), c.get("staging")
        live = live_px.get(p["symbol"]) or c.get("live_price")
        floor = c.get("downside_floor")
        # STRUCTURAL gates survive equal weight; WEIGHT gates became un-actionable with it
        # (weights are arithmetic now, so a breach would be nobody's decision). The weight
        # numbers are still COMPUTED and reported — the risk they measured did not go away,
        # it just stopped being a veto.
        if vm == "binary_prob" and not staging:
            if exp not in ("debit_spread", "defined_risk_option"):
                v.append(f"{p['symbol']} binary expression '{exp}' not defined-risk")
            if w > BINARY_PREMIUM_PCT + TOL:
                _notes.append(f"{p['symbol']} binary premium-at-risk {w:.1f}% (was capped {BINARY_PREMIUM_PCT}% "
                              f"pre-equal-weight) — bounded by the defined-risk structure")
        elif vm != "binary_prob" and isinstance(live, (int, float)) and isinstance(floor, (int, float)) and live > 0 and live > floor:
            rtf = w * (live - floor) / live
            if rtf > RISK_TO_FLOOR_PCT + TOL:
                _notes.append(f"{p['symbol']} risk-to-floor {rtf:.2f}% (was capped {RISK_TO_FLOOR_PCT}% "
                              f"pre-equal-weight; w={w}, live={live}, floor={floor})")
        if staging and exp != "equity":
            v.append(f"{p['symbol']} STAGING must be equity, got '{exp}' — no options on an undated catalyst")
        # FAST-RETURN HORIZON: a new seat's milestone must land within MAX_MILESTONE_DAYS.
        dm = str(c.get("dated_milestone") or "")
        ms = _milestone_date(dm)
        if ms and (ms - datetime.date.today()).days > MAX_MILESTONE_DAYS:
            v.append(f"{p['symbol']} HORIZON: milestone {dm} is more than {MAX_MILESTONE_DAYS} days away "
                     f"— fast-return sleeve")
        # WEEKLY-DIAGNOSIS ENTRY GATE (2026-07-01): the weekly full-stack catalyst debate + skeptic
        # runs over this whole book — consuming it here would have BLOCKED ~27 NAV-pts of dead seats
        # (GDOT Skeptic-REFUTED at 14%, AQST SOFT->FIRED-adjacent at 4.5%, UNF trading-through).
        # Hard-reject a NEW seat whose FRESH (<=DIAG_FRESH_DAYS) diagnosis says the edge is gone;
        # an older artifact only warns (ad-hoc mid-week injects keep working).
        dg = _diag_gate(p["symbol"])
        if dg:
            v.append(dg)
    for note in _notes:
        print(f"  note (informational, not a breach): {note}")
    return v


def equalize_weights(entries, invested_pct=None):
    """EQUAL WEIGHT (2026-07-28): every UNRESOLVED seat carries invested_pct/n. Returns n.

    Called at STAMP time only — between runs the book is append-only and does NOT rebalance
    (a catalyst position resolves, it does not drift back to target). Resolved seats keep the
    weight they carried while held, so the realized track record stays honest.
    """
    if not EQUAL_WEIGHT:
        return 0
    inv = INVESTED_PCT if invested_pct is None else invested_pct
    live = [e for e in entries if not e.get("resolution")]
    if not live:
        return 0
    w = round(inv / len(live), 4)
    for e in live:
        e["weight_pct"] = w
        e["weight_basis"] = "equal"
    return len(live)


DIAG_FRESH_DAYS = 10   # ONE freshness window, shared with _basket13_gen (red-team condition)


def _diag_gate(sym):
    """Return a violation string when the weekly catalyst diagnosis disqualifies a NEW entry:
    skeptic verdict REFUTED, or catalyst_status FIRED / ARB (trading through terms). Fresh
    (<=DIAG_FRESH_DAYS) -> hard violation; stale artifact -> warn-print only, no violation."""
    import time as _t
    base = os.path.join(BASE, "_opus_debate")
    checks = []
    sk = os.path.join(base, "_catalyst_skeptic", f"{sym}.json")
    if os.path.exists(sk):
        try:
            d = json.load(open(sk, encoding="utf-8"))
            if (d.get("verdict") or "").upper() == "REFUTED":
                checks.append(("skeptic REFUTED: " + str(d.get("kill_fact", ""))[:120], os.path.getmtime(sk)))
        except Exception:
            pass
    rs = os.path.join(base, "_catalyst_results", f"{sym}.json")
    if os.path.exists(rs):
        try:
            d = json.load(open(rs, encoding="utf-8"))
            cs = (d.get("catalyst_status") or "").upper()
            if cs.startswith("FIRED") or cs.startswith("ARB"):
                checks.append((f"catalyst_status {cs} (re-rate spent / trading through terms)", os.path.getmtime(rs)))
        except Exception:
            pass
    for reason, mtime in checks:
        age_d = (_t.time() - mtime) / 86400
        if age_d <= DIAG_FRESH_DAYS:
            return f"{sym} BLOCKED by weekly diagnosis ({age_d:.0f}d old): {reason}"
        print(f"WARN {sym}: STALE weekly diagnosis ({age_d:.0f}d > {DIAG_FRESH_DAYS}d) says '{reason}' "
              f"— not blocking (re-run the catalyst workflow to refresh)")
    return None


# -------------------------------------------------- event-triggered promotion (headroom scan)
def headroom_scan(quiet=False):
    """After a seat resolves (the EVENT), deterministically find the first on-deck name whose
    hypothetical seat clears EVERY combined cap against the now-freed held book — the Director's
    stored priority order (t['watchlist'] array order) is the queue; de-prioritized names are
    skipped. Prints the freed-headroom picture + the exact promotion commands. Pure read — the
    seat itself is only ever stamped through the standard gen --promote SYM workflow -> inject
    path (DeepDossier -> CRO -> Director -> validate), so every gate still runs at live prices.
    Returns the first-in-line symbol (or None). 2026-07-14, Bruno's event-triggered promotion."""
    t = load_tracker()
    held = [e for e in t.get("entries", []) if not e.get("resolution")]
    held_syms = {e["symbol"] for e in held}
    held_pseudo = [{"symbol": e["symbol"], "weight_pct": e.get("weight_pct"),
                    "resolution_driver": e.get("resolution_driver"), "super_cluster": e.get("super_cluster"),
                    "expression": e.get("expression") or {}} for e in held]
    bysym_v, live_v = {}, {}
    for e in held:
        bysym_v[e["symbol"]] = {"valuation_method": e.get("valuation_method"), "staging": e.get("staging"),
                                "downside_floor": e.get("downside_floor"), "super_cluster": e.get("super_cluster"),
                                "lane_canon": e.get("lane_canon"), "live_price": e.get("entry_price")}
        live_v[e["symbol"]] = e.get("entry_price") or e.get("limit_price")
    # candidate display rows: fresh board file when present, else the persistent on-deck cache
    board = {}
    if os.path.exists(CAND):
        try:
            board = {c["symbol"]: c for c in json.load(open(CAND, encoding="utf-8"))["candidates"]}
        except Exception:
            pass
    wl_state = t.get("watchlist_state", {})
    invested = round(sum(e.get("weight_pct") or 0 for e in held), 1)
    by_drv = {}
    for e in held:
        by_drv[e.get("resolution_driver")] = by_drv.get(e.get("resolution_driver"), 0) + 1
    if not quiet:
        print(f"HEADROOM: {len(held)} seats (no cap) | invested {invested}% "
              f"| next add dilutes to {round(INVESTED_PCT / (len(held) + 1), 2)}%/seat | by_driver {by_drv}")
    first, also_fit = None, []
    for w in t.get("watchlist", []):
        sym = w.get("symbol")
        if not sym or w.get("de_prioritized"):
            continue
        if sym in held_syms or open_entry(t, sym) is not None:
            continue
        st = wl_state.get(sym, {})
        row = board.get(sym) or {k: st.get(k) for k in _WL_DISPLAY_KEYS}
        weight = w.get("intended_weight_pct") or st.get("intended_weight_pct") or 4.0
        hypo = {"symbol": sym, "weight_pct": weight,
                "resolution_driver": w.get("resolution_driver") or row.get("resolution_driver"),
                "super_cluster": w.get("super_cluster") or row.get("super_cluster"),
                "expression": st.get("expression") or {"type": "equity"}}
        bysym_h = dict(bysym_v)
        bysym_h[sym] = {"valuation_method": row.get("valuation_method"), "staging": row.get("staging"),
                        "downside_floor": row.get("downside_floor"), "super_cluster": hypo["super_cluster"],
                        "lane_canon": row.get("lane_canon"), "live_price": row.get("live_price") or st.get("entry_price")}
        live_h = dict(live_v)
        live_h[sym] = row.get("live_price") or st.get("entry_price")
        viol = validate(held_pseudo + [hypo], bysym_h, live_px=live_h, held_syms=held_syms)
        if not viol:
            if first is None:
                first = (sym, weight, hypo["resolution_driver"])
            else:
                also_fit.append(sym)
        elif not quiet:
            print(f"  blocked {sym:6} -> {viol[0]}")
    if not quiet:
        if first:
            sym, weight, drv = first
            print(f"FIRST-IN-LINE: {sym} (driver {drv}, intended {weight}%) fits ALL caps"
                  + (f" | also fit: {', '.join(also_fit)}" if also_fit else ""))
            print(f"Next (event-triggered promotion - full gates re-run at live prices):")
            print(f"  python backend/_basket13_gen.py --promote {sym} --model opus")
            print(f"  -> Workflow(_basket13_workflow.js) -> write out to _basket13_out.json")
            print(f"  -> python backend/_basket13_inject.py _basket13_out.json --entry-date <today>")
            print(f"  -> python backend/_basket13_mark.py && python backend/_basket13_export.py")
        else:
            print("no on-deck name fits the current headroom (or none active) - nothing to promote")
    return first[0] if first else None


# ----------------------------------------------------------------------- inject
def inject(path, force=False, entry_date=None, restamp=False, excludes=None):
    excludes = dict(excludes or [])
    out = json.load(open(path, encoding="utf-8"))
    res = out.get("result", out)
    director = res.get("director") or res          # tolerate {director:{...}} or the director obj itself
    picks_all = director.get("picks") or []
    passed = list(director.get("passed") or [])
    memo = director.get("memo", "")
    cro_by = {v["symbol"]: v for v in (res.get("cro") or []) if v.get("symbol")}
    dossier_by = {d["symbol"]: d for d in (res.get("dossiers") or []) if d.get("symbol")}

    # persist Phase-0 dossiers into the per-symbol store (most recent re-underwrite wins);
    # _basket13_export.py ships it to frontend/public for the /catalysts depth view.
    if dossier_by:
        merge_dossier_store(dossier_by)
    cands = json.load(open(CAND, encoding="utf-8"))["candidates"]
    bysym = {c["symbol"]: c for c in cands}
    stamp_date = entry_date or datetime.date.today().isoformat()

    # PROMOTION SUPPORT (2026-07-14): a promoted on-deck name may be absent from the board file
    # (the --exclude-held extract rotates names out). Build its gate row from THIS run's fresh
    # dossier + the persistent on-deck cache so every per-seat gate (dossier-kill via the override
    # loop below, binary expression/premium, risk-to-floor, staging) still bites — an empty bysym
    # row would silently skip them all. Cover EVERY dossier'd symbol, not just picks: a DECLINED
    # promotion has zero picks but its fresh dossier must still refresh the on-deck display cache
    # (build_watchlist only refreshes when bysym has the name — the VIR maiden-run lesson).
    _wls_cache = load_tracker().get("watchlist_state", {})
    _gate_rows = list(picks_all) + [{"symbol": s} for s in dossier_by if not any(
        p.get("symbol") == s for p in picks_all)]
    for p in _gate_rows:
        s = p.get("symbol")
        if s and s not in bysym:
            d = dossier_by.get(s) or {}
            st = _wls_cache.get(s) or {}
            bysym[s] = {"symbol": s,
                        "valuation_method": d.get("valuation_method") or st.get("valuation_method"),
                        "staging": bool(d.get("staging")),
                        "downside_floor": d.get("downside_floor"),
                        "fair_value_target": d.get("fair_value_target"),
                        "resolution_driver": d.get("resolution_driver") or st.get("resolution_driver"),
                        "super_cluster": st.get("super_cluster"),
                        "lane_canon": st.get("lane_canon"),
                        "live_price": st.get("entry_price"),
                        "ev_pct": st.get("ev_pct"), "computed_rr": st.get("computed_rr"),
                        "dated_milestone": d.get("dated_milestone") or st.get("dated_milestone")}

    # DEEP-DOSSIER OVERRIDES (2026-07-03): the workflow's Phase 0 re-underwrites each candidate's
    # load-bearing fields from live sources before the CRO/Director consume them. Validation and
    # the stamped entries must use the SAME corrected numbers the Director sized on — not the
    # stale board dossier in _basket13_candidates.json. A FIRED/BROKEN dossier is a hard kill.
    for d in (res.get("dossiers") or []):
        c = bysym.get(d.get("symbol"))
        if not c:
            continue
        if d.get("catalyst_live") is False:
            c["_dossier_dead"] = d.get("catalyst_status")
        for k in ("fair_value_target", "downside_floor", "dated_milestone",
                  "valuation_method", "resolution_driver", "staging", "win_prob"):
            if k == "resolution_driver" and isinstance(d.get(k), str) and " " in d[k]:
                continue                       # driver is a cap tag, never prose
            if d.get(k) is not None and d.get(k) != c.get(k):
                c["board_" + k] = c.get(k)
                c[k] = d[k]

    # explicit stamp-time exclusions (e.g. an unverifiable blocking condition) -> counterfactuals
    picks, excluded = [], []
    for p in picks_all:
        if p["symbol"] in excludes:
            excluded.append(p)
            passed.append({"symbol": p["symbol"],
                           "passed_because": f"EXCLUDED AT STAMP: {excludes[p['symbol']]}"})
        else:
            picks.append(p)

    # the price the book actually carries per pick: CRO live, capped at the entry limit when pending
    live_map, src_map, pend_map, hedge_map = {}, {}, {}, {}
    for p in picks:
        sym = p["symbol"]
        v = cro_by.get(sym) or {}
        live, src = cro_live_price(v, sym)
        if live is None:
            live, src = bysym.get(sym, {}).get("live_price"), "board_snapshot"
        limit = entry_limit_of(v.get("conditions"))
        if limit is not None and isinstance(live, (int, float)) and live > limit + TOL:
            pend_map[sym] = limit                  # resting limit — not held at stamp
            live_map[sym] = limit                  # caps checked as-if-filled at the limit
        else:
            live_map[sym] = live
        src_map[sym] = src
        h = hedge_of(v)
        if h:
            hedge_map[sym] = h

    # driver re-tags (Director vs board) — logged, never silent
    retags = [{"symbol": p["symbol"], "from": bysym.get(p["symbol"], {}).get("resolution_driver"),
               "to": p.get("resolution_driver"), "authority": "Director (CRO-conditioned)"}
              for p in picks
              if p.get("resolution_driver") and bysym.get(p["symbol"], {}).get("resolution_driver")
              and p["resolution_driver"] != bysym[p["symbol"]]["resolution_driver"]]

    # COMBINED-BOOK caps: existing UNRESOLVED entries are LOCKED (run to resolution) and consume
    # headroom. Validate held + new together; never re-pick a locked name. (restamp = fresh book.)
    held = [] if restamp else [e for e in load_tracker().get("entries", []) if not e.get("resolution")]
    held_syms = {e["symbol"] for e in held}
    picks = [p for p in picks if p["symbol"] not in held_syms]
    held_pseudo = [{"symbol": e["symbol"], "weight_pct": e.get("weight_pct"),
                    "resolution_driver": e.get("resolution_driver"), "super_cluster": e.get("super_cluster"),
                    "expression": e.get("expression") or {}} for e in held]
    bysym_v, live_v = dict(bysym), dict(live_map)
    for e in held:                          # held names may be absent from candidates (--exclude-held)
        bysym_v[e["symbol"]] = {"valuation_method": e.get("valuation_method"), "staging": e.get("staging"),
                                "downside_floor": e.get("downside_floor"), "super_cluster": e.get("super_cluster"),
                                "lane_canon": e.get("lane_canon"), "live_price": e.get("entry_price")}
        live_v[e["symbol"]] = e.get("entry_price") or e.get("limit_price")

    # EQUAL WEIGHT (2026-07-28): overwrite whatever the Director proposed BEFORE validating, so
    # the caps are checked against the weights the book will actually carry. The Director's
    # weight_pct is now advisory-at-best and deliberately ignored — he owns selection and
    # expression; sizing is arithmetic.
    if EQUAL_WEIGHT:
        _n_book = len(held_pseudo) + len(picks)
        if _n_book:
            _w = round(INVESTED_PCT / _n_book, 4)
            _proposed = {p["symbol"]: p.get("weight_pct") for p in picks if p.get("weight_pct") is not None}
            for _p in held_pseudo + picks:
                _p["weight_pct"] = _w
            print(f"EQUAL WEIGHT: {_n_book} seats x {_w}% = {INVESTED_PCT}% invested "
                  f"({round(100 - INVESTED_PCT, 2)}% cash)")
            if _proposed:
                print(f"  Director's proposed weights IGNORED (sizing is mechanical): {_proposed}")

    viol = validate(held_pseudo + picks, bysym_v, live_px=live_v, held_syms=held_syms)
    if viol:
        print("CAP VALIDATION FAILED — basket NOT stamped:")
        for x in viol:
            print("  X " + x)
        if not force:
            sys.exit(1)
        print("  (--force: stamping anyway)")

    t = load_tracker()
    if restamp:
        # ARCHIVE, NEVER DELETE (fixed 2026-07-28). This used to do
        #   t["entries"], t["non_selections"], t["runs"] = [], [], []
        # which destroyed three calibration assets outright: the realized resolution record, the
        # counterfactual ledger (every pass with its price0/spy0 — the only measure of whether the
        # Director's PASSES are good), and the decision history. A re-founding changes the BOOK;
        # it must not erase the evidence the book was judged on.
        # non_selections + runs are cross-book ledgers and are CARRIED, not archived.
        if t.get("entries") or t.get("marks"):
            t.setdefault("book_archive", []).append({
                "closed": stamp_date,
                "reason": "re-founding (restamp)",
                "final_nav": (t.get("marks") or [{}])[-1].get("nav"),
                "n_entries": len(t.get("entries", [])),
                "n_resolved": len([e for e in t.get("entries", []) if e.get("resolution")]),
                "entries": t.get("entries", []),
                "marks": t.get("marks", []),
                "watchlist_marks": t.get("watchlist_marks", []),
            })
        t["entries"] = []
        t["marks"] = [{"date": stamp_date, "nav": 100.0, "basket_ret_pct": 0.0, "seats": {},
                       "note": "inception — entries stamped at CRO-verified live prices"}]
        t["watchlist_marks"] = []
        # re-founding clears the on-deck book too — but ARCHIVE its audit trail first (never silently
        # erase the continuity ledger). watchlist_resolutions + archive persist across re-foundings.
        if t.get("watchlist_history"):
            t.setdefault("watchlist_history_archive", []).append(
                {"restamp_date": stamp_date, "n_carried_dropped": len(t.get("watchlist_state", {})),
                 "events": t["watchlist_history"]})
        t["watchlist"], t["watchlist_state"], t["watchlist_history"] = [], {}, []

    added, skipped, pending = [], [], []
    for p in picks:
        sym = p["symbol"]
        c = bysym.get(sym, {})
        if open_entry(t, sym):
            skipped.append(sym)
            continue
        is_pend = sym in pend_map
        ep = None if is_pend else live_map.get(sym)
        entry = {
            "symbol": sym, "status": "PENDING_LIMIT" if is_pend else "OPEN",
            "order_date": stamp_date,
            "entry_date": None if is_pend else stamp_date,
            "entry_price": ep,
            "entry_price_source": src_map.get(sym),
            "limit_price": pend_map.get(sym),
            "weight_pct": p.get("weight_pct"),
            "risk_to_floor_pct": rtf_pct(p.get("weight_pct") or 0, live_map.get(sym), c.get("downside_floor"))
                                 if (c.get("valuation_method") != "binary_prob"
                                     or (p.get("expression") or {}).get("type") == "equity") else None,
            "score": c.get("score"), "board_priority": c.get("board_priority"),
            "edge_grade": c.get("edge_grade"), "computed_rr": c.get("computed_rr"),
            "ev_pct": c.get("ev_pct"), "lane_canon": c.get("lane_canon"),
            "resolution_driver": p.get("resolution_driver") or c.get("resolution_driver"),
            "super_cluster": p.get("super_cluster") or c.get("super_cluster"),
            "valuation_method": c.get("valuation_method"),
            "downside_floor": c.get("downside_floor"), "fair_value_target": c.get("fair_value_target"),
            "dated_milestone": c.get("dated_milestone"), "staging": bool(c.get("staging")),
            "expression": p.get("expression") or {},
            "hedge": hedge_map.get(sym),
            "expected_rr": p.get("expected_rr"), "expected_ev": p.get("expected_ev"),
            "entry_rationale": p.get("entry_rationale", ""),
            "invalidation": p.get("invalidation", ""), "review_trigger": p.get("review_trigger", ""),
            "cro_verdict": (cro_by.get(sym) or {}).get("verdict", ""),
            # full CRO four-surface detail stored on the entry -> the review doc is self-contained
            # across runs (each re-debate overwrites _basket13_out.json; the held seats keep theirs).
            "cro_detail": {k: (cro_by.get(sym) or {}).get(k) for k in
                           ("live_edge_check", "tradeability_note", "window_note", "driver_confirmed", "conditions")},
            "resolution": None,
        }
        # Phase-0 deep-dossier provenance (compact): what the same-day re-underwrite corrected
        # vs the board dossier, so each seat's numbers are auditable without _basket13_out.json.
        d = dossier_by.get(sym)
        if d:
            entry["dossier_refresh"] = {k: d.get(k) for k in
                                        ("catalyst_status", "thesis_summary", "discrepancies", "kill_risk")}
        t["entries"].append(entry)
        (pending if is_pend else added).append(sym)

    # re-equalize the WHOLE unresolved book (held + newly stamped) — the authoritative weights
    _n_eq = equalize_weights(t["entries"])
    if _n_eq:
        print(f"  book re-equalized: {_n_eq} unresolved seats @ {round(INVESTED_PCT / _n_eq, 4)}% each")

    # counterfactuals (incl. stamp-time exclusions) — stamped WITH the pass-time price and a
    # SPY reference, so every pass can later be graded (what did passing actually cost/save vs
    # the market?). Without price0/spy0 a pass is an assertion, not a measurable decision.
    spy0 = None
    try:
        from _post_board import fetch_live_quotes as _flq
        _pass_syms = [p["symbol"] for p in passed if live_map.get(p["symbol"]) is None
                      and bysym.get(p["symbol"], {}).get("live_price") is None]
        _pq = _flq(["SPY"] + _pass_syms)
        spy0 = _pq.get("SPY")
        for _s in _pass_syms:
            if _pq.get(_s.upper()) is not None:
                live_map.setdefault(_s, _pq[_s.upper()])
    except Exception as _e:
        print(f"  WARN pass-stamp quotes unavailable ({_e}) — price0/spy0 may be None on this run")
    for p in passed:
        c = bysym.get(p["symbol"], {})
        px0 = live_map.get(p["symbol"])
        if px0 is None:
            px0 = c.get("live_price")
        t["non_selections"].append({
            "symbol": p["symbol"], "date": stamp_date, "passed_because": p.get("passed_because", ""),
            "score": c.get("score"), "edge_grade": c.get("edge_grade"),
            "lane_canon": c.get("lane_canon"), "resolution_driver": c.get("resolution_driver"),
            "price0": px0, "spy0": spy0,
        })
    # on-deck WATCHLIST — PERSISTENT book (carry-forward; never silently drop an un-resolved name).
    # See build_watchlist() for the full contract. wl_state persists each name's marking basis +
    # de-prioritized flag + the display cache across re-debates; watchlist_history is the audit ledger.
    wl_delta = build_watchlist(t, director, passed, bysym, cro_by, stamp_date)
    # EVENT-TRIGGERED PROMOTION (2026-07-14): a single-seat promotion stamp is NOT a re-debate —
    # it must not touch the runs[] ledger, or it would reset the bi-weekly 13-day self-gate and
    # silently push the next FULL re-debate out a week. The workflow marks itself promotion:true.
    is_promotion = bool(res.get("promotion"))
    if not is_promotion:
        t["runs"].append({"run_date": stamp_date, "stamped_at": datetime.date.today().isoformat(),
                          "restamp": bool(restamp),
                          "n_picks": len(picks), "n_passed": len(passed), "n_added": len(added),
                          "n_pending": len(pending), "n_excluded_at_stamp": len(excluded),
                          "n_skipped_open": len(skipped), "cap_violations": len(viol),
                          "retags": retags, "watchlist_delta": wl_delta, "memo": memo})
    else:
        t.setdefault("promotions", []).append({"date": stamp_date, "added": added, "pending": pending,
                                               "cap_violations": len(viol), "memo": memo})
        print("  (promotion stamp: runs[] ledger untouched — bi-weekly re-debate cadence unaffected)")
    save_tracker(t)
    print(f"INJECTED {len(added)} held {added}"
          + (f" + {len(pending)} PENDING_LIMIT {pending}" if pending else "")
          + (f" + {len(excluded)} excluded-at-stamp {[p['symbol'] for p in excluded]}" if excluded else "")
          + (f"; skipped (already open): {skipped}" if skipped else ""))
    if retags:
        print(f"  re-tags logged: " + "; ".join(f"{r['symbol']} {r['from']} -> {r['to']}" for r in retags))
    wl = wl_delta
    print(f"  watchlist: {len(wl['new'])} fresh {wl['new']}, {len(wl['carried'])} carried-fwd {wl['carried']}"
          + (f", {len(wl['cap_trimmed'])} cap-trimmed {wl['cap_trimmed']}" if wl['cap_trimmed'] else "")
          + (f", {len(wl['graduated'])} graduated {wl['graduated']}" if wl['graduated'] else "")
          + (f", {len(wl['resolved_off_deck'])} resolved-off-deck {wl['resolved_off_deck']}" if wl['resolved_off_deck'] else ""))
    print(f"  + {len(passed)} non-selections recorded; caps {'OK' if not viol else 'FORCED'}  -> {TRK}")


# ------------------------------------------------------------- deep-dossier store
# driver -> super-cluster (mirror of _basket13_candidates.SUPER; kept local to avoid a cross-import)
_SUPER = {
    "FDA_approval_decision": "FDA/biotech", "FDA_clinical_readout": "FDA/biotech",
    "FDA_pathway_feedback": "FDA/biotech",
    "US_antitrust": "Deal-completion", "US_sector_regulator": "Deal-completion",
    "CFIUS_FDI": "Deal-completion", "Foreign_regulator": "Deal-completion",
    "Deal_close_generic": "Deal-completion", "Shareholder_vote": "Deal-completion",
    "Deal_litigation": "Deal-completion",
}
def _super_cluster_of(driver):
    return _SUPER.get(driver, "Idiosyncratic")

# driver -> lane, ONLY where unambiguous (the deal-completion drivers are all merger-arb-shaped);
# idiosyncratic/bio drivers map to several lanes, so they are intentionally absent (lane left as-is).
_DRIVER_LANE = {
    "US_antitrust": "merger_arb", "US_sector_regulator": "merger_arb", "CFIUS_FDI": "merger_arb",
    "Foreign_regulator": "merger_arb", "Deal_close_generic": "merger_arb", "Shareholder_vote": "merger_arb",
    "Deal_litigation": "deal_litigation",
}

# descriptive fields that TRACK the latest dossier (facts about the seat); NEVER the frozen
# economics (entry_price/weight_pct/entry_date/order_date/limit_price/expression/entry_rationale).
_PROPAGATE_FIELDS = ("resolution_driver", "valuation_method", "staging",
                     "dated_milestone", "downside_floor", "fair_value_target", "win_prob")

def propagate_dossiers_to_entries(dossier_by):
    """Held seats are NEVER re-stamped — but their DESCRIPTIVE fields must track the latest
    re-underwrite, or the /catalysts card + the mark radars show stale facts. (DDL's card read
    'Refi_restructuring' with a $1.90 floor and no mention of its $717M Meituan sale, while the
    refreshed dossier had Foreign_regulator / floor 1.65 / the deal — because the correction sat
    buried in the dossier store and never reached the entry.) This propagates the corrected
    descriptive axes to each OPEN entry (freezing entry_price/weight/date/expression/rationale),
    recomputes super_cluster from any new driver, stamps a dossier_refresh block the card renders,
    and preserves the ORIGINAL stamp once under entry['stamped']. Returns the list of changes."""
    t = load_tracker()
    today = datetime.date.today().isoformat()
    changed = []
    for e in t.get("entries", []):
        if e.get("resolution"):
            continue
        d = dossier_by.get(e["symbol"])
        if not d:
            continue
        e.setdefault("stamped", {k: e.get(k) for k in (*_PROPAGATE_FIELDS, "super_cluster")})
        diffs = {}
        for k in _PROPAGATE_FIELDS:
            nv = d.get(k)
            if nv is not None and nv != e.get(k):
                diffs[k] = (e.get(k), nv)
                e[k] = nv
        # Reconcile fields DERIVED from the propagated axes (idempotent — kept in sync with the
        # CURRENT driver/floor/target every merge, not only when this run moved them):
        #  - super_cluster + lane_canon follow the driver (a corrected Foreign_regulator name must
        #    not keep rendering its stamp-time 'distressed' lane / 'Idiosyncratic' cluster).
        nsc = _super_cluster_of(e["resolution_driver"])
        if nsc != e.get("super_cluster"):
            diffs["super_cluster"] = (e.get("super_cluster"), nsc)
            e["super_cluster"] = nsc
        nlane = _DRIVER_LANE.get(e["resolution_driver"])   # only the unambiguous deal-completion drivers
        if nlane and nlane != e.get("lane_canon"):
            diffs["lane_canon"] = (e.get("lane_canon"), nlane)
            e["lane_canon"] = nlane
        #  - displayed R:R off the corrected axes (a stale floor left DDL showing 18.69:1 vs ~1.4:1).
        #    Ratio methods only; binaries carry EV, not R:R.
        if e.get("valuation_method") != "binary_prob":
            ep, fv, fl = e.get("entry_price"), e.get("fair_value_target"), e.get("downside_floor")
            if all(isinstance(x, (int, float)) for x in (ep, fv, fl)) and ep > fl:
                rr = round((fv - ep) / (ep - fl), 2)
                for rk in ("computed_rr", "expected_rr"):
                    if e.get(rk) is not None and e.get(rk) != rr:
                        diffs[rk] = (e.get(rk), rr)
                        e[rk] = rr
        # always refresh the dossier_refresh block (the card's "current thesis" source)
        e["dossier_refresh"] = {kk: d.get(kk) for kk in
            ("catalyst_status", "thesis_summary", "discrepancies", "kill_risk",
             "dated_milestone", "resolution_driver", "fair_value_target", "downside_floor")}
        e["dossier_refresh"]["asof"] = today
        if diffs:
            changed.append((e["symbol"], diffs))
    save_tracker(t)
    for sym, diffs in changed:
        print(f"  entry refreshed {sym}: "
              + "; ".join(f"{k} {ov!r}->{nv!r}" for k, (ov, nv) in diffs.items()))
    return changed

def merge_dossier_store(dossier_by, model="claude-opus-5-6"):
    """Merge Phase-0 deep-dossiers into the per-symbol store (most recent re-underwrite
    wins) and print resolution/slip alerts. Used by inject() and the merge-dossiers CLI
    (the held-book refresh in the bi-weekly routine)."""
    dstore_path = os.path.join(BASE, "_basket13_dossiers.json")
    try:
        dstore = json.load(open(dstore_path, encoding="utf-8"))
    except Exception:
        dstore = {"header": "Basket 13 deep-dossiers — one entry per symbol, most recent "
                            "re-underwrite wins. Written by _basket13_inject.py from each re-debate's "
                            "Phase-0 dossiers[]; _basket13_export.py copies to "
                            "frontend/public/basket13_dossiers.json for the /catalysts depth view.",
                  "dossiers": {}}
    today = datetime.date.today().isoformat()
    # "model" is the label for which agent produced this re-underwrite. It is passed in (the
    # merge-dossiers CLI takes --model) rather than hardcoded — the held-book review model is a
    # routine choice (Fable as of 2026-07-20), and a wrong label would misattribute the analysis.
    _MODEL_ALIAS = {"fable": "claude-fable-5", "opus": "claude-opus-5-6",
                    "sonnet": "claude-sonnet-5", "haiku": "claude-haiku-4-5-20251001"}
    model_id = _MODEL_ALIAS.get(model, model)
    for sym, d in dossier_by.items():
        dstore["dossiers"][sym] = {**d, "asof": today, "model": model_id}
    json.dump(dstore, open(dstore_path, "w", encoding="utf-8", newline="\n"),
              indent=1, ensure_ascii=False)
    print(f"dossier store: {len(dossier_by)} refreshed -> {dstore_path}")
    held = {e["symbol"] for e in load_tracker().get("entries", []) if not e.get("resolution")}
    for sym, d in sorted(dossier_by.items()):
        st = (d.get("catalyst_status") or "").upper()
        if st in ("FIRED", "BROKEN") and sym in held:
            print(f"!! RESOLUTION DUE {sym}: dossier says catalyst {st} — "
                  f"python _basket13_inject.py resolve {sym} --type FIRED_WIN|FIRED_LOSS|THESIS_BROKEN --price X")
        elif st == "SLIPPED" and sym in held:
            print(f"!  {sym}: dossier says SLIPPED — review the seat (no adds; consider resolve SLIPPED)")


def merge_dossiers_cli(path, model="claude-opus-5-6"):
    """CLI: merge a workflow output file's dossiers[] into the store (held-book refresh),
    then propagate the corrected descriptive fields onto the held tracker entries so the
    /catalysts card + radars never show stale facts (see propagate_dossiers_to_entries)."""
    out = json.load(open(path, encoding="utf-8"))
    res = out.get("result", out)
    dossier_by = {d["symbol"]: d for d in (res.get("dossiers") or []) if d.get("symbol")}
    if not dossier_by:
        print(f"no dossiers[] found in {path}")
        sys.exit(1)
    merge_dossier_store(dossier_by, model=model)
    propagate_dossiers_to_entries(dossier_by)


# ---------------------------------------------------------------------- resolve
def resolve(symbol, rtype, price, date=None, notes=""):
    t = load_tracker()
    e = open_entry(t, symbol)
    if e is None:
        print(f"No OPEN entry for {symbol}.")
        sys.exit(1)
    if e.get("status") == "PENDING_LIMIT":
        rdate = date or datetime.date.today().isoformat()
        e["resolution"] = {"resolution_date": rdate, "resolution_type": rtype, "exit_price": price,
                           "realized_return_pct": None, "realized_rr": None, "days_held": 0,
                           "catalyst_fired": False, "notes": f"(never filled — resting limit cancelled) {notes}"}
        save_tracker(t)
        print(f"CANCELLED pending {symbol}: {rtype} (never filled)  -> {TRK}")
        try:                       # a cancelled pending seat counted toward caps as-if-filled -> headroom freed
            headroom_scan()
        except Exception as ex:
            print(f"WARN headroom scan failed (resolve unaffected): {ex}")
        return
    rdate = date or datetime.date.today().isoformat()
    ep, fl = e.get("entry_price"), e.get("downside_floor")
    ret = (price / ep - 1) if (ep and price is not None) else None
    h = e.get("hedge")
    if h and h.get("price_at_entry") and notes:
        pass  # hedge-leg exit P&L must be supplied in notes; underlying ret stays the headline
    rr = None
    if ret is not None and isinstance(fl, (int, float)) and ep and ep > fl:
        rr = round(ret / ((ep - fl) / ep), 3)
    try:
        days = (datetime.date.fromisoformat(rdate) - datetime.date.fromisoformat(e["entry_date"])).days
    except Exception:
        days = None
    fired = rtype in ("FIRED_WIN", "FIRED_LOSS", "THESIS_BROKEN")
    e["resolution"] = {"resolution_date": rdate, "resolution_type": rtype, "exit_price": price,
                       "realized_return_pct": round(ret, 4) if ret is not None else None,
                       "realized_rr": rr, "days_held": days, "catalyst_fired": fired, "notes": notes}
    save_tracker(t)
    tail = f"  (ret={ret:+.1%} rr={rr} days={days})" if ret is not None else ""
    print(f"RESOLVED {symbol}: {rtype} @ {price}{tail}  -> {TRK}")
    try:                           # THE EVENT: a freed seat -> scan the on-deck queue immediately
        headroom_scan()
    except Exception as ex:
        print(f"WARN headroom scan failed (resolve unaffected): {ex}")


# -------------------------------------------------------- resolve an ON-DECK-ONLY watchlist name
def wl_resolve(symbol, rtype, date=None, notes=""):
    """Retire a watchlist name that was NEVER seated (no entry in t['entries']) — its catalyst
    fired/expired while on-deck. Seated names resolve through resolve() (the entries flow); this
    is the only logged-close path for an on-deck-only catalyst, so the queue can't accumulate
    dead names forever. Records t['watchlist_resolutions'][sym] + a WL_RESOLVED ledger event,
    then drops it from watchlist_state / watchlist."""
    t = load_tracker()
    if open_entry(t, symbol) is not None:
        print(f"{symbol} has a live entry — use `resolve {symbol}` (the entries flow), not wl-resolve.")
        sys.exit(1)
    if symbol not in (t.get("watchlist_state") or {}):
        print(f"{symbol} is not on the watchlist.")
        sys.exit(1)
    rdate = date or datetime.date.today().isoformat()
    t.setdefault("watchlist_resolutions", {})[symbol] = {"resolution_date": rdate,
                                                          "resolution_type": rtype, "notes": notes}
    t.setdefault("watchlist_history", []).append({"date": rdate, "symbol": symbol, "event": "WL_RESOLVED",
                                                  "prior_status": "watchlisted", "new_status": "resolved",
                                                  "rationale": f"{rtype}: {notes}" if notes else rtype})
    t["watchlist_state"].pop(symbol, None)
    t["watchlist"] = [w for w in t.get("watchlist", []) if w.get("symbol") != symbol]
    save_tracker(t)
    print(f"WL-RESOLVED {symbol}: {rtype} (on-deck-only)  -> {TRK}")


# ----------------------------------------------------------------------- report
def _band(es, key):
    groups = {}
    for e in es:
        groups.setdefault(key(e), []).append(e)
    for g, gs in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        wins = sum(1 for e in gs if e["resolution"]["resolution_type"] == "FIRED_WIN")
        decided = sum(1 for e in gs if e["resolution"]["resolution_type"] in ("FIRED_WIN", "FIRED_LOSS"))
        rr = [e["resolution"]["realized_rr"] for e in gs if e["resolution"].get("realized_rr") is not None]
        exp = [e["expected_rr"] for e in gs if isinstance(e.get("expected_rr"), (int, float))]
        hit = f"{wins}/{decided}" if decided else "0/0"
        mrr = f"{statistics.mean(rr):+.2f}" if rr else "—"
        mexp = f"{statistics.mean(exp):+.2f}" if exp else "—"
        print(f"    {str(g):24} n={len(gs):2}  hit(win/decided)={hit:6}  realized_rr={mrr:6}  vs expected={mexp}")


def report():
    t = load_tracker()
    entries = t["entries"]
    res = [e for e in entries if e.get("resolution")]
    op = [e for e in entries if not e.get("resolution") and e.get("status") != "PENDING_LIMIT"]
    pend = [e for e in entries if not e.get("resolution") and e.get("status") == "PENDING_LIMIT"]
    print(f"BASKET 13 tracker — {len(entries)} entries ({len(res)} resolved, {len(op)} open, {len(pend)} pending-limit), "
          f"{len(t['non_selections'])} non-selections, {len(t.get('runs', []))} runs, {len(t.get('marks', []))} marks")
    if not res:
        print("  no resolved positions yet — analytics begin once positions resolve.")
        return
    print("\n  by lane:");   _band(res, lambda e: e.get("lane_canon"))
    print("\n  by driver:"); _band(res, lambda e: e.get("resolution_driver"))
    print("\n  by edge band:"); _band(res, lambda e: e.get("edge_grade"))
    slip = []
    for e in res:
        dm, rd = e.get("dated_milestone"), e["resolution"]["resolution_date"]
        try:
            if dm:
                slip.append((datetime.date.fromisoformat(rd) - datetime.date.fromisoformat(dm[:10])).days)
        except Exception:
            pass
    sl_ct = sum(1 for e in res if e["resolution"]["resolution_type"] == "SLIPPED")
    if slip:
        print(f"\n  slippage (resolution - milestone date): mean {statistics.mean(slip):+.0f}d, "
              f"median {statistics.median(slip):+.0f}d, n={len(slip)}; SLIPPED resolutions={sl_ct}")
    _watchlist_continuity(t)
    print("\n  -> re-fit the • edge thresholds (2.5/1.5), tilt (0.12), and lane priors from the above (quarterly).")


def _watchlist_continuity(t):
    """On-deck book audit: carried count, de-prioritized (with rationale), most-recent event per
    name, and a CROSS-CHECK that every de_prioritized name has a justifying ledger event (so the
    quarterly re-fit can't mistake an incomplete ledger for a clean carry)."""
    wl = t.get("watchlist", []); wl_state = t.get("watchlist_state", {}); hist = t.get("watchlist_history", [])
    if not wl and not wl_state and not hist:
        return
    deprio = [w for w in wl if w.get("de_prioritized")]
    print(f"\n  WATCHLIST CONTINUITY — {len(wl)} on-deck ({len(deprio)} de-prioritized), "
          f"{len(hist)} ledger events, {len(t.get('watchlist_resolutions', {}))} on-deck resolutions:")
    last_evt = {}
    for ev in hist:                                            # most-recent event per symbol
        last_evt[ev["symbol"]] = ev
    for w in wl:
        ev = last_evt.get(w["symbol"], {})
        tag = "↓deprio" if w.get("de_prioritized") else " active"
        rat = w.get("deprioritization_rationale") or ev.get("rationale") or ""
        print(f"    {w['symbol']:8} {tag}  last={ev.get('event','—'):24} {('· ' + rat[:70]) if rat else ''}")
    _JUSTIFY = {"DEPRIORITIZED", "PASSED_OFF_DECK", "CAP_TRIMMED", "DEPRIORITIZED_NO_RATIONALE"}
    uncovered = [w["symbol"] for w in deprio
                 if not any(e["symbol"] == w["symbol"] and e["event"] in _JUSTIFY for e in hist)]
    if uncovered:
        print(f"    ! LEDGER GAP — de-prioritized with no justifying event: {uncovered}  (investigate before re-fit)")


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    mode = sys.argv[1]
    if mode == "report":
        report()
    elif mode == "headroom":
        headroom_scan()
    elif mode == "resolve":
        ap = argparse.ArgumentParser(prog="_basket13_inject.py resolve")
        ap.add_argument("symbol")
        ap.add_argument("--type", required=True, choices=RES_TYPES, dest="rtype")
        ap.add_argument("--price", type=float, required=True)
        ap.add_argument("--date", default=None)
        ap.add_argument("--notes", default="")
        a = ap.parse_args(sys.argv[2:])
        resolve(a.symbol, a.rtype, a.price, a.date, a.notes)
    elif mode == "merge-dossiers":
        ap = argparse.ArgumentParser(prog="_basket13_inject.py merge-dossiers")
        ap.add_argument("path", help="workflow output JSON carrying dossiers[] (held-book refresh)")
        ap.add_argument("--model", default="opus",
                        help="model that produced this refresh (label for the store; fable|opus|...)")
        a = ap.parse_args(sys.argv[2:])
        merge_dossiers_cli(a.path, model=a.model)
    elif mode == "wl-resolve":
        ap = argparse.ArgumentParser(prog="_basket13_inject.py wl-resolve")
        ap.add_argument("symbol")
        ap.add_argument("--type", required=True, choices=RES_TYPES, dest="rtype")
        ap.add_argument("--date", default=None)
        ap.add_argument("--notes", default="")
        a = ap.parse_args(sys.argv[2:])
        wl_resolve(a.symbol, a.rtype, a.date, a.notes)
    else:
        ap = argparse.ArgumentParser(prog="_basket13_inject.py")
        ap.add_argument("path")
        ap.add_argument("--force", action="store_true")
        ap.add_argument("--entry-date", default=None, dest="entry_date")
        ap.add_argument("--restamp", action="store_true",
                        help="rebuild the inaugural record (clears entries/non-selections/runs/marks, seeds NAV=100)")
        ap.add_argument("--exclude", action="append", default=[],
                        help="SYM=reason — drop a Director pick to non-selections with the logged reason")
        a = ap.parse_args(sys.argv[1:])
        exc = []
        for x in a.exclude:
            sym, _, reason = x.partition("=")
            exc.append((sym.strip(), reason.strip() or "excluded at stamp"))
        inject(a.path, a.force, a.entry_date, a.restamp, exc)


if __name__ == "__main__":
    main()
