#!/usr/bin/env python3
"""Deterministic post-processing for the VALUE apex (audit fixes 1-5,7, 2026-06-09).

Validates / stamps backend/_opus_debate/apex_basket_value.json AFTER the Director and
BEFORE value_csv / value_publish. NEVER changes value-apex membership (design principle P1;
the sole exception is gate_sync, which may demote a globally-EXCLUDEd name on the REGIME side).
Idempotent: re-running with --offline reuses the cached market data, so output is byte-identical.

Pipeline order:
    value_input -> [Director writes apex_basket_value.json] -> value_post (THIS) -> value_csv -> value_publish

Usage:
    python _value_post.py            # live: fetch quotes + 2y charts, stamp, cache
    python _value_post.py --offline  # reuse cache (idempotency test)
"""
import json
import os
import sys
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))      # .../backend/_opus_debate
BK = os.path.dirname(_HERE)                             # .../backend
sys.path.insert(0, BK)
os.chdir(BK)
if not os.environ.get("FMP_API_KEY"):                  # match fmp_facts.py / _funded_leverage fallback
    from _fmp_key import fmp_key                     # env, else frontend/.env.local - never a literal
    fmp_key()
from screener_v6 import fmp, get_chart                  # noqa: E402  FMP REST + OHLCV
sys.path.insert(0, _HERE)                              # so the sibling _wheel module resolves
from _wheel import stamp_wheel                          # noqa: E402  CSP->CC wheel suggestion
import _post_common as _pc                              # noqa: E402  shared skeptic + weight builder (also used by _regime_post)

ROOT = Path("_opus_debate")
APEX_F = ROOT / "apex_basket_value.json"
GIN_F = ROOT / "value_grade_input.json"
RES_DIR = ROOT / "results_regime"
REGIME_F = ROOT / "apex_basket_opus_regime.json"
CACHE_F = ROOT / "_value_post_cache.json"

# (The 2026-06-09 one-off MEMO_UNITS migration map was deleted 2026-07-01 — the Director emits
# structured size_units since the 06-09 schema fix, so the map was dead weight that would have
# silently half-sized SAX.DE forever if it ever re-entered the book.)


def load():
    apx = json.load(open(APEX_F, encoding="utf-8"))
    gin = {x["symbol"]: x for x in json.load(open(GIN_F, encoding="utf-8"))}
    return apx, gin


# ───────────────────────── shared market blocks (moved to _post_common 2026-07-11) ─────────────────────────
# live_quotes / weekly_logrets / get_market / stress_block / corr_block / exits_block now live in
# _post_common as book-agnostic pure functions (value-book-parity guards for the regime book). The
# wrappers below bind THIS book's specifics — FMP fetcher, 760d chart window, _value_post_cache.json,
# bear_fv_px getter, XLY consumer beta, thesis_break_px getter — so behavior is byte-identical.

def live_quotes(symbols):
    """Batch quotes incl. yearHigh/yearLow (FMP stable batch-quote, comma symbols, chunked 50)."""
    return _pc.live_quotes(fmp, symbols)


def weekly_logrets(chart):
    """Resample an ascending OHLCV chart to the last close of each ISO week; return {YYYY-WW: logret}."""
    return _pc.weekly_logrets(chart)


def get_market(quote_syms, corr_syms, offline):
    """Fetch (or, --offline, reuse cached) live quotes + 2y weekly log-returns. Caches once for idempotency."""
    return _pc.get_market(quote_syms, corr_syms, offline, CACHE_F,
                          quotes_fn=live_quotes, chart_fn=lambda s: get_chart(s, days=760))


# ───────────────────────── 8b — skeptic kill-tier consumption (fork b: REFUTED demotes) ─────────────────────────
def consume_skeptic(apx):
    """Delegates to the SHARED _post_common.consume_skeptic (one implementation for both books —
    this used to be a pre-factoring duplicate with the same fail-OPEN hole that shipped the un-vetted
    06-30 books). The shared version adds the skeptic-COVERAGE stamps: apex members with no fresh
    shard get skeptic_verdict=MISSING (+ half-size via moat_per_name_cap), and a STALE REFUTED shard
    on a still-held member (the HRMY case) is stamped skeptic_stale_refuted instead of silently
    ignored. Fork (b) preserved: a fresh REFUTED member is DEMOTED to the front of runner_ups."""
    _pc.apply_skeptic_corrections(ROOT / "_skeptic", RES_DIR,   # Tier-1 write-back (2026-08-05):
                                  quadrant=apx.get("regime_quadrant"))    # typed corrections -> records
    return _pc.consume_skeptic(apx, APEX_F, ROOT / "_skeptic")


