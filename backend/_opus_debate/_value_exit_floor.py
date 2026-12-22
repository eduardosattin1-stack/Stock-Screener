"""Exit price set at purchase, breach check and paper shadow line for the value book (2026-12-22, Bruno).

WHY. Every value seat carried a "thesis broken" price that only the Director's prompt knew about, and it
was rewritten at every re-debate: eight of the nine seats held on 2026-12-22 had seen it lowered since
they were bought (BCRX 6.35 -> 4.32, SWON 7.51 -> 5.34, DECK 72 -> 55). A floor that follows the bad news
down is not a floor.

WHAT.
1. ANCHOR. `entry_exit_px` is fixed when the seat opens (thesis_break_px, else the bear case). Bad news or
   a re-debate can never lower it. It moves down only for a split, a spin-off or a special dividend, and
   up only when a full debate written after a new results release raises the bear case by RAISE_PCT or more.
2. BREACH. Any daily close (or the live quote) at or below it forces a full re-debate at the next run and
   a loud warning. The debate must answer: business case intact and buy now, with primary-source proof, or
   broken. This layer NEVER sells, never re-grades and never moves a seat: an unresolved breach is flagged.
3. SHADOW LINE. A paper return series in which each breach is sold at the NEXT close less COST, the cash
   earns nothing until the weekly equal-weight reset, and the name stays out LOCKOUT_D days unless the
   price is 10% below the sale or the fair value moved 10%. The published return is never touched.

Store: _value_exit_floors.json, one entry per purchase ("SYM|decision date"); prices are always in today's
share basis. Copied for display into the tracker's positions[sym] (entry_exit_px). A percentage stop was
tested the same day and rejected: no level improved the average return (57 trades, 135 wider names).
Missing data never creates a breach. Test: backend/tests/test_value_exit_floor.py
CLI: python backend/_opus_debate/_value_exit_floor.py report | check
"""
import json
import sys
from bisect import bisect_right
from datetime import date as _date, datetime as _dt, timedelta as _td
from pathlib import Path

HERE = Path(__file__).resolve().parent
STORE = HERE / "_value_exit_floors.json"
STATUS = HERE / "_exit_breaches.json"
TRACK = HERE.parent.parent / "frontend" / "public" / "speculair_value_tracking.json"

RAISE_PCT = 15.0        # the bear case must rise at least this much on a new filing to lift the anchor
REBREACH_PCT = 10.0     # after an "intact" answer, a further fall of this size asks the question again
COST = 0.002            # per side, shadow line only
LOCKOUT_D = 56          # the flip-flop window (value rubric rule 2)
MOVE_PCT = 10.0
UNIT_BAND = (0.2, 5.0)  # exit price / price outside this band is a unit slip (GBp vs GBP)


def _num(x):
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) and x > 0 else None


def _today(today=None):
    return today or _dt.now().strftime("%Y-%m-%d")


def _days(a, b):
    return (_date.fromisoformat(str(b)[:10]) - _date.fromisoformat(str(a)[:10])).days


def load(path=None):
    try:
        return json.load(open(path or STORE, encoding="utf-8")) or {}
    except FileNotFoundError:
        return {}


def save(store, path=None):
    Path(path or STORE).write_text(json.dumps(store, indent=1, ensure_ascii=False, sort_keys=True), encoding="utf-8")


def decision_date(pos):
    """The run that opened the seat: the order's date for a filled / pending order, else the entry date."""
    f = pos.get("filled_from_pending") if isinstance(pos.get("filled_from_pending"), dict) else {}
    return str(f.get("pending_since") or pos.get("pending_since") or pos.get("entry_date") or "")[:10]


def key_of(sym, pos):
    return f"{sym}|{decision_date(pos)}"


# ── 1. anchor ────────────────────────────────────────────────────────────────
def level(entry, day=None):
    """The exit price in force on `day` (default: now), in today's share basis. None when unknown."""
    lv = [x for x in (entry or {}).get("levels") or [] if day is None or x["from"] <= day]
    if not lv and (entry or {}).get("levels"):
        lv = entry["levels"][:1]
    return lv[-1]["px"] if lv else None


