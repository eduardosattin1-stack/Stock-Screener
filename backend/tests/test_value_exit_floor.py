"""Exit price set at purchase, breach check, paper line (backend/_opus_debate/_value_exit_floor.py).

Run: python backend/tests/test_value_exit_floor.py
The layer may never lower an exit price on bad news, never sell or move a seat, never change the published NAV.
"""
import contextlib
import copy
import io
import json
import os
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "_opus_debate"))
sys.path.insert(0, os.path.join(HERE, ".."))
import _value_exit_floor as V        # noqa: E402

fails = []
_tmp = Path(tempfile.mkdtemp())
V.STATUS, V.STORE = _tmp / "st.json", _tmp / "fl.json"      # never touch the live files


def ok(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)


def quiet(fn, *a, **k):
    with contextlib.redirect_stdout(io.StringIO()) as buf:
        out = fn(*a, **k)
    return out, buf.getvalue()


POS = {"entry_date": "2026-11-03", "entry_price": 100.0, "filled_from_pending": {"pending_since": "2026-11-02"}}
mk = lambda px=80.0: V.make_entry("X", POS, px, "t", "2026-11-02", 100.0)     # noqa: E731

# anchor
e = mk()
ok("keyed by the decision date", V.key_of("X", POS) == "X|2026-11-02")
ok("anchor set", V.level(e) == 80)
ok("an exit price above the purchase price is refused", V.level(mk(101.0)) is None and mk(101.0)["unusable"])
ok("a unit slip is refused", V.level(mk(0.8)) is None)
ok("no exit price on record", V.level(mk(None)) is None)
track = {"positions": {"X": copy.deepcopy(POS)}, "last_prices": {"X": 95.0}, "nav": 123.0}
store = {"X|2026-11-02": mk()}
quiet(V.stamp_open, track, store, [{"symbol": "X", "thesis_break_px": 50.0}],
      lambda s: {"valuation": {"bear_px": 50.0}, "last_full_debate": "2026-12-01"}, lambda s: "2026-11-25")
ok("a lower bear case after bad results never lowers it", V.level(store["X|2026-11-02"]) == 80)
ok("copied into the tracker, nav untouched", track["positions"]["X"]["entry_exit_px"] == 80 and track["nav"] == 123.0)
ok("raise: +15% on a new filing", V.maybe_raise(mk(), 92.0, "2026-12-01", "2026-11-25", 110.0) == 92.0)
ok("no raise at +14%", V.maybe_raise(mk(), 91.0, "2026-12-01", "2026-11-25", 110.0) is None)
ok("no raise without a new filing", V.maybe_raise(mk(), 95.0, "2026-12-01", "2026-10-25", 110.0) is None)
ok("no raise to above the market", V.maybe_raise(mk(), 95.0, "2026-12-01", "2026-11-25", 94.0) is None)

# corporate actions
e = mk()
V.apply_corporate_actions(e, [{"date": "2026-11-20", "numerator": 8, "denominator": 1, "splitType": "stock-split"}], today="2026-12-01")
ok("8:1 split", V.level(e) == 10 and e["opening_px"] == 10)
V.apply_corporate_actions(e, [{"date": "2026-11-20", "numerator": 8, "denominator": 1}], today="2026-12-02")
ok("a split is applied once", V.level(e) == 10)
e = mk()
V.apply_corporate_actions(e, [{"date": "2026-10-01", "numerator": 2, "denominator": 1}], today="2026-12-01")
ok("a split before purchase is ignored", V.level(e) == 80)
e = mk()
V.apply_corporate_actions(e, [], [{"date": "2026-11-20", "dividend": 5, "frequency": "Special"},
                                  {"date": "2026-11-21", "dividend": 1, "frequency": "Quarterly"}],
                          [("2026-11-19", 100.0)], "2026-12-01")
ok("special dividend lowers it from its date, ordinary does not", V.level(e) == 75 and V.level(e, "2026-11-19") == 80)