# ───────────────────────── Fix 2 — CRO-only legs ─────────────────────────
def stamp_cro_only(picks, gin):
    for p in picks:
        g = gin.get(p["symbol"], {})
        ms = g.get("mos_spread") or {}
        n_pos = sum(1 for v in ms.values() if isinstance(v, (int, float)) and v > 0)
        scan = g.get("scan_headline_mos_pct")
        p["mos_agreement_n"] = n_pos
        p["cro_only"] = bool(n_pos <= 2 and (not isinstance(scan, (int, float)) or scan < 10))


# ───────────────────────── Fix 3 — stale-anchor (deterministic half) ─────────────────────────
def stamp_stale_anchor(picks, gin):
    for p in picks:
        g = gin.get(p["symbol"], {})
        fired = False
        rf = RES_DIR / f"{p['symbol']}.json"
        if rf.exists():
            try:
                cs = (json.load(open(rf, encoding="utf-8")).get("catalyst_status") or "").upper()
                fired = cs.startswith("FIRED")
            except Exception:
                fired = False
        p["stale_anchor"] = bool(g.get("freshness_stale") and (g.get("eps_peak_ratio") or 0) >= 1.8 and fired)


# ───────────────────────── Moat terminal-erosion (ADDITIVE to peak/stale — targets moat decline) ─────────────────────────
def stamp_moat_erosion(picks, gin):
    """Carry the screener's deterministic moat signals onto each pick so build_weights can half-cap an
    eroding moat (moat_erosion=='CAP') and the skeptic targeting can see the value-destroyers. This is
    a SECOND family of teeth, separate from the cyclical-peak/stale-anchor gates (which stay as-is —
    they fixed a prior issue). NEVER changes membership (P1)."""
    for p in picks:
        g = gin.get(p["symbol"], {})
        p["moat_erosion"] = g.get("moat_erosion", "")
        p["erosion_severity"] = g.get("erosion_severity", "none")
        if g.get("moat_score") is not None:
            p["moat_score"] = g.get("moat_score")
        if not p.get("moat"):
            p["moat"] = g.get("moat", "")
        if not p.get("secular_theme"):
            p["secular_theme"] = g.get("secular_theme", "")
        # WASHOUT EXCEPTION (2026-07-21 apex-reassessment #4, deliberately NARROW): a deep-drawdown
        # entry (>=35% off the 52w high) on a NARROW/WIDE moat whose TREND is stable/widening (never
        # ERODING) relaxes the moat_erosion=='CAP' half-size to 0.75 in moat_per_name_cap. The CAP
        # flag often fires on cyclically-falling returns during exactly the drawdown that creates the
        # value entry; the trend gate keeps genuine eroders fully half-capped. Value book only.
        _off = g.get("pct_off_52w_high")
        p["washout_moat_exception"] = bool(
            p.get("moat_erosion") == "CAP"
            and isinstance(_off, (int, float)) and _off >= 0.35
            and str(p.get("moat") or "").upper() in ("WIDE", "NARROW")
            and str(g.get("moat_trend") or "").upper() in ("STABLE", "WIDENING"))


# ───────────────────────── Fix 5 — weight vector ─────────────────────────
def build_weights(apx, picks, extra_caps=None):
    """Normalize size_units -> weight_pct via the shared builder (_post_common). Per-name half-caps now
    include moat_erosion=='CAP' alongside cro_only (fix 2) / stale_anchor (fix 3); secular-theme
    concentration caps are appended to extra_caps so one melting tail cannot carry the book."""
    caps = list(extra_caps or []) + _pc.secular_theme_caps(picks)
    return _pc.build_weights(apx, picks, extra_caps=caps, per_name_cap=_pc.moat_per_name_cap)


