"""Numeric gate + flip-flop rule on the value book (backend/_opus_debate/_value_safeguards.py).

Run: python backend/tests/test_value_safeguards.py
The layer may only ever STOP A PURCHASE. It must never remove a held seat and never re-seat a name.
"""
import contextlib
import copy
import io
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "_opus_debate"))
import _value_safeguards as vs      # noqa: E402

fails = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)


def quiet(fn, *a, **k):
    with contextlib.redirect_stdout(io.StringIO()) as buf:
        out = fn(*a, **k)
    return out, buf.getvalue()


def book(*seats):
    return {"apex_basket": [dict(s) for s in seats], "runner_ups": [{"symbol": "RUN1"}],
            "value_memo": "ROTATION. original memo text."}


TODAY = "2026-12-21"

# ---------------- numeric gate ----------------
rows = {"NEWBAD": {"numeric_gate": "REJECT", "numeric_gate_reasons": ["G1A_PRICE_MISMATCH(19%)"]},
        "NEWOK": {"numeric_gate": "PASS"},
        "NEWWARN": {"numeric_gate": "WARN"},
        "HELDBAD": {"numeric_gate": "EXCLUDE_ELIGIBILITY", "numeric_gate_reasons": ["THIN_FLOOR"]},
        "NOGATE": {}}
apx = book({"symbol": "NEWBAD", "decision": "ADD"}, {"symbol": "NEWOK", "decision": "ADD"},
           {"symbol": "NEWWARN", "decision": "ADD"}, {"symbol": "HELDBAD", "decision": "KEEP"},
           {"symbol": "NOGATE", "decision": "ADD"})
(dem, flg), out = quiet(vs.numeric_gate_check, apx, rows, held={"HELDBAD"}, today=TODAY)
seated = [p["symbol"] for p in apx["apex_basket"]]
check("a gated NEW seat is moved to runner-ups", dem == ["NEWBAD"] and "NEWBAD" not in seated
      and apx["runner_ups"][0]["symbol"] == "NEWBAD")
check("a gated HELD seat stays in the book and is flagged", "HELDBAD" in seated and flg == ["HELDBAD"]
      and "FAIL-LOUD" in out)
check("PASS, WARN and an unknown gate are never touched", {"NEWOK", "NEWWARN", "NOGATE"} <= set(seated))
check("the memo carries a dated correction on top", apx["value_memo"].startswith("[POST-LAYER CORRECTION - 2026-12-21]")
      and "original memo text" in apx["value_memo"])
before = copy.deepcopy(apx)
quiet(vs.numeric_gate_check, apx, rows, held={"HELDBAD"}, today=TODAY)
check("numeric gate is idempotent", apx == before)

clean = book({"symbol": "NEWOK", "decision": "ADD"})
(dem, flg), out = quiet(vs.numeric_gate_check, clean, rows, held=set(), today=TODAY)
check("a clean book is unchanged", dem == [] and flg == [] and clean["value_memo"] == "ROTATION. original memo text.")

# ---------------- flip-flop: re-adds ----------------
tracker = {"positions": {"KEPT": {"entry_date": "2026-09-01", "entry_price": 50.0},
                         "YOUNG": {"entry_date": "2026-12-01", "entry_price": 20.0},
                         "YOUNGTRIM": {"entry_date": "2026-11-20", "entry_price": 30.0},
                         "OLDDROP": {"entry_date": "2026-08-01", "entry_price": 10.0}},
           "closed": [{"symbol": "BACK", "exit_date": "2026-12-01", "exit_price": 100.0},
                      {"symbol": "BACKCHEAP", "exit_date": "2026-12-01", "exit_price": 100.0},
                      {"symbol": "BACKFV", "exit_date": "2026-12-01", "exit_price": 100.0},
                      {"symbol": "LONGAGO", "exit_date": "2026-09-01", "exit_price": 100.0},
                      {"symbol": "NOPX", "exit_date": "2026-12-01", "exit_price": 100.0},
                      {"symbol": "BACK", "exit_date": "2026-07-01", "exit_price": 5.0}]}
rows = {"BACK": {"price": 98.0, "sop_mos_pct": 30.0},            # 2% below the exit: no number
        "BACKCHEAP": {"price": 89.0, "sop_mos_pct": 30.0},       # 11% below the exit: allowed
        "BACKFV": {"price": 99.0, "sop_mos_pct": 40.0},          # fair value 138.6 vs 120 at the exit: +15.5%
        "LONGAGO": {"price": 100.0, "sop_mos_pct": 30.0},        # sold 111 days ago: outside the rule
        "NOPX": {},                                              # no price: cannot check, never tightens
        "FRESH": {"price": 10.0, "sop_mos_pct": 30.0},           # never held
        "KEPT": {"price": 55.0, "sop_mos_pct": 25.0}}
fv_then = {("BACKFV", "2026-12-01"): 120.0, ("BACK", "2026-12-01"): 127.0}
apx = book({"symbol": "KEPT", "decision": "KEEP"}, {"symbol": "BACK", "decision": "RE-ADD"},
           {"symbol": "BACKCHEAP", "decision": "RE-ADD"}, {"symbol": "BACKFV", "decision": "RE-ADD"},
           {"symbol": "LONGAGO", "decision": "RE-ADD"}, {"symbol": "NOPX", "decision": "RE-ADD"},
           {"symbol": "FRESH", "decision": "ADD"},
           {"symbol": "YOUNG", "decision": "KEEP"}, {"symbol": "YOUNGTRIM", "decision": "KEEP"},
           {"symbol": "OLDDROP", "decision": "KEEP"})