# breach
C = [("2026-11-03", 79.0), ("2026-11-04", 90.0), ("2026-11-05", 80.0), ("2026-11-06", 85.0)]
b = V.breach(mk(), C, "2026-11-03")
ok("breach at exactly the exit price, purchase day excluded", b and b["first_date"] == "2026-11-05" and b["needs_debate"])
ok("a recovered price is still a breach", b["below_now"] is False)
ok("no breach", V.breach(mk(), C[:2], "2026-11-03") is None)
ok("live quote alone breaches", V.breach(mk(), C[:2], "2026-11-03", live=79.0)["needs_debate"])
ok("a live quote in the wrong unit is ignored", V.breach(mk(), C[:2], "2026-11-03", live=0.9) is None)
ok("no closes never breaches", V.breach(mk(), [], "2026-11-03") is None)

proof = {"answer": "INTACT", "solvency_evidence": "cash 5bn, no debt due", "source": "10-Q", "source_date": "2026-11-01"}
A = {"last_full_debate": "2026-11-10", "verdict": "A", "thesis_state": "INTACT", "exit_breach_resolution": proof}
ok("old debate does not answer", V.resolve(mk(), b, {**A, "last_full_debate": "2026-11-04"})[0] == "not_debated")
ok("A without proof is unresolved", V.resolve(mk(), b, {**A, "exit_breach_resolution": None})[0] == "unresolved")
ok("B is unresolved", V.resolve(mk(), b, {**A, "verdict": "B", "thesis_state": "IMPAIRED"})[0] == "unresolved")
ok("C is broken", V.resolve(mk(), b, {**A, "verdict": "C"})[0] == "broken")
e = mk()
ok("A with proof re-affirms", V.resolve(e, b, A)[0] == "reaffirmed" and e["resolution"]["px"] == 85.0)
b2 = V.breach(e, C + [("2026-11-12", 78.0)], "2026-11-03")
ok("re-affirmed: a small further fall does not ask again", not b2["needs_debate"])
b3 = V.breach(e, C + [("2026-11-12", 76.0)], "2026-11-03")
ok("re-affirmed: a further 10% fall asks again", b3["needs_debate"])
ok("the old answer does not cover the new question", V.resolve(e, b3, A)[0] == "not_debated")

# check(): fail-open + never forget a known breach
tr = {"positions": {"X": POS}}
st, out = quiet(V.check, tr, {"X|2026-11-02": mk()}, "2026-12-01", {"X": C}, {}, lambda s: ([], []))
ok("check finds it and shouts", st["X"]["status"] == "breached" and "FAIL-LOUD" in out)
st, _ = quiet(V.check, tr, {"X|2026-11-02": mk()}, "2026-12-01", {"X": None}, {}, lambda s: ([], []))
ok("a failed read keeps the known breach", st["X"]["status"] == "breached" and st["X"].get("stale"))
V.STATUS.unlink()
st, _ = quiet(V.check, tr, {"X|2026-11-02": mk()}, "2026-12-01", {"X": C}, {}, lambda s: (None, None))
ok("unreadable splits: unchecked, not breached", st["X"]["status"] == "unchecked")

# post layer never moves a seat
apx = {"apex_basket": [{"symbol": "X", "thesis_break_px": 50}, {"symbol": "Y"}], "runner_ups": [], "value_memo": "m"}
stx = {"X": {"status": "breached", "last_close": 85.0, **b}}
_, out = quiet(V.post_check, apx, stx, {"X|2026-11-02": mk()}, lambda s: {**A, "verdict": "B"})
ok("unresolved breach: flagged, seats unchanged", [p["symbol"] for p in apx["apex_basket"]] == ["X", "Y"]
   and "FAIL-LOUD" in out and apx["value_memo"].startswith("[EXIT PRICE BREACHED") and not apx["runner_ups"])
m = apx["value_memo"]
quiet(V.post_check, apx, stx, {"X|2026-11-02": mk()}, lambda s: {})
ok("memo note is written once", apx["value_memo"] == m)


# paper line
def days(n, start="2026-11-02"):
    d, out = date.fromisoformat(start), []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(1)
    return out


