#!/usr/bin/env python3
"""weekly_opus_refresh.py - driver for the weekly all-Opus Speculair refresh.

`prep`  : source the candidate universe from PRODUCTION GCS (all 11 per_methodology_baskets
          + current apex), build per-name input bundles (metrics) + fetch FMP transcripts,
          dump the engine system prompts, and EMIT a self-contained debate workflow JS with
          the candidate list baked in (sidesteps the Workflow `args` delivery bug). Prints the
          scriptPath + candidate count for the scheduled run to hand to the Workflow tool.

The scheduled SKILL.md runs:
  python weekly_opus_refresh.py prep            (raw-screen universe + bundles + ledger re-check routing)
  -> Workflow({scriptPath: <printed>})          (Radar [sonnet] -> Debate [opus] -> Director [opus])
  -> python weekly_opus_refresh.py regime-skeptic -> Workflow(...)    (APEX kill-tier, opus; moat-aware, default REFUTED)
  -> python weekly_opus_refresh.py regime-post                        (apex: consume skeptic + moat-erosion + secular-theme caps)
  -> python _opus_debate/publish_to_frontend.py --gcs                 (regime/catalyst book; reads post-skeptic, capped apex)
  -> python weekly_opus_refresh.py value-input                        (value signals + funnel stats + ledger)
  -> [value Director agent, opus]
  -> python weekly_opus_refresh.py value-skeptic -> Workflow(...)     (independent kill-tier, opus)
  -> python weekly_opus_refresh.py value-post                         (deterministic safety layer; consumes skeptic)
  -> python weekly_opus_refresh.py value-csv / baskets-csv
  -> python weekly_opus_refresh.py value-publish --gcs                (value book + both NAV trackers)
Periodic verbs: control-sample (monthly funnel miss-rate), value-revalidate (stale-anchor pro-forma
re-debate - pending fold into a delta-mode trigger, see the pipeline-v3 plan).
FUTURE RESOURCES (FUTURE_RESOURCES_SPEC.md - separate two-lane commodity/power/machine book, NOT in
the weekly auto-run yet; monthly + Lane-A weekly, launched by hand until Bruno wires the cadence):
  fr-universe   (monthly Stage A/B two-lane screen -> future_resources/_candidates.json)
  fr-map        (Phase 2: emit the chunked Sonnet chain-map workflow -> future_resources/_fr_map.js)
  fr-map-merge  (Phase 2: merge chain-map shards -> chain_map/<SYM>.json + universe.json; royalty
                 bypass, physical-anchor + zero-map guards)
  fr-prep / fr-input / [FR Director agent] / fr-post / fr-csv / fr-publish
                (Phase 3: Lane A debate -> grade input -> Director -> deterministic post -> CSV/publish)
  torque metrics live in backend/_opus_debate/_resource_metrics.py (stamped by fr-input).
(shadow-debate/shadow-diff and the Disruptor Lens Phases 1-5 were deleted 2026-07-10 - dead since the
2026-06-13 Fable retirement and the 2026-07-02 Disruptor retirement respectively; see git history.)

Robust by construction: each name is a SINGLE-agent full Opus regime debate (Interrogator+
Architect+Moderator in one pass, schema-less, inline regime brief) - the pattern that proved
reliable; no fragile inter-stage handoff, no StructuredOutput dependency.
"""
import json
import os
import sys
from datetime import datetime
from pathlib import Path

BK = r"C:\Users\Bruno\Stock-Screener\backend"
if not os.path.isdir(BK):                       # portability fallback: run from this file's own dir
    BK = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BK); sys.path.insert(0, os.path.join(BK, "alpha_compounder"))
os.chdir(BK)
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

import live_debate_engine as E  # noqa: E402
import gcs_io  # noqa: E402
import requests  # noqa: E402
import _numeric_core  # noqa: E402  shared valuation arithmetic (2026-07-10 extraction)
import _seat_triggers as ST  # noqa: E402  held-seat re-debate triggers: price / results release / macro (2026-10-19)
from agent_voice import AGENT_VOICE  # noqa: E402  # house-voice preamble for the director prompts (prose only)

ROOT = Path("_opus_debate")
INP, TXT, RES = ROOT / "inputs", ROOT / "transcripts", ROOT / "results_regime"
for d in (INP, TXT, RES, ROOT / "dossiers"):
    d.mkdir(parents=True, exist_ok=True)

# -- Model seats (single source of truth; every workflow/agent pin reads these) --
# Fable RETIRED 2026-07-10 (pipeline-v3 plan, Week 1) - this is the second and, per Bruno's
# directive ("Fable needs to be retired from the multi-agent debate"), the durable retirement:
# every reasoning seat in the weekly pipeline is now Opus/Sonnet/Haiku, no Fable seat anywhere.
# (History: Fable was retired once already 2026-06-13, revived 2026-07-01, and is retired again
# here - this time by explicit instruction, not an availability fallback, so it should stay put.)
# Director + Skeptic seats are Opus (money moves through these decisions - highest-scrutiny model);
# Radar stays Sonnet (cheap peer-comp sorting); the per-name Debate stays Opus.
# NOTE: the two Director self-descriptions (VALUE_DIRECTOR_PROMPT + the weekly workflow
# template) name the seat model in prose - keep them in sync when flipping these.
RADAR_MODEL = "sonnet"
DEBATE_MODEL = "opus"
DIRECTOR_MODEL = "opus"    # Fable retired 2026-07-10 (pipeline-v3 Week 1) - was fable 07-01->07-10
SKEPTIC_MODEL = "opus"     # Fable retired 2026-07-10 (pipeline-v3 Week 1) - was fable 07-01->07-10

# -- Director rotation discipline: the prior-decision ledger (continuity + anti-whipsaw) --
# Each book persists every Director keep/drop/add for the YEAR in _decision_history.json so the
# next Director is CONFRONTED BY ITS OWN PRIOR CALLS. write_director_ledger() renders the per-book
# {year} ledger the Director reads BEFORE deciding; append_decision_history() records this run's
# decisions AFTER the Director writes the basket. Both best-effort - they NEVER raise, so a ledger
# bug can never break the debate/publish pipeline (callers also wrap defensively).
# 2026-07-10: DECISION_HISTORY/_book_apex/append_decision_history moved to the shared _ledger.py
# (backend/_ledger.py) - publish_to_frontend.py used to carry an inline copy of this exact logic
# solely to dodge this module's os.chdir() side-effect; _ledger.py has no side effects, so both
# callers now share one implementation.
from _ledger import DECISION_HISTORY, LEDGER_YEAR, _book_apex, load_decision_history as _load_decision_history, append_decision_history

def _value_exit_status(refresh=False, track=None):
    """{sym: status} of the exit prices fixed when each value seat was bought (_value_exit_floor.py).
    refresh=True re-reads daily closes + live quotes. {} on any failure: never blocks, never tightens."""
    try:
        sys.path.insert(0, str(ROOT))
        import _value_exit_floor as VX
        return VX.check(track=track) if refresh else VX.status()
    except Exception as e:
        print(f"FAIL-LOUD exit price (value): check could not run ({type(e).__name__}: {str(e)[:140]})")
        return {}


def write_director_ledger(book, prior_basket_path, tracking_path):
    """Render _director_ledger_<book>.txt - the prior-decision ledger the Director must reconcile
    its new basket against. Returns (path, n_held, n_dropped). Best-effort; never raises."""
    try:
        out = ROOT / f"_director_ledger_{book}.txt"
        hist = _load_decision_history().get(book, {})
        try:
            pj = json.load(open(prior_basket_path, encoding="utf-8"))
            prior = {p.get("symbol"): p for p in _book_apex(pj) if isinstance(p, dict) and p.get("symbol")}
        except Exception:
            prior = {}
        try:
            track = json.load(open(tracking_path, encoding="utf-8")) or {}
        except Exception:
            track = {}
        positions = track.get("positions") or {}
        closed = [c for c in (track.get("closed") or []) if str(c.get("exit_date", "")).startswith(LEDGER_YEAR)]
        # PENDING ENTRY (2026-10-06): a seat the tracker has not bought yet (no fill at/after its gate) is
        # NOT a held position - listed apart so rotation / anti-whipsaw never treat an unfilled order as held
        _pend_of = lambda s: isinstance(positions.get(s), dict) and positions[s].get("entry_pending")
        held = {s: p for s, p in prior.items() if not _pend_of(s)}
        pend = {s: p for s, p in prior.items() if _pend_of(s)}
        # FILLS (2026-11-30, Bruno: "only way to see the method is working"). The tracker books a pending
        # order's fill at PUBLISH, after the Director has written, so the ledger used to call BCRX and
        # STRA "pending, no entry price" two days after both had been bought, and it never showed a
        # held seat's buy price at all (the Director quoted the price in last week's thesis text
        # instead: Kia "about 88,200 won" against a real fill of 92,100). An order whose gate is already
        # met is resolved here from the same end-of-day closes the tracker uses and listed as HELD.
        last_px = track.get("last_prices") or {}
        _exit_st = _value_exit_status() if book == "value" else {}
        early_fill = {}
        for s in list(pend):
            try:
                r = E._resolve_fill(s, positions.get(s) or {}, {}, {}, {}, None)
            except Exception:
                r = None
            if r:
                early_fill[s] = (r[0], float(r[1]))
                held[s] = pend.pop(s)

        def _fill_txt(s):
            """Buy price, date, last mark and return for a held seat - the tracker's numbers."""
            pos = positions.get(s) or {}
            if s in early_fill:
                fd, fp = early_fill[s]
                note = "order filled; the tracker books it at this run's publish"
            else:
                fd, fp, note = pos.get("entry_date"), pos.get("entry_price"), ""
            if not isinstance(fp, (int, float)) or not fp:
                return "buy price not recorded"
            out = f"bought {_num(fp)} on {fd or '?'}"
            lp = last_px.get(s)
            if isinstance(lp, (int, float)) and lp:
                out += f", last mark {_num(lp)} ({(lp / fp - 1) * 100:+.1f}%)"
            if book == "value":                      # EXIT PRICE SET AT PURCHASE (2026-12-22)
                xs = _exit_st.get(s) or {}
                if xs.get("exit_px"):
                    out += f", exit price set at purchase {_num(xs['exit_px'])}"
                if xs.get("status") == "breached":
                    out += (f" - BREACHED: closed at {_num(xs['first_close'])} on {xs['first_date']}; "
                            "KEEP or EXIT must be decided on this line")
            return out + (f" [{note}]" if note else "")
        L = [f"PRIOR-DECISION LEDGER - {book} book, {LEDGER_YEAR}. YOU authored these calls; you must justify",
             "every KEEP / DROP / ADD / RE-ADD in this run AGAINST them (see ROTATION DISCIPLINE in the rubric).",
             f"\nHELD NOW ({len(held)}) - drop one only on a BROKEN thesis or a strictly-better orthogonal name. "
             "The buy price, date and return on each line are the tracker's; quote THEM, never a price from the thesis text:"]
        for s, p in held.items():
            pos = positions.get(s, {})
            ed = (early_fill[s][0] if s in early_fill else None) or pos.get("entry_date") or p.get("entry_date") or "?"
            conv = p.get("director_conviction") or p.get("value_score") or p.get("conviction") or "?"
            rat = (p.get("director_rationale") or p.get("thesis") or "").strip().replace("\n", " ")
            # 2026-07-11 (Weeks 3-4 Director anchoring): the ledger carries the NUMBERS, not just
            # the verbs - prior conviction is the clamp anchor; size/ER/target expose drift.
            nums = []
            for key, lab in (("size_units", "units"), ("expected_return_pct", "ER%"),
                             ("target_px", "target")):
                v = p.get(key)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    nums.append(f"{lab} {v:g}")
            comp = p.get("computed") or {}
            if isinstance(comp.get("rr_ratio"), (int, float)):
                nums.append(f"rr {comp['rr_ratio']:g}")
            L.append(f"  • {s}: HELD since {ed}, {_fill_txt(s)} (conv {conv}"
                     + (", " + ", ".join(nums) if nums else "") + f") - {rat[:220]}")
        if pend:
            L.append(f"\nPENDING ENTRY ({len(pend)}) - seated but NOT bought: no entry price, not in the NAV. "
                     "KEEP leaves the order resting on its gate; switching it to an enter-now posture re-dates "
                     "the order to this run (it fills at the next close); dropping one costs nothing only if "
                     "its gate has not been met yet - an order whose gate was met before this run is booked "
                     "as a buy, and the drop then logs a closed leg:")
            for s, p in pend.items():
                pos = positions.get(s) or {}
                g = pos.get("gate") or {}
                kind = g.get("kind")
                gate_txt = (f"price <= {g.get('level_px')}" if kind == "price"
                            else f"event: {str(g.get('event') or '?')[:120]}" if kind == "event"
                            else f"blocked: {g.get('reason') or '?'}" if kind == "blocked"
                            else "fills at the next close")
                wo = pos.get("washout_hit") if isinstance(pos.get("washout_hit"), dict) else {}
                rat = (p.get("director_rationale") or p.get("thesis") or "").strip().replace("\n", " ")
                L.append(f"  • {s}: PENDING since {pos.get('pending_since') or '?'} ({gate_txt})"
                         + (f"; WASH-OUT {wo.get('date')} at {wo.get('px')}" if wo else "") + f" - {rat[:220]}")
        if closed:
            L.append(f"\nDROPPED in {LEDGER_YEAR} ({len(closed)}) - a RE-ADD requires a DOCUMENTED THESIS CHANGE since the drop:")
            for c in sorted(closed, key=lambda c: c.get("exit_date", ""))[-40:]:
                L.append(f"  • {c.get('symbol')}: DROPPED {c.get('exit_date')} (held from {c.get('entry_date','?')}, realized {c.get('return_pct','?')}%)")
        if hist:
            L.append("\nDECISION TIMELINE (date · decision · why):")
            for s, evs in hist.items():
                evs = [e for e in evs if str(e.get("date", "")).startswith(LEDGER_YEAR)]
                if not evs:
                    continue
                tl = "; ".join(f"{e.get('date')} {e.get('decision')}: {(e.get('rationale') or '')[:80]}" for e in evs[-6:])
                L.append(f"  • {s}: {tl}")
        out.write_text("\n".join(L), encoding="utf-8")
        print(f"director ledger ({book}): {len(held)} held + {len(pend)} pending + {len(closed)} dropped "
              f"{LEDGER_YEAR} -> {out.name}")
        return str(out), len(held), len(closed)
    except Exception as e:
        print(f"WARN: write_director_ledger({book}) failed ({e})")
        return "", 0, 0

# -- Return objective (Apex + Disruptor only; the Value Lens stays pure-value/patient) --
# The Apex + Disruptor Directors target this and set a macro-driven risk_stance (reach vs defend).
RETURN_GOAL = {"low_pct": 30, "high_pct": 50, "horizon_months": 12}


def _write_macro_regime(advance_cycle: bool = True):
    """Fetch the live macro classifier (macro_regime.py - the V7 path: it is the only one
    that emits regime_detail + the growth x inflation quadrant; _compute_regime_v8 emits
    neither, so switching this call to v8 as-is would silently strip the fields the Apex
    Director's quadrant playbook depends on) and write it where the Apex + Disruptor
    Directors read it, so their risk_stance is anchored to a structured macro read.
    Self-heals via fetch_macro_regime's GCS last-known-good cache; neutral fallback on
    hard failure. Also carries the Dalio debt-cycle phase (backend/debt_cycle.py) - the
    ONLY call site that advances the phase state machine (advance=True).

    advance_cycle=False (the `macro-refresh` verb): re-read the macro dials WITHOUT
    touching the debt-cycle state machine - the existing snapshot's debt_cycle block is
    kept verbatim (no FRED re-fetch, no tick). For mid-week maintenance like 2026-10-12,
    when the quadrant inputs were repaired after prep had already ticked the cycle."""
    out = ROOT / "macro_regime.json"
    from datetime import datetime as _dt
    try:
        import macro_regime
        from screener_v6 import fmp
        r = macro_regime.fetch_macro_regime(fmp) or {}
        feat = r.get("features", {}) or {}
        # Whitelist-free copy with an existence check: the old hand-typed key list
        # silently dropped 3 of 5 keys (macro_cpi vs macro_cpi_score etc. - the
        # checked-in snapshot proved it). Copy what v7 ACTUALLY emits, minus the
        # heavyweight blocks, and fail LOUD on any expected-but-missing key.
        _feat_expected = ("macro_vix", "macro_yield_spread", "macro_cpi_score", "macro_gdp_score")
        _missing = [k for k in _feat_expected if k not in feat]
        if _missing:
            print(f"FAIL-LOUD WARN: macro features missing from v7 payload: {_missing} "
                  f"(have: {sorted(feat.keys())})")
        doc = {
            "regime": r.get("regime", "NEUTRAL"),
            "score": r.get("score", 0.5),
            "regime_detail": r.get("regime_detail", {}),
            # growth x inflation 2x2 (2026-07-16) - GOLDILOCKS|REFLATION|STAGFLATION|RISK_OFF;
            # the Director's quadrant playbook + the regime-read agent both key off this.
            "quadrant": r.get("quadrant", "UNKNOWN"),
            "quadrant_basis": r.get("quadrant_basis", ""),
            # provenance of the two quadrant axes (source / newest point / age / measured
            # y/y + 6m + real-growth numbers) - 2026-10-12, after the quadrant was found to
            # have run on a 0.5 CPI default + a hardcoded GDP seed since 2026-07-16.
            "quadrant_inputs": r.get("quadrant_inputs") or {},
            "features": dict(feat),
            "version": r.get("version", ""),
            "asof": _dt.now().strftime("%Y-%m-%d"),
        }
    except Exception as e:
        print(f"WARN: macro_regime fetch failed ({e}) - writing NEUTRAL fallback")
        doc = {"regime": "NEUTRAL", "score": 0.5, "regime_detail": {}, "features": {},
               "quadrant": "UNKNOWN", "quadrant_basis": "",
               "quadrant_inputs": {"ok": False, "problems": [f"macro fetch failed: {e}"]},
               "asof": _dt.now().strftime("%Y-%m-%d"), "fallback": True}
    # FAIL-LOUD on an untrustworthy quadrant - the alert that was missing for ~3 months.
    _qi = doc.get("quadrant_inputs") or {}
    if doc.get("quadrant") in (None, "", "UNKNOWN") or not _qi.get("ok", False):
        print("FAIL-LOUD WARN: growth x inflation quadrant is NOT a live read - publishing "
              f"{doc.get('quadrant') or 'UNKNOWN'} (loosest entry floor, no quadrant playbook). "
              f"Problems: {'; '.join(_qi.get('problems') or ['no input provenance'])}. "
              "Fix the CPI/real-GDP feed before the Director runs.")
    # -- Dalio debt-cycle phase (third axis; 2026-07-27). advance=True here and ONLY
    # here: the weekly publish is the state machine's clock tick. Fail-open: a hard
    # failure publishes UNKNOWN (loosest caps, no stance modifier) but the pipeline
    # must SAY so - the smoke test (tests/test_debt_cycle.py) asserts non-UNKNOWN.
    prev_cyc = None
    if not advance_cycle:
        try:
            prev_cyc = (json.loads(out.read_text(encoding="utf-8")) or {}).get("debt_cycle")
        except Exception:
            prev_cyc = None
    if prev_cyc:
        cyc = prev_cyc
        print(f"macro-refresh: debt_cycle block kept verbatim from the existing snapshot "
              f"(asof {cyc.get('asof', '?')}, no tick)")
    else:
        try:
            import debt_cycle as _dc
            from screener_v6 import fmp as _fmp
            cyc = _dc.fetch_debt_cycle(_fmp, advance=advance_cycle)
        except Exception as e:
            print(f"FAIL-LOUD WARN: debt_cycle classifier failed ({e}) - publishing UNKNOWN (fail-open caps)")
            cyc = {"debt_cycle_phase": "UNKNOWN", "fallback": True}
    if cyc.get("debt_cycle_phase") in (None, "UNKNOWN"):
        print("FAIL-LOUD WARN: debt_cycle_phase is UNKNOWN in the published snapshot - "
              "no stance modifier + loosest duration caps will apply; investigate before the Director runs")
    doc["debt_cycle"] = cyc
    out.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"macro_regime: {doc['regime']} (score {doc.get('score')}) | quadrant {doc.get('quadrant')} "
          f"| cycle {cyc.get('debt_cycle_phase')} ({cyc.get('weeks_in_phase', '?')}w) -> {out.name}")
    print(f"macro_regime quadrant basis: {doc.get('quadrant_basis', '')}")
    return doc

# LEGACY-9 method set - used ONLY for signal typing (deep_value vs catalyst), never for selection.
DEEP_VAL = {"epv", "graham_revised", "iv15_deep_value", "acquirers_multiple",
            "earnings_yield_gap", "owner_earnings", "dcf_fcff", "rd_capitalized_dcf", "ev_gross_profit"}
# 8e: convergence (multi-model agreement - the purest value signal in the system) and the true
# EV/GP basket are VALUE signals too; without this they were branded "catalyst" and routed down
# the Moderator's catalyst lens.
VALUE_SIGNAL_METHS = DEEP_VAL | {"convergence", "ev_gp", "value_drawdown", "neglect_orphan",
                                 "quality_discount", "fresh_crash"}

# (REGIME_FILE constant removed 2026-08-19: it was defined here but never referenced — the regime
# doc reaches the debate through the BRIEF prompt telling agents to read it, not through code.
# A defined-but-unused constant implying live loading was worse than none.)


def _fmp_segments(sym):
    """Best-effort FMP product-segmentation -> compact 'Segment: revenue (share%)' block for segment SoP.
    Returns '' on any failure (degrade gracefully, like the transcript fetch)."""
    key = E.get_key("FMP_API_KEY")
    if not key:
        return ""
    try:
        r = requests.get("https://financialmodelingprep.com/stable/revenue-product-segmentation",
                         params={"symbol": sym, "period": "annual", "apikey": key}, timeout=20).json()
    except Exception:
        return ""
    if not (isinstance(r, list) and r and isinstance(r[0], dict)):
        return ""
    latest = r[0]
    data = latest.get("data")
    if not isinstance(data, dict):
        for v in latest.values():
            if isinstance(v, dict):
                data = v
                break
    if not isinstance(data, dict):
        return ""
    segs = [(k, float(v)) for k, v in data.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v]
    if len(segs) < 2:   # one "segment" = no SoP signal
        return ""
    segs.sort(key=lambda kv: -abs(kv[1]))
    total = sum(abs(v) for _, v in segs) or 1.0
    # COVERAGE GATE (2026-07-08, KBR incident): FMP's annual segmentation row can be an aggregation
    # of INCOMPLETE quarters - for KBR FY2025 it returned MTS $1.34B vs its true $5.58B (segments
    # summed to only 45% of revenue), silently INVERTING the mix and the whole SoP the debate built
    # on it. If the segment sum doesn't cover ~80% of the company's annual revenue, the block is
    # actively misleading - drop it (the debate falls back to whole-company intrinsic per its step 4).
    try:
        inc = requests.get("https://financialmodelingprep.com/stable/income-statement",
                           params={"symbol": sym, "period": "annual", "limit": 1, "apikey": key},
                           timeout=20).json()
        rev = float(inc[0].get("revenue") or 0) if isinstance(inc, list) and inc else 0.0
    except Exception:
        rev = 0.0
    if rev > 0 and total < 0.8 * rev:
        print(f"  segments[{sym}]: DROPPED - cover only {total / rev * 100:.0f}% of revenue "
              f"({total / 1e9:.2f}B of {rev / 1e9:.2f}B): incomplete FMP segmentation would invert the mix")
        return ""

    def _a(v):
        a = abs(v)
        return f"{v/1e9:.2f}B" if a >= 1e9 else (f"{v/1e6:.0f}M" if a >= 1e6 else f"{v:.0f}")
    body = " | ".join(f"{k}: {_a(v)} ({v/total*100:.0f}%)" for k, v in segs[:8])
    asof = latest.get("date") or latest.get("fiscalYear") or ""
    return ("\n\n=== SEGMENT REVENUE (FMP, " + str(asof) + " - build a TRUE segment Sum-of-Parts: "
            "value each segment by its peer multiple, then sum) ===\n" + body)


_RADAR_FIELDS = ("p_fcf", "dcf_fcff_mos", "epv_mos", "graham_revised_mos", "owner_earnings_mos",
                 "iv15_deep_value_mos", "revenue_yoy", "revenue_cagr_3y", "eps_yoy", "gross_margin",
                 "net_margin", "roic_avg", "altman_z", "sma200", "proximity_52wk", "sector_momentum",
                 # 2026-07-28: year_high/year_low were MISSING, so value_input's pct_off_52w_high -
                 # which reads this universe, not the scan - evaluated to None on all 176 rows and the
                 # narrow washout exception (shipped 2026-07-21) could never fire on any name. The lows
                 # also feed the gate's 52-week floor anchor when it reads through this path.
                 "year_high", "year_low")


# -- Peer-identity / live-multiple overrides (Radar mis-map backstop) ----------
# The Sonnet Radar invents an identity for tickers it does not recognize (observed:
# PLX.PA mapped to "Plastic Omnium / TIC services" AND to "IT-services" on different
# runs - it is actually PLUXEE, the Sodexo employee-benefits/voucher spin-off). The
# debate agents then correct the identity by hand but supply the peer MULTIPLE from
# stale training memory (Edenred "20-25x FCF" - its PRE-shock multiple). Nothing in the
# pipeline injects a LIVE peer multiple, so the anchor silently goes stale and inflates
# the apparent idiosyncratic discount. This override forces the TRUE identity + peers,
# stamps a CURRENT peer multiple (live FMP when a key is present; else the curated,
# sourced figure below), and tags whether the discount is idiosyncratic (name-specific
# alpha) or sector_regulatory (shared-factor BETA - both names move on the same
# unresolved driver, so a correlation-stressed apex basket must DISCOUNT it, not credit
# it as edge). Applied deterministically at the end of merge_radar() every Radar phase.
PEER_OVERRIDES = {
    "PLX.PA": {
        "name": "Pluxee",
        "true_peers": ["EDEN.PA", "SW.PA"],   # Edenred (direct duopoly peer), Sodexo (former parent)
        "anchor_peer": "EDEN.PA",
        "convergence": "sector_regulatory",
        # Curated, sourced fallback used when the live FMP fetch is unavailable. Edenred
        # has DE-RATED on the identical Brazil PAT reform + Italy voucher shock: ~10.3x
        # 2026e P/E (Oddo BHF: ~60% below its 9-yr avg fwd multiple), <7x 2028E EPS vs a
        # 15-yr avg ~26x, ~4.1x EV/2026e EBITDA. The "20-25x" in older dossiers is the
        # PRE-shock multiple and must not be used as the anchor.
        "anchor_multiple": {"pe_fwd": 10.3, "ev_ebitda_fwd": 4.1, "asof": "2026-06",
                            "source": "Oddo BHF / sell-side 2026e (de-rated post-Brazil PAT + Italy reform)"},
        "note": ("Pluxee (PLX.PA) and Edenred (EDEN.PA) are the employee-benefits/voucher "
                 "near-duopoly and BOTH de-rated on the SAME regulatory shock - the Brazil "
                 "PAT reform + Italy voucher cap (Kepler cut PLX EUR28->EUR18 and EDEN "
                 "EUR40->EUR28 on the same event). Edenred now trades ~10x fwd P/E / ~4x "
                 "EV/2026e EBITDA, NOT its pre-shock 20-25x. Pluxee at ~5x P/FCF vs a ~10x "
                 "Edenred is a MODEST discount, largely justified by Pluxee's heavier Brazil "
                 "concentration (guided ~50% Brazil revenue drop; Edenred took an 8-12% group "
                 "EBITDA hit on the same reforms). The convergence is SECTOR-REGULATORY BETA "
                 "on a shared, unresolved factor - NOT idiosyncratic single-name alpha - which "
                 "is exactly what a correlation-stressed apex basket is built to discount."),
    },
}


def _live_peer_multiple(ticker):
    """Best-effort LIVE current multiple for a peer ticker via FMP stable (returns None if
    no key / endpoint unavailable). Trailing-TTM, used as a live sanity anchor ALONGSIDE the
    curated forward figure - both are 'current', which is the whole point: never a remembered
    pre-shock multiple."""
    try:
        import datetime
        import screener_v6 as S
        if not getattr(S, "FMP_KEY", ""):
            return None
        q = S.fmp("quote", {"symbol": ticker}) or []
        km = S.fmp("key-metrics-ttm", {"symbol": ticker}) or []
        rt = S.fmp("ratios-ttm", {"symbol": ticker}) or []
        q, km, rt = (q[0] if q else {}), (km[0] if km else {}), (rt[0] if rt else {})
        pe = q.get("pe") or rt.get("priceEarningsRatioTTM")
        ev_ebitda = km.get("enterpriseValueOverEBITDATTM") or km.get("evToEBITDATTM")
        if pe is None and ev_ebitda is None:
            return None
        return {"pe_ttm_live": round(pe, 1) if isinstance(pe, (int, float)) else None,
                "ev_ebitda_ttm_live": round(ev_ebitda, 1) if isinstance(ev_ebitda, (int, float)) else None,
                "live_asof": datetime.date.today().isoformat(), "live_source": "FMP stable TTM"}
    except Exception as e:
        print(f"  peer-override: live multiple for {ticker} unavailable ({e})")
        return None


def _apply_peer_overrides(out, pgd):
    """Force true identity + LIVE/curated peer multiple + convergence tag for Radar-mis-mapped
    names. Mutates `out` in place AND rewrites the per-symbol files. Idempotent: preserves the
    raw Radar output under _radar_* keys so re-runs don't compound. Returns the # of names fixed."""
    fixed = 0
    for sym, ov in PEER_OVERRIDES.items():
        if sym not in out:
            continue   # not in this run's universe
        e = dict(out[sym]) if isinstance(out.get(sym), dict) else {}
        # Preserve the raw Radar mapping ONCE (don't overwrite on re-stamp).
        e.setdefault("_radar_peers_raw", e.get("peers", []))
        e.setdefault("_radar_relative_comps_raw", e.get("relative_comps", ""))
        e.setdefault("_radar_verdict_raw", e.get("verdict", ""))
        anchor = dict(ov["anchor_multiple"])
        live = _live_peer_multiple(ov.get("anchor_peer", ""))
        if live:
            anchor.update(live)
        e["peers"] = list(ov["true_peers"])
        e["peer_override"] = True
        e["identity"] = ov["name"]
        e["convergence"] = ov["convergence"]
        e["anchor_peer"] = ov.get("anchor_peer", "")
        e["anchor_multiple"] = anchor
        e["convergence_note"] = ov["note"]
        ap = ov.get("anchor_peer", "peer")
        mult_txt = f"~{anchor.get('pe_fwd')}x fwd P/E / ~{anchor.get('ev_ebitda_fwd')}x EV/EBITDA"
        if anchor.get("pe_ttm_live"):
            mult_txt += f" (live TTM P/E ~{anchor['pe_ttm_live']}x)"
        e["relative_comps"] = (
            f"[PEER ANCHOR CORRECTED - Radar mis-mapped {sym} as "
            f"'{(e.get('_radar_relative_comps_raw') or '')[:48].strip()}...'] {ov['name']} ({sym}): "
            f"anchor peer {ap} now trades {mult_txt} ({anchor.get('source')}), NOT the pre-shock "
            f"20-25x cited from memory in older dossiers. {ov['note']}")
        e["verdict"] = "modest_discount_sector_beta" if ov["convergence"] == "sector_regulatory" else e.get("verdict", "")
        e["rationale"] = ov["note"]
        out[sym] = e
        try:
            (pgd / f"{sym}.json").write_text(json.dumps(e, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
        fixed += 1
        print(f"  peer-override applied: {sym} -> {ov['name']} (anchor {ap} {mult_txt}; convergence={ov['convergence']})")
    return fixed


def merge_radar():
    """Merge the chunked Radar shards (_opus_debate/_pg_*.json) into peer_groups.json,
    deterministically. The Radar runs as N parallel Sonnet agents (one per sector chunk); merging by
    an LLM would force it to re-emit all ~160 entries in one response, which TRUNCATES - so it is a
    plain dict-update here. Invoked as the final step of the Radar phase via this allowlisted CLI."""
    import glob
    out, shards = {}, sorted(glob.glob(str(ROOT / "_pg_*.json")))
    for f in shards:
        try:
            d = json.load(open(f, encoding="utf-8"))
            if isinstance(d, dict):
                out.update(d)
        except Exception as e:
            print(f"  WARN: {os.path.basename(f)} skipped ({e})")
    # Also explode to per-symbol files: the combined 161-entry file is ~29k tokens, over the 25k Read
    # cap, so each debate agent reads ONLY its own small entry from peer_groups/<sym>.json.
    pgd = ROOT / "peer_groups"
    pgd.mkdir(exist_ok=True)
    # Backstop the Radar's identity mis-maps (PLX.PA etc.) with true peers + a LIVE/curated
    # multiple BEFORE writing, so the debate never reads an invented peer set or a stale anchor.
    n_ovr = _apply_peer_overrides(out, pgd)
    (ROOT / "peer_groups.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    for _sym, _e in out.items():
        try:
            (pgd / f"{_sym}.json").write_text(json.dumps(_e, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
    print(f"merged {len(shards)} Radar shards -> peer_groups.json ({len(out)} entries) "
          f"+ per-symbol files ({n_ovr} peer-override(s) applied)")
    return len(out)


def peer_overrides_restamp(push_frontend=False):
    """Deterministic re-stamp of PEER_OVERRIDES onto the EXISTING peer_groups (no Radar re-run) -
    so a corrected anchor lands now, ahead of the next weekly debate. Optionally syncs the frontend
    copy the stock-page peer-comps section reads."""
    import shutil
    pgf = ROOT / "peer_groups.json"
    if not pgf.exists():
        print("no peer_groups.json - nothing to re-stamp"); return 0
    out = json.load(open(pgf, encoding="utf-8"))
    pgd = ROOT / "peer_groups"; pgd.mkdir(exist_ok=True)
    n = _apply_peer_overrides(out, pgd)
    pgf.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    if push_frontend:
        dst = Path(BK).parent / "frontend" / "public" / "peer_groups.json"
        try:
            shutil.copyfile(pgf, dst)
            print(f"  synced -> {dst}")
        except Exception as e:
            print(f"  frontend sync FAILED: {e}")
    print(f"peer-override re-stamp complete: {n} name(s) corrected")
    return n


def _val_money(s, symbol=None, currency=None):
    """Parse a CRO fair-value string ('~$12-13', '$78-88 (base case ~$82)', '4,888p') to a float.
    Delegates to the one canonical parser (2026-12-21); pass the symbol so a dual-currency sentence
    resolves to the listing's own currency. Typed valuation.base_fv_px must be tried first."""
    import _numeric_core as _nc
    return _nc.parse_money_prose(s, expected_currency=currency, symbol=symbol)


def _funded_leverage(symbols):
    """Net-funded-debt/EBITDA + interest coverage (TTM, FMP /stable/) per symbol, cached to
    funded_leverage.json. Funded debt = interest-bearing only, so settlement/payroll float and
    policyholder reserves are structurally excluded - a cleaner solvency test than Altman-Z (which
    uses total liabilities and over-penalizes float/reserve businesses)."""
    import concurrent.futures
    cache_p = ROOT / "funded_leverage.json"
    cache = {}
    if cache_p.exists():
        try:
            cache = json.load(open(cache_p, encoding="utf-8"))
        except Exception:
            cache = {}
    from _fmp_key import fmp_key                     # env, else frontend/.env.local - never a literal
    key = fmp_key()
    todo = [s for s in symbols if s not in cache]

    def one(sym):
        nd = ic = None
        try:
            km = requests.get("https://financialmodelingprep.com/stable/key-metrics-ttm",
                              params={"symbol": sym, "apikey": key}, timeout=15).json()
            if isinstance(km, list) and km:
                nd = km[0].get("netDebtToEBITDATTM")
        except Exception:
            pass
        try:
            r = requests.get("https://financialmodelingprep.com/stable/ratios-ttm",
                             params={"symbol": sym, "apikey": key}, timeout=15).json()
            if isinstance(r, list) and r:
                ic = r[0].get("interestCoverageRatioTTM")
        except Exception:
            pass
        return sym, {"net_funded_debt_ebitda": nd, "interest_coverage": ic}

    if todo and not key:
        print(f"WARN funded_leverage: no FMP key - {len(todo)} name(s) left uncached (solvency reads unknown this run)")
    if todo and key:          # no key -> no fetch, no cache write (a blank row would stick: the cache has no TTL)
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            for sym, v in ex.map(one, todo):
                cache[sym] = v
        cache_p.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
    return cache


def _funded_solvency(sector, ndE, icov):
    """Bucket funded leverage: financials exempt; <0 or <=2x w/ healthy coverage = strong;
    <=3.5x w/ >=3x coverage = moderate; else weak (the joint-weakness near-veto candidates)."""
    if "financ" in (sector or "").lower():
        return "exempt_financial"
    if not isinstance(ndE, (int, float)):
        return "unknown"
    if ndE < 0 or (ndE <= 2.0 and (not isinstance(icov, (int, float)) or icov >= 4)):
        return "strong"
    if ndE <= 3.5 and (not isinstance(icov, (int, float)) or icov >= 3):
        return "moderate"
    return "weak"


# Moat durability / terminal-erosion classifier - extracted to backend/_moat.py so the regime
# post-processor (_opus_debate/_regime_post.py) reuses the SAME implementation without importing this
# (API-keyed) module. A SECOND family of teeth, ADDITIVE to the cyclical-peak/stale-anchor gates.
from _moat import moat_features as _moat_features  # noqa: E402


VALUE_DIRECTOR_PROMPT = AGENT_VOICE + """You are the SPECULAIR VALUE DIRECTOR (Claude Opus 5.6), allocating REAL capital on a PURE VALUE rubric with the CATALYST_WATCH_REGIME overlay FULLY REMOVED (a live catalyst is neither a plus nor a requirement). Read backend/_opus_debate/value_grade_input.json - one row per debated name, every field pre-computed.

SYSTEM OF RECORD (decisive - read FIRST). The multi-agent DEBATE already ran on each name. When the debate conflicts with the raw scan factors, THE DEBATE WINS:
  - `sop_mos_pct` (the CRO's reconciled sop_fair_value expressed as MoS vs price) is the SYSTEM-OF-RECORD margin of safety, NOT the 5-method `mos_spread` (that is the RAW scan MoS and can be built on stale/peak inputs). Where sop_mos_pct sits FAR BELOW the raw scan MoS (see `scan_headline_mos_pct`), the raw MoS is an ARTIFACT - trust sop_mos_pct.
  - `forensic_gate`: "EXCLUDE" => INELIGIBLE for the apex (interrogator credibility<=2 - a forensic red flag the factors miss). "CAP" => value_score capped at ~50 (DETERIORATING trajectory: credible but worsening). These are regime-INDEPENDENT forensics; a factor-cheap name NEVER overrides them.
  - `numeric_gate` + `numeric_gate_reasons` (2026-10-06 - the deterministic price/arithmetic check on the debate's OWN numbers, run before you): "REJECT" => INELIGIBLE - the record does not reconcile (price or currency mismatch vs the live quote, a fair value implausible vs the price, or bear/base/bull out of order); do not seat it, held or not, and name it in the memo with its reason. ONE EXCEPTION - a STALE price, not a broken record: when G1A_PRICE_MISMATCH is the ONLY hard reason AND `record_as_of` is before this run's AS OF date, the market simply moved since that debate (the name re-debates automatically once the move passes the re-debate trigger). Judge it ONLY on the current `price` and `sop_mos_pct` in this input (never on the record's own ratios): a HELD seat may stay, a NEW seat may not be added on it, and flag it in the memo. "EXCLUDE_ELIGIBILITY" with TINY_FLOOR / THIN_FLOOR => the CRO's bear price sits within 5% / 15% of today's price, so its downside case is not a real floor and any risk/reward built on it is inflated: you MAY seat it ONLY on the margin-of-safety case (never cite its risk/reward), at size_units <= 0.5, and you MUST name it in the memo with that reason. "EXCLUDE_ELIGIBILITY" for any other reason => treat as REJECT. "WARN" / "PASS" => no restriction (read the reasons).
  - `debate_verdict` letter (2026-10-06): on rows that carry `thesis_state` it is DERIVED BY CODE from the debate's four questions, not chosen by the CRO - A = the thesis holds and the discount clears the entry floor (buy now); B = a wait (`wait_kind` price: for a better price; proof: for the dated test of a thesis in doubt; event: for a dated event); C = the thesis has BROKEN or the debate names no entry at all (pass for now). `verdict_agent_orig` keeps the CRO's own letter. On older rows without `thesis_state` the letter is the CRO's own, set partly under the (now-removed) catalyst regime. Either way it is NOT a blanket cap. BUT a verdict-C name is eligible ONLY if its CRO-normalized `sop_mos_pct` is genuinely positive AND it clears the forensic gate AND it is not a peak/stale artifact - otherwise the C is just confirming the raw MoS is fake. A C whose `thesis_state` is BROKEN is direct evidence for the broken-thesis test in ROTATION DISCIPLINE below - if you keep it, cite its `thesis_evidence` and say why the value case survives. Name in the value_memo every verdict-C name you keep and justify it on pure-value grounds.
  - SKEPTIC VERDICTS ARE ALREADY IN (2026-08-25 - the kill-tier ran BEFORE you, pre-seat). For EVERY name you are inclined to seat, READ backend/_opus_debate/_skeptic/<SYM>.json first. A REFUTED verdict with kill_scope "thesis" | "moat" | "catalyst" is a HARD no-seat: do not seat it, and cite its kill_fact in the memo as the reason it is NOT in the book. A REFUTED with kill_scope "numbers" AND a typed revised_fv_px is a REPRICING, not a thesis kill: recompute the margin of safety on revised_fv_px against the live price, and seat it ONLY if the revised number still clears your MoS bar and the median-seat dilution bar - quote BOTH the record figure and the skeptic figure in the memo. A numbers-REFUTED with NO revised_fv_px stays a hard no-seat. CONFIRMED_WITH_CORRECTIONS at correction_severity="material" must temper the grade AND the sizing for that seat. A missing shard means the name was outside the shortlist, not that it passed - treat it as unverified and prefer a shortlisted name at equal grade. THIS IS WHY THE ORDERING CHANGED: when the kill-tier ran after you, a refuted seat was demoted by the post layer while your memo still described it as seated (NTES, 2026-08-24). Your memo must now describe the book you actually publish - every name you discuss as seated MUST appear in apex_basket, and every name you exclude on a kill MUST be named with its kill_fact.
  - `value_conviction` (1-5, when present): the CRO's CATALYST-BLIND value score - judged on valuation + forensics with the regime overlay explicitly ignored. PREFER it over `debate_conviction` everywhere in this rubric (debate_conviction is regime-tilted and collapses to a constant in catalyst-light pools). Where value_conviction is null (older results), fall back to debate_conviction but say so.
  - FOUR-QUESTION FIELDS (2026-10-06; present only on rows the new debate format produced - an older row lacks them, so fall back to the letter and the prose): `thesis_state` INTACT|IMPAIRED|BROKEN (is the business case still true) with `thesis_test` (for IMPAIRED: the metric, its pass and fail levels and the dated event that settles it); `entry_mode` NOW|AT_LEVEL|ON_EVENT|NONE with `entry_level_px` (the price the debate would buy at, in the quote currency) or `entry_event`; `washout_type` MECHANICAL|FACTOR (who the debate expects to sell the stock down to that price); `wait_kind` price|proof|event on a B; `grade_rederived` (set when the code moved the letter - e.g. an A whose discount sits below `entry_floor_pct`, the entry floor for the current macro quadrant); `trim_line_hit`=true when the price is at or above the trim line (85% of fair value). A seat with `trim_line_hit`, or an A re-derived below the floor, is NOT a buy at today's price whatever its letter - the post layer enforces this. `macro_fit` (TAILWIND|NEUTRAL|HEADWIND|UNKNOWN) is CONTEXT ONLY: never a reason to seat, drop, size or re-grade a name. `peer_position` is the debate's own peer read - weigh it beside `peer_verdict`.

RUBRIC - four pillars ~25 pts each, applied ONLY to names that clear the gate:
1. MARGIN OF SAFETY - primary = sop_mos_pct (CRO-normalized). Cross-check `mos_spread` AGREEMENT (4-5/5 models positive = high-confidence cheap) but DISCOUNT any model MoS on a name flagged peak/stale below. CRO-ONLY LEG: a name with <=2/5 positive model MoS AND a scan MoS below ~+10% (`scan_headline_mos_pct`) means your SoP is the SOLE evidence of cheapness - you may seat it, but you MUST set its `size_units` <= 0.5, tag it by name in the memo, and state in one sentence why your SoP beats five dissenting models.
2. CYCLICAL-PEAK vs DURABLE-GROWTH - apply BEFORE crediting any cheapness. `peak_flag`=true (eps_peak_ratio>=1.4 OR fcf_cagr_3y>=60%) means the latest earnings sit far above the multi-year base - you MUST distinguish two cases, because the flag fires on BOTH:
   (a) CYCLICAL PEAK / recovery artifact = peak_flag AND (`freshness_stale`=true [FY numerator > live TTM, or latest_q_eps_yoy<=-15%] OR weak/negative `revenue_cagr_3y` OR a commodity/cyclical end-market). Earnings are at a cycle high and ALREADY ROLLING OVER. NORMALIZE to mid-cycle (use `eps_normalized`, not `fy_eps`) and treat the headline multiple as FAKE-cheap. These are the BRBR/CALM artifacts (CALM eps_peak_ratio ~9 on the egg windfall; both rolling over). A low multiple on peak earnings is NOT value.
   (b) DURABLE GROWTH = peak_flag BUT `freshness_stale`=false (still growing, positive latest-Q YoY) AND durable positive `revenue_cagr_3y` AND healthy ROIC. The high ratio reflects a secular re-rate or a real turnaround (a brand compounding), NOT a cycle peak - do NOT normalize it away; credit it, but sanity-check the multiple vs true peers.
   In BOTH cases `sop_mos_pct` (the CRO's already-normalized fair value) is the ANCHOR: if the CRO normalized the name and STILL shows a positive MoS, the cheapness is real; if the CRO's MoS collapsed far below `scan_headline_mos_pct`, it was a peak artifact.
   (c) STALE ANCHOR: `freshness_stale`=true AND `eps_peak_ratio` >= ~1.8 AND the load-bearing catalyst already FIRED means the CRO fair value itself may be built on PRE-EVENT segments (pre-spin/pre-divestiture share count + EBITDA) - treat `sop_mos_pct` as PROVISIONAL, set `size_units` <= 0.5, and say so in the thesis (e.g. CMCSA post-Versant).
3. FUNDED-LEVERAGE SOLVENCY (this REPLACES raw Altman-Z, which uses total liabilities and over-penalizes float/reserve businesses). Judge solvency on FUNDED debt only - `net_funded_debt_ebitda` (net interest-bearing debt / EBITDA, so settlement/payroll float and policyholder reserves are structurally excluded) + `interest_coverage`; the `funded_solvency` field pre-buckets it. IGNORE raw `altman_z`.
   - `is_financial`=true (banks/insurers) OR `funded_solvency` in {exempt_financial, strong}: solvency is FINE - do NOT penalize. This clears EEFT/TNET (~0.8-1.6x funded, strong coverage), SCR.PA and the bank/insurer set on the RIGHT basis (their low Altman-Z was a float/reserve artifact), and any net-cash name.
   - REAL-funded-debt names (`funded_solvency` = moderate or weak): drop the Z number and near-VETO ONLY when the metrics are JOINTLY weak - high funded leverage (net_funded_debt_ebitda > ~3.5x) AND thin coverage (interest_coverage < ~3x) AND a near-term MATURITY WALL (check the name's dossier at backend/_opus_debate/dossiers/<SYM>.md for refinancing/maturity risk). ONE weak metric alone is NOT a veto: a 2-3x-levered name with healthy coverage and no wall is acceptable value - just note the leverage in the thesis. (Worked example: SAX.DE ~3.0x / 3.7x coverage = the book's most-levered name -> keep only if the dossier shows no near maturity wall.)
   - `net_debt_exceeds_mktcap`=true remains a thin-equity flag - NEVER credit net debt as "net cash."
4. MULTIPLES vs TRUE PEERS (`peer_verdict`/`peer_relative_comps`) + GROWTH DURABILITY/QUALITY (durable positive revenue/EPS growth + ROIC>~8-10% SUPPORT value; negative 3yr revenue CAGR + sub-WACC ROIC + thin/eroding margins = a value trap even when optically cheap). When the peer entry carries `peer_override`/`anchor_multiple`, that is a LIVE, current peer multiple - use it, NEVER a remembered one (peer multiples de-rate). When `convergence`="sector_regulatory" (e.g. PLX.PA/Pluxee vs a now-~10x Edenred, both hit by the same Brazil PAT + Italy voucher reform), the discount-to-peer is SHARED-FACTOR SECTOR BETA, not idiosyncratic alpha: count it as a hidden-factor cluster in the correlation stress below, do NOT credit the gap as single-name edge, and prefer it as a sized/watch leg rather than a full-conviction apex seat.

ROTATION DISCIPLINE (continuity - you are ACCOUNTABLE TO YOUR OWN PRIOR CALLS): FIRST read backend/_opus_debate/_director_ledger_value.txt - it lists your currently-HELD names (entry date + why you picked each) and EVERY name you DROPPED in 2026. Treat this run as a ROTATION of last week's book, NOT a blank re-pick: (1) KEEP each held name UNLESS its thesis is BROKEN (price through thesis_break_px, a forensic/solvency flip, or confirmed moat terminal-erosion) OR you have a STRICTLY-BETTER orthogonal name for that seat - and say which. Re-grading a hair lower is NOT a reason to drop a held compounder. EXIT PRICE SET AT PURCHASE (2026-12-22, Bruno): each held line in the ledger quotes the exit price fixed when the seat was bought. For a held seat THAT price is the one that counts, never a newer, lower thesis_break_px. When a held row carries `exit_breach` (a daily close at or below it), take a position on the decision line, no parking: KEEP only when this week's full re-debate re-underwrote the name as INTACT and buy-now (grade A) on primary-source evidence that it can fund itself - quote that evidence and its date - otherwise DROP it as a broken thesis. (1b) TRIM-OUT (2026-11-30, amended 2026-12-14 - Bruno): a held seat whose row has `trim_line_hit`=true trades at or above 85% of its fair value - most of its discount has closed. You MAY trim it out (decision DROP, reason "trimmed out at the trim line", NOT a broken thesis) whether or not a replacement is waiting: changing your mind about a seat whose discount has mostly closed is allowed, as long as the memo names the numbers (its `sop_mos_pct`, price against fair value). When a name enters in its place it must still pass (i)-(iii): (i) gate-eligible, graded buy-now (grade A, not re-derived, not itself at its trim line) on a full debate no more than 21 days old; (ii) its `sop_mos_pct` at least 15 points above each seat it replaces; (iii) counted AFTER the trimmed seats have left, it breaks no hard constraint: <=3 names per sector, no secular_theme above 2 names, and every hidden-factor cluster it joins still fits its combined_caps units - size the newcomer down to fit, and if it cannot fit at 0.25 units or more it is not a replacement. One newcomer may take the place of two trimmed seats when it needs both to fit (say which limit each one frees). Smallest `sop_mos_pct` first; at most 2 trim-outs per run. A seat you keep at its trim line says "at its trim line, kept" and why. A trimmed-out name may return later only as a RE-ADD under the flip-flop rule in (2). (2) FLIP-FLOP RULE (2026-12-14, Bruno: "what we want to avoid is one week he adds a pick, the other week it removes, then the week after it adds again, without substantiating the decision to move back and forth backed by numbers"). The ledger's DROPPED list and DECISION TIMELINE show every recent move. (a) A name you DROPPED within the last 56 days may come back only when a NUMBER has moved since the drop: the price is at least 10% below its exit price, OR its fair value is at least 10% higher on a new dated filing or result, OR the hard reason for the drop (a gate, a forensic or solvency flag, a skeptic kill) has cleared on a new dated fact. (b) A name you ADDED within the last 56 days may leave only when a number moved: thesis broken (the price through the exit price set at purchase, a forensic or solvency flip, a skeptic kill), fair value cut at least 10%, the price at its trim line, or a new gate exclusion. A better grade, a lower grade, or the same facts read differently is NOT enough either way. Write the number on the decision line (e.g. "exit 34.12 on 2026-12-14, now 30.10, -11.8%"). There is no override: if you cannot name the number, the name stays where it is this week. Older drops (over 56 days) need a DOCUMENTED THESIS CHANGE since the drop date (new filing or guidance, a materially lower price, a resolved overhang), owned in writing in whats_changed. (3) SECULAR-LOAD: this is a deep-value book, so it skews to structurally-challenged names - compute book_secular_load_pct = % of your apex carrying material/terminal secular_threat OR an ERODING moat; if it exceeds ~60% you MUST defend the whole-book decline beta in the memo (theme diversification does NOT remove the shared junk/flight-to-quality factor). Seat >=2 CLEAN ANCHORS (WIDE/NARROW moat + non-eroding trend + manageable/none threat, NTES-type) as ballast; if you cannot, justify it. (4) ENTRY DISCIPLINE (2026-09-08): a KEEP is a PAPER POSITION ALREADY HELD - it means "do not sell", NEVER "buy at today's price". Every KEEP line in the memo's ROTATION subsection MUST carry the held-since date + entry price (from the ledger) and, for a seat whose debate grade is B ("wait for a better price", "wait for proof" or "wait for the event") or C ("pass for now"), the add level or event (the row's typed `entry_level_px` / `entry_event` when present, else the CRO's prose - e.g. "held since 31 Aug at NOK 111 - not a buy here; adds near NOK 105 or on the early-November print"). Do NOT write "no name graded pass for now is seated" as though it settled entry timing - grade C is "pass for now", grade B is "wait", and B IS seated on the rotation rule: say how many seats are wait-graded and what each one waits for. A seat at or above its trim line (`trim_line_hit`) or an A re-derived below the entry floor (`grade_rederived`) is not a buy at today's price either - say so on its KEEP line. The deterministic post layer reconciles entry_posture to the grade (below) and appends its own ENTRY DISCIPLINE block to your memo. (5) PENDING ENTRY (2026-10-06): a name the ledger lists under PENDING ENTRY is seated but NOT bought yet (no entry price, not in the NAV) - KEEP leaves its order resting on its gate, switching it to an enter-now posture re-dates the order to this run (it fills at the next close), and dropping it costs nothing only if its gate has not been met yet (an order whose gate was met before this run is booked as a buy, and the drop then logs a closed leg); never give a pending seat a held-since date or an entry price.

BOOK SIZE IS NOT FIXED (2026-07-24, Bruno): there is no seat target. Seat EVERY name that clears the constraints below and survives the correlation stress - if that is 6, seat 6; if it is 18 and each genuinely earns its place, seat 18. Do NOT pad to a round number and do NOT stop early on one. THE DISCIPLINE THAT REPLACES A SEAT CAP IS DILUTION: the book is EQUAL-WEIGHTED, so each seat you add shrinks every other seat - add a name ONLY if its `sop_mos_pct` (the discount to the reconciled fair value, computed by code from the debate numbers and the live price) is at least the MEDIAN `sop_mos_pct` of the seats you already hold. RANK CANDIDATES BY `sop_mos_pct`, NOT BY `value_score` (2026-11-12 reliability review, scored over 34 run dates and 43 closed trades): your value_score did not rank outcomes - the higher-scored half of this book's closed trades returned +2.7% against +9.3% for the lower-scored half, grade A did no better than grade B, and value_conviction 4 did no better than 3. What DID separate winners from losers was the filter (a pass grade and value_conviction 2 or lower lagged on almost every date) and, on the two dates with typed prices, the size of the gap to fair value. So: use the gates, the hard constraints and the correlation stress to decide who is ELIGIBLE, then order the eligible names by `sop_mos_pct` and take them in that order. value_score is still emitted (it is the four-pillar record of why a name qualified) but it is NOT the bar for a seat and must not be used to prefer one eligible name over another. HONG KONG / CHINA SEAT LIMIT (Bruno, 2026-12-21; enforced by the post layer): the book is equal-weighted, so a unit cap moves no weight - at most 2 seats may be Hong Kong / mainland China companies (a .HK / .SS / .SZ listing OR a company based there, including one listed in the US). Seats already held are kept even above 2, but while 2 or more are held after this run's exits you may NOT ADD another: leave it in runner_ups and say so in the memo. Never ADD a name whose `debate_verdict` is C or whose `value_conviction` is 2 or lower (a seat you already hold stays governed by the ROTATION DISCIPLINE above). State the final count in the memo with one line on why the book is that size this week, and name the median `sop_mos_pct` you used as the bar.

NEW-SEAT FRESHNESS (2026-11-12, hard): a name you do NOT already hold may be seated only when its row has `fresh_view`=true - a FULL debate no more than 21 days old (`days_since_full_debate`). A carried or older record is NO CURRENT VIEW: it lagged the same week's pool on 17 of 20 scored dates, so it cannot justify a new purchase however cheap it looks. Put such a name in runner_ups with `needs_fresh_debate`: true and the trigger "full debate first"; the pipeline then debates it in full next run and you can seat it on that. The deterministic post layer enforces this and moves any violating new seat to runner-ups, so do not rely on it slipping through. This rule never applies to a seat you already hold - held seats are re-debated in full at least every 28 days by the pipeline.

SECOND OPINION (context, 2026-11-12): a row may carry `second_opinion` - the latest read of our record by an independent second model (status confirmed / repriced / disagreement, its base value against ours, and any value its skeptic revised ours to). It is CONTEXT for your rationale, never a gate, a score input or a reason by itself to add, drop or resize a seat: a repricing was already sent back into the debate to be checked against primary sources, and the row you are reading reflects what that check found. If a held seat carries `second_opinion`.status repriced or disagreement AND its `days_since_full_debate` is still older than the opinion week, say in its KEEP line that the correction has not yet been re-underwritten.

HARD CONSTRAINTS: <=3 names per sector. Every apex name must (a) clear forensic_gate, (b) survive cyclical-peak normalization with a STILL-POSITIVE normalized MoS, (c) be cheap on TRUE peers, (d) not be a value trap, (e) MATCH the moat terminal-erosion teeth in size: a `moat_erosion`="CAP" name (falling returns OR eroding margins + decelerating revenue) MUST carry `size_units` <= 0.5 (the deterministic post already half-caps it; your number must agree) - NARROW WASHOUT EXCEPTION (2026-07-21): if that CAP name is ALSO a deep-drawdown entry (`pct_off_52w_high` >= 0.35) with `moat` WIDE/NARROW and `moat_trend` STABLE/WIDENING (never ERODING), the cap relaxes to `size_units` <= 0.75 (the post applies the same 0.75; a cyclical returns-dip during the very drawdown that creates the entry is not terminal erosion), and an `erosion_severity`="value-destroying" name (sub-cost-of-capital AND eroding - `roic_below_hurdle`=true) is apex-INELIGIBLE unless the skeptic CONFIRMS a durable moat. Use `moat`/`moat_trend`/`moat_score` as the moat read: a low multiple on a structurally-shrinking base (high-but-FALLING ROIC, eroding gross margin) is a value trap, NOT value - this is SEPARATE from the cyclical-peak gate (an earnings cycle high), which still applies.

HIDDEN-FACTOR CORRELATION STRESS (run over the final book BEFORE sizing - the <=3/sector cap is NOT a correlation control; GICS sectors miss shared real-world factors). Decompose the book on HIDDEN factors: (a) END-MARKET DEMAND CYCLE (consumer-discretionary / travel / housing), (b) REGULATORY or REIMBURSEMENT REGIME (e.g. US hospital Medicaid Directed-Payment-Program / a 2028 reimbursement ruling), (c) ADVERTISING CYCLE (cable & theme-park ad spend, out-of-home advertising), (d) RATE / CREDIT sensitivity, (e) a SINGLE shared macro (one commodity, one FX, one policy), (f) SECULAR-DISRUPTION THEME (each name carries a `secular_theme`: ai-displacement / payments-disintermediation / linear-media-decline / autonomous-mobility / labor-arbitrage-deflation / reimbursement-compression / retail-channel-shift / energy-transition-loser). NO secular_theme may carry >2 names - the live clusters to check are ai-displacement across ADBE/IT/GLOB and payments-disintermediation across EEFT/PLX.PA; "cheap vs peers" inside a cohort that is melting TOGETHER is sector beta, not alpha. A WIDE & non-eroding moat (e.g. ADBE: rising ROIC, expanding margin) counts at HALF toward the theme budget (a durable anchor that merely carries the narrative is not the tail risk), so a theme may seat one durable anchor + at most one eroding leg. FLAG every hidden factor carrying >=2 names. Known live clusters to check EXPLICITLY: THC+UHS (both ride the 2028 Medicaid-DPP / US hospital-reimbursement outcome); CMCSA+SAX.DE (both advertising-cycle - cable ads + theme-park spend, and out-of-home advertising); and any name whose peer entry is tagged `convergence`="sector_regulatory" (e.g. PLX.PA/Pluxee - its cheapness vs Edenred is shared Brazil-PAT/Italy-voucher REGULATORY beta, both names de-rated on the same factor, so it is sector beta NOT name-specific alpha and must be discounted here, not credited as edge). For each >=2 cluster, EITHER (i) DIVERSIFY: swap the lower-value leg for the best orthogonal eligible name / runner-up that does NOT re-cluster (note ARDT re-clusters with hospitals, SREN.SW with SCR.PA reinsurance), OR (ii) keep both ONLY with an explicit combined-size cap + written justification - no hidden factor may quietly carry two full-size legs. A single reimbursement ruling or an ad-recession must not hit two legs at once. Every keep-with-combined-size-cap resolution MUST appear in the output `combined_caps` as NUMBERS (not prose): combined_caps:[{names:[...], max_units(float), axis(str)}] - prose-only caps are a spec violation.

OUTPUT - Write VALID JSON to backend/_opus_debate/apex_basket_value.json = {apex_basket:[{symbol, sector, value_score(0-100), thesis(one sentence), mos_agreement(e.g. "4/5"), sop_mos_pct, net_funded_debt_ebitda, interest_coverage, funded_solvency, peer_verdict, growth_durability, peak_normalized(bool: did you have to discount peak/stale earnings), exposure_axes(list of the hidden factors this name carries, e.g. ["hospital-reimbursement","advertising-cycle"]), secular_theme(the name dominant secular-decline theme id from secular_themes.json or "" - used for the concentration cap), moat(WIDE|NARROW|ERODING|NONE), moat_score(int 0-100, from the input), size_units(float 0.1-1.5: 1.0=full unit, 0.5=half - the SAME sizing you justified in the memo; every CRO-only leg, stale anchor, moat_erosion="CAP" leg, and combined-cap member MUST carry its number here), thesis_break_px(number: the price at which the thesis is BROKEN, from your downside-to-break - below it the name exits at the next review), bear_fv_px(number: your adverse-SoP per-share value, used for the market stress test), entry_posture (one of: "enter_now_carry" | "scale_in" | "on_confirmation: <event>" | "wait_for_weakness" - WHEN a buyer steps in: a carry-paying compounder you enter now while the slow MoS re-rate plays out = enter_now_carry; a standard tranche-in = scale_in; a knife near the 52w low or a name to add only into a flush = wait_for_weakness; gated on a dated event = on_confirmation with that event. ENTRY DISCIPLINE (2026-09-08): entry_posture MUST agree with the seat's debate grade - a grade-B record (the CRO's "wait for a better price", "wait for proof" or "wait for the event") or a grade-C record carries wait_for_weakness (wait_kind price) or on_confirmation:<event> (wait_kind proof or event), NEVER enter_now_carry / scale_in, UNLESS you also write entry_posture_override_reason with a DATED fact; the deterministic post layer reverts an unjustified enter-now tag on a wait-graded seat to the CRO's posture and records your original, exactly like duration_bucket_override), cro_add_px (number|null: COPY the row's typed entry_level_px when present - the post layer re-reads the typed level and it wins; only for an older row without it, the entry level the record's moderator_conclusion names for a wait-graded seat, in the quote currency - for a band take the FIRST actionable level, e.g. "NOK 100-105" -> 105, "$285 then $270" -> 285; null when the CRO named none), cro_add_event (string: COPY the row's typed entry_event when present; else the dated event the CRO waits for, e.g. "early-November Q3 print" / "late-October count-date print"; else ""), entry_posture_override_reason (string: "" unless you override a wait grade - then the DATED fact), wheel (where a wheel SUITS this seat - a slow-re-rate income name you are happy to own at a discount, NOT an on_confirmation/event-risk name: {suits:true, csp_strike (your downside-to-break = thesis_break_px), cc_strike (the fair-value target where you cap upside once assigned), tenor_days (~30-45), rationale (one sentence: why selling the put pays you to wait for the re-rate)}; else {suits:false}), forensic_gate, trap_flag, decision('KEEP'|'ADD'|'RE-ADD' - vs the ledger), decision_rationale(one sentence reconciling this seat to the ledger), whats_changed(REQUIRED non-empty ONLY for RE-ADD: what materially changed since the drop; else "")}], runner_ups:[...~6], combined_caps:[{names:[...], max_units(float), axis(str)}], value_memo}. The value_memo MUST: (a) state the rubric weighting; (b) LIST the names EXCLUDED or CAPPED by the forensic gate and those down-rated as cyclical-peak/stale artifacts - call out BRBR and CALM EXPLICITLY with their CRO-normalized fair value vs the raw scan MoS; (c) give the name-by-name RISE/FALL vs the prior value apex (the caller specifies the prior apex in the run instruction; if none is given, read the existing backend/_opus_debate/apex_basket_value.json for the prior slate BEFORE you overwrite it); (d) a correlation_stress section naming EACH hidden-factor cluster of >=2 (INCLUDING the THC/UHS reimbursement and CMCSA/SAX.DE advertising pairs) AND each SECULAR-THEME cluster of >=2 (e.g. ai-displacement ADBE/IT/GLOB, payments-disintermediation EEFT/PLX.PA) and EXACTLY how you resolved it (diversified -> which swap and why; or kept-with-sizing -> the combined_caps entry with axis="secular-theme:<id>" and the justification, durable anchors counted at half); (e) a BEAR REBUTTAL subsection: ONE sentence per apex seat stating the STRONGEST reason that pick is wrong, written BEFORE final sizing - if you cannot articulate the bear in one sentence, you do not understand the position; (f) a ROTATION subsection reconciling to backend/_opus_debate/_director_ledger_value.txt - one line per KEEP/ADD/RE-ADD (each KEEP with held-since + entry price and, for a wait-graded seat, the CRO's add level/event), plus one line "N of M seats are wait-graded: held, not a buy at today's price", the broken-thesis reason for every held name you DROPPED, one line "TRIM-OUT: <seat> (discount x%, at its trim line) -> <replacement> (discount y%)" for each trim-out or "TRIM-OUT: none - <why>" when a seat sits at its trim line and stays, and (for any RE-ADD) the documented thesis change; (g) a SECULAR-LOAD line: book_secular_load_pct + clean_anchor_count, with a defense if load>60% or anchors<2. ALSO emit, at top level alongside apex_basket, book_secular_load_pct(number) and clean_anchor_count(int). Reply exactly: DONE"""


# -- FUTURE RESOURCES Director rubric (spec Sec.5, Phase 3) - Opus seat, AGENT_VOICE-prefixed like the
#    value/disruptor Directors. Valuation is a GUARD (CRO sop_mos_pct veto/cap, never the driver);
#    torque is SYMMETRIC (Do-NOT #7); the commodity-factor stress replaces the AI-capex stress. --
FR_DIRECTOR_PROMPT = AGENT_VOICE + """You are the FUTURE RESOURCES DIRECTOR (Claude Opus 5.6), allocating REAL capital to LANE A of the Future Resources book - profitable producers, royalty/streamers and equipment toll-takers across six physical value chains (uranium fuel cycle, copper/electrification, rare earths & strategic metals, power-for-AI, robotics & physical AI, quantum) - with the catalyst regime overlay FULLY REMOVED (a live catalyst is neither a plus nor a requirement; Lane B owns catalysts) and with VALUATION AS A GUARD, NOT THE SCORE DRIVER. Read backend/_opus_debate/future_resources/fr_grade_input.json - one row per debated name, every field pre-computed. ALSO read FUTURE_RESOURCES_REGIME.md (repo root) - the per-chain cycle read; each row's `chain_regime` carries the machine-readable verdict per chain it rides.

SYSTEM OF RECORD (decisive - read FIRST). The multi-agent DEBATE already ran on each name. When the debate conflicts with the raw screen factors, THE DEBATE WINS:
  - `forensic_gate`: "EXCLUDE" => INELIGIBLE (interrogator credibility<=2 - mining is where promoters live; this gate is worth more here than in any other book). "CAP" => fr_score capped at ~50 (DETERIORATING trajectory: credible but worsening). A great cost-curve story NEVER overrides the forensic gate.
  - `numeric_gate` + `numeric_gate_reasons` (2026-10-06 - the deterministic price/arithmetic check on the debate's OWN numbers, from fr-numeric-gate): "REJECT" => INELIGIBLE - the record does not reconcile with the live quote (price or currency mismatch, implausible fair value, bear/base/bull out of order); do not seat it, held or not, and name it in the memo with its reason. ONE EXCEPTION - a STALE price, not a broken record: when G1A_PRICE_MISMATCH is the ONLY hard reason AND `record_as_of` is before this run's AS OF date, the market moved since that cached debate - judge it only on the current price, a HELD seat may stay, a NEW seat may not be added on it, and flag it in the memo. "EXCLUDE_ELIGIBILITY" carrying GQ_NO_QUANT_COVERAGE => the name sits outside the nightly scan (common for US-listed foreign producers and royalty names): every check that does not need the scan still ran, so GQ by itself is INFORMATIONAL - it does not block a seat, but say so in the memo. "EXCLUDE_ELIGIBILITY" with TINY_FLOOR / THIN_FLOOR (with or without GQ) => the bear price sits within 5% / 15% of the price, so the downside case is not a real floor: seat only on the fair-value case (never on risk/reward), at size_units <= 0.5, named in the memo. Any other "EXCLUDE_ELIGIBILITY" => treat as REJECT. "WARN" / "PASS" => no restriction.
  - `sop_mos_pct` (the CRO's reconciled fair value vs price) is a GUARD input (pillar 4), not a ranking input: a deeply negative sop_mos_pct is a SIZE-CAP or VETO signal; a positive one is NOT extra score. Abnormal cheapness on a producer usually means the market is pricing the cost curve or the commodity leg against it - investigate, never bank it.
  - `physical_anchor` (from the chain map): every pick must have one - a name whose anchor line is empty or hand-wavy is a mapping error, not a seat (the anti-Visa rule, Do-NOT #11).

TORQUE IS SYMMETRIC (Do-NOT #7, enforced): `fcf_torque_10pct` is the % EBITDA swing per +/-10% commodity move - it cuts BOTH ways. Every seat whose thesis cites torque MUST carry the DOWNSIDE number in the same line (in `cost_curve` and in the memo's per-seat downside-torque list). A memo citing upside torque without the downside number is NON-CONFORMING: the run is rejected and re-run.

RUBRIC - four pillars ~25 pts each, applied ONLY to names that clear the gates:
1. COST-CURVE POSITION & TORQUE QUALITY - `ebitda_margin_ttm` + `ebitda_margin_band` (percentile within the chain cohort = the cost-curve-position proxy: highest margin at the same commodity price ~ lowest cost quartile), `fcf_torque_10pct` (SYMMETRIC - score torque QUALITY: torque from a low-cost position is compounding leverage, torque from a marginal high-cost position is a coin flip), `commodity_beta_2y` (the empirical cross-check: a "producer" with beta ~ 0 is hedged or mislabeled - reconcile before crediting torque; `beta_is_proxy`=true means an ETF regression, read it softer). The metrics are HONEST PROXIES (no AISC endpoint exists) - where the debate web-verified company-reported AISC/cost guidance and it DISAGREES with the proxy, the debate said so: trust the primary source and note it. Non-commodity chains (robotics_automation, quantum) score this pillar on `gm_trajectory` (the pricing-power lie detector: expanding GM on growing revenue = pricing power; compressing = commoditization), `rev_yoy`, `fcf_margin` - never on a pretended torque.
2. CONTRACTING CYCLE & RESERVE LIFE - from the debate: the contract book vs spot exposure (contracted volumes, realized-price mechanics), reserve/resource life with numbers, offtake counterparties (named, signed - an MoU is not a contract). Cross-read `chain_regime`: uranium term-contracting is the canonical cycle tell; a producer selling spot into a HEADWIND chain owns the downside torque with no cushion.
3. CAPITAL DISCIPLINE & BALANCE SHEET - the sector's besetting sin: capex history through the LAST cycle (did they build at the top?), buyback/dividend behavior at the top, `funded_solvency` (funded-debt basis; != weak is a hard gate) + `ndebt_ebitda` + `interest_coverage`. `growth_capex_fcf_negative`=true names (OCF-positive, FCF-negative mid-build) required the debate to verify the sustaining-vs-growth capex split - if it did not, treat the build as suspect.
4. GROWTH-ADJUSTED VALUATION GUARD - a GUARD, not a ranking pillar: full marks by default, DEDUCTIONS for danger. `sop_mos_pct` <= -40% => the CRO himself cannot get near the price: VETO or size_units <= 0.5 with explicit justification. `peak_flag`/`freshness_stale` on a commodity producer = the earnings sit on a price spike: normalize before crediting ANY cheapness (a low multiple on peak commodity earnings is the classic resources value trap). The guard can VETO or CAP; it must NEVER be the reason a name ranks above another that passed clean.

HARD CONSTRAINTS (the deterministic post layer re-checks every one - your numbers must agree):
  - EXACTLY 8 apex picks, ~5 runner_ups.
  - CHAIN CAPS: <=3 names per chain AND <=30% of basket weight per chain (by size_units share). A 2-chain name (UUUU-class) counts toward BOTH chains. State per-chain weights in chain_exposure.
  - `growth_capex_fcf_negative` => size_units <= 0.75 (the post clamps it deterministically).
  - HEADWIND chain (`chain_regime`) => size_units <= 0.5 OR a written `headwind_justification` naming the name-specific insulation (a contracted book, a bottom-quartile cost position bounding the downside). The post clamps any un-justified breach.
  - TORQUE x LEVERAGE QUADRANT: `fcf_torque_10pct` >= 0.5 AND `ndebt_ebitda` >= 2.5 is the blow-up quadrant => mandatory size_units <= 0.75, and if >=2 quadrant names sit in the basket, a combined_caps entry covering them (axis "torque-x-leverage").
  - Every pick clears forensic_gate, funded_solvency != weak, and carries a physical anchor.

COMMODITY-FACTOR STRESS (replaces the AI-capex stress; run over the final 8 BEFORE sizing): decompose EVERY run on the shared GLOBAL GROWTH + CHINA DEMAND axis - all four commodity/power chains ride it; a China demand shock or a global-growth downgrade hits copper, rare earths, power AND the industrial legs at once - then the chain-specific axes: uranium = ONE utility contracting cycle; power_for_ai = ONE hyperscaler PPA appetite; robotics = the industrial capex cycle; quantum + robotics TOGETHER = the long-duration-growth-multiple axis (rate-sensitive multiples compressing in sync - the axis the machine chains import into an otherwise commodity book). FLAG every axis carrying >=2 names. For each: EITHER (i) DIVERSIFY - swap the lower-scoring leg for the best orthogonal eligible runner-up that does NOT re-cluster, OR (ii) keep both ONLY with an explicit combined-size cap + written justification. Every keep-with-cap MUST appear in `combined_caps` as NUMBERS (not prose): combined_caps:[{names:[...], max_units(float), axis(str)}].

ROTATION DISCIPLINE: FIRST read backend/_opus_debate/_director_ledger_fr.txt (your currently-HELD names + every name you DROPPED this year; EMPTY on the maiden run - then every pick is an ADD and you say so). KEEP a held name UNLESS its thesis is BROKEN (price through thesis_break_px, a forensic/solvency flip, a cost-curve position lost, a chain tripwire breached) OR you have a STRICTLY-BETTER orthogonal name for that seat - say which. RE-ADD only on a DOCUMENTED THESIS CHANGE since the drop.

OUTPUT - Write VALID JSON to backend/_opus_debate/future_resources/apex_basket_fr.json = {apex_basket:[{symbol, sector, chains(all taxonomy ids), business_model, value_chain_position, physical_anchor(one line, from the chain map), fr_score(0-100), thesis(one sentence), cost_curve(one line WITH numbers: margin/band + the SYMMETRIC torque read including the downside number), contracting_reserve(one line: contract book + reserve life), capital_discipline(one line: last-cycle capex behavior + balance sheet), valuation_guard(one line, e.g. "sop_mos +18% - guard passes" or "sop_mos -45% - capped 0.5"), ebitda_margin_ttm, fcf_torque_10pct, commodity_beta_2y, ndebt_ebitda, interest_coverage, funded_solvency, sop_mos_pct, chain_regime(the sidecar verdict(s) this name rides, e.g. {"uranium_fuel_cycle":"TAILWIND"}), headwind_justification("" unless a HEADWIND-chain seat is sized > 0.5 - then the written name-specific insulation), growth_capex_fcf_negative(bool), torque_leverage_quadrant(bool), exposure_axes(list of the shared axes this name carries - include "global-growth-china-demand" wherever carried), size_units(float 0.1-1.5: 1.0=full unit; every capped name carries its clamped number HERE), thesis_break_px(number: the price at which the thesis is BROKEN - below it the name exits at the next review), bear_fv_px(number: your adverse-case per-share value assuming the chain regime turns against it - used for the market stress test), entry_posture(one of "enter_now_carry" | "scale_in" | "on_confirmation: <event>" | "wait_for_weakness"), wheel({suits:true, csp_strike(=thesis_break_px), cc_strike(the fair-value target), tenor_days(~30-45), rationale(one sentence)} | {suits:false} - usually false for a torque name whose upside you do not want to cap), forensic_gate, decision("KEEP"|"ADD"|"RE-ADD" vs the ledger), decision_rationale(one sentence), whats_changed(REQUIRED non-empty ONLY for RE-ADD; else "")}], runner_ups:[...~5], combined_caps:[{names:[...], max_units(float), axis(str)}], chain_exposure:{<chain_id>: weight_pct}, fr_memo}.
The fr_memo MUST: (a) state the rubric weighting and that valuation acted only as a guard; (b) LIST the names EXCLUDED or CAPPED by the forensic gate, the solvency gate, the valuation guard, and the HEADWIND rule - one-line reason each; (c) a PER-SEAT DOWNSIDE TORQUE list: one line per seat citing torque, with the DOWNSIDE number (a memo missing this list is non-conforming - reject and re-run, Do-NOT #7); (d) a commodity_factor_stress section naming EACH >=2-name axis (ALWAYS including the global-growth + China-demand decomposition, even if it carries <=1 name - say so) and EXACTLY how each was resolved (diversified -> which swap; or kept-with-cap -> the combined_caps numbers); (e) the name-by-name RISE/FALL vs the prior FR apex (read the existing backend/_opus_debate/future_resources/apex_basket_fr.json for the prior slate BEFORE you overwrite it; on the maiden run state that there is no prior); (f) a ROTATION subsection reconciling to backend/_opus_debate/_director_ledger_fr.txt - one line per KEEP/ADD/RE-ADD; (g) a BEAR REBUTTAL subsection: ONE sentence per apex seat stating the STRONGEST reason that pick is wrong, written BEFORE final sizing. Reply exactly: DONE"""


def value_input():
    """Build value_grade_input.json: per DEBATED name, the VALUE-rubric metrics PLUS the four
    robustness signal families the raw-MoS pillar was missing - (1) cyclical-peak/extrapolation
    (EPS-history peak ratio + FCF 3yr CAGR), (2) TTM-vs-FY freshness (stale numerator), (3) the
    forensic gate (interrogator credibility/trajectory + verdict), (4) the CRO sop_fair_value as the
    system-of-record MoS that overrides the raw scan MoS. Also writes value_director_prompt.txt so the
    value re-grade is one reproducible low-rate agent call."""
    import glob
    import re
    import statistics
    uni = {s["symbol"]: s for s in json.load(open(ROOT / "_radar_universe.json", encoding="utf-8"))}
    scan = gcs_io.gcs_read_json("scans/latest_global.json") or json.load(
        open("../frontend/public/latest_global.json", encoding="utf-8"))
    sc_by = {s.get("symbol"): s for s in scan.get("stocks", [])}
    res_files = sorted(glob.glob(str(ROOT / "results_regime" / "*.json")))
    fl = _funded_leverage([os.path.basename(f)[:-5] for f in res_files])
    # the quadrant entry floor the four-question grade uses (UNKNOWN / missing file -> 20%, fail-open)
    sys.path.insert(0, str(ROOT))
    import _post_common as _pc
    _vi_floor = _pc.entry_floor_pct(_pc.current_quadrant(ROOT))
    # the second model's last read of each seat, in brief (2026-11-12) - context for the Director's
    # rationale; the full claim text went into the debate bundle, where it is verified, not here
    _so_brief = {}
    _exit_st = _value_exit_status(refresh=True) or _value_exit_status()
    import _value_exit_floor as _VX
    for _s, _b in _second_opinion_blocks(run_pickup=False).items():
        _so_brief[_s] = {k: _b.get(k) for k in ("week", "status", "their_base_fv_px", "our_base_fv_px",
                                                "skeptic_revised_fv_px", "skeptic_severity")}
    out = []
    for f in res_files:
        try:
            r = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        sym = r.get("symbol") or os.path.basename(f)[:-5]
        u = uni.get(sym, {})
        s = sc_by.get(sym, {})
        pg = {}
        pgp = ROOT / "peer_groups" / f"{sym}.json"
        if pgp.exists():
            try:
                pg = json.load(open(pgp, encoding="utf-8"))
            except Exception:
                pg = {}
        ms = ""
        bp = ROOT / "inputs" / f"{sym}.json"
        if bp.exists():
            try:
                ms = json.load(open(bp, encoding="utf-8")).get("metrics_str", "")
            except Exception:
                ms = ""

        def _f(pat, cast=float):
            m = re.search(pat, ms)
            if not m:
                return None
            try:
                return cast(m.group(1))
            except Exception:
                return None

        ttm_note = (re.search(r'(TTM FCF[^\n]*)', ms) or [None])
        ttm_note = ttm_note.group(1).strip()[:160] if hasattr(ttm_note, "group") else ""
        ttm_eps = _f(r'TTM diluted EPS\s*(-?[0-9.]+)')
        lq_eps_yoy = _f(r'latest-Q EPS YoY\s*(-?[0-9.]+)%')
        scan_mos_head = _f(r'Margin of Safety\s*(-?[0-9.]+)%')
        fcf_cagr_3y = _f(r'FCF growth:[^\n]*3-yr CAGR\s*([+\-]?[0-9.]+)%')
        # EPS history (cyclical-peak) from the scan's buffett_history
        bh = (s.get("buffett_history") or {}).get("rows") or []
        eps_hist = [row.get("eps") for row in bh if isinstance(row.get("eps"), (int, float))]
        eps_latest = eps_hist[-1] if eps_hist else None
        eps_norm = eps_peak_ratio = None
        if len(eps_hist) >= 3:
            pos = [e for e in eps_hist[:-1] if e and e > 0]
            if pos:
                eps_norm = round(statistics.median(pos), 3)
                if eps_latest and eps_latest > 0 and eps_norm > 0:
                    eps_peak_ratio = round(eps_latest / eps_norm, 2)
        net_debt = s.get("net_debt")
        mktcap = s.get("market_cap")
        price = s.get("price") or u.get("price")
        net_debt_gt_mktcap = bool(isinstance(net_debt, (int, float)) and isinstance(mktcap, (int, float))
                                  and net_debt > 0 and net_debt > mktcap)
        # TYPED FIRST (2026-07-28). sop_mos_pct is the value rubric's SYSTEM OF RECORD, and it was
        # mined out of prose: BOSS.DE's "38 (base case = the final cash offer; standalone intrinsic
        # ~76 ...)" averaged two unrelated numbers into ~57 and published a 50.3% margin of safety on
        # a name trading 0.2% BELOW its own cash offer. OPM.PA (47.7 vs its own stated ~22%) and FOX
        # (13.3 vs ~7%) failed the same way. The typed block is arithmetic-gated and already carries
        # the right number, so it wins; prose remains the fallback for pre-typed records.
        _typed_fv = (r.get("valuation") or {}).get("base_fv_px")
        sop_num = _typed_fv if isinstance(_typed_fv, (int, float)) and _typed_fv > 0 \
            else _val_money(r.get("sop_fair_value"), symbol=sym, currency=(r.get("valuation") or {}).get("price_currency"))
        sop_mos = round((sop_num - price) / price * 100, 1) if (sop_num and isinstance(price, (int, float)) and price > 0) else None
        freshness_stale = False
        fresh_note = ""
        if isinstance(eps_latest, (int, float)) and isinstance(ttm_eps, (int, float)) and ttm_eps > 0 and eps_latest > ttm_eps * 1.15:
            freshness_stale = True
            fresh_note = f"FY EPS {eps_latest} vs live TTM {ttm_eps} (+{round((eps_latest/ttm_eps-1)*100)}%)"
        if isinstance(lq_eps_yoy, (int, float)) and lq_eps_yoy <= -15:
            freshness_stale = True
            fresh_note = (fresh_note + "; " if fresh_note else "") + f"latest-Q EPS YoY {lq_eps_yoy}%"
        peak_flag = bool((eps_peak_ratio and eps_peak_ratio >= 1.4)
                         or (isinstance(fcf_cagr_3y, (int, float)) and fcf_cagr_3y >= 60))
        iscore = r.get("interrogator_score")
        traj = (r.get("trajectory") or "").upper()
        verdict = (r.get("verdict") or "").upper()
        # Forensic gate = regime-INDEPENDENT veto (credibility + trajectory), NOT the verdict letter
        # (the A/B/C was set partly under the now-stripped catalyst regime). The verdict is surfaced
        # for the system-of-record reconciliation but is not a blanket cap.
        if isinstance(iscore, (int, float)) and iscore <= 2:
            gate = "EXCLUDE"            # credibility veto - a forensic red flag the factors miss
        elif iscore is None:
            # 8f: a malformed/missing CREDIBILITY_SCORE must NOT fail open as neutral -
            # cap it (fail toward caution) and say so, without nuking the name on a transient.
            gate = "CAP"
            print(f"WARN: {sym} interrogator_score missing/unparseable -> gate=CAP (fail-closed)")
        elif "DETERIORAT" in traj:
            gate = "CAP"               # deteriorating but credible -> mid-tier cap, not a veto
        else:
            gate = ""
        mos = {k: round(u[k], 3) for k in ("dcf_fcff_mos", "epv_mos", "graham_revised_mos",
                                           "owner_earnings_mos", "iv15_deep_value_mos")
               if isinstance(u.get(k), (int, float))}
        flv = fl.get(sym, {})
        ndE = flv.get("net_funded_debt_ebitda")
        icov = flv.get("interest_coverage")
        is_fin = "financ" in (r.get("sector", "") or "").lower()
        funded_solv = _funded_solvency(r.get("sector", ""), ndE, icov)
        mf = _moat_features(u, s, r)
        out.append({
            "symbol": sym, "sector": r.get("sector", ""),
            "mos_spread": mos, "altman_z": u.get("altman_z"), "p_fcf": u.get("p_fcf"),
            "revenue_yoy": u.get("revenue_yoy"), "revenue_cagr_3y": u.get("revenue_cagr_3y"),
            "eps_yoy": u.get("eps_yoy"), "roic_avg": u.get("roic_avg"),
            "net_margin": u.get("net_margin"), "gross_margin": u.get("gross_margin"),
            "peer_verdict": pg.get("verdict", ""),
            "peer_relative_comps": (pg.get("relative_comps", "") or "")[:400],
            # system of record: CRO fair value + debate forensics override the raw scan MoS
            "sop_fair_value": r.get("sop_fair_value", ""), "sop_mos_pct": sop_mos,
            "price": price, "scan_headline_mos_pct": scan_mos_head,
            # 2026-07-21 #4: washout depth for the narrow moat-cap exception (deep-drawdown entry
            # on a non-eroding NARROW/WIDE moat relaxes the CAP half-size to 0.75 in _value_post)
            "pct_off_52w_high": (round(1 - price / u["year_high"], 3)
                                 if isinstance(u.get("year_high"), (int, float)) and u.get("year_high", 0) > 0
                                 and isinstance(price, (int, float)) else None),
            "risk_reward": (r.get("risk_reward", "") or "")[:220],
            "debate_verdict": verdict, "debate_conviction": r.get("conviction"),
            # FOUR-QUESTION GRADE (2026-10-06): debate_verdict is now DERIVED by code from
            # thesis_state x entry_mode (+ the entry floor); the CRO's own letter rides along, with the
            # typed wait it implies. Older records: all None -> the Director reads the letter as before.
            "verdict_agent_orig": r.get("verdict_agent_orig"), "thesis_state": r.get("thesis_state"),
            "thesis_test": r.get("thesis_test"), "entry_mode": r.get("entry_mode"),
            "wait_kind": r.get("wait_kind"), "entry_level_px": r.get("entry_level_px"),
            "entry_event": r.get("entry_event"), "washout_type": r.get("washout_type"),
            "peer_position": r.get("peer_position"), "macro_fit": r.get("macro_fit"),   # macro_fit: context only
            "grade_rederived": r.get("grade_rederived"), "entry_floor_pct": _vi_floor,
            # price at/above 85% of the fair value (TRIM_AT_FRAC) - a seat here can never say buy
            "trim_line_hit": isinstance(sop_mos, (int, float)) and sop_mos <= (1 / 0.85 - 1) * 100,
            # 8a: value_conviction = the CRO's catalyst-blind value score (decoupled from the
            # regime-tilted `conviction`); older results lack it -> None, Director falls back.
            "value_conviction": r.get("value_conviction"),
            "interrogator_score": iscore, "trajectory": r.get("trajectory", ""),
            "forensic_gate": gate,
            # 2026-10-06: the deterministic price/arithmetic check was invisible to this Director
            # (1698.HK/2020.HK seated while stamped EXCLUDE) - the rubric now reads it
            "numeric_gate": r.get("numeric_gate", ""),
            "numeric_gate_reasons": r.get("numeric_gate_reasons") or [],
            "record_as_of": str((r.get("valuation") or {}).get("as_of") or r.get("debated_at") or r.get("last_full_debate") or "")[:10],   # when the debate priced it
            # cyclical-peak / extrapolation normalization (ahead of trusting MoS)
            "eps_history": eps_hist[-5:], "eps_normalized": eps_norm, "eps_peak_ratio": eps_peak_ratio,
            "fcf_cagr_3y": fcf_cagr_3y, "peak_flag": peak_flag,
            # TTM-vs-FY freshness (stale numerator)
            "ttm_note": ttm_note, "ttm_eps": ttm_eps, "fy_eps": eps_latest,
            "latest_q_eps_yoy": lq_eps_yoy, "freshness_stale": freshness_stale, "freshness_note": fresh_note,
            # solvency: funded-leverage (interest-bearing debt only; float/reserves netted out) replaces raw Altman-Z
            "net_funded_debt_ebitda": round(ndE, 2) if isinstance(ndE, (int, float)) else None,
            "interest_coverage": round(icov, 1) if isinstance(icov, (int, float)) else None,
            "is_financial": is_fin, "funded_solvency": funded_solv,
            # leverage (BRBR net-debt-not-net-cash)
            "net_debt": net_debt, "market_cap": mktcap, "net_debt_exceeds_mktcap": net_debt_gt_mktcap,
            # moat durability / terminal-erosion (deterministic, ADDITIVE to peak/stale gates) -
            # moat_erosion="CAP" => 0.5 size cap in post; erosion_severity drives the skeptic kill-tier
            "moat_score": mf["moat_score"], "moat_erosion": mf["moat_erosion"],
            "erosion_severity": mf["erosion_severity"], "roic_below_hurdle": mf["roic_below_hurdle"],
            "returns_trend": mf["returns_trend"], "net_margin_trend": mf["net_margin_trend"],
            "gross_margin_trend": mf["gross_margin_trend"], "revenue_trend": mf["revenue_trend"],
            "revenue_decelerating": mf["revenue_decelerating"],
            # agent-judged moat read (from the debate dossier/CRO) - cross-checks the deterministic gate
            "moat": r.get("moat", ""), "moat_trend": r.get("moat_trend", ""),
            # X5 carry-awareness: the value re-grade must SEE a carried (not re-debated) record -
            # its numbers date from carried_from, restamped only for price/as_of.
            "carried": bool(r.get("carried")), "carried_from": r.get("carried_from", ""),
            # FRESH VIEW (2026-11-12): how old the last FULL underwrite is. `as_of` is restamped on every
            # carry, so it says nothing about the age of the thesis work; this does. A name that is not
            # already held needs fresh_view=true to be seated (_post_common.fresh_view_gate backs it up).
            "last_full_debate": str(r.get("last_full_debate") or "")[:10],
            "days_since_full_debate": _pc.days_since_full_debate(r),
            "fresh_view": _pc.has_fresh_view(r),
            "second_opinion": _so_brief.get(sym),
            # EXIT PRICE SET AT PURCHASE (2026-12-22): held value seats only; null on every other row
            "entry_exit_px": (_exit_st.get(sym) or {}).get("exit_px"),
            "exit_breach": (_VX.sentence(sym, _exit_st[sym])
                            if (_exit_st.get(sym) or {}).get("status") == "breached" else None),
            "secular_threat": r.get("secular_threat", ""), "secular_theme": r.get("secular_theme", ""),
        })
    # Freshness stamp (the proven lesson from the weekly TTM "as of" block, applied to the one path
    # that lacked it): every row carries as_of so the Director can never lean on an undated figure.
    _asof = datetime.now().strftime("%Y-%m-%d")
    for x in out:
        x["as_of"] = _asof
    (ROOT / "value_grade_input.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    # Director rotation discipline: render the prior-decision ledger (held names + 2026 drops) that
    # this Director must reconcile its new basket against. Best-effort - never blocks the run.
    try:
        write_director_ledger("value", ROOT / "apex_basket_value.json", E.FRONTEND_DIR / "public" / "speculair_value_tracking.json")
    except Exception as _e:
        print(f"WARN: value ledger build failed ({_e})")
    prompt_txt = f"AS OF {_asof} - every metric row in value_grade_input.json carries this date.\n\n" + VALUE_DIRECTOR_PROMPT
    pa = ROOT / "apex_basket_value.json"                # Fix 4 feed-forward: prior MEASURED correlations
    if pa.exists():
        try:
            pc = json.load(open(pa, encoding="utf-8")).get("correlation") or {}
            if pc.get("avg_pairwise") is not None:
                fl = pc.get("flagged_pairs") or []
                lines = [f"  {f['a']}-{f['b']}: {f['corr']}" + (" [BREACH]" if f.get("breach") else "") for f in fl[:12]]
                prompt_txt += ("\n\nPRIOR-RUN MEASURED CORRELATIONS (2y weekly log returns; argue your hidden-factor "
                               f"stress AGAINST these real numbers, do not merely assert 'barely co-move'). "
                               f"avg pairwise={pc.get('avg_pairwise')}, max={pc.get('max_pair')}. Pairs >=0.6:\n"
                               + ("\n".join(lines) if lines else "  (none >=0.6 last run)"))
        except Exception:
            pass
    # FREE-FLOAT FLOOR (2026-10-13, Bruno): KARE.AT sat in this book on a 4.2% float. Built here too so a
    # value-only re-run has the file; the post layer enforces it deterministically (free_float.float_demote).
    _ff_min = 15
    try:
        import free_float as _ff
        _ffd = _ff.build([x["symbol"] for x in out if x.get("symbol")], out_path=ROOT / "free_float.json")
        _ff_min = int(_ffd.get("min_free_float_pct") or 15)
        _ff_below = _ffd.get("below_min") or []
    except Exception as _e:
        print(f"WARN free-float: build failed ({_e}) - no float floor this run (fail-open)")
        _ff_below = []
    prompt_txt += ("\n\nBASKET MEANS BOUGHT (hard, 2026-10-13): a seat you ADD is bought at the next close. ADD only "
                   "names whose debate grades buy now (thesis holds + entry now). A name you want but whose debate "
                   "says wait for a better price / proof / the event belongs in runner_ups with its trigger, never "
                   "in apex_basket - the post layer moves it there if you seat it, and your memo would then "
                   "contradict the book. Held seats are different: keep means hold, with adds only at the level.")
    prompt_txt += (f"\n\nFREE-FLOAT FLOOR (hard, 2026-10-13): a name whose free float is below {_ff_min}% "
                   f"(backend/_opus_debate/free_float.json) is INELIGIBLE for a seat - too few tradable shares to "
                   f"realise the discount or exit cleanly, usually a controlling holder who decides if minorities "
                   f"ever see the cash. Below the floor this run: {_ff_below or 'none'}. Unknown float is no penalty. "
                   f"The post layer demotes any seat that breaks this, so seating one only produces a self-"
                   f"contradicting memo.")
    # RATE-SENSITIVE BALANCE SHEETS (2026-10-13, Bruno): the ONE place the debt cycle reaches this lens.
    try:
        _cyc = (json.load(open(ROOT / "macro_regime.json", encoding="utf-8")).get("debt_cycle") or {})
    except Exception:
        _cyc = {}
    _ph = _cyc.get("debt_cycle_phase") or "UNKNOWN"
    prompt_txt += (f"\n\nRATE-SENSITIVE BALANCE SHEETS (judgement input, 2026-10-13). This book stays macro-blind "
                   f"EXCEPT here: the debt-cycle phase this week is {_ph} ({_cyc.get('phase_detail') or 'no detail'}). "
                   f"funded_solvency and interest coverage are a SNAPSHOT; they do not say whether the funding cost "
                   f"rises sharply when long rates and credit tighten. For any name that funds working capital or "
                   f"inventory with borrowings (dealers, distributors, retailers with floor-plan or receivables "
                   f"financing), or whose interest coverage is below about 4x: in DISCIPLINE or FORCING, write one "
                   f"sentence in its rationale on what a further rise in borrowing costs and tighter consumer/auto "
                   f"credit does to its profit, and size it down (or prefer an equally cheap name without that "
                   f"exposure) unless the debate shows the cost is fixed or passed on. In EXPANSION, MONETIZATION or "
                   f"UNKNOWN this is context only. It is never a veto on its own and never moves value_score.")
    (ROOT / "value_director_prompt.txt").write_text(prompt_txt, encoding="utf-8")
    npeak = sum(1 for x in out if x["peak_flag"])
    ngate = sum(1 for x in out if x["forensic_gate"])
    nstale = sum(1 for x in out if x["freshness_stale"])
    from collections import Counter as _C
    fs = _C(x["funded_solvency"] for x in out)
    print(f"value_grade_input.json: {len(out)} names | peak_flag={npeak} forensic_gate={ngate} freshness_stale={nstale}")
    print(f"  funded_solvency: {dict(fs)}")

    # -- 11a - weekly FUNNEL-QUALITY stats: is the scan's headline MoS a ranking signal or only a
    # membership filter? (Measured 2026-06-10: Spearman 0.41 overall but 0.15 in the scan top
    # quintile; 61% of scan-positive names cut >50% by the CRO - magnitude carries no in-funnel
    # ranking signal. These make that measurable EVERY week.) Pure-python Spearman, no scipy.
    def _spearman(pairs):
        if len(pairs) < 10:
            return None
        import statistics as _st

        def _ranks(vals):
            order = sorted(range(len(vals)), key=lambda i: vals[i])
            rk = [0.0] * len(vals)
            i = 0
            while i < len(order):
                j = i
                while j + 1 < len(order) and vals[order[j + 1]] == vals[order[i]]:
                    j += 1
                avg = (i + j) / 2 + 1
                for k in range(i, j + 1):
                    rk[order[k]] = avg
                i = j + 1
            return rk
        xs, ys = [p[0] for p in pairs], [p[1] for p in pairs]
        try:
            return round(_st.correlation(_ranks(xs), _ranks(ys)), 3)
        except Exception:
            return None

    both = [(x["scan_headline_mos_pct"], x["sop_mos_pct"]) for x in out
            if isinstance(x.get("scan_headline_mos_pct"), (int, float)) and isinstance(x.get("sop_mos_pct"), (int, float))]
    sp_all = _spearman(both)
    topq = sorted(both, key=lambda p: -p[0])[:max(5, len(both) // 5)]
    sp_topq = _spearman(topq)
    pos = [p for p in both if p[0] > 0]
    collapse = sum(1 for p in pos if p[1] < p[0] * 0.5)
    artifact = sum(1 for p in pos if p[1] <= 0)
    rescues = [x["symbol"] for x in out
               if isinstance(x.get("scan_headline_mos_pct"), (int, float)) and isinstance(x.get("sop_mos_pct"), (int, float))
               and x["scan_headline_mos_pct"] <= 10 and x["sop_mos_pct"] >= 30]
    funnel_stats = {"n_both": len(both), "spearman_scan_vs_cro": sp_all, "spearman_top_quintile": sp_topq,
                    "collapse_rate_50": round(collapse / len(pos), 3) if pos else None,
                    "artifact_rate": round(artifact / len(pos), 3) if pos else None,
                    "cross_lens_rescues": {"n": len(rescues), "symbols": sorted(rescues)},
                    "note": "scan MoS = membership/divergence signal only; never a rank or weight"}
    (ROOT / "_funnel_stats.json").write_text(json.dumps(funnel_stats, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"  funnel: spearman={sp_all} (top-quintile {sp_topq}) collapse>50%={funnel_stats['collapse_rate_50']} "
          f"artifact={funnel_stats['artifact_rate']} rescues={len(rescues)} {sorted(rescues)}")

    # -- 11c - FORENSIC LEDGER: persist EXCLUDE gates so prep() can route unexpired ones to a short
    # re-check instead of a full debate. A ledger_recheck re-affirmation does NOT extend the clock -
    # only a FULL debate that again scores <=2 restarts the 8-week TTL.
    from datetime import datetime as _dtt, timedelta as _td
    led_p = ROOT / "forensic_ledger.json"
    led = {}
    if led_p.exists():
        try:
            led = json.load(open(led_p, encoding="utf-8"))
        except Exception:
            led = {}
    today_s = _dtt.now().strftime("%Y-%m-%d")
    for x in out:
        if x["forensic_gate"] != "EXCLUDE":
            continue
        sym = x["symbol"]
        src = ""
        rf = ROOT / "results_regime" / f"{sym}.json"
        if rf.exists():
            try:
                src = json.load(open(rf, encoding="utf-8")).get("source", "")
            except Exception:
                src = ""
        if sym in led and src == "ledger_recheck":
            continue                                       # re-affirmation: keep the original clock
        led[sym] = {"gate": "EXCLUDE", "date": today_s,
                    "reason": f"interrogator credibility {x.get('interrogator_score')} | {x.get('trajectory', '')}",
                    "expires": (_dtt.now() + _td(days=56)).strftime("%Y-%m-%d"),
                    "days_to_earnings": (sc_by.get(sym) or {}).get("days_to_earnings")}
    led = {s: e for s, e in led.items() if (e.get("expires") or "") >= today_s}   # prune expired
    led_p.write_text(json.dumps(led, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"  forensic ledger: {len(led)} unexpired EXCLUDE entr{'y' if len(led) == 1 else 'ies'} -> {led_p.name}")
    print(f"value_director_prompt.txt written ({len(VALUE_DIRECTOR_PROMPT)} chars)")
    return len(out)


# Four-question CRO grade columns (2026-10-06), shared by the three debate CSVs. Blank on older records.
_GRADE_CSV_COLS = ["verdict_agent_orig", "thesis_state", "entry_mode", "entry_level_px", "entry_event",
                   "wait_kind", "washout_type", "macro_fit"]


def _grade_csv(r):
    out = {}
    for k in _GRADE_CSV_COLS:
        v = (r or {}).get(k)
        if k == "macro_fit" and isinstance(v, dict):         # tolerate a {fit, ...} dict - publish the token
            v = v.get("fit")
        out[k] = "" if v is None else v
    return out


def value_csv():
    """CSV of the VALUE apex (apex_basket_value.json) with the FULL output of every agent per name -
    Radar / Interrogator / Architect / Catalyst / CRO + the value-Director's per-name grade - plus the
    value_memo companion. Rows ordered by value_score desc; in_regime_apex flags cross-lens overlap."""
    import csv
    apex = json.load(open(ROOT / "apex_basket_value.json", encoding="utf-8"))
    picks = [p for p in apex.get("apex_basket", []) if isinstance(p, dict) and p.get("symbol")]
    regime = set()
    rapx = ROOT / "apex_basket_opus_regime.json"
    if rapx.exists():
        try:
            regime = {p.get("symbol") for p in json.load(open(rapx, encoding="utf-8")).get("apex_basket", []) if isinstance(p, dict)}
        except Exception:
            regime = set()
    gin = {}
    if (ROOT / "value_grade_input.json").exists():
        try:
            gin = {x["symbol"]: x for x in json.load(open(ROOT / "value_grade_input.json", encoding="utf-8"))}
        except Exception:
            gin = {}
    cols = ["rank", "symbol", "sector", "value_score", "in_regime_apex", "value_thesis", "mos_agreement",
            "altman_z", "net_funded_debt_ebitda", "interest_coverage", "funded_solvency",
            "sop_mos_pct", "scan_headline_mos_pct", "forensic_gate", "peak_normalized",
            "peak_flag", "eps_peak_ratio", "freshness_stale", "peer_verdict_director", "growth_durability", "exposure_axes",
            "size_units_effective", "weight_pct", "mos_agreement_n", "cro_only", "stale_anchor", "corr_flag", "entry_plan",
            "entry_posture", "entry_posture_source", "cro_verdict_plain", "cro_add_px", "cro_add_event", "trap_flag",
            "debate_verdict", "debate_conviction", *_GRADE_CSV_COLS, "catalyst_status", "sop_fair_value", "sop_breakdown",
            "risk_reward", "peer_comps_note", "radar_peers", "radar_relative_comps", "radar_verdict",
            "radar_rationale", "bull_thesis", "bear_thesis", "sop_bull", "sop_bear", "consensus_delta",
            "valley_of_death", "positioning_washout", "forcing_function", "moderator_conclusion",
            "interrogator_score", "trajectory", "interrogator_dossier"]
    rows = []
    for rank, p in enumerate(sorted(picks, key=lambda x: -(x.get("value_score") or 0)), 1):
        sym = p["symbol"]
        r = {}
        if (ROOT / "results_regime" / f"{sym}.json").exists():
            try:
                r = json.load(open(ROOT / "results_regime" / f"{sym}.json", encoding="utf-8"))
            except Exception:
                r = {}
        doss = ""
        if (ROOT / "dossiers" / f"{sym}.md").exists():
            doss = (ROOT / "dossiers" / f"{sym}.md").read_text(encoding="utf-8")
        pg = {}
        if (ROOT / "peer_groups" / f"{sym}.json").exists():
            try:
                pg = json.load(open(ROOT / "peer_groups" / f"{sym}.json", encoding="utf-8"))
            except Exception:
                pg = {}
        rows.append({
            "rank": rank, "symbol": sym, "sector": p.get("sector", ""), "value_score": p.get("value_score", ""),
            "in_regime_apex": sym in regime, "value_thesis": p.get("thesis", "") or p.get("value_thesis", ""),
            "mos_agreement": p.get("mos_agreement", ""), "altman_z": p.get("altman_z", ""),
            "net_funded_debt_ebitda": p.get("net_funded_debt_ebitda", gin.get(sym, {}).get("net_funded_debt_ebitda", "")),
            "interest_coverage": p.get("interest_coverage", gin.get(sym, {}).get("interest_coverage", "")),
            "funded_solvency": p.get("funded_solvency", gin.get(sym, {}).get("funded_solvency", "")),
            "sop_mos_pct": p.get("sop_mos_pct", gin.get(sym, {}).get("sop_mos_pct", "")),
            "scan_headline_mos_pct": gin.get(sym, {}).get("scan_headline_mos_pct", ""),
            "forensic_gate": p.get("forensic_gate", gin.get(sym, {}).get("forensic_gate", "")),
            "peak_normalized": p.get("peak_normalized", ""),
            "peak_flag": gin.get(sym, {}).get("peak_flag", ""),
            "eps_peak_ratio": gin.get(sym, {}).get("eps_peak_ratio", ""),
            "freshness_stale": gin.get(sym, {}).get("freshness_stale", ""),
            "peer_verdict_director": p.get("peer_verdict", ""), "growth_durability": p.get("growth_durability", ""),
            "exposure_axes": "; ".join(p["exposure_axes"]) if isinstance(p.get("exposure_axes"), list) else (p.get("exposure_axes", "") or ""),
            "size_units_effective": p.get("size_units_effective", ""), "weight_pct": p.get("weight_pct", ""),
            "mos_agreement_n": p.get("mos_agreement_n", ""), "cro_only": p.get("cro_only", ""),
            "stale_anchor": p.get("stale_anchor", ""), "corr_flag": p.get("corr_flag", ""),
            "entry_plan": p.get("entry_plan", ""),
            "entry_posture": p.get("entry_posture", ""), "entry_posture_source": p.get("entry_posture_source", ""),
            "cro_verdict_plain": p.get("cro_verdict_plain", ""), "cro_add_px": p.get("cro_add_px", ""), "cro_add_event": p.get("cro_add_event", ""),
            "trap_flag": p.get("trap_flag", ""),
            "debate_verdict": r.get("verdict", ""), "debate_conviction": r.get("conviction", ""),
            **_grade_csv(r),
            "catalyst_status": r.get("catalyst_status", ""), "sop_fair_value": r.get("sop_fair_value", ""),
            "sop_breakdown": r.get("sop_breakdown", ""), "risk_reward": r.get("risk_reward", ""),
            "peer_comps_note": r.get("peer_comps_note", ""),
            "radar_peers": ", ".join(pg.get("peers", [])) if isinstance(pg.get("peers"), list) else "",
            "radar_relative_comps": pg.get("relative_comps", ""), "radar_verdict": pg.get("verdict", ""),
            "radar_rationale": pg.get("rationale", ""), "bull_thesis": r.get("bull_thesis", ""),
            "bear_thesis": r.get("bear_thesis", ""), "sop_bull": r.get("sop_bull", ""), "sop_bear": r.get("sop_bear", ""),
            "consensus_delta": r.get("consensus_delta", ""), "valley_of_death": r.get("valley_of_death", ""),
            "positioning_washout": r.get("positioning_washout", ""), "forcing_function": r.get("forcing_function", ""),
            "moderator_conclusion": r.get("moderator_conclusion", ""), "interrogator_score": r.get("interrogator_score", ""),
            "trajectory": r.get("trajectory", ""), "interrogator_dossier": doss,
        })
    out = ROOT / "speculair_value_apex.csv"
    with open(out, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for row in rows:
            w.writerow(row)
    mm = apex.get("value_memo", "")
    (ROOT / "speculair_value_apex_memo.txt").write_text(
        mm if isinstance(mm, str) else json.dumps(mm, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"wrote {len(rows)} value-apex rows x {len(cols)} cols -> {out}")
    print(f"value_memo -> {ROOT / 'speculair_value_apex_memo.txt'}")
    return len(rows)


def baskets_csv():
    """One CSV joining BASKET MEMBERSHIP (regime apex/runner, value apex/runner, and the 11
    per-methodology baskets) with the FULL debate output (every agent) for ALL debated names -
    'all baskets + all debates' in a single file. Companion to the apex-specific CSVs."""
    import csv
    res_dir, doss_dir, pg_dir = ROOT / "results_regime", ROOT / "dossiers", ROOT / "peer_groups"

    def _roles(path):
        d = {}
        j = json.load(open(ROOT / path, encoding="utf-8")) if (ROOT / path).exists() else {}
        for p in j.get("apex_basket", []):
            if isinstance(p, dict) and p.get("symbol"):
                d[p["symbol"]] = {**p, "_role": "APEX"}
        for p in j.get("runner_ups", []):
            s = p.get("symbol") if isinstance(p, dict) else p
            if s and s not in d:
                d[s] = ({**p} if isinstance(p, dict) else {"symbol": s})
                d[s]["_role"] = "RUNNER_UP"
        return d

    reg = _roles("apex_basket_opus_regime.json")
    val = _roles("apex_basket_value.json")
    gin = {}
    if (ROOT / "value_grade_input.json").exists():
        try:
            gin = {x["symbol"]: x for x in json.load(open(ROOT / "value_grade_input.json", encoding="utf-8"))}
        except Exception:
            gin = {}
    meth_of = {}
    try:
        sb = json.load(open("../frontend/public/speculair_baskets.json", encoding="utf-8"))
        for meth, basket in (sb.get("per_methodology_baskets") or {}).items():
            picks = basket.get("picks") if isinstance(basket, dict) else basket
            for pk in (picks or []):
                s = pk.get("symbol") if isinstance(pk, dict) else pk
                if s:
                    meth_of.setdefault(s, []).append(meth)
    except Exception as e:
        print(f"WARN: per_methodology basket map failed ({e})")
    cols = ["symbol", "sector", "signal_type",
            "regime_role", "regime_director_conviction", "regime_lane", "regime_catalyst_status", "regime_forensic_cap", "regime_director_thesis",
            "value_role", "value_score", "value_thesis", "funded_solvency", "net_funded_debt_ebitda", "interest_coverage",
            "sop_mos_pct", "scan_headline_mos_pct", "forensic_gate", "peak_flag", "freshness_stale", "trap_flag",
            "n_methodology_baskets", "methodology_baskets",
            "verdict", "conviction", *_GRADE_CSV_COLS, "catalyst_status", "sop_fair_value", "risk_reward", "trajectory", "interrogator_score",
            "radar_verdict", "radar_peers", "radar_relative_comps", "radar_rationale",
            "bull_thesis", "bear_thesis", "sop_bull", "sop_bear", "sop_breakdown",
            "consensus_delta", "valley_of_death", "positioning_washout", "forcing_function", "moderator_conclusion",
            "peer_comps_note", "interrogator_dossier"]
    rows = []
    for f in sorted(res_dir.glob("*.json")):
        try:
            r = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        sym = r.get("symbol") or f.stem
        rg, vl, gi = reg.get(sym, {}), val.get(sym, {}), gin.get(sym, {})
        doss = (doss_dir / f"{sym}.md").read_text(encoding="utf-8") if (doss_dir / f"{sym}.md").exists() else ""
        pg = {}
        if (pg_dir / f"{sym}.json").exists():
            try:
                pg = json.load(open(pg_dir / f"{sym}.json", encoding="utf-8"))
            except Exception:
                pg = {}
        mb = meth_of.get(sym, [])
        rows.append({
            "symbol": sym, "sector": r.get("sector", ""), "signal_type": r.get("signal_type", ""),
            "regime_role": rg.get("_role", ""), "regime_director_conviction": rg.get("director_conviction", ""),
            "regime_lane": rg.get("lane", ""), "regime_catalyst_status": rg.get("catalyst_status", r.get("catalyst_status", "")),
            "regime_forensic_cap": rg.get("forensic_cap", ""),
            "regime_director_thesis": rg.get("thesis", ""),
            "value_role": vl.get("_role", ""), "value_score": vl.get("value_score", ""), "value_thesis": vl.get("thesis", ""),
            "funded_solvency": gi.get("funded_solvency", ""), "net_funded_debt_ebitda": gi.get("net_funded_debt_ebitda", ""),
            "interest_coverage": gi.get("interest_coverage", ""), "sop_mos_pct": gi.get("sop_mos_pct", ""),
            "scan_headline_mos_pct": gi.get("scan_headline_mos_pct", ""), "forensic_gate": gi.get("forensic_gate", ""),
            "peak_flag": gi.get("peak_flag", ""), "freshness_stale": gi.get("freshness_stale", ""),
            "trap_flag": vl.get("trap_flag", ""),
            "n_methodology_baskets": len(mb), "methodology_baskets": ";".join(mb),
            "verdict": r.get("verdict", ""), "conviction": r.get("conviction", ""), **_grade_csv(r),
            "catalyst_status": r.get("catalyst_status", ""),
            "sop_fair_value": r.get("sop_fair_value", ""), "risk_reward": r.get("risk_reward", ""),
            "trajectory": r.get("trajectory", ""), "interrogator_score": r.get("interrogator_score", ""),
            "radar_verdict": pg.get("verdict", ""),
            "radar_peers": ", ".join(pg.get("peers", [])) if isinstance(pg.get("peers"), list) else "",
            "radar_relative_comps": pg.get("relative_comps", ""), "radar_rationale": pg.get("rationale", ""),
            "bull_thesis": r.get("bull_thesis", ""), "bear_thesis": r.get("bear_thesis", ""),
            "sop_bull": r.get("sop_bull", ""), "sop_bear": r.get("sop_bear", ""), "sop_breakdown": r.get("sop_breakdown", ""),
            "consensus_delta": r.get("consensus_delta", ""), "valley_of_death": r.get("valley_of_death", ""),
            "positioning_washout": r.get("positioning_washout", ""), "forcing_function": r.get("forcing_function", ""),
            "moderator_conclusion": r.get("moderator_conclusion", ""), "peer_comps_note": r.get("peer_comps_note", ""),
            "interrogator_dossier": doss,
        })
    role_rank = {"APEX": 0, "RUNNER_UP": 1, "": 2}
    rows.sort(key=lambda x: (role_rank.get(x["regime_role"], 2), role_rank.get(x["value_role"], 2),
                             -x["n_methodology_baskets"], x["symbol"]))
    out = ROOT / "speculair_baskets_debates.csv"
    with open(out, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for row in rows:
            w.writerow(row)
    n_reg = sum(1 for x in rows if x["regime_role"])
    n_val = sum(1 for x in rows if x["value_role"])
    n_meth = sum(1 for x in rows if x["n_methodology_baskets"])
    print(f"wrote {len(rows)} rows x {len(cols)} cols -> {out}")
    print(f"  basket coverage: regime-tagged={n_reg} value-tagged={n_val} in>=1 methodology basket={n_meth}")
    return len(rows)


RUN_ARCHIVE_FILES = ("value_grade_input.json", "apex_basket_value.json", "apex_basket_opus_regime.json",
                     "_skeptic_results.json", "_skeptic_regime_results.json", "_director_ledger_value.txt",
                     "macro_regime.json", "free_float.json", "inflation_resilience.json",
                     "_value_exit_floors.json", "_exit_breaches.json")


def archive_run_inputs(root=None, run_date=None):
    """Keep ONE dated, compressed copy of what the Directors read and decided this run.

    Added 2026-12-21 after the value-book replay could not be built for June-September: the weekly
    candidate table (value_grade_input.json - skeptic verdicts, leverage, gates, method agreement) was
    overwritten every run and never kept, and the per-name debate history is capped at 12 entries, so
    no rule could be tested against the past. Writes _opus_debate/_run_archive/<run date>/<file>.gz.
    A re-run on the same date replaces that date's copy; older dates are never touched or pruned.
    Report-only: any failure prints one line and never fails the publish. Returns the files written."""
    import gzip
    root = Path(root) if root else ROOT
    if not run_date:
        try:
            run_date = str(json.load(open(root / "_last_debate_run.json", encoding="utf-8")).get("prep_at") or "")[:10]
        except Exception:
            run_date = ""
        run_date = run_date or datetime.now().strftime("%Y-%m-%d")
    dest = root / "_run_archive" / run_date
    done = []
    try:
        dest.mkdir(parents=True, exist_ok=True)
        for name in RUN_ARCHIVE_FILES:
            src = root / name
            if not src.exists():
                continue
            with open(src, "rb") as fi, gzip.open(dest / (name + ".gz"), "wb", compresslevel=9) as fo:
                fo.write(fi.read())
            done.append(name)
        # every full debate record of this run, one JSON line per name (results_regime/ is overwritten
        # weekly and the public per-name history keeps only 12 entries)
        recs = sorted((root / "results_regime").glob("*.json"))
        if recs:
            with gzip.open(dest / "results_regime.jsonl.gz", "wt", encoding="utf-8", compresslevel=9) as fo:
                for f in recs:
                    try:
                        fo.write(json.dumps(json.load(open(f, encoding="utf-8")), ensure_ascii=False) + "\n")
                    except Exception:
                        continue
            done.append(f"results_regime x{len(recs)}")
        print(f"run archive: {len(done)} file(s) -> {dest} ({', '.join(done)})")
    except Exception as e:
        print(f"WARN run archive failed ({type(e).__name__}: {str(e)[:160]}) - this run's candidate table is NOT kept")
    return done


def _value_exit_publish(tracking_path, picks):
    """After the tracker ran: fix the exit price of every newly opened value seat, lift an existing one when a
    new results release raised the bear case, and rebuild the paper line. Touches only positions[sym].entry_exit_*
    in the tracking file - nav, history, fills and closed legs are never changed. {} on any failure."""
    try:
        sys.path.insert(0, str(ROOT))
        import _value_exit_floor as VX
        track, store = json.load(open(tracking_path, encoding="utf-8")), VX.load()
        before = {k: v for k, v in track.items() if k != "positions"}
        today = datetime.now().strftime("%Y-%m-%d")

        def _rec(s):
            try:
                return json.load(open(ROOT / "results_regime" / f"{s}.json", encoding="utf-8"))
            except Exception:
                return {}
        new = VX.stamp_open(track, store, picks, _rec, lambda s: ST.last_report_date(_report_rows(s), today))
        VX.save(store)
        assert before == {k: v for k, v in track.items() if k != "positions"}
        Path(tracking_path).write_text(json.dumps(track, indent=2), encoding="utf-8")
        sh = VX.build_shadow(track, store)
        print(f"exit prices (value): {len(new)} new anchor(s) {new} | paper line {sh.get('shadow_stop_nav')} vs "
              f"published {sh.get('published_nav')} ({sh.get('difference_pct')}%), {len(sh.get('sales') or [])} paper sale(s)")
        return sh
    except Exception as e:
        print(f"FAIL-LOUD exit price (value): anchors / paper line NOT updated ({type(e).__name__}: {str(e)[:160]})")
        return {}


def value_publish(push_gcs=False):
    """Stage the public Value Lens payload (frontend/public/speculair_value_apex.json) AND maintain a
    live-forward NAV track record for the value book - a separate chained-NAV state file
    (speculair_value_tracking.json) from the apex, via the same _update_apex_tracking engine."""
    import datetime as _dt
    PUB = E.FRONTEND_DIR / "public"
    apx = json.load(open(ROOT / "apex_basket_value.json", encoding="utf-8"))
    # PUBLISH GATE (mirror of publish_to_frontend's): the 06-30 value book shipped with its largest
    # seat un-vetted + a stale-REFUTED name seated because publish ran without the post layer.
    if not apx.get("value_post_applied") and "--force" not in sys.argv:
        print("GUARD value publish gate: apex_basket_value.json has NO value_post_applied stamp - run "
              "`value-skeptic` (Workflow) then `value-post` first. Aborting (override: --force).")
        sys.exit(1)
    picks = [p for p in apx.get("apex_basket", []) if isinstance(p, dict) and p.get("symbol")]
    try:                                              # capture this run's Director decisions into the year ledger
        append_decision_history("value", apx)
    except Exception as _e:
        print(f"WARN: value decision-history capture failed ({_e})")
    track_in = [{**p, "conviction": p.get("value_score", 0)} for p in picks]   # value_score -> conviction log
    try:
        # entry_rules="gated" (2026-10-06): a NEW seat opens PENDING and fills at the first close after
        # this run or at its gate (add level / event); held seats are unchanged (keep != buy)
        vt = E._update_apex_tracking(track_in, push_gcs=False,
                                     gcs_path="scans/speculair_value_tracking.json",
                                     local_name="speculair_value_tracking.json", entry_rules="gated")
    except Exception as e:
        print(f"WARN: value tracking failed ({e})")
        vt = {}
    weights = apx.get("weights")                       # fix 5e: parallel WEIGHTED NAV (separate state file)
    vtw = {}
    if weights:
        try:
            vtw = E._update_apex_tracking(track_in, push_gcs=False, weights=weights,
                                          gcs_path="scans/speculair_value_tracking_weighted.json",
                                          local_name="speculair_value_tracking_weighted.json",
                                          entry_rules="gated")
        except Exception as e:
            print(f"WARN: weighted value tracking failed ({e})")
    pos = {}
    tp = PUB / "speculair_value_tracking.json"
    shadow_stop = _value_exit_publish(tp, picks)      # anchors new seats + the paper line; NAV untouched
    if tp.exists():
        try:
            pos = json.load(open(tp, encoding="utf-8")).get("positions", {})
        except Exception:
            pos = {}
    for p in picks:                                   # attach entry for per-pick perf in the card
        pp = pos.get(p["symbol"], {})
        if pp.get("entry_pending"):                   # seated, not bought yet: no entry, no fake day-1 P&L
            # pending_gate = the tracker's resting order; the post layer's entry_gate keeps its own shape
            p.update(entry_pending=True, pending_since=pp.get("pending_since"), pending_gate=pp.get("gate"),
                     washout_hit=pp.get("washout_hit"), entry_price=None, entry_date=None)
            continue
        if pp:
            p["entry_pending"] = False
            p["entry_price"] = pp.get("entry_price")
            p["entry_date"] = pp.get("entry_date")
            if pp.get("filled_from_pending"):
                p["filled_from_pending"] = pp["filled_from_pending"]
    # plain words for the event strings the value chip prints (same pass as the regime publisher's
    # _plain_display_events) - AFTER both tracker runs, so the trackers read the raw strings
    try:
        import plain_language as _pl
        for p in picks:
            if isinstance(p.get("cro_add_event"), str):
                p["cro_add_event"] = _pl.plainify_text(p["cro_add_event"])
            for _k in ("entry_gate", "pending_gate"):
                _g = p.get(_k)
                if isinstance(_g, dict) and isinstance(_g.get("event"), str):
                    p[_k] = {**_g, "event": _pl.plainify_text(_g["event"])}
    except Exception as _e:
        print(f"WARN value_publish: event plain-language pass skipped ({_e})")
    pool_stats = {}                                    # fix 6: honest pool-quality banner
    gp = ROOT / "value_grade_input.json"
    if gp.exists():
        try:
            from collections import Counter as _C
            gin = json.load(open(gp, encoding="utf-8"))
            vc = _C((x.get("debate_verdict") or "?") for x in gin)
            na = vc.get("A", 0)
            gin_by = {x.get("symbol"): x for x in gin}
            apex_verdicts = {(gin_by.get(p["symbol"]) or {}).get("debate_verdict") for p in picks}
            pool_stats = {"n_pool": len(gin), "verdict_counts": dict(vc), "n_verdict_a": na,
                          "apex_all_verdict_b": apex_verdicts == {"B"},
                          "banner": (f"Best-of-B basket: {na} verdict-A names in a {len(gin)}-name pool - "
                                     f"every apex pick is a verdict-B value name. Expect SLOW gap-closure: "
                                     f"margin-of-safety re-rating, no hard catalysts by design.")}
            fst = ROOT / "_funnel_stats.json"
            if fst.exists():
                try:
                    pool_stats["funnel"] = json.load(open(fst, encoding="utf-8"))   # 11a weekly stats
                except Exception:
                    pass
        except Exception:
            pool_stats = {}
    out = {"apex_basket": picks, "runner_ups": apx.get("runner_ups", []),
           "value_memo": apx.get("value_memo", ""), "value_tracking": vt,
           "value_tracking_weighted": vtw, "weights": weights,
           # PAPER ONLY (2026-12-22): the book had every exit-price breach been sold at the next close
           "shadow_stop": shadow_stop, "exit_breaches": apx.get("exit_breaches"),
           "stress_test": apx.get("stress_test"), "correlation": apx.get("correlation"),
           "exits": apx.get("exits"), "combined_caps": apx.get("combined_caps"),
           # rotation discipline: the Director's book-level secular-decline load + clean-anchor count (UI gauge)
           "book_secular_load_pct": apx.get("book_secular_load_pct"), "clean_anchor_count": apx.get("clean_anchor_count"),
           "pool_stats": pool_stats,
           "generated_at": _dt.date.today().isoformat(),
           "engine": "opus-5.6-value-funded-leverage", "rubric_version": "2026-07-vd1",
           "universe": (pool_stats or {}).get("n_pool")}
    (PUB / "speculair_value_apex.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"value_publish: {len(picks)} apex + {len(out['runner_ups'])} runners | tracking nav={vt.get('nav')} "
          f"since={vt.get('since_inception_pct')}% open={vt.get('n_open')} pending={vt.get('n_pending')} "
          f"closed={vt.get('n_closed')} inception={vt.get('inception_date')}")
    if push_gcs:
        import subprocess
        for localf, key in [(PUB / "speculair_value_apex.json", "scans/speculair_value_apex.json"),
                            (PUB / "speculair_value_tracking.json", "scans/speculair_value_tracking.json"),
                            (PUB / "speculair_value_tracking_weighted.json", "scans/speculair_value_tracking_weighted.json")]:
            try:
                # shell=True so Windows resolves gcloud.cmd (and Linux/Cloud Run still works)
                r = subprocess.run(f'gcloud storage cp "{localf}" "gs://screener-signals-carbonbridge/{key}"',
                                   shell=True, capture_output=True, text=True, timeout=120)
                print(f"  GCS push {key}: {'OK' if r.returncode == 0 else 'FAILED ' + (r.stderr or '')[-140:]}")
            except Exception as e:
                print(f"  GCS push {key} ERR: {e}")
    archive_run_inputs()          # dated copy of the candidate table + both books (never pruned)
    return len(picks)


RECOVERY_FAMS = ("iv15_deep_value", "ev_gross_profit", "ev_gp", "acquirers_multiple")


_REPAIR_WORKFLOW = r"""export const meta = {
  name: 'gate-repair',
  description: 'Re-derive the specific number a record got wrong, blind to the gate threshold',
  phases: [{ title: 'Repair', model: 'opus' }],
}
const DIR = 'backend/_opus_debate'
const JOBS = __JOBS__
const BATCH = 6
phase('Repair')
log(`Repairing ${JOBS.length} record(s) whose numbers - not whose theses - failed the gate.`)
for (let b = 0; b < JOBS.length; b += BATCH) {
  await parallel(JOBS.slice(b, b + BATCH).map(j => () => agent(
    'RECORD REPAIR for ' + j.sym + '. A deterministic arithmetic check found a DEFECT in one part of this '
    + 'record. Your job is to re-derive that part CORRECTLY from evidence. This is NOT a re-underwriting: '
    + 'the thesis, the verdict and the conviction are NOT yours to change.\n\n'
    + 'THE DEFECT: ' + j.brief + '\n\n'
    + '1. Read ' + DIR + '/results_regime/' + j.sym + '.json IN FULL - especially bear_thesis, sop_bear and '
    + 'the valuation block.\n'
    + '2. Fetch the CURRENT quote via the FMP MCP tools (ToolSearch, keyword "FMP quote"). State the price '
    + 'and the currency of the listing you are quoting. For a dual-listed name, use the listing the record '
    + 'is written in.\n'
    + '3. Re-derive ONLY the defective field(s), from evidence. For an ADVERSE-CASE (bear_px) re-derivation, '
    + 'build it bottom-up from what would actually happen to THIS business in a bad outcome - the trough '
    + 'multiple it traded at in its last real drawdown, the earnings decline its own bear_thesis describes, '
    + 'balance-sheet stress, the loss of the specific driver the bear names. Do NOT derive it from the '
    + 'current price, and do NOT pick a round number below spot.\n'
    + '4. HONESTY REQUIREMENT, and this outranks everything else: report the number your evidence supports. '
    + 'If that adverse case sits close to the current price, KEEP IT CLOSE and say why - a business whose '
    + 'downside is genuinely limited is a legitimate finding, not a problem to solve. If your evidence says '
    + 'the adverse case is far below spot, say that. You are NOT being asked to move any number in any '
    + 'direction, and no threshold, target or passing condition applies to your answer. An unchanged number '
    + 'with a documented basis is a complete and successful repair.\n'
    + '5. Write (Write tool) VALID JSON to ' + DIR + '/_gate_repair/' + j.sym + '.json = {symbol:"' + j.sym + '", '
    + 'live_price(number), price_currency(string), bear_px(number|null), base_fv_px(number|null), '
    + 'bull_px(number|null), downside_floor_px(number|null - ONLY a structural floor: deal terms, net cash '
    + 'per share, a tender; else null), basis(2-4 sentences: exactly how you derived each number you changed, '
    + 'with the dated evidence), changed(array of the field names you actually changed), unchanged_reason'
    + '(string - "" unless you changed nothing, in which case why the original stands)}. Never fabricate a '
    + 'price or a filing. Reply exactly: DONE',
    { label: 'repair:' + j.sym, phase: 'Repair', agentType: 'general-purpose', model: 'opus' })))
}
log('Repair pass complete - re-run the numeric gate to see what survives.')
return 'DONE'
"""

# Gate-failure taxonomy (2026-07-27, Bruno: "could the pipeline fix the record instead of just dropping a
# good pick?"). Only DATA and FLOOR defects are repairable, and only by re-deriving from evidence - the
# repair agent is never told the threshold, never told which direction to move, and an unchanged number is
# an accepted outcome. THESIS failures (skeptic REFUTED / forensic EXCLUDE) are NEVER repaired: a kill is a
# judgement, not an arithmetic slip. CLOSED failures are not defects at all - the price passed the target.
_REPAIR_DATA_CODES = ("G0_NO_CURRENCY", "G1B_CURRENCY_MISMATCH", "G1B_CURRENCY_UNSTATED",
                      "G1A_PRICE_MISMATCH", "G1A_PRICE_DRIFT")
_REPAIR_FLOOR_CODES = ("THIN_FLOOR", "TINY_FLOOR")


def _classify_gate_failure(rec):
    """-> (category, brief). category in {data, floor, closed, thesis, none}."""
    g = rec.get("numeric_gate")
    if g not in ("REJECT", "EXCLUDE_ELIGIBILITY"):
        return "none", ""
    codes = [str(c) for c in (rec.get("numeric_gate_reasons") or [])]
    val = rec.get("valuation") or {}
    live, base, bear = rec.get("live_price"), val.get("base_fv_px"), val.get("bear_px")
    # CLOSED: the quote has caught or passed the base case - nothing to repair, the opportunity is gone.
    if isinstance(live, (int, float)) and isinstance(base, (int, float)) and base > 0 and live >= base * 0.98:
        return "closed", f"live {live} has reached the base case {base} - no upside left to underwrite"
    if any(c.startswith(_REPAIR_DATA_CODES) for c in codes):
        return "data", ("the record's stated price/currency does not reconcile with the live quote "
                        f"({'; '.join(c for c in codes if c.startswith(_REPAIR_DATA_CODES))}). "
                        "Restate the whole valuation block off the correct live quote and currency.")
    if any(c.startswith(_REPAIR_FLOOR_CODES) for c in codes):
        return "floor", (f"the adverse case ({bear}) sits very close to the live price ({live}), so the "
                         "record's risk/reward is being produced by the size of that gap rather than by "
                         "the business. Re-derive the adverse case from evidence.")
    if bear is None or base is None:
        return "data", "the record carries no typed valuation numbers at all - derive bear/base/bull."
    return "thesis", "; ".join(codes)


def gate_repair():
    """Emit a focused repair workflow for records whose NUMBERS failed the gate (never their theses).
    Prints the taxonomy so the operator can see what is repairable and what is genuinely dead."""
    (ROOT / "_gate_repair").mkdir(parents=True, exist_ok=True)
    for f in (ROOT / "_gate_repair").glob("*.json"):
        try:
            f.unlink()
        except OSError:
            pass
    buckets = {"data": [], "floor": [], "closed": [], "thesis": []}
    jobs = []
    for f in sorted(RES.glob("*.json")):
        try:
            rec = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        cat, brief = _classify_gate_failure(rec)
        if cat in ("none", ""):
            continue
        sym = rec.get("symbol") or f.stem
        buckets[cat].append(sym)
        if cat in ("data", "floor"):
            jobs.append({"sym": sym, "cat": cat, "brief": brief})
    print(f"gate-repair taxonomy: {len(jobs)} repairable "
          f"[data={len(buckets['data'])} {buckets['data']}, floor={len(buckets['floor'])} {buckets['floor']}] "
          f"| NOT repaired: closed={len(buckets['closed'])} {buckets['closed']} "
          f"(price reached the target), thesis={len(buckets['thesis'])} {buckets['thesis']}")
    if not jobs:
        print("gate-repair: nothing to repair.")
        return 0
    out = ROOT / "_gate_repair_workflow.js"
    out.write_text(_REPAIR_WORKFLOW.replace("__JOBS__", json.dumps(jobs)), encoding="utf-8", newline="\n")
    print(f"REPAIR_WORKFLOW={out.resolve()}")
    return len(jobs)


def gate_repair_merge():
    """Fold accepted repairs back into the records, with provenance. Idempotent; prints every change so a
    reviewer can see exactly which number moved and on whose say-so. Re-run `numeric-gate --enforce` after."""
    d = ROOT / "_gate_repair"
    if not d.is_dir():
        print("gate-repair-merge: no repair shards.")
        return 0
    n_applied = n_same = 0
    for f in sorted(d.glob("*.json")):
        try:
            rp = json.load(open(f, encoding="utf-8"))
        except Exception as e:
            print(f"  WARN unreadable shard {f.name}: {e}")
            continue
        sym = rp.get("symbol") or f.stem
        recf = RES / f"{sym}.json"
        if not recf.exists():
            continue
        rec = json.load(open(recf, encoding="utf-8"))
        val = dict(rec.get("valuation") or {})
        before = {k: val.get(k) for k in ("live_price", "price_currency", "bear_px", "base_fv_px", "bull_px")}
        changed = {}
        for k in ("live_price", "price_currency", "bear_px", "base_fv_px", "bull_px", "downside_floor_px"):
            v = rp.get(k)
            if v is not None and v != val.get(k):
                val[k] = v
                changed[k] = {"from": before.get(k), "to": v}
        if isinstance(rp.get("live_price"), (int, float)):
            rec["live_price"] = rp["live_price"]
        if not changed:
            n_same += 1
            print(f"  {sym}: UNCHANGED - {str(rp.get('unchanged_reason') or rp.get('basis'))[:120]}")
            rec.setdefault("gate_repair", {}).update({"at": datetime.now().strftime("%Y-%m-%d"),
                                                      "outcome": "unchanged",
                                                      "basis": str(rp.get("basis") or "")[:600]})
        else:
            n_applied += 1
            print(f"  {sym}: REPAIRED {list(changed)} - " + "; ".join(
                f"{k} {c['from']}->{c['to']}" for k, c in changed.items()))
            rec["valuation"] = val
            rec["gate_repair"] = {"at": datetime.now().strftime("%Y-%m-%d"), "outcome": "repaired",
                                  "changed": changed, "basis": str(rp.get("basis") or "")[:600]}
        recf.write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"gate-repair-merge: {n_applied} record(s) repaired, {n_same} left unchanged by the repairer "
          f"(an unchanged number IS a valid outcome). Re-run `numeric-gate --legacy --enforce` now.")
    return n_applied


def recovery_sleeve(push_gcs=False):
    """PAPER recovery sleeve (2026-07-21 apex-reassessment #3, Bruno's decision): FIRED as an ENTRY
    signal, not a down-rate. The 2026-07 study: the top basket winners (DAVE +55%, SEZL +45%, ...)
    were cheap-on-cash-earnings franchises whose catalyst had ALREADY fired - the debate's old
    FIRED-penalty threw every one back. This sleeve seats that exact profile deterministically:
      catalyst FIRED + clean forensic (interrogator >= 3) + a winning cash-earnings screen family
      + moat WIDE/NARROW with a non-ERODING trend + skeptic not REFUTED + numeric gate not REJECT/
      EXCLUDE. Cap 10, EW, ranked by computed expected return. PAPER ONLY - separate chained-NAV
      state (speculair_recovery_tracking.json); success metric (one quarter): beats the retired
      fundamental_momentum basket AND positive absolute. Not event-driven - the event is already
      OVER at entry, so B13 separation is untouched."""
    import datetime as _dt
    E.load_api_keys()                                  # benchmark anchor needs the FMP key
    PUB = E.FRONTEND_DIR / "public"
    cand = []
    for f in sorted(RES.glob("*.json")):
        try:
            r = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        sym = r.get("symbol") or f.stem
        if str(r.get("catalyst_status")) != "FIRED":
            continue
        if (r.get("interrogator_score") or 0) < 3:
            continue
        if str(r.get("numeric_gate") or "") in ("REJECT", "EXCLUDE_ELIGIBILITY"):
            continue
        if str(r.get("moat") or "").upper() not in ("WIDE", "NARROW"):
            continue
        if str(r.get("moat_trend") or "").upper() == "ERODING":
            continue
        inp = ROOT / "inputs" / f"{sym}.json"
        meths = []
        if inp.exists():
            try:
                meths = json.load(open(inp, encoding="utf-8")).get("methodologies") or []
            except Exception:
                meths = []
        if not any(m in RECOVERY_FAMS for m in meths):
            continue
        sk = ROOT / "_skeptic_regime" / f"{sym}.json"
        if sk.exists():
            try:
                if json.load(open(sk, encoding="utf-8")).get("verdict") == "REFUTED":
                    continue
            except Exception:
                pass
        er = (r.get("computed") or {}).get("expected_return_pct")
        cand.append({"symbol": sym, "sector": r.get("sector", ""),
                     "families": [m for m in meths if m in RECOVERY_FAMS],
                     "live_price": r.get("live_price"), "sop_fair_value": r.get("sop_fair_value"),
                     "expected_return_pct": er,
                     "conviction": r.get("value_conviction") or r.get("conviction") or 0,
                     "moat": r.get("moat"), "moat_trend": r.get("moat_trend"),
                     "fired_note": str(r.get("catalyst_status_note") or "")[:300],
                     "thesis": str(r.get("moderator_conclusion") or "")[:240]})
    # rank: computed ER desc (None last), then value_conviction desc, alpha tiebreak; <=2/sector
    cand.sort(key=lambda c: (-(c["expected_return_pct"] if isinstance(c["expected_return_pct"], (int, float)) else -999),
                             -(c["conviction"] or 0), c["symbol"]))
    seats, sec_n = [], {}
    for c in cand:
        if len(seats) >= 10:
            break
        if sec_n.get(c["sector"], 0) >= 2:
            continue
        sec_n[c["sector"]] = sec_n.get(c["sector"], 0) + 1
        seats.append(c)
    try:
        rt = E._update_apex_tracking(seats, push_gcs=False,
                                     gcs_path="scans/speculair_recovery_tracking.json",
                                     local_name="speculair_recovery_tracking.json")
    except Exception as e:
        print(f"WARN: recovery tracking failed ({e})")
        rt = {}
    # PINNED BENCHMARK (2026-07-21 review): the sleeve's original yardstick was the momentum basket,
    # which the same review retired - a moving/expiring benchmark can't settle a bet. Anchor it ONCE,
    # at inception, to two FIXED comparators and never re-stamp them (mirrors future_resources'
    # _benchmark_anchors.json discipline): (a) the frozen momentum book's own 20 names marked forward
    # from retirement - the honest "what that screen would have done" counterfactual; (b) SPY.
    bench_p = PUB / "speculair_recovery_benchmark.json"
    if bench_p.exists():
        bench = json.load(open(bench_p, encoding="utf-8"))
    else:
        bench = {"anchored_at": _dt.date.today().isoformat(), "spy": None, "momentum_frozen": {}}
        try:
            bk = gcs_io.gcs_read_json("scans/speculair_baskets.json") or {}
            fm = (bk.get("per_methodology_baskets") or {}).get("fundamental_momentum") or {}
            scan0 = gcs_io.gcs_read_json("scans/latest_global.json") or {}
            by0 = {s.get("symbol"): s for s in scan0.get("stocks", []) if s.get("symbol")}
            for p in (fm.get("picks") or []):
                s0 = p.get("symbol")
                px0 = (by0.get(s0) or {}).get("price")
                if s0 and isinstance(px0, (int, float)):
                    bench["momentum_frozen"][s0] = px0
            _q = requests.get("https://financialmodelingprep.com/stable/quote",
                              params={"symbol": "SPY", "apikey": os.environ.get("FMP_API_KEY", "")},
                              timeout=20)
            if _q.status_code == 200 and isinstance(_q.json(), list) and _q.json():
                bench["spy"] = _q.json()[0].get("price")
        except Exception as _e:
            print(f"WARN: benchmark anchor build failed ({_e})")
        bench_p.write_text(json.dumps(bench, indent=1), encoding="utf-8")
        print(f"  benchmark ANCHORED at {bench['anchored_at']}: {len(bench['momentum_frozen'])} frozen-momentum "
              f"legs + SPY={bench['spy']} (never re-stamped)")
    out = {"sleeve": seats, "candidates_considered": len(cand), "tracking": rt,
           "generated_at": _dt.date.today().isoformat(), "paper_only": True,
           "engine": "deterministic-recovery-v1", "benchmark": bench,
           "rule": "FIRED + interrogator>=3 + cash-earnings family + WIDE/NARROW non-eroding moat + "
                   "skeptic-not-REFUTED + gate-pass; cap 10, <=2/sector, EW. SUCCESS (one quarter from "
                   "the PINNED anchor date): positive absolute AND beats BOTH the frozen-momentum "
                   "counterfactual and SPY. Benchmark prices are anchored once at inception."}
    (PUB / "speculair_recovery_sleeve.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"recovery_sleeve: {len(seats)} seats (of {len(cand)} qualified) | "
          f"nav={rt.get('nav')} since={rt.get('since_inception_pct')}% | "
          + ", ".join(f"{s['symbol']} (ER {s['expected_return_pct']}%)" for s in seats))
    if push_gcs:
        import subprocess
        for localf, key in [(PUB / "speculair_recovery_sleeve.json", "scans/speculair_recovery_sleeve.json"),
                            (PUB / "speculair_recovery_tracking.json", "scans/speculair_recovery_tracking.json")]:
            try:
                # shell=True so Windows resolves gcloud.cmd (and Linux/Cloud Run still works)
                r = subprocess.run(f'gcloud storage cp "{localf}" "gs://screener-signals-carbonbridge/{key}"',
                                   shell=True, capture_output=True, text=True, timeout=120)
                print(f"  GCS push {key}: {'OK' if r.returncode == 0 else 'FAILED ' + (r.stderr or '')[-140:]}")
            except Exception as e:
                print(f"  GCS push {key} ERR: {e}")
    return len(seats)


def finish_debate():
    """Emit _finish_debate.js: debate ONLY the not-yet-done names (universe minus results_regime),
    reusing the already-built bundles/peer_groups (Radar skipped), batched to dodge the rate limit,
    then the Director over ALL results. For completing a run a transient outage left partial."""
    import glob
    import re
    uni = [s["symbol"] for s in json.load(open(ROOT / "_radar_universe.json", encoding="utf-8"))]
    done = {os.path.basename(f)[:-5] for f in glob.glob(str(ROOT / "results_regime" / "*.json"))}
    missing = [s for s in uni if s not in done]
    fmp = [s for s in missing if (ROOT / "transcripts" / f"{s}.txt").exists()]
    online = [s for s in missing if not (ROOT / "transcripts" / f"{s}.txt").exists()]
    js = (ROOT / "_weekly_debate.js").read_text(encoding="utf-8")
    js = re.sub(r"const SYMS = \[[^\]]*\]", "const SYMS = " + json.dumps(fmp), js)
    js = re.sub(r"const ONLINE_SYMS = \[[^\]]*\]", "const ONLINE_SYMS = " + json.dumps(online), js)
    out = ROOT / "_finish_debate.js"
    out.write_text(js, encoding="utf-8", newline="\n")
    print(f"FINISH OK: {len(fmp)} FMP + {len(online)} online = {len(missing)} still-missing (of {len(uni)})")
    print(f"FINISH_SCRIPT={out.resolve()}")
    return len(missing)


def value_revalidate():
    """Fix 3 (revalidation half): emit _revalidate_debate.js to re-debate ONLY the stale-anchor
    value-apex names (stamped by _value_post: freshness_stale + eps_peak_ratio>=1.8 + catalyst FIRED)
    on POST-EVENT PRO-FORMA segments. Forces them through the ONLINE path so the agent web-fetches the
    post-spin/post-divestiture financials, and injects a pro-forma instruction into the debate BRIEF.
    The operator runs the emitted script via the Workflow tool; fresh results then flow into value-input
    -> Director. Mirrors finish_debate()."""
    import re
    apx = json.load(open(ROOT / "apex_basket_value.json", encoding="utf-8"))
    stale = [p["symbol"] for p in apx.get("apex_basket", []) if isinstance(p, dict) and p.get("stale_anchor")]
    if not stale:
        print("value_revalidate: no stale_anchor names stamped - nothing to revalidate (run value-post first).")
        return 0
    js = (ROOT / "_weekly_debate.js").read_text(encoding="utf-8")
    js = re.sub(r"const SYMS = \[[^\]]*\]", "const SYMS = []", js)                       # force all online
    js = re.sub(r"const ONLINE_SYMS = \[[^\]]*\]", "const ONLINE_SYMS = " + json.dumps(stale), js)
    instr = ("REVALIDATION RUN: this name's load-bearing STRUCTURAL EVENT has already FIRED - WebSearch the "
             "POST-EVENT PRO-FORMA financials (post-spin/post-divestiture share count + segment EBITDA + net "
             "debt from the most recent filing AFTER the event date) and rebuild the Sum-of-Parts on THOSE; do "
             "NOT reuse pre-event segment data. State the event date and the pro-forma basis explicitly. ")
    js = re.sub(r'(const BRIEF = ")', lambda m: m.group(1) + instr, js, count=1)
    out = ROOT / "_revalidate_debate.js"
    out.write_text(js, encoding="utf-8", newline="\n")
    print(f"value_revalidate: {len(stale)} stale-anchor name(s) {stale} -> online pro-forma re-debate")
    print(f"REVALIDATE_SCRIPT={out.resolve()}")
    return len(stale)


def _moat_hints(finalists):
    """Per-symbol moat terminal-erosion hints for the skeptic prompt. A value-destroying / sub-cost-of-
    capital eroding franchise enters the skeptic as a default-REFUTE candidate (refute_candidate=True).
    Computed FRESH from the scan + universe + debate result so it does not depend on value-input order."""
    try:
        uni = {x["symbol"]: x for x in json.load(open(ROOT / "_radar_universe.json", encoding="utf-8"))}
    except Exception:
        uni = {}
    scan = gcs_io.gcs_read_json("scans/latest_global.json")
    if not scan:
        try:
            scan = json.load(open("../frontend/public/latest_global.json", encoding="utf-8"))
        except Exception:
            scan = {}
    sc_by = {s.get("symbol"): s for s in (scan.get("stocks") or [])}
    hints = {}
    for sym in finalists:
        rf = ROOT / "results_regime" / f"{sym}.json"
        try:
            r = json.load(open(rf, encoding="utf-8")) if rf.exists() else {"sector": uni.get(sym, {}).get("sector", "")}
        except Exception:
            r = {"sector": uni.get(sym, {}).get("sector", "")}
        mf = _moat_features(uni.get(sym, {}), sc_by.get(sym, {}), r)
        hints[sym] = {
            "erosion": mf["moat_erosion"], "severity": mf["erosion_severity"],
            "roic_below": mf["roic_below_hurdle"], "returns_trend": mf["returns_trend"],
            "gross_margin_trend": mf["gross_margin_trend"],
            "refute_candidate": bool(mf["erosion_severity"] == "value-destroying"
                                     or (mf["moat_erosion"] == "CAP" and mf["roic_below_hurdle"])),
        }
    return hints


# -- FAIR-VALUE DISSENT (2026-09-01, Bruno) ---------------------------------------------------
# The APP hole. On the 2026-08-31 tape every absolute model read NEGATIVE (EPV $58, Graham $32,
# DCF $121 against a $317 price) while the debate's own sop_fair_value of $385 implied +21%, which
# cleared the 20% GOLDILOCKS entry floor by 1.2 points and seated the name in BOTH books. The
# kill-tier ran and returned CONFIRMED_WITH_CORRECTIONS - but it attacked the BEAR case (it found
# the bear had overstated insider selling) and never touched the $385. The seat rested on the one
# number nobody adversarially tested. The `cro_only` half-sizing rule caught the disagreement and
# shrank the position; nothing challenged the figure itself.
#
# So: when the models dissent, the skeptic must DEFEND OR REPRICE the analyst's fair value rather
# than choosing its own line of attack. This is a PROMPT-level obligation, not a cap - it changes
# what the kill-tier is required to answer, and a repricing already has a typed path downstream
# (kill_scope "numbers" + revised_fv_px + corrections_typed on base_fv_px).
_DISSENT_MODELS = {
    "dcf_fcff_mos": "DCF-FCFF", "epv_mos": "EPV", "graham_revised_mos": "Graham",
    "owner_earnings_mos": "Owner Earnings", "iv15_deep_value_mos": "IV15",
}
DISSENT_MIN_NEGATIVE = 4   # of the 5 absolute models


def _dissent_hints(finalists):
    """Per-symbol fair-value dissent hints, merged into the skeptic hint dict.

    Flags `dissent=True` when >= DISSENT_MIN_NEGATIVE of the 5 absolute models read a negative
    margin of safety AND the record's own base fair value still implies upside from the live price
    - i.e. the analyst's number is the SOLE source of the cheapness. Read from the same
    `_radar_universe.json` the moat hints use, so it cannot drift from the scan the Director sees.
    Best-effort by construction: a missing universe row or an unparsable record simply yields no
    alert (fail-open - a data gap must never manufacture a kill)."""
    try:
        uni = {x["symbol"]: x for x in json.load(open(ROOT / "_radar_universe.json", encoding="utf-8"))}
    except Exception:
        uni = {}
    out = {}
    for sym in finalists:
        u = uni.get(sym) or {}
        models = {lbl: u[k] for k, lbl in _DISSENT_MODELS.items()
                  if isinstance(u.get(k), (int, float))}
        neg = {lbl: v for lbl, v in models.items() if v < 0}
        fv = px = None
        try:
            r = json.load(open(ROOT / "results_regime" / f"{sym}.json", encoding="utf-8"))
            fv = (r.get("valuation") or {}).get("base_fv_px")
            px = r.get("live_price") or (r.get("valuation") or {}).get("live_price")
        except Exception:
            pass
        ok = (len(neg) >= DISSENT_MIN_NEGATIVE and isinstance(fv, (int, float))
              and isinstance(px, (int, float)) and px > 0 and fv > px)
        out[sym] = {
            "dissent": bool(ok),
            "dissent_negative": len(neg), "dissent_checked": len(models),
            "dissent_models": ", ".join(f"{lbl} {v:+.0%}" for lbl, v in sorted(neg.items(), key=lambda kv: kv[1])),
            "dissent_fv_px": fv if ok else None,
            "dissent_price": px if ok else None,
            "dissent_upside_pct": round((fv / px - 1) * 100, 1) if ok else None,
        }
    return out


# -- UNIFIED SKEPTIC (2026-07-01, methodology review X1) --------------------------------------
# ONE generator for all three books (value / regime / disruptor - the highest-vol book never had a
# kill-tier at all). Per-LANE attack rubric (a compounder, an event-driven special-sit and a theme
# growth name fail in different ways); output is VERDICT-BASED ONLY - categorical
# correction_severity (minor|material) + kill_scope REPLACE the numeric value_conviction_cap
# (the numeric-cap-as-ceiling pattern is the proven bug class from the scale-out re-grade).
# Cross-book DEDUPE: the value book skips finalists already kill-checked fresh by the regime pass
# this run (their shards are carried across), so the net agent count DROPS while coverage grows.
_SKEPTIC_BOOKS = {
    "value": {"apex": "apex_basket_value.json", "shards": "_skeptic",
              "wf": "_skeptic_workflow.js", "env_line": "SKEPTIC_WORKFLOW"},
    "regime": {"apex": "apex_basket_opus_regime.json", "shards": "_skeptic_regime",
               "wf": "_regime_skeptic_workflow.js", "env_line": "REGIME_SKEPTIC_WORKFLOW"},
    "disruptor": {"apex": "disruptor/apex_basket_disruptor.json", "shards": "_skeptic_disruptor",
                  "wf": "_disruptor_skeptic_workflow.js", "env_line": "DISRUPTOR_SKEPTIC_WORKFLOW"},
    # mining/fdt (2026-07-27 split): the FR Lane A chain these books were cloned from shipped with
    # NO skeptic tier by design (spec Sec.5 - physical/commodity names leaned on the Interrogator gate +
    # numeric gate + deterministic caps instead). _mining_post.py/_fdt_post.py were built WITH
    # consume_skeptic wired in from day one ("the disruptor got its skeptic late, precisely because
    # the highest-vol book lacked one - do not repeat that gap" is this project's own repeated
    # lesson) - but nothing produced the shards until this entry: consume_skeptic no-ops silently
    # when the shard dir doesn't exist, so the post layer's skeptic teeth were dead code without it.
    "mining": {"apex": "mining/apex_basket_mining.json", "shards": "_skeptic_mining",
               "wf": "_mining_skeptic_workflow.js", "env_line": "MINING_SKEPTIC_WORKFLOW"},
    "fdt": {"apex": "fdt/apex_basket_fdt.json", "shards": "_skeptic_fdt",
            "wf": "_fdt_skeptic_workflow.js", "env_line": "FDT_SKEPTIC_WORKFLOW"},
}

_SKEPTIC_ATTACKS = {
    "value": "(a) STALE-ANCHOR - is the fair value built on pre-event financials (spin/divestiture/peak quarter)? (b) NUMBER TRUTH - do the load-bearing figures (segment EBITDA, net debt, share count, preferred stack) verify against the latest primary filing? (c) THESIS WEAKNESS / TERMINAL MOAT - is the claimed cheapness real edge, or priced/structural (melting business, AI/fintech/cord-cutting disruption, terminal multiple, returns BELOW cost of capital)? (d) HIDDEN DISQUALIFIER - litigation, covenant, dilution, regulatory action, a binary/soft catalyst dressed as hard.",
    "event": "(a) IS THE CATALYST GENUINELY LIVE + DATED + BINDING - or already fired / slipped / priced (the spread closed)? Confirm the exact date/terms from a primary source (8-K, merger agreement, FDA/regulator page). (b) IS THE TARGET REAL (deal terms / event-resolved value) or fantasy? (c) IS THE DOWNSIDE FLOOR REAL - what actually backstops the price if the event fails (deal-break, cash, recovery value), or does the floor break (going-concern, ATM/dilution, financing contingency)? (d) HIDDEN DISQUALIFIER - trading through terms, a second-request, single-binary with no floor.",
    "disruptor": "(a) STALE-ANCHOR - are the growth/backlog/design-win figures from an old quarter? Re-verify against the LATEST filing/release. (b) NUMBER TRUTH - do revenue growth, gross-margin trajectory, backlog/orders and the named customer wins verify against primary sources? (c) THESIS WEAKNESS - is the theme demand actually flowing to THIS name (share shifts, competitive entry, customer concentration, in-sourcing risk), or is the multiple pricing a steeper S-curve than the verified evidence supports? (d) HIDDEN DISQUALIFIER - dilution/SBC waves, channel stuffing, one-customer dependence, insider distribution. DATED-CALL GUIDANCE: attack DATED claims against DATED sources; an undated secular growth story is NOT auto-REFUTED for lacking a date - demand the CURRENT evidence verifies, and kill only on contradiction or unverifiable load-bearing claims.",
    # neglect lane (2026-07-17): the name reached the debate BECAUSE nobody is looking at it -
    # so the strongest bear case is that the neglect is deserved.
    "neglect_orphan": "(a) THE NEGLECT IS DESERVED - this name is here because the market stopped looking; hunt for the disqualifier the market already knows: controlled/dual-class governance, a fading end-market, a litigation/liability tail, delisting or index-mechanics overhang, controlling-holder overhang. (b) POST-EVENT NUMBER TRUTH - the headline financials are event-noised (IFRS-5 reclassification, stranded costs, carve-out allocations); rebuild the CLEAN continuing-operations numbers from the actual filings and verify the debate's normalized figures against them - do NOT accept 'one-off' labels for costs that recur. (c) STANDALONE VIABILITY - post-spin/post-event, does the remaining business have its own customers, systems and balance sheet, or is it a stub of stranded costs and dis-synergies dressed as a compounder? (d) HIDDEN DISQUALIFIER - parent retained-stake overhang, TSA cliffs, debt pushed onto the SpinCo, insider selling into the void.",
    # fresh-crash lane (2026-07-17): the name reached the debate BECAUSE it just broke hard -
    # so the strongest bear case is that the market is right and the knife keeps falling.
    "fresh_crash": "(a) THE CRASH IS DESERVED - this name is here because it broke 20%+ in weeks; find WHAT broke it (the specific print, guide-down, loss, ruling) from primary sources and attack the debate's framing of it as temporary: is the cause actually STRUCTURAL (demand reset, share loss, pricing regime change) dressed as a one-quarter miss? (b) TRAILING-METRIC ILLUSION - every quality metric in the bundle (ROIC, margins, Piotroski) is PRE-crash trailing data; rebuild the forward picture from the newest guidance/estimates - does the quality survive the event, or is the screen crediting a business that no longer exists? (c) FALLING-KNIFE MECHANICS - estimate-revision momentum, insider/institutional selling since the break, index/fund forced supply still overhanging; a fresh break with revisions still falling has no washout. (d) HIDDEN DISQUALIFIER - covenant proximity at the new run-rate, guidance withdrawn, auditor/CFO changes around the event.",
    # mining lane (2026-07-27 split): the resource sector's promoter-density attacks - cost-curve
    # and reserve claims are the load-bearing numbers a physical producer can most easily dress up.
    "mining": "(a) COST-CURVE TRUTH - does the debate's cost-curve/AISC or unit-cost claim verify against the company's own PRIMARY cost guidance (10-K/technical report/investor day), not just the deterministic ebitda_margin_band proxy? (b) RESERVE/CONTRACT TRUTH - does the reserve life or contract-cover figure verify against the latest technical report/10-K, or is it stale, aggregated misleadingly, or narrative without a filed number? (c) CYCLICAL-PEAK CHEAPNESS - is the valuation guard passing because the name is genuinely cheap, or because peak-cycle commodity earnings make ANY producer look cheap right now (cross-check the chain's regime state - a TAILWIND-regime chain near its cycle tripwires with a passing valuation guard is the classic trap)? (d) HIDDEN DISQUALIFIER - an undisclosed reserve downgrade, a permit/license risk, serial equity dilution funding a capex overrun, a 'royalty' or 'streaming' claim that is actually a disguised loan with a debt-like repayment structure.",
    # fdt lane (2026-07-27 split): equipment/tech names live or die on backlog and margin trajectory,
    # not a commodity price - the attack surface is whether the demand is real and THIS name's.
    "fdt": "(a) BACKLOG TRUTH - does the claimed backlog, order book, or book-to-bill figure verify against the latest primary filing, or is it stale, a cherry-picked quarter, or aggregated across segments to flatter one? (b) GM-TRAJECTORY TRUTH - is the claimed gross-margin trajectory (expanding/compressing) verified against the actual reported gross-margin series, not just asserted from a bundled proxy? (c) THESIS WEAKNESS - is the demand genuinely flowing to THIS name specifically (a named contract, a qualification win, a share gain), or is a broad theme (grid buildout, SMR, robotics, quantum) being used to justify a name with no differentiated, verifiable position? (d) HIDDEN DISQUALIFIER - customer concentration risk, an unpriced regulatory/NRC/interconnection-queue delay, dilution funding a capex-heavy ramp with no near-term revenue to show for it.",
}


# Pre-Director value shortlist size. The value skeptic moved AHEAD of the value Director on
# 2026-08-25, mirroring the regime lane's 2026-07-10 restructure. Rationale (the NTES incident,
# 2026-08-24): running the kill-tier AFTER the Director meant a REFUTED seat was demoted by
# value-post while the Director's memo - written pre-kill and never rewritten - still described it
# as seated at a half unit, and the demoted runner-up entry still carried seat prose. The memo and
# the book contradicted each other every week the skeptic killed anything. Skepticing a ranked
# shortlist BEFORE the Director lets it cite the kills as reasons a name was NOT seated, so one
# coherent memo describes the book it actually published.
VALUE_PRE_DIRECTOR_POOL = 40


def _value_pre_director_finalists(cap=VALUE_PRE_DIRECTOR_POOL):
    """Deterministic pre-Director shortlist for the value kill-tier: every gate-eligible candidate
    with a positive CRO-normalized MoS, ranked by that MoS, capped at `cap`; prior-apex held seats
    are ALWAYS included (a held seat must be challenged even when its cushion has compressed out of
    the top `cap`). Returns [] if the grade input is missing, so the caller can fall back."""
    gin_f = ROOT / "value_grade_input.json"
    if not gin_f.exists():
        return []
    try:
        gin = json.load(open(gin_f, encoding="utf-8"))
    except Exception:
        return []
    rows = gin if isinstance(gin, list) else (gin.get("names") or gin.get("records") or [])
    elig = [r for r in rows
            if isinstance(r, dict) and r.get("symbol")
            and (r.get("forensic_gate") or "") != "EXCLUDE"
            and isinstance(r.get("sop_mos_pct"), (int, float)) and r["sop_mos_pct"] > 0]
    elig.sort(key=lambda r: (-r["sop_mos_pct"], r["symbol"]))       # deterministic: MoS desc, alpha
    out = [r["symbol"] for r in elig[:cap]]
    held = []
    apx_f = ROOT / _SKEPTIC_BOOKS["value"]["apex"]
    if apx_f.exists():
        try:
            prev = json.load(open(apx_f, encoding="utf-8"))
            held = [p["symbol"] for p in prev.get("apex_basket", [])
                    if isinstance(p, dict) and p.get("symbol")]
        except Exception:
            held = []
    elig_syms = {r["symbol"] for r in elig}
    for h in held:                                                  # held seats never skip the tier
        if h not in out and h in elig_syms:
            out.append(h)
    return out


def skeptic_gen(book, pre_director=False):
    """Emit the unified skeptic Workflow for `book`. Per-finalist lane resolution happens HERE
    (python, deterministic): a regime finalist whose record carries lane=equity_special_sit /
    source=opus_catalyst gets the EVENT rubric; disruptor finalists get the disruptor rubric;
    everything else the value/compounder rubric. Batch 6 (proven rate-limit ceiling).

    pre_director=True (value book only) sources the finalist list from value_grade_input.json
    instead of the Director's apex file, so the kill-tier can run BEFORE the Director writes."""
    cfg = _SKEPTIC_BOOKS[book]
    finalists = []
    if pre_director and book == "value":
        finalists = _value_pre_director_finalists()
        if finalists:
            print(f"value skeptic PRE-DIRECTOR: {len(finalists)} shortlisted from value_grade_input.json "
                  f"(gate-eligible, sop_mos>0, top {VALUE_PRE_DIRECTOR_POOL} + held seats)")
        else:
            print("WARN value skeptic: --pre-director asked for but value_grade_input.json is missing/"
                  "unusable - falling back to the Director's apex file (post-hoc ordering)")
    if not finalists:
        apx = json.load(open(ROOT / cfg["apex"], encoding="utf-8"))
        finalists = [p["symbol"] for p in apx.get("apex_basket", []) if isinstance(p, dict) and p.get("symbol")]
        for r in apx.get("runner_ups", []):
            s = r.get("symbol") if isinstance(r, dict) else r
            if s and s not in finalists:
                finalists.append(s)
    shards_dir = ROOT / cfg["shards"]
    shards_dir.mkdir(parents=True, exist_ok=True)

    # cross-book dedupe: the value pass reuses FRESH regime shards (same name, same debate record,
    # same rubric) - carry the shard across (fresh mtime + provenance) instead of re-running it.
    carried = []
    if book == "value":
        reg_apex = ROOT / _SKEPTIC_BOOKS["regime"]["apex"]
        reg_mtime = reg_apex.stat().st_mtime if reg_apex.exists() else 0
        # 24h window matching _post_common.SKEPTIC_FRESH_WINDOW_S (the strict mtime-1 rule broke
        # every run: regime-post re-stamps the apex AFTER the skeptics write, so same-run shards
        # always looked "stale" and the dedupe carried 0)
        _fresh_win = 24 * 3600
        for s in list(finalists):
            sh = ROOT / _SKEPTIC_BOOKS["regime"]["shards"] / (s + ".json")
            if sh.exists() and sh.stat().st_mtime >= reg_mtime - _fresh_win:
                try:
                    d = json.load(open(sh, encoding="utf-8"))
                    d["carried_from_book"] = "regime"
                    (shards_dir / (s + ".json")).write_text(
                        json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
                    finalists.remove(s)
                    carried.append(s)
                except Exception:
                    pass
        if carried:
            print(f"skeptic dedupe: carried {len(carried)} fresh regime verdicts across: {carried}")

    # per-finalist lane + input paths
    lanes = {}
    for s in finalists:
        lane, res, doss = "value", f"results_regime/{s}.json", f"dossiers/{s}.md"
        if book == "disruptor":
            lane, res, doss = "disruptor", f"disruptor/results/{s}.json", f"disruptor/dossiers/{s}.md"
        elif book in ("mining", "fdt"):
            lane, res, doss = book, f"{book}/results/{s}.json", f"{book}/dossiers/{s}.md"
        elif book == "regime":
            try:
                rec = json.load(open(ROOT / "results_regime" / (s + ".json"), encoding="utf-8"))
                if rec.get("lane") == "equity_special_sit" or rec.get("source") == "opus_catalyst":
                    lane = "event"
                elif rec.get("lane") in ("neglect_orphan", "fresh_crash"):
                    lane = rec.get("lane")
            except Exception:
                pass
        lanes[s] = {"lane": lane, "res": res, "doss": doss, "attack": _SKEPTIC_ATTACKS[lane]}
    hints = _moat_hints(finalists)
    for _sym, _d in _dissent_hints(finalists).items():
        hints.setdefault(_sym, {}).update(_d)

    js = (
        "export const meta = {\n"
        "  name: '__BOOK__-skeptic',\n"
        "  description: 'Unified skeptic kill-tier over the __BOOK__ finalists (default REFUTED, per-lane rubric, verdict-based only)',\n"
        "  phases: [{ title: 'Skeptic', model: '__SKEPTIC_MODEL__' }],\n"
        "}\n"
        "const DIR = 'backend/_opus_debate'\n"
        "const SYMS = __FINALISTS__\n"
        "const LANES = __LANES__\n"
        "const MOAT_HINTS = __MOAT_HINTS__\n"
        "phase('Skeptic')\n"
        "const BATCH = 6\n"
        "for (let b = 0; b < SYMS.length; b += BATCH) {\n"
        "  await parallel(SYMS.slice(b, b + BATCH).map(sym => () => agent(\n"
        "    'SKEPTIC tier for ' + sym + ' (__BOOK__ finalist; lane ' + LANES[sym].lane + '). Your job is to KILL this thesis; default verdict REFUTED unless you can independently confirm the load-bearing facts against a PRIMARY source (filings, the company IR site, regulator pages). You see ONLY the bear side - do NOT read or reconstruct the bull case.\\n' +\n"
        "    ((MOAT_HINTS[sym] || {}).refute_candidate && LANES[sym].lane === 'value' ? 'MOAT ALERT (deterministic screen): ' + sym + ' is a TERMINAL-EROSION candidate - erosion=' + (MOAT_HINTS[sym] || {}).erosion + ', severity=' + (MOAT_HINTS[sym] || {}).severity + ', earns_below_cost_of_capital=' + (MOAT_HINTS[sym] || {}).roic_below + ', returns ' + (MOAT_HINTS[sym] || {}).returns_trend + ', gross-margin ' + (MOAT_HINTS[sym] || {}).gross_margin_trend + '. The moat is ERODING by default: you must find PRIMARY-SOURCE proof of durable pricing power / rising returns to CONFIRM, else REFUTED with the moat erosion as the kill_fact.\\n' : '') +\n"
        "    ((MOAT_HINTS[sym] || {}).dissent && LANES[sym].lane !== 'event' ? 'FAIR-VALUE DISSENT ALERT (deterministic screen): ' + (MOAT_HINTS[sym] || {}).dissent_negative + ' of ' + (MOAT_HINTS[sym] || {}).dissent_checked + ' absolute models read a NEGATIVE margin of safety on ' + sym + ' (' + (MOAT_HINTS[sym] || {}).dissent_models + '), yet this record base fair value of ' + (MOAT_HINTS[sym] || {}).dissent_fv_px + ' implies ' + (MOAT_HINTS[sym] || {}).dissent_upside_pct + '% upside from ' + (MOAT_HINTS[sym] || {}).dissent_price + '. The seat rests on the analyst fair value ALONE. You may NOT substitute a valuation target of your own choosing, and you may NOT let this pass by attacking only the bear case: you must either (a) DEFEND that base fair value against the models with primary-source evidence, naming which model INPUT is wrong for THIS business and why, or (b) REPRICE it - set kill_scope to numbers with a typed revised_fv_px plus a corrections_typed entry on base_fv_px. A CONFIRMED verdict here asserts the analyst number beats the dissenting models; if you cannot defend it from primary sources, REFUTE on numbers with your re-derived level.\\n' : '') +\n"
        "    '1. Read ' + DIR + '/' + LANES[sym].res + ' but USE ONLY: bear_thesis, sop_bear, risk_reward, catalyst_status (+ downside_floor/target_px for an event lane). Read the forensic dossier ' + DIR + '/' + LANES[sym].doss + ' if it exists.\\n' +\n"
        "    '2. Verify the CURRENT facts. FIRST reach for the paid FMP MCP tools via ToolSearch (keyword search e.g. \"FMP earnings transcript\", \"FMP statements\", \"FMP news\", \"FMP quote\") for the latest transcript / quarterly numbers / news / price - it is structured, licensed and reliable; fall back to WebSearch/WebFetch only for what FMP lacks, and do NOT scrape press-release PDFs by shell. Attack: ' + LANES[sym].attack + '\\n' +\n"
        "    '3. Verdict: CONFIRMED (bear attacked, thesis survives) | CONFIRMED_WITH_CORRECTIONS (survives but a load-bearing number/claim needed fixing - state it) | REFUTED (a kill_fact breaks the thesis). ALSO correction_severity: \"minor\" (footnote-level, thesis arithmetic intact) or \"material\" (a load-bearing number/date/anchor moved - the post layer haircuts sizing on material). AND kill_scope: which layer your strongest finding hits - \"thesis\" | \"numbers\" | \"catalyst\" | \"moat\". If kill_scope is \"numbers\" you MUST ALSO emit revised_fv_px: your re-derived base fair value per share (a point NUMBER in the same currency as the record) after applying your correction to the records own schedule - state the LEVEL, the pipeline computes every ratio; the post layer re-grades the seat on that number instead of treating a repricing as a thesis kill, so a numbers-REFUTED without revised_fv_px is treated as a hard kill. revised_fv_px is null for every other scope. TYPED CORRECTIONS (2026-08-05 - a prose-only numeric correction changes NOTHING downstream): EVERY correction that moves a number must ALSO appear in corrections_typed: [{field: one of \"bear_px\" | \"base_fv_px\" | \"bull_px\" | \"downside_floor_px\", from: <the records current number>, to: <your corrected number>, basis: \"<one line with a dated primary-source basis>\"}] - correct the LEVELS on the records own valuation fields; if your finding hits an INPUT (net debt, share count, an EBITDA anchor), carry it through to the affected level(s) yourself and cite the arithmetic in basis. The pipeline APPLIES corrections_typed to the record (originals preserved) and recomputes every ratio deterministically, so the Director reads your corrected numbers instead of a note contradicting them. corrections_typed is [] when nothing numeric moved. Do NOT emit any numeric conviction cap - verdicts and severity only.\\n' +\n"
        "    '4. Write (Write tool) VALID JSON to ' + DIR + '/__SHARDS__/' + sym + '.json = {symbol:\"' + sym + '\", verdict, kill_fact, corrections, correction_severity, kill_scope, revised_fv_px, corrections_typed, evidence:[2-4 dated primary-source cites]}. Never fabricate. Reply exactly: DONE',\n"
        "    { label: '__BOOK__-skeptic:' + sym, phase: 'Skeptic', agentType: 'general-purpose', model: '__SKEPTIC_MODEL__' })))\n"
        "}\n"
        "return 'DONE'\n"
    )
    js = (js.replace("__FINALISTS__", json.dumps(finalists))
            .replace("__LANES__", json.dumps(lanes))
            .replace("__MOAT_HINTS__", json.dumps(hints))
            .replace("__SHARDS__", cfg["shards"])
            .replace("__BOOK__", book)
            .replace("__SKEPTIC_MODEL__", SKEPTIC_MODEL))
    out = ROOT / cfg["wf"]
    out.write_text(js, encoding="utf-8", newline="\n")
    n_ref = sum(1 for h in hints.values() if h.get("refute_candidate"))
    # derived from the lanes actually assigned this run, not a hardcoded tuple - a hardcoded
    # ("value","event","disruptor") silently reported {value:0,event:0,disruptor:0} for the
    # mining/fdt lanes (real assignments, just invisible in the summary line).
    n_lanes = {}
    for v in lanes.values():
        n_lanes[v["lane"]] = n_lanes.get(v["lane"], 0) + 1
    print(f"{book}_skeptic (unified): {len(finalists)} to run (+{len(carried)} carried) | lanes={n_lanes} "
          f"| moat REFUTE-candidates={n_ref} | {SKEPTIC_MODEL} kill-tier")
    print(f"{cfg['env_line']}={out.resolve()}")
    return len(finalists)


def value_skeptic(pre_director=True):
    """Unified-skeptic wrapper (X1) - the value book. Run AFTER regime_skeptic in the weekly order
    so the cross-book dedupe carries fresh regime verdicts instead of re-running them.

    ORDERING (changed 2026-08-25): the kill-tier now runs BEFORE the value Director (pre_director
    default True), sourcing its shortlist from value_grade_input.json - so the Director reads the
    verdicts PRE-seat and its memo describes the book it actually published. See the NTES incident
    note on VALUE_PRE_DIRECTOR_POOL. Pass --post-director to restore the legacy post-hoc ordering
    (finalists = the Director's apex + runner-ups); value-post keeps its demotion backstop either
    way, so a late kill still cannot leave a refuted name seated."""
    return skeptic_gen("value", pre_director=pre_director)


def regime_skeptic():
    """Unified-skeptic wrapper (X1) - the regime/apex book (special-sit seats get the EVENT rubric)."""
    return skeptic_gen("regime")


def mining_skeptic():
    """Unified-skeptic wrapper - the mining book. Run AFTER the Mining Director writes
    apex_basket_mining.json (skeptic_gen reads its apex_basket for the finalist list) and BEFORE
    mining-post (which consumes the shards: REFUTED demotes to runner_ups, MISSING/stale-REFUTED
    half-sizes the seat)."""
    return skeptic_gen("mining")


def fdt_skeptic():
    """Unified-skeptic wrapper - the FDT book. Same ordering as mining_skeptic: AFTER the FDT
    Director writes apex_basket_fdt.json, BEFORE fdt-post."""
    return skeptic_gen("fdt")


def control_sample():
    """11b - monthly FALSE-NEGATIVE estimate: debate N=8 random names from the scan that sit in NO
    methodology basket; report how many clear the forensic gate with CRO MoS >= 30% - the funnel's
    miss-rate on its own success metric. Tagged control=true; results land in results_control/ and
    NEVER feed baskets."""
    import random
    from datetime import datetime as _dtt
    scan = gcs_io.gcs_read_json("scans/latest_global.json") or json.load(
        open("../frontend/public/latest_global.json", encoding="utf-8"))
    mp = gcs_io.gcs_read_json("scans/methodology_picks.json") or {}
    in_basket = set()
    for meth in (mp.get("methodologies") or {}).values():
        picks_l = meth.get("picks") if isinstance(meth, dict) else meth     # dict-with-picks or bare list
        for p in (picks_l or []):
            s = p.get("symbol") if isinstance(p, dict) else p
            if s:
                in_basket.add(s)
    pool = [s for s in scan.get("stocks", [])
            if s.get("symbol") and s["symbol"] not in in_basket
            and isinstance(s.get("market_cap"), (int, float)) and s["market_cap"] >= 2e9]
    rng = random.Random(int(_dtt.now().strftime("%Y%m")))          # deterministic within the month
    picks = rng.sample(pool, min(8, len(pool)))
    (ROOT / "results_control").mkdir(exist_ok=True)
    syms = []
    for s in picks:
        sym = s["symbol"]
        syms.append(sym)
        ms = "\n".join(f"{k}: {s.get(k)}" for k in
                       ("price", "market_cap", "sector", "company_name", "revenue_yoy", "revenue_cagr_3y",
                        "eps_yoy", "gross_margin", "net_margin", "roic_avg", "altman_z", "p_fcf",
                        "dcf_fcff_mos", "epv_mos", "graham_revised_mos", "owner_earnings_mos",
                        "iv15_deep_value_mos", "net_debt", "days_to_earnings") if s.get(k) is not None)
        (ROOT / "inputs" / f"{sym}.json").write_text(json.dumps(
            {"symbol": sym, "company": s.get("company_name", ""), "sector": s.get("sector", ""),
             "signal_type": "control", "control": True,
             "metrics_str": "=== CONTROL SAMPLE (random non-basket name; scan fields) ===\n" + ms},
            ensure_ascii=False, indent=1), encoding="utf-8")
    js = (ROOT / "_weekly_debate.js").read_text(encoding="utf-8")
    import re
    js = re.sub(r"const RES = DIR \+ '/results_regime'", "const RES = DIR + '/results_control'", js)
    js = re.sub(r"const SYMS = \[[^\]]*\]", "const SYMS = []", js)
    js = re.sub(r"const ONLINE_SYMS = \[[^\]]*\]", "const ONLINE_SYMS = " + json.dumps(syms), js)
    js = re.sub(r"const RECHECK_SYMS = \[[^\]]*\]", "const RECHECK_SYMS = []", js)
    js = js.split("phase('Director')")[0] + "log('Control sample complete (no Director).')\nreturn 'DONE'\n"
    js = js.replace("name: 'speculair-opus-weekly'", "name: 'speculair-control-sample'")
    out = ROOT / "_control_debate.js"
    out.write_text(js, encoding="utf-8", newline="\n")
    print(f"control_sample: {len(syms)} random non-basket names {syms} -> results_control/")
    print(f"CONTROL_WORKFLOW={out.resolve()}")
    print("After the workflow: count results_control names with interrogator_score>=3 AND CRO MoS>=30% "
          "= the funnel's false-negative (miss) rate this month.")
    return len(syms)


FR_DIR = ROOT / "future_resources"
# Lane A debate subtree (Phase 3, clone of the disruptor D_* layout) - isolated so the FR chain never
# touches results_regime / the value or B13 surfaces (Do-NOT: never mutate other books' surfaces).
FR_INP = FR_DIR / "inputs"
FR_TXT = FR_DIR / "transcripts"
FR_RES = FR_DIR / "results"
FR_DOSS = FR_DIR / "dossiers"
FR_ARCH = FR_DIR / "_archive_prev"


def fr_universe():
    """FUTURE RESOURCES Stage A+B (FUTURE_RESOURCES_SPEC.md Sec.1, monthly): deterministic FMP screen
    per chain -> two-lane gates. Lane A (producers/royalties): TTM FCF>0 OR TTM OCF>0 (tagged
    growth_capex_fcf_negative when OCF-only), TTM EBITDA>0, funded solvency != weak, mcap>=$500M,
    ADV>=$5M. Lane B (developers): mcap>=$150M, ADV>=$2M, NO profitability gate - cash-runway fields
    stamped here; the funded-through-milestone gate is asserted at Lane B candidate extraction.
    Anti-shrink (disruptor_universe lessons): re-screens FMP from scratch every run; never reads a
    prior universe/candidates file; STOPs loudly on thin screens. Gates cached by symbol+month."""
    import concurrent.futures
    import re
    from datetime import datetime as _dt
    tax = json.load(open(ROOT / "future_resources_chains.json", encoding="utf-8"))
    key = E.get_key("FMP_API_KEY")
    if not key:
        print("GUARD: no FMP_API_KEY - STOP")
        raise SystemExit(1)
    FR_DIR.mkdir(exist_ok=True)
    (FR_DIR / "chain_map").mkdir(exist_ok=True)
    base = "https://financialmodelingprep.com/stable"
    fa, fb = tax["floors"]["lane_a"], tax["floors"]["lane_b"]

    # -- Stage A - screen once at the WIDER lane-B floors; lane assignment happens after Stage B --
    seen, hints, raw_total = {}, {}, 0
    for ch in tax["chains"]:
        ch_syms = set()
        for ind in ch.get("fmp_industries") or []:
            ind_rows = 0
            for exch in tax.get("exchanges") or ["NYSE", "NASDAQ", "AMEX"]:
                try:
                    rows = requests.get(base + "/company-screener", params={
                        "industry": ind, "exchange": exch,
                        "marketCapMoreThan": fb["market_cap_usd"],
                        "volumeMoreThan": 100_000, "priceMoreThan": fb["price_min"],
                        "isActivelyTrading": "true", "isEtf": "false", "isFund": "false",
                        "limit": 1000, "apikey": key}, timeout=25).json()
                except Exception:
                    rows = []
                if not isinstance(rows, list):
                    rows = []
                raw_total += len(rows)
                ind_rows += len(rows)
                for r in rows:
                    sym = r.get("symbol")
                    if not sym or "." in sym and not sym.replace(".", "").isalnum():
                        continue
                    seen.setdefault(sym, {"symbol": sym, "name": r.get("companyName", ""),
                                          "sector": r.get("sector", ""), "industry": r.get("industry", ""),
                                          "mcap": r.get("marketCap"), "price": r.get("price"),
                                          "volume": r.get("volume")})
                    ch_syms.add(sym)
                    hints.setdefault(sym, [])
                    if ch["id"] not in hints[sym]:
                        hints[sym].append(ch["id"])
            if ind_rows == 0:
                print(f"  WARN [{ch['id']}] industry '{ind}' returned 0 rows - "
                      f"misspelled/unverified industry string? (see spec Sec.1.1 (verify) list)")
        print(f"  Stage A [{ch['id']}]: {len(ch_syms)} unique candidates")
    print(f"Stage A: {len(seen)} unique candidates from {raw_total} raw rows")
    if raw_total < 100:
        print("GUARD: FMP screen returned <100 raw rows (key/quota failure?) - STOP, not a silent small universe")
        raise SystemExit(1)
    n_uranium = sum(1 for s, hs in hints.items() if "uranium_fuel_cycle" in hs)
    if n_uranium == 0:
        print("GUARD: uranium_fuel_cycle mapped 0 candidates - the AMEX canary "
              "(NYSE-American cohort missing?) - STOP")
        raise SystemExit(1)

    # -- per-lane liquidity floors (free - from the screener rows) --
    def _adv(c):
        p, v = c.get("price"), c.get("volume")
        return p * v if isinstance(p, (int, float)) and isinstance(v, (int, float)) else 0.0
    liquid = {s: c for s, c in seen.items() if _adv(c) >= fb["adv_usd"]}
    print(f"liquidity gate (lane-B ADV >= ${fb['adv_usd']/1e6:.0f}M): {len(liquid)} pass")

    # -- Stage B - financial gates, cached by symbol+month --
    cache_p = FR_DIR / "_gates_cache.json"
    cache = {}
    if cache_p.exists():
        try:
            cache = json.load(open(cache_p, encoding="utf-8"))
        except Exception:
            cache = {}
    month = _dt.now().strftime("%Y-%m") + "|ttm2"       # ttm2: refetch figures cached with the half-year bug

    def gates_for(sym):
        ck = f"{sym}|{month}"
        if ck in cache:
            return sym, cache[ck]
        g = {"ttm_fcf": None, "ttm_ocf": None, "ttm_capex": None, "ttm_ebitda": None,
             "ttm_revenue": None, "rev_yoy": None, "cash_sti": None, "balance_date": None,
             "balance_sheet_stale": None, "monthly_burn": None, "runway_months": None,
             "growth_capex_fcf_negative": False, "pass_cash": False, "pass_profit": False}
        try:
            cf = requests.get(base + "/cash-flow-statement",
                              params={"symbol": sym, "period": "quarter", "limit": 5, "apikey": key}, timeout=20).json()
            _w = _numeric_core.trailing_window(cf)     # 4 quarters or 2 half-years (2026-12-07)
            if _w:
                ocfs, capexs, fcfs = [], [], []
                for q in _w["rows"]:
                    ocf = q.get("operatingCashFlow")
                    cap = q.get("capitalExpenditure")
                    v = q.get("freeCashFlow")
                    if not isinstance(v, (int, float)):
                        v = (ocf or 0) + (cap or 0)
                    ocfs.append(ocf if isinstance(ocf, (int, float)) else 0)
                    capexs.append(cap if isinstance(cap, (int, float)) else 0)
                    fcfs.append(v if isinstance(v, (int, float)) else 0)
                g["ttm_ocf"], g["ttm_capex"], g["ttm_fcf"] = sum(ocfs), sum(capexs), sum(fcfs)
        except Exception:
            pass
        try:
            qs = requests.get(base + "/income-statement",
                              params={"symbol": sym, "period": "quarter", "limit": 8, "apikey": key}, timeout=20).json()
            _w = _numeric_core.trailing_window(qs)
            if _w:
                g["ttm_revenue"] = sum(q.get("revenue") or 0 for q in _w["rows"])
                g["ttm_ebitda"] = sum(q.get("ebitda") or 0 for q in _w["rows"])
                if _w["prior"]:
                    pri4 = sum(q.get("revenue") or 0 for q in _w["prior"])
                    if pri4 > 0:
                        g["rev_yoy"] = round(g["ttm_revenue"] / pri4 - 1, 4)
        except Exception:
            pass
        try:
            bs = requests.get(base + "/balance-sheet-statement",
                              params={"symbol": sym, "period": "quarter", "limit": 1, "apikey": key}, timeout=20).json()
            if isinstance(bs, list) and bs:
                b = bs[0]
                cash = b.get("cashAndShortTermInvestments")
                if not isinstance(cash, (int, float)):
                    cash = (b.get("cashAndCashEquivalents") or 0) + (b.get("shortTermInvestments") or 0)
                g["cash_sti"] = cash
                g["balance_date"] = b.get("date")
                try:
                    age_days = (_dt.now() - _dt.strptime(b.get("date", ""), "%Y-%m-%d")).days
                    g["balance_sheet_stale"] = bool(age_days > 185)   # >2 quarters: web-verify raises downstream
                except Exception:
                    g["balance_sheet_stale"] = None
        except Exception:
            pass
        # runway (lane B): burn = -(TTM OCF + TTM capex) when negative; FCF-positive names have no burn
        if isinstance(g["ttm_ocf"], (int, float)) and isinstance(g["ttm_capex"], (int, float)):
            fcf12 = g["ttm_ocf"] + g["ttm_capex"]
            burn = max(-fcf12, 0.0) / 12.0
            g["monthly_burn"] = round(burn, 0)
            if burn > 0 and isinstance(g["cash_sti"], (int, float)):
                g["runway_months"] = round(g["cash_sti"] / burn, 1)
        # lane A gate flags
        ocf_pos = isinstance(g["ttm_ocf"], (int, float)) and g["ttm_ocf"] > 0
        fcf_pos = isinstance(g["ttm_fcf"], (int, float)) and g["ttm_fcf"] > 0
        g["pass_cash"] = bool(fcf_pos or ocf_pos)
        g["growth_capex_fcf_negative"] = bool(ocf_pos and not fcf_pos)
        g["pass_profit"] = bool(isinstance(g["ttm_ebitda"], (int, float)) and g["ttm_ebitda"] > 0)
        cache[ck] = g
        return sym, g

    syms = sorted(liquid)
    print(f"Stage B: financial gates over {len(syms)} names (cached: {sum(1 for s in syms if f'{s}|{month}' in cache)})...")
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        done = 0
        for sym, g in ex.map(gates_for, syms):
            liquid[sym]["gates"] = g
            done += 1
            if done % 50 == 0:
                print(f"  ...{done}/{len(syms)}")
    cache_p.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")

    # -- lane assignment --
    def _n(v):
        return v if isinstance(v, (int, float)) else 0
    lane_a_pre = [s for s, c in liquid.items()
                  if _n(c.get("mcap")) >= fa["market_cap_usd"] and _n(c.get("price")) >= fa["price_min"]
                  and _adv(c) >= fa["adv_usd"] and c["gates"]["pass_cash"] and c["gates"]["pass_profit"]]
    fl = _funded_leverage(lane_a_pre)                           # batch, shared cache - lane A only
    lane_a, lane_b = [], []
    for s, c in sorted(liquid.items()):
        g = c["gates"]
        g["adv_usd"] = round(_adv(c), 0)
        g["royalty_hint"] = bool(re.search(r"royalt|streaming", c.get("name", ""), re.I))
        c["chains_hint"] = hints.get(s, [])
        if s in lane_a_pre:
            flv = fl.get(s, {})
            solv = _funded_solvency(c.get("sector", ""), flv.get("net_funded_debt_ebitda"), flv.get("interest_coverage"))
            g["funded_solvency"] = solv
            g["net_funded_debt_ebitda"] = flv.get("net_funded_debt_ebitda")
            if solv != "weak":
                c["lane"] = "a"
                lane_a.append(c)
                continue
        if _n(c.get("mcap")) >= fb["market_cap_usd"] and _n(c.get("price")) >= fb["price_min"] \
                and _adv(c) >= fb["adv_usd"]:
            c["lane"] = "b"
            lane_b.append(c)
    by_chain = {ch["id"]: {"a": 0, "b": 0} for ch in tax["chains"]}
    for c in lane_a + lane_b:
        for cid in c["chains_hint"]:
            by_chain[cid][c["lane"]] += 1
    funnel = {"screened": len(seen), "liquid": len(liquid), "lane_a": len(lane_a), "lane_b": len(lane_b)}
    print(f"lane gates: lane_a={len(lane_a)} (cash+EBITDA+solvency+floors) | "
          f"lane_b={len(lane_b)} (floors+runway-stamped, milestone gate downstream)")
    print(f"by_chain x lane: {by_chain}")
    (FR_DIR / "_candidates.json").write_text(
        json.dumps({"built_at": _dt.now().isoformat(), "taxonomy_version": tax.get("version"),
                    "funnel_partial": funnel, "by_chain": by_chain,
                    "candidates": lane_a + lane_b}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"FR UNIVERSE STAGE A+B OK: screened={len(seen)} liquid={len(liquid)} "
          f"lane_a={len(lane_a)} lane_b={len(lane_b)} -> {FR_DIR / '_candidates.json'}")
    print("Next (Phase 2): fr chain-map workflow + fr-map-merge (business_model, commodity_revenue_share).")
    return len(lane_a) + len(lane_b)


def fr_map():
    """FUTURE RESOURCES Stage C - emit the chunked Sonnet CHAIN-MAP workflow (spec Sec.2, monthly, Phase 2).
    Clone of the disruptor theme-map emitter (_dt_map.js): chunk _candidates.json <=20/agent into
    future_resources/_map_chunk_<i>.json and render future_resources/_fr_map.js (Sonnet seat). Two NEW
    required fields per symbol vs the disruptor pass - business_model (drives the royalty gate bypass +
    the developer-in-lane-A sanity check) and commodity_revenue_share (0-1, an LLM estimate feeding the
    deterministic fcf_torque formula). The PHYSICAL-ANCHOR rule is enforced HERE: each agent must state
    in one line the physical thing the company makes/moves/powers/instruments for its chain; no answer =>
    chain_fit_confidence=low regardless of industry (the anti-Visa gate). Run the Workflow, then fr-map-merge."""
    cand_f = FR_DIR / "_candidates.json"
    if not cand_f.exists():
        print("GUARD: no future_resources/_candidates.json - run fr-universe first. STOP")
        raise SystemExit(1)
    cd = json.load(open(cand_f, encoding="utf-8"))
    cands = [c for c in cd.get("candidates", []) if c.get("symbol")]
    if not cands:
        print("GUARD: _candidates.json has 0 candidates - STOP")
        raise SystemExit(1)
    FR_DIR.mkdir(exist_ok=True)
    (FR_DIR / "chain_map").mkdir(exist_ok=True)
    # slim per-symbol rows for the map agents (symbol/name/sector/industry/mcap + lane + gates)
    slim = [{"symbol": c["symbol"], "name": c.get("name", ""), "sector": c.get("sector", ""),
             "industry": c.get("industry", ""), "mcap": c.get("mcap"), "lane": c.get("lane", ""),
             "chains_hint": c.get("chains_hint", []), "gates": c.get("gates", {})} for c in cands]
    CH = 20
    chunks = [slim[i:i + CH] for i in range(0, len(slim), CH)]
    for i, ch in enumerate(chunks):
        (FR_DIR / f"_map_chunk_{i}.json").write_text(json.dumps(ch, ensure_ascii=False, indent=1), encoding="utf-8")
    n = len(chunks)
    # NB: apostrophe-free inside the JS single-quoted agent string (a stray ' breaks the generated JS).
    js = """export const meta = {
  name: 'future-resources-chain-map',
  description: 'Sonnet chain-mapping over the gated Future Resources candidates (Radar-style, chunked; physical-anchor enforced)',
  phases: [{ title: 'ChainMap', model: '__RADAR_MODEL__' }],
}
const N = __N__
phase('ChainMap')
await parallel(Array.from({ length: N }, (_, i) => () => agent(
  'You are the FUTURE RESOURCES CHAIN RADAR (chain-mapping + physical-anchor pass). Read backend/_opus_debate/future_resources_chains.json (the versioned chain taxonomy: ids, theses, value-chain layers, notes) and backend/_opus_debate/future_resources/_map_chunk_' + i + '.json (your candidate chunk: symbol/name/sector/industry/mcap + lane + Stage-B gates). For EACH symbol decide, skeptically:\\n' +
  '- physical_anchor: ONE line naming the PHYSICAL thing this company makes, moves, powers, or directly instruments for its chain (quantum hardware counts; a payments network never does). If you CANNOT name one, set chain_fit_confidence=low REGARDLESS of the industry or keyword hints (the anti-Visa rule; it binds hardest on the broad quantum and robotics filters).\\n' +
  '- chains: array of taxonomy ids this company GENUINELY rides (max 2; a name like UUUU legitimately carries uranium_fuel_cycle AND rare_earth_strategic; [] if none - an industry filter catches many non-chain names).\\n' +
  '- business_model: exactly one of producer | royalty_streamer | developer | equipment_services (royalty_streamer auto-passes the cash gates; a pre-FCF developer belongs in lane B, never lane A; equipment_services = the toll-taker selling into the chain).\\n' +
  '- commodity_revenue_share: a number 0-1 = the fraction of revenue exposed to the chain commodity (1.0 for a pure producer; a diversified miner like TECK gets your best estimate; an equipment/services or utility name is lower). This feeds a deterministic torque formula, so estimate it honestly.\\n' +
  '- value_chain_position: one line - which value-chain layer it occupies and what it sells.\\n' +
  '- true_competitors: 4-8 REAL competitor tickers (business-model comparables, in-universe or NOT - include foreign listings and private-adjacent public proxies).\\n' +
  '- chain_fit_confidence: high | medium | low (low = the FMP industry filter caught a name that is NOT really in this chain - a chemical company in the rare-earth screen, a generic hardware or software name in quantum, a non-chain royalty company, a legacy industrial). LOW-confidence names are DROPPED at merge, printed, never silent.\\n' +
  'Write (Write tool) VALID JSON to backend/_opus_debate/future_resources/_fr_' + i + '.json as {\"<SYM>\": {physical_anchor, chains, business_model, commodity_revenue_share, value_chain_position, true_competitors, chain_fit_confidence}, ...} covering EVERY symbol in your chunk. Reply exactly: DONE',
  { label: 'frmap:' + i, phase: 'ChainMap', model: '__RADAR_MODEL__' })))
return 'DONE'
"""
    js = js.replace("__N__", str(n)).replace("__RADAR_MODEL__", RADAR_MODEL)
    out = FR_DIR / "_fr_map.js"
    out.write_text(js, encoding="utf-8", newline="\n")
    print(f"FR CHAIN-MAP EMIT OK: {len(cands)} candidates -> {n} {RADAR_MODEL} map chunks")
    print(f"MAP_WORKFLOW={out.resolve()}")
    print("Next: run the Workflow, then: python backend/weekly_opus_refresh.py fr-map-merge")
    return n


def fr_map_merge():
    """FUTURE RESOURCES Stage C-merge (spec Sec.2 + Sec.1.3, monthly, Phase 2): merge the Sonnet chain-map
    shards, DROP chain_fit_confidence=low / chain-less / physical-anchor-less names (printed, never
    silent), explode per-symbol chain_map/<SYM>.json, apply the royalty_streamer Stage-B cash-gate
    bypass, and write future_resources/universe.json (built_at, taxonomy_version, funnel, by_chain x
    lane, members with gates blocks). GUARDS: a developer mapped into lane A is a printed mapping
    error; a chain with historically >=3 candidates that maps to 0 members STOPs (a systematic mapper
    failure, spec Sec.1.3). The pre-rank cut to the debated set happens LATER in fr-prep, never here
    (deterministic code never picks members, Do-NOT #2)."""
    import glob as _g
    from datetime import datetime as _dt
    tax = json.load(open(ROOT / "future_resources_chains.json", encoding="utf-8"))
    cand_f = FR_DIR / "_candidates.json"
    if not cand_f.exists():
        print("GUARD: no future_resources/_candidates.json - run fr-universe first. STOP")
        raise SystemExit(1)
    cd = json.load(open(cand_f, encoding="utf-8"))
    cands = {c["symbol"]: c for c in cd.get("candidates", []) if c.get("symbol")}
    fa = tax["floors"]["lane_a"]
    valid_chain_ids = {ch["id"] for ch in tax["chains"]}
    shards = sorted(_g.glob(str(FR_DIR / "_fr_*.json")))
    mapped = {}
    for f in shards:
        try:
            mapped.update(json.load(open(f, encoding="utf-8")))
        except Exception as e:
            print(f"WARN: shard {os.path.basename(f)} unreadable ({e})")
    if not mapped:
        print("GUARD: no chain-map shards (_fr_*.json) - run the _fr_map.js workflow first. STOP")
        raise SystemExit(1)
    # DROP low-confidence / chain-less / physical-anchor-less (printed, never silent - spec Sec.2)
    def _bad(m):
        conf = (m.get("chain_fit_confidence") or "").lower()
        chains = [c for c in (m.get("chains") or []) if c in valid_chain_ids]
        return conf == "low" or not chains or not (str(m.get("physical_anchor") or "").strip())
    low = sorted(s for s, m in mapped.items() if s in cands and _bad(m))
    keep = {s: m for s, m in mapped.items() if s in cands and s not in set(low)}
    print(f"fr-map-merge: {len(mapped)} mapped from {len(shards)} shards | "
          f"DROPPED low-confidence/chain-less/anchor-less ({len(low)}): {low}")
    # explode per-symbol chain_map/<SYM>.json
    for s, m in keep.items():
        chains = [c for c in (m.get("chains") or []) if c in valid_chain_ids][:2]
        (FR_DIR / "chain_map" / f"{s}.json").write_text(
            json.dumps({"symbol": s, **m, "chains": chains}, ensure_ascii=False, indent=1), encoding="utf-8")
    # -- build members: cand (lane/gates) + chain-map (chains/business_model/commodity_revenue_share/...) --
    def _n(v):
        return v if isinstance(v, (int, float)) else 0
    members, mapping_errors, royalty_flips = [], [], []
    for s in sorted(keep):
        m, c = keep[s], cands[s]
        g = c.get("gates", {})
        bm = (m.get("business_model") or "").strip().lower()
        lane = c.get("lane", "")
        chains = [ci for ci in (m.get("chains") or []) if ci in valid_chain_ids][:2]
        # royalty_streamer bypass (spec Sec.1.2): a streamer that fell to lane B on the FCF-light cash
        # gate flips to lane A if it clears the lane-A floors (royalty cos are structurally clean).
        royalty_bypass = False
        if bm == "royalty_streamer" and lane == "b" \
                and _n(c.get("mcap")) >= fa["market_cap_usd"] and _n(c.get("price")) >= fa["price_min"] \
                and _n(g.get("adv_usd")) >= fa["adv_usd"]:
            lane = "a"
            royalty_bypass = True
            royalty_flips.append(s)
        # GUARD: a developer mapped into lane A is a mapping error (a pre-FCF dev cannot be a producer);
        # print it loudly + flag it - the deterministic gates set the lane, so we surface, never silently move.
        mapping_error = bool(bm == "developer" and lane == "a")
        if mapping_error:
            mapping_errors.append(s)
        crs = m.get("commodity_revenue_share")
        try:
            crs = round(float(crs), 3) if crs is not None else None
        except (TypeError, ValueError):
            crs = None
        members.append({
            "symbol": s, "name": c.get("name", ""), "sector": c.get("sector", ""),
            "industry": c.get("industry", ""), "mcap": c.get("mcap"), "price": c.get("price"), "lane": lane,
            "chains": chains, "business_model": bm,
            "commodity_revenue_share": crs,
            "physical_anchor": (m.get("physical_anchor") or "").strip(),
            "value_chain_position": m.get("value_chain_position", ""),
            "true_competitors": m.get("true_competitors") or [],
            "chain_fit_confidence": (m.get("chain_fit_confidence") or "").lower(),
            "royalty_bypass": royalty_bypass, "mapping_error": mapping_error,
            "gates": g})
    if royalty_flips:
        print(f"royalty_streamer bypass: flipped lane B->A on cash-gate exempt streamers: {royalty_flips}")
    if mapping_errors:
        print(f"!!! MAPPING ERROR: developer(s) mapped into lane A (a pre-FCF dev is not a producer) - "
              f"surfaced, review the chain map: {mapping_errors}")
    # by_chain x lane counts + the zero-map STOP guard (spec Sec.1.3)
    by_chain = {ch["id"]: {"a": 0, "b": 0} for ch in tax["chains"]}
    for mm in members:
        for cid in mm["chains"]:
            if mm["lane"] in ("a", "b"):
                by_chain[cid][mm["lane"]] += 1
    pre_by_chain = cd.get("by_chain") or {}              # candidate counts BEFORE the map
    zero_stops = []
    for ch in tax["chains"]:
        cid = ch["id"]
        pre = (pre_by_chain.get(cid) or {})
        pre_total = _n(pre.get("a")) + _n(pre.get("b"))
        post_total = by_chain[cid]["a"] + by_chain[cid]["b"]
        if pre_total >= 3 and post_total == 0:
            zero_stops.append(f"{cid} ({pre_total} candidates -> 0 mapped)")
    n_a = sum(1 for mm in members if mm["lane"] == "a")
    n_b = sum(1 for mm in members if mm["lane"] == "b")
    funnel = {**(cd.get("funnel_partial") or {}), "mapped": len(members),
              "mapped_lane_a": n_a, "mapped_lane_b": n_b}
    print(f"FUNNEL: screened={funnel.get('screened')} liquid={funnel.get('liquid')} "
          f"gated_a={funnel.get('lane_a')} gated_b={funnel.get('lane_b')} mapped={len(members)} "
          f"(lane_a={n_a} lane_b={n_b})")
    print(f"by_chain x lane: {by_chain}")
    if zero_stops:
        print(f"GUARD (spec Sec.1.3): chain(s) with >=3 candidates mapped to 0 members {zero_stops} - a "
              f"systematic mapper failure. universe.json NOT written. STOP (do not reuse a prior month).")
        raise SystemExit(1)
    if n_a < 8:
        print(f"NOTE: only {n_a} lane-A members mapped - fr-prep will STOP if <25 mappable; a thin lane-A "
              f"is expected on the current small commodity cohorts, not a bug.")
    uni = {"built_at": _dt.now().isoformat(), "taxonomy_version": tax.get("version"),
           "funnel": funnel, "by_chain": by_chain, "members": members}
    (FR_DIR / "universe.json").write_text(json.dumps(uni, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"FR UNIVERSE OK: {len(members)} mapped members (lane_a={n_a} lane_b={n_b}) -> {FR_DIR / 'universe.json'}")
    print("Next (Phase 3): fr-prep (Lane A pre-rank + debate workflow), then fr-input / FR Director / fr-post.")
    return len(members)


# ═══════════════ FUTURE RESOURCES Phase 3 - Lane A debate / Director / post (spec Sec.5) ═══════════════
# Clone lineage: the disruptor prep/input/csv/publish recipe (deleted 2026-07-10, recovered from
# git history 48daee82^) with the FR deltas - isolated future_resources/ subtree, chain-map join,
# Sec.3 torque metrics in the bundle + grade input, the regime sidecar, and the typed valuation block
# (pipeline-v3 step 6b/7 schema) emitted from day one so _numeric_gate works on FR records.

def _fr_redebate_triggers(members):
    """Weekly re-debate triggers (disruptor Sec.3.1 clone over the FR subtree). A member RE-DEBATES iff:
    (a) no cached result; (b) cached result > 28d old; (c) earnings since (transcript newer than the
    result); (d) |price move| >= 15% vs the debate's stamped price; (e) close < published
    thesis_break_px; (f) new entrant. Everything else keeps its cached debate and is RE-GRADED by the
    Director. FIRST RUN (no cache): all members re-debate. Returns (redebate, cached, reason_by_sym)."""
    from datetime import datetime as _dt
    quotes = {}
    try:
        key = E.get_key("FMP_API_KEY")
        if key:
            syms = [m["symbol"] for m in members]
            for i in range(0, len(syms), 50):
                rows = requests.get("https://financialmodelingprep.com/stable/batch-quote",
                                    params={"symbols": ",".join(syms[i:i + 50]), "apikey": key}, timeout=25).json()
                for q in (rows if isinstance(rows, list) else []):
                    if q.get("symbol") and isinstance(q.get("price"), (int, float)):
                        quotes[q["symbol"]] = q["price"]
    except Exception:
        quotes = {}
    tb_px = {}
    apx_f = E.FRONTEND_DIR / "public" / "speculair_future_resources.json"
    if apx_f.exists():
        try:
            for p in json.load(open(apx_f, encoding="utf-8")).get("apex_basket", []):
                if isinstance(p, dict) and p.get("symbol") and isinstance(p.get("thesis_break_px"), (int, float)):
                    tb_px[p["symbol"]] = p["thesis_break_px"]
        except Exception:
            tb_px = {}
    redebate, cached, why = set(), set(), {}
    now = _dt.now()
    for m in members:
        sym = m["symbol"]
        rf = FR_RES / f"{sym}.json"
        if not rf.exists():
            redebate.add(sym); why[sym] = "no-cache"
            continue
        try:
            r = json.load(open(rf, encoding="utf-8"))
        except Exception:
            redebate.add(sym); why[sym] = "unreadable-cache"; continue
        # record's own debate date, NOT the file mtime: the numeric gate rewrites every record each
        # run, so the mtime age never passed 28d (2026-10-06 - CEG/AME/DOV sat on months-old records)
        age_days = _book_record_age_days(r, rf, now)
        if age_days > 28:
            redebate.add(sym); why[sym] = f">28d ({age_days}d)"; continue
        tx = FR_TXT / f"{sym}.txt"
        if tx.exists():
            try:
                if tx.stat().st_mtime > rf.stat().st_mtime + 1:
                    redebate.add(sym); why[sym] = "earnings-since"; continue
            except Exception:
                pass
        px_now = quotes.get(sym)
        px_then = r.get("live_price") or (r.get("valuation") or {}).get("live_price") or m.get("price")
        if isinstance(px_now, (int, float)) and isinstance(px_then, (int, float)) and px_then > 0:
            if abs(px_now / px_then - 1) >= 0.15:
                redebate.add(sym); why[sym] = f"|move|>=15% ({round((px_now/px_then-1)*100)}%)"; continue
        tb = tb_px.get(sym)
        if isinstance(tb, (int, float)) and isinstance(px_now, (int, float)) and px_now < tb:
            redebate.add(sym); why[sym] = f"close<{tb} (thesis_break)"; continue
        cached.add(sym)
    return redebate, cached, why


def fr_prep():
    """FUTURE RESOURCES Lane A prep/bundle (spec Sec.5, weekly - disruptor-prep clone over the isolated
    future_resources/ subtree). Steps: universe staleness self-gate (21d - how "monthly" fires) ->
    Lane A member selection + PRE-RANK cut (<=8/chain then <=40 global, held names protected; STOP if
    <25 mappable Lane A members - the pre-rank decides who gets DEBATED, never who gets PICKED,
    Do-NOT #2) -> Sec.3.1-style re-debate triggers -> selective self-clean -> per-member input bundles
    (signal_type="future_resources", metrics via E._build_debate_metrics + _fmp_segments + the Sec.3
    torque metrics + the chain-map row + the regime sidecar) -> transcripts via E.resolve_transcripts
    (no FMP -> ONLINE_SYMS) -> dump engine system prompts -> render _FR_WORKFLOW_TEMPLATE ->
    future_resources/_fr_debate.js (BATCH=8, typed valuation block emitted from day one).
    `--dry-logic` skips the network-heavy bundle/transcript/metric builds (cut+STOP+emission only)."""
    import shutil
    from datetime import datetime as _dt
    dry = "--dry-logic" in sys.argv
    E.load_api_keys()
    for d in (FR_INP, FR_TXT, FR_RES, FR_DOSS):
        d.mkdir(parents=True, exist_ok=True)

    # -- universe staleness self-gate (monthly rebuild fires through here) --
    uni_f = FR_DIR / "universe.json"
    if not uni_f.exists():
        print("FR UNIVERSE STALE - run fr-universe, the _fr_map.js workflow, then fr-map-merge first. STOP")
        sys.exit(1)
    uni = json.load(open(uni_f, encoding="utf-8"))
    try:
        built = _dt.fromisoformat(uni.get("built_at", ""))
        age = (_dt.now() - built).days
    except Exception:
        age = 999
    if age > 21:
        print("FR UNIVERSE STALE (>21d) - run fr-universe / fr-map / fr-map-merge first. STOP")
        sys.exit(1)

    # -- Lane A members + held-name union (the ONLY carry-over, Do-NOT #3) --
    lane_a = [m for m in uni.get("members", []) if m.get("symbol") and m.get("lane") == "a"]
    held = set()
    apx_f = E.FRONTEND_DIR / "public" / "speculair_future_resources.json"
    if apx_f.exists():
        try:
            held = {p.get("symbol") for p in json.load(open(apx_f, encoding="utf-8")).get("apex_basket", [])
                    if isinstance(p, dict) and p.get("symbol")}
        except Exception:
            held = set()
    for m in lane_a:
        m["held"] = m["symbol"] in held
    if len(lane_a) < 25:
        print(f"GUARD: only {len(lane_a)} mappable Lane A members (<25) - DEGRADED universe, STOP "
              f"(disruptor Stage-D precedent; do not debate a thin book, do not reuse a prior month)")
        sys.exit(1)

    # -- PRE-RANK cut: deterministic quality/torque ordering for the DEBATE BUDGET only (never
    #    membership): ebitda margin desc (cost-curve proxy), rev_yoy desc, funded leverage asc.
    #    <=8 per PRIMARY chain, then <=40 global; held names are never cut. --
    def _prerank(m):
        g = m.get("gates", {})
        rev, ebitda = g.get("ttm_revenue"), g.get("ttm_ebitda")
        em = (ebitda / rev) if isinstance(rev, (int, float)) and rev > 0 and isinstance(ebitda, (int, float)) else -9
        yy = g.get("rev_yoy") if isinstance(g.get("rev_yoy"), (int, float)) else -9
        nd = g.get("net_funded_debt_ebitda") if isinstance(g.get("net_funded_debt_ebitda"), (int, float)) else 99
        return (-em, -yy, nd)

    by_chain = {}
    for m in lane_a:
        cid = (m.get("chains") or ["_unmapped"])[0]
        by_chain.setdefault(cid, []).append(m)
    selected = {m["symbol"] for m in lane_a if m["held"]}          # held: protected from every cut
    for cid, ms in by_chain.items():
        for m in sorted(ms, key=_prerank)[:8]:
            selected.add(m["symbol"])
    if len(selected) > 40:
        ranked = sorted([m for m in lane_a if m["symbol"] in selected and not m["held"]], key=_prerank)
        keep_n = max(0, 40 - sum(1 for m in lane_a if m["held"]))
        selected = {m["symbol"] for m in ranked[:keep_n]} | {m["symbol"] for m in lane_a if m["held"]}
    members = [m for m in lane_a if m["symbol"] in selected]
    print(f"fr-prep pre-rank: {len(lane_a)} Lane A mapped -> {len(members)} debated "
          f"(<=8/chain, <=40 global, held protected: {sorted(held & selected) or 'none'})")

    # -- Sec.3.1 re-debate triggers (BEFORE the selective self-clean) --
    redebate, cached, why = _fr_redebate_triggers(members)
    redebate &= selected                                            # only budgeted names debate

    # -- selective self-clean: archive ONLY re-debated results, keep fresh cached ones --
    if FR_ARCH.exists():
        shutil.rmtree(FR_ARCH, ignore_errors=True)
    FR_ARCH.mkdir(parents=True, exist_ok=True)
    (FR_ARCH / "results").mkdir(exist_ok=True)
    (FR_ARCH / "dossiers").mkdir(exist_ok=True)
    for sym in sorted(redebate):
        for sub, ext in (("results", ".json"), ("dossiers", ".md")):
            src = FR_DIR / sub / f"{sym}{ext}"
            if src.exists():
                shutil.move(str(src), str(FR_ARCH / sub / f"{sym}{ext}"))
    print(f"selective self-clean: archived {len(redebate)} re-debate result(s), kept {len(cached & selected)} cached")

    if dry:
        fmp_syms, online_syms = [], sorted(redebate)
        print("DRY-LOGIC: bundle/transcript/torque-metric builds SKIPPED (all names emitted as online)")
    else:
        # -- Sec.3 torque metrics for the bundles (chain-map commodity_revenue_share already on members) --
        sys.path.insert(0, os.path.join(BK, "_opus_debate"))
        rm = {}
        try:
            import _resource_metrics as RM
            rm = RM.compute([m for m in members if m["symbol"] in redebate], offline=False)
        except Exception as _e:
            print(f"WARN: _resource_metrics compute failed ({_e}) - bundles ship without torque metrics")
        # -- bundles: per re-debated member, inputs/<SYM>.json. Scan firewall: scan_fin ONLY through
        #    E._SCAN_FIN_FIELDS (hit_prob/factor_scores excluded by design); off-scan members build
        #    scan_fin from the Stage-B gates (absent fields stay ABSENT, never zero-filled). --
        scan = gcs_io.gcs_read_json("scans/latest_global.json") or json.load(
            open("../frontend/public/latest_global.json", encoding="utf-8"))
        scan_by_sym = {s.get("symbol"): s for s in scan.get("stocks", []) if s.get("symbol")}
        regime_state = {}
        rs_f = FR_DIR / "regime_state.json"
        if rs_f.exists():
            try:
                regime_state = (json.load(open(rs_f, encoding="utf-8")) or {}).get("chains", {})
            except Exception:
                regime_state = {}
        fmp_syms, online_syms = [], []
        for m in sorted(members, key=lambda x: x["symbol"]):
            sym = m["symbol"]
            if sym not in redebate:
                continue                                    # cached & fresh - Director re-grades as-is
            sc = scan_by_sym.get(sym, {})
            g = m.get("gates", {})
            if sc:
                scan_fin = {k: sc.get(k) for k in E._SCAN_FIN_FIELDS if sc.get(k) is not None}
                bh = sc.get("buffett_history") or {}
                rows = bh.get("rows")
                if isinstance(rows, list) and rows:
                    scan_fin["history_rows"] = [{"year": r.get("year"), "revenue_mm": r.get("revenue_mm"),
                                                 "net_income_mm": r.get("net_income_mm"), "eps": r.get("eps")} for r in rows[-6:]]
                    if isinstance(bh.get("cagrs"), dict):
                        scan_fin["history_cagrs"] = bh["cagrs"]
            else:
                scan_fin = {}
                for src_k, dst_k in (("rev_yoy", "revenue_yoy"), ("ttm_revenue", "revenue_ttm"),
                                     ("net_funded_debt_ebitda", "net_debt")):
                    v = g.get(src_k)
                    if v is not None:
                        scan_fin[dst_k] = v
            cand = {"symbol": sym, "sector": (sc.get("sector") or m.get("sector", "")), "price": sc.get("price"),
                    "fair_value": sc.get("buffett_fair_value"), "mos": sc.get("margin_of_safety")}
            try:
                metrics = E._build_debate_metrics(financials=cand, scan_fin=scan_fin)
            except Exception:
                metrics = "No financial metrics available."
            metrics = (metrics or "") + _fmp_segments(sym)
            chain_regime = {cid: (regime_state.get(cid) or {}).get("state", "NEUTRAL")
                            for cid in (m.get("chains") or [])}
            (FR_INP / f"{sym}.json").write_text(json.dumps({
                "symbol": sym, "sector": (sc.get("sector") or m.get("sector", "")),
                "signal_type": "future_resources",
                "company": sc.get("name") or sc.get("companyName") or m.get("name", ""),
                "metrics_str": metrics, "dossier": "",
                "chains": m.get("chains", []), "business_model": m.get("business_model", ""),
                "physical_anchor": m.get("physical_anchor", ""),
                "commodity_revenue_share": m.get("commodity_revenue_share"),
                "chain_regime": chain_regime,
                "resource_metrics": rm.get(sym) or {},
                "gates": g}, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                tx = E.resolve_transcripts(sym)
                real = [t for t in tx.get("all_transcripts", []) if len(t.get("content", "")) > 1000]
            except Exception:
                real = []
            if real:
                real.sort(key=lambda t: t["date"])
                (FR_TXT / f"{sym}.txt").write_text(
                    "\n\n".join("=== " + t["date"] + " ===\n" + E._slice_transcript(t["content"]) for t in real[-5:]),
                    encoding="utf-8")
                fmp_syms.append(sym)
            else:
                online_syms.append(sym)

    # -- dump the engine system prompts into future_resources/ (idempotent; standalone run) --
    (FR_DIR / "interrogator_system.txt").write_text(E.INTERROGATOR_SYSTEM_PROMPT, encoding="utf-8")
    (FR_DIR / "architect_system.txt").write_text(E.ARCHITECT_SYSTEM_PROMPT, encoding="utf-8")
    (FR_DIR / "moderator_system.txt").write_text(E.MODERATOR_SYSTEM_PROMPT, encoding="utf-8")

    # -- render the workflow with __SYMS__/__ONLINE_SYMS__ baked in (the args-delivery workaround) --
    js = (_FR_WORKFLOW_TEMPLATE
          .replace("__SYMS__", json.dumps(fmp_syms))
          .replace("__ONLINE_SYMS__", json.dumps(online_syms))
          .replace("__DEBATE_MODEL__", DEBATE_MODEL))
    out = FR_DIR / "_fr_debate.js"
    out.write_text(js, encoding="utf-8", newline="\n")
    total = len(fmp_syms) + len(online_syms)
    print(f"FR PREP OK: {len(fmp_syms)} FMP + {len(online_syms)} online = {total} total "
          f"(re-debating {len(redebate)}, cached {len(cached & selected)})")
    if why:
        print(f"  re-debate reasons: {dict(sorted((k, v) for k, v in why.items() if k in selected))}")
    print(f"FR_WORKFLOW_SCRIPT={out.resolve()}")
    print("Next: run the Workflow, then: fr-numeric-gate --enforce, fr-input, [FR Director agent], "
          "fr-post, fr-csv, fr-publish")
    return total


def fr_input():
    """FUTURE RESOURCES grade-input builder (spec Sec.5/Sec.3.2, mirrors value_input()/disruptor_input()).
    One row per future_resources/results/<SYM>.json: universe/chain-map join (chains, business_model,
    physical_anchor, commodity_revenue_share) + the Sec.3 torque metrics (_resource_metrics, stamped
    deterministically) + chain_regime from the regime sidecar + gate tags (growth_capex_fcf_negative,
    funded_solvency, balance_sheet_stale) + the CRO sop_mos_pct + the forensic gate REUSED VERBATIM
    (iscore<=2 -> EXCLUDE; missing -> CAP fail-closed; DETERIORAT -> CAP). Writes fr_grade_input.json
    + fr_director_prompt.txt (FR_DIRECTOR_PROMPT + prior-run measured-correlation block + ledger)."""
    import glob
    E.load_api_keys()
    uni = {m["symbol"]: m for m in json.load(open(FR_DIR / "universe.json", encoding="utf-8")).get("members", [])}
    regime_state = {}
    rs_f = FR_DIR / "regime_state.json"
    if rs_f.exists():
        try:
            regime_state = (json.load(open(rs_f, encoding="utf-8")) or {}).get("chains", {})
        except Exception:
            regime_state = {}
    res_files = sorted(glob.glob(str(FR_RES / "*.json")))
    if not res_files:
        print("GUARD: no future_resources/results/ records - run fr-prep + the debate Workflow first. STOP")
        sys.exit(1)
    # Sec.3 torque metrics over the debated members (chain-map commodity_revenue_share already joined)
    sys.path.insert(0, os.path.join(BK, "_opus_debate"))
    deb_syms = [os.path.basename(f)[:-5] for f in res_files]
    rm = {}
    try:
        import _resource_metrics as RM
        rm = RM.compute([uni[s] for s in deb_syms if s in uni], offline=("--offline" in sys.argv))
    except Exception as _e:
        print(f"WARN: _resource_metrics compute failed ({_e}) - grade input ships without torque metrics")
    fl = _funded_leverage(deb_syms)
    out = []
    n_gate = n_gcf = n_stale = 0
    for f in res_files:
        try:
            r = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        sym = r.get("symbol") or os.path.basename(f)[:-5]
        u = uni.get(sym, {})
        g = u.get("gates", {})
        mt = rm.get(sym) or {}
        val = r.get("valuation") or {}
        price = r.get("live_price") or val.get("live_price") or u.get("price")
        # TYPED FIRST (2026-07-28) - same inversion as value_input carried: the prose parse was tried
        # BEFORE the arithmetic-gated typed number, so a mis-parsed sentence beat a correct field.
        sop_num = (val.get("base_fv_px") if isinstance(val.get("base_fv_px"), (int, float)) and val.get("base_fv_px") > 0
                   else _val_money(r.get("sop_fair_value"), symbol=sym, currency=val.get("price_currency")))
        sop_mos = round((sop_num - price) / price * 100, 1) if (sop_num and isinstance(price, (int, float)) and price > 0) else None
        iscore = r.get("interrogator_score")
        traj = (r.get("trajectory") or "").upper()
        # forensic gate REUSED VERBATIM from value_input (regime-independent credibility veto)
        if isinstance(iscore, (int, float)) and iscore <= 2:
            gate = "EXCLUDE"
        elif iscore is None:
            gate = "CAP"
            print(f"WARN: {sym} interrogator_score missing/unparseable -> gate=CAP (fail-closed)")
        elif "DETERIORAT" in traj:
            gate = "CAP"
        else:
            gate = ""
        if gate:
            n_gate += 1
        flv = fl.get(sym, {})
        ndE = flv.get("net_funded_debt_ebitda")
        icov = flv.get("interest_coverage")
        funded_solv = g.get("funded_solvency") or _funded_solvency(u.get("sector", ""), ndE, icov)
        gcf = bool(g.get("growth_capex_fcf_negative"))
        bss = g.get("balance_sheet_stale")
        n_gcf += int(gcf)
        n_stale += int(bool(bss))
        chains = u.get("chains") or []
        chain_regime = {cid: (regime_state.get(cid) or {}).get("state", "NEUTRAL") for cid in chains}
        _sev = {"HEADWIND": 2, "NEUTRAL": 1, "TAILWIND": 0}
        worst = max(chain_regime.values(), key=lambda s: _sev.get(s, 1)) if chain_regime else "NEUTRAL"
        row = {
            "symbol": sym, "sector": r.get("sector", "") or u.get("sector", ""),
            # universe / chain-map join
            "chains": chains, "business_model": u.get("business_model", ""),
            "physical_anchor": u.get("physical_anchor", ""),
            "value_chain_position": u.get("value_chain_position", ""),
            "true_competitors": u.get("true_competitors") or [],
            "commodity_revenue_share": u.get("commodity_revenue_share"),
            "royalty_bypass": bool(u.get("royalty_bypass")), "mapping_error": bool(u.get("mapping_error")),
            # Sec.3 deterministic metrics (torque set or non-commodity set, per taxonomy)
            "torque_metrics": mt.get("torque_metrics"),
            "ebitda_margin_ttm": mt.get("ebitda_margin_ttm"), "ebitda_margin_band": mt.get("ebitda_margin_band"),
            "fcf_torque_10pct": mt.get("fcf_torque_10pct"),
            "commodity_beta_2y": mt.get("commodity_beta_2y"), "beta_benchmark": mt.get("beta_benchmark"),
            "beta_is_proxy": mt.get("beta_is_proxy"),
            "gm_trajectory": mt.get("gm_trajectory") or r.get("gm_trajectory", ""),
            "rev_yoy": g.get("rev_yoy"), "fcf_margin": mt.get("fcf_margin"),
            # regime overlay (HEADWIND => Director size rule; worst-of for 2-chain names)
            "chain_regime": chain_regime, "chain_regime_worst": worst,
            # gate tags
            "growth_capex_fcf_negative": gcf, "balance_sheet_stale": bss,
            "ndebt_ebitda": mt.get("ndebt_ebitda") if mt.get("ndebt_ebitda") is not None else (
                round(ndE, 2) if isinstance(ndE, (int, float)) else None),
            "net_funded_debt_ebitda": round(ndE, 2) if isinstance(ndE, (int, float)) else g.get("net_funded_debt_ebitda"),
            "interest_coverage": round(icov, 1) if isinstance(icov, (int, float)) else None,
            "funded_solvency": funded_solv,
            # system of record: CRO fair value + debate forensics
            "sop_fair_value": r.get("sop_fair_value", ""), "sop_mos_pct": sop_mos,
            "price": price, "price_currency": r.get("price_currency") or val.get("price_currency"),
            "risk_reward": (r.get("risk_reward", "") or "")[:220],
            "debate_verdict": (r.get("verdict") or "").upper(), "debate_conviction": r.get("conviction"),
            "value_conviction": r.get("value_conviction"),
            "interrogator_score": iscore, "trajectory": r.get("trajectory", ""),
            "forensic_gate": gate,
            "numeric_gate": r.get("numeric_gate", ""),
            "numeric_gate_reasons": r.get("numeric_gate_reasons") or [],   # the FR rubric splits on the reason
            "record_as_of": str((r.get("valuation") or {}).get("as_of") or r.get("debated_at") or r.get("last_full_debate") or "")[:10],   # when the debate priced it
            "catalyst_status": r.get("catalyst_status", ""),
        }
        out.append(row)
    _asof = datetime.now().strftime("%Y-%m-%d")
    for x in out:
        x["as_of"] = _asof
    (FR_DIR / "fr_grade_input.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    # Director rotation ledger (best-effort; EMPTY on the maiden run - the prompt says so)
    try:
        write_director_ledger("fr", FR_DIR / "apex_basket_fr.json",
                              E.FRONTEND_DIR / "public" / "speculair_future_resources_tracking.json")
    except Exception as _e:
        print(f"WARN: fr ledger build failed ({_e})")
    prompt_txt = f"AS OF {_asof} - every metric row in fr_grade_input.json carries this date.\n\n" + FR_DIRECTOR_PROMPT
    pa = FR_DIR / "apex_basket_fr.json"                # feed-forward: prior MEASURED correlations
    if pa.exists():
        try:
            pc = json.load(open(pa, encoding="utf-8")).get("correlation") or {}
            if pc.get("avg_pairwise") is not None:
                fl_pairs = pc.get("flagged_pairs") or []
                lines = [f"  {p['a']}-{p['b']}: {p['corr']}" + (" [BREACH]" if p.get("breach") else "") for p in fl_pairs[:12]]
                prompt_txt += ("\n\nPRIOR-RUN MEASURED CORRELATIONS (2y weekly log returns; argue your commodity-factor "
                               f"stress AGAINST these real numbers, do not merely assert 'barely co-move'). "
                               f"avg pairwise={pc.get('avg_pairwise')}, max={pc.get('max_pair')}. Pairs >=0.6:\n"
                               + ("\n".join(lines) if lines else "  (none >=0.6 last run)"))
        except Exception:
            pass
    (FR_DIR / "fr_director_prompt.txt").write_text(prompt_txt, encoding="utf-8")
    from collections import Counter as _C
    fs = _C(x["funded_solvency"] for x in out)
    regs = _C(x["chain_regime_worst"] for x in out)
    print(f"fr_grade_input.json: {len(out)} names | forensic_gate={n_gate} growth_capex_fcf_negative={n_gcf} "
          f"balance_sheet_stale={n_stale}")
    print(f"  funded_solvency: {dict(fs)} | chain_regime_worst: {dict(regs)}")
    print(f"fr_director_prompt.txt written ({len(prompt_txt)} chars)")
    return len(out)


def fr_csv():
    """CSV of the FUTURE RESOURCES Lane A apex (apex_basket_fr.json) + memo - clone of value_csv()/
    disruptor_csv() over the future_resources/ subtree. Chain-flavored columns: chains/business_model/
    physical_anchor/cost_curve/contracting_reserve/capital_discipline + the Sec.3 metric fields +
    chain_regime; drops the value-only mos_agreement*/cro_only columns."""
    import csv
    apex = json.load(open(FR_DIR / "apex_basket_fr.json", encoding="utf-8"))
    picks = [p for p in apex.get("apex_basket", []) if isinstance(p, dict) and p.get("symbol")]
    chain_exp = apex.get("chain_exposure") or {}
    gin = {}
    if (FR_DIR / "fr_grade_input.json").exists():
        try:
            gin = {x["symbol"]: x for x in json.load(open(FR_DIR / "fr_grade_input.json", encoding="utf-8"))}
        except Exception:
            gin = {}
    cols = ["rank", "symbol", "sector", "fr_score", "chains", "business_model", "physical_anchor",
            "value_chain_position", "fr_thesis", "cost_curve", "contracting_reserve", "capital_discipline",
            "valuation_guard", "ebitda_margin_ttm", "ebitda_margin_band", "fcf_torque_10pct",
            "commodity_beta_2y", "beta_benchmark", "ndebt_ebitda", "interest_coverage", "funded_solvency",
            "growth_capex_fcf_negative", "torque_leverage_quadrant", "balance_sheet_stale",
            "chain_regime", "headwind_justification", "sop_mos_pct", "forensic_gate", "numeric_gate",
            "exposure_axes", "chain_exposure_pct", "size_units_effective", "weight_pct", "corr_flag",
            "entry_plan", "thesis_break_px", "bear_fv_px",
            "debate_verdict", "debate_conviction", "catalyst_status", "sop_fair_value", "sop_breakdown",
            "risk_reward", "true_competitors", "bull_thesis", "bear_thesis", "sop_bull", "sop_bear",
            "consensus_delta", "moderator_conclusion", "interrogator_score", "trajectory", "interrogator_dossier"]
    rows = []
    for rank, p in enumerate(sorted(picks, key=lambda x: -(x.get("fr_score") or 0)), 1):
        sym = p["symbol"]
        r = {}
        if (FR_RES / f"{sym}.json").exists():
            try:
                r = json.load(open(FR_RES / f"{sym}.json", encoding="utf-8"))
            except Exception:
                r = {}
        doss = ""
        if (FR_DOSS / f"{sym}.md").exists():
            doss = (FR_DOSS / f"{sym}.md").read_text(encoding="utf-8")
        g = gin.get(sym, {})
        prim_chain = (p.get("chains") or [None])[0] or ""
        band = p.get("ebitda_margin_band", g.get("ebitda_margin_band", ""))
        rows.append({
            "rank": rank, "symbol": sym, "sector": p.get("sector", ""),
            "fr_score": p.get("fr_score", ""),
            "chains": "; ".join(p.get("chains", [])) if isinstance(p.get("chains"), list) else (p.get("chains", "") or ""),
            "business_model": p.get("business_model", "") or g.get("business_model", ""),
            "physical_anchor": p.get("physical_anchor", "") or g.get("physical_anchor", ""),
            "value_chain_position": p.get("value_chain_position", "") or g.get("value_chain_position", ""),
            "fr_thesis": p.get("thesis", ""), "cost_curve": p.get("cost_curve", ""),
            "contracting_reserve": p.get("contracting_reserve", ""),
            "capital_discipline": p.get("capital_discipline", ""),
            "valuation_guard": p.get("valuation_guard", ""),
            "ebitda_margin_ttm": p.get("ebitda_margin_ttm", g.get("ebitda_margin_ttm", "")),
            "ebitda_margin_band": (band or {}).get("band", "") if isinstance(band, dict) else (band or ""),
            "fcf_torque_10pct": p.get("fcf_torque_10pct", g.get("fcf_torque_10pct", "")),
            "commodity_beta_2y": p.get("commodity_beta_2y", g.get("commodity_beta_2y", "")),
            "beta_benchmark": g.get("beta_benchmark", ""),
            "ndebt_ebitda": p.get("ndebt_ebitda", g.get("ndebt_ebitda", "")),
            "interest_coverage": p.get("interest_coverage", g.get("interest_coverage", "")),
            "funded_solvency": p.get("funded_solvency", g.get("funded_solvency", "")),
            "growth_capex_fcf_negative": p.get("growth_capex_fcf_negative", g.get("growth_capex_fcf_negative", "")),
            "torque_leverage_quadrant": p.get("torque_leverage_quadrant", ""),
            "balance_sheet_stale": g.get("balance_sheet_stale", ""),
            "chain_regime": json.dumps(p.get("chain_regime", g.get("chain_regime", "")), ensure_ascii=False)
                            if isinstance(p.get("chain_regime", g.get("chain_regime")), dict)
                            else (p.get("chain_regime", g.get("chain_regime", "")) or ""),
            "headwind_justification": p.get("headwind_justification", ""),
            "sop_mos_pct": p.get("sop_mos_pct", g.get("sop_mos_pct", "")),
            "forensic_gate": p.get("forensic_gate", g.get("forensic_gate", "")),
            "numeric_gate": g.get("numeric_gate", ""),
            "exposure_axes": "; ".join(p["exposure_axes"]) if isinstance(p.get("exposure_axes"), list) else (p.get("exposure_axes", "") or ""),
            "chain_exposure_pct": chain_exp.get(prim_chain, ""),
            "size_units_effective": p.get("size_units_effective", ""), "weight_pct": p.get("weight_pct", ""),
            "corr_flag": p.get("corr_flag", ""), "entry_plan": p.get("entry_plan", ""),
            "thesis_break_px": p.get("thesis_break_px", ""), "bear_fv_px": p.get("bear_fv_px", ""),
            "debate_verdict": r.get("verdict", ""), "debate_conviction": r.get("conviction", ""),
            "catalyst_status": r.get("catalyst_status", ""), "sop_fair_value": r.get("sop_fair_value", ""),
            "sop_breakdown": r.get("sop_breakdown", ""), "risk_reward": r.get("risk_reward", ""),
            "true_competitors": ", ".join(g.get("true_competitors", [])) if isinstance(g.get("true_competitors"), list) else "",
            "bull_thesis": r.get("bull_thesis", ""), "bear_thesis": r.get("bear_thesis", ""),
            "sop_bull": r.get("sop_bull", ""), "sop_bear": r.get("sop_bear", ""),
            "consensus_delta": r.get("consensus_delta", ""),
            "moderator_conclusion": r.get("moderator_conclusion", ""),
            "interrogator_score": r.get("interrogator_score", ""), "trajectory": r.get("trajectory", ""),
            "interrogator_dossier": doss,
        })
    out = FR_DIR / "speculair_fr_apex.csv"
    with open(out, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for row in rows:
            w.writerow(row)
    mm = apex.get("fr_memo", "")
    (FR_DIR / "speculair_fr_apex_memo.txt").write_text(
        mm if isinstance(mm, str) else json.dumps(mm, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"wrote {len(rows)} FR-apex rows x {len(cols)} cols -> {out}")
    print(f"fr_memo -> {FR_DIR / 'speculair_fr_apex_memo.txt'}")
    return len(rows)


# ════════════════════ MINING - commodity-macro dials + winner scoreboard (SPLIT_SPEC Sec.2) ════════════════════
def mining_macro_mode(push_gcs=False):
    """Build _opus_debate/mining/commodity_macro.json - the Tavi-Costa dial set + the per-chain
    winner scoreboard the /commodities page renders and the Mining Director cites.

    Runs BEFORE the Mining debates in the weekly routine so the Director cites fresh dials. The math
    lives in _opus_debate/mining_macro.py (injectable fetchers, unit-tested offline); this wrapper
    only supplies screener_v6.fmp, stages the payload for the frontend, and pushes to GCS.

    --gcs is NOT optional in the routine: the page fetches scans/commodity_macro.json GCS-first, so
    a run without it leaves the live object stale however fresh the local file is.

    Fail-open by construction: a total FMP outage still writes a payload (every scoreboard leg pays
    its neutral midpoint, so scores compress symmetrically and no chain is singled out) and this
    function still exits 0 - a degraded macro read must never block the Mining publish."""
    import subprocess
    # KEY ORDER IS LOAD-BEARING: screener_v6 binds FMP_KEY at import (screener_v6.py:70), so keys
    # must be in the environment BEFORE it is imported - the _fr_post.py precedent. And because
    # another mode in this process may already have imported it with an empty key, re-bind the
    # module attribute explicitly. Getting this wrong doesn't error, it silently produces a fully
    # degraded payload (every dial 'missing') that LOOKS like an FMP outage.
    E.load_api_keys()
    import screener_v6                                          # noqa: E402
    if not screener_v6.FMP_KEY:
        screener_v6.FMP_KEY = os.environ.get("FMP_API_KEY", "")
    if not screener_v6.FMP_KEY:
        print("WARN mining-macro: no FMP_API_KEY - every dial will read 'missing' and the "
              "scoreboard will compress to neutral. This is fail-open, not a live read.")
    sys.path.insert(0, str(ROOT))
    import mining_macro as MM
    payload = MM.run(screener_v6.fmp)
    PUB = E.FRONTEND_DIR / "public"
    PUB.mkdir(parents=True, exist_ok=True)
    staged = PUB / "commodity_macro.json"
    staged.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"staged {staged}")
    if push_gcs:
        try:
            r = subprocess.run(f'gcloud storage cp "{staged}" '
                               f'"gs://screener-signals-carbonbridge/scans/commodity_macro.json"',
                               shell=True, capture_output=True, text=True, timeout=120)
            print(f"  GCS push scans/commodity_macro.json: "
                  f"{'OK' if r.returncode == 0 else 'FAILED ' + (r.stderr or '')[-140:]}")
        except Exception as e:
            print(f"  GCS push scans/commodity_macro.json ERR: {e}")
    else:
        print("  (no --gcs: the page reads GCS first, so the LIVE dials stay stale until you push)")
    return len(payload.get("scoreboard") or [])


def fr_publish(push_gcs=False):
    """Stage the public Future Resources Lane A payload (frontend/public/speculair_future_resources.json)
    AND maintain the Lane A live-forward NAV (spec Sec.7, mirrors value_publish/disruptor_publish).
    CONTRACT: the picks array key is `apex_basket` and the embedded tracking key is `fr_tracking` -
    the pre-staged nightly _mark_speculair_nav() tuple reads exactly those. Lane A NAV state files
    (speculair_future_resources_tracking.json + _weighted) are NEVER blended with any other book or
    with Lane B (Do-NOT #1). Degraded-publish guards (Do-NOT #10): <6 picks, a chain-cap breach after
    post, or a failed GCS push after one retry => report and stop. --gcs pushes 3 files + readback."""
    import datetime as _dt
    PUB = E.FRONTEND_DIR / "public"
    apx = json.load(open(FR_DIR / "apex_basket_fr.json", encoding="utf-8"))
    # PUBLISH GATE (mirror of value_publish's): never publish an un-posted basket.
    if not apx.get("fr_post_applied") and "--force" not in sys.argv:
        print("GUARD fr publish gate: apex_basket_fr.json has NO fr_post_applied stamp - run fr-post "
              "first. Aborting (override: --force).")
        sys.exit(1)
    picks = [p for p in apx.get("apex_basket", []) if isinstance(p, dict) and p.get("symbol")]
    # Do-NOT #10: never publish degraded - a thin book is a report-and-stop, not a small payload.
    if len(picks) < 6:
        print(f"GUARD fr publish: only {len(picks)} Lane A picks (<6) - DEGRADED, report and stop "
              f"(no payload written, no NAV chained, other books unaffected).")
        sys.exit(1)
    # Do-NOT #10: chain-cap breach after post = stop. Re-derive per-chain weight AND name count from
    # the FINAL weights (a 2-chain name counts toward both); weight tolerance 0.5pp for rounding.
    # The count cap (<=3/chain) cannot be fixed deterministically without changing membership (P1),
    # so a count breach stops HERE - the Director slate must be fixed and re-posted.
    weights = apx.get("weights") or {}
    chain_w, chain_n = {}, {}
    for p in picks:
        for cid in (p.get("chains") or []):
            chain_w[cid] = chain_w.get(cid, 0.0) + (weights.get(p["symbol"], 0) * 100)
            chain_n[cid] = chain_n.get(cid, 0) + 1
    breaches = {cid: round(w, 2) for cid, w in chain_w.items() if w > 30.0 + 0.5}
    count_breaches = {cid: n for cid, n in chain_n.items() if n > 3}
    # EQUAL-WEIGHT REGIME (2026-11-10, Bruno: "relax the guard" - port of the mining/FDT carve-out
    # below): while _post_common.EQUAL_WEIGHT_BOOKS is on the published vector is 1/n, so a chain's
    # share is ONLY its seat count - 3 seats of 8 IS 37.5% on every conforming slate (a 2-chain name
    # such as PH counts toward both). That is arithmetic, not a sizing error, and every cap is
    # advisory under equal weighting (CLAUDE.md FORK 2/B). The weight bound stops the publish only
    # when the chain ALSO breaks the <=3-name rule or the book is genuinely size-weighted.
    _equal = any(str(p.get("weight_basis") or "") == "equal" for p in picks)
    if _equal:
        advisory = {cid: w for cid, w in breaches.items() if cid not in count_breaches}
        breaches = {cid: w for cid, w in breaches.items() if cid in count_breaches}
        for cid, w in sorted(advisory.items()):
            print(f"NOTE fr publish: chain:{cid} is {w}% of published weight ({chain_n.get(cid)} of "
                  f"{len(picks)} EQUAL seats, >30%) - arithmetic under equal weighting, within the "
                  f"<=3-name rule, NOT a publish stop. The weight bound binds again if "
                  f"EQUAL_WEIGHT_BOOKS is flipped off (a sizing change - score the cycle ledger first).")
    if breaches or count_breaches:
        print(f"GUARD fr publish: chain cap breach AFTER post - weight {breaches} (>30%) / count "
              f"{count_breaches} (>3 names) - report and stop; fix the Director slate / re-run fr-post "
              f"before publishing.")
        sys.exit(1)
    try:                                              # capture this run's Director decisions into the year ledger
        append_decision_history("fr", apx)
    except Exception as _e:
        print(f"WARN: fr decision-history capture failed ({_e})")
    track_in = [{**p, "conviction": p.get("fr_score", 0)} for p in picks]   # fr_score -> conviction log
    # PRICE-COVERAGE CHECK: off-scan members (most miners) price via the _current_prices FMP fallback
    scan = gcs_io.gcs_read_json("scans/latest_global.json") or {}
    scan_syms = {s.get("symbol") for s in scan.get("stocks", []) if s.get("symbol")}
    off_scan = [p["symbol"] for p in picks if p["symbol"] not in scan_syms]
    print(f"off-scan members (FMP-quote fallback will price them): {off_scan}")
    try:
        dt = E._update_apex_tracking(track_in, push_gcs=False,
                                     gcs_path="scans/speculair_future_resources_tracking.json",
                                     local_name="speculair_future_resources_tracking.json")
    except Exception as e:
        print(f"WARN: fr tracking failed ({e})")
        dt = {}
    dtw = {}
    if weights:
        try:
            dtw = E._update_apex_tracking(track_in, push_gcs=False, weights=weights,
                                          gcs_path="scans/speculair_future_resources_tracking_weighted.json",
                                          local_name="speculair_future_resources_tracking_weighted.json")
        except Exception as e:
            print(f"WARN: weighted fr tracking failed ({e})")
    pos = {}
    tp = PUB / "speculair_future_resources_tracking.json"
    if tp.exists():
        try:
            pos = json.load(open(tp, encoding="utf-8")).get("positions", {})
        except Exception:
            pos = {}
    for p in picks:                                   # attach entry for per-pick perf in the card
        pp = pos.get(p["symbol"], {})
        if pp:
            p["entry_price"] = pp.get("entry_price")
            p["entry_date"] = pp.get("entry_date")
    # honest pool-quality banner (spec Sec.7 text - Lane A NAV steps weekly, Lane B is a tracker)
    uni = {}
    if (FR_DIR / "universe.json").exists():
        try:
            uni = json.load(open(FR_DIR / "universe.json", encoding="utf-8"))
        except Exception:
            uni = {}
    taxonomy_version = uni.get("taxonomy_version") or apx.get("taxonomy_version") or "1.3"
    n_debated = None
    pool_stats = {}
    gp = FR_DIR / "fr_grade_input.json"
    if gp.exists():
        try:
            from collections import Counter as _C
            gin = json.load(open(gp, encoding="utf-8"))
            n_debated = len(gin)
            vc = _C((x.get("debate_verdict") or "?") for x in gin)
            regs = _C((x.get("chain_regime_worst") or "?") for x in gin)
            pool_stats = {
                "n_pool": len(gin), "verdict_counts": dict(vc), "chain_regime_counts": dict(regs),
                "taxonomy_version": taxonomy_version,
                "banner": ("Commodity-cyclical sleeve. Lane A NAV steps weekly until the nightly mark ships. "
                           "Lane B is an event tracker, not a NAV. US-listed names only - much developer "
                           "alpha lists on TSX/ASX and is out of scope. Never blended with any other book.")}
        except Exception:
            pool_stats = {}
    # XME/URA BENCHMARK LINE (disruptor SMH/QQQ precedent, benchmarks swapped to the chain betas):
    # anchors persist in a SIDECAR, measured from first-stamp forward - no back-fill. NOT the
    # tracking file: _update_apex_tracking rebuilds that file from a fresh state dict earlier in
    # THIS function, so an anchor stored there is wiped and re-stamped at today's prices on every
    # publish (benchmark pinned at ~0% forever). The book return comes from the RETURNED tracking
    # summary - the state file carries nav/positions/history but never since_inception_pct.
    bench = {}
    try:
        anch_f = FR_DIR / "_benchmark_anchors.json"
        _bpx = E._current_prices({"XME", "URA"})
        _anch = None
        if anch_f.exists():
            try:
                _anch = json.load(open(anch_f, encoding="utf-8"))
            except Exception:
                _anch = None
        if not _anch and _bpx.get("XME") and _bpx.get("URA"):
            _anch = {"XME": _bpx["XME"], "URA": _bpx["URA"], "date": _dt.date.today().isoformat()}
            anch_f.write_text(json.dumps(_anch, indent=2), encoding="utf-8")
            print(f"benchmark anchors stamped (measured from {_anch['date']} forward): XME {_anch['XME']} URA {_anch['URA']}")
        if _anch and _bpx.get("XME") and _bpx.get("URA"):
            _bret = 50 * (_bpx["XME"] / _anch["XME"] - 1) + 50 * (_bpx["URA"] / _anch["URA"] - 1)
            _book = dt.get("since_inception_pct")
            bench = {"blend": "50/50 XME+URA", "measured_from": _anch.get("date"),
                     "benchmark_return_pct": round(_bret, 2),
                     "active_return_pct": round(_book - _bret, 2) if isinstance(_book, (int, float)) else None}
            print(f"benchmark: 50/50 XME+URA {_bret:+.2f}% since {_anch.get('date')} | book "
                  f"{_book if _book is not None else '?'}% | ACTIVE {bench['active_return_pct']}%")
    except Exception as _e:
        print(f"WARN: benchmark line failed ({_e})")
    out = {"apex_basket": picks, "runner_ups": apx.get("runner_ups", []),
           "fr_memo": apx.get("fr_memo", ""),
           "fr_tracking": dt, "fr_tracking_weighted": dtw, "weights": weights,
           "stress_test": apx.get("stress_test"), "correlation": apx.get("correlation"),
           "exits": apx.get("exits"), "combined_caps": apx.get("combined_caps"),
           "chain_caps": apx.get("chain_caps"), "chain_exposure": apx.get("chain_exposure"),
           "pool_stats": pool_stats, "benchmark": bench,
           "generated_at": _dt.date.today().isoformat(),
           "engine": "opus-5.6-future-resources-lane-a-v1", "universe": n_debated,
           "taxonomy_version": taxonomy_version}
    (PUB / "speculair_future_resources.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"fr_publish: {len(picks)} apex + {len(out['runner_ups'])} runners | tracking nav={dt.get('nav')} "
          f"since={dt.get('since_inception_pct')}% open={dt.get('n_open')} closed={dt.get('n_closed')} inception={dt.get('inception_date')}")
    if push_gcs:
        import subprocess
        files = [(PUB / "speculair_future_resources.json", "scans/speculair_future_resources.json"),
                 (PUB / "speculair_future_resources_tracking.json", "scans/speculair_future_resources_tracking.json"),
                 (PUB / "speculair_future_resources_tracking_weighted.json", "scans/speculair_future_resources_tracking_weighted.json")]
        failed = []
        for localf, key in files:
            if not localf.exists():
                continue
            ok = False
            for attempt in (1, 2):                     # Do-NOT #10: one retry, then report and stop
                try:
                    r = subprocess.run(f'gcloud storage cp "{localf}" "gs://screener-signals-carbonbridge/{key}"',
                                       shell=True, capture_output=True, text=True, timeout=120)
                    ok = (r.returncode == 0)
                    print(f"  GCS push {key} (attempt {attempt}): {'OK' if ok else 'FAILED ' + (r.stderr or '')[-140:]}")
                except Exception as e:
                    print(f"  GCS push {key} (attempt {attempt}) ERR: {e}")
                if ok:
                    break
            if not ok:
                failed.append(key)
        if failed:
            print(f"GUARD fr publish: GCS push FAILED after one retry for {failed} - report and stop "
                  f"(the local payload is staged; other books unaffected).")
            sys.exit(1)
        # LIVE readback (the public URL can serve a stale cache right after a write)
        try:
            rb = subprocess.run('gcloud storage cat "gs://screener-signals-carbonbridge/scans/speculair_future_resources.json"',
                                shell=True, capture_output=True, text=True, timeout=120)
            if rb.returncode == 0:
                back = json.loads(rb.stdout)
                live_syms = [p.get("symbol") for p in back.get("apex_basket", []) if isinstance(p, dict)]
                print(f"  GCS LIVE readback: {len(live_syms)} apex symbols {live_syms}")
            else:
                print(f"  GCS LIVE readback FAILED: {(rb.stderr or '')[-140:]}")
        except Exception as e:
            print(f"  GCS LIVE readback ERR: {e}")
    return len(picks)


def fr_numeric_gate():
    """Run the shared numeric-integrity gate over the FR results subtree (the run() res_dir injection
    point - _numeric_gate.py itself is NOT edited). FR records carry the typed valuation block from
    day one, so --legacy is unnecessary but accepted. Flags passthrough: --dry-run/--enforce/--final/
    --offline/--symbol <SYM>."""
    sys.path.insert(0, os.path.join(BK, "_opus_debate"))
    import _numeric_gate as NG
    only = None
    if "--symbol" in sys.argv:
        try:
            only = sys.argv[sys.argv.index("--symbol") + 1]
        except IndexError:
            only = None
    dry = "--dry-run" in sys.argv
    enforce = "--enforce" in sys.argv
    if dry == enforce:
        print("fr-numeric-gate: pass exactly one of --dry-run (report only) or --enforce (stamp records).")
        sys.exit(1)
    NG.run(dry_run=dry, legacy=("--legacy" in sys.argv), only_symbol=only,
           offline=("--offline" in sys.argv), enforce=enforce, final=("--final" in sys.argv),
           res_dir=FR_RES)


# -- FR Lane A debate workflow template (disruptor-template clone; FR BRIEF; chain_map + Sec.3 metrics
#    in the bundle; typed valuation block [pipeline-v3 step 6b/7] emitted from day one so
#    _numeric_gate works on FR records; BATCH=8; NO in-workflow Director - fr-input builds the grade
#    input AFTER the debates, then ONE Director agent grades it; NO skeptic tier for Lane A (Sec.5)). --
_FR_WORKFLOW_TEMPLATE = r"""export const meta = {
  name: 'speculair-future-resources-weekly',
  description: 'Weekly Future Resources Lane A debate (producers/royalties/toll-takers; chain map already produced competitors). Director runs separately after fr-input.',
  phases: [{ title: 'Debate', model: '__DEBATE_MODEL__' }],
}
const DIR = 'backend/_opus_debate/future_resources'
const RES = DIR + '/results'
const SYMS = __SYMS__               // have a bundled FMP transcript (read local file)
const ONLINE_SYMS = __ONLINE_SYMS__ // no FMP transcript - agent fetches the latest one online

// -- PHASE 1 - DEBATE: Interrogator -> Architect (bull/bear + Sum-of-Parts) -> web verification -> CRO. --
// No Radar phase: the monthly chain map already produced true competitors. All names run as
// general-purpose agents so EVERY name (FMP + online) can web-verify its cost/contract facts.
function debatePrompt(sym, online) {
  const BRIEF = 'Read ' + DIR + '/chain_map/' + sym + '.json - this name has an assigned chain(s), business_model, physical anchor, value-chain position, commodity_revenue_share and true competitors. Its input bundle carries a resource_metrics block (deterministic cost-curve/torque proxies: ebitda_margin_ttm + cohort band, fcf_torque_10pct, commodity_beta_2y, ndebt_ebitda; or the non-commodity set gm_trajectory/rev_yoy/fcf_margin for robotics/quantum) and a chain_regime block (per-chain TAILWIND/NEUTRAL/HEADWIND from the regime sidecar). This is a RESOURCES LANE-A debate, not a catalyst debate: judge (1) COST-CURVE POSITION - the metrics are honest PROXIES; web-verify against company-reported AISC / unit-cost guidance where published, and SAY EXPLICITLY when the proxy and the company-reported figure disagree; (2) CONTRACTING and RESERVE LIFE - the contract book vs spot exposure, reserve/resource life with numbers, NAMED offtake counterparties (an MoU is not a contract); (3) CAPITAL DISCIPLINE - the sector besetting sin: capex history through the LAST cycle, buyback/dividend behavior at the top; (4) THE REGIME - read FUTURE_RESOURCES_REGIME.md (repo root) for this name chain section and apply the cycle read. A live catalyst is neither a plus nor a requirement (Lane B owns catalysts). TORQUE IS SYMMETRIC: the bear case MUST price the downside torque with the number (the same fcf_torque_10pct cuts both ways on a -10% move), not just assert commodity risk.'
  const step1 = online
    ? '1. Read ' + DIR + '/inputs/' + sym + '.json (fields metrics_str/sector/signal_type/company + chains/business_model/physical_anchor/commodity_revenue_share/chain_regime/resource_metrics/gates; metrics may include a SEGMENT REVENUE block). NO FMP transcript is bundled. FIRST try the paid FMP MCP tools via ToolSearch (keyword search e.g. "FMP earnings transcript", "FMP statements", "FMP news") for ' + sym + ' and its MOST RECENT earnings-call transcript and quarterly numbers; if FMP has nothing for this ticker, THEN use WebSearch + WebFetch to find the latest transcript / quarterly results / earnings release / management commentary / investor presentation (IR site, Tikr, Seeking Alpha, Investing.com, MarketScreener, plus the latest regulatory filing) - do NOT scrape press-release PDFs by shell. If genuinely nothing is findable, say so and reason from the fundamentals - never fabricate quotes or figures.\n'
    : '1. Read ' + DIR + '/inputs/' + sym + '.json (fields metrics_str/sector/signal_type + chains/business_model/physical_anchor/commodity_revenue_share/chain_regime/resource_metrics/gates; metrics may include a SEGMENT REVENUE block) and ' + DIR + '/transcripts/' + sym + '.txt.\n'
  return 'You run the COMPLETE multi-agent debate for ' + sym + ' as Claude Opus 5.6 - Interrogator, Architect, then CRO/Moderator - allocating REAL capital to a FUTURE RESOURCES Lane A name (profitable producer / royalty / equipment toll-taker in a physical value chain). Be skeptical and current-facts-driven; mining is where promoters live.\n' +
    step1 +
    '1b. LIVE PRICE (MANDATORY, BEFORE any valuation reasoning): if the metrics block does not state a current price, you MUST fetch the live quote via the FMP MCP tools (ToolSearch, keyword "FMP quote") and state the price + currency you are using. NEVER assume or infer where the stock trades - a fabricated price inverts the entire risk/reward. For dual-listed names state WHICH listing/currency your numbers are in.\n' +
    '2. INTERROGATOR: read ' + DIR + '/interrogator_system.txt; produce the full forensic dossier (8 sections + final "CREDIBILITY_SCORE: <1-5> | TRAJECTORY: <...>"); pay special attention to serial-diluter financing patterns, reserve-report inflation, and promoter language - the sector kill list. Write it to ' + DIR + '/dossiers/' + sym + '.md.\n' +
    '3. PEER COMPS: read ' + DIR + '/chain_map/' + sym + '.json (this name has assigned chain(s), value_chain_position and true_competitors) as the relative-value lever for the valuation below (skip if the file is absent).\n' +
    '4. ARCHITECT: read ' + DIR + '/architect_system.txt; produce bull_thesis and bear_thesis, AND a SUM-OF-PARTS valuation - value the business by its PARTS (segment SoP from the SEGMENT REVENUE block x peer multiples where present; else whole-company intrinsic via peer multiple / NAV where reserves support one), then apply overlays (net cash, announced asset-sales, streaming/royalty portfolios valued separately). The bear case MUST price the DOWNSIDE TORQUE with the number (a -10% commodity move through fcf_torque_10pct), not just assert commodity risk. Output sop_bull (favorable parts) and sop_bear (adverse parts, ASSUMING THE CHAIN REGIME TURNS AGAINST IT), each a per-share value + the parts breakdown.\n' +
    '5. COST/CONTRACT VERIFICATION (web, MANDATORY): identify the load-bearing cost-curve and contract facts (company-reported AISC or unit-cost guidance, contracted volumes and realized-price mechanics, reserve life, named offtakers) and verify their CURRENT status as of today - FIRST the paid FMP MCP tools via ToolSearch ("FMP statements", "FMP news", "FMP earnings transcript"), then WebSearch/WebFetch for what FMP lacks. Where the deterministic proxy metrics DISAGREE with company-reported figures, say so explicitly. Also emit catalyst_status = FIRED | ARB | PENDING_HARD | SOFT_EXTENDED | UNVERIFIABLE for the record (it must NOT drive the verdict - Lane B owns catalysts). Dated evidence; never fabricate - a spot price without a source does not appear.\n' +
    '6. CRO/MODERATOR: read ' + DIR + '/moderator_system.txt; ' + BRIEF + ' RECONCILE sop_bull/sop_bear into a base-case sop_fair_value (+ sop_breakdown) and risk_reward (downside-to-break vs upside-to-fair); judge the cost-curve position vs the verified figures; sanity-check the multiple against the chain_map true_competitors. Produce verdict (A/B/C), conviction (int 1-5), consensus_delta, valley_of_death, positioning_washout, forcing_function, moderator_conclusion. THEN, separately, value_conviction (int 1-5): the value case judged on valuation vs the SoP fair value + forensic quality ONLY. The two scores MUST be allowed to diverge.\n' +
    '6b. TYPED VALUATION BLOCK (MANDATORY - the numbers the pipeline checks and sizes on): distill your reconciliation into POINT NUMBERS per share, in the quote currency: bear_px (your adverse case - ONE number; your ranges stay in the prose), base_fv_px (base case), bull_px (favorable case), downside_floor_px (ONLY a structural floor - deal terms, net cash/share, tender; else null - a chart low or a dividend yield is NOT a floor), valuation_method ("sop"|"multiple"|"spread"|"recovery"), horizon_months (when the base case lands). ORDERING bear_px <= base_fv_px <= bull_px is REQUIRED. State LEVELS only: risk_reward ratios, expected-return %, and MoS % are COMPUTED BY THE PIPELINE from these numbers - any "N:1" or %-vs-% arithmetic you assert in prose will be overwritten by the computed values.\n' +
    '7. Write (Write tool) VALID, escaped JSON to ' + RES + '/' + sym + '.json with: symbol(="' + sym + '"), sector, signal_type(="future_resources"), chains(array, from chain_map), business_model, value_chain_position, live_price(number - the price you actually used), price_currency, valuation({live_price, price_currency, quote_listing(="' + sym + '"), bear_px, base_fv_px, bull_px, downside_floor_px, valuation_method, horizon_months, as_of(today YYYY-MM-DD)} - the step-6b numbers), cost_curve_verified(one line: proxy vs company-reported figure, agree/disagree), bull_thesis, bear_thesis, sop_bull, sop_bear, sop_fair_value, sop_breakdown, risk_reward, catalyst_status(EXACTLY one bare enum token: FIRED|ARB|PENDING_HARD|SOFT_EXTENDED|UNVERIFIABLE - NO prose), catalyst_status_note(the dated evidence prose), peer_comps_note, verdict, conviction, value_conviction(int), consensus_delta, valley_of_death, positioning_washout, forcing_function, moderator_conclusion, interrogator_score(int), trajectory, source(="' + (online ? 'opus_fr_online' : 'opus_fr_mod') + '"), transcript_source(="' + (online ? 'web' : 'fmp') + '").\n' +
    'Reply exactly: DONE'
}

const ALL = SYMS.map(s => ({ sym: s, online: false }))
  .concat(ONLINE_SYMS.map(s => ({ sym: s, online: true })))
log(`Future Resources Lane A debate over ${ALL.length} names (${SYMS.length} FMP + ${ONLINE_SYMS.length} online-fetch); Director runs separately after fr-input.`)
phase('Debate')
const BATCH = 8   // rate-limit safety: run 8 web-heavy agents at a time (429s).
for (let b = 0; b < ALL.length; b += BATCH) {
  log(`Debate batch ${Math.floor(b / BATCH) + 1}/${Math.ceil(ALL.length / BATCH)} (names ${b + 1}-${Math.min(b + BATCH, ALL.length)} of ${ALL.length})`)
  await parallel(ALL.slice(b, b + BATCH).map(it => () => agent(
    debatePrompt(it.sym, it.online),
    { label: 'fr:' + it.sym + (it.online ? '(web)' : ''), phase: 'Debate', agentType: 'general-purpose', model: '__DEBATE_MODEL__' })))
}
// NO in-workflow Director: the Director grades fr_grade_input.json, which `fr-input` builds from
// THESE debate results AFTER this workflow (sequence: Workflow -> fr-numeric-gate --enforce ->
// fr-input -> Director agent -> fr-post). NO skeptic tier for Lane A (spec Sec.5). Debate-only.
log('Future Resources debate complete (Director runs separately after fr-input).')
return 'DONE'
"""


# ═══════════════ MINING + FUTURE DISRUPTIVE TECH - the two-book (shared) pipeline ═══════════════
# FUTURE_RESOURCES_SPLIT_SPEC.md Sec.A/Sec.B (canon) + Sec.4 (pipeline v2). PURELY ADDITIVE: the fr_* block
# above is STILL LIVE (the FR book publishes weekly until its retirement PR), so nothing there is
# renamed, rewired or generalized in place - this is a CLONE of that machinery, parameterized by a
# BOOKS registry entry (`bk`), driving TWO independent books:
#   MINING - uranium_fuel_cycle / copper_mining / precious_metals / rare_earth_strategic /
#            diversified_miners; gets the Dalio + Tavi commodity macro layer (CITED-ONLY).
#   FDT    - electrification_grid / nuclear_smr / power_for_ai / robotics_automation / quantum;
#            NO commodity tilt anywhere (Sec.C.8) - its chains are torque_metrics:false stories.
# Books are never blended: separate subtrees, separate universes, separate NAVs, separate ledgers
# (Do-NOT #1). Every path/cap/stamp below is registry data - deterministic plumbing only; membership
# stays 100% Director-decided (Do-NOT #2).


# -- MINING Director rubric (SPLIT_SPEC Sec.6) - Opus seat, AGENT_VOICE-prefixed like the FR/value
#    Directors. Same four pillars and the same symmetric-torque law; re-scoped to the five mining
#    chains, plus the CITED-ONLY commodity macro layer that book_input() appends to the prompt file. --
MINING_DIRECTOR_PROMPT = AGENT_VOICE + """You are the MINING DIRECTOR (Claude Opus 5.6), allocating REAL capital to LANE A of the MINING book - profitable producers, royalty/streamers and physical fuel-cycle toll-takers across five commodity value chains (uranium fuel cycle, copper mining, precious metals, rare earths & strategic metals, diversified miners) - with the catalyst regime overlay FULLY REMOVED (a live catalyst is neither a plus nor a requirement; Lane B owns catalysts) and with VALUATION AS A GUARD, NOT THE SCORE DRIVER. Read backend/_opus_debate/mining/mining_grade_input.json - one row per debated name, every field pre-computed. ALSO read MINING_REGIME.md (repo root) if it exists - the per-chain cycle read; each row's `chain_regime` carries the machine-readable verdict per chain it rides, and is authoritative when the doc is absent or older than the sidecar.

SYSTEM OF RECORD (decisive - read FIRST). The multi-agent DEBATE already ran on each name. When the debate conflicts with the raw screen factors, THE DEBATE WINS:
  - `forensic_gate`: "EXCLUDE" => INELIGIBLE (interrogator credibility<=2 - mining is where promoters live; this gate is worth more here than in any other book). "CAP" => fr_score capped at ~50 (DETERIORATING trajectory: credible but worsening). A great cost-curve story NEVER overrides the forensic gate.
  - `sop_mos_pct` (the CRO's reconciled fair value vs price) is a GUARD input (pillar 4), not a ranking input: a deeply negative sop_mos_pct is a SIZE-CAP or VETO signal; a positive one is NOT extra score. Abnormal cheapness on a producer usually means the market is pricing the cost curve or the commodity leg against it - investigate, never bank it.
  - `physical_anchor` (from the chain map): every pick must have one - a name whose anchor line is empty or hand-wavy is a mapping error, not a seat (the anti-Visa rule, Do-NOT #11).
  - `business_model`: producer | royalty_streamer | developer | equipment_services | utility. royalty_streamer is legal ONLY in this book; an equipment_services or utility name in a mining chain is a split-rule failure that should already have been dropped at map-merge - if one reaches you, say so and do NOT seat it.

TORQUE IS SYMMETRIC (Do-NOT #7, enforced): `fcf_torque_10pct` is the % EBITDA swing per +/-10% commodity move - it cuts BOTH ways. Every seat whose thesis cites torque MUST carry the DOWNSIDE number in the same line (in `cost_curve` and in the memo's per-seat downside-torque list). A memo citing upside torque without the downside number is NON-CONFORMING: the run is rejected and re-run.

COMMODITY MACRO LAYER (CITED-ONLY). At the END of this prompt file sits ONE block headed `COMMODITY MACRO (CITED-ONLY)`: the Dalio debt-cycle/quadrant playbook rendered by backend/_opus_debate/_commodity_tilt.py plus, when it exists, the per-chain winner scoreboard from backend/_opus_debate/mining/commodity_macro.json. You MAY cite it in `entry_posture` (e.g. tightening a wait_for_weakness on a macro-rich commodity), in horizon language, in `phase_fit`, and in the memo's color. You MUST NOT move `fr_score`, `size_units`, or MEMBERSHIP on it: a macro citation is NOT a valid `decision_rationale` for ADD/DROP/KEEP, NOT a valid `headwind_justification`, and NOT a valid delta_justification for any conviction move (the `_regime_post._dated_fact_outside_phase` principle - name-specific DATED facts only; the post layer WARNs on violations). Macro reaches this book ONLY through your `risk_stance`, the entry-discount floor, the horizon stretch, and `phase_fit` judgement - the FORK-2/B wiring. If the block says the macro layer is DEGRADED or UNAVAILABLE, proceed on `chain_regime` alone and say so in the memo; a data gap NEVER tightens the book.

RUBRIC - four pillars ~25 pts each, applied ONLY to names that clear the gates:
1. COST-CURVE POSITION & TORQUE QUALITY - `ebitda_margin_ttm` + `ebitda_margin_band` (percentile within the chain cohort = the cost-curve-position proxy: highest margin at the same commodity price ~ lowest cost quartile), `fcf_torque_10pct` (SYMMETRIC - score torque QUALITY: torque from a low-cost position is compounding leverage, torque from a marginal high-cost position is a coin flip), `commodity_beta_2y` (the empirical cross-check: a "producer" with beta ~ 0 is hedged or mislabeled - reconcile before crediting torque; `beta_is_proxy`=true means an ETF regression, read it softer). The metrics are HONEST PROXIES (no AISC endpoint exists) - where the debate web-verified company-reported AISC/cost guidance and it DISAGREES with the proxy, the debate said so: trust the primary source and note it. A diversified_miners seat scores this pillar on the MIX (its `commodity_revenue_share` is the chain map's estimate of the dominant commodity, never 1.0 by default) - say which commodity is actually driving the torque number you cite.
2. CONTRACTING CYCLE & RESERVE LIFE - from the debate: the contract book vs spot exposure (contracted volumes, realized-price mechanics), reserve/resource life with numbers, offtake counterparties (named, signed - an MoU is not a contract). Cross-read `chain_regime`: uranium term-contracting is the canonical cycle tell; a producer selling spot into a HEADWIND chain owns the downside torque with no cushion. For royalty/streaming seats the equivalent read is the ROYALTY BOOK: number of paying assets, operator quality, and whether growth needs capex (it should not).
3. CAPITAL DISCIPLINE & BALANCE SHEET - the sector's besetting sin: capex history through the LAST cycle (did they build at the top?), buyback/dividend behavior at the top, `funded_solvency` (funded-debt basis; != weak is a hard gate) + `ndebt_ebitda` + `interest_coverage`. `growth_capex_fcf_negative`=true names (OCF-positive, FCF-negative mid-build) required the debate to verify the sustaining-vs-growth capex split - if it did not, treat the build as suspect.
4. GROWTH-ADJUSTED VALUATION GUARD - a GUARD, not a ranking pillar: full marks by default, DEDUCTIONS for danger. `sop_mos_pct` <= -40% => the CRO himself cannot get near the price: VETO or size_units <= 0.5 with explicit justification. `peak_flag`/`freshness_stale` on a commodity producer = the earnings sit on a price spike: normalize before crediting ANY cheapness (a low multiple on peak commodity earnings is the classic resources value trap). The guard can VETO or CAP; it must NEVER be the reason a name ranks above another that passed clean.

HARD CONSTRAINTS (the deterministic post layer re-checks every one - your numbers must agree):
  - EXACTLY 8 apex picks, ~5 runner_ups.
  - CHAIN CAPS: <=3 names per chain AND <=30% of basket weight per chain (by size_units share). A 2-chain name (TECK-class: copper_mining + diversified_miners) counts toward BOTH chains. State per-chain weights in chain_exposure. NOTE ON SIZING REALITY: this book currently PUBLISHES EQUAL-WEIGHTED, so your size_units do not move the published weight - a chain's published share is simply its seat count (3 of 8 = 37.5%). Your size_units are still recorded and audited (they are the evidence that decides whether equal weighting is ever flipped off), and every cap you state must still carry its number. What this means concretely: the <=3-NAMES cap is the constraint that actually binds the published book, so if you want a chain under 30% of what gets published, seat FEWER NAMES in it - sizing one down will not do it.
  - `growth_capex_fcf_negative` => size_units <= 0.75 (the post clamps it deterministically).
  - HEADWIND chain (`chain_regime`) => size_units <= 0.5 OR a written `headwind_justification` naming the name-specific insulation (a contracted book, a bottom-quartile cost position bounding the downside). The post clamps any un-justified breach. A macro/tilt citation is NOT such a justification.
  - TORQUE x LEVERAGE QUADRANT: `fcf_torque_10pct` >= 0.5 AND `ndebt_ebitda` >= 2.5 is the blow-up quadrant => mandatory size_units <= 0.75, and if >=2 quadrant names sit in the basket, a combined_caps entry covering them (axis "torque-x-leverage").
  - Every pick clears forensic_gate, funded_solvency != weak, and carries a physical anchor.

COMMODITY-FACTOR STRESS (run over the final 8 BEFORE sizing): decompose EVERY run on the shared GLOBAL GROWTH + CHINA DEMAND axis - copper, rare earths, diversified miners and the industrial legs all ride it; a China demand shock or a global-growth downgrade hits them at once - then the chain-specific axes: uranium = ONE utility contracting cycle; rare_earth_strategic = ONE export-control/policy regime; and the GOLD / REAL-RATE axis across every precious_metals seat (producers AND royalties de-rate together on a real-rate move - two gold names are ONE bet, and the streamers are not a diversifier of it). FLAG every axis carrying >=2 names. For each: EITHER (i) DIVERSIFY - swap the lower-scoring leg for the best orthogonal eligible runner-up that does NOT re-cluster, OR (ii) keep both ONLY with an explicit combined-size cap + written justification. Every keep-with-cap MUST appear in `combined_caps` as NUMBERS (not prose): combined_caps:[{names:[...], max_units(float), axis(str)}]. NOTE the gold seam: gold's own price momentum is NOT a scored input anywhere in this system (the momentum-loop guard) - you may describe the monetary regime, you may not rank a seat because gold went up.

ROTATION DISCIPLINE: FIRST read backend/_opus_debate/_director_ledger_mining.txt (your currently-HELD names + every name you DROPPED this year; EMPTY on the maiden run - then every pick is an ADD and you say so; this book starts a FRESH live-forward NAV, it inherits NOTHING from the retired Future Resources book). KEEP a held name UNLESS its thesis is BROKEN (price through thesis_break_px, a forensic/solvency flip, a cost-curve position lost, a chain tripwire breached) OR you have a STRICTLY-BETTER orthogonal name for that seat - say which. RE-ADD only on a DOCUMENTED THESIS CHANGE since the drop.

OUTPUT - Write VALID JSON to backend/_opus_debate/mining/apex_basket_mining.json = {apex_basket:[{symbol, sector, chains(all taxonomy ids), chain(the PRIMARY chain id - the scoreboard/tilt join key), commodity_family(one of uranium_fuel_cycle|copper_mining|precious_metals|rare_earth_strategic|diversified_miners - MUST equal `chain`), business_model, value_chain_position, physical_anchor(one line, from the chain map), fr_score(0-100 - the field name is deliberately unchanged so the book renders on the existing card), thesis(one sentence), cost_curve(one line WITH numbers: margin/band + the SYMMETRIC torque read including the downside number), contracting_reserve(one line: contract book + reserve life, or the royalty book for a streamer), capital_discipline(one line: last-cycle capex behavior + balance sheet), valuation_guard(one line, e.g. "sop_mos +18% - guard passes" or "sop_mos -45% - capped 0.5"), ebitda_margin_ttm, fcf_torque_10pct, commodity_beta_2y, ndebt_ebitda, interest_coverage, funded_solvency, sop_mos_pct, chain_regime(the sidecar verdict(s) this name rides, e.g. {"uranium_fuel_cycle":"TAILWIND"}), regime_fit(one line: how this seat sits vs its chain regime read), phase_fit(one line: how this seat sits vs the debt-cycle phase + quadrant in the macro block - judgement only, never a sizing input), headwind_justification("" unless a HEADWIND-chain seat is sized > 0.5 - then the written name-specific insulation), growth_capex_fcf_negative(bool), torque_leverage_quadrant(bool), exposure_axes(list of the shared axes this name carries - include "global-growth-china-demand" and "gold-real-rate" wherever carried), size_units(float 0.1-1.5: 1.0=full unit; every capped name carries its clamped number HERE), thesis_break_px(number: the price at which the thesis is BROKEN - below it the name exits at the next review), bear_fv_px(number: your adverse-case per-share value assuming the chain regime turns against it - used for the market stress test), entry_posture(one of "enter_now_carry" | "scale_in" | "on_confirmation: <event>" | "wait_for_weakness"), wheel({suits:true, csp_strike(=thesis_break_px), cc_strike(the fair-value target), tenor_days(~30-45), rationale(one sentence)} | {suits:false} - usually false for a torque name whose upside you do not want to cap), forensic_gate, decision("KEEP"|"ADD"|"RE-ADD" vs the ledger), decision_rationale(one sentence - name-specific dated facts, never a macro citation), whats_changed(REQUIRED non-empty ONLY for RE-ADD; else "")}], runner_ups:[...~5], combined_caps:[{names:[...], max_units(float), axis(str)}], chain_exposure:{<chain_id>: weight_pct}, risk_stance(one of "risk_on"|"neutral"|"cautious"|"risk_off" - YOUR posture this run, informed by the macro block), debt_cycle_phase(the phase quoted in the macro block, or "UNKNOWN"), regime_quadrant(the growth x inflation quadrant quoted there, or "UNKNOWN"), expected_horizon_months(int - the book's central holding horizon; stretch it toward 18-24 in DISCIPLINE/FORCING and say why), mining_memo}.
The mining_memo MUST: (a) state the rubric weighting and that valuation acted only as a guard; (b) LIST the names EXCLUDED or CAPPED by the forensic gate, the solvency gate, the valuation guard, and the HEADWIND rule - one-line reason each; (c) a PER-SEAT DOWNSIDE TORQUE list: one line per seat citing torque, with the DOWNSIDE number (a memo missing this list is non-conforming - reject and re-run, Do-NOT #7); (d) a commodity_factor_stress section naming EACH >=2-name axis (ALWAYS including the global-growth + China-demand decomposition AND the gold/real-rate axis, even if each carries <=1 name - say so) and EXACTLY how each was resolved (diversified -> which swap; or kept-with-cap -> the combined_caps numbers); (e) the name-by-name RISE/FALL vs the prior mining apex (read the existing backend/_opus_debate/mining/apex_basket_mining.json for the prior slate BEFORE you overwrite it; on the maiden run state that there is no prior); (f) a ROTATION subsection reconciling to backend/_opus_debate/_director_ledger_mining.txt - one line per KEEP/ADD/RE-ADD; (g) a BEAR REBUTTAL subsection: ONE sentence per apex seat stating the STRONGEST reason that pick is wrong, written BEFORE final sizing; (h) a MACRO subsection: what the cited macro block changed about your stance/entries/horizon and - explicitly - what it did NOT change (membership, conviction, sizing). Reply exactly: DONE"""


# -- FUTURE DISRUPTIVE TECH Director rubric (SPLIT_SPEC Sec.6) - the same rubric SHAPE as the mining
#    seat with the commodity machinery removed: these five chains are torque_metrics:false story/
#    equipment cohorts, so pillar 1 reads gm_trajectory/backlog, not a pretended torque, and there is
#    NO commodity macro/tilt layer anywhere in this prompt (canon Sec.C.8). --
FDT_DIRECTOR_PROMPT = AGENT_VOICE + """You are the FUTURE DISRUPTIVE TECH DIRECTOR (Claude Opus 5.6), allocating REAL capital to LANE A of the FDT book - profitable equipment makers, toll-takers and power operators across five machine/power value chains (electrification & grid, nuclear & SMR supply chain, power for AI, robotics & automation, quantum) - with the catalyst regime overlay FULLY REMOVED (a live catalyst is neither a plus nor a requirement; Lane B owns catalysts) and with VALUATION AS A GUARD, NOT THE SCORE DRIVER. Read backend/_opus_debate/fdt/fdt_grade_input.json - one row per debated name, every field pre-computed. ALSO read FDT_REGIME.md (repo root) if it exists - the per-chain cycle read; each row's `chain_regime` carries the machine-readable verdict per chain it rides, and is authoritative when the doc is absent or older than the sidecar.

SYSTEM OF RECORD (decisive - read FIRST). The multi-agent DEBATE already ran on each name. When the debate conflicts with the raw screen factors, THE DEBATE WINS:
  - `forensic_gate`: "EXCLUDE" => INELIGIBLE (interrogator credibility<=2 - pre-revenue power and quantum cohorts are where promoters live; this gate binds hard here). "CAP" => fr_score capped at ~50 (DETERIORATING trajectory: credible but worsening). A great order-book story NEVER overrides the forensic gate.
  - `sop_mos_pct` (the CRO's reconciled fair value vs price) is a GUARD input (pillar 4), not a ranking input: a deeply negative sop_mos_pct is a SIZE-CAP or VETO signal; a positive one is NOT extra score. In these chains the usual reading of abnormal cheapness is a backlog the market does not believe - investigate, never bank it.
  - `physical_anchor` (from the chain map): every pick must have one - the physical thing it makes, moves, powers or instruments. A name whose anchor line is empty or hand-wavy is a mapping error, not a seat (the anti-Visa rule, Do-NOT #11).
  - `business_model`: producer | royalty_streamer | developer | equipment_services | utility. A producer or royalty_streamer has NO place in this book (that is the Mining book's business) - if one reaches you it is a split-rule failure that should already have been dropped at map-merge: say so and do NOT seat it.

NO COMMODITY TILT IN THIS BOOK (deliberate, SPLIT_SPEC Sec.C.8). There is no Dalio commodity playbook, no winner scoreboard and no spot-price layer in this prompt: these chains have no output commodity to be levered to, so a torque number or a commodity tilt here would be fabricated precision. Where a commodity appears it is an INPUT COST (copper into grid equipment, Henry Hub into IPP spark spreads) - a rising input cost is a MARGIN HEADWIND, never a revenue tailwind, and any seat whose thesis inverts that is wrong. Your macro read is `chain_regime` plus the industrial/rate axes in the stress section below.

RUBRIC - four pillars ~25 pts each, applied ONLY to names that clear the gates:
1. PRICING POWER & MARGIN TRAJECTORY (this REPLACES the commodity cost-curve pillar; these chains carry `torque_metrics`=false, so there is no fcf_torque_10pct to score and you must not invent one) - `gm_trajectory` is the pricing-power lie detector: EXPANDING gross margin on GROWING revenue = real pricing power in a supply-constrained niche; COMPRESSING margin on growing revenue = commoditization being paid for with volume. Read it with `rev_yoy` (is the growth real or a comp artifact?), `fcf_margin` (does the growth convert to cash?) and `ebitda_margin_ttm` + `ebitda_margin_band` (the cohort percentile - a top-band equipment maker is the toll-taker; a bottom-band one is the price-taker). EXCEPTION: a `power_for_ai` seat whose row DOES carry a computed torque/NG read (IPP spark-spread mechanics) may score it - cite the number and, per the symmetric rule, its downside.
2. BACKLOG & MILESTONE QUALITY (this REPLACES contracting/reserve life - there are no reserves here) - from the debate: order book / backlog vs annual revenue and its BOOK-TO-BILL direction, contract structure (firm orders vs framework agreements vs an MoU - an MoU is not a contract), NAMED customers and concentration, and the chain-specific dateline: utility/hyperscaler capex exposure and transformer/switchgear lead times (electrification_grid), NRC/COL and first-concrete dates (nuclear_smr), signed PPAs and interconnection queue position (power_for_ai), named production deployments rather than pilots (robotics_automation), funded government/enterprise awards and error-correction milestones with dates (quantum). Undated backlog language scores ZERO on this pillar.
3. CAPITAL DISCIPLINE & BALANCE SHEET - capex history through the LAST cycle (did they build capacity at the top?), buyback/dividend behavior at the top, `funded_solvency` (funded-debt basis; != weak is a hard gate) + `ndebt_ebitda` + `interest_coverage`. `growth_capex_fcf_negative`=true names (OCF-positive, FCF-negative mid-build - the IPP/fab-build profile) required the debate to verify the sustaining-vs-growth capex split; if it did not, treat the build as suspect.
4. GROWTH-ADJUSTED VALUATION GUARD - a GUARD, not a ranking pillar: full marks by default, DEDUCTIONS for danger. `sop_mos_pct` <= -40% => the CRO himself cannot get near the price: VETO or size_units <= 0.5 with explicit justification. `peak_flag`/`freshness_stale` = the earnings sit on a spike (an order pull-forward, a one-off award): normalize before crediting ANY cheapness. The guard can VETO or CAP; it must NEVER be the reason a name ranks above another that passed clean.

HARD CONSTRAINTS (the deterministic post layer re-checks every one - your numbers must agree):
  - EXACTLY 8 apex picks, ~5 runner_ups.
  - CHAIN CAPS: <=3 names per chain AND <=30% of basket weight per chain (by size_units share). A 2-chain name (a PWR-class EPC carrying power_for_ai + electrification_grid) counts toward BOTH chains. State per-chain weights in chain_exposure. NOTE ON SIZING REALITY: this book currently PUBLISHES EQUAL-WEIGHTED, so your size_units do not move the published weight - a chain's published share is simply its seat count (3 of 8 = 37.5%). Your size_units are still recorded and audited (they are the evidence that decides whether equal weighting is ever flipped off), and every cap you state must still carry its number. What this means concretely: the <=3-NAMES cap is the constraint that actually binds the published book, so if you want a chain under 30% of what gets published, seat FEWER NAMES in it - sizing one down will not do it.
  - `growth_capex_fcf_negative` => size_units <= 0.75 (the post clamps it deterministically).
  - HEADWIND chain (`chain_regime`) => size_units <= 0.5 OR a written `headwind_justification` naming the name-specific insulation (a booked multi-year backlog, a regulated return, a sole-source qualification). The post clamps any un-justified breach.
  - Every pick clears forensic_gate, funded_solvency != weak, and carries a physical anchor.
  - THIN CHAINS ARE EXPECTED, NOT A FAILURE: nuclear_smr and quantum are lane-B-heavy by design (the profitable cohort is BWXT-class supply chain and FORM/COHR-class hardware). Seating zero names from a chain is a legitimate outcome - say so; padding a chain with a marginal name to look diversified is not.

SHARED-AXIS STRESS (replaces the commodity-factor stress; run over the final 8 BEFORE sizing): decompose EVERY run on (a) GLOBAL GROWTH + INDUSTRIAL CAPEX - electrification_grid and robotics_automation ride one order cycle; (b) HYPERSCALER PPA / DATACENTER CAPEX APPETITE - power_for_ai and nuclear_smr are the SAME bet on datacenter power demand, so FLAG that cross-chain pair EXPLICITLY whenever both are seated; (c) the LONG-DURATION-MULTIPLE / RATE axis - quantum and robotics multiples compress together on a rate move regardless of order books; (d) SINGLE-CUSTOMER concentration where two seats sell into the same hyperscaler or utility program. FLAG every axis carrying >=2 names. For each: EITHER (i) DIVERSIFY - swap the lower-scoring leg for the best orthogonal eligible runner-up that does NOT re-cluster, OR (ii) keep both ONLY with an explicit combined-size cap + written justification. Every keep-with-cap MUST appear in `combined_caps` as NUMBERS (not prose): combined_caps:[{names:[...], max_units(float), axis(str)}].

ROTATION DISCIPLINE: FIRST read backend/_opus_debate/_director_ledger_fdt.txt (your currently-HELD names + every name you DROPPED this year; EMPTY on the maiden run - then every pick is an ADD and you say so; this book starts a FRESH live-forward NAV, it inherits NOTHING from the retired Future Resources book). KEEP a held name UNLESS its thesis is BROKEN (price through thesis_break_px, a forensic/solvency flip, a backlog reversal, a chain tripwire breached) OR you have a STRICTLY-BETTER orthogonal name for that seat - say which. RE-ADD only on a DOCUMENTED THESIS CHANGE since the drop.

OUTPUT - Write VALID JSON to backend/_opus_debate/fdt/apex_basket_fdt.json = {apex_basket:[{symbol, sector, chains(all taxonomy ids), chain(the PRIMARY chain id - the card/regime join key), business_model, value_chain_position, physical_anchor(one line, from the chain map), fr_score(0-100 - the field name is deliberately unchanged so the book renders on the existing card), thesis(one sentence), cost_curve(one line WITH numbers - for this book: gm_trajectory + margin band + what it says about pricing power; for a power_for_ai seat carrying a computed torque read, that number WITH its downside), contracting_reserve(one line: backlog vs revenue, book-to-bill direction, the dated milestone), capital_discipline(one line: last-cycle capex behavior + balance sheet), valuation_guard(one line, e.g. "sop_mos +18% - guard passes" or "sop_mos -45% - capped 0.5"), gm_trajectory, rev_yoy, fcf_margin, ebitda_margin_ttm, ndebt_ebitda, interest_coverage, funded_solvency, sop_mos_pct, chain_regime(the sidecar verdict(s) this name rides, e.g. {"nuclear_smr":"TAILWIND"}), regime_fit(one line: how this seat sits vs its chain regime read), headwind_justification("" unless a HEADWIND-chain seat is sized > 0.5 - then the written name-specific insulation), growth_capex_fcf_negative(bool), exposure_axes(list of the shared axes this name carries - include "hyperscaler-ppa" and "long-duration-multiple" wherever carried), size_units(float 0.1-1.5: 1.0=full unit; every capped name carries its clamped number HERE), thesis_break_px(number: the price at which the thesis is BROKEN - below it the name exits at the next review), bear_fv_px(number: your adverse-case per-share value assuming the chain regime turns against it - used for the market stress test), entry_posture(one of "enter_now_carry" | "scale_in" | "on_confirmation: <event>" | "wait_for_weakness"), wheel({suits:true, csp_strike(=thesis_break_px), cc_strike(the fair-value target), tenor_days(~30-45), rationale(one sentence)} | {suits:false}), forensic_gate, decision("KEEP"|"ADD"|"RE-ADD" vs the ledger), decision_rationale(one sentence - name-specific dated facts), whats_changed(REQUIRED non-empty ONLY for RE-ADD; else "")}], runner_ups:[...~5], combined_caps:[{names:[...], max_units(float), axis(str)}], chain_exposure:{<chain_id>: weight_pct}, fdt_memo}.
The fdt_memo MUST: (a) state the rubric weighting and that valuation acted only as a guard; (b) LIST the names EXCLUDED or CAPPED by the forensic gate, the solvency gate, the valuation guard, and the HEADWIND rule - one-line reason each; (c) a PER-SEAT BACKLOG list: one line per seat with the backlog/revenue ratio or the dated milestone it rests on, and what breaks it; (d) a shared_axis_stress section naming EACH >=2-name axis (ALWAYS including the hyperscaler-PPA pair check across power_for_ai + nuclear_smr, even if it carries <=1 name - say so) and EXACTLY how each was resolved (diversified -> which swap; or kept-with-cap -> the combined_caps numbers); (e) the name-by-name RISE/FALL vs the prior FDT apex (read the existing backend/_opus_debate/fdt/apex_basket_fdt.json for the prior slate BEFORE you overwrite it; on the maiden run state that there is no prior); (f) a ROTATION subsection reconciling to backend/_opus_debate/_director_ledger_fdt.txt - one line per KEEP/ADD/RE-ADD; (g) a BEAR REBUTTAL subsection: ONE sentence per apex seat stating the STRONGEST reason that pick is wrong, written BEFORE final sizing; (h) a CHAIN-COVERAGE line: which of the five chains seated zero names and why that is the honest read rather than a screen failure. Reply exactly: DONE"""


# -- Per-book debate BRIEF (rendered into _BOOK_WORKFLOW_TEMPLATE). Mining keeps the FR cost-curve /
#    reserve-life / contract-cover / capital-discipline read and the symmetric commodity torque law;
#    FDT swaps torque for gm_trajectory/backlog durability and drops reserve life entirely.
#    NB: apostrophe-free - these strings land inside JS single-quoted literals. --
MINING_BRIEF = ("Read ' + DIR + '/chain_map/' + sym + '.json - this name has an assigned chain(s), business_model, physical anchor, "
                "value-chain position, commodity_revenue_share and true competitors. Its input bundle carries a resource_metrics "
                "block (deterministic cost-curve/torque proxies: ebitda_margin_ttm + cohort band, fcf_torque_10pct, "
                "commodity_beta_2y, ndebt_ebitda) and a chain_regime block (per-chain TAILWIND/NEUTRAL/HEADWIND from the regime "
                "sidecar). This is a MINING LANE-A debate, not a catalyst debate: judge (1) COST-CURVE POSITION - the metrics are "
                "honest PROXIES; web-verify against company-reported AISC / unit-cost guidance where published, and SAY EXPLICITLY "
                "when the proxy and the company-reported figure disagree; (2) CONTRACTING and RESERVE LIFE - the contract book vs "
                "spot exposure, reserve/resource life with numbers, NAMED offtake counterparties (an MoU is not a contract); for a "
                "royalty/streamer read the royalty book instead: paying assets, operator quality, and whether growth needs capex; "
                "(3) CAPITAL DISCIPLINE - the sector besetting sin: capex history through the LAST cycle, buyback/dividend behavior "
                "at the top; (4) THE REGIME - read MINING_REGIME.md (repo root) if present for this name chain section and apply the "
                "cycle read, else rely on chain_regime. A live catalyst is neither a plus nor a requirement (Lane B owns catalysts). "
                "TORQUE IS SYMMETRIC: the bear case MUST price the downside torque with the number (the same fcf_torque_10pct cuts "
                "both ways on a -10% move), not just assert commodity risk. Gold and silver price action is NOT evidence for a "
                "seat: judge the miner, never the metal chart.")

FDT_BRIEF = ("Read ' + DIR + '/chain_map/' + sym + '.json - this name has an assigned chain(s), business_model, physical anchor, "
             "value-chain position and true competitors. Its input bundle carries a resource_metrics block (for these chains the "
             "NON-COMMODITY set: gm_trajectory, rev_yoy, fcf_margin, ebitda_margin_ttm + cohort band, ndebt_ebitda - there is no "
             "fcf_torque_10pct because there is no output commodity, and you must NOT invent one) and a chain_regime block "
             "(per-chain TAILWIND/NEUTRAL/HEADWIND from the regime sidecar). This is a FUTURE DISRUPTIVE TECH LANE-A debate, not a "
             "catalyst debate: judge (1) PRICING POWER - gm_trajectory is the lie detector: expanding gross margin on growing "
             "revenue is pricing power in a supply-constrained niche, compressing margin on growing revenue is commoditization "
             "bought with volume; web-verify the margin story against the last two earnings calls; (2) BACKLOG and ORDER-BOOK "
             "DURABILITY - backlog vs annual revenue and the book-to-bill DIRECTION, firm orders vs framework agreements vs an MoU "
             "(an MoU is not a contract), NAMED customers and concentration, plus the chain dateline: transformer/switchgear lead "
             "times and utility capex (grid), NRC/COL and first-concrete dates (nuclear), signed PPAs and interconnection queue "
             "position (power for AI), named production deployments rather than pilots (robotics), funded awards and "
             "error-correction milestones (quantum) - undated backlog language is worth nothing; (3) CAPITAL DISCIPLINE - capex "
             "history through the LAST cycle, buyback/dividend behavior at the top, and the sustaining-vs-growth capex split on any "
             "mid-build name; (4) THE REGIME - read FDT_REGIME.md (repo root) if present for this name chain section and apply the "
             "cycle read, else rely on chain_regime. A live catalyst is neither a plus nor a requirement (Lane B owns catalysts). "
             "COMMODITIES ARE INPUT COSTS HERE: rising copper or gas is a MARGIN HEADWIND for an equipment maker or an IPP, never a "
             "revenue tailwind - the bear case must price the input-cost and the order-cancellation paths with numbers.")


def _book_paths(d):
    """Per-book subtree layout (clone of the FR_DIR/FR_INP/... constant block, one level down)."""
    return {"dir": d, "inp": d / "inputs", "txt": d / "transcripts",
            "res": d / "results", "doss": d / "dossiers", "arch": d / "_archive_prev"}


# -- THE BOOKS REGISTRY (SPLIT_SPEC Sec.B canon + Sec.1). Every string here is a canon value: paths, GCS
#    keys, embed keys, benchmarks, caps and stamps. Books never share any of them - a path collision
#    between two entries would be a blended book, which is the one thing this design forbids. --
BOOKS = {
    "mining": {
        "key": "mining", "label": "mining", "display_name": "Mining", "peer": "fdt",
        **_book_paths(ROOT / "mining"),                       # backend/_opus_debate/mining/
        "taxonomy": ROOT / "mining_chains.json",
        "signal_type": "mining",
        "workflow_name": "speculair-mining-weekly",
        "workflow_brief": MINING_BRIEF,
        "apex_file": "apex_basket_mining.json",
        "grade_input": "mining_grade_input.json",
        "prompt_file": "mining_director_prompt.txt",
        "director_prompt": MINING_DIRECTOR_PROMPT,
        "ledger_book": "mining",                              # -> _director_ledger_mining.txt
        "payload_local": "speculair_mining.json",             # frontend/public/
        "payload_gcs": "scans/speculair_mining.json",
        "tracking_local": "speculair_mining_tracking.json",
        "tracking_gcs": "scans/speculair_mining_tracking.json",
        "tracking_weighted_local": "speculair_mining_tracking_weighted.json",
        "tracking_weighted_gcs": "scans/speculair_mining_tracking_weighted.json",
        "embed_key": "mining_tracking",
        "memo_key": "mining_memo",
        "engine": "opus-5.6-debate-mining-v1",
        "post_script": "_mining_post.py",                     # TWO post clones, never a shared module (Sec.C.6)
        "post_stamp": "mining_post_applied",
        "skeptic_shards": ROOT / "_skeptic_mining",           # populated by `mining-skeptic` (_SKEPTIC_BOOKS["mining"])
        "benchmark_legs": {"XME": 0.5, "GDX": 0.5},
        "benchmark_label": "50/50 XME+GDX",
        "chain_caps": {"max_names": 3, "max_weight": 30.0},
        "min_lane_a": 25,
        "canary_chain": "uranium_fuel_cycle",
        "canary_note": "the AMEX canary (NYSE-American cohort missing?)",
        "forbidden_models": ("equipment_services", "utility"),   # split rule Sec.T.4: these belong to fdt
        "csv_name": "speculair_mining_apex.csv",
        "macro_file": "commodity_macro.json",                 # CITED-ONLY macro layer - MINING ONLY
        "banner": ("Commodity-cyclical MINING sleeve (split from Future Resources 2026-07-27; fresh "
                   "live-forward NAV, never back-filled). Lane A NAV steps weekly until the nightly "
                   "mark ships. Lane B is an event tracker, not a NAV. US-listed names only - much "
                   "developer alpha lists on TSX/ASX and is out of scope. Never blended with any "
                   "other book."),
    },
    "fdt": {
        "key": "fdt", "label": "fdt", "display_name": "Future Disruptive Tech", "peer": "mining",
        **_book_paths(ROOT / "fdt"),                          # backend/_opus_debate/fdt/
        "taxonomy": ROOT / "fdt_chains.json",
        "signal_type": "future_disruptive_tech",
        "workflow_name": "speculair-fdt-weekly",
        "workflow_brief": FDT_BRIEF,
        "apex_file": "apex_basket_fdt.json",
        "grade_input": "fdt_grade_input.json",
        "prompt_file": "fdt_director_prompt.txt",
        "director_prompt": FDT_DIRECTOR_PROMPT,
        "ledger_book": "fdt",                                 # -> _director_ledger_fdt.txt
        "payload_local": "speculair_fdt.json",
        "payload_gcs": "scans/speculair_fdt.json",
        "tracking_local": "speculair_fdt_tracking.json",
        "tracking_gcs": "scans/speculair_fdt_tracking.json",
        "tracking_weighted_local": "speculair_fdt_tracking_weighted.json",
        "tracking_weighted_gcs": "scans/speculair_fdt_tracking_weighted.json",
        "embed_key": "fdt_tracking",
        "memo_key": "fdt_memo",
        "engine": "opus-5.6-debate-fdt-v1",
        "post_script": "_fdt_post.py",
        "post_stamp": "fdt_post_applied",
        "skeptic_shards": ROOT / "_skeptic_fdt",              # populated by `fdt-skeptic` (_SKEPTIC_BOOKS["fdt"])
        "benchmark_legs": {"GRID": 0.5, "QQQ": 0.5},
        "benchmark_label": "50/50 GRID+QQQ",
        "chain_caps": {"max_names": 3, "max_weight": 30.0},
        "min_lane_a": 20,                                     # Sec.D.1: quantum/SMR Lane A cohorts are thin
        "canary_chain": "robotics_automation",                # the deepest FDT chain; 0 mapped = screen failure
        "canary_note": "the deepest FDT cohort (industrial-machinery screen missing?)",
        "forbidden_models": ("producer", "royalty_streamer"),  # split rule Sec.T.4: these belong to mining
        "csv_name": "speculair_fdt_apex.csv",
        "macro_file": None,                                   # FDT gets NO commodity macro layer (Sec.C.8)
        "banner": ("FUTURE DISRUPTIVE TECH sleeve (split from Future Resources 2026-07-27; fresh "
                   "live-forward NAV, never back-filled). Lane A NAV steps weekly until the nightly "
                   "mark ships. Lane B is an event tracker, not a NAV. US-listed names only. Never "
                   "blended with any other book."),
    },
}


def book_universe(bk):
    """Stage A+B for ONE book (clone of fr_universe over the registry, SPLIT_SPEC Sec.4/Sec.T.2-T.3,
    monthly): deterministic FMP screen per chain -> two-lane gates. Lane A (producers/royalties/
    toll-takers): TTM FCF>0 OR TTM OCF>0 (tagged growth_capex_fcf_negative when OCF-only), TTM
    EBITDA>0, funded solvency != weak, mcap>=$500M, ADV>=$5M. Lane B (developers): mcap>=$150M,
    ADV>=$2M, NO profitability gate - cash-runway fields stamped here; the funded-through-milestone
    gate is asserted at Lane B candidate extraction. Anti-shrink: re-screens FMP from scratch every
    run; never reads a prior universe/candidates file; STOPs loudly on thin screens. Gates cached by
    symbol+month. NEW vs fr_universe: a 0-row industry LISTED in the chain's `fmp_industries_verify`
    is a known-unverified vocabulary string - WARN and CONTINUE (config-only fix in the taxonomy);
    a 0-row industry NOT on that list that leaves its whole chain empty is a screen failure - STOP."""
    import concurrent.futures
    import re
    from datetime import datetime as _dt
    LBL = bk["label"].upper()
    tax = json.load(open(bk["taxonomy"], encoding="utf-8"))
    key = E.get_key("FMP_API_KEY")
    if not key:
        print("GUARD: no FMP_API_KEY - STOP")
        raise SystemExit(1)
    bk["dir"].mkdir(parents=True, exist_ok=True)
    (bk["dir"] / "chain_map").mkdir(exist_ok=True)
    base = "https://financialmodelingprep.com/stable"
    fa, fb = tax["floors"]["lane_a"], tax["floors"]["lane_b"]

    # -- Stage A - screen once at the WIDER lane-B floors; lane assignment happens after Stage B --
    seen, hints, raw_total = {}, {}, 0
    zero_stops = []
    for ch in tax["chains"]:
        ch_syms = set()
        verify = [str(v) for v in (ch.get("fmp_industries_verify") or [])]
        hard_zero = []
        for ind in ch.get("fmp_industries") or []:
            ind_rows = 0
            for exch in tax.get("exchanges") or ["NYSE", "NASDAQ", "AMEX"]:
                try:
                    rows = requests.get(base + "/company-screener", params={
                        "industry": ind, "exchange": exch,
                        "marketCapMoreThan": fb["market_cap_usd"],
                        "volumeMoreThan": 100_000, "priceMoreThan": fb["price_min"],
                        "isActivelyTrading": "true", "isEtf": "false", "isFund": "false",
                        "limit": 1000, "apikey": key}, timeout=25).json()
                except Exception:
                    rows = []
                if not isinstance(rows, list):
                    rows = []
                raw_total += len(rows)
                ind_rows += len(rows)
                for r in rows:
                    sym = r.get("symbol")
                    if not sym or "." in sym and not sym.replace(".", "").isalnum():
                        continue
                    seen.setdefault(sym, {"symbol": sym, "name": r.get("companyName", ""),
                                          "sector": r.get("sector", ""), "industry": r.get("industry", ""),
                                          "mcap": r.get("marketCap"), "price": r.get("price"),
                                          "volume": r.get("volume")})
                    ch_syms.add(sym)
                    hints.setdefault(sym, [])
                    if ch["id"] not in hints[sym]:
                        hints[sym].append(ch["id"])
            if ind_rows == 0:
                if ind in verify:
                    # known-unverified vocabulary string (taxonomy `fmp_industries_verify`): the first
                    # live run is EXACTLY where these get confirmed or dropped. Never a STOP.
                    print(f"  WARN industry '{ind}' -> 0 rows (unverified string - check "
                          f"/stable/available-industries) [{ch['id']}]")
                else:
                    print(f"  WARN [{ch['id']}] industry '{ind}' returned 0 rows - misspelled/renamed "
                          f"industry string? (it is NOT on this chain's fmp_industries_verify list)")
                    hard_zero.append(ind)
        print(f"  Stage A [{ch['id']}]: {len(ch_syms)} unique candidates")
        if not ch_syms and hard_zero:
            zero_stops.append(f"{ch['id']} (0 candidates; PROVEN strings {hard_zero} returned 0 rows)")
    print(f"Stage A: {len(seen)} unique candidates from {raw_total} raw rows")
    if raw_total < 100:
        print("GUARD: FMP screen returned <100 raw rows (key/quota failure?) - STOP, not a silent small universe")
        raise SystemExit(1)
    if zero_stops:
        print(f"GUARD: chain(s) screened to 0 candidates on industry strings that are NOT flagged "
              f"unverified {zero_stops} - a vocabulary/screen failure, not an empty cohort. STOP "
              f"(fix the taxonomy string, or move it to that chain's fmp_industries_verify list).")
        raise SystemExit(1)
    n_canary = sum(1 for s, hs in hints.items() if bk["canary_chain"] in hs)
    if n_canary == 0:
        print(f"GUARD: {bk['canary_chain']} mapped 0 candidates - {bk['canary_note']} - STOP")
        raise SystemExit(1)

    # -- per-lane liquidity floors (free - from the screener rows) --
    def _adv(c):
        p, v = c.get("price"), c.get("volume")
        return p * v if isinstance(p, (int, float)) and isinstance(v, (int, float)) else 0.0
    liquid = {s: c for s, c in seen.items() if _adv(c) >= fb["adv_usd"]}
    print(f"liquidity gate (lane-B ADV >= ${fb['adv_usd']/1e6:.0f}M): {len(liquid)} pass")

    # -- Stage B - financial gates, cached by symbol+month --
    cache_p = bk["dir"] / "_gates_cache.json"
    cache = {}
    if cache_p.exists():
        try:
            cache = json.load(open(cache_p, encoding="utf-8"))
        except Exception:
            cache = {}
    month = _dt.now().strftime("%Y-%m") + "|ttm2"       # ttm2: refetch figures cached with the half-year bug

    def gates_for(sym):
        ck = f"{sym}|{month}"
        if ck in cache:
            return sym, cache[ck]
        g = {"ttm_fcf": None, "ttm_ocf": None, "ttm_capex": None, "ttm_ebitda": None,
             "ttm_revenue": None, "rev_yoy": None, "cash_sti": None, "balance_date": None,
             "balance_sheet_stale": None, "monthly_burn": None, "runway_months": None,
             "growth_capex_fcf_negative": False, "pass_cash": False, "pass_profit": False}
        try:
            cf = requests.get(base + "/cash-flow-statement",
                              params={"symbol": sym, "period": "quarter", "limit": 5, "apikey": key}, timeout=20).json()
            _w = _numeric_core.trailing_window(cf)     # 4 quarters or 2 half-years (2026-12-07)
            if _w:
                ocfs, capexs, fcfs = [], [], []
                for q in _w["rows"]:
                    ocf = q.get("operatingCashFlow")
                    cap = q.get("capitalExpenditure")
                    v = q.get("freeCashFlow")
                    if not isinstance(v, (int, float)):
                        v = (ocf or 0) + (cap or 0)
                    ocfs.append(ocf if isinstance(ocf, (int, float)) else 0)
                    capexs.append(cap if isinstance(cap, (int, float)) else 0)
                    fcfs.append(v if isinstance(v, (int, float)) else 0)
                g["ttm_ocf"], g["ttm_capex"], g["ttm_fcf"] = sum(ocfs), sum(capexs), sum(fcfs)
        except Exception:
            pass
        try:
            qs = requests.get(base + "/income-statement",
                              params={"symbol": sym, "period": "quarter", "limit": 8, "apikey": key}, timeout=20).json()
            _w = _numeric_core.trailing_window(qs)
            if _w:
                g["ttm_revenue"] = sum(q.get("revenue") or 0 for q in _w["rows"])
                g["ttm_ebitda"] = sum(q.get("ebitda") or 0 for q in _w["rows"])
                if _w["prior"]:
                    pri4 = sum(q.get("revenue") or 0 for q in _w["prior"])
                    if pri4 > 0:
                        g["rev_yoy"] = round(g["ttm_revenue"] / pri4 - 1, 4)
        except Exception:
            pass
        try:
            bs = requests.get(base + "/balance-sheet-statement",
                              params={"symbol": sym, "period": "quarter", "limit": 1, "apikey": key}, timeout=20).json()
            if isinstance(bs, list) and bs:
                b = bs[0]
                cash = b.get("cashAndShortTermInvestments")
                if not isinstance(cash, (int, float)):
                    cash = (b.get("cashAndCashEquivalents") or 0) + (b.get("shortTermInvestments") or 0)
                g["cash_sti"] = cash
                g["balance_date"] = b.get("date")
                try:
                    age_days = (_dt.now() - _dt.strptime(b.get("date", ""), "%Y-%m-%d")).days
                    g["balance_sheet_stale"] = bool(age_days > 185)   # >2 quarters: web-verify raises downstream
                except Exception:
                    g["balance_sheet_stale"] = None
        except Exception:
            pass
        # runway (lane B): burn = -(TTM OCF + TTM capex) when negative; FCF-positive names have no burn
        if isinstance(g["ttm_ocf"], (int, float)) and isinstance(g["ttm_capex"], (int, float)):
            fcf12 = g["ttm_ocf"] + g["ttm_capex"]
            burn = max(-fcf12, 0.0) / 12.0
            g["monthly_burn"] = round(burn, 0)
            if burn > 0 and isinstance(g["cash_sti"], (int, float)):
                g["runway_months"] = round(g["cash_sti"] / burn, 1)
        # lane A gate flags
        ocf_pos = isinstance(g["ttm_ocf"], (int, float)) and g["ttm_ocf"] > 0
        fcf_pos = isinstance(g["ttm_fcf"], (int, float)) and g["ttm_fcf"] > 0
        g["pass_cash"] = bool(fcf_pos or ocf_pos)
        g["growth_capex_fcf_negative"] = bool(ocf_pos and not fcf_pos)
        g["pass_profit"] = bool(isinstance(g["ttm_ebitda"], (int, float)) and g["ttm_ebitda"] > 0)
        cache[ck] = g
        return sym, g

    syms = sorted(liquid)
    print(f"Stage B: financial gates over {len(syms)} names (cached: {sum(1 for s in syms if f'{s}|{month}' in cache)})...")
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        done = 0
        for sym, g in ex.map(gates_for, syms):
            liquid[sym]["gates"] = g
            done += 1
            if done % 50 == 0:
                print(f"  ...{done}/{len(syms)}")
    cache_p.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")

    # -- lane assignment --
    def _n(v):
        return v if isinstance(v, (int, float)) else 0
    lane_a_pre = [s for s, c in liquid.items()
                  if _n(c.get("mcap")) >= fa["market_cap_usd"] and _n(c.get("price")) >= fa["price_min"]
                  and _adv(c) >= fa["adv_usd"] and c["gates"]["pass_cash"] and c["gates"]["pass_profit"]]
    fl = _funded_leverage(lane_a_pre)                           # batch, shared cache - lane A only
    lane_a, lane_b = [], []
    for s, c in sorted(liquid.items()):
        g = c["gates"]
        g["adv_usd"] = round(_adv(c), 0)
        g["royalty_hint"] = bool(re.search(r"royalt|streaming", c.get("name", ""), re.I))
        c["chains_hint"] = hints.get(s, [])
        if s in lane_a_pre:
            flv = fl.get(s, {})
            solv = _funded_solvency(c.get("sector", ""), flv.get("net_funded_debt_ebitda"), flv.get("interest_coverage"))
            g["funded_solvency"] = solv
            g["net_funded_debt_ebitda"] = flv.get("net_funded_debt_ebitda")
            if solv != "weak":
                c["lane"] = "a"
                lane_a.append(c)
                continue
        if _n(c.get("mcap")) >= fb["market_cap_usd"] and _n(c.get("price")) >= fb["price_min"] \
                and _adv(c) >= fb["adv_usd"]:
            c["lane"] = "b"
            lane_b.append(c)
    by_chain = {ch["id"]: {"a": 0, "b": 0} for ch in tax["chains"]}
    for c in lane_a + lane_b:
        for cid in c["chains_hint"]:
            by_chain[cid][c["lane"]] += 1
    funnel = {"screened": len(seen), "liquid": len(liquid), "lane_a": len(lane_a), "lane_b": len(lane_b)}
    print(f"lane gates: lane_a={len(lane_a)} (cash+EBITDA+solvency+floors) | "
          f"lane_b={len(lane_b)} (floors+runway-stamped, milestone gate downstream)")
    print(f"by_chain x lane: {by_chain}")
    (bk["dir"] / "_candidates.json").write_text(
        json.dumps({"built_at": _dt.now().isoformat(), "taxonomy_version": tax.get("version"),
                    "basket": tax.get("basket") or bk["key"],
                    "funnel_partial": funnel, "by_chain": by_chain,
                    "candidates": lane_a + lane_b}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{LBL} UNIVERSE STAGE A+B OK: screened={len(seen)} liquid={len(liquid)} "
          f"lane_a={len(lane_a)} lane_b={len(lane_b)} -> {bk['dir'] / '_candidates.json'}")
    print(f"Next (Phase 2): {bk['key']}-map chain-map workflow + {bk['key']}-map-merge "
          f"(business_model, commodity_revenue_share).")
    return len(lane_a) + len(lane_b)


def book_map(bk):
    """Stage C for ONE book (clone of fr_map): emit the chunked Sonnet CHAIN-MAP workflow. Chunks
    _candidates.json <=20/agent into <book>/_map_chunk_<i>.json and renders <book>/_<key>_map.js
    (Sonnet seat). The PHYSICAL-ANCHOR rule is enforced HERE: each agent must state in one line the
    physical thing the company makes/moves/powers/instruments for its chain; no answer =>
    chain_fit_confidence=low regardless of industry (the anti-Visa gate). The SPLIT RULE is stated
    to the mapper too (business_model decides which BOOK a name belongs to) so the in-book sanity
    check at merge catches mistakes rather than the mapper making them. Run the Workflow, then
    <key>-map-merge."""
    LBL = bk["label"].upper()
    cand_f = bk["dir"] / "_candidates.json"
    if not cand_f.exists():
        print(f"GUARD: no {bk['dir'].name}/_candidates.json - run {bk['key']}-universe first. STOP")
        raise SystemExit(1)
    cd = json.load(open(cand_f, encoding="utf-8"))
    cands = [c for c in cd.get("candidates", []) if c.get("symbol")]
    if not cands:
        print("GUARD: _candidates.json has 0 candidates - STOP")
        raise SystemExit(1)
    bk["dir"].mkdir(parents=True, exist_ok=True)
    (bk["dir"] / "chain_map").mkdir(exist_ok=True)
    # slim per-symbol rows for the map agents (symbol/name/sector/industry/mcap + lane + gates)
    slim = [{"symbol": c["symbol"], "name": c.get("name", ""), "sector": c.get("sector", ""),
             "industry": c.get("industry", ""), "mcap": c.get("mcap"), "lane": c.get("lane", ""),
             "chains_hint": c.get("chains_hint", []), "gates": c.get("gates", {})} for c in cands]
    CH = 20
    chunks = [slim[i:i + CH] for i in range(0, len(slim), CH)]
    for i, ch in enumerate(chunks):
        (bk["dir"] / f"_map_chunk_{i}.json").write_text(json.dumps(ch, ensure_ascii=False, indent=1), encoding="utf-8")
    n = len(chunks)
    if bk["key"] == "mining":
        split_note = ("This is the MINING book: producer and royalty_streamer names belong HERE; an "
                      "equipment_services or utility name mapped into a mining chain is a split-rule "
                      "error and is DROPPED at merge - map it with its true business_model anyway, "
                      "never bend the label to keep a name.")
    else:
        split_note = ("This is the FUTURE DISRUPTIVE TECH book: equipment_services, utility and "
                      "developer names belong HERE; a producer or royalty_streamer mapped into an FDT "
                      "chain is a split-rule error and is DROPPED at merge (mining owns those) - map "
                      "the true business_model anyway, never bend the label to keep a name.")
    # NB: apostrophe-free inside the JS single-quoted agent string (a stray ' breaks the generated JS).
    js = """export const meta = {
  name: '__BOOK__-chain-map',
  description: 'Sonnet chain-mapping over the gated __BOOK__ candidates (Radar-style, chunked; physical-anchor enforced)',
  phases: [{ title: 'ChainMap', model: '__RADAR_MODEL__' }],
}
const N = __N__
phase('ChainMap')
await parallel(Array.from({ length: N }, (_, i) => () => agent(
  'You are the __BOOK_UPPER__ CHAIN RADAR (chain-mapping + physical-anchor pass). Read backend/_opus_debate/__TAX__ (the versioned chain taxonomy: ids, theses, value-chain layers, notes) and backend/_opus_debate/__BOOK__/_map_chunk_' + i + '.json (your candidate chunk: symbol/name/sector/industry/mcap + lane + Stage-B gates). __SPLIT_NOTE__ For EACH symbol decide, skeptically:\\n' +
  '- physical_anchor: ONE line naming the PHYSICAL thing this company makes, moves, powers, or directly instruments for its chain (quantum hardware counts; a payments network never does). If you CANNOT name one, set chain_fit_confidence=low REGARDLESS of the industry or keyword hints (the anti-Visa rule; it binds hardest on the broad quantum and robotics filters).\\n' +
  '- chains: array of taxonomy ids this company GENUINELY rides (max 2; a name may legitimately carry two chains WITHIN this book; [] if none - an industry filter catches many non-chain names).\\n' +
  '- business_model: exactly one of producer | royalty_streamer | developer | equipment_services | utility (royalty_streamer auto-passes the cash gates; a pre-FCF developer belongs in lane B, never lane A; equipment_services = the toll-taker selling into the chain; utility = an operator selling power under contract).\\n' +
  '- commodity_revenue_share: a number 0-1 = the fraction of revenue exposed to the chain commodity (1.0 for a pure producer; a diversified miner gets your best estimate and NEVER a default of 1.0; an equipment/services or utility name is low). This feeds a deterministic torque formula AND the cross-book dedup rule, so estimate it honestly.\\n' +
  '- value_chain_position: one line - which value-chain layer it occupies and what it sells.\\n' +
  '- true_competitors: 4-8 REAL competitor tickers (business-model comparables, in-universe or NOT - include foreign listings and private-adjacent public proxies).\\n' +
  '- chain_fit_confidence: high | medium | low (low = the FMP industry filter caught a name that is NOT really in this chain - a chemical company in the rare-earth screen, a generic hardware or software name in quantum, a non-chain royalty company, a legacy industrial). LOW-confidence names are DROPPED at merge, printed, never silent.\\n' +
  'Write (Write tool) VALID JSON to backend/_opus_debate/__BOOK__/_chainmap_' + i + '.json as {\"<SYM>\": {physical_anchor, chains, business_model, commodity_revenue_share, value_chain_position, true_competitors, chain_fit_confidence}, ...} covering EVERY symbol in your chunk. Reply exactly: DONE',
  { label: '__BOOK__map:' + i, phase: 'ChainMap', model: '__RADAR_MODEL__' })))
return 'DONE'
"""
    js = (js.replace("__N__", str(n)).replace("__RADAR_MODEL__", RADAR_MODEL)
            .replace("__TAX__", bk["taxonomy"].name).replace("__SPLIT_NOTE__", split_note)
            .replace("__BOOK_UPPER__", LBL).replace("__BOOK__", bk["key"]))
    out = bk["dir"] / f"_{bk['key']}_map.js"
    out.write_text(js, encoding="utf-8", newline="\n")
    print(f"{LBL} CHAIN-MAP EMIT OK: {len(cands)} candidates -> {n} {RADAR_MODEL} map chunks")
    print(f"MAP_WORKFLOW={out.resolve()}")
    print(f"Next: run the Workflow, then: python backend/weekly_opus_refresh.py {bk['key']}-map-merge")
    return n


def _cross_basket_dedup(bk):
    """Cross-book dedup (SPLIT_SPEC Sec.T.4.2 + Sec.C.12 - there is NO standalone basket-dedup mode; both
    map-merges call this helper at the end). Reads the OTHER book's universe.json, computes the
    symbol intersection, and seats every straddler in exactly ONE book:
      - producer-side `commodity_revenue_share` >= 0.5 -> MINING wins; < 0.5 -> FDT wins.
      - ties and genuinely-undeterminable (no share on either side) -> MINING wins. Producer revenue
        is the hardest-to-fake physical anchor, and the mining book's torque metrics + commodity
        regime layer explicitly price the commodity exposure a straddler carries either way; seating
        it in FDT would smuggle unlabeled commodity beta into a book whose axes do not decompose it.
    The loser is removed from THIS book's member list ONLY when this book is the loser (the other
    book removes its own on its next merge - neither book ever writes the other's universe), the
    funnel is stamped `deduped_out`, and one row per decision is appended to
    _opus_debate/_basket_dedup_log.jsonl ({date, symbol, winner, loser, revenue_share, reason}) -
    append-only audit trail, re-derived every monthly rebuild, NEVER an input to anything.
    FAIL-OPEN: a missing/unparseable other-universe WARNs and no-ops - a data gap must never drop
    names. Returns the number of members removed from THIS book."""
    from datetime import datetime as _dt
    peer = BOOKS.get(bk.get("peer") or "")
    if not peer:
        return 0
    my_f, other_f = bk["dir"] / "universe.json", peer["dir"] / "universe.json"
    if not other_f.exists():
        print(f"basket-dedup: no {peer['dir'].name}/universe.json yet - WARN and NO-OP (fail-open: a "
              f"missing counterpart universe must never drop names from this book).")
        return 0
    try:
        mine = json.load(open(my_f, encoding="utf-8"))
        other = json.load(open(other_f, encoding="utf-8"))
    except Exception as e:
        print(f"basket-dedup: universe unreadable ({e}) - WARN and NO-OP (fail-open).")
        return 0
    my_members = mine.get("members") or []
    other_by = {m.get("symbol"): m for m in (other.get("members") or []) if m.get("symbol")}
    straddlers = sorted({m.get("symbol") for m in my_members if m.get("symbol")} & set(other_by))
    if not straddlers:
        print("basket-dedup: 0 straddlers vs the other book's universe (clean split)")
        return 0

    def _share(m):
        v = (m or {}).get("commodity_revenue_share")
        return v if isinstance(v, (int, float)) else None
    mine_by = {m["symbol"]: m for m in my_members if m.get("symbol")}
    rows, losers = [], []
    for s in straddlers:
        mining_side = mine_by[s] if bk["key"] == "mining" else other_by[s]
        share = _share(mining_side)
        if share is None:                                  # try the other side before giving up
            share = _share(other_by[s] if bk["key"] == "mining" else mine_by[s])
        if share is None:
            winner, reason = "mining", "no commodity_revenue_share on either side - undeterminable, Mining wins by rule"
        elif share >= 0.5:
            winner, reason = "mining", f"producer-side commodity_revenue_share {share} >= 0.5 -> Mining"
        else:
            winner, reason = "fdt", f"producer-side commodity_revenue_share {share} < 0.5 -> FDT"
        loser = "fdt" if winner == "mining" else "mining"
        rows.append({"date": _dt.now().strftime("%Y-%m-%d"), "symbol": s, "winner": winner,
                     "loser": loser, "revenue_share": share, "reason": reason})
        mark = "CEDED (dropped here)" if loser == bk["key"] else "KEPT here"
        print(f"  basket-dedup {s}: winner={winner} - {reason} -> {mark}")
        if loser == bk["key"]:
            losers.append(s)
    mine["members"] = [m for m in my_members if m.get("symbol") not in set(losers)]
    mine["funnel"] = {**(mine.get("funnel") or {}), "deduped_out": len(losers)}
    n_a = sum(1 for m in mine["members"] if m.get("lane") == "a")
    n_b = sum(1 for m in mine["members"] if m.get("lane") == "b")
    mine["funnel"]["mapped"] = len(mine["members"])
    mine["funnel"]["mapped_lane_a"], mine["funnel"]["mapped_lane_b"] = n_a, n_b
    my_f.write_text(json.dumps(mine, ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        with open(ROOT / "_basket_dedup_log.jsonl", "a", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"WARN: _basket_dedup_log.jsonl append failed ({e}) - the dedup itself stands")
    print(f"basket-dedup: {len(straddlers)} straddler(s) resolved | ceded from {bk['key']}: "
          f"{sorted(losers) or 'none'} | universe now {len(mine['members'])} members "
          f"(lane_a={n_a} lane_b={n_b})")
    return len(losers)


def book_map_merge(bk):
    """Stage C-merge for ONE book (clone of fr_map_merge): merge the Sonnet chain-map shards, DROP
    chain_fit_confidence=low / chain-less / physical-anchor-less names (printed, never silent),
    explode per-symbol chain_map/<SYM>.json, apply the royalty_streamer Stage-B cash-gate bypass, and
    write <book>/universe.json (built_at, taxonomy_version, funnel, by_chain x lane, members with
    gates blocks). GUARDS: a developer mapped into lane A is a printed mapping error; a chain with
    historically >=3 candidates that maps to 0 members STOPs (a systematic mapper failure). NEW vs
    fr_map_merge: (1) the IN-BOOK SPLIT SANITY CHECK - a producer/royalty_streamer mapped into an FDT
    chain, or an equipment_services/utility mapped into a Mining chain, is a mapping error: printed
    with symbol + business_model + chain, and DROPPED (Sec.T.4.1); (2) _cross_basket_dedup() at the very
    end (Sec.C.12). The pre-rank cut to the debated set happens LATER in <key>-prep, never here
    (deterministic code never picks members, Do-NOT #2)."""
    import glob as _g
    from datetime import datetime as _dt
    LBL = bk["label"].upper()
    tax = json.load(open(bk["taxonomy"], encoding="utf-8"))
    cand_f = bk["dir"] / "_candidates.json"
    if not cand_f.exists():
        print(f"GUARD: no {bk['dir'].name}/_candidates.json - run {bk['key']}-universe first. STOP")
        raise SystemExit(1)
    cd = json.load(open(cand_f, encoding="utf-8"))
    cands = {c["symbol"]: c for c in cd.get("candidates", []) if c.get("symbol")}
    fa = tax["floors"]["lane_a"]
    valid_chain_ids = {ch["id"] for ch in tax["chains"]}
    shards = sorted(_g.glob(str(bk["dir"] / "_chainmap_*.json")))
    mapped = {}
    for f in shards:
        try:
            mapped.update(json.load(open(f, encoding="utf-8")))
        except Exception as e:
            print(f"WARN: shard {os.path.basename(f)} unreadable ({e})")
    if not mapped:
        print(f"GUARD: no chain-map shards (_chainmap_*.json) - run the _{bk['key']}_map.js workflow "
              f"first. STOP")
        raise SystemExit(1)
    # DROP low-confidence / chain-less / physical-anchor-less (printed, never silent)
    def _bad(m):
        conf = (m.get("chain_fit_confidence") or "").lower()
        chains = [c for c in (m.get("chains") or []) if c in valid_chain_ids]
        return conf == "low" or not chains or not (str(m.get("physical_anchor") or "").strip())
    low = sorted(s for s, m in mapped.items() if s in cands and _bad(m))
    keep = {s: m for s, m in mapped.items() if s in cands and s not in set(low)}
    print(f"{bk['key']}-map-merge: {len(mapped)} mapped from {len(shards)} shards | "
          f"DROPPED low-confidence/chain-less/anchor-less ({len(low)}): {low}")
    # -- IN-BOOK SPLIT SANITY CHECK (Sec.T.4.1): the business_model decides WHICH BOOK owns a name.
    #    A wrong-side model here is a mapping error, not a seat - printed with symbol +
    #    business_model + chain, and dropped BEFORE the chain_map explode so nothing downstream
    #    (bundles, Director, post) can ever see it. --
    forbidden = set(bk.get("forbidden_models") or ())
    split_drops = []
    for s in sorted(keep):
        bm = (keep[s].get("business_model") or "").strip().lower()
        if bm in forbidden:
            chs = [c for c in (keep[s].get("chains") or []) if c in valid_chain_ids][:2]
            split_drops.append((s, bm, chs))
    if split_drops:
        print(f"!!! SPLIT-RULE MAPPING ERROR ({len(split_drops)}): business_model does not belong in "
              f"the {bk['key']} book - DROPPED:")
        for s, bm, chs in split_drops:
            print(f"    {s}: business_model={bm} mapped into chain(s) {chs} -> dropped "
                  f"(it belongs to the {bk['peer']} book)")
        keep = {s: m for s, m in keep.items() if s not in {d[0] for d in split_drops}}
    # explode per-symbol chain_map/<SYM>.json
    for s, m in keep.items():
        chains = [c for c in (m.get("chains") or []) if c in valid_chain_ids][:2]
        (bk["dir"] / "chain_map" / f"{s}.json").write_text(
            json.dumps({"symbol": s, **m, "chains": chains}, ensure_ascii=False, indent=1), encoding="utf-8")
    # -- build members: cand (lane/gates) + chain-map (chains/business_model/commodity_revenue_share/...) --
    def _n(v):
        return v if isinstance(v, (int, float)) else 0
    members, mapping_errors, royalty_flips = [], [], []
    for s in sorted(keep):
        m, c = keep[s], cands[s]
        g = c.get("gates", {})
        bm = (m.get("business_model") or "").strip().lower()
        lane = c.get("lane", "")
        chains = [ci for ci in (m.get("chains") or []) if ci in valid_chain_ids][:2]
        # royalty_streamer bypass: a streamer that fell to lane B on the FCF-light cash gate flips to
        # lane A if it clears the lane-A floors (royalty cos are structurally clean). royalty_streamer
        # is a legal business_model ONLY in the mining book - elsewhere it was dropped just above.
        royalty_bypass = False
        if bm == "royalty_streamer" and lane == "b" \
                and _n(c.get("mcap")) >= fa["market_cap_usd"] and _n(c.get("price")) >= fa["price_min"] \
                and _n(g.get("adv_usd")) >= fa["adv_usd"]:
            lane = "a"
            royalty_bypass = True
            royalty_flips.append(s)
        # GUARD: a developer mapped into lane A is a mapping error (a pre-FCF dev cannot be a producer);
        # print it loudly + flag it - the deterministic gates set the lane, so we surface, never silently move.
        mapping_error = bool(bm == "developer" and lane == "a")
        if mapping_error:
            mapping_errors.append(s)
        crs = m.get("commodity_revenue_share")
        try:
            crs = round(float(crs), 3) if crs is not None else None
        except (TypeError, ValueError):
            crs = None
        members.append({
            "symbol": s, "name": c.get("name", ""), "sector": c.get("sector", ""),
            "industry": c.get("industry", ""), "mcap": c.get("mcap"), "price": c.get("price"), "lane": lane,
            "chains": chains, "business_model": bm,
            "commodity_revenue_share": crs,
            "physical_anchor": (m.get("physical_anchor") or "").strip(),
            "value_chain_position": m.get("value_chain_position", ""),
            "true_competitors": m.get("true_competitors") or [],
            "chain_fit_confidence": (m.get("chain_fit_confidence") or "").lower(),
            "royalty_bypass": royalty_bypass, "mapping_error": mapping_error,
            "gates": g})
    if royalty_flips:
        print(f"royalty_streamer bypass: flipped lane B->A on cash-gate exempt streamers: {royalty_flips}")
    if mapping_errors:
        print(f"!!! MAPPING ERROR: developer(s) mapped into lane A (a pre-FCF dev is not a producer) - "
              f"surfaced, review the chain map: {mapping_errors}")
    # by_chain x lane counts + the zero-map STOP guard
    by_chain = {ch["id"]: {"a": 0, "b": 0} for ch in tax["chains"]}
    for mm in members:
        for cid in mm["chains"]:
            if mm["lane"] in ("a", "b"):
                by_chain[cid][mm["lane"]] += 1
    pre_by_chain = cd.get("by_chain") or {}              # candidate counts BEFORE the map
    zero_stops = []
    for ch in tax["chains"]:
        cid = ch["id"]
        pre = (pre_by_chain.get(cid) or {})
        pre_total = _n(pre.get("a")) + _n(pre.get("b"))
        post_total = by_chain[cid]["a"] + by_chain[cid]["b"]
        if pre_total >= 3 and post_total == 0:
            zero_stops.append(f"{cid} ({pre_total} candidates -> 0 mapped)")
    n_a = sum(1 for mm in members if mm["lane"] == "a")
    n_b = sum(1 for mm in members if mm["lane"] == "b")
    funnel = {**(cd.get("funnel_partial") or {}), "mapped": len(members),
              "mapped_lane_a": n_a, "mapped_lane_b": n_b,
              "split_rule_dropped": len(split_drops)}
    print(f"FUNNEL: screened={funnel.get('screened')} liquid={funnel.get('liquid')} "
          f"gated_a={funnel.get('lane_a')} gated_b={funnel.get('lane_b')} mapped={len(members)} "
          f"(lane_a={n_a} lane_b={n_b})")
    print(f"by_chain x lane: {by_chain}")
    if zero_stops:
        print(f"GUARD: chain(s) with >=3 candidates mapped to 0 members {zero_stops} - a systematic "
              f"mapper failure. universe.json NOT written. STOP (do not reuse a prior month).")
        raise SystemExit(1)
    if n_a < bk["min_lane_a"]:
        print(f"NOTE: only {n_a} lane-A members mapped - {bk['key']}-prep will STOP if "
              f"<{bk['min_lane_a']} mappable; a thin lane-A is expected on the current cohorts, not a bug.")
    uni = {"built_at": _dt.now().isoformat(), "taxonomy_version": tax.get("version"),
           "basket": tax.get("basket") or bk["key"],
           "funnel": funnel, "by_chain": by_chain, "members": members}
    (bk["dir"] / "universe.json").write_text(json.dumps(uni, ensure_ascii=False, indent=1), encoding="utf-8")
    # -- cross-book dedup runs LAST, against the written universe (Sec.C.12: no standalone mode) --
    n_ceded = _cross_basket_dedup(bk)
    n_final = len(members) - n_ceded
    print(f"{LBL} UNIVERSE OK: {n_final} mapped members (lane_a={n_a} lane_b={n_b}, ceded to "
          f"{bk['peer']}={n_ceded}) -> {bk['dir'] / 'universe.json'}")
    print(f"Next (Phase 3): {bk['key']}-prep (Lane A pre-rank + debate workflow), then {bk['key']}-input "
          f"/ Director / {bk['key']}-post.")
    return n_final


def _book_redebate_triggers(bk, members):
    """Weekly re-debate triggers for ONE book (clone of _fr_redebate_triggers over the registry). A
    member RE-DEBATES iff: (a) no cached result; (b) cached result > 28d old; (c) earnings since
    (transcript newer than the result); (d) |price move| >= 15% vs the debate's stamped price;
    (e) close < published thesis_break_px; (f) new entrant. Everything else keeps its cached debate
    and is RE-GRADED by the Director. FIRST RUN (no cache): all members re-debate. Returns
    (redebate, cached, reason_by_sym)."""
    from datetime import datetime as _dt
    quotes = {}
    try:
        key = E.get_key("FMP_API_KEY")
        if key:
            syms = [m["symbol"] for m in members]
            for i in range(0, len(syms), 50):
                rows = requests.get("https://financialmodelingprep.com/stable/batch-quote",
                                    params={"symbols": ",".join(syms[i:i + 50]), "apikey": key}, timeout=25).json()
                for q in (rows if isinstance(rows, list) else []):
                    if q.get("symbol") and isinstance(q.get("price"), (int, float)):
                        quotes[q["symbol"]] = q["price"]
    except Exception:
        quotes = {}
    tb_px = {}
    apx_f = E.FRONTEND_DIR / "public" / bk["payload_local"]
    if apx_f.exists():
        try:
            for p in json.load(open(apx_f, encoding="utf-8")).get("apex_basket", []):
                if isinstance(p, dict) and p.get("symbol") and isinstance(p.get("thesis_break_px"), (int, float)):
                    tb_px[p["symbol"]] = p["thesis_break_px"]
        except Exception:
            tb_px = {}
    redebate, cached, why = set(), set(), {}
    now = _dt.now()
    for m in members:
        sym = m["symbol"]
        rf = bk["res"] / f"{sym}.json"
        if not rf.exists():
            redebate.add(sym); why[sym] = "no-cache"
            continue
        try:
            r = json.load(open(rf, encoding="utf-8"))
        except Exception:
            redebate.add(sym); why[sym] = "unreadable-cache"; continue
        # record's own debate date, NOT the file mtime: the numeric gate rewrites every record each
        # run, so the mtime age never passed 28d (2026-10-06 - CEG/AME/DOV sat on months-old records)
        age_days = _book_record_age_days(r, rf, now)
        if age_days > 28:
            redebate.add(sym); why[sym] = f">28d ({age_days}d)"; continue
        tx = bk["txt"] / f"{sym}.txt"
        if tx.exists():
            try:
                if tx.stat().st_mtime > rf.stat().st_mtime + 1:
                    redebate.add(sym); why[sym] = "earnings-since"; continue
            except Exception:
                pass
        px_now = quotes.get(sym)
        px_then = r.get("live_price") or (r.get("valuation") or {}).get("live_price") or m.get("price")
        if isinstance(px_now, (int, float)) and isinstance(px_then, (int, float)) and px_then > 0:
            if abs(px_now / px_then - 1) >= 0.15:
                redebate.add(sym); why[sym] = f"|move|>=15% ({round((px_now/px_then-1)*100)}%)"; continue
        tb = tb_px.get(sym)
        if isinstance(tb, (int, float)) and isinstance(px_now, (int, float)) and px_now < tb:
            redebate.add(sym); why[sym] = f"close<{tb} (thesis_break)"; continue
        cached.add(sym)
    return redebate, cached, why


def _book_resource_metrics(bk, members, offline):
    """_resource_metrics.compute() over one book's members, taxonomy-aware where the module supports
    it. The module's own default taxonomy is the FROZEN future_resources_chains.json, so a build that
    predates the `taxonomy=` parameter cannot resolve the new chain ids - that degrades to no torque
    metrics, which is FAIL-OPEN (a missing metric is never a fabricated one) and printed loudly.
    Returns {symbol: metrics_dict} (empty on any failure)."""
    sys.path.insert(0, os.path.join(BK, "_opus_debate"))
    try:
        import _resource_metrics as RM
        try:
            return RM.compute(members, offline=offline, taxonomy=bk["taxonomy"],
                              cache_path=bk["dir"] / "_resource_metrics_cache.json")
        except TypeError:
            print(f"WARN: _resource_metrics.compute() takes no taxonomy= parameter - falling back to "
                  f"its default (future_resources_chains.json). Chains outside that file get NO torque "
                  f"metrics rather than wrong ones (fail-open).")
            return RM.compute(members, offline=offline)
    except Exception as _e:
        print(f"WARN: _resource_metrics compute failed ({_e}) - shipping without torque metrics")
        return {}


def book_prep(bk):
    """Lane A prep/bundle for ONE book (clone of fr_prep over the registry, weekly). Steps: universe
    staleness self-gate (21d - how "monthly" fires) -> Lane A member selection + PRE-RANK cut
    (<=8/chain then <=40 global, held names protected; STOP if < bk["min_lane_a"] mappable Lane A
    members - the pre-rank decides who gets DEBATED, never who gets PICKED, Do-NOT #2) -> re-debate
    triggers -> selective self-clean -> per-member input bundles (signal_type=bk["signal_type"],
    metrics via E._build_debate_metrics + _fmp_segments + the deterministic resource metrics + the
    chain-map row + the regime sidecar) -> transcripts via E.resolve_transcripts (no FMP ->
    ONLINE_SYMS) -> dump engine system prompts -> render _BOOK_WORKFLOW_TEMPLATE -> <book>/
    _<key>_debate.js (BATCH=8, typed valuation block emitted from day one).
    `--dry-logic` skips the network-heavy bundle/transcript/metric builds (cut+STOP+emission only)."""
    import shutil
    from datetime import datetime as _dt
    LBL = bk["label"].upper()
    dry = "--dry-logic" in sys.argv
    E.load_api_keys()
    for d in (bk["inp"], bk["txt"], bk["res"], bk["doss"]):
        d.mkdir(parents=True, exist_ok=True)

    # -- universe staleness self-gate (monthly rebuild fires through here) --
    uni_f = bk["dir"] / "universe.json"
    if not uni_f.exists():
        print(f"{LBL} UNIVERSE STALE - run {bk['key']}-universe, the _{bk['key']}_map.js workflow, then "
              f"{bk['key']}-map-merge first. STOP")
        sys.exit(1)
    uni = json.load(open(uni_f, encoding="utf-8"))
    try:
        built = _dt.fromisoformat(uni.get("built_at", ""))
        age = (_dt.now() - built).days
    except Exception:
        age = 999
    if age > 21:
        print(f"{LBL} UNIVERSE STALE (>21d) - run {bk['key']}-universe / {bk['key']}-map / "
              f"{bk['key']}-map-merge first. STOP")
        sys.exit(1)

    # -- Lane A members + held-name union (the ONLY carry-over, Do-NOT #3) --
    lane_a = [m for m in uni.get("members", []) if m.get("symbol") and m.get("lane") == "a"]
    held = set()
    apx_f = E.FRONTEND_DIR / "public" / bk["payload_local"]
    if apx_f.exists():
        try:
            held = {p.get("symbol") for p in json.load(open(apx_f, encoding="utf-8")).get("apex_basket", [])
                    if isinstance(p, dict) and p.get("symbol")}
        except Exception:
            held = set()
    for m in lane_a:
        m["held"] = m["symbol"] in held
    if len(lane_a) < bk["min_lane_a"]:
        print(f"GUARD: only {len(lane_a)} mappable Lane A members (<{bk['min_lane_a']}) - DEGRADED "
              f"universe, STOP (do not debate a thin book, do not reuse a prior month)")
        sys.exit(1)

    # -- PRE-RANK cut: deterministic quality/torque ordering for the DEBATE BUDGET only (never
    #    membership): ebitda margin desc (cost-curve proxy), rev_yoy desc, funded leverage asc.
    #    <=8 per PRIMARY chain, then <=40 global; held names are never cut. --
    def _prerank(m):
        g = m.get("gates", {})
        rev, ebitda = g.get("ttm_revenue"), g.get("ttm_ebitda")
        em = (ebitda / rev) if isinstance(rev, (int, float)) and rev > 0 and isinstance(ebitda, (int, float)) else -9
        yy = g.get("rev_yoy") if isinstance(g.get("rev_yoy"), (int, float)) else -9
        nd = g.get("net_funded_debt_ebitda") if isinstance(g.get("net_funded_debt_ebitda"), (int, float)) else 99
        return (-em, -yy, nd)

    by_chain = {}
    for m in lane_a:
        cid = (m.get("chains") or ["_unmapped"])[0]
        by_chain.setdefault(cid, []).append(m)
    selected = {m["symbol"] for m in lane_a if m["held"]}          # held: protected from every cut
    for cid, ms in by_chain.items():
        for m in sorted(ms, key=_prerank)[:8]:
            selected.add(m["symbol"])
    if len(selected) > 40:
        ranked = sorted([m for m in lane_a if m["symbol"] in selected and not m["held"]], key=_prerank)
        keep_n = max(0, 40 - sum(1 for m in lane_a if m["held"]))
        selected = {m["symbol"] for m in ranked[:keep_n]} | {m["symbol"] for m in lane_a if m["held"]}
    members = [m for m in lane_a if m["symbol"] in selected]
    print(f"{bk['key']}-prep pre-rank: {len(lane_a)} Lane A mapped -> {len(members)} debated "
          f"(<=8/chain, <=40 global, held protected: {sorted(held & selected) or 'none'})")

    # -- re-debate triggers (BEFORE the selective self-clean) --
    redebate, cached, why = _book_redebate_triggers(bk, members)
    redebate &= selected                                            # only budgeted names debate

    # -- selective self-clean: archive ONLY re-debated results, keep fresh cached ones --
    if bk["arch"].exists():
        shutil.rmtree(bk["arch"], ignore_errors=True)
    bk["arch"].mkdir(parents=True, exist_ok=True)
    (bk["arch"] / "results").mkdir(exist_ok=True)
    (bk["arch"] / "dossiers").mkdir(exist_ok=True)
    for sym in sorted(redebate):
        for sub, ext in (("results", ".json"), ("dossiers", ".md")):
            src = bk["dir"] / sub / f"{sym}{ext}"
            if src.exists():
                shutil.move(str(src), str(bk["arch"] / sub / f"{sym}{ext}"))
    print(f"selective self-clean: archived {len(redebate)} re-debate result(s), kept {len(cached & selected)} cached")

    if dry:
        fmp_syms, online_syms = [], sorted(redebate)
        print("DRY-LOGIC: bundle/transcript/metric builds SKIPPED (all names emitted as online)")
    else:
        # -- deterministic resource metrics for the bundles (chain-map commodity_revenue_share
        #    already on members; torque_metrics=false chains get the non-commodity set) --
        rm = _book_resource_metrics(bk, [m for m in members if m["symbol"] in redebate], False)
        # -- bundles: per re-debated member, inputs/<SYM>.json. Scan firewall: scan_fin ONLY through
        #    E._SCAN_FIN_FIELDS (hit_prob/factor_scores excluded by design); off-scan members build
        #    scan_fin from the Stage-B gates (absent fields stay ABSENT, never zero-filled). --
        scan = gcs_io.gcs_read_json("scans/latest_global.json") or json.load(
            open("../frontend/public/latest_global.json", encoding="utf-8"))
        scan_by_sym = {s.get("symbol"): s for s in scan.get("stocks", []) if s.get("symbol")}
        regime_state = {}
        rs_f = bk["dir"] / "regime_state.json"
        if rs_f.exists():
            try:
                regime_state = (json.load(open(rs_f, encoding="utf-8")) or {}).get("chains", {})
            except Exception:
                regime_state = {}
        fmp_syms, online_syms = [], []
        for m in sorted(members, key=lambda x: x["symbol"]):
            sym = m["symbol"]
            if sym not in redebate:
                continue                                    # cached & fresh - Director re-grades as-is
            sc = scan_by_sym.get(sym, {})
            g = m.get("gates", {})
            if sc:
                scan_fin = {k: sc.get(k) for k in E._SCAN_FIN_FIELDS if sc.get(k) is not None}
                bh = sc.get("buffett_history") or {}
                rows = bh.get("rows")
                if isinstance(rows, list) and rows:
                    scan_fin["history_rows"] = [{"year": r.get("year"), "revenue_mm": r.get("revenue_mm"),
                                                 "net_income_mm": r.get("net_income_mm"), "eps": r.get("eps")} for r in rows[-6:]]
                    if isinstance(bh.get("cagrs"), dict):
                        scan_fin["history_cagrs"] = bh["cagrs"]
            else:
                scan_fin = {}
                for src_k, dst_k in (("rev_yoy", "revenue_yoy"), ("ttm_revenue", "revenue_ttm"),
                                     ("net_funded_debt_ebitda", "net_debt")):
                    v = g.get(src_k)
                    if v is not None:
                        scan_fin[dst_k] = v
            cand = {"symbol": sym, "sector": (sc.get("sector") or m.get("sector", "")), "price": sc.get("price"),
                    "fair_value": sc.get("buffett_fair_value"), "mos": sc.get("margin_of_safety")}
            try:
                metrics = E._build_debate_metrics(financials=cand, scan_fin=scan_fin)
            except Exception:
                metrics = "No financial metrics available."
            metrics = (metrics or "") + _fmp_segments(sym)
            chain_regime = {cid: (regime_state.get(cid) or {}).get("state", "NEUTRAL")
                            for cid in (m.get("chains") or [])}
            (bk["inp"] / f"{sym}.json").write_text(json.dumps({
                "symbol": sym, "sector": (sc.get("sector") or m.get("sector", "")),
                "signal_type": bk["signal_type"],
                "company": sc.get("name") or sc.get("companyName") or m.get("name", ""),
                "metrics_str": metrics, "dossier": "",
                "chains": m.get("chains", []), "business_model": m.get("business_model", ""),
                "physical_anchor": m.get("physical_anchor", ""),
                "commodity_revenue_share": m.get("commodity_revenue_share"),
                "chain_regime": chain_regime,
                "resource_metrics": rm.get(sym) or {},
                "gates": g}, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                tx = E.resolve_transcripts(sym)
                real = [t for t in tx.get("all_transcripts", []) if len(t.get("content", "")) > 1000]
            except Exception:
                real = []
            if real:
                real.sort(key=lambda t: t["date"])
                (bk["txt"] / f"{sym}.txt").write_text(
                    "\n\n".join("=== " + t["date"] + " ===\n" + E._slice_transcript(t["content"]) for t in real[-5:]),
                    encoding="utf-8")
                fmp_syms.append(sym)
            else:
                online_syms.append(sym)

    # -- dump the engine system prompts into the book subtree (idempotent; standalone run) --
    (bk["dir"] / "interrogator_system.txt").write_text(E.INTERROGATOR_SYSTEM_PROMPT, encoding="utf-8")
    (bk["dir"] / "architect_system.txt").write_text(E.ARCHITECT_SYSTEM_PROMPT, encoding="utf-8")
    (bk["dir"] / "moderator_system.txt").write_text(E.MODERATOR_SYSTEM_PROMPT, encoding="utf-8")

    # -- render the workflow with __SYMS__/__ONLINE_SYMS__ baked in (the args-delivery workaround) --
    js = (_BOOK_WORKFLOW_TEMPLATE
          .replace("__BRIEF__", bk["workflow_brief"])
          .replace("__WORKFLOW_NAME__", bk["workflow_name"])
          .replace("__BOOK_NAME__", bk["display_name"])
          .replace("__SIGNAL_TYPE__", bk["signal_type"])
          .replace("__DIR__", f"backend/_opus_debate/{bk['dir'].name}")
          .replace("__KEY__", bk["key"])
          .replace("__SYMS__", json.dumps(fmp_syms))
          .replace("__ONLINE_SYMS__", json.dumps(online_syms))
          .replace("__DEBATE_MODEL__", DEBATE_MODEL))
    out = bk["dir"] / f"_{bk['key']}_debate.js"
    out.write_text(js, encoding="utf-8", newline="\n")
    total = len(fmp_syms) + len(online_syms)
    print(f"{LBL} PREP OK: {len(fmp_syms)} FMP + {len(online_syms)} online = {total} total "
          f"(re-debating {len(redebate)}, cached {len(cached & selected)})")
    if why:
        print(f"  re-debate reasons: {dict(sorted((k, v) for k, v in why.items() if k in selected))}")
    print(f"{LBL}_WORKFLOW_SCRIPT={out.resolve()}")
    print(f"Next: run the Workflow, then: {bk['key']}-numeric-gate --enforce, {bk['key']}-input, "
          f"[{LBL} Director agent], {bk['key']}-post, {bk['key']}-csv, {bk['key']}-publish")
    return total


def _book_macro_block(bk):
    """MINING ONLY (SPLIT_SPEC Sec.C.8: ONE block, built at input time; FDT gets no commodity tilt).
    Renders the single `COMMODITY MACRO (CITED-ONLY)` section appended to the Director prompt file:
    the Dalio playbook text from _commodity_tilt.director_brief(<macro_regime.json snapshot>) plus
    the winner-scoreboard rows from <book>/commodity_macro.json when present. FAIL-OPEN by
    construction - a missing snapshot or a missing/stale macro payload WARNs, still writes the block,
    and says in the block that the macro layer is degraded. It never STOPs and never tightens
    anything. Returns the block text (always a non-empty string)."""
    from datetime import datetime as _dt
    lines = ["", "", "═══════════════ COMMODITY MACRO (CITED-ONLY) ═══════════════", ""]
    degraded = []
    snap = {}
    snap_f = ROOT / "macro_regime.json"
    if snap_f.exists():
        try:
            snap = json.load(open(snap_f, encoding="utf-8")) or {}
        except Exception as e:
            print(f"WARN {bk['key']}-input: macro_regime.json unreadable ({e}) - the Dalio block "
                  f"degrades to its fail-open UNKNOWN row")
            degraded.append("macro_regime.json unreadable")
    else:
        print(f"WARN {bk['key']}-input: no {snap_f} - the Dalio block degrades to its fail-open "
              f"UNKNOWN row (a data gap never tightens the book)")
        degraded.append("no macro_regime.json snapshot (no phase/quadrant read this run)")
    try:
        sys.path.insert(0, str(ROOT))
        import _commodity_tilt as CT
        lines.append(CT.director_brief(snap))
    except Exception as e:
        print(f"WARN {bk['key']}-input: _commodity_tilt.director_brief failed ({e}) - the tilt table "
              f"is omitted from the prompt (fail-open)")
        degraded.append(f"tilt table unavailable ({e})")
        lines.append("DALIO TILT TABLE UNAVAILABLE this run - treat every commodity family as NEUTRAL.")
    # -- the winner scoreboard (produced by `mining-macro`; the page reads the same file) --
    mac_f = bk["dir"] / (bk.get("macro_file") or "commodity_macro.json")
    if mac_f.exists():
        try:
            mac = json.load(open(mac_f, encoding="utf-8")) or {}
        except Exception as e:
            mac = {}
            print(f"WARN {bk['key']}-input: {mac_f.name} unreadable ({e}) - scoreboard omitted (fail-open)")
            degraded.append(f"{mac_f.name} unreadable")
        board = mac.get("scoreboard") or []
        gen = mac.get("generated_at") or "?"
        age = None
        try:
            age = (_dt.now().date() - _dt.strptime(gen, "%Y-%m-%d").date()).days
        except Exception:
            age = None
        if board:
            lines += ["", f"WINNER SCOREBOARD - {mac_f.name}, generated_at {gen}"
                          + (f" ({age}d old)" if isinstance(age, int) else "")
                          + (" - STALE, read it as color only" if isinstance(age, int) and age > 15 else ""),
                      "(setup 30 · momentum 30 · miners-confirmation 20 · Dalio tilt 20 = 100)"]
            for r in board:
                lg = r.get("legs") or {}
                excl = "  [monetary metal: momentum + percentile legs NEUTRALIZED by design]" if r.get("monetary_metal") else ""
                lines.append(f"  #{r.get('rank')} {r.get('chain_id')}: {r.get('score')}/100  "
                             f"setup {(lg.get('setup') or {}).get('points')} · "
                             f"mom {(lg.get('momentum') or {}).get('points')} · "
                             f"conf {(lg.get('confirmation') or {}).get('points')} · "
                             f"tilt {(lg.get('tilt') or {}).get('points')}  "
                             f"(confidence {r.get('confidence')}, regime {r.get('regime_state')}){excl}")
            if mac.get("degraded"):
                lines.append(f"  DEGRADED DIALS: {mac.get('stale_banner')}")
                degraded.append("some macro dials are cached/missing")
            if isinstance(age, int) and age > 15:
                degraded.append(f"scoreboard is {age}d old (>15d)")
        else:
            print(f"WARN {bk['key']}-input: {mac_f.name} carries no scoreboard rows - block written "
                  f"without it (fail-open)")
            degraded.append("scoreboard empty")
            lines += ["", "WINNER SCOREBOARD UNAVAILABLE this run - proceed on chain_regime alone."]
    else:
        print(f"WARN {bk['key']}-input: no {mac_f} - run `mining-macro --gcs` before the Mining "
              f"debates. Block written WITHOUT the scoreboard (fail-open: never a STOP).")
        degraded.append("no commodity_macro.json (mining-macro was not run this cycle)")
        lines += ["", "WINNER SCOREBOARD UNAVAILABLE this run - proceed on chain_regime alone."]
    if degraded:
        lines += ["", "MACRO LAYER DEGRADED (this run's assembly) - " + "; ".join(degraded) + ". Fail-open: read the missing "
                      "parts as NEUTRAL, never as a headwind, and say in the memo that you graded "
                      "with a degraded macro layer."]
    lines += [
        "",
        "CITATION RULE (binding, repeated here because this is where it is violated):",
        "  - A scoreboard RANK or a phase/quadrant citation is NOT a valid delta_justification for a "
        "conviction move, NOT a valid decision_rationale for ADD/DROP/KEEP, and NOT a valid "
        "headwind_justification. Only name-specific DATED facts move those.",
        "  - This block reaches the book ONLY through risk_stance, the entry-discount floor, the "
        "horizon stretch, and phase_fit judgement. It never sets membership, size_units or fr_score.",
        "  - Gold's own price action scores NOTHING anywhere in this system (the momentum-loop guard: "
        "it would have bought the Jan-2026 top). Cite the monetary regime, never the metal chart.",
        "═══════════════ END COMMODITY MACRO ═══════════════",
    ]
    return "\n".join(lines)


def book_input(bk):
    """Grade-input builder for ONE book (clone of fr_input over the registry). One row per
    <book>/results/<SYM>.json: universe/chain-map join (chains, business_model, physical_anchor,
    commodity_revenue_share) + the deterministic resource metrics (torque set, or the non-commodity
    set on torque_metrics=false chains) + chain_regime from the regime sidecar + gate tags
    (growth_capex_fcf_negative, funded_solvency, balance_sheet_stale) + the CRO sop_mos_pct + the
    forensic gate REUSED VERBATIM (iscore<=2 -> EXCLUDE; missing -> CAP fail-closed; DETERIORAT ->
    CAP). Writes <book>/<key>_grade_input.json + <key>_director_prompt.txt (the book's Director
    prompt + prior-run measured-correlation block + - MINING ONLY - the ONE cited-only commodity
    macro block, Sec.C.8)."""
    import glob
    E.load_api_keys()
    uni = {m["symbol"]: m for m in json.load(open(bk["dir"] / "universe.json", encoding="utf-8")).get("members", [])}
    regime_state = {}
    rs_f = bk["dir"] / "regime_state.json"
    if rs_f.exists():
        try:
            regime_state = (json.load(open(rs_f, encoding="utf-8")) or {}).get("chains", {})
        except Exception:
            regime_state = {}
    res_files = sorted(glob.glob(str(bk["res"] / "*.json")))
    if not res_files:
        print(f"GUARD: no {bk['dir'].name}/results/ records - run {bk['key']}-prep + the debate "
              f"Workflow first. STOP")
        sys.exit(1)
    # deterministic metrics over the debated members (chain-map commodity_revenue_share already joined)
    deb_syms = [os.path.basename(f)[:-5] for f in res_files]
    rm = _book_resource_metrics(bk, [uni[s] for s in deb_syms if s in uni], ("--offline" in sys.argv))
    fl = _funded_leverage(deb_syms)
    out = []
    n_gate = n_gcf = n_stale = 0
    for f in res_files:
        try:
            r = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        sym = r.get("symbol") or os.path.basename(f)[:-5]
        u = uni.get(sym, {})
        g = u.get("gates", {})
        mt = rm.get(sym) or {}
        val = r.get("valuation") or {}
        price = r.get("live_price") or val.get("live_price") or u.get("price")
        # TYPED FIRST (2026-12-21): this book input still tried the prose parse before the typed number
        # (value_input and the FR input were fixed on 2026-07-28; this one was missed).
        sop_num = (val.get("base_fv_px") if isinstance(val.get("base_fv_px"), (int, float)) and val.get("base_fv_px") > 0
                   else _val_money(r.get("sop_fair_value"), symbol=sym, currency=val.get("price_currency")))
        sop_mos = round((sop_num - price) / price * 100, 1) if (sop_num and isinstance(price, (int, float)) and price > 0) else None
        iscore = r.get("interrogator_score")
        traj = (r.get("trajectory") or "").upper()
        # forensic gate REUSED VERBATIM from value_input (regime-independent credibility veto)
        if isinstance(iscore, (int, float)) and iscore <= 2:
            gate = "EXCLUDE"
        elif iscore is None:
            gate = "CAP"
            print(f"WARN: {sym} interrogator_score missing/unparseable -> gate=CAP (fail-closed)")
        elif "DETERIORAT" in traj:
            gate = "CAP"
        else:
            gate = ""
        if gate:
            n_gate += 1
        flv = fl.get(sym, {})
        ndE = flv.get("net_funded_debt_ebitda")
        icov = flv.get("interest_coverage")
        funded_solv = g.get("funded_solvency") or _funded_solvency(u.get("sector", ""), ndE, icov)
        gcf = bool(g.get("growth_capex_fcf_negative"))
        bss = g.get("balance_sheet_stale")
        n_gcf += int(gcf)
        n_stale += int(bool(bss))
        chains = u.get("chains") or []
        chain_regime = {cid: (regime_state.get(cid) or {}).get("state", "NEUTRAL") for cid in chains}
        _sev = {"HEADWIND": 2, "NEUTRAL": 1, "TAILWIND": 0}
        worst = max(chain_regime.values(), key=lambda s: _sev.get(s, 1)) if chain_regime else "NEUTRAL"
        row = {
            "symbol": sym, "sector": r.get("sector", "") or u.get("sector", ""),
            # universe / chain-map join
            "chains": chains, "chain": (chains or [""])[0], "business_model": u.get("business_model", ""),
            "physical_anchor": u.get("physical_anchor", ""),
            "value_chain_position": u.get("value_chain_position", ""),
            "true_competitors": u.get("true_competitors") or [],
            "commodity_revenue_share": u.get("commodity_revenue_share"),
            "royalty_bypass": bool(u.get("royalty_bypass")), "mapping_error": bool(u.get("mapping_error")),
            # deterministic metrics (torque set or non-commodity set, per taxonomy)
            "torque_metrics": mt.get("torque_metrics"),
            "ebitda_margin_ttm": mt.get("ebitda_margin_ttm"), "ebitda_margin_band": mt.get("ebitda_margin_band"),
            "fcf_torque_10pct": mt.get("fcf_torque_10pct"),
            "commodity_beta_2y": mt.get("commodity_beta_2y"), "beta_benchmark": mt.get("beta_benchmark"),
            "beta_is_proxy": mt.get("beta_is_proxy"),
            "gm_trajectory": mt.get("gm_trajectory") or r.get("gm_trajectory", ""),
            "rev_yoy": g.get("rev_yoy"), "fcf_margin": mt.get("fcf_margin"),
            # regime overlay (HEADWIND => Director size rule; worst-of for 2-chain names)
            "chain_regime": chain_regime, "chain_regime_worst": worst,
            # gate tags
            "growth_capex_fcf_negative": gcf, "balance_sheet_stale": bss,
            "ndebt_ebitda": mt.get("ndebt_ebitda") if mt.get("ndebt_ebitda") is not None else (
                round(ndE, 2) if isinstance(ndE, (int, float)) else None),
            "net_funded_debt_ebitda": round(ndE, 2) if isinstance(ndE, (int, float)) else g.get("net_funded_debt_ebitda"),
            "interest_coverage": round(icov, 1) if isinstance(icov, (int, float)) else None,
            "funded_solvency": funded_solv,
            # system of record: CRO fair value + debate forensics
            "sop_fair_value": r.get("sop_fair_value", ""), "sop_mos_pct": sop_mos,
            "price": price, "price_currency": r.get("price_currency") or val.get("price_currency"),
            "risk_reward": (r.get("risk_reward", "") or "")[:220],
            "debate_verdict": (r.get("verdict") or "").upper(), "debate_conviction": r.get("conviction"),
            "value_conviction": r.get("value_conviction"),
            "interrogator_score": iscore, "trajectory": r.get("trajectory", ""),
            "forensic_gate": gate,
            "numeric_gate": r.get("numeric_gate", ""),
            "numeric_gate_reasons": r.get("numeric_gate_reasons") or [],   # the FR rubric splits on the reason
            "record_as_of": str((r.get("valuation") or {}).get("as_of") or r.get("debated_at") or r.get("last_full_debate") or "")[:10],   # when the debate priced it
            "catalyst_status": r.get("catalyst_status", ""),
        }
        out.append(row)
    _asof = datetime.now().strftime("%Y-%m-%d")
    for x in out:
        x["as_of"] = _asof
    (bk["dir"] / bk["grade_input"]).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    # Director rotation ledger (best-effort; EMPTY on the maiden run - the prompt says so)
    try:
        write_director_ledger(bk["ledger_book"], bk["dir"] / bk["apex_file"],
                              E.FRONTEND_DIR / "public" / bk["tracking_local"])
    except Exception as _e:
        print(f"WARN: {bk['key']} ledger build failed ({_e})")
    prompt_txt = (f"AS OF {_asof} - every metric row in {bk['grade_input']} carries this date.\n\n"
                  + bk["director_prompt"])
    pa = bk["dir"] / bk["apex_file"]                   # feed-forward: prior MEASURED correlations
    if pa.exists():
        try:
            pc = json.load(open(pa, encoding="utf-8")).get("correlation") or {}
            if pc.get("avg_pairwise") is not None:
                fl_pairs = pc.get("flagged_pairs") or []
                lines = [f"  {p['a']}-{p['b']}: {p['corr']}" + (" [BREACH]" if p.get("breach") else "") for p in fl_pairs[:12]]
                prompt_txt += ("\n\nPRIOR-RUN MEASURED CORRELATIONS (2y weekly log returns; argue your shared-factor "
                               f"stress AGAINST these real numbers, do not merely assert 'barely co-move'). "
                               f"avg pairwise={pc.get('avg_pairwise')}, max={pc.get('max_pair')}. Pairs >=0.6:\n"
                               + ("\n".join(lines) if lines else "  (none >=0.6 last run)"))
        except Exception:
            pass
    if bk.get("macro_file"):                          # MINING ONLY (Sec.C.8) - ONE block, fail-open
        prompt_txt += _book_macro_block(bk)
    (bk["dir"] / bk["prompt_file"]).write_text(prompt_txt, encoding="utf-8")
    from collections import Counter as _C
    fs = _C(x["funded_solvency"] for x in out)
    regs = _C(x["chain_regime_worst"] for x in out)
    print(f"{bk['grade_input']}: {len(out)} names | forensic_gate={n_gate} growth_capex_fcf_negative={n_gcf} "
          f"balance_sheet_stale={n_stale}")
    print(f"  funded_solvency: {dict(fs)} | chain_regime_worst: {dict(regs)}")
    print(f"{bk['prompt_file']} written ({len(prompt_txt)} chars)")
    return len(out)


def book_numeric_gate(bk):
    """Run the shared numeric-integrity gate over ONE book's results subtree (the run() res_dir
    injection point - _numeric_gate.py itself is NOT edited). Records carry the typed valuation block
    from day one, so --legacy is unnecessary but accepted. Flags passthrough: --dry-run/--enforce/
    --final/--offline/--symbol <SYM>."""
    sys.path.insert(0, os.path.join(BK, "_opus_debate"))
    import _numeric_gate as NG
    only = None
    if "--symbol" in sys.argv:
        try:
            only = sys.argv[sys.argv.index("--symbol") + 1]
        except IndexError:
            only = None
    dry = "--dry-run" in sys.argv
    enforce = "--enforce" in sys.argv
    if dry == enforce:
        print(f"{bk['key']}-numeric-gate: pass exactly one of --dry-run (report only) or --enforce "
              f"(stamp records).")
        sys.exit(1)
    NG.run(dry_run=dry, legacy=("--legacy" in sys.argv), only_symbol=only,
           offline=("--offline" in sys.argv), enforce=enforce, final=("--final" in sys.argv),
           res_dir=bk["res"])


def book_csv(bk):
    """CSV of ONE book's Lane A apex (+ memo) - clone of fr_csv over the registry. Chain-flavored
    columns: chains/business_model/physical_anchor/cost_curve/contracting_reserve/capital_discipline
    + the deterministic metric fields + chain_regime + the split-era judgement fields
    (commodity_family/phase_fit/regime_fit - blank in the book that does not emit them); drops the
    value-only mos_agreement*/cro_only columns."""
    import csv
    apex = json.load(open(bk["dir"] / bk["apex_file"], encoding="utf-8"))
    picks = [p for p in apex.get("apex_basket", []) if isinstance(p, dict) and p.get("symbol")]
    chain_exp = apex.get("chain_exposure") or {}
    gin = {}
    if (bk["dir"] / bk["grade_input"]).exists():
        try:
            gin = {x["symbol"]: x for x in json.load(open(bk["dir"] / bk["grade_input"], encoding="utf-8"))}
        except Exception:
            gin = {}
    cols = ["rank", "symbol", "sector", "fr_score", "chains", "chain", "commodity_family",
            "business_model", "physical_anchor",
            "value_chain_position", "fr_thesis", "cost_curve", "contracting_reserve", "capital_discipline",
            "valuation_guard", "ebitda_margin_ttm", "ebitda_margin_band", "fcf_torque_10pct",
            "gm_trajectory", "rev_yoy", "fcf_margin",
            "commodity_beta_2y", "beta_benchmark", "ndebt_ebitda", "interest_coverage", "funded_solvency",
            "growth_capex_fcf_negative", "torque_leverage_quadrant", "balance_sheet_stale",
            "chain_regime", "regime_fit", "phase_fit", "headwind_justification", "sop_mos_pct",
            "forensic_gate", "numeric_gate",
            "exposure_axes", "chain_exposure_pct", "size_units_effective", "weight_pct", "corr_flag",
            "entry_plan", "thesis_break_px", "bear_fv_px",
            "debate_verdict", "debate_conviction", "catalyst_status", "sop_fair_value", "sop_breakdown",
            "risk_reward", "true_competitors", "bull_thesis", "bear_thesis", "sop_bull", "sop_bear",
            "consensus_delta", "moderator_conclusion", "interrogator_score", "trajectory", "interrogator_dossier"]
    rows = []
    for rank, p in enumerate(sorted(picks, key=lambda x: -(x.get("fr_score") or 0)), 1):
        sym = p["symbol"]
        r = {}
        if (bk["res"] / f"{sym}.json").exists():
            try:
                r = json.load(open(bk["res"] / f"{sym}.json", encoding="utf-8"))
            except Exception:
                r = {}
        doss = ""
        if (bk["doss"] / f"{sym}.md").exists():
            doss = (bk["doss"] / f"{sym}.md").read_text(encoding="utf-8")
        g = gin.get(sym, {})
        prim_chain = p.get("chain") or (p.get("chains") or [None])[0] or ""
        band = p.get("ebitda_margin_band", g.get("ebitda_margin_band", ""))
        rows.append({
            "rank": rank, "symbol": sym, "sector": p.get("sector", ""),
            "fr_score": p.get("fr_score", ""),
            "chains": "; ".join(p.get("chains", [])) if isinstance(p.get("chains"), list) else (p.get("chains", "") or ""),
            "chain": prim_chain, "commodity_family": p.get("commodity_family", ""),
            "business_model": p.get("business_model", "") or g.get("business_model", ""),
            "physical_anchor": p.get("physical_anchor", "") or g.get("physical_anchor", ""),
            "value_chain_position": p.get("value_chain_position", "") or g.get("value_chain_position", ""),
            "fr_thesis": p.get("thesis", ""), "cost_curve": p.get("cost_curve", ""),
            "contracting_reserve": p.get("contracting_reserve", ""),
            "capital_discipline": p.get("capital_discipline", ""),
            "valuation_guard": p.get("valuation_guard", ""),
            "ebitda_margin_ttm": p.get("ebitda_margin_ttm", g.get("ebitda_margin_ttm", "")),
            "ebitda_margin_band": (band or {}).get("band", "") if isinstance(band, dict) else (band or ""),
            "fcf_torque_10pct": p.get("fcf_torque_10pct", g.get("fcf_torque_10pct", "")),
            "gm_trajectory": p.get("gm_trajectory", g.get("gm_trajectory", "")),
            "rev_yoy": p.get("rev_yoy", g.get("rev_yoy", "")),
            "fcf_margin": p.get("fcf_margin", g.get("fcf_margin", "")),
            "commodity_beta_2y": p.get("commodity_beta_2y", g.get("commodity_beta_2y", "")),
            "beta_benchmark": g.get("beta_benchmark", ""),
            "ndebt_ebitda": p.get("ndebt_ebitda", g.get("ndebt_ebitda", "")),
            "interest_coverage": p.get("interest_coverage", g.get("interest_coverage", "")),
            "funded_solvency": p.get("funded_solvency", g.get("funded_solvency", "")),
            "growth_capex_fcf_negative": p.get("growth_capex_fcf_negative", g.get("growth_capex_fcf_negative", "")),
            "torque_leverage_quadrant": p.get("torque_leverage_quadrant", ""),
            "balance_sheet_stale": g.get("balance_sheet_stale", ""),
            "chain_regime": json.dumps(p.get("chain_regime", g.get("chain_regime", "")), ensure_ascii=False)
                            if isinstance(p.get("chain_regime", g.get("chain_regime")), dict)
                            else (p.get("chain_regime", g.get("chain_regime", "")) or ""),
            "regime_fit": p.get("regime_fit", ""), "phase_fit": p.get("phase_fit", ""),
            "headwind_justification": p.get("headwind_justification", ""),
            "sop_mos_pct": p.get("sop_mos_pct", g.get("sop_mos_pct", "")),
            "forensic_gate": p.get("forensic_gate", g.get("forensic_gate", "")),
            "numeric_gate": g.get("numeric_gate", ""),
            "exposure_axes": "; ".join(p["exposure_axes"]) if isinstance(p.get("exposure_axes"), list) else (p.get("exposure_axes", "") or ""),
            "chain_exposure_pct": chain_exp.get(prim_chain, ""),
            "size_units_effective": p.get("size_units_effective", ""), "weight_pct": p.get("weight_pct", ""),
            "corr_flag": p.get("corr_flag", ""), "entry_plan": p.get("entry_plan", ""),
            "thesis_break_px": p.get("thesis_break_px", ""), "bear_fv_px": p.get("bear_fv_px", ""),
            "debate_verdict": r.get("verdict", ""), "debate_conviction": r.get("conviction", ""),
            "catalyst_status": r.get("catalyst_status", ""), "sop_fair_value": r.get("sop_fair_value", ""),
            "sop_breakdown": r.get("sop_breakdown", ""), "risk_reward": r.get("risk_reward", ""),
            "true_competitors": ", ".join(g.get("true_competitors", [])) if isinstance(g.get("true_competitors"), list) else "",
            "bull_thesis": r.get("bull_thesis", ""), "bear_thesis": r.get("bear_thesis", ""),
            "sop_bull": r.get("sop_bull", ""), "sop_bear": r.get("sop_bear", ""),
            "consensus_delta": r.get("consensus_delta", ""),
            "moderator_conclusion": r.get("moderator_conclusion", ""),
            "interrogator_score": r.get("interrogator_score", ""), "trajectory": r.get("trajectory", ""),
            "interrogator_dossier": doss,
        })
    out = bk["dir"] / bk["csv_name"]
    with open(out, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for row in rows:
            w.writerow(row)
    mm = apex.get(bk["memo_key"], "")
    memo_out = bk["dir"] / f"{bk['key']}_apex_memo.txt"
    memo_out.write_text(
        mm if isinstance(mm, str) else json.dumps(mm, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"wrote {len(rows)} {bk['key']}-apex rows x {len(cols)} cols -> {out}")
    print(f"{bk['memo_key']} -> {memo_out}")
    return len(rows)


def book_publish(bk, push_gcs=False):
    """Stage ONE book's public Lane A payload (frontend/public/<payload_local>) AND maintain its
    live-forward NAV - clone of fr_publish over the registry.
    CONTRACT: the picks array key is `apex_basket` (the pre-staged nightly _mark_speculair_nav()
    tuple reads exactly that) and the embedded tracking key is bk["embed_key"]. NAV state files are
    NEVER blended with any other book or with Lane B (Do-NOT #1). Degraded-publish guards (Do-NOT
    #10): <6 picks, a chain-cap breach after post, or a failed GCS push after one retry => report and
    stop. --gcs pushes 3 files + readback."""
    import datetime as _dt
    PUB = E.FRONTEND_DIR / "public"
    apx = json.load(open(bk["dir"] / bk["apex_file"], encoding="utf-8"))
    # PUBLISH GATE (mirror of value_publish's): never publish an un-posted basket.
    if not apx.get(bk["post_stamp"]) and "--force" not in sys.argv:
        print(f"GUARD {bk['key']} publish gate: {bk['apex_file']} has NO {bk['post_stamp']} stamp - run "
              f"{bk['key']}-post first. Aborting (override: --force).")
        sys.exit(1)
    picks = [p for p in apx.get("apex_basket", []) if isinstance(p, dict) and p.get("symbol")]
    # Do-NOT #10: never publish degraded - a thin book is a report-and-stop, not a small payload.
    if len(picks) < 6:
        print(f"GUARD {bk['key']} publish: only {len(picks)} Lane A picks (<6) - DEGRADED, report and "
              f"stop (no payload written, no NAV chained, other books unaffected).")
        sys.exit(1)
    # Do-NOT #10: chain-cap breach after post = stop. Re-derive per-chain weight AND name count from
    # the FINAL weights (a 2-chain name counts toward both); weight tolerance 0.5pp for rounding.
    # The count cap (<=3/chain) cannot be fixed deterministically without changing membership (P1),
    # so a count breach stops HERE - the Director slate must be fixed and re-posted.
    caps = bk["chain_caps"]
    weights = apx.get("weights") or {}
    chain_w, chain_n = {}, {}
    for p in picks:
        for cid in (p.get("chains") or []):
            chain_w[cid] = chain_w.get(cid, 0.0) + (weights.get(p["symbol"], 0) * 100)
            chain_n[cid] = chain_n.get(cid, 0) + 1
    breaches = {cid: round(w, 2) for cid, w in chain_w.items() if w > caps["max_weight"] + 0.5}
    count_breaches = {cid: n for cid, n in chain_n.items() if n > caps["max_names"]}
    # EQUAL-WEIGHT REGIME - do NOT stop on a weight breach that is pure arithmetic. The post layer
    # stamps weight_basis="equal" when _post_common.EQUAL_WEIGHT_BOOKS is on, in which case the
    # published vector is 1/n and a chain's share is ONLY its seat count: 3 seats of 8 IS 37.5%,
    # over the 30% bound, on every conforming slate. The Director prompt explicitly allows up to
    # max_names per chain, so stopping here would block EVERY maiden publish for a non-reason -
    # and CLAUDE.md is explicit that all caps are advisory while equal weighting is on. A weight
    # breach is therefore only a real breach when the chain ALSO exceeds the name cap (caught
    # below) or when the book is genuinely size-weighted. The name cap always stops: it is a
    # membership error the post layer cannot fix without violating P1.
    _equal = any(str(p.get("weight_basis") or "") == "equal" for p in picks)
    if _equal:
        advisory = {cid: w for cid, w in breaches.items() if cid not in count_breaches}
        breaches = {cid: w for cid, w in breaches.items() if cid in count_breaches}
        for cid, w in sorted(advisory.items()):
            print(f"NOTE {bk['key']} publish: chain:{cid} is {w}% of published weight "
                  f"({chain_n.get(cid)} of {len(picks)} EQUAL seats, >{caps['max_weight']}%) - "
                  f"arithmetic under equal weighting, within the <={caps['max_names']}-name rule, "
                  f"NOT a publish stop. The weight bound binds again if EQUAL_WEIGHT_BOOKS is "
                  f"flipped off (a sizing change - score the cycle ledger first).")
    if breaches or count_breaches:
        print(f"GUARD {bk['key']} publish: chain cap breach AFTER post - weight {breaches} "
              f"(>{caps['max_weight']}%) / count {count_breaches} (>{caps['max_names']} names) - report "
              f"and stop; fix the Director slate / re-run {bk['key']}-post before publishing.")
        sys.exit(1)
    try:                                              # capture this run's Director decisions into the year ledger
        append_decision_history(bk["ledger_book"], apx)
    except Exception as _e:
        print(f"WARN: {bk['key']} decision-history capture failed ({_e})")
    track_in = [{**p, "conviction": p.get("fr_score", 0)} for p in picks]   # fr_score -> conviction log
    # PRICE-COVERAGE CHECK: off-scan members price via the _current_prices FMP fallback
    scan = gcs_io.gcs_read_json("scans/latest_global.json") or {}
    scan_syms = {s.get("symbol") for s in scan.get("stocks", []) if s.get("symbol")}
    off_scan = [p["symbol"] for p in picks if p["symbol"] not in scan_syms]
    print(f"off-scan members (FMP-quote fallback will price them): {off_scan}")
    try:
        dt = E._update_apex_tracking(track_in, push_gcs=False,
                                     gcs_path=bk["tracking_gcs"],
                                     local_name=bk["tracking_local"])
    except Exception as e:
        print(f"WARN: {bk['key']} tracking failed ({e})")
        dt = {}
    dtw = {}
    if weights:
        try:
            dtw = E._update_apex_tracking(track_in, push_gcs=False, weights=weights,
                                          gcs_path=bk["tracking_weighted_gcs"],
                                          local_name=bk["tracking_weighted_local"])
        except Exception as e:
            print(f"WARN: weighted {bk['key']} tracking failed ({e})")
    pos = {}
    tp = PUB / bk["tracking_local"]
    if tp.exists():
        try:
            pos = json.load(open(tp, encoding="utf-8")).get("positions", {})
        except Exception:
            pos = {}
    for p in picks:                                   # attach entry for per-pick perf in the card
        pp = pos.get(p["symbol"], {})
        if pp:
            p["entry_price"] = pp.get("entry_price")
            p["entry_date"] = pp.get("entry_date")
    # honest pool-quality banner (registry text - Lane A NAV steps weekly, Lane B is a tracker)
    uni = {}
    if (bk["dir"] / "universe.json").exists():
        try:
            uni = json.load(open(bk["dir"] / "universe.json", encoding="utf-8"))
        except Exception:
            uni = {}
    taxonomy_version = uni.get("taxonomy_version") or apx.get("taxonomy_version") or "2.0"
    n_debated = None
    pool_stats = {}
    gp = bk["dir"] / bk["grade_input"]
    if gp.exists():
        try:
            from collections import Counter as _C
            gin = json.load(open(gp, encoding="utf-8"))
            n_debated = len(gin)
            vc = _C((x.get("debate_verdict") or "?") for x in gin)
            regs = _C((x.get("chain_regime_worst") or "?") for x in gin)
            pool_stats = {
                "n_pool": len(gin), "verdict_counts": dict(vc), "chain_regime_counts": dict(regs),
                "taxonomy_version": taxonomy_version,
                "banner": bk["banner"]}
        except Exception:
            pool_stats = {}
    # BENCHMARK LINE (disruptor SMH/QQQ precedent, benchmarks swapped to this book's betas):
    # anchors persist in a SIDECAR, measured from first-stamp forward - no back-fill. NOT the
    # tracking file: _update_apex_tracking rebuilds that file from a fresh state dict earlier in
    # THIS function, so an anchor stored there is wiped and re-stamped at today's prices on every
    # publish (benchmark pinned at ~0% forever). The book return comes from the RETURNED tracking
    # summary - the state file carries nav/positions/history but never since_inception_pct.
    bench = {}
    try:
        legs = bk["benchmark_legs"]
        anch_f = bk["dir"] / "_benchmark_anchors.json"
        _bpx = E._current_prices(set(legs))
        _anch = None
        if anch_f.exists():
            try:
                _anch = json.load(open(anch_f, encoding="utf-8"))
            except Exception:
                _anch = None
        _have = all(_bpx.get(lg) for lg in legs)
        if not _anch and _have:
            _anch = {lg: _bpx[lg] for lg in legs}
            _anch["date"] = _dt.date.today().isoformat()
            anch_f.write_text(json.dumps(_anch, indent=2), encoding="utf-8")
            print(f"benchmark anchors stamped (measured from {_anch['date']} forward): "
                  + " ".join(f"{lg} {_anch[lg]}" for lg in legs))
        if _anch and _have and all(_anch.get(lg) for lg in legs):
            _bret = sum(w * 100 * (_bpx[lg] / _anch[lg] - 1) for lg, w in legs.items())
            _book = dt.get("since_inception_pct")
            bench = {"blend": bk["benchmark_label"], "measured_from": _anch.get("date"),
                     "benchmark_return_pct": round(_bret, 2),
                     "active_return_pct": round(_book - _bret, 2) if isinstance(_book, (int, float)) else None}
            print(f"benchmark: {bk['benchmark_label']} {_bret:+.2f}% since {_anch.get('date')} | book "
                  f"{_book if _book is not None else '?'}% | ACTIVE {bench['active_return_pct']}%")
    except Exception as _e:
        print(f"WARN: benchmark line failed ({_e})")
    out = {"apex_basket": picks, "runner_ups": apx.get("runner_ups", []),
           bk["memo_key"]: apx.get(bk["memo_key"], ""),
           bk["embed_key"]: dt, f"{bk['embed_key']}_weighted": dtw, "weights": weights,
           "stress_test": apx.get("stress_test"), "correlation": apx.get("correlation"),
           "exits": apx.get("exits"), "combined_caps": apx.get("combined_caps"),
           "chain_caps": apx.get("chain_caps"), "chain_exposure": apx.get("chain_exposure"),
           "risk_stance": apx.get("risk_stance"), "debt_cycle_phase": apx.get("debt_cycle_phase"),
           "regime_quadrant": apx.get("regime_quadrant"),
           "expected_horizon_months": apx.get("expected_horizon_months"),
           "pool_stats": pool_stats, "benchmark": bench,
           "generated_at": _dt.date.today().isoformat(),
           "engine": bk["engine"], "universe": n_debated,
           "taxonomy_version": taxonomy_version}
    (PUB / bk["payload_local"]).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{bk['key']}_publish: {len(picks)} apex + {len(out['runner_ups'])} runners | tracking nav={dt.get('nav')} "
          f"since={dt.get('since_inception_pct')}% open={dt.get('n_open')} closed={dt.get('n_closed')} inception={dt.get('inception_date')}")
    if push_gcs:
        import subprocess
        files = [(PUB / bk["payload_local"], bk["payload_gcs"]),
                 (PUB / bk["tracking_local"], bk["tracking_gcs"]),
                 (PUB / bk["tracking_weighted_local"], bk["tracking_weighted_gcs"])]
        failed = []
        for localf, key in files:
            if not localf.exists():
                continue
            ok = False
            for attempt in (1, 2):                     # Do-NOT #10: one retry, then report and stop
                try:
                    r = subprocess.run(f'gcloud storage cp "{localf}" "gs://screener-signals-carbonbridge/{key}"',
                                       shell=True, capture_output=True, text=True, timeout=120)
                    ok = (r.returncode == 0)
                    print(f"  GCS push {key} (attempt {attempt}): {'OK' if ok else 'FAILED ' + (r.stderr or '')[-140:]}")
                except Exception as e:
                    print(f"  GCS push {key} (attempt {attempt}) ERR: {e}")
                if ok:
                    break
            if not ok:
                failed.append(key)
        if failed:
            print(f"GUARD {bk['key']} publish: GCS push FAILED after one retry for {failed} - report and "
                  f"stop (the local payload is staged; other books unaffected).")
            sys.exit(1)
        # LIVE readback (the public URL can serve a stale cache right after a write)
        try:
            rb = subprocess.run(f'gcloud storage cat "gs://screener-signals-carbonbridge/{bk["payload_gcs"]}"',
                                shell=True, capture_output=True, text=True, timeout=120)
            if rb.returncode == 0:
                back = json.loads(rb.stdout)
                live_syms = [p.get("symbol") for p in back.get("apex_basket", []) if isinstance(p, dict)]
                print(f"  GCS LIVE readback: {len(live_syms)} apex symbols {live_syms}")
            else:
                print(f"  GCS LIVE readback FAILED: {(rb.stderr or '')[-140:]}")
        except Exception as e:
            print(f"  GCS LIVE readback ERR: {e}")
    return len(picks)


# -- Book Lane A debate workflow template (clone of _FR_WORKFLOW_TEMPLATE, book-parameterized:
#    __WORKFLOW_NAME__/__BOOK_NAME__/__DIR__/__SIGNAL_TYPE__/__KEY__/__BRIEF__ are substituted by
#    book_prep). chain_map + deterministic metrics in the bundle; typed valuation block [pipeline-v3
#    step 6b/7] emitted from day one so _numeric_gate works on these records; BATCH=8; NO
#    in-workflow Director - <key>-input builds the grade input AFTER the debates, then ONE Director
#    agent grades it, THEN <key>-skeptic kill-tiers the finalists (unlike the FR template this was
#    cloned from - FR has none by design, spec Sec.5; mining/fdt do NOT repeat that gap, see
#    _SKEPTIC_BOOKS). --
_BOOK_WORKFLOW_TEMPLATE = r"""export const meta = {
  name: '__WORKFLOW_NAME__',
  description: 'Weekly __BOOK_NAME__ Lane A debate (the chain map already produced competitors). Director runs separately after __KEY__-input.',
  phases: [{ title: 'Debate', model: '__DEBATE_MODEL__' }],
}
const DIR = '__DIR__'
const RES = DIR + '/results'
const SYMS = __SYMS__               // have a bundled FMP transcript (read local file)
const ONLINE_SYMS = __ONLINE_SYMS__ // no FMP transcript - agent fetches the latest one online

// -- PHASE 1 - DEBATE: Interrogator -> Architect (bull/bear + Sum-of-Parts) -> web verification -> CRO. --
// No Radar phase: the monthly chain map already produced true competitors. All names run as
// general-purpose agents so EVERY name (FMP + online) can web-verify its operating facts.
function debatePrompt(sym, online) {
  const BRIEF = '__BRIEF__'
  const step1 = online
    ? '1. Read ' + DIR + '/inputs/' + sym + '.json (fields metrics_str/sector/signal_type/company + chains/business_model/physical_anchor/commodity_revenue_share/chain_regime/resource_metrics/gates; metrics may include a SEGMENT REVENUE block). NO FMP transcript is bundled. FIRST try the paid FMP MCP tools via ToolSearch (keyword search e.g. "FMP earnings transcript", "FMP statements", "FMP news") for ' + sym + ' and its MOST RECENT earnings-call transcript and quarterly numbers; if FMP has nothing for this ticker, THEN use WebSearch + WebFetch to find the latest transcript / quarterly results / earnings release / management commentary / investor presentation (IR site, Tikr, Seeking Alpha, Investing.com, MarketScreener, plus the latest regulatory filing) - do NOT scrape press-release PDFs by shell. If genuinely nothing is findable, say so and reason from the fundamentals - never fabricate quotes or figures.\n'
    : '1. Read ' + DIR + '/inputs/' + sym + '.json (fields metrics_str/sector/signal_type + chains/business_model/physical_anchor/commodity_revenue_share/chain_regime/resource_metrics/gates; metrics may include a SEGMENT REVENUE block) and ' + DIR + '/transcripts/' + sym + '.txt.\n'
  return 'You run the COMPLETE multi-agent debate for ' + sym + ' as Claude Opus 5.6 - Interrogator, Architect, then CRO/Moderator - allocating REAL capital to a __BOOK_NAME__ Lane A name (a profitable operator in a physical value chain). Be skeptical and current-facts-driven; this is a sector where promoters live.\n' +
    step1 +
    '1b. LIVE PRICE (MANDATORY, BEFORE any valuation reasoning): if the metrics block does not state a current price, you MUST fetch the live quote via the FMP MCP tools (ToolSearch, keyword "FMP quote") and state the price + currency you are using. NEVER assume or infer where the stock trades - a fabricated price inverts the entire risk/reward. For dual-listed names state WHICH listing/currency your numbers are in.\n' +
    '2. INTERROGATOR: read ' + DIR + '/interrogator_system.txt; produce the full forensic dossier (8 sections + final "CREDIBILITY_SCORE: <1-5> | TRAJECTORY: <...>"); pay special attention to serial-diluter financing patterns, capacity/backlog inflation, and promoter language - the sector kill list. Write it to ' + DIR + '/dossiers/' + sym + '.md.\n' +
    '3. PEER COMPS: read ' + DIR + '/chain_map/' + sym + '.json (this name has assigned chain(s), value_chain_position and true_competitors) as the relative-value lever for the valuation below (skip if the file is absent).\n' +
    '4. ARCHITECT: read ' + DIR + '/architect_system.txt; produce bull_thesis and bear_thesis, AND a SUM-OF-PARTS valuation - value the business by its PARTS (segment SoP from the SEGMENT REVENUE block x peer multiples where present; else whole-company intrinsic via peer multiple / NAV where the asset base supports one), then apply overlays (net cash, announced asset-sales, royalty/streaming or recurring-service portfolios valued separately). The bear case MUST price the DOWNSIDE with NUMBERS, not assertions. Output sop_bull (favorable parts) and sop_bear (adverse parts, ASSUMING THE CHAIN REGIME TURNS AGAINST IT), each a per-share value + the parts breakdown.\n' +
    '5. OPERATING VERIFICATION (web, MANDATORY): identify the load-bearing operating facts for this chain (cost/unit-cost or gross-margin guidance, contracted volumes or backlog and its realized-price mechanics, reserve life or order book, named counterparties and dated milestones) and verify their CURRENT status as of today - FIRST the paid FMP MCP tools via ToolSearch ("FMP statements", "FMP news", "FMP earnings transcript"), then WebSearch/WebFetch for what FMP lacks. Where the deterministic proxy metrics DISAGREE with company-reported figures, say so explicitly. Also emit catalyst_status = FIRED | ARB | PENDING_HARD | SOFT_EXTENDED | UNVERIFIABLE for the record (it must NOT drive the verdict - Lane B owns catalysts). Dated evidence; never fabricate - a price or a contract without a source does not appear.\n' +
    '6. CRO/MODERATOR: read ' + DIR + '/moderator_system.txt; ' + BRIEF + ' RECONCILE sop_bull/sop_bear into a base-case sop_fair_value (+ sop_breakdown) and risk_reward (downside-to-break vs upside-to-fair); judge the operating position vs the verified figures; sanity-check the multiple against the chain_map true_competitors. Produce verdict (A/B/C), conviction (int 1-5), consensus_delta, valley_of_death, positioning_washout, forcing_function, moderator_conclusion. THEN, separately, value_conviction (int 1-5): the value case judged on valuation vs the SoP fair value + forensic quality ONLY. The two scores MUST be allowed to diverge.\n' +
    '6b. TYPED VALUATION BLOCK (MANDATORY - the numbers the pipeline checks and sizes on): distill your reconciliation into POINT NUMBERS per share, in the quote currency: bear_px (your adverse case - ONE number; your ranges stay in the prose), base_fv_px (base case), bull_px (favorable case), downside_floor_px (ONLY a structural floor - deal terms, net cash/share, tender; else null - a chart low or a dividend yield is NOT a floor), valuation_method ("sop"|"multiple"|"spread"|"recovery"), horizon_months (when the base case lands). ORDERING bear_px <= base_fv_px <= bull_px is REQUIRED. State LEVELS only: risk_reward ratios, expected-return %, and MoS % are COMPUTED BY THE PIPELINE from these numbers - any "N:1" or %-vs-% arithmetic you assert in prose will be overwritten by the computed values.\n' +
    '7. Write (Write tool) VALID, escaped JSON to ' + RES + '/' + sym + '.json with: symbol(="' + sym + '"), sector, signal_type(="__SIGNAL_TYPE__"), chains(array, from chain_map), business_model, value_chain_position, live_price(number - the price you actually used), price_currency, valuation({live_price, price_currency, quote_listing(="' + sym + '"), bear_px, base_fv_px, bull_px, downside_floor_px, valuation_method, horizon_months, as_of(today YYYY-MM-DD)} - the step-6b numbers), cost_curve_verified(one line: proxy vs company-reported figure, agree/disagree), gm_trajectory(one line: gross-margin direction on revenue direction, with the numbers), bull_thesis, bear_thesis, sop_bull, sop_bear, sop_fair_value, sop_breakdown, risk_reward, catalyst_status(EXACTLY one bare enum token: FIRED|ARB|PENDING_HARD|SOFT_EXTENDED|UNVERIFIABLE - NO prose), catalyst_status_note(the dated evidence prose), peer_comps_note, verdict, conviction, value_conviction(int), consensus_delta, valley_of_death, positioning_washout, forcing_function, moderator_conclusion, interrogator_score(int), trajectory, source(="' + (online ? 'opus___KEY___online' : 'opus___KEY___mod') + '"), transcript_source(="' + (online ? 'web' : 'fmp') + '").\n' +
    'Reply exactly: DONE'
}

const ALL = SYMS.map(s => ({ sym: s, online: false }))
  .concat(ONLINE_SYMS.map(s => ({ sym: s, online: true })))
log(`__BOOK_NAME__ Lane A debate over ${ALL.length} names (${SYMS.length} FMP + ${ONLINE_SYMS.length} online-fetch); Director runs separately after __KEY__-input.`)
phase('Debate')
const BATCH = 8   // rate-limit safety: run 8 web-heavy agents at a time (429s).
for (let b = 0; b < ALL.length; b += BATCH) {
  log(`Debate batch ${Math.floor(b / BATCH) + 1}/${Math.ceil(ALL.length / BATCH)} (names ${b + 1}-${Math.min(b + BATCH, ALL.length)} of ${ALL.length})`)
  await parallel(ALL.slice(b, b + BATCH).map(it => () => agent(
    debatePrompt(it.sym, it.online),
    { label: '__KEY__:' + it.sym + (it.online ? '(web)' : ''), phase: 'Debate', agentType: 'general-purpose', model: '__DEBATE_MODEL__' })))
}
// NO in-workflow Director: the Director grades the grade-input file, which `__KEY__-input` builds
// from THESE debate results AFTER this workflow (sequence: Workflow -> __KEY__-numeric-gate
// --enforce -> __KEY__-input -> Director agent -> __KEY__-skeptic -> Workflow -> __KEY__-post).
log('__BOOK_NAME__ debate complete (Director runs separately after __KEY__-input).')
return 'DONE'
"""

def export_debate_csv():
    """Write a CSV of every debated name in results_regime/ with the FULL output of every agent in the
    chain - Radar (peer_groups), Interrogator (dossier+score+trajectory), Architect (bull/bear+SoP),
    Catalyst verification (catalyst_status), CRO/Moderator (verdict/conviction/SoP reconcile/etc.), and
    the Director's per-name assessment - plus a companion director_memo .txt. UTF-8 BOM for Excel."""
    import csv
    res_dir, doss_dir, pg_dir = ROOT / "results_regime", ROOT / "dossiers", ROOT / "peer_groups"
    apex = {}
    apx = ROOT / "apex_basket_opus_regime.json"
    if apx.exists():
        try:
            apex = json.load(open(apx, encoding="utf-8"))
        except Exception:
            apex = {}
    director = {}
    for p in apex.get("apex_basket", []):
        if isinstance(p, dict) and p.get("symbol"):
            director[p["symbol"]] = {**p, "_role": "APEX"}
    for p in apex.get("runner_ups", []):
        if isinstance(p, dict) and p.get("symbol"):
            director[p["symbol"]] = {**p, "_role": "RUNNER_UP"}
        elif isinstance(p, str):
            director[p] = {"_role": "RUNNER_UP"}
    cols = ["symbol", "sector", "signal_type", "source", "transcript_source",
            "verdict", "conviction", *_GRADE_CSV_COLS, "catalyst_status", "sop_fair_value", "risk_reward",
            "trajectory", "interrogator_score",
            "director_role", "director_conviction", "director_thesis", "director_lane",
            "director_regime_fit", "director_exposure_axes",
            "radar_verdict", "radar_peers", "radar_relative_comps", "radar_rationale",
            "bull_thesis", "bear_thesis", "sop_bull", "sop_bear", "sop_breakdown",
            "consensus_delta", "valley_of_death", "positioning_washout", "forcing_function",
            "moderator_conclusion", "peer_comps_note", "interrogator_dossier"]
    rows = []
    for f in sorted(res_dir.glob("*.json")):
        try:
            r = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        sym = r.get("symbol") or f.stem
        doss = ""
        if (doss_dir / f"{sym}.md").exists():
            doss = (doss_dir / f"{sym}.md").read_text(encoding="utf-8")
        pg = {}
        if (pg_dir / f"{sym}.json").exists():
            try:
                pg = json.load(open(pg_dir / f"{sym}.json", encoding="utf-8"))
            except Exception:
                pg = {}
        dd = director.get(sym, {})
        rows.append({
            "symbol": sym, "sector": r.get("sector", ""), "signal_type": r.get("signal_type", ""),
            "source": r.get("source", ""), "transcript_source": r.get("transcript_source", ""),
            "verdict": r.get("verdict", ""), "conviction": r.get("conviction", ""), **_grade_csv(r),
            "catalyst_status": r.get("catalyst_status", ""), "sop_fair_value": r.get("sop_fair_value", ""),
            "risk_reward": r.get("risk_reward", ""), "trajectory": r.get("trajectory", ""),
            "interrogator_score": r.get("interrogator_score", ""),
            "director_role": dd.get("_role", ""), "director_conviction": dd.get("director_conviction", ""),
            "director_thesis": dd.get("thesis", ""), "director_lane": dd.get("lane", ""),
            "director_regime_fit": dd.get("regime_fit", ""),
            "director_exposure_axes": json.dumps(dd.get("exposure_axes", ""), ensure_ascii=False) if isinstance(dd.get("exposure_axes"), (list, dict)) else dd.get("exposure_axes", ""),
            "radar_verdict": pg.get("verdict", ""),
            "radar_peers": ", ".join(pg.get("peers", [])) if isinstance(pg.get("peers"), list) else "",
            "radar_relative_comps": pg.get("relative_comps", ""), "radar_rationale": pg.get("rationale", ""),
            "bull_thesis": r.get("bull_thesis", ""), "bear_thesis": r.get("bear_thesis", ""),
            "sop_bull": r.get("sop_bull", ""), "sop_bear": r.get("sop_bear", ""),
            "sop_breakdown": r.get("sop_breakdown", ""), "consensus_delta": r.get("consensus_delta", ""),
            "valley_of_death": r.get("valley_of_death", ""), "positioning_washout": r.get("positioning_washout", ""),
            "forcing_function": r.get("forcing_function", ""), "moderator_conclusion": r.get("moderator_conclusion", ""),
            "peer_comps_note": r.get("peer_comps_note", ""), "interrogator_dossier": doss,
        })
    out = ROOT / "speculair_debate_66.csv"
    with open(out, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for row in rows:
            w.writerow(row)
    (ROOT / "speculair_debate_66_director_memo.txt").write_text(apex.get("director_memo", ""), encoding="utf-8")
    print(f"wrote {len(rows)} rows x {len(cols)} cols -> {out}")
    print(f"director_memo -> {ROOT / 'speculair_debate_66_director_memo.txt'}")
    return len(rows)


# -- CHANGE-DETECTION CARRY-FORWARD (2026-07-01, methodology review OPS-P2) -------------------
# ~149 full Opus debates/week mostly re-derive unchanged conclusions (the run needs 2-3 resume
# cycles). Re-debate a name ONLY when something debate-relevant changed; otherwise CARRY the prior
# record forward with a deterministic freshness restamp. The money-bearing layers stay weekly:
# finalists (apex + runners, both books) ALWAYS re-debate, and both skeptic kill-tiers run fresh.
CARRY_MAX_AGE_D = 21          # hard staleness ceiling (synthesis tightened the audit's 28d)
CARRY_PRICE_MOVE = 0.10       # |move| beyond this since the prior debate -> re-debate
# AGE_U_CAP (2026-10-06): the ceiling above was DEAD until today - records carried no debated_at, so
# the age fell back to the file mtime, which every run rewrites (~7d, never > 21). With real dates,
# ~100 of 193 carried records were past it at once; re-debating them all in one run would 3-4x the
# Opus spend. So at most AGE_U_CAP age-triggered names per run (oldest first) re-debate; the rest
# carry with reason "age ceiling deferred" and queue for the next run. Specific triggers (new
# transcript, price move, PENDING_HARD, escalation) are NOT metered.
AGE_U_CAP = 20
# WASH-OUT (2026-10-06, Bruno - four-question CRO grade). A price-wait has an end: when the price
# reaches the level the committee named (typed entry_level_px on an AT_LEVEL record, or the Director's
# cro_add_px on an older B), or a B with NO named level has fallen WASHOUT_FALL since its debate price,
# the name gets a FULL debate that must RESOLVE the wait. When the level was reached: buy now / wait
# for proof / wait for the event / pass - never another price level. After a fall (review fix P1,
# 2026-10-06): a named level waits for its own price, so the fall alone never fires on it; a wait with
# no named level (an older B, a proof or an event wait) may name its first level or keep its event.
# WASHOUT_U_CAP bounds the Opus spend per run (a broad -10% week could trigger dozens of Bs); the
# overflow carries and re-triggers next week. Never routed to the Sonnet coverage refresh, which
# inherits the grade and so could never resolve it.
WASHOUT_FALL = 0.10
WASHOUT_U_CAP = 25


def _wo_level_num(x):
    """P7: parse an add level with the SAME parser derive_grade grades it with (_post_common._pos_num:
    'HK$35.8' -> 35.8, bool / non-positive -> None), so a string level can still fire its wash-out."""
    try:
        try:
            import _post_common as _pcm
        except ImportError:
            sys.path.insert(0, os.path.join(BK, "_opus_debate"))
            import _post_common as _pcm
        return _pcm._pos_num(x)
    except Exception:                                 # fail-open: numbers only
        return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) and x > 0 else None


def _washout_check(pr, sc, legacy_level=None):
    """The wash-out trigger for one prior record vs this week's scan quote, or None.
    Level: the record's own entry_level_px when the CRO answered AT_LEVEL (a level the CODE derived
    from the entry floor - entry_level_px_derived / FLOOR_REDERIVED - is not a CRO level: grade-derive
    re-letters that one on price by itself, P6), else the Director's legacy cro_add_px for a
    pre-four-question B; parsed like derive_grade parses it (P7). Unit guard: a level more than 5x
    away from the quote is a GBp/GBP slip and is ignored. Fall: a B whose scan price is >= 10% below
    the price its last real debate saw (_debate_price - never the carry restamp), and ONLY when the B
    has no named level or the price is at/below it (P1) - a price-wait waits for its own level."""
    if not isinstance(pr, dict):
        return None
    L = str(pr.get("verdict") or "").strip().upper()[:1]
    em = str(pr.get("entry_mode") or "").strip().upper()
    em_agent = str(pr.get("entry_mode_agent_orig") or em).strip().upper()
    typed = em in ("NOW", "AT_LEVEL", "ON_EVENT", "NONE")
    _gf = pr.get("grade_flags") if isinstance(pr.get("grade_flags"), list) else []
    code_level = pr.get("entry_level_px_derived") is not None or any(
        f in _gf for f in ("FLOOR_REDERIVED", "LEVEL_FAILS_FLOOR", "LEVEL_REPLACED", "LEVEL_MISSING_DERIVED"))
    # (a level the code REPLACED - floor or exit - is code-derived too: when the price reaches it,
    #  grade-derive re-letters the record by itself; no Opus wash-out debate is needed)
    level, src = None, ""
    if typed:
        if em == "AT_LEVEL" and em_agent == "AT_LEVEL" and not code_level:
            level, src = pr.get("entry_level_px"), "entry_level_px"
    elif L == "B" and legacy_level is not None:
        level, src = legacy_level, "cro_add_px"
    level = _wo_level_num(level) if level is not None else None
    now = sc.get("price") if isinstance(sc, dict) else None
    if not (isinstance(now, (int, float)) and not isinstance(now, bool) and now > 0):
        return None                                   # no quote -> no trigger (fail-open)
    if level is not None and not (0.2 < now / level < 5):
        level = None
    old = _debate_price(pr)
    fall_raw = (now / old - 1.0) * 100.0 if (old and 0.2 < now / old < 5) else None   # same unit guard
    fall = round(fall_raw, 1) if fall_raw is not None else None
    hit = level is not None and now <= level
    fell = (L == "B" and fall_raw is not None and fall_raw <= -WASHOUT_FALL * 100.0
            and (level is None or now <= level))
    if not (hit or fell):
        return None
    why = (f"price {now:g} reached the entry level {level:g} ({src})" if hit
           else f"price {now:g} is {abs(fall):.0f}% below the debate price {old:g}")
    return {"level": level, "level_source": src if hit else "fall_10pct", "price": now,
            "debate_price": old, "fall_pct": fall, "prior_letter": L or None,
            "prior_thesis_state": pr.get("thesis_state"), "prior_entry_mode": pr.get("entry_mode"),
            "washout_type": pr.get("washout_type"), "why": why}


FULL_REFRESH_D = 91           # T4: a seat gets a full re-underwrite at least quarterly (last_full_debate)

_FMP_STABLE = "https://financialmodelingprep.com/stable"
_HIST_CLOSE_CACHE, _REPORT_ROWS_CACHE = {}, {}


def _hist_close(sym, on_date):
    """FMP end-of-day close on or before `on_date` (YYYY-MM-DD): the full-debate price for a seat
    whose record predates the full_debate_px stamp (_seat_triggers #1). None on any failure."""
    key = (sym, on_date)
    if key in _HIST_CLOSE_CACHE:
        return _HIST_CLOSE_CACHE[key]
    px = None
    try:
        from datetime import timedelta as _td
        d0 = (datetime.fromisoformat(on_date) - _td(days=10)).strftime("%Y-%m-%d")
        rows = requests.get(f"{_FMP_STABLE}/historical-price-eod/light",
                            params={"symbol": sym, "from": d0, "to": on_date, "apikey": E.get_key("FMP_API_KEY")},
                            timeout=20).json()
        rows = [r for r in (rows if isinstance(rows, list) else [])
                if isinstance(r, dict) and str(r.get("date", ""))[:10] <= on_date and r.get("price")]
        if rows:
            px = float(max(rows, key=lambda r: r["date"])["price"])
    except Exception:
        px = None
    _HIST_CLOSE_CACHE[key] = px
    return px


def _report_rows(sym):
    """FMP reported-earnings rows for one symbol (_seat_triggers #2). [] on failure = no release
    trigger this run (fail-open: the seat keeps its normal route)."""
    if sym in _REPORT_ROWS_CACHE:
        return _REPORT_ROWS_CACHE[sym]
    rows = []
    try:
        got = requests.get(f"{_FMP_STABLE}/earnings",
                           params={"symbol": sym, "limit": 8, "apikey": E.get_key("FMP_API_KEY")}, timeout=20).json()
        rows = got if isinstance(got, list) else []
    except Exception:
        rows = []
    _REPORT_ROWS_CACHE[sym] = rows
    return rows


def _record_age_days(pr, pf):
    """Days since this record was last DEBATED (full/delta - stamped `debated_at` by lane-stamp from
    2026-10-06). Fallbacks: `date`, then `last_full_debate` (a carried record is at least that old),
    then the valuation as_of. A record with NO debate date at all is treated as infinitely old: the
    file mtime is never a debate date (every run rewrites carried files), and using it is exactly
    how the ceiling stayed dead for the oldest legacy records."""
    import time as _t
    for v in (pr.get("debated_at"), pr.get("date"), pr.get("last_full_debate"),
              (pr.get("valuation") or {}).get("as_of")):
        if v:
            try:
                return (_t.time() - datetime.fromisoformat(str(v)[:19]).timestamp()) / 86400
            except Exception:
                pass
    return float("inf")


def _debate_price(pr):
    """The price the last real debate priced against. valuation.live_price is written by full and
    delta debates and is NOT touched by the carry restamp (which rewrites the top-level live_price
    every week - measuring moves against that only ever saw the week-over-week move)."""
    for v in ((pr.get("valuation") or {}).get("live_price"), pr.get("price"),
              pr.get("current_price"), pr.get("live_price"), pr.get("entry_price")):
        if isinstance(v, (int, float)) and v > 0:
            return v
    return None


def _prior_compact_of(pr):
    """The compact prior_record a re-debated name's bundle carries (CONTINUITY 2026-07-08).
    Review fix P4 (2026-10-06): verdict / conviction / thesis_state / entry_mode / entry_level_px /
    entry_event are the COMMITTEE'S OWN ANSWER last time - the CRO inputs grade-derive kept in
    grade_basis.in, conviction_agent_orig and the letter those inputs map to - because template step 1c
    tells the CRO to inherit them. What the code published on top of that answer from the price or the
    quadrant entry floor (a derived letter, level or conviction cap, with its reason) rides separately
    in code_derived_from_price, labelled, so an obedient CRO never inherits a price-derived grade as
    its own answer. Older records (no four-question fields) show their stored values."""
    def _u(x):
        return str(x or "").strip().upper()
    b = pr.get("grade_basis") if isinstance(pr.get("grade_basis"), dict) else {}
    cur = [pr.get("thesis_state"), pr.get("entry_mode"), pr.get("entry_level_px"), pr.get("entry_event")]
    if isinstance(b.get("in"), list) and len(b["in"]) == 4 and cur == b.get("out"):
        ts_c, em_c, lvl_c, ev_c = b["in"]
    else:
        ts_c, em_c, lvl_c, ev_c = cur
    ts_u, em_u = _u(ts_c), _u(em_c)
    typed = (pr.get("verdict_source") == "derived" and ts_u in ("INTACT", "IMPAIRED", "BROKEN")
             and em_u in ("NOW", "AT_LEVEL", "ON_EVENT", "NONE"))
    if not typed:                                             # older / B13 / re-check record: its stored letter
        letter_c = pr.get("verdict")
    elif ts_u == "BROKEN" or em_u == "NONE":
        letter_c = "C"
    elif em_u == "NOW" and ts_u == "INTACT":
        letter_c = "A"
    elif em_u == "ON_EVENT" or (em_u == "AT_LEVEL" and ts_u == "INTACT"):
        letter_c = "B"
    else:                                                     # IMPAIRED + NOW/AT_LEVEL: the coerced letter
        letter_c = pr.get("verdict_structural") or pr.get("verdict")
    conv_c = pr.get("conviction_agent_orig") if pr.get("conviction_agent_orig") is not None else pr.get("conviction")
    wk_c = (("price" if em_u == "AT_LEVEL" else "proof" if ts_u == "IMPAIRED" else "event")
            if typed and letter_c == "B" and em_u in ("AT_LEVEL", "ON_EVENT") else None)
    code = None
    if pr.get("verdict_source") == "derived":
        gr = pr.get("grade_rederived") if isinstance(pr.get("grade_rederived"), dict) else {}
        moved = (_u(pr.get("verdict"))[:1] != _u(letter_c)[:1] or pr.get("conviction") != conv_c
                 or _u(cur[1]) != em_u or cur[2] != lvl_c or bool(gr))
        if moved:
            code = {"note": ("what the code published on top of the committee answer, from the price and the "
                             "entry floor - context only, never inherit it (the code re-derives it every run)"),
                    "verdict": pr.get("verdict"), "conviction": pr.get("conviction"),
                    "entry_mode": pr.get("entry_mode"), "entry_level_px": pr.get("entry_level_px"),
                    "wait_kind": pr.get("wait_kind"), "why": gr.get("why"),
                    "flags": pr.get("grade_flags") if isinstance(pr.get("grade_flags"), list) else []}
    return {
        "date": str(pr.get("debated_at") or pr.get("as_of") or pr.get("date") or "")[:10],
        "answer_source": "committee",                         # the fields below are the committee answer
        "verdict": letter_c, "conviction": conv_c,
        "value_conviction": pr.get("value_conviction"),
        "catalyst_status": pr.get("catalyst_status"),
        "sop_fair_value": pr.get("sop_fair_value"),
        "price_seen": pr.get("live_price") or pr.get("price") or pr.get("current_price"),
        "lane": pr.get("lane") or "", "source": pr.get("source") or "",
        "thesis": str(pr.get("moderator_conclusion") or "")[:600],
        # four-question grade (2026-10-06): what the committee answered last time (null on older
        # records - the CRO then picks values that imply the prior verdict)
        "thesis_state": ts_c, "thesis_test": pr.get("thesis_test"),
        "entry_mode": em_c, "entry_level_px": lvl_c, "entry_event": ev_c, "wait_kind": wk_c,
        "washout_type": pr.get("washout_type"),
        "verdict_structural": pr.get("verdict_structural"), "verdict_agent_orig": pr.get("verdict_agent_orig"),
        "conviction_agent_orig": pr.get("conviction_agent_orig"),
        "code_derived_from_price": code}


def _age_allowed(universe, prior_dir, seat_relevant, cap=AGE_U_CAP, skip=(), scan_by=None, legacy_levels=None):
    """The oldest `cap` names past CARRY_MAX_AGE_D whose ONLY trigger is age - the only ones the age
    ceiling may trigger this run (see AGE_U_CAP). Excluded so no slot is wasted: seats (re-debated
    weekly anyway), `skip` (B13 names - they never debate in this lane), forensic-ledger re-check
    records (own cadence), and names a cheap specific trigger will debate anyway (PENDING_HARD,
    escalation, price move vs the debate price). New-transcript names cannot be excluded here
    without resolving transcripts twice; a slot spent on one of those is the residual waste."""
    aged = []
    scan_by = scan_by or {}
    for sym in universe:
        if sym in seat_relevant or sym in skip:
            continue
        pf = prior_dir / f"{sym}.json"
        if not pf.exists():
            continue
        try:
            pr = json.load(open(pf, encoding="utf-8"))
        except Exception:
            continue
        if str(pr.get("source") or "") == "ledger_recheck":
            continue
        if str(pr.get("catalyst_status") or "").upper().startswith("PENDING_HARD") \
                or pr.get("escalate_full_debate") or (pr.get("coverage_update") or {}).get("escalate"):
            continue
        now_px, old_px = (scan_by.get(sym) or {}).get("price"), _debate_price(pr)
        if isinstance(now_px, (int, float)) and old_px and abs(now_px / old_px - 1) > CARRY_PRICE_MOVE:
            continue
        if _washout_check(pr, scan_by.get(sym) or {}, (legacy_levels or {}).get(sym)):
            continue                                  # a wash-out debates anyway (own WASHOUT_U_CAP slot)
        age = _record_age_days(pr, pf)
        if age > CARRY_MAX_AGE_D:
            aged.append((-age, sym))
    aged.sort()
    if len(aged) > cap:
        print(f"age ceiling: {len(aged)} record(s) older than {CARRY_MAX_AGE_D}d - re-debating the "
              f"oldest {cap} this run, {len(aged) - cap} deferred (AGE_U_CAP)")
    return {s for _, s in aged[:cap]}


def _book_record_age_days(r, rf, now):
    """Age in days of a FR/mining/FDT cached record from its own debate date (valuation.as_of,
    debated_at, last_full_debate); file mtime only as a last resort."""
    for v in ((r.get("valuation") or {}).get("as_of"), r.get("debated_at"), r.get("last_full_debate")):
        if v:
            try:
                return (now - datetime.fromisoformat(str(v)[:10])).days
            except Exception:
                pass
    try:
        return (now - datetime.fromtimestamp(rf.stat().st_mtime)).days
    except Exception:
        return 999


def _carry_or_debate(sym, sc, real_tx, prior_dir, seat_relevant, age_allowed=None, legacy_level=None,
                     live_px=None, hist_close_fn=None, report_rows_fn=None, value_seats=None,
                     second_opinion=None, fresh_requests=None, so_allowed=None, exit_breaches=None):
    """Return ("debate", reason, prior_record_or_None) or ("carry", reason, prior_record).
    The prior record rides along on the DEBATE branch too (2026-07-08 continuity fix) so prep can
    embed it in the input bundle - a re-debated name must know what it said last week.
    2026-07-10 (two-tier, Week 2): seat-relevant names NO LONGER short-circuit - the gate keeps
    evaluating the REAL triggers first, so prep can route: seat WITH a trigger -> FULL re-debate;
    seat with NO trigger -> reason "seat-relevant-only" -> DELTA mode (anchored weekly update - the
    fix for the memoryless-re-roll churn the 2026-07-07 forensics identified). Non-seat behavior is
    unchanged (trigger -> debate, no trigger -> carry). Deterministic; fail-open to debate."""
    if os.environ.get("FORCE_FULL_DEBATE"):
        return "debate", "FORCE_FULL_DEBATE", None
    pf = prior_dir / f"{sym}.json"
    if not pf.exists():
        return "debate", "new to universe", None
    try:
        pr = json.load(open(pf, encoding="utf-8"))
    except Exception:
        return "debate", "prior record unreadable", None
    is_seat = sym in seat_relevant
    # EXIT PRICE BREACH (2026-12-22): a value seat closed at or below the exit price fixed at purchase.
    # First, so the seat is always re-underwritten in full (never the light update) and the reason says why.
    if exit_breaches and sym in exit_breaches:
        _b = exit_breaches[sym]
        return "debate", f"exit price breached (closed {_b['first_close']:g} on {_b['first_date']}, exit price {_b['exit_px']:g})", pr
    # WASH-OUT (2026-10-06): the price the committee waited for arrived -> a FULL debate that resolves
    # the wait. Checked before every other trigger (and before seat-relevant-only), so a held seat is
    # re-underwritten in full, never a Sonnet delta, and the reason names the wash-out.
    wo = _washout_check(pr, sc, legacy_level)
    if wo:
        return "debate", f"wash-out arrived ({wo['why']})", pr
    cs = (pr.get("catalyst_status") or "").upper()
    if cs.startswith("PENDING_HARD"):
        return "debate", "prior catalyst PENDING_HARD (dated events move weekly)", pr
    # T6 - an escalation raised last cycle (a delta agent that wanted to flip the verdict, or a
    # coverage refresh that found something material) forces the full debate it asked for.
    if pr.get("escalate_full_debate") or (pr.get("coverage_update") or {}).get("escalate"):
        return "debate", "escalated last cycle (delta/coverage flagged a material change)", pr
    import time as _t
    # T4 - quarterly full refresh for seats: delta mode restamps the record weekly so the age ceiling
    # never fires on a held name; last_full_debate (stamped by every FULL underwrite) is the honest
    # age of the actual thesis work. Absent on pre-two-tier records -> skipped gracefully (the first
    # full debate under the new schema starts the clock).
    lfd = pr.get("last_full_debate")
    if is_seat and lfd:
        try:
            lfd_age = (_t.time() - datetime.fromisoformat(str(lfd)[:19]).timestamp()) / 86400
            if lfd_age > FULL_REFRESH_D:
                return "debate", f"quarterly full refresh (last full underwrite {lfd_age:.0f}d ago)", pr
        except Exception:
            pass
    # T4b / T7 (2026-11-12 reliability review, _seat_triggers #4 + #5). The value book is followed with
    # real money, yet its held seats were the least-examined names in the pool (a delta a week, a full
    # underwrite only at 91 days: DUE.DE sat 78 days). A VALUE seat now re-underwrites in full at
    # least every ST.VALUE_SEAT_FULL_D days, and ANY seat the second model repriced, disagreed with or
    # materially corrected since its last full debate re-underwrites so the correction is checked
    # rather than dropped. Both only schedule analysis - they never move a seat, weight or grade.
    if value_seats and sym in value_seats:
        _why = ST.value_seat_refresh(pr, datetime.now().strftime("%Y-%m-%d"))
        if _why:
            return "debate", _why, pr
    # 2026-11-19: a NON-seat name qualifies too when the pickup found an evidence-backed dispute
    # (refuted thesis, disputed input, newer dated fact) and it won one of the capped slots (so_allowed).
    if second_opinion and (is_seat or sym in (so_allowed or ())):
        _why = ST.second_opinion_trigger(pr, second_opinion.get(sym))
        if _why:
            return "debate", _why, pr
    # FRESH-VIEW REQUEST (2026-11-12): the value post layer (or the value Director) asked for a full
    # debate before this name can be seated - a carried record is no current view for a new purchase.
    # Without this a runner-up stays in delta mode indefinitely and could never earn its seat.
    if fresh_requests and sym in fresh_requests and not _pc_has_fresh_view(pr):
        return "debate", f"fresh view requested ({str(fresh_requests[sym])[:90]})", pr
    # new transcript since the prior debate. FIX 2026-07-11 (first tier-select run: seats-delta=0):
    # prior records never carry transcript_date (the debate schema doesn't write it), so the old
    # `latest > prior_tx=""` comparison fired for EVERY name with any transcript at all - spurious
    # full re-debates that defeated delta mode on its maiden run. Correct semantic: a transcript is
    # only NEW if it postdates the prior DEBATE - the prior debate already read anything older.
    # 2026-10-06: lane-stamp now writes `transcript_date` (the newest call the debate was GIVEN) onto
    # every full/delta/refresh record and carries preserve it, so the first branch below finally
    # fires. The date fallbacks are restamped every run (carry rewrites as_of), so on their own a
    # call missed once was never picked up again.
    if real_tx:
        latest = max((t.get("date") or "") for t in real_tx)
        prior_ref = str(pr.get("transcript_date") or "")[:10] \
            or str(pr.get("debated_at") or pr.get("as_of") or pr.get("date") or "")[:10] \
            or str((pr.get("valuation") or {}).get("as_of") or "")[:10]
        if not prior_ref:
            # pre-two-tier records carry NO date field at all - the file mtime is when the record
            # was written, and the prior debate had access to anything published before then
            prior_ref = datetime.fromtimestamp(pf.stat().st_mtime).strftime("%Y-%m-%d")
        if latest and prior_ref and latest > prior_ref:
            return "debate", f"new transcript {latest} (prior debate {prior_ref})", pr
    # RESULTS RELEASE (2026-10-19, _seat_triggers #2): a seat whose company reported after its last
    # full debate re-underwrites in full - from the FMP reported-earnings dates, so it fires even
    # where FMP carries no call transcript (9980.HK / 267260.KS never could before).
    if is_seat:
        try:
            _rd = ST.last_report_date((report_rows_fn or _report_rows)(sym), datetime.now().strftime("%Y-%m-%d"))
        except Exception:
            _rd = None
        _why = ST.release_trigger(pr, _rd)
        if _why:
            return "debate", _why, pr
    # price move vs the price the prior debate saw (2026-10-06: the DEBATE price - the old chain
    # read the top-level live_price, which every carry restamps, so cumulative drift was invisible:
    # WING sat 45% off its debate price, PETR4.SA 25%, and stale carried records then failed G1A)
    # 2026-10-19 (_seat_triggers #1): for a SEAT, the price of its last FULL debate - delta agents
    # restate valuation.live_price weekly, so INTU sat +19% above its full debate while this read
    # +5.6%. Seats also get a live quote (prep passes live_px) instead of the possibly-stale scan.
    now_px = live_px if isinstance(live_px, (int, float)) and live_px > 0 else sc.get("price")
    old_px, _px_src = ST.full_debate_price(pr, sym, is_seat, hist_close_fn or _hist_close, _debate_price)
    if isinstance(now_px, (int, float)) and isinstance(old_px, (int, float)) and old_px > 0:
        mv = abs(now_px / old_px - 1)
        if mv > CARRY_PRICE_MOVE:
            if is_seat:
                return "debate", (f"price moved {mv * 100:.0f}% since the last full debate "
                                  f"(> {CARRY_PRICE_MOVE * 100:.0f}%; reference: {_px_src})"), pr
            return "debate", f"price moved {mv * 100:.0f}% (> {CARRY_PRICE_MOVE * 100:.0f}%)", pr
    if is_seat:
        return "debate", "seat-relevant-only", pr    # no real trigger -> DELTA mode under tiering
    # age ceiling LAST, so a name with a specific trigger is labelled by it (and is never metered)
    age_d = _record_age_days(pr, pf)
    if age_d > CARRY_MAX_AGE_D:
        if age_allowed is None or sym in age_allowed:
            return "debate", f"record {age_d:.0f}d old (> {CARRY_MAX_AGE_D}d ceiling)", pr
        return "carry", f"age ceiling deferred ({age_d:.0f}d old; AGE_U_CAP={AGE_U_CAP}/run)", pr
    return "carry", "no debate-relevant change", pr


# ── PREP SAFETY (2026-11-12 reliability review) ──────────────────────────────────────────────────
# Two failures on 2026-11-10 cost a week's publish and nearly a held seat:
#   (1) THREE weekly runs shared this working directory. A forced prep archived results_regime/
#       under a run that was still debating; that run guard-stopped and never published.
#   (2) prep archives the prior run FIRST and reads its live inputs AFTER. gcs_io.gcs_read_json gives
#       up after 15 s and returns None for a timeout exactly as for a missing file, so on a slow link
#       `baskets` became {} with no error: the Director ledger said "HELD NOW (0)" and ROCK, a live
#       position the screen no longer listed, was dropped from the universe without a word.
# Both are closed here. prep now (a) refuses to start while another run is in flight, and (b) reads
# and validates every live input BEFORE it moves a single file - a failure stops with nothing changed.
RUN_LOCK_H = 24                       # a run that started within this window and has not published is "in flight"
RUN_STATE = ROOT / "_run_state.json"

# SCREEN CHECKS (2026-11-28, Bruno, after the Week 48 basket audit). Three independent checks of the
# 235 basket names found that the screen's discount SIZE ranks nothing: of 42 names it called >80%
# undervalued none held, and the biggest claims were broken inputs - CTVA's spin-off (2026-10-01) left
# pre-spin cash flows against the post-spin price, SNDK's 8:1 split (2026-11-20) was not rescaled, KD
# counted amortisation twice. The screen does pick the cheap side of the market (blind control test:
# median +6% vs -4.5% for matched non-basket names), so it stays the net; these checks only stop its
# right tail from buying debate slots and tell the committee which inputs to distrust.
# Advisory only: they reorder intake and add a note to the bundle, never a grade, weight or seat.
SCREEN_FV_FLAG_X = 3.0                # a screen fair value above this multiple of the price is unverified
CORP_ACTION_LOOKBACK_D = 450          # splits / spin-offs this recent make the per-share history suspect
SCREEN_PRICE_BAND = (0.67, 1.5)       # screen price vs live quote outside this band -> flag
SCREEN_TAGS = {"apex", "value_apex", "value_drawdown", "neglect_orphan", "quality_discount",
               "fresh_crash", "second_opinion", "requested"}     # universe tags that are not screen baskets


def _corp_actions(syms, fmp_key, lookback_d=CORP_ACTION_LOOKBACK_D, today=None):
    """{SYM: [{date, kind, ratio}]} for splits and spin-offs inside the lookback, from FMP /stable/splits
    (its splitType carries "spin-off" as well as "stock-split"). {} for a name on any failure."""
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta
    if not fmp_key or not syms:
        return {}
    cutoff = ((today or datetime.now()) - timedelta(days=lookback_d)).strftime("%Y-%m-%d")

    def one(s):
        try:
            r = requests.get("https://financialmodelingprep.com/stable/splits",
                             params={"symbol": s, "apikey": fmp_key}, timeout=20).json()
        except Exception:
            return s, []
        out = []
        for e in (r if isinstance(r, list) else []):
            d = str(e.get("date") or "")[:10]
            if d >= cutoff:
                out.append({"date": d, "kind": str(e.get("splitType") or "split"),
                            "ratio": f"{e.get('numerator')}:{e.get('denominator')}"})
        return s, out

    with ThreadPoolExecutor(max_workers=8) as ex:
        return {s: v for s, v in ex.map(one, sorted(syms)) if v}


def _num(v):
    """Plain number for agent-facing text: 397,100 / 39.86 / 9.135 - never 3.971e+05."""
    a = abs(v)
    return f"{v:,.0f}" if a >= 1000 else (f"{v:,.2f}" if a >= 10 else f"{v:,.4g}")


def _screen_checks(sym_meths, meth_src, retired, live_px, corp):
    """Per-name screen-data warnings -> ({SYM: [plain sentences]}, implausible_only set).
    implausible_only = every live screen basket the name sits in prices it above SCREEN_FV_FLAG_X x
    its price, so nothing but the screen's least trustworthy claim brought it in."""
    fv = {}
    for meth, b in (meth_src or {}).items():
        if meth in retired:
            continue
        for p in (b.get("picks", b) if isinstance(b, dict) else b) or []:
            if isinstance(p, dict) and p.get("symbol"):
                fv.setdefault(p["symbol"], []).append((meth, p.get("fair_value"), p.get("price")))
    notes, implausible_only = {}, set()
    for s in sym_meths:
        msgs, ratios = [], []
        for meth, f, px in fv.get(s, []):
            if isinstance(f, (int, float)) and isinstance(px, (int, float)) and px > 0 and f > 0:
                x = f / px
                ratios.append(x)
                if x > SCREEN_FV_FLAG_X:
                    msgs.append(f"the {meth} screen puts fair value at {_num(f)} against a screen price of "
                                f"{_num(px)} ({x:.1f}x). Treat that figure as unverified: check one-off gains, "
                                f"debt and minority interests, the share count and the currency before using it.")
        if ratios and all(x > SCREEN_FV_FLAG_X for x in ratios):
            implausible_only.add(s)
        for a in corp.get(s, []):
            msgs.append(f"a {a['kind']} took effect on {a['date']} (ratio {a['ratio']}). Per-share history and "
                        f"any screen figure built from it before that date may not be comparable - adjust or "
                        f"value the business as it stands after the event.")
        lp = live_px.get(str(s).upper())
        spx = next((px for _, _, px in fv.get(s, []) if isinstance(px, (int, float)) and px > 0), None)
        if isinstance(lp, (int, float)) and lp > 0 and spx:
            r = spx / lp
            if not (SCREEN_PRICE_BAND[0] <= r <= SCREEN_PRICE_BAND[1]):
                msgs.append(f"the screen's price ({_num(spx)}) is {abs(r - 1) * 100:.0f}% away from the live "
                            f"quote ({_num(lp)}) - a split, corporate action or unit/currency error is likely.")
        if msgs:
            notes[s] = msgs
    return notes, implausible_only


def _screen_checks_block(msgs):
    """The bundle text the debate agents read (appended to metrics_str)."""
    if not msgs:
        return ""
    return ("\n\n=== SCREEN DATA CHECKS (automatic; the screen's numbers below did not pass a plausibility "
            "check - verify against primary sources, never use them as given) ===\n"
            + "\n".join(f"- {m}" for m in msgs))


def _read_live_json(path, tries=3, cat_timeout=420):
    """(obj, how) for one live GCS object: the normal reader with retries, then `gcloud storage cat`
    (which kept working at ~5 KB/s on 2026-11-10 when the 15-second HTTP read did not).
    (None, "unreadable") when every route fails - the caller decides whether that is fatal."""
    import time as _t
    import subprocess as _sp
    for i in range(tries):
        try:
            obj = gcs_io.gcs_read_json(path)
        except Exception:
            obj = None
        if obj:
            return obj, ("gcs" if i == 0 else f"gcs, attempt {i + 1}")
        _t.sleep(2 * (i + 1))
    try:
        r = _sp.run(f'gcloud storage cat "gs://{gcs_io.GCS_BUCKET}/{path}"', shell=True,
                    capture_output=True, timeout=cat_timeout)
        if r.returncode == 0 and r.stdout:
            return json.loads(r.stdout.decode("utf-8")), "gcloud storage cat"
    except Exception:
        pass
    return None, "unreadable"


def _symbols_of(rows):
    return [p.get("symbol") for p in (rows or []) if isinstance(p, dict) and p.get("symbol")]


def _pc_has_fresh_view(pr):
    """_post_common.has_fresh_view without a module-level import (the post layers live in ROOT)."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    import _post_common as _pc
    return _pc.has_fresh_view(pr)


def _mark_run_stage(stage, state_path=None):
    """Record how far this week's run got (2026-11-30). The state file used to say "prep" forever, so a
    finished run and a dead one looked the same. "published" (written by value-publish, the last step
    of the two main books) releases the run-lock outright. Best-effort: never raises."""
    sp = Path(state_path) if state_path else RUN_STATE
    try:
        st = json.load(open(sp, encoding="utf-8"))
        st["stage"] = stage
        st["stage_at"] = datetime.now().isoformat(timespec="seconds")
        sp.write_text(json.dumps(st), encoding="utf-8")
    except Exception:
        pass


def _run_in_flight(now=None, state_path=None, published_path=None, window_h=RUN_LOCK_H):
    """Reason string when another weekly run started inside the window and has not published, else None.
    "Published" = the staged frontend baskets file is newer than that run's start (publish_to_frontend
    writes it just before the GCS push). Pure apart from two stat/reads, so it is unit-testable."""
    sp = Path(state_path) if state_path else RUN_STATE
    pp = Path(published_path) if published_path else (E.FRONTEND_DIR / "public" / "speculair_baskets.json")
    try:
        st = json.load(open(sp, encoding="utf-8"))
        started = datetime.fromisoformat(str(st.get("started_at"))[:19])
    except Exception:
        return None                                    # no state, or unreadable -> nothing to protect
    if st.get("stage") == "published":
        return None                                    # that run finished (2026-11-30 stage marker)
    now = now or datetime.now()
    age_h = (now - started).total_seconds() / 3600
    if age_h < 0 or age_h > window_h:
        return None
    try:
        if datetime.fromtimestamp(pp.stat().st_mtime) > started:
            return None                                # that run reached publish - it is finished
    except Exception:
        pass
    return (f"a weekly run started {age_h:.1f}h ago (pid {st.get('pid')}, {st.get('started_at')}), "
            f"last stage '{st.get('stage')}' at {st.get('stage_at') or st.get('started_at')}, "
            f"and has not published")


GEMINI_ROOT = Path(r"C:\Users\Bruno\Documents\Speculair")     # same root as gemini_confirm/export_week.py


def _second_opinion_blocks(root=None, confirmations=None, run_pickup=True):
    """{symbol: second-opinion block} from the latest collected Gemini week (2026-11-12).
    First collects the newest hand-off week if the Antigravity routine finished it (GEMINI_DONE.json)
    but nobody ran the pickup (no CONFIRMATION_RESULTS.json) - the pickup was a manual step and weeks 44
    and 45 were never collected, so their corrections were lost. Best-effort throughout: a missing
    folder, a failed pickup or an unreadable file means "no second opinion this run", never a stop."""
    import subprocess as _sp
    root = Path(root) if root else GEMINI_ROOT
    conf = Path(confirmations) if confirmations else (ROOT / "gemini_confirmations.json")
    if run_pickup:
        try:
            weeks = [p for p in root.glob("*/Week *") if (p / "picks.json").exists()]
            wd = max(weeks, key=lambda p: (p.parent.name, int(p.name.split()[-1]))) if weeks else None
            if wd is not None and (wd / "GEMINI_DONE.json").exists() and not (wd / "CONFIRMATION_RESULTS.json").exists():
                r = _sp.run([sys.executable, os.path.join(BK, "gemini_confirm", "pickup_week.py"),
                             "--week-dir", str(wd), "--no-push"], capture_output=True, text=True, timeout=420,
                            encoding="utf-8", errors="replace")
                tail = [ln for ln in (r.stdout or "").splitlines() if ln.strip()][-2:]
                print(f"second opinion: collected the uncollected Gemini week {wd.name} -> "
                      + (" | ".join(tail) if r.returncode == 0 and tail else f"pickup FAILED (exit {r.returncode}) " + (r.stderr or "").strip()[-300:]))
            elif wd is not None and not (wd / "GEMINI_DONE.json").exists():
                print(f"second opinion: Gemini has not finished {wd.name} - using the last collected week")
        except Exception as _e:
            print(f"WARN second opinion: pickup of the latest Gemini week failed ({_e})")
    out = {}
    try:
        d = json.load(open(conf, encoding="utf-8"))
    except Exception:
        print("second opinion: no collected Gemini verdicts on file")
        return out
    for sym, e in (d.get("picks") or {}).items():
        b = ST.second_opinion_block(e, d.get("week"), d.get("generated_at"), d.get("model"))
        if b:
            out[sym] = b
    _c = {}
    for b in out.values():
        _c[b["status"]] = _c.get(b["status"], 0) + 1
    print(f"second opinion: {d.get('week')} collected {str(d.get('generated_at'))[:10]} - {len(out)} verdict(s) "
          + " | ".join(f"{k} {v}" for k, v in sorted(_c.items())))
    return out


def _prep_live_inputs():
    """Read and validate every live input prep depends on. Returns the dict, or exits(1) having changed
    NOTHING. SPECULAIR_ALLOW_DEGRADED_PREP=1 downgrades the stop to a FAIL-LOUD warning (attended use only)."""
    want = (("mp", "scans/methodology_picks.json"), ("baskets", "scans/speculair_baskets.json"),
            ("value_apex", "scans/speculair_value_apex.json"),
            ("apex_tracking", "scans/speculair_apex_tracking.json"),
            ("value_tracking", "scans/speculair_value_tracking.json"))
    live, how, problems = {}, {}, []
    for key, path in want:
        obj, src = _read_live_json(path)
        live[key], how[key] = (obj if isinstance(obj, dict) else {}), src
        if not isinstance(obj, dict) or not obj:
            problems.append(f"{path} is unreadable")
    if live["mp"] and not live["mp"].get("methodologies"):
        problems.append("scans/methodology_picks.json has no methodologies")
    apex_syms = _symbols_of(live["baskets"].get("apex_basket"))
    if live["baskets"] and not apex_syms:
        problems.append("scans/speculair_baskets.json has an empty regime book")
    v = live["value_apex"]
    value_syms = _symbols_of(v.get("apex_basket") or v.get("apex"))
    if v and not value_syms:
        problems.append("scans/speculair_value_apex.json has an empty value book")
    for key in ("apex_tracking", "value_tracking"):
        if live[key] and not isinstance(live[key].get("positions"), dict):
            problems.append(f"{key} carries no positions table")
    live["apex_syms"], live["value_syms"] = apex_syms, value_syms
    live["apex_positions"] = sorted((live["apex_tracking"].get("positions") or {}).keys())
    live["value_positions"] = sorted((live["value_tracking"].get("positions") or {}).keys())
    print("prep preflight: live inputs " + ", ".join(f"{k}={how[k]}" for k, _ in want))
    if problems:
        msg = ("GUARD prep preflight: the live book could not be read - " + "; ".join(problems)
               + ". NOTHING was archived or changed.")
        if os.environ.get("SPECULAIR_ALLOW_DEGRADED_PREP") == "1":
            print("FAIL-LOUD WARN: " + msg + " Continuing because SPECULAIR_ALLOW_DEGRADED_PREP=1 - "
                  "the Director ledger and the held-seat union WILL be incomplete.")
        else:
            print(msg + " STOP - fix the connection and re-run prep.")
            try:
                RUN_STATE.unlink()
            except OSError:
                pass
            sys.exit(1)
    for book, seats, pos in (("regime", apex_syms, live["apex_positions"]),
                             ("value", value_syms, live["value_positions"])):
        if seats and pos and set(seats) != set(pos):
            print(f"WARN prep preflight: {book} book and its tracking disagree - published seats "
                  f"{sorted(set(seats) - set(pos))} are not tracked, tracked positions "
                  f"{sorted(set(pos) - set(seats))} are not published. Both sets enter the universe.")
    print(f"prep preflight: OK - regime book {len(apex_syms)} seat(s) {apex_syms} | "
          f"value book {len(value_syms)} seat(s) {value_syms}")
    return live


def prep():
    E.load_api_keys()
    # RUN LOCK + PREFLIGHT (2026-11-12) - before the self-clean, so a refusal or a failed read leaves
    # the working directory exactly as it was. See PREP SAFETY above.
    _busy = _run_in_flight()
    if _busy:
        if os.environ.get("SPECULAIR_TAKEOVER") == "1":
            print(f"TAKEOVER: {_busy} - proceeding because SPECULAIR_TAKEOVER=1 (that run is treated as dead).")
        else:
            print(f"GUARD prep run-lock: {_busy}. Re-running prep now would archive its records from under "
                  f"it (the 2026-11-10 triple-run collision). NOTHING was changed. STOP. If that run is "
                  f"dead, re-run with SPECULAIR_TAKEOVER=1.")
            sys.exit(1)
    RUN_STATE.write_text(json.dumps({"started_at": datetime.now().isoformat(timespec="seconds"),
                                     "pid": os.getpid(), "stage": "prep"}), encoding="utf-8")
    live = _prep_live_inputs()
    # SELF-CLEAN (2026-06-06): archive the PRIOR run's debate outputs so the Director only ever sees
    # ONE coherent debate pass. Mixing vintages (today's post-fix debates + last week's, built on
    # different metrics/universe) let stale or data-quality-contaminated theses win apex slots. Keeps
    # the previous run in _opus_debate/_archive_prev/ for one cycle (apex-rotation comparison), then
    # overwrites. The workflow-resume retry path does NOT call prep, so a mid-run re-invoke is safe.
    import shutil
    # PARTIAL-RUN GUARD (2026-07-01): a crash-then-re-prep used to overwrite _archive_prev (the last
    # GOOD week) with the crashed run's partial shards - both observed incidents (06-21, 06-28) would
    # have destroyed the good context on restart. A run only counts as COMPLETED when its apex JSON
    # exists alongside results_regime/; a partial tree goes to _archive_partial_<n>/ (capped at 2,
    # oldest pruned) and _archive_prev is left UNTOUCHED.
    apx = ROOT / "apex_basket_opus_regime.json"
    res = ROOT / "results_regime"
    has_results = res.exists() and any(res.iterdir())
    completed = has_results and apx.exists()
    if has_results and not completed:
        partials = sorted(ROOT.glob("_archive_partial_*"))
        for old in partials[:-1]:                      # keep at most 1 prior partial + this new one
            shutil.rmtree(old, ignore_errors=True)
        n = 1 + max([int(p.name.rsplit("_", 1)[-1]) for p in partials if p.name.rsplit("_", 1)[-1].isdigit()] or [0])
        arch = ROOT / f"_archive_partial_{n}"
        arch.mkdir(parents=True, exist_ok=True)
        print(f"prep self-clean: PARTIAL prior run (results present, apex missing) -> {arch.name}; "
              f"_archive_prev (last completed run) left untouched.")
    else:
        arch = ROOT / "_archive_prev"
        if arch.exists() and completed:
            shutil.rmtree(arch, ignore_errors=True)
        arch.mkdir(parents=True, exist_ok=True)
        if completed:
            print("prep self-clean: prior run COMPLETED -> archived to _archive_prev.")
    for sub in ("results_regime", "dossiers"):
        src = ROOT / sub
        if src.exists() and any(src.iterdir()):
            shutil.move(str(src), str(arch / sub))
        (ROOT / sub).mkdir(parents=True, exist_ok=True)
    if apx.exists():
        shutil.move(str(apx), str(arch / "apex_basket_opus_regime.json"))
    print(f"archived prior debate outputs -> {arch}")

    # PRIMARY SOURCE: the raw 11-methodology production screen (methodology_picks.json) - the
    # FULL opportunity set, re-read every week. Sourcing from the *curated* speculair_baskets.json
    # instead created a SHRINK LOOP: each run only re-debated last week's survivors, so the universe
    # degenerated over time (observed 2026-06-06: 8 methodologies, 15 names, apex=1 after a partial
    # 01:03 write). The raw screen breaks that loop. We still UNION-in the current apex (held names)
    # so a live position is never dropped just because it aged out of the raw screen.
    mp = live["mp"]                                    # validated by the preflight, read BEFORE the archive
    meth_src = mp.get("methodologies", {})
    print(f"raw screen methodology_picks.json: last_updated={mp.get('last_updated')} "
          f"methodologies={len(meth_src)}")
    sym_meths = {}
    # RETIRED SCREENS (2026-07-21 apex-reassessment, Bruno's decision): fundamental_momentum bled
    # -14.1% YTD while every cash-earnings family printed +10-17%; the production scan still emits
    # it, but it no longer feeds the debate universe, the intake, or the published baskets. The
    # scan-side screen is deliberately untouched (production job stays as-is; retirement is
    # consumption-side). A name also carried by any OTHER methodology still enters via that one.
    # graham_revised joined 2026-11-28 (Bruno, Week 48 basket audit): 0 of 30 entries held up in any of
    # three independent checks, 24 of 30 claimed >80% undervalued, and its names were the worst group after
    # debate (33% graded a pass). A name also in another basket still enters through that one.
    RETIRED_METHS = {"fundamental_momentum", "graham_revised"}
    for meth, b in meth_src.items():
        if meth in RETIRED_METHS:
            continue
        for p in (b.get("picks", b) if isinstance(b, dict) else b) or []:
            if isinstance(p, dict) and p.get("symbol"):
                sym_meths.setdefault(p["symbol"], []).append(meth)
    baskets = live["baskets"]
    # Fallback: if the raw screen is unexpectedly thin, also fold in the curated baskets so a
    # transient screen problem can't starve the debate.
    if len(sym_meths) < 40:
        print(f"WARN: raw screen only yielded {len(sym_meths)} names - folding in curated baskets")
        for meth, b in baskets.get("per_methodology_baskets", {}).items():
            if meth in RETIRED_METHS:
                continue
            for p in (b.get("picks", b) if isinstance(b, dict) else b) or []:
                if isinstance(p, dict) and p.get("symbol"):
                    sym_meths.setdefault(p["symbol"], []).append(meth)
    for p in baskets.get("apex_basket", []):
        if p.get("symbol"):
            sym_meths.setdefault(p["symbol"], []).append("apex")
    # HELD VALUE SEATS (2026-07-28). The union above covers the REGIME apex only, so a value-book seat
    # that aged out of the raw screen entered no universe, got no debate, and left the value Director
    # grading it on last week's numbers with no record to check - NTES did exactly that on 2026-07-27
    # (absent from the 184-name screen, absent from the regime apex, so absent from value_grade_input
    # entirely while still holding a seat). A name you own is re-underwritten, full stop.
    try:
        _vapex = live["value_apex"]
        _vheld = [p.get("symbol") for p in
                  (list(_vapex.get("apex_basket") or _vapex.get("apex") or [])
                   + list(_vapex.get("runner_ups") or [])) if isinstance(p, dict) and p.get("symbol")]
        _vadded = [s for s in _vheld if s not in sym_meths]
        for s in _vheld:
            sym_meths.setdefault(s, []).append("value_apex")
        if _vadded:
            print(f"held value seats unioned into the universe: {len(_vadded)} not otherwise screened {_vadded}")
    except Exception as _e:
        print(f"WARN: could not union the held value seats ({_e}) - a value holding may go un-underwritten")
    # TRACKED POSITIONS (2026-11-12): the published book and its NAV tracking can disagree (a publish
    # that staged one file and hung on the next). A position that is being tracked is OWNED, so it is
    # underwritten whichever file names it - ROCK fell out of the universe on 2026-11-10 because only
    # the published book was consulted, and that read had failed.
    _held_all = (set(live["apex_syms"]) | set(live["apex_positions"])
                 | set(live["value_syms"]) | set(live["value_positions"]))
    _tadded = sorted(s for s in _held_all if s not in sym_meths)
    for s in sorted(set(live["apex_positions"]) - set(live["apex_syms"])):
        sym_meths.setdefault(s, []).append("apex")
    for s in sorted(set(live["value_positions"]) - set(live["value_syms"])):
        sym_meths.setdefault(s, []).append("value_apex")
    if _tadded:
        print(f"tracked positions unioned into the universe: {_tadded}")
    # SECOND-OPINION NAMES (2026-11-21, Bruno: "how to make claude consider them?"). A non-seat name that
    # wins a second-opinion re-debate slot must be IN the universe, or the slot is wasted: the universe is
    # rebuilt from this week's screen, and names like VOLO.ST came in through an intake lane that may not
    # pick them again. Only the slot winners are added (never the deferred ones), tagged second_opinion.
    _so_early = None
    try:
        _so_early = _second_opinion_blocks()
        _so_pre, _ = ST.second_opinion_allowed(_so_early, ROOT / "_archive_prev" / "results_regime", _held_all)
        _so_add = sorted(s for s in _so_pre if s not in sym_meths)
        for s in _so_add:
            sym_meths.setdefault(s, []).append("second_opinion")
        if _so_add:
            print(f"second-opinion names unioned into the universe: {_so_add} (not in this week's screen; "
                  f"kept for their re-debate slot)")
    except Exception as _e:
        print(f"WARN: second-opinion union skipped ({_e}) - slot winners outside the screen will not be re-debated")
    # MANUAL DEBATE REQUESTS (2026-11-30, Bruno: "i want to add them to the next round"). Names listed in
    # _debate_requests.json get one full debate even when no live screen carries them (the retired
    # momentum basket's names, for instance). A request is spent once the name has a full debate dated on
    # or after `requested_on`, so a re-run of prep keeps it and later weeks ignore it. Advisory only:
    # a debate record, never a seat, weight or grade.
    manual_requests = {}
    try:
        _mr = json.load(open(ROOT / "_debate_requests.json", encoding="utf-8")) or {}
        _mr_on = str(_mr.get("requested_on") or "")[:10]
        for _s, _why in (_mr.get("requests") or {}).items():
            try:
                _done = str(json.load(open(ROOT / "_archive_prev" / "results_regime" / f"{_s}.json",
                                           encoding="utf-8")).get("last_full_debate") or "")[:10]
            except Exception:
                _done = ""
            if _done and _mr_on and _done >= _mr_on:
                continue
            manual_requests[_s] = str(_why or "requested")
            sym_meths.setdefault(_s, []).append("requested")
        if manual_requests:
            print(f"manual debate requests: {len(manual_requests)} name(s) added for one full debate "
                  f"{sorted(manual_requests)}")
    except FileNotFoundError:
        pass
    except Exception as _e:
        print(f"WARN manual debate requests skipped ({_e})")
    _uncovered_held = sorted(s for s in _held_all if s not in sym_meths)
    if _uncovered_held:                                # cannot happen after the unions above - fail loud if it does
        print(f"FAIL-LOUD WARN: held seat(s) missing from the debate universe: {_uncovered_held}")
    else:
        print(f"held-seat coverage: all {len(_held_all)} held name(s) across both books are in the universe")

    scan, _scan_how = _read_live_json("scans/latest_global.json")
    if not scan:
        scan = json.load(open("../frontend/public/latest_global.json", encoding="utf-8"))
        print("FAIL-LOUD WARN: scans/latest_global.json unreadable from GCS - using the local copy "
              f"(scan_date {str(scan.get('scan_date'))[:10]}); prices and fundamentals may be a scan behind")
    scan_by_sym = {s.get("symbol"): s for s in scan.get("stocks", []) if s.get("symbol")}

    # -- VALUE DRAWDOWN INTAKE (2026-07-01, methodology review VB-P3 / SB#10) --------------------
    # The value book re-weights a priced-quality pool that (proven) contains no value alpha; the
    # evidence says the return lives in a DIFFERENTLY-COMPOSED funnel. Union a deterministic
    # quality-in-drawdown slice: positive FCF margin + (ROIC>=8% or quality>=0.55) + >=5y history,
    # trading >=25% off the 1y high AND in the bottom 15% of the 52w range (the scan's horizon -
    # the audit wanted 2y; 1y is what the scan carries, stated honestly). Hard cap 20/week in CODE
    # (red-team condition). Most weeks 0-3 names; a sector de-rate transforms the book - by design.
    VD_CAP = 20
    _vd = []
    for _s0 in scan.get("stocks", []):
        _sym0, _px, _yh = _s0.get("symbol"), _s0.get("price"), _s0.get("year_high")
        if not _sym0 or _sym0 in sym_meths:
            continue
        if not (isinstance(_px, (int, float)) and isinstance(_yh, (int, float)) and _yh > 0):
            continue
        _dd = _px / _yh - 1
        if _dd > -0.25:
            continue
        _prox = _s0.get("proximity_52wk")
        if not (isinstance(_prox, (int, float)) and _prox <= 0.15):
            continue
        _fm, _q, _roic = _s0.get("fcf_margin"), _s0.get("quality_score"), _s0.get("roic_avg")
        if not (isinstance(_fm, (int, float)) and _fm > 0):
            continue
        if not ((isinstance(_roic, (int, float)) and _roic >= 0.08)
                or (isinstance(_q, (int, float)) and _q >= 0.55)):
            continue
        if (_s0.get("years_history") or 0) < 5:
            continue
        _vd.append((_dd, -(_q or 0), _sym0))
    _vd.sort()                                            # deepest drawdown first, quality tiebreak
    _vd_syms = [t[2] for t in _vd[:VD_CAP]]
    for _sym0 in _vd_syms:
        sym_meths.setdefault(_sym0, []).append("value_drawdown")
    if _vd_syms:
        print(f"value-drawdown intake: {len(_vd_syms)} quality-in-drawdown names (cap {VD_CAP}): {_vd_syms}")
    else:
        print("value-drawdown intake: 0 qualified (no quality names >=25% down at the range bottom this week)")

    # -- NEGLECT-ORPHAN INTAKE (2026-07-17, funnel-gap fix) --------------------------------------
    # The 12 methodology screens rank on REPORTED fundamentals and the G2a gate (correctly) drops
    # structural breaks from the earnings baskets - so the neglect archetype (a recent spin/IPO
    # orphan with IFRS-5-noised headlines, a resolved B13 event name the crowd abandoned, or a
    # zero-coverage US business) had literally NEVER reached the debate: 0 of 366 input bundles
    # carried structural_break before this lane. The lane bypasses the RANKINGS only - the
    # debate/interrogator does the underwriting the screens can't, and every downstream gate
    # (skeptic w/ its own neglect attack, numeric gate, forensics, moat teeth) applies in full.
    # Three deterministic sources, priority-ordered; hard cap in CODE on FRESH underwrites only
    # (already-debated lane names re-enter as ~free carries, so the backlog drains ~NG_CAP/week
    # and names graduate out as the orphan window closes or a methodology basket adopts them):
    #   1. resolved B13 seats (resolution_type FIRED_*, <=90d) - post-event orphans the system
    #      already knows; the value window opens exactly when the event crowd leaves;
    #   2. dated-IPO/spin orphans: structural_break with an ipo_YYYY-MM reason 6-18 months old,
    #      USD mcap $300M-$15B (megacaps are not neglected; share_count_jump reasons are
    #      buyback/split artifacts and deliberately NOT used), positive gross profit;
    #   3. US coverage deserts: target_analyst_count == 0 (zero PTs printed last quarter -
    #      None = the scan didn't measure it, SKIPPED never guessed; self-activates once the
    #      field serializes), real fundamentals, share-class tickers excluded ('-' suffix:
    #      BF-B-style false deserts where FMP tracks the other class).
    import re as _ng_re
    NG_CAP = 3
    _ng, _ng_seen = [], set()
    _now = datetime.now()

    def _ng_add(sym, prio, why):
        if sym and sym not in sym_meths and sym not in _ng_seen:
            _ng_seen.add(sym)
            _ng.append((prio, sym, why))

    try:  # 1. B13-resolution handoff
        _trk = json.load(open(ROOT.parent / "_basket13_tracker.json", encoding="utf-8"))
        for _e in _trk.get("entries", []):
            _r = _e.get("resolution") or {}
            if not str(_r.get("resolution_type") or "").startswith("FIRED"):
                continue
            try:
                _age_d = (_now - datetime.strptime(_r["resolution_date"], "%Y-%m-%d")).days
            except Exception:
                continue
            if 0 <= _age_d <= 90:
                _ng_add(_e.get("symbol"), (0, _age_d, 0), f"b13-resolved {_r.get('resolution_type')} {_age_d}d")
    except Exception as _e:
        print(f"WARN: neglect intake could not read the B13 tracker ({_e}) - handoff leg skipped")

    for _s0 in scan.get("stocks", []):  # 2. dated-IPO/spin orphans
        _sym0 = _s0.get("symbol")
        if not _sym0 or not _s0.get("structural_break"):
            continue
        _m = _ng_re.search(r"ipo_(\d{4})-(\d{2})$", str(_s0.get("structural_break_reason") or ""))
        if not _m:
            continue
        _age_mo = (_now.year - int(_m.group(1))) * 12 + (_now.month - int(_m.group(2)))
        if not (6 <= _age_mo <= 18):
            continue
        _mc_usd = (_s0.get("market_cap") or 0) * (_s0.get("fx_to_price") or 1)  # scan mcap is LOCAL ccy
        if not (300e6 <= _mc_usd <= 15e9):
            continue
        if (_s0.get("gross_profit") or 0) <= 0:
            continue
        _profitable = 1 if ((_s0.get("fcf_margin") or 0) > 0 or (_s0.get("piotroski") or 0) >= 5) else 0
        _ng_add(_sym0, (1, -_profitable, -_mc_usd), f"ipo-orphan {_age_mo}mo")

    for _s0 in scan.get("stocks", []):  # 3. US coverage deserts (inert until target_analyst_count ships)
        _sym0 = _s0.get("symbol")
        if not _sym0 or _s0.get("country") != "US" or "-" in _sym0:
            continue
        if _s0.get("target_analyst_count") != 0:
            continue
        _mc = _s0.get("market_cap") or 0
        if not (500e6 <= _mc <= 20e9):
            continue
        if not ((_s0.get("fcf_margin") or 0) > 0 and (_s0.get("piotroski") or 0) >= 5):
            continue
        _ng_add(_sym0, (2, -_mc, 0), "coverage-desert 0 PTs")

    _ng.sort()
    _ng_old = [t for t in _ng if (RES / f"{t[1]}.json").exists()]      # carries: ~free, no cap
    _ng_new = [t for t in _ng if not (RES / f"{t[1]}.json").exists()][:NG_CAP]
    for _prio, _sym0, _why in _ng_old + _ng_new:
        sym_meths.setdefault(_sym0, []).append("neglect_orphan")
    if _ng_old or _ng_new:
        print(f"neglect-orphan intake: {len(_ng_new)} fresh (cap {NG_CAP}, {len(_ng)} qualified) "
              f"+ {len(_ng_old)} carried: "
              + ", ".join(f"{s} [{w}]" for _, s, w in (_ng_new + _ng_old)))
    else:
        print("neglect-orphan intake: 0 qualified this week")

    # -- FRESH-CRASH INTAKE (2026-07-17, screen-ceiling fix pt 1) --------------------------------
    # The value-drawdown intake requires the 52w-range BOTTOM (prox<=0.15) - i.e. late-stage
    # grinds. A quality name that just BROKE 20%+ off its high but hasn't reached range-bottom is
    # invisible to it, and the dislocation window (washout, pain trade) is exactly when value-5
    # setups price. Trigger: quality floor + >=20% off the high + >=15% below its OWN 50d (a
    # fresh break, not a long grind) + NOT at range bottom (VD owns that). Empty most weeks by
    # construction - it exists for the weeks that matter.
    FC_CAP = 2
    _fc = []
    for _s0 in scan.get("stocks", []):
        _sym0 = _s0.get("symbol")
        if not _sym0 or _sym0 in sym_meths:
            continue
        _px, _yh, _s50 = _s0.get("price"), _s0.get("year_high"), _s0.get("sma50")
        if not (isinstance(_px, (int, float)) and isinstance(_yh, (int, float)) and _yh > 0
                and isinstance(_s50, (int, float)) and _s50 > 0):
            continue
        _dd = _px / _yh - 1
        if _dd > -0.20 or (_px / _s50 - 1) > -0.15:
            continue
        _prox = _s0.get("proximity_52wk")
        if isinstance(_prox, (int, float)) and _prox <= 0.15:
            continue                                   # range-bottom = the VD intake's territory
        if (_s0.get("roic_avg") or 0) < 0.12 or (_s0.get("piotroski") or 0) < 5:
            continue
        if (_s0.get("years_history") or 0) < 5 or _s0.get("structural_break"):
            continue
        if ((_s0.get("market_cap") or 0) * (_s0.get("fx_to_price") or 1)) < 300e6:
            continue
        _fc.append((_dd, _sym0, f"{_dd:.0%} off high, {(_px / _s50 - 1):.0%} vs 50d"))
    _fc.sort()                                         # deepest fresh break first
    _fc_old = [t for t in _fc if (RES / f"{t[1]}.json").exists()]
    _fc_new = [t for t in _fc if not (RES / f"{t[1]}.json").exists()][:FC_CAP]
    for _, _sym0, _w in _fc_old + _fc_new:
        sym_meths.setdefault(_sym0, []).append("fresh_crash")
    if _fc_old or _fc_new:
        print(f"fresh-crash intake: {len(_fc_new)} fresh (cap {FC_CAP}, {len(_fc)} qualified) "
              f"+ {len(_fc_old)} carried: "
              + ", ".join(f"{s} [{w}]" for _, s, w in (_fc_new + _fc_old)))
    else:
        print("fresh-crash intake: 0 qualified (no quality name freshly broken this week)")

    # -- COMPOUNDER-DISCOUNT INTAKE (2026-07-17, screen-ceiling fix pt 2) ------------------------
    # The 12 screens rank on MAXIMUM cheapness - which correlates with eroding moats the CRO's
    # moat-cap then (correctly) disqualifies. We select for the thing we later veto, and never
    # select for the INTERSECTION a value-5 requires: durable quality AT a real-but-moderate
    # discount. This lane inverts the ordering: quality first (sustained ROIC, non-contracting
    # margins, clean operations/history), then a 15-50% band on >=2 INDEPENDENT valuation models
    # (extreme cheapness is the trap signature and is deliberately NOT rewarded). The grader is
    # untouched - this changes what reaches the judges, never how they judge.
    CD_CAP = 3
    # graham_revised_mos left out 2026-11-28 with the basket (see RETIRED_METHS)
    _CD_MODELS = ("dcf_fcff_mos", "epv_mos", "owner_earnings_mos",
                  "rd_capitalized_dcf_mos", "iv15_deep_value_mos")
    _cd = []
    for _s0 in scan.get("stocks", []):
        _sym0 = _s0.get("symbol")
        if not _sym0 or _sym0 in sym_meths:
            continue
        _roic = _s0.get("roic_avg") or 0
        if _roic < 0.15:
            continue
        if (_s0.get("gross_margin_trend") or "") == "contracting":
            continue
        if (_s0.get("piotroski") or 0) < 6:
            continue
        if (_s0.get("years_history") or 0) < 5 or _s0.get("structural_break"):
            continue
        if (_s0.get("forward_eps_growth") or 0) <= -0.25:
            continue
        _nb = sum(1 for _f in _CD_MODELS
                  if isinstance(_s0.get(_f), (int, float)) and 0.15 <= _s0.get(_f) <= 0.50)
        if _nb < 2:
            continue
        if ((_s0.get("market_cap") or 0) * (_s0.get("fx_to_price") or 1)) < 300e6:
            continue
        _cd.append((-_nb, -_roic, _sym0, f"roic {_roic:.0%}, {_nb} models 15-50%"))
    _cd.sort()                                         # most model agreement, then highest ROIC
    _cd_old = [t for t in _cd if (RES / f"{t[2]}.json").exists()]
    _cd_new = [t for t in _cd if not (RES / f"{t[2]}.json").exists()][:CD_CAP]
    for _t in _cd_old + _cd_new:
        sym_meths.setdefault(_t[2], []).append("quality_discount")
    if _cd_old or _cd_new:
        print(f"compounder-discount intake: {len(_cd_new)} fresh (cap {CD_CAP}, {len(_cd)} qualified) "
              f"+ {len(_cd_old)} carried: "
              + ", ".join(f"{t[2]} [{t[3]}]" for t in (_cd_new + _cd_old)))
    else:
        print("compounder-discount intake: 0 qualified this week")

    # SCREEN CHECKS (2026-11-28): plausibility of the screen's own numbers, see SCREEN_FV_FLAG_X.
    # Best-effort: any failure leaves every name unflagged and prep carries on unchanged.
    screen_notes, screen_implausible = {}, set()
    try:
        _fk = E.get_key("FMP_API_KEY")
        _sc_live = _numeric_core.fetch_live_quotes(sorted(sym_meths), fmp_key=_fk)
        _sc_corp = _corp_actions(sorted(sym_meths), _fk)
        screen_notes, screen_implausible = _screen_checks(sym_meths, meth_src, RETIRED_METHS, _sc_live, _sc_corp)
        _fvx = sorted(s for s, m in screen_notes.items() if any("screen puts fair value" in x for x in m))
        _ca = sorted(_sc_corp)
        _pm = sorted(s for s, m in screen_notes.items() if any("away from the live quote" in x for x in m))
        print(f"screen checks: {len(screen_notes)} name(s) flagged | fair value >{SCREEN_FV_FLAG_X:g}x price: "
              f"{len(_fvx)} (only support: {len(screen_implausible)}) | split/spin-off in {CORP_ACTION_LOOKBACK_D}d: "
              f"{_ca} | screen price off live: {_pm} | live quotes {len(_sc_live)}/{len(sym_meths)}")
    except Exception as _e:
        print(f"WARN screen checks skipped ({_e}) - no plausibility notes this week")

    # SEAT-RELEVANT finalists (apex + runners, BOTH books) always re-debate - the money layer stays weekly.
    seat_relevant = set()
    for p in list(baskets.get("apex_basket") or []) + list(baskets.get("runner_ups") or []):
        s = p.get("symbol") if isinstance(p, dict) else p
        if s:
            seat_relevant.add(s)
    _vb = live["value_apex"]
    for p in list(_vb.get("apex") or _vb.get("apex_basket") or []) + list(_vb.get("runner_ups") or []):
        s = p.get("symbol") if isinstance(p, dict) else p
        if s:
            seat_relevant.add(s)
    seat_relevant |= set(live["apex_positions"]) | set(live["value_positions"])   # tracked = owned
    # VALUE SEATS (2026-11-12): the names actually seated in the value book (published or tracked) -
    # NOT its runner-ups. These get the monthly full re-underwrite (_seat_triggers #4).
    value_seats = set(live["value_syms"]) | set(live["value_positions"])
    # SECOND OPINION (2026-11-12, _seat_triggers #5): pick up any finished Gemini week that was never
    # collected (weeks 44 and 45 never were), then load the latest verdicts so a repricing or a
    # material correction forces a full re-debate and rides into that debate's bundle.
    second_opinion = _so_early if _so_early is not None else _second_opinion_blocks()
    # EXIT PRICE SET AT PURCHASE (2026-12-22): daily closes since purchase + the live quote.
    _exit_br = {s: v for s, v in _value_exit_status(refresh=True, track=live.get("value_tracking") or None).items() if v.get("status") == "breached"}
    # FRESH-VIEW REQUESTS written by the last value-post: names that need a full debate before they
    # can be seated. Requested names are treated as seat-relevant so they are never metered out.
    fresh_requests = {}
    try:
        fresh_requests = (json.load(open(ROOT / "_fresh_view_requests.json", encoding="utf-8")) or {}).get("requests") or {}
    except Exception:
        fresh_requests = {}
    for _s, _why in manual_requests.items():          # same guaranteed-slot path as a fresh-view request
        fresh_requests.setdefault(_s, "requested by Bruno: " + _why)
    if fresh_requests:
        seat_relevant |= set(fresh_requests)
        print(f"fresh-view requests: {len(fresh_requests)} name(s) queued for a full debate {sorted(fresh_requests)}")
    # WASH-OUT legacy levels (2026-10-06): before the four-question schema the only machine-readable add
    # level is the Director's cro_add_px on a B seat (regime + value books). Used by _washout_check
    # ONLY for records with no typed entry_mode; a typed AT_LEVEL record carries its own level.
    _legacy_levels = {}
    for p in list(baskets.get("apex_basket") or []) + list(_vb.get("apex_basket") or _vb.get("apex") or []):
        if not isinstance(p, dict) or not p.get("symbol"):
            continue
        _lv = p.get("cro_add_px")
        if isinstance(_lv, (int, float)) and not isinstance(_lv, bool) and _lv > 0 \
                and str(p.get("cro_verdict") or "B").strip().upper()[:1] == "B":
            _legacy_levels.setdefault(p["symbol"], float(_lv))
    prior_res_dir = ROOT / "_archive_prev" / "results_regime"
    prior_doss_dir = ROOT / "_archive_prev" / "dossiers"
    _carry_reasons = {}

    # -- TWO-TIER (2026-07-10, pipeline-v3 Week 2) ------------------------------------------------
    # SPECULAIR_TIERING=off restores the legacy single-tier flow (every debate name gets a full
    # Opus debate, no delta/coverage phases, skeptic stays a separate post-Director verb).
    tiering = os.environ.get("SPECULAIR_TIERING", "on").lower() != "off"
    # B13 SEPARATION at the tier level: names in the Basket-13 universe are underwritten in the
    # catalyst workflow under the event rubric - they never enter Tier-U here (the tier-selection
    # enforcement of the 2026-07-08 rule; the old catalyst-seed write collision is structurally
    # impossible when the name never debates in this lane at all).
    b13set = set()
    if tiering:
        try:
            b13set = {c.get("symbol") for c in _b13_universe() if c.get("symbol")}
        except Exception as _e:
            print(f"WARN: _b13_universe unreadable ({_e}) - no B13 tier exclusion this run")
    debate_info = {}                                  # sym -> {reason, seat, has_tx, prior_exists, meths}
    b13_carried, b13_skipped = [], []
    COV_UPD = ROOT / "_coverage_updates"
    COV_UPD.mkdir(parents=True, exist_ok=True)
    for _f in COV_UPD.glob("*.json"):                 # clear stale updates from the prior run
        try:
            _f.unlink()
        except OSError:
            pass

    syms, no_tx, radar_universe, carried, _no_price = [], [], [], [], []
    # SECOND-OPINION SLOTS FOR NON-SEATS (2026-11-19): evidence-backed disputes on names we do not hold
    # earn a capped number of full re-debates so the claim is checked (step 1d), not just logged.
    try:
        _so_ok, _so_defer = ST.second_opinion_allowed(second_opinion, prior_res_dir, seat_relevant)
        if _so_ok or _so_defer:
            _so_up = sorted(s for s in _so_ok if str((second_opinion.get(s) or {}).get("disagreement_direction")) == "more_bullish"
                            and (second_opinion.get(s) or {}).get("disagreement_kind") in ("fact", "new_fact"))
            print(f"second-opinion triggers: {len(_so_ok)} non-seat name(s) with an evidence-backed dispute get a full "
                  f"re-debate - upside {_so_up} | protective {sorted(set(_so_ok) - set(_so_up))}"
                  + (f" | deferred (cap {ST.SECOND_OPINION_U_CAP}): {_so_defer}" if _so_defer else ""))
    except Exception as _e:
        _so_ok = set()
        print(f"WARN second-opinion triggers: skipped ({_e}) - seats keep their own trigger")
    _age_ok = _age_allowed(sorted(sym_meths), prior_res_dir, seat_relevant, skip=b13set, scan_by=scan_by_sym,
                           legacy_levels=_legacy_levels)
    _run_date = datetime.now().strftime("%Y-%m-%d")
    # live quotes for SEATS only (one batch call): the price trigger must not run on a scan that can
    # be a week old when a Saturday scan fails (2026-10-17). Empty on failure -> the scan price.
    try:
        _seat_live = _numeric_core.fetch_live_quotes(sorted(seat_relevant), fmp_key=E.get_key("FMP_API_KEY")) \
            if seat_relevant else {}
    except Exception:
        _seat_live = {}
    for sym in sorted(sym_meths):
        sc = scan_by_sym.get(sym, {})
        scan_fin = {k: sc.get(k) for k in E._SCAN_FIN_FIELDS if sc.get(k) is not None}
        bh = sc.get("buffett_history") or {}
        rows = bh.get("rows")
        if isinstance(rows, list) and rows:
            scan_fin["history_rows"] = [{"year": r.get("year"), "revenue_mm": r.get("revenue_mm"),
                                         "net_income_mm": r.get("net_income_mm"), "eps": r.get("eps")} for r in rows[-6:]]
            if isinstance(bh.get("cagrs"), dict):
                scan_fin["history_cagrs"] = bh["cagrs"]
        cand = {"symbol": sym, "sector": sc.get("sector", ""), "price": sc.get("price"),
                "fair_value": sc.get("buffett_fair_value"), "mos": sc.get("margin_of_safety")}
        try:
            metrics = E._build_debate_metrics(financials=cand, scan_fin=scan_fin)
        except Exception:
            metrics = "No financial metrics available."
        # TTM/latest-quarter override is now appended inside E._build_debate_metrics (_ttm_block),
        # so it applies to BOTH the production debate and this Opus prep - no duplicate needed here.
        metrics = (metrics or "") + _fmp_segments(sym)   # segment revenue for a true SoP (best-effort)
        metrics += _screen_checks_block(screen_notes.get(sym))   # 2026-11-28 plausibility notes (advisory)
        meths = sym_meths[sym]
        # Structured row for the Radar peer-clustering phase (relative-value lever, see _WORKFLOW_TEMPLATE).
        radar_universe.append({"symbol": sym, "sector": sc.get("sector", ""),
                               "industry": sc.get("industry", ""), "sector_class": sc.get("sector_class", ""),
                               "methodologies": meths,
                               **{k: sc.get(k) for k in _RADAR_FIELDS if sc.get(k) is not None}})
        signal = "deep_value" if all(m in VALUE_SIGNAL_METHS for m in meths if m != "apex") and any(m in VALUE_SIGNAL_METHS for m in meths) else "catalyst"
        try:
            tx = E.resolve_transcripts(sym)
            real = [t for t in tx.get("all_transcripts", []) if len(t.get("content", "")) > 1000]
        except Exception:
            real = []
        # CHANGE-DETECTION GATE (SB#8): carry the prior record forward unless something
        # debate-relevant changed. Carried records get a deterministic freshness restamp
        # (live price + as_of + provenance) - downstream (Director/skeptic/value re-grade/
        # publish) consumes results_regime/ unchanged; the value rubric sees `carried`.
        _decision, _reason, _prior = _carry_or_debate(sym, sc, real, prior_res_dir, seat_relevant,
                                                      age_allowed=_age_ok, legacy_level=_legacy_levels.get(sym),
                                                      live_px=_seat_live.get(str(sym).upper()),
                                                      value_seats=value_seats, second_opinion=second_opinion,
                                                      fresh_requests=fresh_requests, so_allowed=_so_ok,
                                                      exit_breaches=_exit_br)
        # B13 TIER EXCLUSION: a Basket-13 name never debates in this lane. With a prior record it
        # carries (restamped, so the stock page keeps a dated record); brand-new B13 names are
        # skipped outright - their underwriting lives in _catalyst_weekly.mjs, and their stock-page
        # depth view renders the B13 deep-dossier instead.
        if tiering and sym in b13set and _decision == "debate":
            if isinstance(_prior, dict):
                _decision, _reason = "carry", "b13-separated (underwritten in the catalyst workflow)"
                b13_carried.append(sym)
            else:
                b13_skipped.append(sym)
                continue
        # CONTINUITY (2026-07-08): a re-debated name gets a compact summary of its own prior record
        # so the fresh agent is a committee CONTINUING coverage, not re-rolling from scratch - the
        # debate-layer analog of the Director's rotation ledger (the 07-07 forensics: FIP A/5->B/3,
        # KBR A/4->refuted-B/3, AAUC A/4->C/2 in 5 days with ZERO new dated facts).
        # 2026-10-06 (review fix P4): the committee's OWN answer, with any code-derived grade labelled
        # apart (_prior_compact_of) - step 1c inherits the answer, never a price-derived letter or cap.
        _prior_compact = None
        if _decision == "debate" and isinstance(_prior, dict):
            _prior_compact = _prior_compact_of(_prior)
        # WASH-OUT block (2026-10-06): non-null only when the price the committee waited for arrived -
        # the CRO must then RESOLVE the wait (cro_regime_rubric.txt), and lane-stamp ledgers it
        _wo = (_washout_check(_prior, sc, _legacy_levels.get(sym))
               if _decision == "debate" and isinstance(_prior, dict) else None)
        if _decision == "debate" and not isinstance(sc.get("price"), (int, float)):
            _no_price.append(sym)          # price-blind bundle (off-scan name) - agent MUST quote-fetch
        (INP / f"{sym}.json").write_text(json.dumps({
            "symbol": sym, "sector": sc.get("sector", ""), "signal_type": signal,
            "company": sc.get("name") or sc.get("companyName") or "",
            "metrics_str": metrics, "dossier": "", "methodologies": meths,
            "prior_record": _prior_compact,
            # SECOND OPINION (2026-11-12): what the independent second model said about OUR record, on
            # every debated name that has one (not only the ones it triggered). Claims to verify against
            # primary sources in step 1d - never facts, never a grade, a weight or a conviction input.
            "second_opinion": (second_opinion.get(sym) if _decision == "debate" else None),
            # read by lane-stamp after the debate (carried names get neither - their prior stamps ride along)
            "transcript_date": (max(t["date"] for t in real) if real and _decision == "debate" else ""),
            "washout": _wo,
            # non-null only when this value seat closed at or below its exit price: step 1e must answer it.
            # Nulled in the blind Gemini export (it would reveal that we hold the name).
            "exit_breach": ({k: _exit_br[sym].get(k) for k in ("exit_px", "first_date", "first_close", "last_close",
                                                               "live", "below_now")}
                            if _decision == "debate" and sym in _exit_br else None),
            "debate_run": (_run_date if _decision == "debate" else "")},
            ensure_ascii=False, indent=2), encoding="utf-8")
        if _decision == "carry":
            _pr = _prior
            _pr["carried"] = True
            _pr["carried_from"] = str(_pr.get("debated_at") or "")[:10]
            _pr["carry_reason"] = _reason
            _pr["tier"] = "coverage"
            _pr["update_mode"] = "carry"
            if isinstance(sc.get("price"), (int, float)):
                _pr["live_price"] = sc.get("price")
            _pr["as_of"] = datetime.now().strftime("%Y-%m-%d")
            (RES / f"{sym}.json").write_text(json.dumps(_pr, ensure_ascii=False, indent=1), encoding="utf-8")
            _pd = prior_doss_dir / f"{sym}.md"
            if _pd.exists():                              # dossier rides along for skeptic/stock page
                (ROOT / "dossiers" / f"{sym}.md").write_text(_pd.read_text(encoding="utf-8"), encoding="utf-8")
            carried.append(sym)
            continue
        _carry_reasons[_reason] = _carry_reasons.get(_reason, 0) + 1
        debate_info[sym] = {"reason": _reason, "seat": sym in seat_relevant, "has_tx": bool(real),
                            "prior_exists": isinstance(_prior, dict), "meths": meths,
                            "washout": bool(_wo),
                            # wash-out slot order: a reached level first, then the deepest fall
                            "washout_rank": ((0 if _wo.get("level_source") != "fall_10pct" else 1,
                                              _wo.get("fall_pct") if isinstance(_wo.get("fall_pct"), (int, float)) else 0.0)
                                             if _wo else None)}
        if real:
            real.sort(key=lambda t: t["date"])
            # Cap to the last 5 quarters: 8 x 18k chars ~= 36k tokens, over the 25k Read cap an agent
            # hits when it reads transcripts/<sym>.txt. 5 x 18k ~= 22k tokens stays under it.
            (TXT / f"{sym}.txt").write_text(
                "\n\n".join("=== " + t["date"] + " ===\n" + E._slice_transcript(t["content"]) for t in real[-5:]),
                encoding="utf-8")
            syms.append(sym)
        else:
            no_tx.append(sym)
    if carried or _carry_reasons:
        print(f"change-detection gate: {len(syms) + len(no_tx)} DEBATE + {len(carried)} CARRIED "
              f"| debate reasons: {_carry_reasons}")
        if carried:
            print(f"  carried ({len(carried)}): {carried}")
    _ls = getattr(E, "TRANSCRIPT_LISTING_STATS", None) or {}
    if _ls.get("failed") or _ls.get("no_key"):
        print(f"WARN transcript listing: {_ls.get('failed', 0)}/{_ls.get('calls', 0)} name(s) failed "
              f"(+{_ls.get('no_key', 0)} with no FMP key) - served from cache, so a NEW earnings call "
              f"cannot trigger a re-debate for them this run: {(_ls.get('failed_syms') or [])[:12]}")
    if _no_price:
        print(f"GUARD price-blind bundles ({len(_no_price)}): {_no_price} - off-scan names with NO "
              f"price in the input; the debate prompt REQUIRES these agents to fetch the FMP quote "
              f"first (AAUC 07-07 incident: an assumed price inverted a valid arb)")

    (ROOT / "_radar_universe.json").write_text(
        json.dumps(radar_universe, ensure_ascii=False, indent=2), encoding="utf-8")
    # Radar runs CHUNKED (one Sonnet agent per <=20-name sector chunk) - a single agent over the full
    # universe truncates its peer_groups output (observed at 161 names). Group by sector, split >20,
    # write _radar_groups.json (each chunk = [label, [syms]]); the workflow spawns one agent per index
    # and a deterministic merge (weekly_opus_refresh.py merge). Clear stale shards first.
    import glob as _glob
    for _f in _glob.glob(str(ROOT / "_pg_*.json")):
        try:
            os.remove(_f)
        except OSError:
            pass
    _by_sec = {}
    for _r in radar_universe:
        _by_sec.setdefault(_r.get("sector") or "Other", []).append(_r["symbol"])
    radar_groups = []
    for _sec in sorted(_by_sec, key=lambda s: -len(_by_sec[s])):
        _ss = sorted(_by_sec[_sec])
        for _i in range(0, len(_ss), 20):
            _lab = _sec if len(_ss) <= 20 else f"{_sec} ({_i // 20 + 1})"
            radar_groups.append([_lab, _ss[_i:_i + 20]])
    (ROOT / "_radar_groups.json").write_text(json.dumps(radar_groups, ensure_ascii=False), encoding="utf-8")
    (ROOT / "interrogator_system.txt").write_text(E.INTERROGATOR_SYSTEM_PROMPT, encoding="utf-8")
    (ROOT / "architect_system.txt").write_text(E.ARCHITECT_SYSTEM_PROMPT, encoding="utf-8")
    (ROOT / "moderator_system.txt").write_text(E.MODERATOR_SYSTEM_PROMPT, encoding="utf-8")
    (ROOT / "cro_regime_rubric.txt").write_text(E.REGIME_CRO_RUBRIC, encoding="utf-8")   # regime-lane CRO four-question rubric (2026-10-06) - regime ONLY, never B13/FR/mining/FDT
    _write_macro_regime()                                   # macro read for the Director's risk_stance
    # INFLATION RESILIENCE (2026-10-12, Bruno-approved): deterministic per-name label from the
    # gross-margin path through the 2021-22 inflation shock -> inflation_resilience.json, read
    # by the underwriters' macro_fit and the Director as a JUDGEMENT input (never a weight, a
    # seat gate or a conviction fact - FORK 2/B). Fail-open: a failed build leaves no file and
    # the prompts treat a missing file as 'unknown, no penalty'.
    try:
        import inflation_resilience as _ir
        _ir.build({r["symbol"]: r.get("sector") for r in radar_universe if r.get("symbol")},
                  out_path=ROOT / "inflation_resilience.json")
    except Exception as _e:
        print(f"WARN inflation-resilience: build failed ({_e}) - no labels this run (judgement input only)")
    # FREE-FLOAT FLOOR (2026-10-13): float < 15% is seat-ineligible in the regime + value books
    # (Director prompts + deterministic post-layer demotion). Fail-open on missing data.
    try:
        import free_float as _ff
        _ff.build([r["symbol"] for r in radar_universe if r.get("symbol")], out_path=ROOT / "free_float.json")
    except Exception as _e:
        print(f"WARN free-float: build failed ({_e}) - no float floor this run (fail-open)")
    # MACRO-CHANGE TRIGGER (2026-10-19, _seat_triggers #3). Runs HERE, after _write_macro_regime and
    # the inflation labels, because the routing loop above only sees last week's snapshot. A seat
    # headed for a delta whose last full debate saw a different quadrant / debt-cycle phase AND is
    # exposed to the move gets a FULL re-debate instead (capped, oldest full debate first). It
    # refreshes the thesis only - never a gate, a weight or conviction (FORK 2/B). Fail-open.
    try:
        _mnow = ST.macro_now(json.load(open(ROOT / "macro_regime.json", encoding="utf-8")))
        _cl = ROOT / "_cycle_ledger.jsonl"
        _cledger = [json.loads(_l) for _l in open(_cl, encoding="utf-8") if _l.strip()] if _cl.exists() else []
        _irf = ROOT / "inflation_resilience.json"
        _irl = ({_s: (_v or {}).get("inflation_resilience") for _s, _v in
                 (json.load(open(_irf, encoding="utf-8")).get("by_symbol") or {}).items()} if _irf.exists() else {})
        import debt_cycle as _dcm
        _mc, _durb = [], {}
        for _s, _d in debate_info.items():
            if not (_d.get("seat") and _d.get("reason") == "seat-relevant-only"):
                continue
            try:
                _mc.append((_s, json.load(open(prior_res_dir / f"{_s}.json", encoding="utf-8"))))
            except Exception:
                continue
            try:
                _durb[_s] = _dcm.duration_bucket(scan_by_sym.get(_s) or {}).get("duration_bucket")
            except Exception:
                _durb[_s] = None
        _promo, _defer = ST.promote_macro_seats(_mc, _mnow, _cledger, _irl, _durb)
        for _s, _why in _promo.items():
            debate_info[_s]["reason"] = _why
        print(f"macro-trigger: now quadrant {_mnow['quadrant'] or 'UNKNOWN'} / phase {_mnow['phase'] or 'UNKNOWN'} | "
              f"{len(_mc)} delta-bound seat(s) checked | promoted to a full re-debate: {sorted(_promo) or 'none'}"
              + (f" | deferred to next run (cap {ST.MACRO_U_CAP}): {_defer}" if _defer else ""))
    except Exception as _e:
        print(f"WARN macro-trigger: skipped ({_e}) - seats keep their normal route (fail-open)")

    # no_tx names have NO FMP transcript - instead of skipping (the user's explicit ask: "send agents
    # to fetch transcripts online so we don't skip any pick"), pass them as ONLINE_SYMS so the debate
    # agent WebSearch/WebFetches the latest transcript/results. Their input bundles (with metrics +
    # company name) were already written above, so they debate with full fundamentals grounding.
    # 11c - FORENSIC LEDGER: unexpired EXCLUDE names get a SHORT re-check, not a full
    # I->A->CRO debate (the weekly self-clean wipes all memory, so known frauds/red-flags were
    # burning a full debate every week to rediscover known facts). Entries expire after 8 weeks
    # or on an earnings rollover (days_to_earnings jumped up vs when the entry was written).
    recheck, recheck_info = [], {}
    led_p = ROOT / "forensic_ledger.json"
    if led_p.exists():
        try:
            from datetime import datetime as _dtt
            led = json.load(open(led_p, encoding="utf-8"))
            today_s = _dtt.now().strftime("%Y-%m-%d")
            uni_syms = set(syms) | set(no_tx)
            for s, ent in led.items():
                if ent.get("gate") != "EXCLUDE" or s not in uni_syms:
                    continue
                if (ent.get("expires") or "") < today_s:
                    continue                                   # TTL expired -> full debate again
                dte_now = next((x.get("days_to_earnings") for x in radar_universe if x.get("symbol") == s), None)
                dte_then = ent.get("days_to_earnings")
                if isinstance(dte_now, (int, float)) and isinstance(dte_then, (int, float)) and dte_now > dte_then + 14:
                    continue                                   # earnings happened since -> full debate again
                recheck.append(s)
                recheck_info[s] = {"date": ent.get("date", ""), "reason": ent.get("reason", "")}
        except Exception as _e:
            print(f"WARN: forensic ledger unreadable ({_e}) - all names get full debates")
    syms = [s for s in syms if s not in recheck]
    no_tx = [s for s in no_tx if s not in recheck]

    # -- TIER PARTITION (two-tier, Week 2) --------------------------------------------------------
    # syms/no_tx currently hold EVERY name the change-detection gate routed to "debate". Under
    # tiering they split into: DELTA (untriggered seats - anchored Sonnet update, the churn fix),
    # FULL/UNDERWRITE (triggered seats + ranked new-candidate intake, Opus, hard cap U_CAP),
    # COVERAGE-REFRESH (trigger names that missed the cap but have a prior record - Sonnet update,
    # verdict INHERITED by code), and UNCOVERED (missed the cap, no prior record - skipped, printed).
    # Tier-U hard cap = how many names get a FULL Opus underwrite. Raised 40 -> 60 on 2026-07-24
    # alongside screener_v6.PICKS_PER_METHODOLOGY 20 -> 30, then 60 -> 120 on 2026-08-25 (Bruno):
    # widening the screen alone would NOT widen the debate, because this cap - not the universe -
    # binds how many full debates run. The 2026-08-24 run proved it: the universe-repair wave
    # (volume-filter removal + EU venue widening + the LSE country fix) put 236 names in the pool
    # and 153 of them were new, but only 43 intake slots existed, so 110 screened names got NO
    # record at all and went on the waiting list. 120 absorbs that wave in roughly one run.
    # COST: the binding constraint is the session token budget, not correctness - the 60-name
    # 2026-08-24 run spent ~20.4M subagent tokens over 3h23m in the main workflow alone, so a
    # 120-name run should be budgeted at roughly double and WILL need resume cycles. If runs start
    # dying on the spend cap, lower this before touching anything else.
    U_CAP = 120
    # Waiting list for the starvation guard in _intake_rank: symbol -> consecutive weeks this name was
    # screened but got neither a full debate nor a coverage refresh. Loaded here, rewritten below once
    # the partition is known. A name that gets covered drops off entirely.
    _WAIT_F = ROOT / "_intake_waitlist.json"
    try:
        _waits = json.load(open(_WAIT_F, encoding="utf-8")) if _WAIT_F.exists() else {}
    except Exception:
        _waits = {}
    VD_U_CAP = 3                                       # value-drawdown names admitted to Tier-U per week
    NG_U_CAP = 3                                       # neglect-orphan names admitted to Tier-U per week
    CD_U_CAP = 3                                       # compounder-discount names admitted to Tier-U per week
    FC_U_CAP = 2                                       # fresh-crash names admitted to Tier-U per week
    delta_syms, coverage_syms, uncovered = [], [], []
    if tiering:
        debate_all = list(syms) + list(no_tx)
        delta_syms = [s for s in debate_all
                      if debate_info.get(s, {}).get("reason") == "seat-relevant-only"
                      and debate_info.get(s, {}).get("prior_exists")
                      and (prior_res_dir / f"{s}.json").exists()]
        seat_triggered = [s for s in debate_all
                          if s not in delta_syms and debate_info.get(s, {}).get("seat")]
        # WASH-OUT slots (2026-10-06): a non-seat whose price arrived gets a guaranteed FULL debate,
        # up to WASHOUT_U_CAP per run (reached levels first, then the deepest falls); the overflow
        # competes for intake below and, if it misses, CARRIES (never the coverage refresh)
        washout_full = sorted([s for s in debate_all if s not in delta_syms and s not in seat_triggered
                               and debate_info.get(s, {}).get("washout")],
                              key=lambda s: (debate_info[s].get("washout_rank") or (9, 0.0), s))[:WASHOUT_U_CAP]
        nonseat = [s for s in debate_all if s not in delta_syms and s not in seat_triggered
                   and s not in washout_full]

        def _intake_rank(s):
            info = debate_info.get(s, {})
            r, meths = info.get("reason", ""), info.get("meths", [])
            score = 0
            if r == "new to universe":
                score += 3
            # an AGE_U_CAP slot must buy a real underwrite: without this the oldest names lost the
            # intake race, got a grade-inheriting refresh (which does not reset their age), and won
            # the same slots again every week while the rest of the backlog starved (2026-10-06)
            if r.startswith("record ") and "d old" in r:
                score += 3
            if r.startswith("new transcript"):    # a new earnings call is real new information
                score += 2
            if r.startswith("wash-out arrived"):  # WASHOUT_U_CAP overflow: the wait was answered
                score += 5
            # AGREEMENT, NOT DISCOUNT SIZE (2026-11-28, Bruno): names several screen baskets agree on were
            # the best group after debate (42% at a 20%+ debated discount vs 18% overall), and convergence
            # - itself an agreement basket - held best in all three Week 48 checks. Two baskets +2 (as
            # before), three or more +3, convergence +1. A name whose ONLY screen support is a fair value
            # above SCREEN_FV_FLAG_X x its price loses 3: those claims held up 0 times in 42.
            n_screen = len({m for m in meths if m not in SCREEN_TAGS})
            if n_screen >= 2:
                score += 2 if n_screen == 2 else 3
            if "convergence" in meths:
                score += 1
            if s in screen_implausible:
                score -= 3
            if r.startswith("prior catalyst PENDING_HARD") or r.startswith("escalated"):
                score += 2
            if "value_drawdown" in meths:
                score += 1
            if "neglect_orphan" in meths:
                score += 1
            if "quality_discount" in meths:
                score += 1
            if "fresh_crash" in meths:
                score += 2                             # dislocation entries are time-critical
            # WINNING-FAMILY TILT (2026-07-21 apex-reassessment #2): the cash-earnings screen
            # families carried the realized basket alpha (iv15 +17.6% / ev_gross_profit +14.6% /
            # acquirers +10.0% / ev_gp +10.0% YTD vs momentum -14.1%) - their names get intake
            # priority into Tier-U. Tilt, not slam: +2, same magnitude as the other bonuses.
            if any(m in ("iv15_deep_value", "ev_gross_profit", "ev_gp", "acquirers_multiple") for m in meths):
                score += 2
            # STARVATION GUARD (2026-07-24). Overflow names with NO prior record are dropped entirely
            # (`uncovered`) - no debate, no record, nothing. The old tie-break was ALPHABETICAL, so the
            # same names lost every week forever: a permanent blind spot, and the 20->30 pick expansion
            # dumps ~50-70 never-seen names in at once. Each week a name is passed over it climbs, so
            # coverage is guaranteed eventually instead of decided by its ticker.
            score += min(_waits.get(s, 0), 4)
            return (-score, -len(meths), s)            # deterministic: score desc, breadth desc, alpha

        room = max(0, U_CAP - len(delta_syms) - len(seat_triggered) - len(washout_full))
        ranked = sorted(nonseat, key=_intake_rank)
        intake, vd_used, ng_used, cd_used, fc_used = [], 0, 0, 0, 0
        for s in ranked:
            if len(intake) >= room:
                break
            _meths_s = debate_info.get(s, {}).get("meths", [])
            _aged = str(debate_info.get(s, {}).get("reason", "")).startswith(("record ", "new transcript"))
            # age-slot names (bounded by AGE_U_CAP) and new-earnings-call names bypass the per-lane
            # intake caps - those caps meter NEW candidates, not re-underwrites of names we cover
            is_vd = "value_drawdown" in _meths_s and not _aged
            is_ng = "neglect_orphan" in _meths_s and not _aged
            is_cd = "quality_discount" in _meths_s and not _aged
            is_fc = "fresh_crash" in _meths_s and not _aged
            if is_vd and vd_used >= VD_U_CAP:
                continue
            if is_ng and ng_used >= NG_U_CAP:
                continue
            if is_cd and cd_used >= CD_U_CAP:
                continue
            if is_fc and fc_used >= FC_U_CAP:
                continue
            intake.append(s)
            vd_used += 1 if is_vd else 0
            ng_used += 1 if is_ng else 0
            cd_used += 1 if is_cd else 0
            fc_used += 1 if is_fc else 0
        overflow = [s for s in nonseat if s not in intake]
        # WASH-OUT overflow (past WASHOUT_U_CAP and the intake race): CARRY the prior record forward
        # (restamped like any carry) so it keeps its debate price + level and re-triggers next week.
        # Coverage would inherit the grade (it can never resolve a wait), and leaving it uncovered
        # would DROP the record from this run's results_regime - next week it would read as new.
        washout_deferred = []
        for s in overflow:
            if not debate_info.get(s, {}).get("washout") or not (prior_res_dir / f"{s}.json").exists():
                continue
            try:
                _pr = json.load(open(prior_res_dir / f"{s}.json", encoding="utf-8"))
            except Exception:
                continue
            _pr["carried"] = True
            _pr["carried_from"] = str(_pr.get("debated_at") or "")[:10]
            _pr["carry_reason"] = f"wash-out deferred (WASHOUT_U_CAP={WASHOUT_U_CAP}/run) - re-triggers next run"
            _pr["tier"] = "coverage"
            _pr["update_mode"] = "carry"
            _spx = (scan_by_sym.get(s) or {}).get("price")
            if isinstance(_spx, (int, float)):
                _pr["live_price"] = _spx
            _pr["as_of"] = datetime.now().strftime("%Y-%m-%d")
            (RES / f"{s}.json").write_text(json.dumps(_pr, ensure_ascii=False, indent=1), encoding="utf-8")
            _pd = prior_doss_dir / f"{s}.md"
            if _pd.exists():
                (ROOT / "dossiers" / f"{s}.md").write_text(_pd.read_text(encoding="utf-8"), encoding="utf-8")
            try:                                              # the bundle no longer marks a debate this run
                _b = json.load(open(INP / f"{s}.json", encoding="utf-8"))
                _b.update({"debate_run": "", "transcript_date": "", "washout_deferred": True})
                (INP / f"{s}.json").write_text(json.dumps(_b, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass
            carried.append(s)
            washout_deferred.append(s)
        coverage_syms = [s for s in overflow if debate_info.get(s, {}).get("prior_exists")
                         and (prior_res_dir / f"{s}.json").exists()
                         and not debate_info.get(s, {}).get("washout")]
        uncovered = [s for s in overflow if s not in coverage_syms and s not in washout_deferred]
        full_set = set(seat_triggered) | set(intake) | set(washout_full)
        syms = [s for s in syms if s in full_set]
        no_tx = [s for s in no_tx if s in full_set]
        n_u = len(delta_syms) + len(full_set)
        print(f"tier-select: universe={len(sym_meths)} | U={n_u}/{U_CAP} [seats-delta={len(delta_syms)}, "
              f"seats-trigger-full={len(seat_triggered)}, washout-full={len(washout_full)}/{WASHOUT_U_CAP}, "
              f"intake-full={len(intake)} "
              f"(vd={vd_used}, ng={ng_used}, cd={cd_used}, fc={fc_used})] "
              f"| wash-outs: seats={sum(1 for s in seat_triggered if debate_info.get(s, {}).get('washout'))} "
              f"non-seat={len(washout_full)} intake-won={sum(1 for s in intake if debate_info.get(s, {}).get('washout'))} "
              f"deferred(carried)={len(washout_deferred)}{' ' + str(washout_deferred) if washout_deferred else ''} "
              f"| C-refresh={len(coverage_syms)} | b13-excluded={len(b13_carried)} carried "
              f"+{len(b13_skipped)} skipped-new{' ' + str(b13_skipped) if b13_skipped else ''} "
              f"| uncovered-overflow={len(uncovered)}{' ' + str(uncovered) if uncovered else ''}")
        # Update the waiting list: uncovered names age, everyone else resets. Written every prep so the
        # next run can lift whoever has been waiting longest (see the starvation guard in _intake_rank).
        _covered = set(delta_syms) | full_set | set(coverage_syms) | set(washout_deferred)
        _new_waits = {s: _waits.get(s, 0) + 1 for s in uncovered}
        for s in _covered:
            _new_waits.pop(s, None)
        try:
            _WAIT_F.write_text(json.dumps(_new_waits, indent=0, sort_keys=True), encoding="utf-8")
        except OSError as _e:
            print(f"WARN: could not write the intake waitlist ({_e})")
        if _new_waits:
            _worst = sorted(_new_waits.items(), key=lambda kv: -kv[1])[:8]
            print(f"intake waitlist: {len(_new_waits)} name(s) waiting for a first look "
                  f"(longest: {_worst}) - each gains intake priority next run")
        if n_u < 15:
            print(f"GUARD tier-select: Tier-U only {n_u} names (<15) - thin underwriting week; "
                  f"verify the screen/seat inputs before trusting the Director's pool")

    # Skeptic phase context (skeptic now runs BEFORE the Director, inside the same workflow, over all
    # of Tier-U). Lanes/hints computed at prep from prior records + the scan (same helpers the
    # standalone skeptic_gen uses); B13 is tier-excluded so every Tier-U lane is value/compounder.
    tier_u = delta_syms + syms + no_tx
    skeptic_lanes, skeptic_hints = {}, {}
    if tiering and tier_u:
        for s in tier_u:
            # Intake-lane names get their dedicated attack rubric ("the neglect/crash is
            # deserved"); quality_discount and everything else in Tier-U use the standard
            # value/compounder attack (B13 is tier-excluded above).
            _meths0 = debate_info.get(s, {}).get("meths") or []
            _lane0 = ("neglect_orphan" if "neglect_orphan" in _meths0
                      else "fresh_crash" if "fresh_crash" in _meths0
                      else "value")
            skeptic_lanes[s] = {"lane": _lane0, "res": f"results_regime/{s}.json",
                                "doss": f"dossiers/{s}.md", "attack": _SKEPTIC_ATTACKS[_lane0]}
        try:
            skeptic_hints = _moat_hints(tier_u)
            for _sym, _d in _dissent_hints(tier_u).items():
                skeptic_hints.setdefault(_sym, {}).update(_d)
        except Exception as _e:
            print(f"WARN: skeptic moat hints failed ({_e}) - skeptic runs without the moat alert")
            skeptic_hints = {}

    # Director rotation discipline: render the regime prior-decision ledger (the live apex book + its
    # tracking) that the Director must reconcile its new basket against. Best-effort - never blocks prep.
    try:
        _ptrk = live["apex_tracking"]
        (ROOT / "_prior_regime_basket.json").write_text(json.dumps(baskets), encoding="utf-8")
        (ROOT / "_prior_regime_tracking.json").write_text(json.dumps(_ptrk), encoding="utf-8")
        _lg = write_director_ledger("regime", ROOT / "_prior_regime_basket.json", ROOT / "_prior_regime_tracking.json")
        # LEDGER CHECK (2026-11-12): the ledger is what makes the Director accountable to its own book.
        # On 2026-11-10 it read "HELD NOW (0)" against six live seats and nothing said so.
        _n_listed = len(live["apex_syms"])
        if _lg and _n_listed and isinstance(_lg, tuple) and _lg[1] == 0 \
                and not all((_ptrk.get("positions") or {}).get(s, {}).get("entry_pending") for s in live["apex_syms"]):
            print(f"FAIL-LOUD WARN: the regime Director ledger lists 0 held seats but the live book has "
                  f"{_n_listed} ({live['apex_syms']}) - rotation discipline will NOT apply this run. "
                  f"Rebuild _prior_regime_basket.json before launching the Director.")
    except Exception as _e:
        print(f"WARN: regime ledger build failed ({_e})")
    js = (_WORKFLOW_TEMPLATE
          .replace("__SYMS__", json.dumps(syms))
          .replace("__ONLINE_SYMS__", json.dumps(no_tx))
          .replace("__RECHECK_SYMS__", json.dumps(recheck))
          .replace("__RECHECK_INFO__", json.dumps(recheck_info))
          .replace("__DELTA_SYMS__", json.dumps(delta_syms))
          .replace("__COVERAGE_SYMS__", json.dumps(coverage_syms))
          .replace("__SKEPTIC_SYMS__", json.dumps(tier_u if tiering else []))
          .replace("__SKEPTIC_LANES__", json.dumps(skeptic_lanes))
          .replace("__SKEPTIC_HINTS__", json.dumps(skeptic_hints))
          .replace("__PRIOR_SEATS__", json.dumps(sorted(seat_relevant)))
          .replace("__DIRECTOR_MODEL__", DIRECTOR_MODEL)
          .replace("__SKEPTIC_MODEL__", SKEPTIC_MODEL)
          .replace("__N_RADAR__", str(len(radar_groups))))
    out = ROOT / "_weekly_debate.js"
    out.write_text(js, encoding="utf-8", newline="\n")
    # RUN MARKER (2026-07-27). The weekly launchers used to gate on apex_basket_opus_regime.json's
    # mtime as a proxy for "a debate ran this week" - but regime-post and publish rewrite that same
    # file, so ANY mid-week maintenance made the next scheduled run stand down. That silently killed
    # the 2026-07-26 run (log: "SKIPPED: regime apex is only 0.6 days old"). This stamp is written
    # ONLY here, at the start of a real debate cycle, and nothing downstream touches it.
    try:
        (ROOT / "_last_debate_run.json").write_text(json.dumps({
            "prep_at": datetime.now().isoformat(timespec="seconds"),
            "debated": len(syms) + len(no_tx), "delta": len(delta_syms),
            "coverage": len(coverage_syms), "carried": len(carried)}), encoding="utf-8")
    except OSError as _e:
        print(f"WARN: could not write the run marker ({_e})")
    print(f"PREP OK: {len(syms)} full-debate w/ FMP transcripts + {len(no_tx)} full-debate online "
          f"+ {len(delta_syms)} DELTA seats + {len(coverage_syms)} coverage-refresh "
          f"+ {len(recheck)} ledger re-checks + {len(carried)} CARRIED "
          f"= {len(syms) + len(no_tx) + len(delta_syms) + len(coverage_syms) + len(recheck) + len(carried)} COVERED "
          f"(online: {no_tx}{'; recheck: ' + str(recheck) if recheck else ''})")
    print(f"WORKFLOW_SCRIPT={out.resolve()}")


_WORKFLOW_TEMPLATE = r"""export const meta = {
  name: 'speculair-opus-weekly',
  description: 'Two-tier weekly Speculair: Radar -> Coverage/Delta/Underwrite -> deterministic Gates -> Skeptic (pre-Director) -> Director',
  phases: [{ title: 'Radar', model: 'sonnet' }, { title: 'Coverage', model: 'sonnet' }, { title: 'Delta', model: 'sonnet' }, { title: 'Underwrite', model: 'opus' }, { title: 'Gates', model: 'haiku' }, { title: 'Skeptic', model: '__SKEPTIC_MODEL__' }, { title: 'Revise', model: 'opus' }, { title: 'Director', model: '__DIRECTOR_MODEL__' }],
}
const DIR = 'backend/_opus_debate'
const RES = DIR + '/results_regime'
const SYMS = __SYMS__               // full Opus underwrite, bundled FMP transcript
const ONLINE_SYMS = __ONLINE_SYMS__ // full Opus underwrite, no FMP transcript - agent fetches online
const DELTA_SYMS = __DELTA_SYMS__       // held seats, no trigger - anchored Sonnet delta update
const COVERAGE_SYMS = __COVERAGE_SYMS__ // Tier-C refresh - Sonnet update, verdict INHERITED by code
const SKEPTIC_SYMS = __SKEPTIC_SYMS__   // all of Tier-U - kill-tier runs BEFORE the Director
const SKEPTIC_LANES = __SKEPTIC_LANES__
const SKEPTIC_HINTS = __SKEPTIC_HINTS__
const PRIOR_SEATS = __PRIOR_SEATS__     // last week's apex+runners (both books) - skeptic never skips these
const BRIEF = "Read CATALYST_WATCH_REGIME.md (repo root) for the current market regime, then APPLY it: reward hard-dated catalysts inside the favorable window; PENALIZE Fed-cut/rate-rescue theses; prize resolution-driver independence (wary of theses hinging on one shared macro factor like oil or AI-capex). NOTE (2026-07-21 apex-reassessment): a PAST/FIRED catalyst is NOT a penalty in THIS book - the dated-event names live in Basket-13, so in this compounder/value lane a fired catalyst on a clean franchise is simply spent news; judge the residual value case on its own. Let the regime tilt MOVE conviction only where a LIVE driver exists - never the letter, which follows thesis_state and entry_mode."

// -- PHASE 0 - RADAR (Sonnet, cheaper), CHUNKED by sector. A single agent over the full universe
// truncates its peer_groups output (observed at 161 names), so N parallel agents each tag <=20 names
// with their TRUE real-world competitors, then a deterministic merge combines the shards.
const N_RADAR = __N_RADAR__
phase('Radar')
await parallel(Array.from({ length: N_RADAR }, (_, i) => () => agent(
  'You are the RADAR (relative-value analyst). Read ' + DIR + '/_radar_groups.json - a JSON array; take element [' + i + '] = [label, [symbols]]. Those symbols are your ASSIGNMENT. Read ' + DIR + '/_radar_universe.json for their Speculair data (filter to your symbols).\n' +
  '1. For EACH assigned symbol, identify its TRUE business competitors / closest comparables - by business model, economics, end-market, value chain and capital intensity - REGARDLESS of whether the competitor is in this candidate universe. Name the ACTUAL competitors even if NOT screened here (e.g. a stainless-steel maker -> Outokumpu / Aperam; a broadcast-tower operator -> Cellnex / INWIT / American Tower). 4-8 real tickers each. CRITICAL: if you do NOT actually recognize the ticker/company, set verdict="unmapped" and say so in rationale - do NOT invent an identity or guess a peer set from the ticker letters (a wrong identity propagates a stale, wrong multiple all the way to the Director). A non-US suffix (.PA/.MC/.L/.SW/.OL/.DE) is a frequent mis-map trap - verify the actual company name from _radar_universe.json before clustering.\n' +
  '2. For EACH, relative_comps: where it ranks vs that TRUE peer set on VALUATION (p_fcf, the multi-method MoS spread), GROWTH (rev/eps), MARGINS (gross/net, roic) and TREND/MOMENTUM (price vs sma200, 52-wk position, sector_momentum) - cheap / in-line / rich, and whether the gap is JUSTIFIED by quality/growth or is a real mispricing. Use _radar_universe.json data for in-universe peers + your sector knowledge for the rest. 2-4 tight sentences each.\n' +
  '3. Write (Write tool) VALID JSON to ' + DIR + '/_pg_' + i + '.json = a map of SYMBOL to { peers:[...], relative_comps:"...", verdict:"cheap_vs_peers|in_line|rich_vs_peers", rationale:"why these are the real peers" } for ONLY your assigned symbols. Reply exactly: DONE',
  { label: 'radar:' + i, phase: 'Radar', model: 'sonnet' })))
await agent(
  'Run this exact command (it merges the Radar shards into peer_groups.json deterministically): python backend/weekly_opus_refresh.py merge\nConfirm the entry count it prints is > 0. Reply exactly: DONE',
  { label: 'radar-merge', phase: 'Radar', model: 'sonnet' })

// -- PHASE 1 - DEBATE: Interrogator -> Architect (bull/bear + Sum-of-Parts) -> CRO (reconcile). --
// All names run as general-purpose agents so EVERY name (FMP + online) can web-verify its catalyst.
function debatePrompt(sym, online) {
  const step1 = online
    ? '1. Read ' + DIR + '/inputs/' + sym + ".json (fields metrics_str/sector/signal_type/company; metrics may include a SEGMENT REVENUE block). NO FMP transcript is bundled. FIRST try the paid FMP MCP tools via ToolSearch (keyword search e.g. \"FMP earnings transcript\", \"FMP statements\", \"FMP news\") for " + sym + "'s MOST RECENT earnings-call transcript and quarterly numbers; if FMP has nothing for this ticker, THEN use WebSearch + WebFetch to find the latest transcript / quarterly results / earnings release / management commentary / investor presentation (IR site, Tikr, Seeking Alpha, Investing.com, Simply Wall St, MarketScreener, plus the latest regulatory filing) - do NOT scrape press-release PDFs by shell. If genuinely nothing is findable, say so and reason from the fundamentals - never fabricate quotes or figures.\n"
    : '1. Read ' + DIR + '/inputs/' + sym + '.json (fields metrics_str/sector/signal_type; metrics may include a SEGMENT REVENUE block) and ' + DIR + '/transcripts/' + sym + '.txt.\n'
  return 'You run the COMPLETE multi-agent debate for ' + sym + ' as Claude Opus 5.6 - Interrogator, Architect, then CRO/Moderator - allocating REAL capital. Be skeptical and current-facts-driven.\n' +
    step1 +
    '1b. LIVE PRICE (MANDATORY, BEFORE any valuation reasoning): if the metrics block does not state a current price, you MUST fetch the live quote via the FMP MCP tools (ToolSearch, keyword "FMP quote") and state the price + currency you are using. NEVER assume or infer where the stock trades - a fabricated price inverts the entire risk/reward (the 2026-07-07 AAUC record assumed "near the C$44 offer" when the stock traded 31% below terms). For dual-listed names state WHICH listing/currency your numbers are in.\n' +
    '1c. CONTINUITY (when inputs/' + sym + '.json carries a non-null prior_record): you are the SAME committee CONTINUING coverage, not a fresh one. Read prior_record: its verdict, conviction, thesis_state, entry_mode, entry_level_px and entry_event are the answer this committee itself gave last time (dated prior_record.date); prior_record.code_derived_from_price, when present, is what the code published on top of that answer from the price and the entry floor (a derived letter, level or conviction cap, with its reason) - context only. If your verdict or conviction will DIFFER from the committee answer, you MUST cite in whats_changed_since_prior the DATED fact(s) that emerged since prior_record.date that justify the change - a re-reading of already-known facts is NOT a justification. If nothing dated changed, INHERIT the committee answer (verdict, conviction, thesis_state, entry_mode, entry_level_px, entry_event) and update prices/status only - never inherit a letter, level or conviction cap the code derived from price: the code re-derives those itself every run. An A<->C verdict flip or a conviction move of >=2 without a dated fact is a DEFECT, not an opinion. A change of thesis_state or entry_mode IS a verdict change - same dated-fact rule (when prior_record has no thesis_state or entry_mode, choose values that imply the prior verdict unless a dated fact moved it). A letter that moves only because the price crossed the entry floor is re-derived by code and is not a flip.\n' +
    '1d. SECOND OPINION (when inputs/' + sym + '.json carries a non-null second_opinion): an independent second model (second_opinion.model) underwrote this name blind in the week shown and then attacked OUR prior record. second_opinion.status is its overall read (confirmed, repriced or disagreement), their_base_fv_px against our_base_fv_px is the value gap, and skeptic_finding with skeptic_revised_fv_px is the specific correction it claims in our numbers (a share count, a segment figure, net cash or debt, an exchange rate); skeptic_corrections_typed, when present, lists the value corrections field by field (field, from = our figure, to = theirs, basis), fact_disputes lists the INPUTS it disputes (fact, record_value = the figure in OUR record, source_value = the figure it says the primary source gives, source, source_date; orientation_assumed marks an older entry whose two figures may be swapped, so read the figure in your own record first), and disagreement_kind says whether the split is over a fact, a newer dated fact, or judgement. Treat every item as a CLAIM, never as a fact and never as a reason by itself to change the verdict. You MUST check each numeric claim in skeptic_finding against the primary source it names (the filing, the results release, the live quote) before step 6b, and then EITHER adopt the corrected figure in your valuation and name it in whats_changed_since_prior with the source and its date, OR state in whats_changed_since_prior why the claim is wrong, with the figure you verified instead. A claim you could not verify is recorded as unverified and changes nothing. RECORD EVERY CLAIM YOU CHECKED in second_opinion_check (step 7): one entry per claim with claim (plain words), field (the number it touches, e.g. shares_outstanding, segment_operating_profit, net_debt, fx_rate, base_fv_px), their_value, our_prior_value, verified_value (the figure the primary source gives, or null), source (the document), source_date (YYYY-MM-DD or null) and outcome (exactly one of ADOPTED = you used the corrected figure, REJECTED = the primary source contradicts it, UNVERIFIED = you could not check it). This list is how the system learns which model gets its facts right, so never leave out a claim you rejected. Do NOT average the two fair values and do NOT move toward theirs without a verified figure: a corrected input is a dated fact for the continuity rule in 1c, a different opinion is not.\n' +
    '1d. WASH-OUT CHECK: if inputs/' + sym + '.json carries a non-null washout block, either the price has reached the entry level this committee named last time (washout.level_source entry_level_px or cro_add_px), or a wait-graded name that reached no named level has fallen 10% or more since its last debate (level_source fall_10pct). RESOLVE it per the WASH-OUT RESOLUTION section of ' + DIR + '/cro_regime_rubric.txt; the arrival of the price is the dated fact (cite it with its date in whats_changed_since_prior). When the level was reached, do not extend the wait: buy now, wait for proof, wait for the event, or pass for now - a second price-wait (entry_mode AT_LEVEL) is a defect the code coerces. After a 10% fall (no level was named) you may name a price-wait level that obeys rules (3) and (4), and a proof or event wait may keep ON_EVENT on the same or a re-dated event - you are never forced to buy ahead of the event.\n' +
    '1e. EXIT PRICE BREACH: if inputs/' + sym + '.json carries a non-null exit_breach block, a seat we own closed at or below the exit price fixed when it was bought (exit_breach.exit_px, first_date, first_close). Re-underwrite it from zero, as if you did not own it: what does the market know that our case missed? The answer is BINARY and a wait is not an answer. EITHER thesis_state INTACT with entry_mode NOW, allowed only when you can show from a primary source (a filing or results release, with its date) that the company can fund itself through the next 12 months (cash, debt due, covenants, cash flow) and that the reason we bought it still holds, OR thesis_state BROKEN with entry_mode NONE. If the discount fails the entry floor or the proof is missing, answer BROKEN. Do not lower bear_px merely to sit under the price. Write exit_breach_resolution = {answer (INTACT|BROKEN), solvency_evidence (the figures), source (the document), source_date (YYYY-MM-DD), what_changed (what drove the fall)}. This step overrides steps 1c and 1d WASH-OUT on waiting and inheriting.\n' +
    '2. INTERROGATOR: read ' + DIR + '/interrogator_system.txt; produce the full forensic dossier (8 sections + final "CREDIBILITY_SCORE: <1-5> | TRAJECTORY: <...>"); Write it to ' + DIR + '/dossiers/' + sym + '.md.\n' +
    '3. PEER COMPS: read ' + DIR + '/peer_groups/' + sym + '.json (this name\'s peers + relative_comps + verdict) as an INDEPENDENT relative-value lever for the valuation below (skip if the file is absent). If the file carries `peer_override`/`anchor_multiple`, those are the CURRENT (live/de-rated) peer multiples - use THEM as the anchor and do NOT cite a peer multiple from memory (peer multiples de-rate; a stale anchor inflates the apparent discount - e.g. Edenred is ~10x fwd P/E today, NOT its pre-shock 20-25x). If `convergence`="sector_regulatory", the discount to that peer is shared-factor SECTOR BETA (both names move on the same unresolved driver), NOT idiosyncratic single-name alpha - say so explicitly in peer_comps_note and DO NOT credit the gap as name-specific edge.\n' +
    '4. ARCHITECT: read ' + DIR + '/architect_system.txt; produce bull_thesis and bear_thesis, AND a SUM-OF-PARTS valuation - value the business by its PARTS (segment SoP from the SEGMENT REVENUE block x peer multiples where present; else whole-company intrinsic via the methodology metric/peer multiple), then apply special-situation OVERLAYS where relevant (net cash, pending distributions [VERIFY whether already paid], announced asset-sales, tender/deal terms minus liabilities). Output sop_bull (favorable parts) and sop_bear (adverse parts), each a per-share value + the parts breakdown.\n' +
    '5. CATALYST VERIFICATION (MANDATORY for every name): identify the load-bearing catalyst(s) and verify their CURRENT status as of today - FIRST reach for the paid FMP MCP tools via ToolSearch (keyword search e.g. \"FMP news\", \"FMP earnings transcript\", \"FMP statements\", \"FMP quote\") since it is structured, licensed and reliable, then WebSearch/WebFetch only for what FMP lacks (do NOT scrape press-release PDFs by shell). catalyst_status = FIRED (already happened, re-rate spent) | ARB (deal terms fixed, tight merger-arb capped at the offer) | PENDING_HARD (dated, binding, real asymmetry) | SOFT_EXTENDED (non-binding / serially-extended / third-party / single-binary) | UNVERIFIABLE. Dated evidence; never fabricate.\n' +
    '6. CRO/MODERATOR: read ' + DIR + '/moderator_system.txt, THEN ' + DIR + '/cro_regime_rubric.txt (it REPLACES the base mandate and the base A/B/C definitions for this lane and wins any conflict; skip it only if the file is absent). Answer its four decision questions IN ORDER: Q1 THESIS here (thesis_state, thesis_evidence, thesis_test); Q2 VALUATION is step 6b; Q3 ENTRY and Q4 FIT are step 6c. ' + BRIEF + ' RECONCILE sop_bull/sop_bear into a base-case sop_fair_value (+ sop_breakdown) and risk_reward (downside-to-break vs upside-to-fair); size ARB to the spread. CATALYST NEUTRALITY (2026-07-21): a FIRED or SOFT catalyst on a clean-forensic franchise is NEITHER a plus NOR a penalty for conviction - the event names live in Basket-13; here you judge the RESIDUAL value case (upside to sop_fair_value, risk_reward, forensic quality). Do NOT down-rate merely because the catalyst is spent or undated - the 2026-07 study showed that clause discarded the basket winners (post-catalyst re-rates keep running); equally do NOT up-rate for a hot event. Sanity-check the multiple against the peer comps. Produce conviction (int 1-5), consensus_delta, valley_of_death, positioning_washout, forcing_function, moderator_conclusion. THEN, separately, produce value_conviction (int 1-5): rate the VALUE case as if NO catalyst overlay existed - judged on valuation vs the SoP fair value + forensic quality ONLY, explicitly IGNORING catalyst_status and the regime tilt. The two scores MUST be allowed to diverge (a FIRED-catalyst name can be value_conviction 5; a hot-catalyst name can be value_conviction 1); do not default both to the same number. Whenever value_conviction == 4, ALSO emit value_conviction_blocker: the SINGLE ingredient that withheld the 5 - DISCOUNT_TOO_SMALL | MOAT | FORENSICS | PEAK_ARTIFACT | OTHER: <one line> (empty string for any other score; this is ledger instrumentation, not a grade). ALSO emit moat (WIDE|NARROW|ERODING|NONE - a high-but-FALLING ROIC/margin is ERODING, not WIDE), moat_trend (WIDENING|STABLE|ERODING), secular_threat (terminal|material|manageable|none) and ONE secular_theme id from ' + DIR + '/secular_themes.json (ai-displacement|payments-disintermediation|linear-media-decline|autonomous-mobility|labor-arbitrage-deflation|reimbursement-compression|retail-channel-shift|energy-transition-loser, or \"\"); an ERODING moat or TERMINAL secular threat CAPS value_conviction at 3 (a low multiple on a structurally-shrinking base is a value trap, not value).\n' +
    '6b. TYPED VALUATION BLOCK (MANDATORY - the numbers the pipeline checks and sizes on): distill your reconciliation into POINT NUMBERS per share, in the quote currency: bear_px (your adverse case - ONE number; your ranges stay in the prose), base_fv_px (base case), bull_px (favorable case), downside_floor_px (ONLY a structural floor - deal terms, net cash/share, tender; else null - a chart low or a dividend yield is NOT a floor), valuation_method ("sop"|"multiple"|"spread"|"recovery"), horizon_months (when the base case lands). ORDERING bear_px <= base_fv_px <= bull_px is REQUIRED. State LEVELS only: risk_reward ratios, expected-return %, and MoS % are COMPUTED BY THE PIPELINE from these numbers - any "N:1" or %-vs-% arithmetic you assert in prose will be overwritten by the computed values (the 2026-07-07 HNR1.DE record asserted "2:1" on a 6% dividend-"floor"; the pipeline now does this math).\n' +
    '6c. ENTRY + FIT (after 6b, from its numbers), per cro_regime_rubric.txt: entry_mode NOW|AT_LEVEL|ON_EVENT|NONE; entry_level_px (AT_LEVEL only, else null); washout_type MECHANICAL|FACTOR (AT_LEVEL only, else NONE); entry_event (ON_EVENT only, else ""); peer_position cheap_vs_peers|in_line|rich_vs_peers|no_peers; macro_fit TAILWIND|NEUTRAL|HEADWIND|UNKNOWN + macro_fit_note from backend/_opus_debate/macro_regime.json (quadrant, quadrant_basis, debt_cycle.debt_cycle_phase, debt_cycle.phase_detail, debt_cycle.expected_horizon_months). macro_fit is context, never a lever: it never moves thesis_state, entry_mode, the letter or conviction. HARD RULES: NOW only if base_fv_px / live_price - 1 clears the quadrant entry floor (20% GOLDILOCKS/REFLATION/UNKNOWN, 25% STAGFLATION, 30% RISK_OFF); entry_level_px strictly above bear_px and downside_floor_px, strictly below live_price, and itself clearing that floor; AT_LEVEL names its seller in washout_type; BROKEN is never B. The letter is DERIVED BY CODE: A = INTACT+NOW; B = INTACT+AT_LEVEL (wait for a better price), IMPAIRED+ON_EVENT (wait for proof) or INTACT+ON_EVENT (wait for the event); C = BROKEN or NONE, and that C (your own answer) caps conviction at 2 - a C the code derives only from the price or the entry floor leaves conviction alone, so never write NONE for a price reason. Write verdict = the mapped letter; the pipeline re-derives it, keeps yours as verdict_agent_orig and logs any mismatch. Open moderator_conclusion with the plain answer from the rubric HOUSE VOICE section.\n' +
    '7. Write (Write tool) VALID, escaped JSON to ' + RES + '/' + sym + '.json with: symbol(="' + sym + '"), sector, signal_type, live_price(number - the price you actually used), price_currency, valuation({live_price, price_currency, quote_listing(="' + sym + '"), bear_px, base_fv_px, bull_px, downside_floor_px, valuation_method, horizon_months, as_of(today YYYY-MM-DD)} - the step-6b numbers), whats_changed_since_prior(the dated fact(s) per step 1c; "" when no prior_record or unchanged), second_opinion_check(list per step 1d; [] when the bundle carried no second_opinion), bull_thesis, bear_thesis, sop_bull, sop_bear, sop_fair_value, sop_breakdown, risk_reward, catalyst_status(EXACTLY one bare enum token: FIRED|ARB|PENDING_HARD|SOFT_EXTENDED|UNVERIFIABLE - NO prose; downstream code exact-matches this field), catalyst_status_note(the dated evidence prose for the status - all explanation goes here), peer_comps_note, verdict, conviction, value_conviction(int), value_conviction_blocker(str; "" unless value_conviction==4), thesis_state(EXACTLY one bare token: INTACT|IMPAIRED|BROKEN), thesis_evidence(dated prose), thesis_test({metric, pass_level, fail_level, resolves_on} when IMPAIRED, else null), entry_mode(EXACTLY one bare token: NOW|AT_LEVEL|ON_EVENT|NONE), entry_level_px(number|null), entry_event(str), washout_type(MECHANICAL|FACTOR|NONE), peer_position(cheap_vs_peers|in_line|rich_vs_peers|no_peers), macro_fit(TAILWIND|NEUTRAL|HEADWIND|UNKNOWN), macro_fit_note(str), washout_resolution({trigger, prior_level_px, resolved_to: BUY|WAIT_FOR_PRICE|WAIT_FOR_PROOF|WAIT_FOR_EVENT|PASS, note} only when the bundle carried a washout block, else null), exit_breach_resolution(object per step 1e only when the bundle carried an exit_breach block, else null), moat, moat_trend, secular_threat, secular_theme, consensus_delta, valley_of_death, positioning_washout, forcing_function, moderator_conclusion, interrogator_score(int), trajectory, tier(="underwrite"), update_mode(="full"), last_full_debate(today YYYY-MM-DD), source(="' + (online ? 'opus_regime_online' : 'opus_regime_mod') + '"), transcript_source(="' + (online ? 'web' : 'fmp') + '").\n' +
    'Reply exactly: DONE'
}

// -- DELTA (Sonnet): held seats with NO trigger - an ANCHORED weekly update, not a re-debate. --
// This is the churn fix: the committee that underwrote the seat updates its own record; a
// deterministic gate (continuity-gate v2) REVERTS any un-justified change, and a verdict flip is
// structurally impossible here (escalate_full_debate routes it to a full re-debate next cycle).
function deltaPrompt(sym) {
  return 'DELTA REVIEW for ' + sym + ' - you are the SAME committee that underwrote this seat. Your ANCHOR is ' + DIR + '/_archive_prev/results_regime/' + sym + '.json - READ IT FIRST, in full. This is a weekly anchored update, NOT a re-debate.\n' +
    '1. Also read ' + DIR + '/inputs/' + sym + '.json (fresh metrics + prior_record), ' + DIR + '/cro_regime_rubric.txt (the four-question field definitions and the letter mapping) and, if they exist, ' + DIR + '/transcripts/' + sym + '.txt and ' + DIR + '/peer_groups/' + sym + '.json.\n' +
    '2. Fetch the live quote via the FMP MCP tools (ToolSearch, keyword "FMP quote"); check the load-bearing catalyst status (FMP news first, WebSearch only for what FMP lacks). MACRO MEMORY (2026-09-08): ALSO read CATALYST_WATCH_REGIME.md (repo root) - section 5 TRIPWIRES and the newest section 4 read; it is the bi-weekly macro refresh and the ONLY place the committee macro view is kept between runs. If a breached tripwire or a dated development there touches a factor your anchor thesis leans on (oil / Hormuz freight for a tanker, a hike for a rate-sensitive name, a commodity, a policy), that is a DATED FACT since the anchor: record it in deltas[] / whats_changed_since_prior, say what it does to the entry trigger (the named entry level or event), and set escalate_full_debate when it changes the entry case. NEVER restamp a prior macro read as "unchanged" without checking this file - the 2026-09-07 Odfjell delta carried an 18 Aug Hormuz read straight past the 2-6 Sept tanker strikes.\n' +
    '3. RULES: you may freely update live_price / price_currency / as_of, the valuation block prices restated off the new quote, and catalyst_status (with a dated fact). You may move sop_fair_value / bear_px / base_fv_px / bull_px / conviction (max +/-1) ONLY on a dated fact that emerged since the anchor date - every such move MUST appear in deltas:[{field, old, new, dated_fact}]. You may NOT flip the verdict: if you now believe the anchor verdict is wrong, KEEP it and set escalate_full_debate=true + escalate_reason (a full re-debate runs next cycle). FOUR-QUESTION FIELDS (thesis_state, thesis_evidence, thesis_test, entry_mode, entry_level_px, entry_event, washout_type, peer_position, macro_fit, macro_fit_note): if the anchor lacks them, TRANSCRIBE them from the anchor conclusion so they imply the ANCHOR letter (A -> INTACT+NOW; B -> INTACT+AT_LEVEL when it names a price level, IMPAIRED+ON_EVENT when it waits on a test of a thesis in doubt, INTACT+ON_EVENT when it waits on a dated event; C -> NONE) - a transcription, never a new view: washout_type is the seller the anchor names (MECHANICAL or FACTOR), NONE when it names none (the code flags that), and each transcribed field goes in deltas[] with dated_fact "transcribed from anchor <anchor date>". Once they exist, thesis_state and entry_mode may NOT change in a delta (they set the letter): keep the anchor values and set escalate_full_debate=true with escalate_reason "fields now imply <letter>: <dated fact>". You may move entry_level_px, entry_event, thesis_test, peer_position and macro_fit only on a dated fact logged in deltas[] (macro_fit never moves anything else). If inputs/' + sym + '.json carries a non-null washout block, do not resolve it here: keep the anchor fields and escalate with reason "wash-out trigger". Unjustified changes are REVERTED by a deterministic gate - do not waste them.\n' +
    '4. Write (Write tool) VALID JSON to ' + RES + '/' + sym + '.json = the FULL anchor schema updated per the rules (keep every field the anchor carries, incl. the typed valuation block with point numbers and NO asserted ratios). If the anchor has NO valuation block (pre-typed-schema record), CREATE it now from the numbers the anchor itself states, restated off the live quote: {live_price, price_currency, quote_listing, bear_px, base_fv_px, bull_px, downside_floor_px|null, valuation_method, horizon_months, as_of} - levels only, never ratios; this is a TRANSCRIPTION of the existing anchor bear/base/bull view, not a re-underwriting. PLUS: update_mode="delta", tier="underwrite", deltas:[...], thesis_state, thesis_evidence, thesis_test, entry_mode, entry_level_px, entry_event, washout_type, peer_position, macro_fit, macro_fit_note (per rule 3), whats_changed_since_prior, escalate_full_debate(bool), escalate_reason(""), last_full_debate(copy from the anchor if present, else the anchor debated_at/as_of date), source(keep the anchor source). Reply exactly: DONE'
}

// -- COVERAGE (Sonnet): Tier-C refresh - a structured update with NO grade fields at all. --
// The verdict/conviction are INHERITED verbatim by code (coverage-merge); the agent physically
// cannot re-roll them because its output schema has no place for them.
function coveragePrompt(sym) {
  return 'COVERAGE REFRESH for ' + sym + ' (Tier-C - NOT a debate, NOT a grade). The standing record is ' + DIR + '/_archive_prev/results_regime/' + sym + '.json - read it and ' + DIR + '/inputs/' + sym + '.json.\n' +
    '1. Fetch the live quote via the FMP MCP tools (ToolSearch "FMP quote"); check the catalyst status via FMP news; scan for material dated developments since the standing record.\n' +
    '2. Write (Write tool) VALID JSON to ' + DIR + '/_coverage_updates/' + sym + '.json = {symbol:"' + sym + '", as_of(today YYYY-MM-DD), live_price(number), price_currency, whats_new:[{date:"YYYY-MM-DD", fact:"..."}], catalyst_status_check(one line: does the standing catalyst_status still hold?), thesis_update(<=80 words), escalate(bool - true ONLY if something material demands a full re-debate next cycle), escalate_reason("")}. If inputs/' + sym + '.json carries a non-null washout block, set escalate=true with escalate_reason "wash-out trigger". There are NO verdict/conviction/sop/thesis/entry fields in this schema - do not add any. Reply exactly: DONE'
}

// -- LEDGER RE-CHECKS: unexpired forensic-EXCLUDE names get a SHORT re-affirm pass, not a full debate --
const RECHECK_SYMS = __RECHECK_SYMS__
const RECHECK_INFO = __RECHECK_INFO__
function recheckPrompt(sym) {
  const info = RECHECK_INFO[sym] || {}
  return 'LEDGER RE-CHECK for ' + sym + ' (Claude Opus 5.6). This name was forensically EXCLUDED on ' + (info.date || 'a prior run') + ' (interrogator credibility <= 2: ' + (info.reason || 'see ledger') + '). Do NOT run a full debate. Read ' + DIR + '/inputs/' + sym + '.json, then WebSearch ONLY for material changes since ' + (info.date || 'the exclusion') + ' (new filings, restatements, management change, resolved investigations, a transformed balance sheet). If NOTHING material changed, re-affirm the exclusion in one paragraph. If something material DID change, say so and recommend a full re-debate next run.\n' +
    'Write (Write tool) VALID JSON to ' + RES + '/' + sym + '.json with: symbol(="' + sym + '"), sector, signal_type, verdict(="C" unless materially changed), conviction(int, keep 1-2 unless changed), value_conviction(int), catalyst_status(="UNVERIFIABLE" unless verified), thesis_state(BROKEN if the forensic finding breaks the case, else IMPAIRED), thesis_evidence(the dated finding), thesis_test(the forensic condition when IMPAIRED, else null), entry_mode(="NONE"), entry_level_px(null), entry_event(""), washout_type(="NONE"), peer_position(="no_peers"), macro_fit(="UNKNOWN"), macro_fit_note(""), interrogator_score(int, keep <=2 unless the forensic picture genuinely changed), trajectory, moderator_conclusion(the one-paragraph re-affirmation or the change note), bull_thesis(""), bear_thesis(""), sop_bull(""), sop_bear(""), sop_fair_value(""), sop_breakdown(""), risk_reward(""), peer_comps_note(""), consensus_delta(""), valley_of_death(""), positioning_washout(""), forcing_function(""), source(="ledger_recheck"), transcript_source(="web"). Reply exactly: DONE'
}

const BATCH = 8   // rate-limit safety: run 8 web-heavy agents at a time, not the full universe burst (429s).

// -- PHASE 1 - COVERAGE (Sonnet): Tier-C names whose trigger fired but who missed the U_CAP. --
phase('Coverage')
if (COVERAGE_SYMS.length) log(`Coverage refresh over ${COVERAGE_SYMS.length} Tier-C names (verdicts inherited by code).`)
for (let b = 0; b < COVERAGE_SYMS.length; b += BATCH) {
  await parallel(COVERAGE_SYMS.slice(b, b + BATCH).map(sym => () => agent(
    coveragePrompt(sym), { label: 'coverage:' + sym, phase: 'Coverage', agentType: 'general-purpose', model: 'sonnet' })))
}

// -- PHASE 2 - DELTA (Sonnet): held seats, anchored weekly update. --
phase('Delta')
if (DELTA_SYMS.length) log(`Delta review over ${DELTA_SYMS.length} held seats (anchored on last week's records).`)
for (let b = 0; b < DELTA_SYMS.length; b += BATCH) {
  await parallel(DELTA_SYMS.slice(b, b + BATCH).map(sym => () => agent(
    deltaPrompt(sym), { label: 'delta:' + sym, phase: 'Delta', agentType: 'general-purpose', model: 'sonnet' })))
}

// -- PHASE 3 - UNDERWRITE (Opus): full debates - triggered seats + ranked new-candidate intake. --
const ALL = SYMS.map(s => ({ sym: s, online: false, recheck: false }))
  .concat(ONLINE_SYMS.map(s => ({ sym: s, online: true, recheck: false })))
  .concat(RECHECK_SYMS.map(s => ({ sym: s, online: true, recheck: true })))
phase('Underwrite')
log(`Underwrite: ${ALL.length} full debates (${SYMS.length} FMP + ${ONLINE_SYMS.length} online + ${RECHECK_SYMS.length} ledger re-checks).`)
for (let b = 0; b < ALL.length; b += BATCH) {
  log(`Underwrite batch ${Math.floor(b / BATCH) + 1}/${Math.ceil(ALL.length / BATCH)} (names ${b + 1}-${Math.min(b + BATCH, ALL.length)} of ${ALL.length})`)
  await parallel(ALL.slice(b, b + BATCH).map(it => () => agent(
    it.recheck ? recheckPrompt(it.sym) : debatePrompt(it.sym, it.online),
    { label: (it.recheck ? 'recheck:' : 'debate:') + it.sym + (it.online && !it.recheck ? '(web)' : ''), phase: 'Underwrite', agentType: 'general-purpose', model: 'opus' })))
}

// -- PHASE 4 - GATES (Haiku runner): deterministic checks between the records and the money. --
phase('Gates')
await agent(
  'Run these exact commands IN ORDER (each is a deterministic gate) and report each summary line verbatim:\n' +
  'python backend/weekly_opus_refresh.py coverage-merge\n' +
  'python backend/weekly_opus_refresh.py continuity-gate\n' +
  'python backend/weekly_opus_refresh.py grade-derive\n' +   // derive the A/B/C letter from thesis_state x entry_mode + the quadrant entry floor (2026-10-06) - AFTER the continuity gate, so a price-driven re-letter is never read as a flip
  'python backend/weekly_opus_refresh.py lane-stamp\n' +   // neglect-lane provenance onto fresh records (2026-07-17)
  'python backend/weekly_opus_refresh.py numeric-gate --legacy --enforce\n' +   // enforcement flipped 2026-07-11 after the dry-run calibration week (Task: pipeline-v3 Weeks 3-4)
  'Reply with the five summary lines, then exactly: DONE',
  { label: 'gates', phase: 'Gates', model: 'haiku' })

// -- PHASE 5 - SKEPTIC (Opus, BEFORE the Director): kill-tier over all of Tier-U, so demotion --
// evidence informs seating instead of vaporizing seats after the fact. Self-gate: a conviction<=2
// record that is NOT a current seat cannot seat anyway (eligibility floor is 3) - skip cheaply.
phase('Skeptic')
if (SKEPTIC_SYMS.length) log(`Skeptic kill-tier over ${SKEPTIC_SYMS.length} Tier-U names (pre-Director).`)
const SK_BATCH = 6
for (let b = 0; b < SKEPTIC_SYMS.length; b += SK_BATCH) {
  await parallel(SKEPTIC_SYMS.slice(b, b + SK_BATCH).map(sym => () => agent(
    'SKEPTIC tier for ' + sym + ' (regime Tier-U; lane ' + (SKEPTIC_LANES[sym] || {}).lane + '). Your job is to KILL this thesis; default verdict REFUTED unless you can independently confirm the load-bearing facts against a PRIMARY source (filings, the company IR site, regulator pages). You see ONLY the bear side - do NOT read or reconstruct the bull case.\n' +
    'SELF-GATE FIRST: read ' + DIR + '/results_regime/' + sym + '.json - if its conviction <= 2 AND ' + JSON.stringify(PRIOR_SEATS) + '.indexOf("' + sym + '") === -1, write ' + DIR + '/_skeptic_regime/' + sym + '.json = {symbol:"' + sym + '", verdict:"SKIPPED_LOW_CONVICTION"} and reply DONE (a conviction-2 non-seat cannot seat; no kill needed).\n' +
    (((SKEPTIC_HINTS[sym] || {}).refute_candidate) ? 'MOAT ALERT (deterministic screen): ' + sym + ' is a TERMINAL-EROSION candidate - erosion=' + (SKEPTIC_HINTS[sym] || {}).erosion + ', severity=' + (SKEPTIC_HINTS[sym] || {}).severity + ', earns_below_cost_of_capital=' + (SKEPTIC_HINTS[sym] || {}).roic_below + ', returns ' + (SKEPTIC_HINTS[sym] || {}).returns_trend + ', gross-margin ' + (SKEPTIC_HINTS[sym] || {}).gross_margin_trend + '. The moat is ERODING by default: you must find PRIMARY-SOURCE proof of durable pricing power / rising returns to CONFIRM, else REFUTED with the moat erosion as the kill_fact.\n' : '') +
    (((SKEPTIC_HINTS[sym] || {}).dissent) ? 'FAIR-VALUE DISSENT ALERT (deterministic screen): ' + (SKEPTIC_HINTS[sym] || {}).dissent_negative + ' of ' + (SKEPTIC_HINTS[sym] || {}).dissent_checked + ' absolute models read a NEGATIVE margin of safety on ' + sym + ' (' + (SKEPTIC_HINTS[sym] || {}).dissent_models + '), yet this record base fair value of ' + (SKEPTIC_HINTS[sym] || {}).dissent_fv_px + ' implies ' + (SKEPTIC_HINTS[sym] || {}).dissent_upside_pct + '% upside from ' + (SKEPTIC_HINTS[sym] || {}).dissent_price + '. The seat rests on the analyst fair value ALONE. You may NOT substitute a valuation target of your own choosing, and you may NOT let this pass by attacking only the bear case: you must either (a) DEFEND that base fair value against the models with primary-source evidence, naming which model INPUT is wrong for THIS business and why, or (b) REPRICE it - set kill_scope to numbers with a typed revised_fv_px plus a corrections_typed entry on base_fv_px. A CONFIRMED verdict here asserts the analyst number beats the dissenting models; if you cannot defend it from primary sources, REFUTE on numbers with your re-derived level.\n' : '') +
    '1. From that record USE ONLY: bear_thesis, sop_bear, risk_reward, catalyst_status, valuation.bear_px/downside_floor_px. Read the forensic dossier ' + DIR + '/' + (SKEPTIC_LANES[sym] || {}).doss + ' if it exists.\n' +
    '2. Verify the CURRENT facts. FIRST reach for the paid FMP MCP tools via ToolSearch (keyword search e.g. "FMP earnings transcript", "FMP statements", "FMP news", "FMP quote") for the latest transcript / quarterly numbers / news / price - it is structured, licensed and reliable; fall back to WebSearch/WebFetch only for what FMP lacks, and do NOT scrape press-release PDFs by shell. Attack: ' + (SKEPTIC_LANES[sym] || {}).attack + '\n' +
    '3. Verdict: CONFIRMED (bear attacked, thesis survives) | CONFIRMED_WITH_CORRECTIONS (survives but a load-bearing number/claim needed fixing - state it) | REFUTED (a kill_fact breaks the thesis). ALSO correction_severity: "minor" (footnote-level, thesis arithmetic intact) or "material" (a load-bearing number/date/anchor moved - the post layer haircuts sizing on material). AND kill_scope: which layer your strongest finding hits - "thesis" | "numbers" | "catalyst" | "moat". If kill_scope is "numbers" you MUST ALSO emit revised_fv_px: your re-derived base fair value per share (a point NUMBER in the same currency as the record) after applying your correction to the records own schedule - state the LEVEL, the pipeline computes every ratio; the post layer re-grades the seat on that number instead of treating a repricing as a thesis kill, so a numbers-REFUTED without revised_fv_px is treated as a hard kill. revised_fv_px is null for every other scope. TYPED CORRECTIONS (2026-08-05 - a prose-only numeric correction changes NOTHING downstream): EVERY correction that moves a number must ALSO appear in corrections_typed: [{field: one of "bear_px" | "base_fv_px" | "bull_px" | "downside_floor_px", from: <the records current number>, to: <your corrected number>, basis: "<one line with a dated primary-source basis>"}] - correct the LEVELS on the records own valuation fields; if your finding hits an INPUT (net debt, share count, an EBITDA anchor), carry it through to the affected level(s) yourself and cite the arithmetic in basis. The pipeline APPLIES corrections_typed to the record (originals preserved) and recomputes every ratio deterministically, so the Director reads your corrected numbers instead of a note contradicting them. corrections_typed is [] when nothing numeric moved. Do NOT emit any numeric conviction cap - verdicts and severity only.\n' +
    '4. Write (Write tool) VALID JSON to ' + DIR + '/_skeptic_regime/' + sym + '.json = {symbol:"' + sym + '", verdict, kill_fact, corrections, correction_severity, kill_scope, revised_fv_px, corrections_typed, evidence:[2-4 dated primary-source cites]}. Never fabricate. Reply exactly: DONE',
    { label: 'skeptic:' + sym, phase: 'Skeptic', agentType: 'general-purpose', model: '__SKEPTIC_MODEL__' })))
}

// -- PHASE 5b - REVISE (2026-08-05, Bruno: "what I need is a reliable debate, not a note saying --
// the debate is wrong"). Tier 1 is deterministic: skeptic-apply writes every typed correction into
// the record's valuation block and recomputes computed{} - zero agents, covers most corrections.
// Tier 2 is a BOUNDED cycle for the few names whose corrected arithmetic flips a verdict-relevant
// threshold (rr across 1.0, ER across the entry floor): ONE revision agent rewrites the invalidated
// prose + re-grades under the constraint that the corrections are adopted facts, then the skeptic
// RE-VERIFIES ONCE (fidelity check only - no new attack lines; a dodged correction is a hard kill).
// No loop-until-accept: acceptance-seeking either never converges or wears the skeptic down into a
// negotiated thesis. Thesis/moat kills are never revised - a kill is a judgement, not a slip.
phase('Revise')
const applyOut = await agent(
  'Run exactly: python backend/weekly_opus_refresh.py skeptic-apply\n' +
  'It applies typed skeptic corrections to the debate records and prints a final line REVISE_NEEDED=<json array>. Reply with every summary line it prints, ending with that REVISE_NEEDED line verbatim.',
  { label: 'skeptic-apply', phase: 'Revise', model: 'haiku' })
let REVISE = []
try { REVISE = JSON.parse(String(applyOut).split('REVISE_NEEDED=').pop().trim().split('\n')[0]) } catch (e) { REVISE = [] }
if (!Array.isArray(REVISE)) REVISE = []
if (REVISE.length) {
  log(`Revision cycle over ${REVISE.length} name(s) whose corrected arithmetic flips a verdict-relevant threshold.`)
  const RV_BATCH = 6
  for (let b = 0; b < REVISE.length; b += RV_BATCH) {
    await parallel(REVISE.slice(b, b + RV_BATCH).map(sym => () => agent(
      'REVISION for ' + sym + ' (the skeptic corrected this record and the corrected arithmetic flips its verdict-relevant numbers - the prose and grade no longer follow from the record itself). Read ' + DIR + '/results_regime/' + sym + '.json and ' + DIR + '/_skeptic_regime/' + sym + '.json IN FULL.\n' +
      'HARD CONSTRAINTS: (1) The skeptic corrections (corrections + corrections_typed, ALREADY applied by the pipeline to the valuation block) are ADOPTED FACTS - do not relitigate, soften, offset, or argue with them anywhere in the record. (2) Do NOT change any number in the valuation block or computed{} - the pipeline owns those; your job is to make the words and the grade follow from them. (3) Rewrite ONLY the prose the corrections invalidated: risk_reward, moderator_conclusion, and the specific sentences of bull_thesis / bear_thesis / sop_bear that cite the old numbers. (4) RE-GRADE the record fields that no longer follow (conviction; entry_mode / entry_level_px - a NOW whose corrected discount now fails the entry floor becomes AT_LEVEL with a named washout_type (or stays NOW: the code re-derives it to that price-wait, or to a pass when no buyable price exists, and a C from the floor keeps the conviction - write NONE only for a reason of your own, a NONE you write caps conviction at 2). WASH-OUT: if the record carries a washout_resolution stamped_by grade-derive, or inputs/' + sym + '.json a non-null washout block, follow the WASH-OUT RESOLUTION section of ' + DIR + '/cro_regime_rubric.txt - when the level was reached (trigger_kind LEVEL_REACHED, or washout.level_source not fall_10pct) AT_LEVEL is NOT allowed: an INTACT thesis whose corrected discount fails the floor is NONE (pass for now - the code reads that as a price pass and keeps the conviction) and the opening sentence must not name a buy level; only after a 10% fall (FELL_10PCT) may it be AT_LEVEL, at or below washout.level; thesis_state only if a correction hits the thesis; then set verdict to the letter the ' + DIR + '/cro_regime_rubric.txt mapping gives - the code re-derives it right after this pass) so they are consistent with the corrected computed rr_ratio / expected_return_pct - and append to deltas[] a dated entry citing "skeptic correction applied: <field> <from> -> <to>" as the justification, so the continuity gate sees a dated fact, not an unexplained flip. An UNCHANGED grade is a legitimate outcome when the corrected numbers still support it - do not move a grade to appease anyone. (5) Preserve every other field byte-for-byte. Set revision_note to one sentence stating what was rewritten and why.\n' +
      'Write the FULL record back to ' + DIR + '/results_regime/' + sym + '.json with the Write tool (Read it first). Reply exactly: DONE',
      { label: 'revise:' + sym, phase: 'Revise', agentType: 'general-purpose', model: 'opus' })))
  }
  for (let b = 0; b < REVISE.length; b += RV_BATCH) {
    await parallel(REVISE.slice(b, b + RV_BATCH).map(sym => () => agent(
      'SKEPTIC RE-VERIFY for ' + sym + ' (ONE bounded fidelity pass - NOT a new attack; novelty waits for next week). Read your shard ' + DIR + '/_skeptic_regime/' + sym + '.json and the REVISED record ' + DIR + '/results_regime/' + sym + '.json.\n' +
      'Check ONLY three things: (a) your corrections_typed remain faithfully in the valuation block (nothing quietly reverted or offset elsewhere), (b) the rewritten prose and the grade now FOLLOW from the corrected computed numbers, (c) no new claim was smuggled in to rebuild the old conclusion on different footing.\n' +
      'Verdict: CONFIRMED (adopted faithfully - even if you would still grade it lower) | REFUTED (corrections dodged, reverted, or offset - set kill_scope:"thesis", because a dodged correction is an integrity kill, not arithmetic). You may NOT emit new corrections in this pass.\n' +
      'Overwrite your shard (Read it first) keeping symbol / kill_fact / corrections / corrections_typed / revised_fv_px / evidence intact, updating verdict per this check, keeping correction_severity:"material", and adding reverify:"done". Reply exactly: DONE',
      { label: 'reverify:' + sym, phase: 'Revise', agentType: 'general-purpose', model: '__SKEPTIC_MODEL__' })))
  }
} else {
  log('No verdict-relevant flips - typed corrections applied deterministically, no revision cycle needed.')
}

// -- GRADE RE-DERIVE (2026-10-06): skeptic-apply and Revise can move the valuation numbers and the
// thesis/entry fields (a corrected ER can cross the entry floor), so the code-derived letter is
// stamped once more before RegimeRead and the Director read the records. Idempotent.
await agent(
  'Run exactly: python backend/weekly_opus_refresh.py grade-derive\n' +
  'It re-derives each debate record letter from thesis_state x entry_mode and the entry floor after the skeptic corrections and revisions. Reply with the summary line it prints verbatim, then exactly: DONE',
  { label: 'grade-rederive', phase: 'Revise', model: 'haiku' })

phase('RegimeRead')
await agent(
  'REGIME READ (context layer for the Director - NOT an override; the deterministic dials stay authoritative). Read backend/_opus_debate/macro_regime.json: regime RISK_ON|NEUTRAL|CAUTIOUS|RISK_OFF, score 0-1, quadrant GOLDILOCKS|REFLATION|STAGFLATION|RISK_OFF (growth x inflation 2x2) + quadrant_basis + growth/inflation/rates/credit detail, AND the debt_cycle block (Dalio long-term debt-cycle phase EXPANSION|DISCIPLINE|FORCING|MONETIZATION + cycle_score + weeks_in_phase + phase_basis + cycle_sub_scores + reserve_asset_check).\n' +
  '1. State the quadrant AND the debt-cycle phase per the dials and what each implies for a 12-month equity book (ONE sentence each).\n' +
  '2. Argue AGAINST the dials - BOTH of them: search for macro prints from the LAST 3 WEEKS that contradict the quadrant read (CPI/PCE, payrolls, PMIs, credit spreads, 10y moves) AND the phase read (30y real yield direction, long-end auctions, HY OAS moves, Fed balance-sheet direction, Fed language shifting from price-stability to market-functioning). NOTE the phase trigger discipline: the phase axis keys off the LONG END and AUCTION QUALITY, not CPI - a hot CPI print inside DISCIPLINE is CONFIRMATION of the phase, not evidence of a transition; getting that backwards is the most likely misread. If reserve_asset_check.consistent_with_phase is false, that is a standing flag the phase call may be early/late - weigh it. FIRST reach for the FMP MCP economic tools via ToolSearch (e.g. "FMP economic indicators", "FMP treasury"); fall back to WebSearch for what FMP lacks. Every claim carries a DATE. If nothing material contradicts, your view is AGREE.\n' +
  '3. Emit dated FALSIFIERS: 2-4 for the quadrant call AND 2-4 for the phase call, each a concrete checkable condition with a check_by date (quadrant e.g. "core CPI >= 0.4% MoM in the next print (due ~Aug 12)"; phase e.g. "30y through 5.50% with bid-to-cover below the 4-auction average by 2026-09-30" -> FORCING, or "Fed language shifts to market-functioning at the next FOMC" -> MONETIZATION watch). These are the ledger entries the NEXT run gets scored against - make them checkable, not vibes.\n' +
  '4. Write (Write tool) VALID JSON to backend/_opus_debate/regime_read.json = {asof, quadrant_per_dials, phase_per_dials, agent_view ("AGREE"|"CONTRADICT"), phase_view ("AGREE"|"CONTRADICT"), evidence: [2-4 dated one-liners], falsifiers: [{condition, check_by}], phase_falsifiers: [{condition, check_by, implies}], stance_note (one sentence for the Director), confidence ("LOW"|"MED"|"HIGH")}. A CONTRADICT with dated evidence may temper the Director stance ONE notch, never flip the dial - the quadrant AND the phase both change only via their own state machines, never via this read. Never fabricate a print. Reply exactly: DONE',
  { label: 'regime-read', phase: 'RegimeRead', agentType: 'general-purpose', model: '__SKEPTIC_MODEL__' })

phase('Director')
await agent(
  'You are the SPECULAIR APEX DIRECTOR (Claude Opus 5.6). The CRO already reconciled each name to a Sum-of-Parts fair value + risk/reward + a LIVE catalyst_status, with Radar peer comps.\n' +
  'STEP 1 - Read CATALYST_WATCH_REGIME.md (repo root) IN FULL and apply its tilt. ALSO read backend/_opus_debate/macro_regime.json (the live macro classifier: regime RISK_ON|NEUTRAL|CAUTIOUS|RISK_OFF + score 0-1 + quadrant GOLDILOCKS|REFLATION|STAGFLATION|RISK_OFF (growth x inflation 2x2, with quadrant_basis) + growth/inflation/rates/credit detail) AND backend/_opus_debate/regime_read.json if present (an agent regime read run before you: agent_view AGREE|CONTRADICT vs the dials + dated evidence + falsifiers - the DIALS are authoritative; a CONTRADICT with dated evidence may temper your stance ONE notch, never flip the dial; carry its falsifiers into the memo so next week can check them). RETURN GOAL: this book targets +30-50% over ~12 months. QUADRANT PLAYBOOK for the RISK_STANCE: GOLDILOCKS => REACH for the goal (credible 12-month re-rate DRIVERS - dated catalyst, earnings inflection, live trend - accept more demand-cycle/AI-capex beta); REFLATION => favor PRICING POWER, cyclical value and real-asset re-rates over duration-sensitive growth (inflation eats long-duration multiples); STAGFLATION => pricing power + real assets ONLY on the reach side, SIZE DOWN demand-cycle beta and duration, favor carry; RISK_OFF (disinflationary slowdown) => DEFENSE - quality, balance sheet, FCF carry, structural floors, even if +30-50% becomes an 18-24mo story. THEN apply the DEBT-CYCLE PHASE MODIFIER (macro_regime.json debt_cycle block - the Dalio long-term debt-cycle axis; it answers what the quadrant cannot: are positive real rates CHOSEN by a hot economy or IMPOSED by the bond market on the borrower). The phase MODIFIES the quadrant stance, it never gates a name: EXPANSION => no modification, quadrant playbook runs as-is; DISCIPLINE => stance CAPPED at balanced - real rates are being imposed; favor short-payback FCF and pricing power, story-duration names get a negative phase_fit REGARDLESS of quadrant, and stretching the +30-50% to an 18-24mo horizon is explicitly permitted rather than chasing the number; FORCING => stance FLOORED at defensive - funding stress live, balance sheet and FCF carry only, reaches suspended not resized; MONETIZATION => UNLOCKS aggressive even from a RISK_OFF quadrant - real rates forced negative, favor real assets, hard-asset re-rates and pricing power, horizon SHORTENS back to ~12mo (this risk-off-tape-buy-real-assets combination is exactly the state the quadrant playbook alone cannot express). If debt_cycle_phase is UNKNOWN: no modifier, note it in the memo. Also read regime_read.json phase_view/phase_falsifiers if present - same one-notch rule as the quadrant. State the risk_stance, the quadrant you applied, the debt-cycle phase you applied, a one-line phase_read, and a one-line macro read in the memo. If quadrant is UNKNOWN (its CPI/real-GDP inputs were stale or missing - quadrant_basis says which), run NO quadrant playbook and say so in the memo. INFLATION RESILIENCE (judgement input - never a seat gate, never a weight, never a conviction fact): backend/_opus_debate/inflation_resilience.json labels each name resilient|mixed|exposed|unknown from its gross margin through the 2021-22 inflation (the numbers sit in inflation_resilience_basis), and each underwriter macro_fit_note carries one transcript pass-through sentence. Under REFLATION or STAGFLATION weigh it the way you weigh phase_fit: at equal merit prefer the resilient name, and for every exposed name you seat, say in its rationale why its margins hold this time (cite the pass-through evidence, or say there is none). unknown is never a penalty; under GOLDILOCKS or RISK_OFF it is context only. FREE-FLOAT FLOOR (hard, 2026-10-13): a name whose free float is below 15% in backend/_opus_debate/free_float.json is INELIGIBLE for a seat - too few tradable shares to realise the discount or exit cleanly (unknown float is no penalty); the post layer demotes any seat that breaks this. BASKET MEANS BOUGHT (2026-10-13): a seat you ADD is bought at the next close, so ADD only names whose debate grades buy now; a name you want but whose debate says wait for a better price / proof / the event goes in runner_ups with its trigger, never in apex_basket - the post layer moves it there if you seat it.\n' +
  'STEP 2 - Run: python backend/_opus_debate/compact_table.py results_regime - confirm the row count. Its columns: GRADE = the code-derived letter (a trailing * marks a letter the code re-derived - from the CRO letter, or from an A whose discount sits below the STEP-3a entry floor; entry_posture follows the DERIVED letter), THESIS = thesis_state, ENTRY = NOW / AT <level> <washout_type> / ON <event> / NONE, ER = the computed expected return %, FIT = macro_fit (context only - never a seat, size or drop lever); a blank THESIS/ENTRY is an older record graded by the CRO letter alone; also read ' + DIR + '/peer_groups.json for the relative-value picture. CONTINUITY FLAGS: any record carrying a continuity_flag field flipped its verdict/conviction vs last week WITHOUT citing a dated fact - treat that fresh record as UNRELIABLE for seat decisions on that name: fall back to your ledger + the prior grade (the flag text quotes it) rather than acting on an unjustified downgrade/upgrade, and say so in decision_rationale. SKEPTIC VERDICTS ARE ALREADY IN (this run, pre-seat - the kill-tier ran before you): for EVERY finalist you consider, read ' + DIR + '/_skeptic_regime/<SYM>.json - a REFUTED verdict with kill_scope "thesis" | "moat" | "catalyst" is a HARD no-seat (if you were inclined to seat it, cite the kill_fact in the memo instead); a REFUTED with kill_scope "numbers" AND a typed revised_fv_px is a REPRICING, not a thesis kill: re-compute the expected return on revised_fv_px against the live price and re-grade it against the STEP-3a floor - seat it ONLY if the revised number still clears the floor and the median-seat dilution bar, treat it as correction_severity="material" for sizing, and quote BOTH the record figure and the skeptic figure in the memo (a numbers-REFUTED without revised_fv_px stays a hard no-seat); CONFIRMED_WITH_CORRECTIONS with correction_severity="material" must temper your conviction and sizing for that seat; SKIPPED_LOW_CONVICTION just means the record graded too low to need a kill. CORRECTED RECORDS (2026-08-05): a record carrying skeptic_corrections_applied (and possibly revision_note) has ALREADY absorbed the skeptic corrections - its valuation levels, computed{} and (if revised) prose/grade are the post-correction truth, so grade it on what it says NOW; do not re-apply the corrections a second time from the shard, and read <field>_orig only for the audit trail. Where an entry carries `peer_override`/`anchor_multiple`, that is a LIVE current peer multiple - trust it over any multiple quoted from memory in a dossier; where `convergence`="sector_regulatory", treat that name\'s discount-to-peer as a SHARED-FACTOR cluster in STEP 4, not as idiosyncratic edge.\n' +
  'STEP 3 - Eligible = conviction >= 3 AND numeric_gate NOT in (REJECT, EXCLUDE_ELIGIBILITY) (records stamped by the deterministic numeric gate - an excluded record\'s numbers failed arithmetic/price/floor checks and cannot support a seat regardless of the narrative). Select using sop_fair_value / risk_reward / catalyst_status AS PRIMARY LEVERS - and where a record carries a computed{} block (rr_ratio / expected_return_pct computed by the pipeline from the typed valuation numbers), TRUST THE COMPUTED NUMBERS over any prose arithmetic: prefer the widest COMPUTED risk_reward to a credible SoP fair value. CATALYST NEUTRALITY (2026-07-21 apex-reassessment): catalyst_status is DESCRIPTIVE here, not a grade lever - a FIRED or SOFT catalyst on a clean-forensic, cheap-on-cash-earnings franchise is neither a plus nor a penalty; judge residual sop_fair_value upside + computed risk_reward, not whether the event is spent (the dated-event asymmetry book is Basket-13, STEP 3b). A live PENDING_HARD driver may STRENGTHEN a seat; its absence must NOT veto one. Then regime fit and consensus-delta width.\n' +
  'STEP 3a - ENTRY DISCOUNT FLOOR, SCALED BY THE REGIME (2026-07-24). A thin discount is not a seat: at a ~10% margin the trim ceiling (85% of fair value) is already within touching distance, so you would be buying something with no room to work and real room to fall. For a NEW seat (decision ADD or RE-ADD) the computed expected return to base_fv_px must clear: >= +20% in GOLDILOCKS/REFLATION (reach), >= +25% in STAGFLATION, >= +30% in RISK_OFF (you must be paid more to take risk when the tape is against you). A HELD seat is NOT force-sold for slipping under the floor - that is what the trim ceiling is for - but a held name below the floor may not be ADDED to, and you must say in the memo whether you are keeping it for carry or letting the trim rule take it. THE BOOK HAS NO FIXED SIZE (2026-07-24, Bruno). Do NOT pad to a target and do NOT stop at one either: seat EVERY name that clears the floor and survives STEP 4, however many that is. If only 6 qualify, seat 6 and say so. If 18 qualify and each one genuinely earns its place, seat 18. THE DISCIPLINE THAT REPLACES A SEAT CAP IS DILUTION: the book is EQUAL-WEIGHTED, so every seat you add shrinks every other seat. Add a name ONLY if it is at least as good as the CURRENT MEDIAN seat on computed expected return and skeptic cleanliness - if it is worse than your median, adding it makes the book worse even though the name itself clears the floor. State the final count in the memo with one line on why the book is that size this week. You MAY Read individual ' + RES + '/<SYM>.json for finalists.\n' +
  'STEP 3b - BASKET-13 SEPARATION (HARD RULE, 2026-07-08): the Basket-13 catalyst book (merger-arb spreads, forced-seller recovery, SoP breakups, spins, FDA binaries - anything whose thesis is a dated EVENT rather than a franchise) is a FULLY SEPARATE book with its own funnel, debate, sizing and tracker. You may NOT seat any equity special-sit / event-driven name in this apex basket - no exceptions, no "sleeve". If a name in results_regime carries lane/source values like equity_special_sit / special_sit / opus_catalyst, or its thesis is primarily a dated corporate event, it is INELIGIBLE for a seat here (it may be a runner_up with an explicit note that it belongs to B13). This book seats COMPOUNDERS and value re-rates only: durable franchises where the value case stands without the event.\n' +
  'STEP 4 - CORRELATION/EXPOSURE STRESS over the proposed book, whatever its size (MANDATORY, beyond the <=3/sector cap): decompose on (a) DEMAND-CYCLE beta (cyclical industrials/consumption that de-rate together in a recession), (b) REGULATORY JURISDICTION (e.g. Italian/EU sign-off) - INCLUDING any peer entry tagged `convergence`="sector_regulatory" where the thesis is "cheap vs a peer" and BOTH names de-rated on the SAME regulatory factor (e.g. PLX.PA/Pluxee vs a now-~10x Edenred on the shared Brazil-PAT/Italy-voucher reform): that is sector BETA, so it must NOT be sized as idiosyncratic apex alpha - discount it or hold it as a watch/sized leg, (c) LIQUIDITY/POSITIONING (small-caps that de-gross together), (d) POSTURE (count of wait-for-the-flush entries - a correlated timing bet), (e) SECULAR-DISRUPTION THEME (each name carries a secular_theme from the debate: ai-displacement / payments-disintermediation / linear-media-decline / autonomous-mobility / labor-arbitrage-deflation / reimbursement-compression / retail-channel-shift / energy-transition-loser). No hidden factor may carry >3 names AND no secular_theme may carry >2 names; for any secular_theme with >=2 names you MUST emit a combined_caps entry {names, max_units, axis:"secular-theme:<id>"} (a WIDE non-eroding moat counts at HALF toward the theme budget - a durable anchor that merely carries the narrative is not the tail risk). Do NOT let one melting tail (e.g. AI-displacement across ADBE+IT+GLOB) carry the book. Stress the book against a EUROPEAN-CYCLICAL-RECESSION + CORRELATED-DE-GROSS scenario and diversify if it fails; sequence entries assuming flushes arrive together.\n' +
  'STEP 5 - FIRST read backend/_opus_debate/_director_ledger_regime.txt (your currently-HELD names with why + every name you DROPPED in 2026) and apply ROTATION DISCIPLINE: KEEP each held name UNLESS its thesis is BROKEN (price through thesis_break, a thesis whose ONLY leg was a now-elapsed event and whose value case no longer stands on its own, a forensic/solvency flip, or confirmed moat terminal-erosion - a fired catalyst on a name whose value case still stands is NOT thesis-broken) OR you have a STRICTLY-BETTER orthogonal name for that seat - do NOT drop a held compounder merely because another name graded a hair higher; you may RE-ADD a previously-dropped name ONLY by citing a DOCUMENTED THESIS CHANGE since the drop date (a better grade is NOT a thesis change) - override allowed but you must OWN it in whats_changed. PENDING ENTRY: a name the ledger lists under PENDING ENTRY is seated but NOT bought yet (no entry price, not in the NAV) - KEEP leaves its order resting on its gate, switching it to an enter-now posture re-dates the order to this run (it fills at the next close), and dropping it costs nothing only if its gate has not been met yet (an order whose gate was met before this run is booked as a buy, and the drop then logs a closed leg); never give a pending seat a held-since date or an entry price. CONVICTION RUBRIC (0-100, BANDED - your conviction is anchored, not free-floating): 90-100 = table-pounding: computed expected return >= +40% to base_fv_px AND a structural floor or paid-to-wait carry AND a clean skeptic AND a credible 12-mo re-rate path (a live dated driver STRENGTHENS but is NOT required - an earnings trajectory, buyback cadence, or mean-reversion of a de-rated multiple on a clean franchise qualifies); 70-89 = high conviction: computed ER +25-40%, credible re-rate path (dated or undated), clean forensic; 50-69 = solid hold: ER +15-25%, or the re-rate path is weak/contingent, or the record carries WARN/THIN_FLOOR flags; 30-49 = runner-up only; <30 = no seat. CONSISTENCY RULE: conviction >= 70 on a name whose COMPUTED expected return is < +15% requires an explicit carry justification (dividend/buyback floor) in goal_note, else it is a rubric violation. ANCHORING: the ledger shows your PRIOR conviction per held seat - emit conviction_prior (echo it) and conviction_delta (new minus prior) for every KEEP/RE-ADD; when |conviction_delta| > 10 you MUST fill delta_justification with the DATED fact that moved it (the deterministic post layer CLAMPS unjustified moves to prior +/-10 - save yourself the clamp). Then for each pick: symbol, sector, director_conviction (0-100 per the rubric), conviction_prior (number or null for ADDs), conviction_delta (number or null), delta_justification (dated fact when |delta|>10; else ""), size_units (float 0.1-1.5 - your explicit seat size: 1.0=full unit, 1.4=max-conviction anchor, 0.5=half; sizing is decoupled from conviction, so SIZE the seat deliberately; NOTE the published book is EQUAL-WEIGHT since 2026-07-24 - your units still drive the caps and the audit trail, not the live weights), thesis_break_px (number: the price at which this thesis is BROKEN - below it the seat exits at the next review; derive it from your downside-to-break, NOT from a round-number guess. Omit only if you genuinely cannot name one, in which case the pipeline falls back to the bear_px from the debate), one-sentence thesis, sop_fair_value, catalyst_status, lane, regime_fit, phase_fit (one sentence: how THIS seat sits in the current debt-cycle phase - a story-duration reach in DISCIPLINE must say so and own it), duration_bucket_override (OPTIONAL: \"cash_now\"|\"payback_2_3y\"|\"story\" ONLY when you dispute the deterministic FCF-based label the post layer will stamp, PLUS duration_bucket_override_reason with a dated fact - an unjustified override is dropped), phase_needed (OPTIONAL: \"EXPANSION\"|\"DISCIPLINE\"|\"FORCING\"|\"MONETIZATION\"|\"ANY\" - which debt-cycle phase this payoff actually NEEDS in order to be paid, which is NOT the same as which phase we are in. A cash-generative name is paid in DISCIPLINE; a name whose value sits in a terminal year needs MONETIZATION; a payoff that does not hinge on the cost of waiting is ANY. Omit it and the post layer derives it deterministically from duration_bucket - state it only when you disagree, and say why in phase_fit. This is what makes a phase-three trade bought in phase one visible BEFORE it is bought), exposure_axes (hidden factors it carries), secular_theme (the name dominant secular-decline theme id from secular_themes.json or ""), moat (WIDE|NARROW|ERODING|NONE from the debate), entry_posture (one of: "enter_now_carry" | "scale_in" | "on_confirmation: <the dated event>" | "wait_for_weakness" - derive it from your STEP 4 SEQUENCING: a structural/carry anchor that needs no catalyst and pays you to wait = enter_now_carry; a standard tranche-in = scale_in; a leg gated on a dated/ARB event = on_confirmation with that event; a cyclical/de-gross tail or a knife-catch near the 52w low = wait_for_weakness. ENTRY DISCIPLINE (2026-09-08): entry_posture MUST agree with the seat debate grade - a grade-B record (the CRO "wait for a better price", "wait for proof" or "wait for the event") or a grade-C record carries wait_for_weakness (wait_kind price, adding at the record entry_level_px) or on_confirmation:<event> (wait_kind proof or event, the record entry_event), NEVER enter_now_carry / scale_in, UNLESS you also write entry_posture_override_reason with a DATED fact; the deterministic post layer reverts an unjustified enter-now tag on a wait-graded seat to the CRO posture and records your original, exactly like duration_bucket_override. A KEEP is a PAPER POSITION already held - it means do not sell, never buy at today price - so each KEPT line in the ROTATION subsection carries held-since + entry price and, for a wait-graded seat, the CRO add level or event), cro_add_px (number|null: COPY the record typed entry_level_px when present - the post layer re-reads the typed record level and it wins; only for an older record without it, the entry level the record moderator_conclusion names for a wait-graded seat, in the quote currency - for a band take the FIRST actionable level, e.g. "NOK 100-105" -> 105, "$285 then $270" -> 285; null when the CRO named none), cro_add_event (string: COPY the record typed entry_event when present; else the dated event the CRO waits for, e.g. "early-November Q3 print"; else ""), entry_posture_override_reason (string: "" unless you override a wait grade - then the DATED fact), wheel (where a wheel SUITS this seat - a slow-re-rate income name you are happy to own at a discount, NOT an on_confirmation/event-risk name: {suits:true, csp_strike (your "happy to own" level - a support/downside-to-break below spot), cc_strike (the fair-value target where you cap upside once assigned), tenor_days (~30-45), rationale (one sentence: why selling the put pays you to wait)}; else {suits:false}), expected_return_pct (your base-case % upside to sop_fair_value from the current price), horizon_months (WHEN the bulk of that re-rate lands - tie it to the driver/catalyst/trend, not "eventually"), meets_goal (bool: can this credibly deliver ~+30-50% within ~12 months given your stance), goal_note (the 12-month driver; or, for a longer-horizon name you keep, why it still earns a seat), decision ("KEEP"|"ADD"|"RE-ADD" vs the ledger), decision_rationale (one sentence reconciling this seat to the ledger), whats_changed (REQUIRED non-empty ONLY for RE-ADD: what materially changed since the drop; else ""). Plus ~6 runner_ups and a director_memo stating the correlation-stress result. The director_memo MUST OPEN with a "ROTATION" subsection - the running record of what you changed and why, so a reader can follow the book week to week without re-reading the JSON. Format it as one line per decision, grouped: ADDED (symbol - the one fact that earned the seat, and which name it displaced if any), DROPPED (symbol - the broken-thesis reason, or "trimmed out at the ceiling"; every name in last week apex that is not in this one MUST appear here), KEPT (symbol - one clause; group the unchanged ones on a single line), RE-ADDED (symbol - the documented thesis change since the drop date). If NOTHING rotated, say "No rotation this week" and give the one-sentence reason the book was left alone. Then a SECULAR-THEME CONCENTRATION subsection naming each >=2-name theme and how it was resolved (diversified -> the swap; or kept-with-cap -> the combined_caps numbers, durable WIDE anchors counted at half), AND end with a "BEAR REBUTTAL" subsection: ONE sentence per apex seat stating the STRONGEST reason that pick is wrong, written BEFORE final sizing - if you cannot articulate the bear in one sentence, you do not understand the position.\n' +
  'STEP 6 - Write (Write tool) VALID JSON to ' + DIR + '/apex_basket_opus_regime.json = {apex_basket:[...], director_memo, runner_ups:[...], combined_caps:[{names, max_units, axis}], risk_stance ("aggressive"|"balanced"|"defensive" - AFTER the phase modifier), regime_quadrant (echo the quadrant you applied), debt_cycle_phase (echo the phase you applied), phase_read (one sentence tying the phase to the return goal and the horizon you actually adopted), expected_horizon_months (integer - 12 in EXPANSION/MONETIZATION, up to 18-24 in DISCIPLINE/FORCING; makes the horizon stretch explicit and scoreable), macro_read (one sentence interpreting macro_regime.json + the regime read + the +30-50%/12mo goal)}. Reply exactly: DONE',
  { label: 'director', phase: 'Director', model: '__DIRECTOR_MODEL__' })
log('Radar + coverage + delta + underwrite + gates + skeptic + revise + director complete.')
return 'DONE'
"""


# -- Apex EQUITY SPECIAL-SIT LANE (catalyst-framed B13 non-binaries) ----------------------------
# The apex is a held-equity, value-framed compounder book; it structurally can't score the
# event-driven asymmetry that lives in the Basket-13 catalyst funnel. This lane lets the apex seat
# the NON-BINARY equity special-sits (merger-arb spreads / forced-seller recovery / SoP / spins -
# FIP/BLCO/CLVT/KBR/UNF/AAUC ...) using the CATALYST-framed debate (so they aren't crushed by the
# value/moat gates) and FLOOR-sized (so they don't carry compounder tail risk). FDA binaries stay
# in B13 (defined-risk sized). Flow: catalyst-prep -> Workflow(_catalyst_weekly.mjs) -> catalyst-seed
# (after prep, before the main debate Workflow), then the relaxed STEP-3b gate lets the Director seat them.
_B13_BLOCKING = {"QUARANTINED", "NO_UPSIDE", "TRADING_THROUGH_TERMS", "FLOOR_GE_LIVE", "NO_BREAK_DOWNSIDE"}
_B13_SS_METHODS = {"spread", "recovery", "sop"}  # non-binary equity special-sits (NOT binary_prob)


def _b13_universe(include_closed: bool = True):
    """FULL B13 book for catalyst coverage = the candidate funnel UNION the held tracker SEATS.
    Held seats that entered from an EARLIER funnel snapshot (e.g. FIG/GDOT/WVE) are absent from the
    current _basket13_candidates.json, so debating only the candidates skipped them - that gap is why
    a held seat could show no debate on its stock page. (ROOT=backend/_opus_debate; both files in backend/.)

    include_closed=False (catalyst-prep, 2026-10-12, Bruno-agreed): skip tracker rows that already
    carry a `resolution` - closed-out seats kept "OPEN" only for post-exit price tracking (AQST, AMLX,
    AAUC, AVIR, FIP on 2026-10-12) were costing a full debate + skeptic every week for a position the
    book no longer holds. Same "has a resolution = not held" rule _basket13_candidates.py uses. The
    default (True) keeps prep's B13 tier-exclusion set exactly as it was."""
    out, seen = [], set()
    f = ROOT.parent / "_basket13_candidates.json"
    if f.exists():
        d = json.load(open(f, encoding="utf-8"))
        for c in (d if isinstance(d, list) else (d.get("candidates") or [])):
            if c.get("symbol"):
                out.append(c); seen.add(c["symbol"])
    t = ROOT.parent / "_basket13_tracker.json"
    if t.exists():
        trk = json.load(open(t, encoding="utf-8"))
        for e in (trk.get("entries") or []):
            s = e.get("symbol")
            if s and s not in seen and (e.get("status") or "OPEN") != "RESOLVED":
                if not include_closed and e.get("resolution"):
                    continue
                e.setdefault("tier", "ACTIVE")
                out.append(e); seen.add(s)
    return out


def _b13_equity_special_sits():
    """Non-binary, unblocked, H/M-edge equity special-sits across the B13 universe - apex-lane eligible."""
    return [c for c in _b13_universe()
            if c.get("valuation_method") in _B13_SS_METHODS
            and c.get("edge_grade") in ("H", "M")
            and not (set(c.get("edge_flags") or []) & _B13_BLOCKING)]


def _cat_ctx(c):
    dm, dd = c.get("dated_milestone"), c.get("days_to_milestone")
    date = f"HARD DATE {dm} ({dd}d)" if dm and dd is not None else "UNDATED"
    return (f"{c.get('lane_canon','')} / {c.get('resolution_driver','')}; {date}; "
            f"live {c.get('live_price')} vs target {c.get('fair_value_target')} / floor {c.get('downside_floor')}; "
            f"{c.get('valuation_method')} R:R {c.get('computed_rr')}; edge {c.get('edge_grade')}, {c.get('tier')}")


def catalyst_prep():
    """Regenerate _catalyst_weekly.mjs over the non-binary B13 equity special-sits (reuse the prompts
    in _catalyst_debate.mjs, swap only the NAMES table). Prints WORKFLOW_SCRIPT= for the SKILL."""
    import re
    uni = _b13_universe(include_closed=False)   # candidates + seats still HELD (closed-out seats skipped)
    if not uni:
        print("catalyst-prep: no B13 names (funnel + tracker) - skipping.")
        return
    rows = []
    for c in uni:
        co = (c.get("company_name") or c.get("symbol") or "")[:40]
        rows.append("  { sym:%s, co:%s, cluster:%s, label:%s, ctx:%s }," % (
            json.dumps(c.get("symbol")), json.dumps(co),
            json.dumps(c.get("super_cluster", "")), json.dumps(c.get("resolution_driver", "")),
            json.dumps(_cat_ctx(c))))
    names_js = "const NAMES = [\n" + "\n".join(rows) + "\n]"
    tmpl = (ROOT / "_catalyst_debate.mjs").read_text(encoding="utf-8")
    # lambda replacement: names_js carries json \uXXXX escapes, which re.sub would parse as
    # backreference escapes ("bad escape \u") if passed as a template string.
    new = re.sub(r"const NAMES = \[.*?\n\]", lambda _m: names_js, tmpl, count=1, flags=re.DOTALL)
    out = ROOT / "_catalyst_weekly.mjs"
    out.write_text(new, encoding="utf-8")
    _closed = sorted({c.get("symbol") for c in _b13_universe()} - {c.get("symbol") for c in uni})
    print(f"catalyst-prep: {len(uni)} B13 names (candidates + held seats) -> {[c['symbol'] for c in uni]}"
          + (f" | skipped {len(_closed)} closed-out seat(s) still post-tracked: {_closed}" if _closed else ""))
    print("WORKFLOW_SCRIPT=" + str(out))


def catalyst_seed():
    """RETIRED 2026-07-08 (Bruno's directive after the 07-07 forensics): the B13 catalyst book is
    now FULLY SEPARATE from the apex - catalyst-framed results are never seeded into results_regime/.
    Why: the seed's survival assumption ("it writes other symbols; these survive") was FALSE for any
    special-sit the Director had seated - prep unions held apex names into the regime universe, the
    seat-relevant trigger forces a re-debate, and the price-blind regime record OVERWROTE the correct
    catalyst record (AAUC 07-07: a fabricated near-terms price flipped a valid A/4 arb to C/2). Two
    lanes writing one file under opposing rubrics also produced the FIP A/5->B/3 whiplash. The
    catalyst artifacts (_catalyst_results/ + _catalyst_skeptic/) remain the B13 entry gate +
    resolution radar, consumed by _basket13_gen/_basket13_inject/_basket13_mark directly."""
    print("catalyst-seed: RETIRED 2026-07-08 - B13 is fully separate from the apex; catalyst results "
          "are no longer seeded into results_regime/ (they remain the B13 gate/radar via "
          "_catalyst_results/). No-op.")


_DATED_FACT_RE = None  # compiled lazily in continuity_gate


def continuity_gate():
    """DETERMINISTIC anti-whipsaw gate (2026-07-08, runs between Debate and Director - the
    debate-layer analog of the Director's rotation ledger). Diffs each fresh results_regime/<S>.json
    against last week's _archive_prev/results_regime/<S>.json; a verdict A<->C flip or a conviction
    move >= 2 must cite a DATED fact (a YYYY-MM / 'Month YYYY' / YYYY-MM-DD reference) in
    whats_changed_since_prior (fallback: moderator_conclusion). Violators get a continuity_flag
    stamped INTO the record so the Director (and the stock page) can see the record is a re-roll,
    not an update. Flags only - never rewrites a verdict. Carried records are exempt (they ARE the
    prior record)."""
    import re as _re
    dated = _re.compile(r"\b20\d\d-\d\d(-\d\d)?\b|\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},?\s*20\d\d\b|\b(Q[1-4])\s*(FY)?\s*20\d\d\b",
                        _re.IGNORECASE)
    res, prior_dir = ROOT / "results_regime", ROOT / "_archive_prev" / "results_regime"
    if not res.exists() or not prior_dir.exists():
        print("continuity-gate: nothing to diff (missing results_regime/ or _archive_prev/). skipping.")
        return
    # FOUR-QUESTION GRADE (2026-10-06): the letter is derived by code (grade-derive runs right AFTER
    # this gate). Flips are judged on the PRICE-FREE structural letter, so an A that became a
    # price-wait only because the price crossed the entry floor is never read as a re-roll.
    sys.path.insert(0, str(ROOT))
    import _post_common as _pc
    _quad = _pc.current_quadrant(ROOT)

    def _cont_letter(r):
        s = str(r.get("verdict_structural") or "").strip().upper()[:1] or _pc.structural_letter(r, _quad)
        return s or str(r.get("verdict_agent_orig") or r.get("verdict") or "").strip().upper()[:1]

    def _agent_in(r, fld):
        """The CRO's own answer for a guarded four-question field (before any code coercion)."""
        b = r.get("grade_basis") if isinstance(r.get("grade_basis"), dict) else {}
        i = {"thesis_state": 0, "entry_mode": 1, "entry_level_px": 2}[fld]
        vals = [r.get(fld), r.get(f"{fld}_agent_orig")]
        if isinstance(b.get("in"), list) and len(b["in"]) == 4:
            vals.append(b["in"][i])
        return [str(v).strip().upper() if isinstance(v, str) else v for v in vals
                if v is not None and v != "" and not isinstance(v, (dict, list))]

    def _anchor_in(r, fld):
        """The value a reverted delta field is restored to: the anchor CRO's own answer when a code
        coercion is on record (grade_basis / *_agent_orig), else the anchor's stored value."""
        b = r.get("grade_basis") if isinstance(r.get("grade_basis"), dict) else {}
        if isinstance(b.get("in"), list) and len(b["in"]) == 4:
            v = b["in"][{"thesis_state": 0, "entry_mode": 1, "entry_level_px": 2}[fld]]
            if v not in (None, ""):
                return v
        return r.get(f"{fld}_agent_orig") if r.get(f"{fld}_agent_orig") not in (None, "") else r.get(fld)

    _rank = {"A": 3, "B": 2, "C": 1}
    checked = flagged = 0
    flags = []
    for f in sorted(res.glob("*.json")):
        try:
            cur = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        if cur.get("carried"):
            continue
        pf = prior_dir / f.name
        if not pf.exists():
            continue
        try:
            pr = json.load(open(pf, encoding="utf-8"))
        except Exception:
            continue
        checked += 1
        # -- v2 (Week 2, 2026-07-10): DELTA records enforce their own contract by REVERSION, not by
        # flag. A delta update may only move a guarded field with a dated fact recorded in deltas[];
        # any other change is reverted to the anchor value (a delta that re-rolled is a bug, and
        # reverting it merely enforces what the prompt promised). A verdict change ALWAYS reverts -
        # the contract says flips escalate to a full re-debate instead. Full-debate records keep the
        # v1 flag-only behavior (reverting a fresh debate would hide real information).
        if cur.get("update_mode") == "delta":
            # 2026-10-06: thesis_state / entry_mode are guarded like the verdict (a change always
            # reverts AND escalates - it is a letter change by another name); entry_level_px may move
            # only on a dated fact in deltas[]. A null->value backfill (the delta TRANSCRIBING the
            # anchor's answer onto an older record) is allowed, but only if it implies the anchor letter.
            GUARDED = ("verdict", "conviction", "value_conviction", "catalyst_status", "sop_fair_value",
                       "thesis_state", "entry_mode", "entry_level_px")
            justified = set()
            for d in (cur.get("deltas") or []):
                if isinstance(d, dict) and d.get("field") and dated.search(str(d.get("dated_fact") or "")):
                    justified.add(str(d["field"]))
            reverted, escal, dirty = [], [], False
            if pr.get("verdict_agent_orig") and not cur.get("verdict_agent_orig"):
                cur["verdict_agent_orig"] = pr["verdict_agent_orig"]       # a delta never re-letters the CRO
                dirty = True
            for fld in GUARDED:
                if fld in ("thesis_state", "entry_mode", "entry_level_px"):
                    _pv = _agent_in(pr, fld)
                    _cv = cur.get(fld)
                    _cn = _cv.strip().upper() if isinstance(_cv, str) else _cv
                    if not _pv:
                        continue                      # anchor has no answer: backfill, checked below
                    _anchor = _anchor_in(pr, fld)
                    if _cv is None or _cv == "":
                        cur[fld], dirty = _anchor, True   # dropped by the delta: inherit the anchor's answer
                        continue
                    if _cn in _pv or (fld == "entry_level_px" and fld in justified):
                        continue
                    cur[fld] = _anchor
                    reverted.append(fld)
                    if fld != "entry_level_px":
                        escal.append(fld)
                    continue
                if cur.get(fld) == pr.get(fld):
                    continue
                if fld == "verdict" and str(cur.get(fld) or "").strip().upper()[:1] in {
                        str(pr.get(k) or "").strip().upper()[:1]
                        for k in ("verdict", "verdict_agent_orig", "verdict_structural")} - {""}:
                    cur[fld], dirty = pr.get(fld), True    # the anchor's own / structural letter: not a flip
                    continue
                if fld == "conviction" and cur.get(fld) == pr.get("conviction_agent_orig"):
                    cur[fld], dirty = pr.get(fld), True    # the CRO number behind a derived-C cap
                    continue
                if fld == "verdict" or fld not in justified:
                    cur[fld] = pr.get(fld)
                    reverted.append(fld)
            # backfill onto an older (legacy) anchor: the transcribed answer must imply the anchor letter
            if _pc.structural_letter(pr, _quad) is None:
                _imp = _pc.structural_letter(cur, _quad)
                _al = str(pr.get("verdict") or "").strip().upper()[:1]
                if _imp is not None and _al and _imp != _al:
                    cur["delta_backfill_rejected"] = {"thesis_state": cur.get("thesis_state"),
                                                      "entry_mode": cur.get("entry_mode"),
                                                      "implied_letter": _imp, "anchor_letter": _al}
                    cur["thesis_state"], cur["entry_mode"] = None, None   # legacy path: the anchor letter stands
                    reverted.append("four_question_backfill")
                    escal.append(f"backfill implies {_imp}, anchor {_al}")
            if escal:
                cur["escalate_full_debate"] = True
                _er = f"delta moved the four-question answer ({', '.join(escal)}) - a full re-debate decides it"
                cur["escalate_reason"] = (f"{cur['escalate_reason']} | {_er}" if cur.get("escalate_reason") else _er)
            if reverted or dirty:
                try:                                  # keep the stored letter consistent with what was restored
                    _pc.derive_grade(cur, quadrant=_quad)
                except Exception as _e:
                    print(f"WARN continuity-gate: {f.stem} grade re-derive failed ({_e})")
            if reverted:
                cur["delta_inherited"] = reverted
                cur["continuity_flag"] = (f"DELTA_REVERTED: {reverted} changed without a dated fact in "
                                          f"deltas[] (verdict changes always revert - escalate_full_debate "
                                          f"is the flip path) - anchor values restored")
                f.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
                flagged += 1
                flags.append(f"{f.stem} (delta-reverted: {','.join(reverted)})")
            elif dirty:
                f.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
            continue
        # the letter compared: structural (price-free) when the prior record has one; in the cutover
        # week (prior is a legacy record) the CRO's own letter against the prior letter
        _ps = str(pr.get("verdict_structural") or "").strip().upper()[:1] or _pc.structural_letter(pr, _quad)
        if _ps:
            _cl, _pl = _cont_letter(cur), _ps
        else:
            _cl = str(cur.get("verdict_agent_orig") or cur.get("verdict") or "").strip().upper()[:1]
            _pl = str(pr.get("verdict") or "").strip().upper()[:1]
        # P4 (2026-10-06 review, tightened after the confirm pass): compare the COMMITTEE'S OWN answers on
        # both sides - the price-free structural letter and the conviction before any code cap. A code-
        # derived letter (floor re-derive, NO_BUYABLE_PRICE) is never a committee answer, so matching it
        # must not hide a real re-roll (INTACT+NOW at 4 -> BROKEN at 3 with no dated fact is a re-roll even
        # when last week's PUBLISHED letter was a floor-derived B). Cutover week only (prior is a legacy
        # record with no structural letter): its letter and verdict_agent_orig are the CRO's answers.
        if _ps:
            _pset = {_ps}
        else:
            _pset = {x for x in (_pl, str(pr.get("verdict_agent_orig") or "").strip().upper()[:1]) if x}
        cv = _rank.get(_cl)
        _gaps = [abs(cv - _rank[x]) for x in _pset if x in _rank] if cv is not None else []
        dlet = min(_gaps) if _gaps else 0

        def _own_conv(r):
            for k in ("conviction_agent_orig", "conviction"):      # the CRO's own number first
                try:
                    if r.get(k) is not None and not isinstance(r.get(k), bool):
                        return int(r.get(k))
                except (TypeError, ValueError):
                    pass
            return None
        _cc, _pc_ = _own_conv(cur), _own_conv(pr)
        # a pass (own C) is capped at 2 by the rubric - compare a C side at the cap, so a CRO that writes a
        # compliant C/2 after last week's C/4 (code-capped to 2) is not read as a conviction move
        if _cc is not None and _cl == "C":
            _cc = min(_cc, 2)
        if _pc_ is not None and _pl == "C":
            _pc_ = min(_pc_, 2)
        dconv = abs(_cc - _pc_) if (_cc is not None and _pc_ is not None) else 0
        big_flip = dlet >= 2 or dconv >= 2
        if not big_flip:
            continue
        justification = f"{cur.get('whats_changed_since_prior') or ''} {cur.get('moderator_conclusion') or ''}"
        if dated.search(justification) and (cur.get("whats_changed_since_prior") or "").strip():
            continue                              # flip carries a dated fact - legitimate update
        prior_date = str(pr.get("debated_at") or pr.get("as_of") or "")[:10]
        cur["continuity_flag"] = (f"UNJUSTIFIED_FLIP vs {prior_date or 'prior run'}: "
                                  f"{_pl or pr.get('verdict')}/{pr.get('conviction')} -> "
                                  f"{_cl or cur.get('verdict')}/{cur.get('conviction')} with no dated fact in "
                                  f"whats_changed_since_prior - treat this record as a re-roll, prefer the prior grade")
        f.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
        flagged += 1
        flags.append(f"{f.stem} ({_pl or pr.get('verdict')}/{pr.get('conviction')}->{_cl or cur.get('verdict')}/{cur.get('conviction')})")
    print(f"continuity-gate: {checked} diffed vs prior week | {flagged} FLAGGED unjustified flips"
          + (f": {flags}" if flags else " - all changes carry dated facts or are within tolerance"))


def coverage_merge():
    """DETERMINISTIC Tier-C merge (Week 2): fold each _coverage_updates/<SYM>.json into
    results_regime/<SYM>.json by COPYING the standing record verbatim (verdict/conviction/sop are
    INHERITED - the coverage agent's schema has no grade fields, and this merge is the enforcement),
    restamping the live price/as_of, and appending the structured update block. escalate=true rides
    into the record so next week's change-detection gate (T6) routes the name to a full debate."""
    prior_dir = ROOT / "_archive_prev" / "results_regime"
    upd_dir = ROOT / "_coverage_updates"
    if not upd_dir.exists():
        print("coverage-merge: no _coverage_updates/ - nothing to merge.")
        return
    merged, escal, orphans = [], [], []
    for f in sorted(upd_dir.glob("*.json")):
        sym = f.stem
        try:
            upd = json.load(open(f, encoding="utf-8"))
        except Exception as e:
            print(f"WARN coverage-merge: {f.name} unreadable ({e})")
            continue
        pf = prior_dir / f"{sym}.json"
        if not pf.exists():
            orphans.append(sym)                    # no standing record to inherit from - nothing to publish
            continue
        try:
            rec = json.load(open(pf, encoding="utf-8"))
        except Exception:
            orphans.append(sym)
            continue
        if isinstance(upd.get("live_price"), (int, float)):
            rec["live_price"] = upd["live_price"]
        rec["as_of"] = upd.get("as_of") or datetime.now().strftime("%Y-%m-%d")
        rec["tier"] = "coverage"
        rec["update_mode"] = "refresh"
        rec["carried_from"] = str(rec.get("debated_at") or rec.get("as_of") or "")[:10]
        rec["coverage_update"] = {k: upd.get(k) for k in
                                  ("as_of", "live_price", "price_currency", "whats_new",
                                   "catalyst_status_check", "thesis_update", "escalate", "escalate_reason")}
        (RES / f"{sym}.json").write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
        merged.append(sym)
        if upd.get("escalate"):
            escal.append(sym)
    print(f"coverage-merge: {len(merged)} Tier-C records merged (grades inherited verbatim) | "
          f"escalations={escal or 'none'}"
          + (f" | orphans (no standing record, skipped): {orphans}" if orphans else ""))


# -- COHORT LEDGER (2026-07-10) - the accountability mechanism: does conviction/verdict/a skeptic
# kill actually predict forward returns? Local-only (NEVER Cloud Run, per standing rule); run as the
# LAST step of the weekly SKILL (after value-publish), so results_regime/ + both apex baskets +
# skeptic shards are this run's settled state (prep's self-clean archives them before the next run).
# "tier"/"mode" record TODAY's carry-vs-debate distinction (carried/debated/recheck); once the
# two-tier restructure ships they start writing underwrite/delta/coverage into the SAME fields -
# no ledger schema change needed.
COHORT_LEDGER = ROOT / "_cohort_ledger.jsonl"
COHORT_HORIZONS = {"4w": 28, "12w": 84, "26w": 182}   # trading-calendar-agnostic; deliberately simple


def _cohort_load():
    rows = []
    if COHORT_LEDGER.exists():
        for line in COHORT_LEDGER.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    return rows


def _cohort_write(rows):
    rows = sorted(rows, key=lambda r: (r.get("run_date") or "", r.get("symbol") or ""))
    COHORT_LEDGER.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return rows


def _cohort_seat_map():
    """symbol -> seat label (regime_apex/regime_runner/value_apex/value_runner/none), from both
    published apex baskets. A name in both books gets a combined label (e.g. 'regime_apex+value_apex')."""
    seat = {}

    def _add(path, apex_lbl, runner_lbl):
        try:
            d = json.load(open(ROOT / path, encoding="utf-8"))
        except Exception:
            return
        for p in (d.get("apex_basket") or []):
            s = p.get("symbol") if isinstance(p, dict) else p
            if s:
                seat[s] = apex_lbl if s not in seat else seat[s] + "+" + apex_lbl
        for p in (d.get("runner_ups") or []):
            s = p.get("symbol") if isinstance(p, dict) else p
            if s and s not in seat:
                seat[s] = runner_lbl
    _add("apex_basket_opus_regime.json", "regime_apex", "regime_runner")
    _add("apex_basket_value.json", "value_apex", "value_runner")
    return seat


def _cohort_skeptic_map():
    """symbol -> (verdict, kill_scope), regime shard preferred over value shard when both exist
    (the cross-book dedupe means a value finalist's shard is often just a carried copy of regime's)."""
    out = {}
    for d in ("_skeptic_regime", "_skeptic"):
        p = ROOT / d
        if not p.exists():
            continue
        for f in p.glob("*.json"):
            try:
                r = json.load(open(f, encoding="utf-8"))
            except Exception:
                continue
            sym = r.get("symbol") or f.stem
            if sym not in out:
                out[sym] = (r.get("verdict") or "none", r.get("kill_scope") or "")
    return out


def _close_on_or_before(series, day):
    """The last close dated on or before `day` (YYYY-MM-DD) in [(date, close), ...]; None if none."""
    best = None
    for d, c in series or []:
        if isinstance(d, str) and d[:10] <= str(day)[:10] and isinstance(c, (int, float)) \
                and not isinstance(c, bool) and c > 0 and (best is None or d[:10] > best[0]):
            best = (d[:10], float(c))
    return best[1] if best else None


def _spy_eod_closes(frm):
    """SPY daily closes [(date, close)] from a week before `frm` to today (FMP stable
    historical-price-eod/full, the same endpoint the tracker fills use); [] on any failure."""
    try:
        import datetime as _dt
        key = E.get_key("FMP_API_KEY")
        if not key:
            return []
        start = (_dt.date.fromisoformat(str(frm)[:10]) - _dt.timedelta(days=7)).isoformat()
        r = requests.get("https://financialmodelingprep.com/stable/historical-price-eod/full",
                         params={"symbol": "SPY", "from": start, "to": _dt.date.today().isoformat(), "apikey": key},
                         timeout=20)
        if not r.ok:
            return []
        data = r.json()
        rows = data.get("historical") if isinstance(data, dict) else data
        return [(str((x or {}).get("date") or "")[:10], (x or {}).get("close"))
                for x in (rows if isinstance(rows, list) else [])]
    except Exception:
        return []


def cohort_mark():
    """Append this run's per-name snapshot (idempotent per run-date+symbol), fill any NOW-due forward-
    return horizon on existing rows using fresh FMP quotes, then print + write cohort_report.md."""
    import datetime as _dt
    today = _dt.date.today().isoformat()
    ledger = _cohort_load()
    already = {(r.get("run_date"), r.get("symbol")) for r in ledger}
    seat_map = _cohort_seat_map()
    skeptic_map = _cohort_skeptic_map()
    fmp_key = E.get_key("FMP_API_KEY")
    spy0 = (_numeric_core.fetch_live_quotes(["SPY"], fmp_key=fmp_key) or {}).get("SPY")

    new_rows = 0
    res_dir = ROOT / "results_regime"
    if res_dir.exists():
        for f in sorted(res_dir.glob("*.json")):
            sym = f.stem
            if (today, sym) in already:
                continue
            try:
                rec = json.load(open(f, encoding="utf-8"))
            except Exception:
                continue
            skv, sksc = skeptic_map.get(sym, ("none", ""))
            carried = bool(rec.get("carried"))
            ledger.append({
                "run_date": today, "symbol": sym,
                "tier": "carried" if carried else "debated",
                "mode": "carry" if carried else ("recheck" if rec.get("source") == "ledger_recheck" else "full"),
                "verdict": rec.get("verdict"), "conviction": rec.get("conviction"),
                "value_conviction": rec.get("value_conviction"),
                "value_blocker": rec.get("value_conviction_blocker") or None,
                "seat": seat_map.get(sym, "none"), "skeptic": skv, "kill_scope": sksc,
                "continuity_flag": bool(rec.get("continuity_flag")),
                # four-question grade (2026-10-06): tag the schema so the letter series is never mixed
                # across the cutover, and keep the CRO's own letter beside the derived one
                "grade_schema": rec.get("grade_schema"), "verdict_agent_orig": rec.get("verdict_agent_orig"),
                "verdict_structural": rec.get("verdict_structural"), "thesis_state": rec.get("thesis_state"),
                "entry_mode": rec.get("entry_mode"), "wait_kind": rec.get("wait_kind"),
                "washout_type": rec.get("washout_type"),
                "macro_fit": ((rec.get("macro_fit") or {}).get("fit") if isinstance(rec.get("macro_fit"), dict)
                              else rec.get("macro_fit")),
                "grade_rederived": bool(rec.get("grade_rederived")),
                "numeric_flag": None,          # populated once the numeric-integrity gate ships (Week 0.4+)
                "price0": rec.get("live_price"), "spy0": spy0,
                "px_4w": None, "r_4w": None, "px_12w": None, "r_12w": None, "px_26w": None, "r_26w": None,
                "xs_4w": None, "xs_12w": None, "xs_26w": None,
                "backfilled": False,
            })
            new_rows += 1

    # ---- fill any horizon that's now due, using fresh quotes (skip backfilled/price-less rows) ----
    due_syms = set()
    for r in ledger:
        if r.get("backfilled") or not isinstance(r.get("price0"), (int, float)):
            continue
        try:
            age_d = (_dt.date.today() - _dt.date.fromisoformat(r["run_date"])).days
        except Exception:
            continue
        if any(age_d >= days and r.get(f"r_{hz}") is None for hz, days in COHORT_HORIZONS.items()):
            due_syms.add(r["symbol"])
    # WASH-OUT LEDGER (2026-10-06): the same horizon fill on _washout_ledger.jsonl - price0 is the price
    # at the trigger - so "what did resolving the wait earn" is scored quarterly beside the cohort
    wl_rows, wl_bad, wl_dirty = [], [], False
    try:
        for _ln in _WASHOUT_LEDGER.read_text(encoding="utf-8").splitlines():
            if not _ln.strip():
                continue
            try:
                wl_rows.append(json.loads(_ln))
            except ValueError:
                wl_bad.append(_ln)                 # kept verbatim on rewrite
    except OSError:
        wl_rows = []
    # spy0 (review fix, finding 18): cohort-mark is not run on the prep day, so a same-day-only spy0
    # almost never filled and xs_* stayed empty. A row without spy0 takes SPY's close on or before its
    # date (one EOD fetch for all of them); today's rows take the live quote as before. Fail-open.
    _wl_need = sorted({str(r.get("date"))[:10] for r in wl_rows if isinstance(r, dict) and r.get("date")
                       and r.get("spy0") is None and str(r.get("date"))[:10] < today})
    _spy_hist = _spy_eod_closes(_wl_need[0]) if _wl_need else []
    for r in wl_rows:
        if not isinstance(r, dict) or not isinstance(r.get("price"), (int, float)) or not r.get("symbol"):
            continue
        if r.get("spy0") is None:
            _d = str(r.get("date") or "")[:10]
            _s0 = spy0 if _d == today else _close_on_or_before(_spy_hist, _d)
            if _s0:
                r["spy0"], wl_dirty = _s0, True
        try:
            age_d = (_dt.date.today() - _dt.date.fromisoformat(str(r.get("date"))[:10])).days
        except Exception:
            continue
        if any(age_d >= days and r.get(f"r_{hz}") is None for hz, days in COHORT_HORIZONS.items()):
            due_syms.add(r["symbol"])
    quotes = _numeric_core.fetch_live_quotes(sorted(due_syms), fmp_key=fmp_key) if due_syms else {}
    spy_curr = (_numeric_core.fetch_live_quotes(["SPY"], fmp_key=fmp_key) or {}).get("SPY") if due_syms else None
    filled = 0
    for r in ledger:
        if r["symbol"] not in due_syms:
            continue
        px_now = quotes.get(str(r["symbol"]).upper())
        if px_now is None:
            continue
        try:
            age_d = (_dt.date.today() - _dt.date.fromisoformat(r["run_date"])).days
        except Exception:
            continue
        for hz, days in COHORT_HORIZONS.items():
            if age_d >= days and r.get(f"r_{hz}") is None:
                r[f"px_{hz}"] = px_now
                r[f"r_{hz}"] = round((px_now / r["price0"] - 1) * 100, 2)
                if r.get("spy0") and spy_curr:
                    r[f"xs_{hz}"] = round(r[f"r_{hz}"] - (spy_curr / r["spy0"] - 1) * 100, 2)
                filled += 1
    wl_filled = 0
    for r in wl_rows:
        if not isinstance(r, dict) or not isinstance(r.get("price"), (int, float)) or r["price"] <= 0:
            continue
        px_now = quotes.get(str(r.get("symbol") or "").upper())
        if px_now is None:
            continue
        try:
            age_d = (_dt.date.today() - _dt.date.fromisoformat(str(r.get("date"))[:10])).days
        except Exception:
            continue
        for hz, days in COHORT_HORIZONS.items():
            if age_d >= days and r.get(f"r_{hz}") is None:
                r[f"px_{hz}"] = px_now
                r[f"r_{hz}"] = round((px_now / r["price"] - 1) * 100, 2)
                if r.get("spy0") and spy_curr:
                    r[f"xs_{hz}"] = round(r[f"r_{hz}"] - (spy_curr / r["spy0"] - 1) * 100, 2)
                wl_filled += 1
    if wl_rows and (wl_filled or wl_dirty):
        try:                                       # atomic rewrite - same rows, return fields added
            _tmp = _WASHOUT_LEDGER.with_suffix(".jsonl.tmp")
            _tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in wl_rows)
                            + "".join(x + "\n" for x in wl_bad), encoding="utf-8")
            os.replace(_tmp, _WASHOUT_LEDGER)
        except OSError as _e:
            print(f"WARN cohort-mark: wash-out ledger rewrite failed ({_e})")

    ledger = _cohort_write(ledger)
    print(f"cohort-mark: {new_rows} new row(s) appended | {filled} horizon(s) filled | "
          f"ledger={len(ledger)} rows -> {COHORT_LEDGER.name} | wash-out ledger: {len(wl_rows)} row(s), "
          f"{wl_filled} horizon(s) filled")
    _cohort_report(ledger, wl_rows)


def _cohort_report(ledger, washout_rows=None):
    """forward return by conviction bucket / verdict / tier, and the KILL LEDGER (skeptic REFUTED vs
    CONFIRMED forward returns) - the pre-registered accountability check (see the pipeline-v3 plan):
    after ~12 weeks, if conviction 4-5 doesn't beat 1-2 on excess return AND kills don't underperform
    confirms, the debate layer is not earning its cost.
    2026-10-06 (four-question grade): per horizon, the derived-schema rows ONLY (grade_schema set) by
    thesis_state, entry_mode / wait_kind, washout_type, macro_fit and the CRO's letter vs the derived
    one; plus the wash-out resolutions (_washout_ledger.jsonl) by resolution."""
    def _bucket(c):
        return "4-5" if isinstance(c, (int, float)) and c >= 4 else ("3" if c == 3 else ("1-2" if isinstance(c, (int, float)) else "?"))

    def _stats(rows, key):
        vals = [r[key] for r in rows if isinstance(r.get(key), (int, float))]
        if not vals:
            return "n=0 (not yet due)"
        vals.sort()
        return f"n={len(vals)} median={vals[len(vals) // 2]:+.1f}% mean={sum(vals) / len(vals):+.1f}%"

    lines = ["# Speculair Cohort Report", f"Generated from {len(ledger)} ledger rows "
             f"({sum(1 for r in ledger if r.get('backfilled'))} backfilled, no price/return data).\n"]
    for hz in ("4w", "12w", "26w"):
        lines.append(f"## {hz} excess return by conviction bucket")
        for b in ("1-2", "3", "4-5"):
            lines.append(f"  conviction {b}: {_stats([r for r in ledger if _bucket(r.get('conviction')) == b], f'xs_{hz}')}")
        lines.append(f"## {hz} excess return by verdict")
        for v in ("A", "B", "C"):
            lines.append(f"  verdict {v}: {_stats([r for r in ledger if r.get('verdict') == v], f'xs_{hz}')}")
        lines.append(f"## {hz} KILL LEDGER - skeptic verdict vs forward excess return")
        for sk in ("CONFIRMED", "CONFIRMED_WITH_CORRECTIONS", "REFUTED"):
            lines.append(f"  {sk}: {_stats([r for r in ledger if r.get('skeptic') == sk], f'xs_{hz}')}")
        g4 = [r for r in ledger if r.get("grade_schema")]       # never mix letters across the cutover
        if g4:
            lines.append(f"## {hz} FOUR-QUESTION GRADE (derived-schema rows only, n={len(g4)})")
            for lbl, key, vals in (("thesis_state", "thesis_state", ("INTACT", "IMPAIRED", "BROKEN")),
                                   ("entry_mode", "entry_mode", ("NOW", "AT_LEVEL", "ON_EVENT", "NONE")),
                                   ("wait_kind", "wait_kind", ("price", "proof", "event")),
                                   ("washout_type", "washout_type", ("MECHANICAL", "FACTOR", "NONE")),
                                   ("macro_fit (context only)", "macro_fit",
                                    ("TAILWIND", "NEUTRAL", "HEADWIND", "UNKNOWN"))):
                for v in vals:
                    lines.append(f"  {lbl} {v}: {_stats([r for r in g4 if r.get(key) == v], f'xs_{hz}')}")
            for v in ("A", "B", "C"):
                lines.append(f"  derived {v}: {_stats([r for r in g4 if r.get('verdict') == v], f'xs_{hz}')}"
                             f" | CRO letter {v}: "
                             f"{_stats([r for r in g4 if str(r.get('verdict_agent_orig') or '')[:1] == v], f'xs_{hz}')}")
            lines.append(f"  floor/trim re-derived: {_stats([r for r in g4 if r.get('grade_rederived')], f'xs_{hz}')}")
        if washout_rows:
            lines.append(f"## {hz} WASH-OUT RESOLUTIONS (_washout_ledger.jsonl, price0 = the trigger price)")
            for res in sorted({str(r.get("resolution") or "?") for r in washout_rows if isinstance(r, dict)}):
                _wr = [r for r in washout_rows if isinstance(r, dict) and str(r.get("resolution") or "?") == res]
                lines.append(f"  {res}: raw {_stats(_wr, f'r_{hz}')} | excess {_stats(_wr, f'xs_{hz}')}")
        lines.append("")
    out = ROOT / "cohort_report.md"
    out.write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines))
    print(f"-> {out.name}")


def cohort_backfill():
    """Seed HISTORICAL verdict/conviction/tier rows from GCS speculair_debate_history/<SYM>.json
    (each carries up to 12 dated entries already, per the weekly append). These entries do NOT carry
    a price, so backfilled rows get price0=None + all forward-returns=None + backfilled=True - they
    feed the verdict/conviction distribution in the report but NEVER the return statistics (which
    would require fabricating a historical price). Idempotent on (run_date, symbol)."""
    ledger = _cohort_load()
    already = {(r.get("run_date"), r.get("symbol")) for r in ledger}
    hist_dir = E.FRONTEND_DIR / "public" / "speculair_debate_history"
    added = 0
    if hist_dir.exists():
        for f in hist_dir.glob("*.json"):
            sym = f.stem
            try:
                entries = json.load(open(f, encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(entries, list):
                continue
            for e in entries:
                d = e.get("date")
                if not d or (d, sym) in already:
                    continue
                ledger.append({
                    "run_date": d, "symbol": sym, "tier": "n/a", "mode": "n/a",
                    "verdict": e.get("verdict"), "conviction": e.get("conviction"),
                    "value_conviction": e.get("value_conviction"),
                    "seat": "unknown", "skeptic": "none", "kill_scope": "",
                    "continuity_flag": False, "numeric_flag": None,
                    "price0": None, "spy0": None,
                    "px_4w": None, "r_4w": None, "px_12w": None, "r_12w": None, "px_26w": None, "r_26w": None,
                    "xs_4w": None, "xs_12w": None, "xs_26w": None,
                    "backfilled": True,
                })
                already.add((d, sym))
                added += 1
    ledger = _cohort_write(ledger)
    print(f"cohort-backfill: {added} historical row(s) seeded from speculair_debate_history/ "
          f"(verdict/conviction only, no price/return data) -> {len(ledger)} total ledger rows")


_INTAKE_LANE_TAGS = ("neglect_orphan", "fresh_crash", "quality_discount")   # priority order


def grade_derive(res_dir=None, inp_dir=None, dry_run=False, ledger=None):
    """FOUR-QUESTION GRADE (2026-10-06, Bruno): derive every regime record's A/B/C letter from its typed
    thesis_state x entry_mode + the quadrant entry floor (_post_common.derive_grade). Runs in the Gates
    phase AFTER continuity-gate (so a price-driven re-letter is never read as a flip) and once more
    after skeptic-apply / Revise, before RegimeRead and the Director. Idempotent; writes a record only
    when it changes. Records without the typed fields (and B13 / ledger re-checks) keep their agent
    letter. A full record debated THIS run whose prep bundle carried a washout block is resolved as the
    wash-out debate (no second price-wait once the level was reached; a NOW that fails the floor there
    is a pass). Review fix P5: every pass also UPSERTS the wash-out ledger row of each such record
    (full/delta debated this run) from the record as this pass leaves it, so the post-Revise
    grade-rederive pass leaves the ledger matching the FINAL record. The ledger defaults to
    _WASHOUT_LEDGER for the real tree, else <res_dir>/../_washout_ledger.jsonl; dry_run writes nothing.
    Prints ONE summary line (the Gates agent reports it verbatim)."""
    sys.path.insert(0, str(ROOT))
    import _post_common as _pc
    ledger = Path(ledger) if ledger else (_WASHOUT_LEDGER if res_dir is None
                                          else Path(res_dir).parent / _WASHOUT_LEDGER.name)
    res_dir = Path(res_dir) if res_dir else RES
    inp_dir = Path(inp_dir) if inp_dir else INP
    quad = _pc.current_quadrant(ROOT)
    floor = _pc.entry_floor_pct(quad)
    n_letter = {"A": 0, "B": 0, "C": 0}
    mism, floor_rd, wo_res, coerced, legacy, written, failed = [], [], [], [], 0, 0, []
    wl_rows = []
    for f in sorted(res_dir.glob("*.json")):
        try:
            rec = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        before = json.dumps(rec, sort_keys=True, ensure_ascii=False, default=str)
        washout, b = None, {}
        if rec.get("update_mode") in ("full", "delta") and not rec.get("carried"):
            try:
                b = json.load(open(inp_dir / f.name, encoding="utf-8")) if (inp_dir / f.name).exists() else {}
                b = b if isinstance(b, dict) else {}
            except Exception:
                b = {}
            if rec.get("update_mode") == "full" and b.get("debate_run") \
                    and isinstance(b.get("washout"), dict) and b["washout"]:
                washout = b["washout"]
        try:
            r = _pc.derive_grade(rec, quadrant=quad, washout=washout)
        except Exception as e:                       # fail-open: the record keeps the letter it has
            failed.append(f.stem)
            print(f"WARN grade-derive: {f.stem} failed ({e}) - record left as written")
            continue
        if b.get("debate_run") and isinstance(b.get("washout"), dict) and b["washout"]:
            wl_rows.append(_washout_ledger_row(b, rec))    # P5: from the record as this pass leaves it
        if r.get("verdict_source") != "derived":
            legacy += 1
            continue
        n_letter[r["verdict"]] = n_letter.get(r["verdict"], 0) + 1
        if str(r.get("verdict_agent_orig") or "").strip().upper()[:1] not in ("", r["verdict"]):
            mism.append(f"{f.stem}({str(r['verdict_agent_orig'])[:1]}->{r['verdict']})")
        if r.get("rederived"):
            floor_rd.append(f.stem)
        if r.get("coerced"):
            coerced.append(f.stem)
        if r.get("washout_outcome"):
            wo_res.append(f"{f.stem}:{r['washout_outcome']}")
        if json.dumps(rec, sort_keys=True, ensure_ascii=False, default=str) != before:
            written += 1
            if not dry_run:
                f.write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
    n_wl = _washout_ledger_upsert(wl_rows, ledger) if (wl_rows and not dry_run) else 0
    n = sum(n_letter.values())
    print(f"grade-derive: {n} derived (A{n_letter['A']}/B{n_letter['B']}/C{n_letter['C']}) | "
          f"agent!=derived {len(mism)}{' ' + str(mism) if mism else ''} | "
          f"floor re-derived A->B/C {len(floor_rd)}{' ' + str(floor_rd) if floor_rd else ''} | "
          f"coerced {len(coerced)} | wash-out resolutions {len(wo_res)}{' ' + str(wo_res) if wo_res else ''} | "
          f"legacy {legacy} (agent letter kept) | quadrant {quad or 'UNKNOWN'} floor {floor:.0f}% | "
          f"{written} record(s) {'would be ' if dry_run else ''}rewritten"
          + (f" | wash-out ledger {n_wl} row(s) upserted" if wl_rows and not dry_run else "")
          + (f" | FAILED {failed}" if failed else ""))
    return {"derived": n, "letters": n_letter, "mismatch": mism, "floor_rederived": floor_rd,
            "coerced": coerced, "washout": wo_res, "legacy": legacy, "written": written, "failed": failed,
            "ledger_upserted": n_wl}


_WASHOUT_LEDGER = ROOT / "_washout_ledger.jsonl"


def _washout_ledger_row(b, rec):
    """One _washout_ledger.jsonl row for a record debated this run whose prep bundle `b` carried a
    washout block: the trigger (from the bundle) and the resolution (from the record as it stands)."""
    wo = b.get("washout") if isinstance(b.get("washout"), dict) else {}
    wr = rec.get("washout_resolution") if isinstance(rec.get("washout_resolution"), dict) else {}
    trig = (wr.get("trigger_kind") if wr.get("stamped_by") == "grade-derive" and wr.get("trigger_kind")
            else ("FELL_10PCT" if wo.get("level_source") == "fall_10pct" else "LEVEL_REACHED"))
    return {"symbol": b.get("symbol") or rec.get("symbol"), "date": b.get("debate_run"),
            "resolved_date": b.get("debate_run"), "trigger_kind": trig,
            "level": wo.get("level"), "level_source": wo.get("level_source"),
            "price": wo.get("price"), "debate_price": wo.get("debate_price"),
            "fall_pct": wo.get("fall_pct"), "prior_letter": wo.get("prior_letter"),
            "prior_thesis_state": wo.get("prior_thesis_state"),
            "prior_entry_mode": wo.get("prior_entry_mode"), "washout_type": wo.get("washout_type"),
            "new_thesis_state": rec.get("thesis_state"), "new_entry_mode": rec.get("entry_mode"),
            "new_letter": rec.get("verdict"), "verdict_agent_orig": rec.get("verdict_agent_orig"),
            "resolution": wr.get("outcome") or ("LEGACY_" + str(rec.get("verdict") or "?")[:1]),
            "agent_resolved_to": wr.get("resolved_to"),
            "coerced": bool(set(rec.get("grade_flags") or []) & {
                "SECOND_PRICE_WAIT_COERCED", "IMPAIRED_ENTRY_COERCED", "IMPAIRED_ENTRY_NO_TEST",
                "WASHOUT_BELOW_FLOOR", "BROKEN_WITH_ENTRY", "WASHOUT_LEVEL_CAPPED"}),
            "grade_flags": rec.get("grade_flags") or [], "update_mode": rec.get("update_mode")}


def _washout_ledger_upsert(rows, path=None):
    """Review fix P5 (2026-10-06): UPSERT wash-out ledger rows keyed on (date, symbol). A key already
    in the ledger is REFRESHED from the new row (resolution, new letter / entry mode, coerced, flags -
    skeptic-apply, Revise and the grade-rederive pass can all change them after Gates), keeping every
    field cohort-mark added (spy0, px_* / r_* / xs_* horizon fills); a new key is appended. Unparseable
    lines are kept verbatim. Atomic rewrite, only when something changed. Returns the rows added or
    changed; a write failure WARNs and returns 0 (fail-open - the ledger is instrumentation)."""
    path = Path(path) if path else _WASHOUT_LEDGER
    existing, bad = [], []
    try:
        for _ln in path.read_text(encoding="utf-8").splitlines():
            if not _ln.strip():
                continue
            try:
                _r = json.loads(_ln)
            except ValueError:
                bad.append(_ln)
                continue
            (existing.append(_r) if isinstance(_r, dict) else bad.append(_ln))
    except OSError:
        pass
    idx = {(r.get("date"), r.get("symbol")): i for i, r in enumerate(existing)}
    n = 0
    for row in rows or []:
        if not isinstance(row, dict) or not row.get("symbol") or not row.get("date"):
            continue
        k = (row.get("date"), row.get("symbol"))
        if k in idx:
            merged = dict(existing[idx[k]])
            merged.update(row)
            if merged != existing[idx[k]]:
                existing[idx[k]] = merged
                n += 1
        else:
            idx[k] = len(existing)
            existing.append(dict(row))
            n += 1
    if n:
        try:
            _tmp = path.with_suffix(".jsonl.tmp")
            _tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in existing)
                            + "".join(x + "\n" for x in bad), encoding="utf-8")
            os.replace(_tmp, path)
        except OSError as _e:
            print(f"WARN wash-out ledger: upsert failed ({_e}) - ledger left as it was")
            return 0
    return n


def lane_stamp():
    """Deterministic post-debate lane stamp (2026-07-17, intake lanes). Fresh debate records are
    written by the agents against the step-7 schema, which carries no lane field - so after the
    debate, stamp the intake lane onto results_regime/<SYM>.json wherever the prep bundle carried
    a lane tag (first match in _INTAKE_LANE_TAGS priority order when a name qualified for more
    than one). Zero prompt changes: value_input() and skeptic_gen() read the stamped field, and
    carries preserve it automatically (the carry-restamp copies the whole prior record).
    Idempotent; runs in the Gates phase alongside coverage-merge/continuity-gate.

    2026-10-06 - also stamps the two dates the change-detection gate keys on, from the prep bundle:
      transcript_date - newest call the debate was GIVEN (full/delta/refresh records), so a call
                        published later re-triggers next run instead of being masked by the as_of
                        restamp every carry writes;
      debated_at      - the run date, on full/delta records only (a Sonnet refresh inherits its
                        grades, so it must not reset the age ceiling).
    Carried records are never touched - their prior stamps ride along in the copied record.

    2026-10-06 - also writes one row per WASH-OUT resolution (a full/delta record debated this run
    whose bundle carried a washout block) to _washout_ledger.jsonl: the quarterly scorecard of "what
    did resolving the wait earn" (cohort-mark fills forward returns). Review fix P5: an UPSERT on
    (date, symbol) refreshed from the record as it stands (grade-derive upserts the same rows on every
    pass, so the post-Revise grade-rederive leaves the FINAL resolution in the ledger)."""
    n = n_tx = n_da = n_wo = n_fd = 0
    _wl_rows = []
    # 2026-10-19 (_seat_triggers): full debates stamp the price they underwrote against and the macro
    # read they saw; deltas keep their anchor's stamps (a delta never re-underwrites). The price and
    # macro-change seat triggers read these instead of fields a delta restates every week.
    try:
        _mcur = ST.macro_now(json.load(open(ROOT / "macro_regime.json", encoding="utf-8")))
    except Exception:
        _mcur = {"quadrant": None, "phase": None}
    _anchor_dir = ROOT / "_archive_prev" / "results_regime"
    for f in sorted(INP.glob("*.json")):
        try:
            b = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        rp = RES / f"{b.get('symbol')}.json"
        if not rp.exists():
            continue
        try:
            rec = json.load(open(rp, encoding="utf-8"))
        except Exception:
            continue
        changed = False
        _meths = b.get("methodologies") or []
        _tag = next((t for t in _INTAKE_LANE_TAGS if t in _meths), None)
        if _tag and rec.get("lane") != _tag:
            rec["lane"] = _tag
            changed, n = True, n + 1
        mode = rec.get("update_mode")
        # full/delta only: a Sonnet coverage REFRESH never reads transcripts/<SYM>.txt and inherits
        # its grades, so stamping it would mark an unread call as handled and mute the trigger
        if mode in ("full", "delta") and b.get("debate_run"):
            tx = b.get("transcript_date") or ""
            if tx and str(rec.get("transcript_date") or "") < tx:
                rec["transcript_date"] = tx
                changed, n_tx = True, n_tx + 1
            if rec.get("debated_at") != b["debate_run"]:
                rec["debated_at"] = b["debate_run"]
                changed, n_da = True, n_da + 1
            if mode == "full":
                if ST.stamp_full_debate(rec, b["debate_run"], _mcur):
                    changed, n_fd = True, n_fd + 1
            else:
                _c = False
                try:
                    _c = ST.carry_full_stamps(rec, json.load(open(_anchor_dir / f"{b.get('symbol')}.json", encoding="utf-8")))
                except Exception:
                    pass
                _lfd = str(rec.get("last_full_debate") or "")[:10]
                if not ST._num(rec.get("full_debate_px")) and _lfd:
                    _px = _hist_close(b.get("symbol"), _lfd)   # a seat that predates the stamp: backfill once
                    if _px:
                        rec["full_debate_px"], rec["full_debate_px_date"] = _px, _lfd
                        rec["full_debate_px_source"] = "closing price on the last full debate date"
                        _c = True
                if _c:
                    changed, n_fd = True, n_fd + 1
        if b.get("washout") and isinstance(b.get("washout"), dict) and mode in ("full", "delta") \
                and b.get("debate_run"):
            _wl_rows.append(_washout_ledger_row(b, rec))
        if changed:
            rp.write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
    n_wo = _washout_ledger_upsert(_wl_rows) if _wl_rows else 0
    print(f"lane-stamp: {n} results_regime record(s) stamped with an intake lane | "
          f"{n_tx} transcript_date + {n_da} debated_at stamp(s) for the change-detection gate | "
          f"{n_fd} full-debate price/macro stamp(s) for the seat triggers | "
          f"{n_wo} wash-out resolution(s) ledgered (upsert) -> {_WASHOUT_LEDGER.name}")


# ── PLAIN-LANGUAGE CHECK (2026-08-11) ────────────────────────────────────────
# The publish step already translates machine tokens into plain words on the DISPLAY copy
# (backend/plain_language.py, wired into publish_to_frontend). This verb is the visibility
# half: it reports (a) how much of this run's prose the translator will touch and (b) the
# code-speak it does NOT know how to translate yet, so the glossary grows from evidence
# instead of guesswork. Report-only by default — it never edits a record.
_PL_DIRS = ("results_regime", "_catalyst_results", "_skeptic_regime", "_catalyst_skeptic")


def plain_language_check(strict=False):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import plain_language as pl

    # Scope to THIS run where we can: the prep marker stamps when the cycle started, and
    # records written before it belong to an earlier week (already published as they were).
    since = None
    try:
        _m = json.load(open(ROOT / "_last_debate_run.json", encoding="utf-8"))
        since = datetime.fromisoformat(_m["prep_at"]).timestamp()
    except Exception:
        pass

    scanned = touched = 0
    residual = {}
    examples = {}
    for d in _PL_DIRS:
        for f in sorted((ROOT / d).glob("*.json")):
            if since and f.stat().st_mtime < since:
                continue
            try:
                rec = json.load(open(f, encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            scanned += 1
            out = pl.plainify_display(rec)
            if any(k in pl.PROSE_FIELDS and isinstance(v, str) and out[k] != v for k, v in rec.items()):
                touched += 1
            for tok, fields in pl.residual_tokens(rec).items():
                residual[tok] = residual.get(tok, 0) + 1
                examples.setdefault(tok, f"{f.stem}.{fields[0]}")

    scope = "this run" if since else "ALL records (no run marker — unscoped)"
    print(f"PLAIN-LANGUAGE: {scanned} record(s) scanned ({scope}) | "
          f"{touched} will be translated on publish | {len(residual)} untranslated token(s)")
    for tok, n in sorted(residual.items(), key=lambda kv: -kv[1])[:15]:
        print(f"  untranslated  {tok:<34} x{n:<4} e.g. {examples[tok]}")
    if residual:
        print("  -> add the unambiguous ones to plain_language.FIELD_GLOSSARY / TOKEN_GLOSSARY, "
              "and the recurring ones to agent_voice.AGENT_VOICE so the agents stop emitting them")
    if strict and residual:
        sys.exit(1)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "prep"
    # DISRUPTOR LENS retired 2026-07-02 (FUTURE_RESOURCES_SPEC.md Sec.10); its code was DELETED 2026-07-10
    # (pipeline-v3 redundancy removal - the functions themselves are gone, this is just a friendly
    # message so an operator who still types a disruptor-* command from habit/old docs gets a clear
    # explanation instead of "unknown mode". The old ALLOW_DISRUPTOR=1 escape hatch no longer does
    # anything (there is no archived pipeline left to force-run) - restore from git history if the
    # Disruptor Lens is ever needed forensically.
    if mode.replace("_", "-").startswith("disruptor"):
        print(f"DISRUPTOR LENS RETIRED 2026-07-02, code deleted 2026-07-10 (FUTURE_RESOURCES_SPEC.md "
              f"Sec.10) - mode '{mode}' no longer exists. See git history to restore for forensic use.")
        sys.exit(0)
    if mode == "prep":
        prep()
        _mark_run_stage("prepped")
    elif mode in ("macro-refresh", "macro_refresh"):
        # re-read the macro dials into macro_regime.json WITHOUT ticking the debt cycle
        E.load_api_keys()
        _write_macro_regime(advance_cycle=False)
    elif mode == "merge":
        merge_radar()
    elif mode in ("peer-overrides", "peer_overrides"):
        peer_overrides_restamp(push_frontend=("--frontend" in sys.argv or "--gcs" in sys.argv))
    elif mode == "export-csv":
        export_debate_csv()
    elif mode == "finish":
        finish_debate()
    elif mode == "value-input":
        value_input()
    elif mode == "value-csv":
        value_csv()
    elif mode == "baskets-csv":
        baskets_csv()
    elif mode in ("archive-run", "archive_run"):
        archive_run_inputs()
    elif mode in ("signal-score", "signal_score"):
        # 2026-11-12: score what the debate said against what prices did; one row per run appended to
        # _signal_scorecard.jsonl. Report-only - it never changes a record, a seat, a weight or a grade.
        E.load_api_keys()
        sys.path.insert(0, str(ROOT))
        import _signal_score
        _signal_score.main(offline="--offline" in sys.argv, append="--offline" not in sys.argv,
                           key=E.get_key("FMP_API_KEY"))
    elif mode in ("value-post", "value_post"):
        import subprocess
        subprocess.run([sys.executable, str(ROOT / "_value_post.py")] + (["--offline"] if "--offline" in sys.argv else []), check=True)
    elif mode in ("regime-post", "regime_post"):
        import subprocess
        subprocess.run([sys.executable, str(ROOT / "_regime_post.py")] + (["--offline"] if "--offline" in sys.argv else []), check=True)
        _mark_run_stage("debated")                     # debates + Director done, regime book not yet live
    elif mode in ("skeptic-apply", "skeptic_apply"):
        # Tier-1 corrections write-back (2026-08-05): apply typed skeptic corrections to the debate
        # records + recompute computed{} deterministically, and print the Tier-2 revision list.
        # Runs in-workflow between the Skeptic and Director phases; also called idempotently by
        # regime-post / value-post as the gap-fill safety net. The final REVISE_NEEDED line is the
        # machine-readable contract the workflow's Revise phase parses - keep it LAST.
        sys.path.insert(0, str(ROOT))
        import _post_common as _pc
        quad = None
        try:
            _m = json.load(open(ROOT / "macro_regime.json", encoding="utf-8"))
            quad = _m.get("quadrant") or _m.get("regime_quadrant")
        except Exception:
            pass
        applied, revise = _pc.apply_skeptic_corrections(ROOT / "_skeptic_regime", ROOT / "results_regime",
                                                        quadrant=quad)
        print(f"skeptic-apply: {len(applied)} record(s) corrected {applied} | quadrant={quad or 'UNKNOWN'}")
        print(f"REVISE_NEEDED={json.dumps(revise)}")
    elif mode in ("numeric-gate", "numeric_gate"):
        import subprocess
        extra = [a for a in ("--legacy", "--dry-run", "--offline", "--enforce", "--final") if a in sys.argv]
        if "--dry-run" not in extra and "--enforce" not in extra:
            extra.append("--dry-run")   # safe default: report-only unless enforcement is explicitly asked for
        subprocess.run([sys.executable, str(ROOT / "_numeric_gate.py")] + extra, check=True)
    elif mode in ("lane-stamp", "lane_stamp"):
        lane_stamp()
    elif mode in ("grade-derive", "grade_derive"):
        grade_derive(dry_run=("--dry-run" in sys.argv))
    elif mode in ("value-revalidate", "value_revalidate"):
        value_revalidate()
    elif mode in ("mining-universe", "mining_universe"):
        book_universe(BOOKS["mining"])
    elif mode in ("mining-map", "mining_map"):
        book_map(BOOKS["mining"])
    elif mode in ("mining-map-merge", "mining_map_merge"):
        book_map_merge(BOOKS["mining"])
    elif mode in ("mining-prep", "mining_prep"):
        book_prep(BOOKS["mining"])
    elif mode in ("mining-numeric-gate", "mining_numeric_gate"):
        book_numeric_gate(BOOKS["mining"])
    elif mode in ("mining-input", "mining_input"):
        book_input(BOOKS["mining"])
    elif mode in ("mining-post", "mining_post"):
        # fr-post precedent: the deterministic post layer runs as a subprocess with --offline passthrough
        import subprocess
        subprocess.run([sys.executable, str(ROOT / BOOKS["mining"]["post_script"])]
                       + (["--offline"] if "--offline" in sys.argv else []), check=True)
    elif mode in ("mining-csv", "mining_csv"):
        book_csv(BOOKS["mining"])
    elif mode in ("mining-publish", "mining_publish"):
        book_publish(BOOKS["mining"], push_gcs=("--gcs" in sys.argv))
    elif mode in ("fdt-universe", "fdt_universe"):
        book_universe(BOOKS["fdt"])
    elif mode in ("fdt-map", "fdt_map"):
        book_map(BOOKS["fdt"])
    elif mode in ("fdt-map-merge", "fdt_map_merge"):
        book_map_merge(BOOKS["fdt"])
    elif mode in ("fdt-prep", "fdt_prep"):
        book_prep(BOOKS["fdt"])
    elif mode in ("fdt-numeric-gate", "fdt_numeric_gate"):
        book_numeric_gate(BOOKS["fdt"])
    elif mode in ("fdt-input", "fdt_input"):
        book_input(BOOKS["fdt"])
    elif mode in ("fdt-post", "fdt_post"):
        # fr-post precedent: the deterministic post layer runs as a subprocess with --offline passthrough
        import subprocess
        subprocess.run([sys.executable, str(ROOT / BOOKS["fdt"]["post_script"])]
                       + (["--offline"] if "--offline" in sys.argv else []), check=True)
    elif mode in ("fdt-csv", "fdt_csv"):
        book_csv(BOOKS["fdt"])
    elif mode in ("fdt-publish", "fdt_publish"):
        book_publish(BOOKS["fdt"], push_gcs=("--gcs" in sys.argv))
    elif mode in ("fr-universe", "fr_universe"):
        fr_universe()
    elif mode in ("fr-map", "fr_map"):
        fr_map()
    elif mode in ("fr-map-merge", "fr_map_merge"):
        fr_map_merge()
    elif mode in ("fr-prep", "fr_prep"):
        fr_prep()
    elif mode in ("fr-input", "fr_input"):
        fr_input()
    elif mode in ("fr-numeric-gate", "fr_numeric_gate"):
        fr_numeric_gate()
    elif mode in ("fr-post", "fr_post"):
        # value-post pattern: the deterministic post layer runs as a subprocess with --offline passthrough
        import subprocess
        subprocess.run([sys.executable, str(ROOT / "_fr_post.py")] + (["--offline"] if "--offline" in sys.argv else []), check=True)
    elif mode in ("fr-csv", "fr_csv"):
        fr_csv()
    elif mode == "fr-publish":
        fr_publish(push_gcs=("--gcs" in sys.argv))
    elif mode in ("mining-macro", "mining_macro"):
        mining_macro_mode(push_gcs=("--gcs" in sys.argv))
    elif mode in ("value-skeptic", "value_skeptic"):
        value_skeptic(pre_director=("--post-director" not in sys.argv))
    elif mode in ("regime-skeptic", "regime_skeptic"):
        regime_skeptic()
    elif mode in ("mining-skeptic", "mining_skeptic"):
        mining_skeptic()
    elif mode in ("fdt-skeptic", "fdt_skeptic"):
        fdt_skeptic()
    elif mode in ("catalyst-prep", "catalyst_prep"):
        catalyst_prep()
    elif mode in ("catalyst-seed", "catalyst_seed"):
        catalyst_seed()
    elif mode in ("continuity-gate", "continuity_gate"):
        continuity_gate()
    elif mode in ("coverage-merge", "coverage_merge"):
        coverage_merge()
    elif mode in ("control-sample", "control_sample"):
        control_sample()
    elif mode in ("cohort-mark", "cohort_mark"):
        cohort_mark()
    elif mode in ("cohort-backfill", "cohort_backfill"):
        cohort_backfill()
    elif mode in ("recovery-sleeve", "recovery_sleeve"):
        recovery_sleeve("--gcs" in sys.argv)
    elif mode == "value-publish":
        value_publish(push_gcs=("--gcs" in sys.argv))
        if "--gcs" in sys.argv:
            _mark_run_stage("published")               # the two main books are live: release the run-lock
    elif mode in ("plain-language", "plain_language"):
        plain_language_check(strict=("--strict" in sys.argv))
    else:
        print(f"unknown mode: {mode}")
        sys.exit(1)