def make_entry(sym, pos, px, source, source_date, ref_px=None):
    """A new anchor, or an entry without one (`unusable` says why). ref_px = the purchase price."""
    e = {"symbol": sym, "decision_date": decision_date(pos), "levels": [], "source": source,
         "source_date": source_date, "adj_through": source_date or decision_date(pos)}
    px, ref = _num(px), _num(ref_px)
    if px is None:
        e["unusable"] = "no exit price on record at purchase"
    elif ref and not (UNIT_BAND[0] < px / ref < UNIT_BAND[1]):
        e["unusable"] = f"exit price {px:g} against a purchase price of {ref:g} looks like a unit slip"
    elif ref and px >= ref:
        e["unusable"] = f"exit price {px:g} was not below the purchase price {ref:g}"
    else:
        e["opening_px"] = px
        e["levels"] = [{"from": decision_date(pos), "px": px, "why": "set at purchase"}]
    return e


def apply_corporate_actions(e, splits, dividends=(), closes=None, today=None):
    """Rescale for splits / spin-offs (FMP `splits`: numerator new shares per denominator old; its closes are
    restated the same way) and step down by special dividends (closes are NOT restated for those)."""
    today, out = _today(today), []
    if not e.get("levels"):
        return out
    since = str(e.get("adj_through") or "")
    for r in sorted(splits or [], key=lambda r: str(r.get("date"))):
        d, n, m = str(r.get("date") or "")[:10], _num(r.get("numerator")), _num(r.get("denominator"))
        if not (since < d <= today and n and m) or n == m:
            continue
        f = m / n
        for x in e["levels"]:
            x["px"] = round(x["px"] * f, 6)
        e["opening_px"] = round(e["opening_px"] * f, 6)
        out.append(f"{r.get('splitType') or 'split'} {n:g}:{m:g} on {d}")
    for r in sorted(dividends or [], key=lambda r: str(r.get("date"))):
        d, amt = str(r.get("date") or "")[:10], _num(r.get("adjDividend") or r.get("dividend"))
        if not (since < d <= today and amt) or str(r.get("frequency") or "").lower() != "special":
            continue
        ref = _close_before(closes, d)
        if not ref or amt / ref > 0.5 or e["symbol"].upper().endswith(".L"):
            out.append(f"NOT APPLIED: special dividend {amt:g} on {d} - unit unclear, check by hand")
            continue
        e["levels"].append({"from": d, "px": round(level(e, d) - amt, 6), "why": f"special dividend {amt:g}"})
        out.append(f"special dividend {amt:g} on {d}")
    e["levels"].sort(key=lambda x: x["from"])
    e["adj_through"] = today
    if out:
        e.setdefault("events", []).extend({"date": today, "what": w} for w in out)
    return out


def _close_before(closes, day):
    xs = [c for d, c in (closes or []) if d < day]
    return xs[-1] if xs else None


def maybe_raise(e, bear_px, debate_date, report_date, last_close):
    """Lift the anchor when a full debate that read a NEW results release raised the bear case by RAISE_PCT+.
    Never lowers it, and never lifts it to or above the market price. Returns the new price or None."""
    cur, new, last = level(e), _num(bear_px), _num(last_close)
    if not (cur and new and last and debate_date and report_date):
        return None
    since = e["levels"][-1]["from"]
    if not (since < str(report_date)[:10] <= str(debate_date)[:10]):
        return None
    if new < cur * (1 + RAISE_PCT / 100.0) - 1e-9 or new >= last:
        return None
    e["levels"].append({"from": str(debate_date)[:10], "px": new,
                        "why": f"bear case raised after the {str(report_date)[:10]} results"})
    return new


# ── 2. breach ────────────────────────────────────────────────────────────────
def breach(e, closes, entry_date, live=None, today=None):
    """None, or the breach: {exit_px, first_date, first_close, last_date, last_close, live, below_now,
    needs_debate}. closes = [(date, close)] ascending. needs_debate is False only when a finished debate
    already re-affirmed the case and the price has not fallen a further REBREACH_PCT since."""
    if not level(e) or not entry_date:
        return None
    entry_date = str(entry_date)[:10]
    hits = [(d, c) for d, c in closes or [] if d > entry_date and c <= level(e, d)]
    live = _num(live)
    if live and not (UNIT_BAND[0] < live / level(e) < UNIT_BAND[1]):
        live = None
    live_hit = bool(live and live <= level(e))
    if not hits and not live_hit:
        return None
    res = e.get("resolution") or {}
    after = [(d, c) for d, c in hits if d > str(res.get("date") or "")]
    if res:
        bar = (_num(res.get("px")) or level(e)) * (1 - REBREACH_PCT / 100.0)
        needs = any(c <= bar for _, c in after) or bool(live_hit and live <= bar)
    else:
        needs = True
    first = hits[0] if hits else (_today(today), live)
    last = closes[-1] if closes else (None, None)
    now = live or last[1]
    return {"exit_px": level(e), "first_date": first[0], "first_close": first[1], "last_date": last[0],
            "last_close": last[1], "live": live, "below_now": bool(now and now <= level(e)),
            "needs_debate": needs, "resolution": res or None}


