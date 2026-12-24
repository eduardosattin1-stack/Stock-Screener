"""Blind-picker test helpers (backend/gemini_confirm/blind_book.py). Run: python backend/tests/test_blind_book.py
No model call and no network: only the deterministic parts."""
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "gemini_confirm"))
import blind_book as bb      # noqa: E402

fails = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)


def row(sym, disc, grade="A", vc=4, sector="Tech", case="INTACT", cn=False):
    return {"symbol": sym, "discount_pct": disc, "grade": grade, "value_conviction": vc, "sector": sector,
            "business_case": case, "china_hk": cn, "price": 100.0, "fair_value": 100.0 * (1 + disc / 100)}


rows = {r["symbol"]: r for r in [
    row("A1", 60), row("A2", 55), row("A3", 50), row("A4", 45),            # four in one sector: only 3 may sit
    row("C1", 48, sector="Fin", cn=True), row("C2", 44, sector="Ind", cn=True), row("C3", 40, sector="Util", cn=True),
    row("LOW", 15, sector="Fin"),                                          # below the 20% floor
    row("GRC", 70, grade="C", sector="Fin"),                               # grade C
    row("VC2", 65, vc=2, sector="Fin"),                                    # value conviction 2
    row("BRK", 62, case="BROKEN", sector="Fin"),                           # broken business case
    row("B1", 30, grade="B", sector="Health"), row("B2", 25, sector="Energy"), row("B3", 22, sector="Cons"),
]}
book = bb.mechanical_book(rows)
check("ineligible names are never seated", not ({"LOW", "GRC", "VC2", "BRK"} & set(book)))
check("deepest discount first", book[:3] == ["A1", "A2", "A3"])
check("at most 3 seats per sector", "A4" not in book)
check("at most 2 Hong Kong / China companies", {"C1", "C2"} <= set(book) and "C3" not in book)
check("everything else eligible is seated", {"B1", "B2", "B3"} <= set(book) and len(book) == 8)
check("held seats are kept and count toward the limits",
      bb.mechanical_book(rows, held=["C3", "C2"], max_new=2)[:2] == ["C3", "C2"]
      and "C1" not in bb.mechanical_book(rows, held=["C3", "C2"], max_new=2))
check("max_new caps additions", len(bb.mechanical_book(rows, held=["B1"], max_new=2)) == 3)
check("a smaller seat target is respected", len(bb.mechanical_book(rows, seats=4)) == 4)

# chance baseline: 10 drawn from 20, 10 of ours -> 5 expected; all 10 matching is essentially impossible
exp, p = bb._chance(10, 20, 10, 10)
check("chance baseline: expected overlap and tail probability", exp == 5.0 and p < 1e-4)
check("overlap of zero or more is certain", bb._chance(0, 50, 10, 10)[1] == 1.0)

# build: a blind folder made only of Gemini's records, and the leak check
with tempfile.TemporaryDirectory() as td:
    wk = os.path.join(td, "2026", "Week 01")
    for sym, fv in (("AAA", 150.0), ("BBB.HK", 13.0)):
        os.makedirs(os.path.join(wk, sym, "gemini"))
        os.makedirs(os.path.join(wk, sym, "step2_skeptic"))
        json.dump({"symbol": sym, "sector": "Tech", "verdict": "A", "thesis_state": "INTACT", "entry_mode": "NOW",
                   "value_conviction": 4, "moderator_conclusion": "Buy now; CapEx is covered.",
                   "valuation": {"base_fv_px": fv, "live_price": 100.0 if sym == "AAA" else 10.0, "price_currency": "USD"}},
                  open(os.path.join(wk, sym, "gemini", "record.json"), "w"))
        json.dump({"verdict": "CONFIRMED"}, open(os.path.join(wk, sym, "gemini", "skeptic_on_gemini.json"), "w"))
        json.dump({"symbol": sym, "sector": "Tech", "verdict": "B", "thesis_state": "INTACT", "value_conviction": 3,
                   "moderator_conclusion": "SECRET OUR VIEW", "valuation": {"base_fv_px": 333.0, "live_price": 100.0}},
                  open(os.path.join(wk, sym, "step2_skeptic", "claude_record.json"), "w"))
        json.dump({"listing": {"company": sym + " Inc"}}, open(os.path.join(wk, sym, "pick.json"), "w"))
    # 2026-W52: a review saved with a byte-order mark was read as "not run"
    json.dump({"verdict": "REFUTED"}, open(os.path.join(wk, "AAA", "gemini", "skeptic_on_gemini.json"), "w", encoding="utf-8-sig"))
    open(os.path.join(wk, "BBB.HK", "gemini", "skeptic_on_gemini.json"), "w").write("{broken")
    built = bb.build(wk)
    sv = {r["symbol"]: r["skeptic_verdict"] for r in built}
    check("a review with a byte-order mark is read; a broken one is 'unreadable', never 'not run'",
          sv == {"AAA": "REFUTED", "BBB.HK": "unreadable"})
    txt = open(os.path.join(wk, "blind_book", "INPUT.json"), encoding="utf-8").read()
    check("the blind input holds Gemini's numbers, not ours", len(built) == 2 and "SECRET OUR VIEW" not in txt and "333" not in txt)
    check("'CapEx' does not trip the leak check; a .HK name is flagged as Hong Kong / China",
          any(r["china_hk"] for r in built if r["symbol"] == "BBB.HK") and not any(r["china_hk"] for r in built if r["symbol"] == "AAA"))
    check("week label parsed from the folder", bb.week_label(wk) == "2026-W01")
    open(os.path.join(wk, "blind_book", "INPUT.json"), "a", encoding="utf-8").write(" our apex book holds this ")
    try:
        bb.leak_check(os.path.join(wk, "blind_book"))
        check("a leak stops the hand-off", False)
    except SystemExit:
        check("a leak stops the hand-off", True)
    g, o = bb.side_rows(wk, "gemini"), bb.side_rows(wk, "ours")
    check("each side's rows come from its own records", g["AAA"]["discount_pct"] == 50.0 and o["AAA"]["fair_value"] == 333.0)

print("\nALL PASS" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
