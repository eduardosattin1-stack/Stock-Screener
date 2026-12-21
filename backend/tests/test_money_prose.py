"""The one prose money parser (backend/_money_prose.py, 2026-12-21).

Run: python backend/tests/test_money_prose.py
Every case is a real failure of the three old copies or a sentence shape seen in the debate history.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import _money_prose as mp          # noqa: E402
import _numeric_core as nc         # noqa: E402

CASES = [
    # (text, symbol, expected) - the old parser's answer is in the comment where it was wrong
    ("fair value 4,000p", "X.L", 4000),                       # old: 2
    ("base fair value of 4,888p per share", "MGNS.L", 4888),  # old: 4
    ("KRW 140,000", "000270.KS", 140000),                     # old: 70
    ("about 1,250 pence", "X.L", 1250),                       # old: 1
    ("Approximately 8,200 yen", "7974.T", 8200),              # old: 8 (the 2026-07 7974.T bug)
    ("£48.88 per share", "MGNS.L", 4888),                # pounds on a pence line -> pence
    ("HK$40.00", "2601.HK", 40),
    ("$110", "DECK", 110),
    ("72", "BAH", 72),
    ("$12.5", "A", 12.5),
    ("~$12-13", "A", 12.5),                                   # an explicit range -> midpoint
    ("between $30 and $35", "A", 32.5),
    ("NOK 100-105", "X.OL", 102.5),
    ("$78-88 (base case ~$82)", "A", 82),                     # the base figure beats the range
    ("$32 per share (base case; range $30 to $35)", "CMCSA", 32),
    ("$155 a share (base case; range $145-165)", "TEAM", 155),
    ("~HK$25 per share (base case)", "1888.HK", 25),
    ("$358 per share (base case), about 21% above the price", "INTU", 358),   # old: 21
    ("$285 then $270", "A", 285),                             # two levels, no range connector: the first
    ("$12.5 (bear $9)", "A", 12.5),                           # old: 10.75 (averaged two unrelated numbers)
    ("HK$21.90 per share, against a live price of HK$15.11", "X.HK", 21.9),   # old: 18.5
    ("About RMB 8.5 per share, equal to roughly HK$10.0 (range HK$9.5-10.5)", "2333.HK", 10),  # old: 8.5
    ("HK$26.40 per share (RMB 22.65), about 22% above the 31 August 2026 price", "6690.HK", 26.4),
    ("about 3,100 Danish kroner per Copenhagen share (about $464 per ordinary share)", "GMAB.CO", 3100),
    ("EUR 17.60 (about 8.5x EBIT of EUR 310m)", "DUE.DE", 17.6),
    ("CHF 64. Published NAV of CHF 71.00 a share at 2026-12-04, less a normal discount of 10%.", "BION.SW", 64),
    ("78 dollars per share (useful range 74-84, depending on the mix; the bear case is $3.64 of earnings)", "APH", 78),
    ("\u2248$47 (base case: ~$4.08 of clean trailing earnings power at 10x = ~$41, plus roughly 60% credit)", "BKE", 47),
    ("CHF ~185/bearer share. Reconciles a normalized-earnings view (mid-cycle EPS ~CHF 10 at ~15x)", "UHR.SW", 185),
    ("RMB 26.00 per share on the renminbi-traded counter (81810.HK), against a live price of RMB 23.72", "81810.HK", 26),
    ("RMB 76 a share (base case), against RMB 64.05 today.", "82020.HK", 76),      # a yuan counter, not HKD
    ("HK$40.00", "0883.HK", 40),                               # an ordinary 4-digit HK code stays HKD
    ("RMB 8.5 per share", "2333.HK", None),                   # only a foreign currency: no answer
    ("", "A", None),
    (None, "A", None),
    ("no number here", "A", None),
]

fails = 0
for text, sym, want in CASES:
    got = mp.parse_money_prose(text, symbol=sym)
    ok = (got is None and want is None) or (got is not None and want is not None and abs(got - want) < 1e-6)
    if not ok:
        fails += 1
    print(("PASS" if ok else "FAIL"), repr(text)[:74], "->", got, "" if ok else f"(want {want})")

# the three former copies all route to the one implementation
assert nc.parse_money_prose("4,000p", symbol="X.L") == 4000, "_numeric_core does not delegate"
src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "weekly_opus_refresh.py"),
           encoding="utf-8").read()
body = src[src.index("def _val_money("):src.index("def _funded_leverage(")]
assert "parse_money_prose" in body and "findall" not in body, "_val_money still carries its own parser"
pub = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "_opus_debate", "publish_to_frontend.py"),
           encoding="utf-8").read()                           # read as text: importing it runs a publish
tp = pub[pub.index("def target_px("):pub.index("# Authoritative entry prices")]
assert "parse_money_prose" in tp and "findall" not in tp, "target_px still carries its own parser"
# typed-first in every book input: no call tries the prose parse before the typed number
assert "_val_money(r.get(\"sop_fair_value\")) or (val.get(\"base_fv_px\")" not in src, "a prose-first input remains"
print("PASS the three former copies delegate; no prose-first input remains")

assert nc.implied_currency("82020.HK") == "CNY" and nc.implied_currency("0175.HK") == "HKD" \
    and nc.implied_currency("8083.HK") == "HKD", "HKEX yuan-counter mapping"
print("PASS HKEX yuan counters (8xxxx.HK) map to CNY; other .HK codes stay HKD")

# currency-blind use (no symbol) still handles separators and ranges
assert mp.parse_money_prose("KRW 140,000") == 140000
assert mp.parse_money_prose("$78-88 (base case ~$82)") == 82
print("PASS currency-blind parse")

print("\nALL PASS" if not fails else f"\n{fails} FAILED")
sys.exit(1 if fails else 0)