def resolve(e, b, rec):
    """Read the re-debate's answer to a breach that needs one -> (status, plain sentence).
    reaffirmed | broken | unresolved | not_debated. Stamps e["resolution"] only for `reaffirmed`."""
    done = str((rec or {}).get("last_full_debate") or "")[:10]
    res = e.get("resolution") or {}
    since = max(b["first_date"], str(res.get("date") or ""))
    if not done or done < b["first_date"] or (res and done <= since):
        return "not_debated", "no full debate since the breach"
    ts, g = str(rec.get("thesis_state") or "").upper(), str(rec.get("verdict") or "").upper()[:1]
    if ts == "BROKEN" or g == "C":
        return "broken", "the re-debate no longer supports holding it (grade C) - exit is the expected decision"
    a = rec.get("exit_breach_resolution") if isinstance(rec.get("exit_breach_resolution"), dict) else {}
    if g == "A" and ts == "INTACT":
        if a.get("source") and a.get("source_date") and a.get("solvency_evidence"):
            e["resolution"] = {"date": done, "answer": "INTACT", "px": b["live"] or b["last_close"],
                               "source": str(a["source"])[:200], "source_date": str(a["source_date"])[:10]}
            return "reaffirmed", f"re-underwritten as intact on {done} ({str(a['source'])[:120]})"
        return "unresolved", "graded buy now, but without the primary-source solvency proof the breach asks for"
    return "unresolved", f"parked in a wait (grade {g or '?'}, business case {ts.lower() or '?'}) - neither intact nor broken"


# ── 3. shadow line ───────────────────────────────────────────────────────────
def _walk(legs, floors, px, end, stops=True, bear_at=None, fv_at=None):
    """Daily walk of an equal-weight book, reset every week and on every live change. Returns
    ([(date, value)], [sales]). legs: [{symbol, entry_date, exit_date|None, key}]; px: {sym: [(date, close)]}."""
    P = {s: ([d for d, _ in r], [c for _, c in r]) for s, r in px.items() if r}
    legs = [x for x in legs if x["symbol"] in P]
    if not legs:
        return [], []
    start = min(x["entry_date"] for x in legs)
    pre = [d for s in P for d in P[s][0] if d <= start]
    grid = sorted({d for s in P for d in P[s][0] if start < d <= end} | ({max(pre)} if pre else set()))

    def close(s, d):
        i = bisect_right(P[s][0], d) - 1
        return P[s][1][i] if i >= 0 else None

    val, cash, series, sales = {}, 1.0, [], []
    selling, locked, own = set(), {}, {}        # own: exit price of a re-bought leg
    for n, d in enumerate(grid):
        nxt = grid[n + 1] if n + 1 < len(grid) else "9999-12-31"
        for i in list(val):
            s = legs[i]["symbol"]
            a, b = close(s, grid[n - 1]), close(s, d)
            if a and b:
                val[i] *= b / a
        printed = lambda s: d in _set(P, s)     # noqa: E731
        if stops:
            for i in list(selling):             # sold at the close AFTER the breach
                s = legs[i]["symbol"]
                if i in val and printed(s):
                    cash += val.pop(i) * (1 - COST)
                    locked[s] = (d, close(s, d))
                    sales.append({"symbol": s, "leg": i, "sold": d, "price": close(s, d)})
                    selling.discard(i)
            for i in val:
                s = legs[i]["symbol"]
                f = own.get(i) or (level(floors[legs[i]["key"]], d) if floors.get(legs[i]["key"]) else None)
                if f and printed(s) and d > legs[i]["entry_date"] and i not in selling and close(s, d) <= f:
                    selling.add(i)
        live = {i for i, x in enumerate(legs) if x["entry_date"] < nxt and (not x["exit_date"] or x["exit_date"] >= nxt)
                and close(x["symbol"], d)}
        changed = False
        for i in [i for i in val if i not in live]:
            cash += val.pop(i)
            selling.discard(i)
            changed = True
        # a live leg not in the book: newly opened, or stopped out and waiting for the lockout
        week = nxt != "9999-12-31" and _date.fromisoformat(nxt).isocalendar()[:2] != _date.fromisoformat(d).isocalendar()[:2]
        fresh = []
        for i in live - set(val):
            s, lk = legs[i]["symbol"], locked.get(legs[i]["symbol"])
            if lk is None:
                fresh.append(i)
                continue
            if not week:
                continue
            c = close(s, d)
            fa, fb = (fv_at(s, lk[0]), fv_at(s, d)) if fv_at else (None, None)
            moved = c <= lk[1] * (1 - MOVE_PCT / 100) or bool(fa and fb and abs(fb / fa - 1) * 100 >= MOVE_PCT)
            if _days(lk[0], d) < LOCKOUT_D and not moved:
                continue
            nf = bear_at(s, d) if bear_at else None
            nf = nf if nf and nf < c else (level(floors.get(legs[i]["key"]) or {}, d))
            if nf and nf >= c:                  # still under every known exit price: stays out
                continue
            own[i] = nf
            locked.pop(s)
            fresh.append(i)
        if fresh or changed or week:
            tot, hold = cash + sum(val.values()), sorted(set(val) | set(fresh))
            if hold:
                again = [i for i in fresh if i in own]
                each = tot / len(hold)
                val = {i: each * ((1 - COST) if i in again else 1) for i in hold}
                cash = 0.0
        series.append((d, cash + sum(val.values())))
    return series, sales