(dem, flg), out = quiet(vs.flip_flop_check, apx, rows, tracker, fv_at=lambda s, d: fv_then.get((s, d)), today=TODAY)
seated = [p["symbol"] for p in apx["apex_basket"]]
check("a re-add 20 days after the sale with the price 2% lower is moved to runner-ups",
      dem == ["BACK"] and "BACK" not in seated and apx["runner_ups"][0]["symbol"] == "BACK")
check("the LATEST sale is the one that counts", "sold 20 days ago at 100" in apx["runner_ups"][0]["flip_flop_note"])
check("a re-add with the price 11% below the exit stays", "BACKCHEAP" in seated)
check("a re-add whose fair value moved 15% stays", "BACKFV" in seated)
check("a re-add 111 days after the sale is outside the rule", "LONGAGO" in seated)
check("a re-add with no price cannot be checked and stays", "NOPX" in seated)
check("a name never held is not a re-add", "FRESH" in seated)
check("no drop is flagged when nothing was dropped", flg == [])
check("the memo names the rule", "under the flip-flop rule" in apx["value_memo"])
before = copy.deepcopy(apx)
quiet(vs.flip_flop_check, apx, rows, tracker, fv_at=lambda s, d: fv_then.get((s, d)), today=TODAY)
check("flip-flop is idempotent", apx == before)

# ---------------- flip-flop: drops ----------------
rows = {"YOUNG": {"price": 19.0, "sop_mos_pct": 30.0, "thesis_state": "INTACT", "numeric_gate": "PASS",
                  "forensic_gate": "", "funded_solvency": "strong", "trim_line_hit": False},
        "YOUNGTRIM": {"price": 36.0, "sop_mos_pct": 12.0, "trim_line_hit": True},
        "OLDDROP": {"price": 9.0, "sop_mos_pct": 30.0}}
apx = book({"symbol": "KEPT", "decision": "KEEP"})                 # YOUNG, YOUNGTRIM and OLDDROP all dropped
(dem, flg), out = quiet(vs.flip_flop_check, apx, rows, tracker, today=TODAY)
check("a seat dropped 20 days after purchase with no number is FLAGGED", flg == ["YOUNG"] and "FAIL-LOUD" in out)
check("a seat dropped at its trim line is allowed (the MGNS.L case)", "YOUNGTRIM" not in flg)
check("a seat held 142 days may be dropped without a number", "OLDDROP" not in flg)
check("a flagged drop is NEVER re-seated", [p["symbol"] for p in apx["apex_basket"]] == ["KEPT"]
      and all((r.get("symbol") if isinstance(r, dict) else r) != "YOUNG" for r in apx["runner_ups"]))
check("the flag is stamped on the book and in the memo", apx.get("flip_flop_flagged_drops") == [{"symbol": "YOUNG", "held_days": 20}]
      and apx["value_memo"].startswith("[POST-LAYER FLAG - 2026-12-21]"))

for reason, patch, sk in [("broken thesis", {"thesis_state": "BROKEN"}, None),
                          ("failed arithmetic check", {"numeric_gate": "REJECT"}, None),
                          ("forensic exclusion", {"forensic_gate": "EXCLUDE"}, None),
                          ("weak funded leverage", {"funded_solvency": "weak"}, None),
                          ("skeptic refutation", {}, "REFUTED")]:
    r2 = {"YOUNG": dict(rows["YOUNG"], **patch), "YOUNGTRIM": rows["YOUNGTRIM"]}
    (dem, flg), out = quiet(vs.flip_flop_check, book({"symbol": "KEPT", "decision": "KEEP"}), r2, tracker,
                            skeptic={"YOUNG": sk} if sk else None, today=TODAY)
    check(f"a young seat may be dropped on: {reason}", flg == [])
(dem, flg), out = quiet(vs.flip_flop_check, book({"symbol": "KEPT", "decision": "KEEP"}), rows, tracker,
                        fv_at=lambda s, d: 30.0 if s == "YOUNG" else None, today=TODAY)   # 24.7 now vs 30 then: -18%
check("a young seat may be dropped when its fair value fell 18%", flg == [])

# ---------------- the layer never removes a held seat ----------------
apx = book({"symbol": "KEPT", "decision": "KEEP"}, {"symbol": "YOUNG", "decision": "KEEP"})
rows_bad = {"KEPT": {"numeric_gate": "REJECT"}, "YOUNG": {"numeric_gate": "REJECT", "price": 1.0}}
quiet(vs.numeric_gate_check, apx, rows_bad, held={"KEPT", "YOUNG"}, today=TODAY)
quiet(vs.flip_flop_check, apx, rows_bad, tracker, today=TODAY)
check("held seats survive both checks whatever their flags", [p["symbol"] for p in apx["apex_basket"]] == ["KEPT", "YOUNG"])

# wired into the value post layer, after the fresh-view gate, and never imported by the regime layer
src = open(os.path.join(HERE, "..", "_opus_debate", "_value_post.py"), encoding="utf-8").read()
check("value-post calls both checks after the fresh-view gate",
      src.index("fresh_view_gate(") < src.index("numeric_gate_check(") < src.index("flip_flop_check("))

print("\nALL PASS" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