def derive_entry_posture(p, rec=None):
    """Deterministic fallback for entry TIMING when the Director didn't tag one (Director always wins).
    enter_now_carry can't be derived (needs the carry signal) -> scale_in (which also means 'enter now')."""
    cat = str((p.get("catalyst_status") or (rec or {}).get("catalyst_status") or "")).upper()
    if cat.startswith("PENDING_HARD") or cat.startswith("ARB"):
        return "on_confirmation"
    blob = (str(p.get("entry_plan") or "") + " "
            + " ".join(str(a) for a in (p.get("exposure_axes") or [])) + " "
            + str(p.get("lane") or "")).lower()
    if any(k in blob for k in ("knife", "demand-cycle", "cyclical", "de-gross", "degross")):
        return "wait_for_weakness"
    return "scale_in"


def stamp_entry_posture(picks, gin=None):
    """Stamp entry_posture (WHEN to enter) when the Director didn't — his value always wins."""
    for p in picks:
        if p.get("entry_posture"):
            continue
        p["entry_posture"] = derive_entry_posture(p, (gin or {}).get(p["symbol"], {}))


def _entry_ctx(gin, quotes=None):
    """Per-seat context for _post_common.reconcile_entry_posture (2026-09-08): the debate grade
    (system-of-record = the record's verdict; gin's debate_verdict as fallback), the CRO's own
    conclusion paragraph, quote currency + live price from the record, and the PAPER entry from the
    value tracking file - so the memo can say "held since X at Y", not "buy here". Best-effort.
    2026-10-06 (four-question grade): also the record's typed thesis/entry fields, its base fair value,
    the quadrant entry floor and the expected return at the LIVE quote (else the record / gin price) -
    so an A seat under the floor can never say buy. No price -> er_pct None (fail-open)."""
    pos = {}
    try:
        pos = (json.load(open(Path(BK).parent / "frontend" / "public" / "speculair_value_tracking.json",
                              encoding="utf-8")) or {}).get("positions") or {}
    except Exception:
        pos = {}
    quotes = quotes or {}
    quad = _pc.current_quadrant(ROOT)
    floor = _pc.entry_floor_pct(quad)

    def ctx(sym):
        try:
            rec = json.load(open(RES_DIR / f"{sym}.json", encoding="utf-8"))
        except Exception:
            rec = {}
        g, pp = (gin.get(sym) or {}), (pos.get(sym) or {})
        base = _pc._pos_num((rec.get("valuation") or {}).get("base_fv_px"))
        px = (_pc._pos_num((quotes.get(sym) or {}).get("price")) or _pc._pos_num(rec.get("live_price"))
              or _pc._pos_num(g.get("price")))
        er = round((base / px - 1.0) * 100.0, 2) if (base and px and 0.2 < px / base < 5) else None
        return {"verdict": rec.get("verdict") or g.get("debate_verdict"),
                "conclusion": rec.get("moderator_conclusion") or "",
                "currency": rec.get("price_currency") or "",
                "live_px": rec.get("live_price") or g.get("price"),
                "entry_px": pp.get("entry_price"), "entry_date": pp.get("entry_date"),
                # a PENDING seat (seated, not bought yet) reads "pending since X" in the memo, never "held"
                "pending_since": pp.get("pending_since") if pp.get("entry_pending") else None,
                **{k: rec.get(k) for k in ("thesis_state", "entry_mode", "wait_kind", "entry_level_px",
                                           "entry_event", "thesis_test", "washout_type", "macro_fit",
                                           "peer_position", "grade_rederived")},
                "base_fv_px": base, "er_pct": er, "floor_pct": floor, "quadrant": quad or "UNKNOWN"}
    return ctx


def stamp_entry_plans(picks, quotes):
    """Fix 5c — display-only tranching guidance from distance to the 52w low."""
    for p in picks:
        q = quotes.get(p["symbol"]) or {}
        px, lo = q.get("price"), q.get("yearLow")
        near = isinstance(px, (int, float)) and isinstance(lo, (int, float)) and lo > 0 and (px / lo - 1) < 0.05
        p["entry_plan"] = "3 tranches / 4 wks (knife: <5% above 52w low)" if near else "2 tranches / 2 wks"