_SETS = {}


def _set(P, s):
    k = (id(P), s)
    if k not in _SETS:
        _SETS[k] = set(P[s][0])
    return _SETS[k]


def shadow(track, floors, px, end=None, bear_at=None, fv_at=None):
    """Published value NAV x (walk with exits / walk without). Both walks use identical closes and weekly
    resets, so the ratio isolates what enforcing the exit price would have changed."""
    _SETS.clear()
    legs = [{"symbol": c["symbol"], "entry_date": c["entry_date"], "exit_date": c["exit_date"],
             "key": key_of(c["symbol"], c), "ret": c.get("return_pct")} for c in track.get("closed") or [] if c.get("entry_date")]
    legs += [{"symbol": s, "entry_date": p["entry_date"], "exit_date": None, "key": key_of(s, p), "ret": None}
             for s, p in (track.get("positions") or {}).items() if p.get("entry_date") and not p.get("entry_pending")]
    end = end or track.get("last_date") or _today()
    base, _ = _walk(legs, floors, px, end, stops=False)
    walk, sales = _walk(legs, floors, px, end, True, bear_at, fv_at)
    if not base:
        return {}
    ratio = {d: v / b for (d, v), (_, b) in zip(walk, base)}
    days = sorted(ratio)
    ser = []
    for h in track.get("history") or []:
        i = bisect_right(days, h["date"]) - 1
        r = ratio[days[i]] if i >= 0 else 1.0
        ser.append({"date": h["date"], "nav": h["nav"], "shadow_stop_nav": round(h["nav"] * r, 4)})
    usable = [x for x in legs if level(floors.get(x["key"]) or {})]
    return {"paper_only": True, "as_of": end, "published_nav": track.get("nav"),
            "shadow_stop_nav": round((track.get("nav") or 0) * ratio[days[-1]], 4),
            "difference_pct": round((ratio[days[-1]] - 1) * 100, 2),
            "n_trades": len(legs), "n_with_exit_price": len(usable), "n_without_prices": sum(x["symbol"] not in px or not px[x["symbol"]] for x in legs),
            "sales": [{**{k: v for k, v in s.items() if k != "leg"}, "key": legs[s["leg"]]["key"]} for s in sales],
            "rule": f"sold at the next close after a close at or below the exit price set at purchase, {COST * 100:.1f}% cost, "
                    f"cash at 0% to the weekly reset, {LOCKOUT_D}-day lockout",
            "history": ser}


# ── live data ────────────────────────────────────────────────────────────────
def _fmp(path, **params):
    """List from FMP /stable, or None on any failure (distinct from an empty answer)."""
    import requests
    sys.path.insert(0, str(HERE.parent))
    import live_debate_engine as E
    key = E.get_key("FMP_API_KEY")
    if not key:
        return None
    try:
        r = requests.get(f"https://financialmodelingprep.com/stable/{path}", params={**params, "apikey": key}, timeout=25)
        j = r.json() if r.ok else None
        return j if isinstance(j, list) else None
    except Exception:
        return None


