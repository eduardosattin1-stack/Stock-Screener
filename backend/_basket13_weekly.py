#!/usr/bin/env python3
"""Basket 13 inside the weekly Speculair run (2026-12-08, Bruno: one prompt instead of three tasks).

  python backend/_basket13_weekly.py plan    which parts are due this run
  python backend/_basket13_weekly.py score   closed picks against SPY, and the 40-pick test

Cadence: prices + open-seat review every run; market brief and new-candidate debate every second
run (13 days); the full ~3,000-name sweep every fourth (27 days). The market brief
(CATALYST_WATCH_REGIME.md) is read by EVERY stock debate, not only by Basket 13.
Read-only: neither mode writes anything.
"""
import json
import re
import sys
from datetime import date
from pathlib import Path

BASE = Path(__file__).resolve().parent
REPO = BASE.parent
TRACKER = BASE / "_basket13_tracker.json"
BRIEF = REPO / "CATALYST_WATCH_REGIME.md"
BOARD = REPO / "catalyst_candidates_231.json"
BRIEF_D, REDEBATE_D, SWEEP_D = 13, 13, 27
VERDICT_AT = 40        # closed picks at which Bruno decides keep / retire


def _age(iso, today):
    try:
        return (today - date.fromisoformat(str(iso)[:10])).days
    except ValueError:
        return None


def plan(tracker, brief_text, board, today):
    """-> {part: (due, age_days, last)}. A date that cannot be read counts as due."""
    m = re.findall(r"^### (20\d\d-\d\d-\d\d)", brief_text, re.M)
    runs = [str(r.get("run_date") or r.get("date") or "")[:10] for r in tracker.get("runs") or []]
    last = {"brief": max(m) if m else "", "redebate": max(runs or [""]),
            "sweep": str(board.get("generated") or "")[:10]}
    out = {}
    for k, lim in (("brief", BRIEF_D), ("redebate", REDEBATE_D), ("sweep", SWEEP_D)):
        a = _age(last[k], today)
        out[k] = (a is None or a >= lim, a, last[k])
    return out


def closed_picks(tracker):
    """(symbol, bought, buy price, sold, sell price) per closed pick, FIRST purchase -> FINAL exit.
    The 2026-07-28 re-founding restamped open seats at that day's price (Capricor reads -32% from
    there, -79% from purchase), so the archived entry is the honest start. A seat bought again
    after an exit is a new pick."""
    archive = tracker.get("book_archive") or []
    old = [e for b in archive for e in b.get("entries") or []]
    live = tracker.get("entries") or []
    restamp = {str(b.get("closed"))[:10] for b in archive}

    def restamped(e):
        return str(e.get("entry_date"))[:10] in restamp

    carried = {e["symbol"] for e in live if restamped(e)}
    rows, start = [], {}
    for e in old:
        r = e.get("resolution") or {}
        if e["symbol"] in carried:                 # still the same pick (FIP: its first exit was reversed)
            start.setdefault(e["symbol"], (e["entry_date"], e["entry_price"]))
        elif r.get("exit_price"):
            rows.append((e["symbol"], e["entry_date"], e["entry_price"], r["resolution_date"], r["exit_price"]))
    for e in live:
        r = e.get("resolution") or {}
        if r.get("exit_price") and e.get("entry_price"):
            first = start.get(e["symbol"]) if restamped(e) else None
            d0, p0 = first or (e["entry_date"], e["entry_price"])
            rows.append((e["symbol"], d0, p0, r["resolution_date"], r["exit_price"]))
    return rows


def _spy():
    import urllib.request
    sys.path.insert(0, str(BASE))
    from _fmp_key import fmp_key
    url = ("https://financialmodelingprep.com/stable/historical-price-eod/dividend-adjusted?symbol=SPY"
           "&from=2026-06-01&apikey=" + fmp_key())
    try:
        with urllib.request.urlopen(url, timeout=40) as f:
            return {r["date"]: r["adjClose"] for r in json.load(f)}
    except Exception as e:                          # never print the URL: it carries the key
        raise SystemExit(f"basket13 score: SPY prices unavailable ({type(e).__name__})")


def print_plan(t):
    board = json.load(open(BOARD, encoding="utf-8")) if BOARD.exists() else {}
    text = BRIEF.read_text(encoding="utf-8") if BRIEF.exists() else ""
    for k, (due, age, last) in plan(t, text, board, date.today()).items():
        print(f"basket13 plan: {k:<8} {'DUE ' if due else 'skip'} (last {last or 'never'}, {age} days ago)")
    seats = [e["symbol"] for e in t.get("entries") or [] if not e.get("resolution")]
    print(f"basket13 plan: prices + open-seat review every run | {len(seats)} open seat(s) {seats}")


def print_score(t):
    import statistics as st
    spy = _spy()

    def at(d):
        return spy[max(x for x in spy if x <= str(d)[:10])]

    rows = [(s, x / p - 1, x / p - at(d1) / at(d0)) for s, d0, p, d1, x in closed_picks(t)]
    if not rows:
        print("basket13 score: no closed picks")
        return
    rows.sort(key=lambda r: -r[1])
    excess = st.mean(r[2] for r in rows)
    print(f"basket13 score: {len(rows)} closed pick(s) | {sum(r[1] > 0 for r in rows)} made money | "
          f"average {st.mean(r[1] for r in rows):+.1%} | against SPY {excess:+.1%}")
    print("  best " + ", ".join(f"{s} {r:+.0%}" for s, r, _ in rows[:4])
          + " | worst " + ", ".join(f"{s} {r:+.0%}" for s, r, _ in rows[-4:]))
    if len(rows) < VERDICT_AT:
        print(f"  {VERDICT_AT}-pick test: {VERDICT_AT - len(rows)} to go")
    else:
        print(f"  {VERDICT_AT}-pick test: REACHED - " + ("trails the market: ask Bruno about retiring it"
                                                          if excess <= 0 else "ahead of the market"))


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "plan"
    if mode not in ("plan", "score"):
        raise SystemExit("usage: _basket13_weekly.py plan|score")
    (print_plan if mode == "plan" else print_score)(json.load(open(TRACKER, encoding="utf-8")))