D = days(80)
flat = [(d, 100.0) for d in D]
fall = [(d, 100.0 if i < 5 else 78.0 if i == 5 else 70.0 if i == 6 else 35.0) for i, d in enumerate(D)]
T = {"closed": [], "positions": {s: {"entry_date": D[0], "entry_price": 100.0} for s in "XY"}, "nav": 100.0, "last_date": D[20],
     "history": [{"date": D[0], "nav": 100.0}, {"date": D[20], "nav": 67.5}]}
F = {f"X|{D[0]}": V.make_entry("X", T["positions"]["X"], 80.0, "t", D[0], 100.0)}
r = V.shadow(copy.deepcopy(T), F, {"X": fall, "Y": flat})
ok("sold at the NEXT close, not at the exit price", [(s["sold"], s["price"]) for s in r["sales"]] == [(D[6], 70.0)])
# by hand: X 50 -> 39 at Friday-week reset? walk both sides explicitly
series, _ = V._walk([{"symbol": s, "entry_date": D[0], "exit_date": None, "key": f"{s}|{D[0]}"} for s in "XY"], F,
                    {"X": fall, "Y": flat}, D[20])
sold = 0.5 + 0.5 * 0.70 * (1 - V.COST)
ok("walk value equals the hand calculation", abs(series[-1][1] - sold) < 1e-9)
ok("published nav untouched, line anchored to it", r["published_nav"] == 100.0 and r["history"][0]["shadow_stop_nav"] == 100.0)
ok("no exit price = identical lines", V.shadow(copy.deepcopy(T), {}, {"X": fall, "Y": flat})["difference_pct"] == 0)

calm = [(d, 100.0 if i < 5 else 79.0 if i < 8 else 82.0) for i, d in enumerate(D)]
one = [{"symbol": s, "entry_date": D[0], "exit_date": None, "key": f"{s}|{D[0]}"} for s in "XY"]
moved = [(d, c if i < 60 else 120.0) for i, (d, c) in enumerate(calm)]
a30, _ = V._walk(one, F, {"X": calm, "Y": flat}, D[30])
ok("locked out inside 56 days", len({round(v, 9) for _, v in a30[12:]}) == 1)
a70, _ = V._walk(one, F, {"X": moved, "Y": flat}, D[70])
ok("bought back after 56 days", a70[-1][1] > a70[35][1] * 1.1)

# wiring
src = open(os.path.join(HERE, "..", "weekly_opus_refresh.py"), encoding="utf-8").read()
import weekly_opus_refresh as W      # noqa: E402
with tempfile.TemporaryDirectory() as td:
    Path(td, "X.json").write_text(json.dumps({"symbol": "X", "last_full_debate": date.today().isoformat(), "verdict": "A"}), encoding="utf-8")
    got = W._carry_or_debate("X", {"price": 1.0}, [], Path(td), {"X"}, exit_breaches={"X": b})
ok("a breach forces a full re-debate, not the light update", got[0] == "debate" and got[1].startswith("exit price breached"))
ok("debate prompt asks for the binary answer", "1e. EXIT PRICE BREACH" in src and "exit_breach_resolution(object" in src)
from gemini_confirm import export_week as X      # noqa: E402
inp = {"exit_breach": {"exit_px": 1}, "metrics_str": ""}
X.strip_inputs(inp)
ok("the blind export never shows it", inp["exit_breach"] is None)
import _post_common as PC      # noqa: E402
P = [{"symbol": "X"}]
quiet(PC.exits_block, P, {"X": {"price": 70.0}}, lambda p: 80.0)
ok("EXIT_REVIEW fires below the exit price (it never could before)", P[0]["exit_action"] == "EXIT_REVIEW")
quiet(PC.exits_block, P, {"X": {"price": 70.0}}, lambda p: 7000.0)
ok("a unit slip is still rejected", P[0]["exit_action"] == "HOLD")

print(f"\n{'ALL PASS' if not fails else str(len(fails)) + ' FAILED: ' + '; '.join(fails)}")
sys.exit(1 if fails else 0)