def exits_block(picks, quotes, gin=None):
    """Fix 5d — thesis-break FLOOR, plus (2026-07-24) the trim CEILING. Fair value is rebuilt from the
    CRO-normalized margin of safety in the grade input (price x (1 + sop_mos_pct/100)) rather than
    parsed out of prose — same system-of-record the value rubric grades on, and no parse to get wrong."""
    gin = gin or {}

    def _fv(p):
        g = gin.get(p.get("symbol")) or {}
        mos, px = g.get("sop_mos_pct"), g.get("price")
        if isinstance(mos, (int, float)) and isinstance(px, (int, float)) and px > 0:
            return round(px * (1 + mos / 100.0), 4)
        return None

    return _pc.exits_block(picks, quotes, thesis_break=lambda p: p.get("entry_exit_px") or p.get("thesis_break_px"),
                           fair_value=_fv)


# ───────────────────────── Fix 1 — market-based stress ─────────────────────────
def stress_block(picks, weights, quotes, asof):
    """Shared market-based stress; THIS book's bear leg is the CRO's adverse SoP (bear_fv_px)."""
    return _pc.stress_block(picks, weights, quotes, asof,
                            bear_px=lambda p: p.get("bear_fv_px"), bear_label="bear_fv_px")


# ───────────────────────── Fix 4 — measured correlation ─────────────────────────
def corr_block(syms, weekly_rets, weights, thresh=0.6, hard=0.7):
    """Shared pairwise correlation + betas; THIS book's benchmark is XLY (consumer_beta_xly)."""
    return _pc.corr_block(syms, weekly_rets, weights, beta_symbol="XLY",
                          beta_key="consumer_beta_xly", thresh=thresh, hard=hard)


