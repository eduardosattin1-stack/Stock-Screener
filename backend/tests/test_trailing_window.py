"""Trailing-twelve-month figures for quarterly and half-yearly reporters (2026-12-07).

Fixtures are the FMP rows of 2026-12-07. Offline. Run: python backend/tests/test_trailing_window.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import _numeric_core as N  # noqa: E402

FAILS = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAILS.append(name)


def inc(*rows):
    return [{"date": d, "epsDiluted": e, "revenue": 1} for d, e in rows]


def cf(*rows):
    return [{"date": d, "operatingCashFlow": o, "freeCashFlow": f} for d, o, f in rows]


GEELY = inc(("2026-06-30", .83), ("2025-12-31", .71), ("2025-06-30", .90), ("2024-12-31", .59), ("2024-06-30", 1.05))
GEELY_CF = cf(("2026-06-30", 19.99, 17.88), ("2025-12-31", 31.70, 29.18), ("2025-06-30", 15.03, 13.53),
              ("2024-12-31", 12.36, 11.41), ("2024-06-30", 0, 0))
f = N.trailing_facts(GEELY, GEELY_CF)
check("Geely is read as half-yearly", f["freq"] == "half-yearly")
check("Geely trailing EPS is two half-years (1.54), not four (3.03)", abs(f["eps"] - 1.54) < 1e-9)
check("Geely trailing FCF matches the vendor's own 47.1B, not 72.0B", abs(f["fcf"] - 47.06) < 1e-6)
check("Geely half-year change is against a year ago (-8%), not two (-21%)", round(f["eps_yoy_pct"]) == -8)

KIA = inc(("2026-09-30", 3296), ("2026-06-30", 5962), ("2026-03-31", 4691), ("2025-12-31", 3776), ("2025-09-30", 3666))
f = N.trailing_facts(KIA, [])
check("a quarterly reporter still sums four quarters", f["freq"] == "quarterly" and f["eps"] == 17725)
check("a quarterly reporter's year-ago quarter is unchanged", round(f["eps_yoy_pct"]) == -10)
check("exactly four quarterly rows still work", N.trailing_window(KIA[:4])["n"] == 4)

DNLM = inc(("2026-06-27", .35), ("2025-12-27", .42), ("2025-06-28", .32), ("2024-12-31", .45))
check("52-week half-years work", abs(N.trailing_facts(DNLM, [])["eps"] - .77) < 1e-9)
COST = inc(("2026-08-30", 5), ("2026-05-10", 4), ("2026-02-15", 4), ("2025-11-23", 4), ("2025-08-31", 5))
check("a 12/12/12/16-week calendar is quarterly", N.trailing_window(COST)["n"] == 4)

GAP = inc(("2026-09-30", 1), ("2026-06-30", 1), ("2025-12-31", 1), ("2025-09-30", 1), ("2025-06-30", 1))
check("a missing quarter gives no figure rather than a wrong one", N.trailing_window(GAP) is None)
check("a missing quarter blanks EPS", N.trailing_facts(GAP, [])["eps"] is None)
JDL = cf(*[(d, 0, 0) for d in ("2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31", "2025-09-30")])
check("all-zero vendor cash flow is 'no data', not a zero", N.trailing_facts([], JDL)["fcf"] is None)
check("a genuine negative cash flow is kept",
      N.trailing_facts([], cf(("2026-06-30", 1, -5), ("2025-12-31", 2, -3), ("2025-06-30", 1, 1)))["fcf"] == -8)
check("empty or malformed input never raises",
      N.trailing_window(None) is None and N.trailing_window([{}, None, {"date": "x"}]) is None)
w = N.trailing_window(GEELY[:4])
check("the prior year is the two half-years before", [r["date"] for r in w["prior"]] == ["2025-06-30", "2024-12-31"])

print("\nALL PASS" if not FAILS else f"\n{len(FAILS)} FAILED")
sys.exit(1 if FAILS else 0)
