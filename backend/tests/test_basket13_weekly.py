"""Basket 13 inside the weekly run (2026-12-08). Offline. Run: python backend/tests/test_basket13_weekly.py"""
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import _basket13_inject as I  # noqa: E402
import _basket13_weekly as W  # noqa: E402

FAILS = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAILS.append(name)


D = I._milestone_date
check("full, month and quarter dates parse",
      (D("2027-03-31"), D("2027-03"), D("2027-Q2")) == (date(2027, 3, 31), date(2027, 3, 1), date(2027, 4, 1)))
check("half, mid and bare years parse to their earliest date",
      (D("2027-H2"), D("2027-mid"), D("2027")) == (date(2027, 7, 1), date(2027, 6, 1), date(2027, 1, 1)))
check("prose after the date is ignored", D("2026-08-07 final lock-up tranche") == date(2026, 8, 7))
check("undated or impossible text is not judged", D("") is None and D("TBD") is None and D("2027-13-01") is None)
check("the calendar-year rule is gone", not hasattr(I, "MAX_MILESTONE_YEAR") and I.MAX_MILESTONE_DAYS == 183)

T = {"runs": [{"date": "2026-11-10"}, {"run_date": "2026-12-01"}]}
P = W.plan(T, "### 2026-11-20 - x\n### 2026-11-02 - y\n", {"generated": "2026-11-20"}, date(2026, 12, 8))
check("brief due after 18 days", P["brief"][:2] == (True, 18))
check("re-debate not due after 7 days", P["redebate"][:2] == (False, 7))
check("sweep not due after 18 days", P["sweep"][:2] == (False, 18))
check("unreadable dates count as due", all(v[0] for v in W.plan({}, "", {}, date(2026, 12, 8)).values()))


def e(s, d, p, x=None, xd=None):
    return {"symbol": s, "entry_date": d, "entry_price": p,
            "resolution": {"exit_price": x, "resolution_date": xd} if x else None}


T = {"book_archive": [{"closed": "2026-07-28", "entries": [
        e("CAPR", "2026-07-21", 19.21), e("GDOT", "2026-06-10", 12.75, 13.43, "2026-07-20"),
        e("FIP", "2026-06-10", 4.56, 4.09, "2026-07-21"), e("DDL", "2026-07-02", 1.94)]}],
     "entries": [e("CAPR", "2026-07-28", 5.84, 3.99, "2026-08-03"), e("FIP", "2026-07-28", 3.975, 3.555, "2026-08-03"),
                 e("DDL", "2026-07-28", 2.425, 2.48, "2026-08-04"), e("AGIO", "2026-08-04", 30.54),
                 e("GDOT", "2026-09-30", 10.0, 11.0, "2026-10-30")]}
R = W.closed_picks(T)
check("a re-founded seat is scored from its first purchase", ("CAPR", "2026-07-21", 19.21, "2026-08-03", 3.99) in R)
check("a reversed exit is counted once", [r[0] for r in R].count("FIP") == 1)
check("a seat bought again after an exit is a second pick", [r[0] for r in R].count("GDOT") == 2)
check("open seats are left out", "AGIO" not in [r[0] for r in R] and len(R) == 5)

print("\nALL PASS" if not FAILS else f"\n{len(FAILS)} FAILED")
sys.exit(1 if FAILS else 0)