def fetch_closes(syms, frm, today=None):
    """{sym: [(date, close)] ascending}, finished sessions only; None for a name whose fetch failed."""
    from concurrent.futures import ThreadPoolExecutor
    today = _today(today)

    def one(s):
        rows = _fmp("historical-price-eod/full", symbol=s, **{"from": frm, "to": today})
        if rows is None:
            return s, None
        return s, sorted((str(r["date"])[:10], float(r["close"])) for r in rows
                         if _num(r.get("close")) and str(r.get("date"))[:10] < today)
    with ThreadPoolExecutor(max_workers=6) as ex:
        return dict(ex.map(one, sorted(set(syms))))


def check(track=None, store=None, today=None, closes=None, quotes=None, actions=None, persist=True):
    """Refresh every open seat's breach status -> {sym: status}. Written to _exit_breaches.json."""
    today = _today(today)
    track = track or json.load(open(TRACK, encoding="utf-8"))
    store = load() if store is None else store
    seats = {s: p for s, p in (track.get("positions") or {}).items() if p.get("entry_date") and not p.get("entry_pending")}
    if closes is None and seats:
        closes = fetch_closes(seats, (_dt.strptime(min(p["entry_date"] for p in seats.values()), "%Y-%m-%d")
                                      - _td(days=10)).strftime("%Y-%m-%d"), today)
    if quotes is None and seats:
        rows = _fmp("batch-quote", symbols=",".join(seats)) or []
        quotes = {q.get("symbol"): q.get("price") for q in rows}
    out, prior = {}, status()
    for s, p in seats.items():
        e = store.get(key_of(s, p))
        if not e or not level(e):
            out[s] = {"status": "no_exit_price", "why": (e or {}).get("unusable") or "not stamped"}
            continue
        cl = (closes or {}).get(s)
        if cl is None:
            out[s] = {"status": "unchecked", "exit_px": level(e), "why": "daily closes could not be read"}
            continue
        act = actions(s) if actions else (_fmp("splits", symbol=s), _fmp("dividends", symbol=s))
        if act[0] is None:                     # a missed split would fake a breach
            out[s] = {"status": "unchecked", "exit_px": level(e), "why": "splits could not be read"}
            continue
        for w in apply_corporate_actions(e, act[0], act[1] or [], cl, today):
            print(f"exit price {s}: {w}")
        b = breach(e, cl, p["entry_date"], (quotes or {}).get(s), today)
        out[s] = {"status": "ok", "exit_px": level(e), "opening_px": e.get("opening_px"),
                  "last_close": cl[-1][1] if cl else None, "live": _num((quotes or {}).get(s))}
        if b:
            out[s].update(status="breached" if b["needs_debate"] else "below_reaffirmed", **b)
    for s, v in out.items():                   # a failed read must not make a known breach disappear
        if v["status"] == "unchecked" and (prior.get(s) or {}).get("status") == "breached":
            out[s] = {**prior[s], "stale": True}
    if persist:
        save(store)
        STATUS.write_text(json.dumps({"as_of": today, "seats": out}, indent=1), encoding="utf-8")
    report_check(out)
    return out


def status():
    try:
        return (json.load(open(STATUS, encoding="utf-8")) or {}).get("seats") or {}
    except Exception:
        return {}


def breaches(st):
    return {s: v for s, v in (st or {}).items() if v.get("status") == "breached"}


def sentence(s, v):
    return (f"{s} closed at {v['first_close']:g} on {v['first_date']}, at or below its exit price {v['exit_px']:g} set at purchase "
            f"(now {(v.get('live') or v.get('last_close') or 0):g})")


def report_check(st):
    br = breaches(st)
    for s, v in br.items():
        print(f"FAIL-LOUD exit price (value): {sentence(s, v)} - full re-debate required; nothing is sold")
    for s, v in st.items():
        if v["status"] == "below_reaffirmed":
            print(f"NOTE exit price (value): {s} has been below {v['exit_px']:g}; re-affirmed {v['resolution']['date']}")
        elif v["status"] in ("unchecked", "no_exit_price"):
            print(f"WARN exit price (value): {s} not checked - {v['why']}")
    if not br:
        print(f"exit price (value): no breach among {sum(v['status'] == 'ok' for v in st.values())} checked seat(s)")