# ───────────────────────── Fix 7 — cross-surface forensic gate sync ─────────────────────────
def gate_sync(gin):
    """EXCLUDE is a global forensic veto -> strip from the REGIME apex too (the ONE P1 exception).
    CAP may sit in the regime apex but must carry a visible forensic_cap flag. Idempotent."""
    if not REGIME_F.exists():
        return
    try:
        rapx = json.load(open(REGIME_F, encoding="utf-8"))
    except Exception:
        return
    keep, demoted = [], []
    for p in rapx.get("apex_basket", []):
        g = (gin.get(p.get("symbol"), {}) or {}).get("forensic_gate", "")
        if g == "EXCLUDE":
            p["gate_demotion"] = "EXCLUDE: interrogator credibility <=2 (global forensic veto)"
            demoted.append(p)
        else:
            p["forensic_cap"] = (g == "CAP")
            keep.append(p)
    rapx["apex_basket"] = keep
    if demoted:
        dsyms = {d.get("symbol") for d in demoted}
        prior = [r for r in (rapx.get("runner_ups") or [])
                 if (r.get("symbol") if isinstance(r, dict) else r) not in dsyms]
        rapx["runner_ups"] = demoted + prior
    json.dump(rapx, open(REGIME_F, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    if demoted:
        print(f"gate_sync: demoted {[p.get('symbol') for p in demoted]} from regime apex (EXCLUDE)")
    caps = [p.get("symbol") for p in keep if p.get("forensic_cap")]
    if caps:
        print(f"gate_sync: regime apex CAP-flagged (allowed, visible): {caps}")


def main():
    offline = "--offline" in sys.argv
    apx, gin = load()
    apx = consume_skeptic(apx)                              # 8b fork (b): REFUTED demotes BEFORE weights
    try:                                                    # free-float floor (2026-10-13): KARE-class names out
        import free_float as _ff
        _ff.float_demote(apx, Path(_HERE) / "free_float.json")
    except Exception as _e:
        print(f"WARN value-post: free-float gate skipped ({_e})")
    # FRESH VIEW (2026-11-12): a NEW seat must rest on a full debate no older than FRESH_VIEW_D days -
    # a carried record is "no current view". Held seats (already tracked, or not an ADD / RE-ADD) are
    # never touched here. Demoted names and Director-flagged runner-ups are queued for a full debate.
    try:
        _pos = set(((json.load(open(Path(BK).parent / "frontend" / "public" / "speculair_value_tracking.json",
                                    encoding="utf-8")) or {}).get("positions") or {}).keys())
    except Exception:
        _pos = set()
    _already = {p["symbol"] for p in apx.get("apex_basket", []) if p.get("symbol")
                and (p["symbol"] in _pos or str(p.get("decision") or "").upper() not in ("ADD", "RE-ADD"))}
    try:
        _pc.fresh_view_gate(apx, gin, _already, out_dir=ROOT, memo_keys=("value_memo",))
    except Exception as _e:
        print(f"WARN value-post: fresh-view gate skipped ({_e})")
    # NUMERIC GATE + FLIP-FLOP RULE in code (2026-12-21): both were prompt-only on this book. They only
    # ever stop a purchase (new seat -> runner-ups); a held seat or a drop is flagged, never changed.
    try:
        import _value_safeguards as _vs
        _vs.numeric_gate_check(apx, gin, _already, memo_keys=("value_memo",))
        try:
            _trk = json.load(open(Path(BK).parent / "frontend" / "public" / "speculair_value_tracking.json",
                                  encoding="utf-8")) or {}
        except Exception:
            _trk = {}
        _skv = {}
        for _f in (ROOT / "_skeptic").glob("*.json"):
            try:
                _skv[_f.stem] = (json.load(open(_f, encoding="utf-8")) or {}).get("verdict")
            except Exception:
                continue
        _fvh = {}
        try:
            for _ln in open(ROOT / "_cro_write_archive.jsonl", encoding="utf-8"):
                try:
                    _r = json.loads(_ln)
                except Exception:
                    continue
                _b = (_r.get("valuation") or {}).get("base_fv_px")
                if isinstance(_b, (int, float)) and _b > 0 and _r.get("symbol") and _r.get("date"):
                    _fvh.setdefault(_r["symbol"], []).append((str(_r["date"])[:10], float(_b)))
        except Exception:
            _fvh = {}

        def _fv_at(sym, date):
            xs = sorted(x for x in _fvh.get(sym, []) if x[0] <= str(date or "")[:10])
            return xs[-1][1] if xs else None
        _vs.flip_flop_check(apx, gin, _trk, prior_book=_pos or None, skeptic=_skv, fv_at=_fv_at,
                            memo_keys=("value_memo",))
    except Exception as _e:
        print(f"WARN value-post: numeric-gate / flip-flop checks skipped ({_e})")
    # HONG KONG / CHINA SEAT LIMIT (Bruno, 2026-12-21): at most 2 seats, counted by company, NEW seats
    # only. The unit cap moves no weight under equal weighting. Runs last so it counts what survived.
    try:
        import _value_safeguards as _vs
        _ccf = ROOT / "_company_country.json"
        try:
            _cc = json.load(open(_ccf, encoding="utf-8"))
        except Exception:
            _cc = {}
        _need = [p["symbol"] for p in apx.get("apex_basket", []) if p.get("symbol") and p["symbol"] not in _cc
                 and not _vs.is_china_hk(p["symbol"])]
        if _need and not offline:
            for _s in _need:
                try:
                    _pr = fmp("profile", {"symbol": _s})
                    _pr = _pr[0] if isinstance(_pr, list) and _pr else {}
                    if _pr.get("country"):
                        _cc[_s] = str(_pr["country"]).upper()
                except Exception:
                    continue
            try:
                _ccf.write_text(json.dumps(_cc, indent=0, sort_keys=True), encoding="utf-8")
            except Exception:
                pass
        _unk = [s for s in _need if s not in _cc]
        if _unk:
            print(f"NOTE China/HK limit: company country unknown for {_unk} - counted as not Hong Kong / China")
        _vs.china_hk_limit_check(apx, _pos or _already, country_of=_cc.get, memo_keys=("value_memo",))
    except Exception as _e:
        print(f"WARN value-post: Hong Kong / China seat limit skipped ({_e})")
    # EXIT PRICE SET AT PURCHASE (2026-12-22, Bruno): breach -> warning at the top of the memo + the re-debate's
    # answer (intact with proof / broken / unresolved). Never sells, never re-grades, never moves a seat.
    try:
        import _value_exit_floor as _vx
        _xs = _vx.load()
        _xst = _vx.status() if offline else _vx.check(store=_xs)

        def _xrec(sym):
            try:
                return json.load(open(RES_DIR / f"{sym}.json", encoding="utf-8"))
            except Exception:
                return {}
        _vx.post_check(apx, _xst, _xs, _xrec, memo_keys=("value_memo",))
        if not offline:
            _vx.save(_xs)
    except Exception as _e:
        print(f"FAIL-LOUD exit price (value): check could not run ({type(_e).__name__}: {_e})")
    picks = [p for p in apx.get("apex_basket", []) if p.get("symbol")]
    syms = [p["symbol"] for p in picks]
    quotes, weekly_rets, asof = get_market(syms, syms + ["XLY"], offline)
    stamp_cro_only(picks, gin)                              # fix 2
    stamp_stale_anchor(picks, gin)                          # fix 3
    stamp_moat_erosion(picks, gin)                          # moat terminal-erosion teeth (additive)
    w_prov = build_weights(apx, picks)                      # provisional (no corr caps)
    corr = corr_block(syms, weekly_rets, w_prov)            # fix 4 (provisional, for breach detection)
    breach_caps = _pc.corr_breach_caps(corr, max_units=1.5)   # shared: breach pairs -> extra_caps (+ WARN print)
    weights = build_weights(apx, picks, extra_caps=breach_caps)   # fix 5 (final, honors breaches)
    corr = corr_block(syms, weekly_rets, weights)                 # recompute combined-weight w/ final weights
    _flagged = {s for f in corr.get("flagged_pairs", []) for s in (f["a"], f["b"])}
    for p in picks:
        p["corr_flag"] = p["symbol"] in _flagged                # fix 4: member of any >=0.6 pair
    stamp_entry_plans(picks, quotes)                             # fix 5c
    # exits BEFORE the entry discipline (2026-10-06): reconcile reads exit_action / trim_at_px, so a
    # seat past its trim line can never say buy. exits_block only stamps those two keys + the block.
    apx["exits"] = exits_block(picks, quotes, gin)                    # fix 5d + trim ceiling
    stamp_entry_posture(picks, gin)                              # entry TIMING (Director-tag fallback)
    ed = _pc.reconcile_entry_posture(apx, picks, _entry_ctx(gin, quotes), "value_memo")   # paper position != buy here
    for p in picks:                                              # the order a NEW seat rests on (None when held)
        p["entry_gate"] = _pc.entry_gate(p, held=str(p.get("decision") or "").upper() not in ("ADD", "RE-ADD"))
    print(f"entry-discipline: {len(ed['wait_graded'])} wait-graded seat(s) of {len(picks)} | "
          f"reconciled={ed['reconciled']} set_from_debate={ed['set_from_debate']} "
          f"override={ed['director_overrides']} consistent={ed['consistent']} "
          f"rederived={ed.get('rederived')}")
    stamp_wheel(picks, "value", quotes)                          # CSP->CC wheel (live yield / qualitative)
    # BASKET MEANS BOUGHT (2026-10-13): a NEW seat whose own debate says wait is a runner-up, not a
    # basket member. Weights are rebuilt on the survivors so a deferred name is never sized.
    _held = {p["symbol"] for p in picks if str(p.get("decision") or "").upper() not in ("ADD", "RE-ADD")}
    if _pc.seat_means_bought(apx, _held, "value_memo"):
        picks = [p for p in apx.get("apex_basket", []) if p.get("symbol")]
        syms = [p["symbol"] for p in picks]
        weights = build_weights(apx, picks, extra_caps=breach_caps)
        corr = corr_block(syms, weekly_rets, weights)
    apx["weights"] = weights
    apx["stress_test"] = stress_block(picks, weights, quotes, asof)   # fix 1
    apx["correlation"] = corr                                         # fix 4
    apx["value_post_applied"] = True   # publish gate keys on this (mirror of the regime moat_post_applied)
    json.dump(apx, open(APEX_F, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    gate_sync(gin)                                                   # fix 7 (regime side; separate file)
    st = apx["stress_test"]
    print(f"value_post: stamped {APEX_F} | weights sum={round(sum(weights.values()), 4)} "
          f"| stress 52w-low={st['basket_to_52w_lows_pct']}% recession={st['recession_stress_pct']}% "
          f"| corr avg={corr.get('avg_pairwise')} pairs={corr.get('n_pairs')} "
          f"breaches={sum(1 for f in corr.get('flagged_pairs', []) if f.get('breach'))} "
          f"| cro_only={[p['symbol'] for p in picks if p.get('cro_only')]} "
          f"stale={[p['symbol'] for p in picks if p.get('stale_anchor')]}")


if __name__ == "__main__":
    main()