def post_check(apx, st, store, records, memo_keys=("value_memo",), today=None):
    """value-post: stamp each held seat, read the re-debate's answer to a breach, warn at the top of the memo."""
    notes, by = [], {}
    keyed = {e["symbol"]: e for e in sorted(store.values(), key=lambda e: e["decision_date"])}
    for p in apx.get("apex_basket") or []:
        v = st.get(p.get("symbol")) or {}
        if v.get("exit_px"):
            p["entry_exit_px"] = v["exit_px"]
    seated = {p.get("symbol") for p in apx.get("apex_basket") or []}
    for s, v in breaches(st).items():
        kind, why = resolve(keyed[s], v, records(s) or {})
        by[s] = {"status": kind, "why": why, "seated": s in seated, **{k: v.get(k) for k in ("exit_px", "first_date", "first_close")}}
        if s in seated:
            notes.append(f"{sentence(s, v)}. {why[:1].upper() + why[1:]}.")
            if kind != "reaffirmed":
                print(f"FAIL-LOUD exit price (value): {s} is still seated after a breach - {why}. Nothing was sold; Bruno decides")
    apx["exit_breaches"] = by
    if notes:
        for mk in memo_keys:
            if isinstance(apx.get(mk), str) and "[EXIT PRICE BREACHED" not in apx[mk]:
                apx[mk] = f"[EXIT PRICE BREACHED - {_today(today)}] " + " ".join(notes) + " No seat was sold by this check.\n\n" + apx[mk]
    return by


def stamp_open(track, store, picks, record, report_date=None, last_closes=None):
    """value-publish: anchor every newly opened seat, lift an anchor when allowed, copy the price into
    positions[sym]. Existing anchors are never lowered here."""
    by, new = {p.get("symbol"): p for p in picks or []}, []
    for s, pos in (track.get("positions") or {}).items():
        k, rec = key_of(s, pos), record(s) or {}
        val = rec.get("valuation") or {}
        if k not in store:
            p = by.get(s) or {}
            px, src = _num(p.get("thesis_break_px")), "thesis_break_px at purchase"
            if not px:
                px, src = _num(val.get("bear_px")), "bear case at purchase"
            store[k] = make_entry(s, pos, px, src, decision_date(pos), pos.get("entry_price") or pos.get("decision_px"))
            new.append(s)
            if store[k].get("unusable"):
                print(f"WARN exit price (value): {s} opened WITHOUT an exit price - {store[k]['unusable']}")
        elif level(store[k]) and report_date:
            lc = (last_closes or {}).get(s) or (track.get("last_prices") or {}).get(s)
            up = maybe_raise(store[k], val.get("bear_px"), rec.get("last_full_debate"), report_date(s), lc)
            if up:
                print(f"exit price (value): {s} raised to {up:g} on a higher bear case")
        e = store[k]
        pos["entry_exit_px"] = level(e)
        pos["entry_exit_source"] = e.get("unusable") or f"{e['source']} ({e['source_date']})"
    return new


def archive_lookup(field, path=None):
    """(sym, day) -> newest typed valuation.<field> on or before that day, from the debate write archive."""
    hist = {}
    try:
        for ln in open(path or HERE / "_cro_write_archive.jsonl", encoding="utf-8"):
            try:
                r = json.loads(ln)
            except Exception:
                continue
            v = _num((r.get("valuation") or {}).get(field))
            if v and r.get("symbol") and r.get("date"):
                hist.setdefault(r["symbol"], []).append((str(r["date"])[:10], v))
    except FileNotFoundError:
        pass
    for h in hist.values():
        h.sort()

    def at(s, day):
        xs = [v for d, v in hist.get(s, []) if d <= day]
        return xs[-1] if xs else None
    return at


def build_shadow(track=None, store=None, closes=None):
    track = track or json.load(open(TRACK, encoding="utf-8"))
    store = load() if store is None else store
    syms = {c["symbol"] for c in track.get("closed") or []} | set(track.get("positions") or {})
    if closes is None:
        frm = (_dt.strptime(track["inception_date"], "%Y-%m-%d") - _td(days=10)).strftime("%Y-%m-%d")
        closes = fetch_closes(syms, frm)
    bad = sorted(s for s in syms if not closes.get(s))
    if bad:
        print(f"WARN shadow line: no daily closes for {bad} - those trades are left out of BOTH walks")
    return shadow(track, store, {s: c for s, c in closes.items() if c}, None,
                  archive_lookup("bear_px"), archive_lookup("base_fv_px"))


if __name__ == "__main__":
    verb = sys.argv[1] if len(sys.argv) > 1 else "report"
    if verb == "check":
        check(persist=False)
    else:
        r = build_shadow()
        print(json.dumps({k: v for k, v in r.items() if k != "history"}, indent=1))
