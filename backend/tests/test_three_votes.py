"""Three-vote check (backend/gemini_confirm/three_votes.py). Run: python backend/tests/test_three_votes.py
No model call, no network; every file goes to a temporary folder."""
import datetime
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "gemini_confirm"))
import three_votes as tv      # noqa: E402

fails = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)


def rec(sym="AAA", grade="A", fv=130.0, px=100.0, ts="INTACT", em="NOW", cur="USD", ev=None):
    return {"symbol": sym, "verdict": grade, "thesis_state": ts, "entry_mode": em, "entry_event": ev, "conviction": 3,
            "value_conviction": 3, "live_price": px,
            "valuation": {"live_price": px, "price_currency": cur, "base_fv_px": fv, "bear_px": 70.0}}


def stops(fn):
    try:
        fn()
        return False
    except SystemExit:
        return True


job = {"n": "01", "vote": 1, "symbol": "AAA", "week": "2026-W01", "as_of": "2026-01-02", "price": 100.0,
       "currency": "USD"}
check("a good record counts", tv.vote_problem(rec(), job) is None)
check("wrong price, currency, symbol, missing value or no file never counts", all(tv.vote_problem(r, job) for r in (
    rec(px=103.0), rec(cur="GBp"), rec(sym="BBB"), rec(fv=None), None)))
r0 = rec(fv=115.0)
check("letter follows the pipeline's rule: an A under 20% upside is a B",
      tv.vote_of(r0, "GOLDILOCKS")["grade"] == "B" and tv.vote_of(rec(), "GOLDILOCKS")["grade"] == "A")
check("grading a vote leaves the record untouched", r0 == rec(fv=115.0))


def row(letters, fvs, pub="A"):
    return tv.summarise(job, rec(grade=pub), [{"grade": g, "fair_value": f} for g, f in zip(letters, fvs)])


r = row("BBA", [110.0, 120.0, 140.0])
check("majority and middle value", r["majority"] == "B" and r["middle_fair_value"] == 120.0
      and r["status"] == "lower" and not r["unanimous"] and r["blind_discount_pct"] == 20.0)
r = row("AAA", [130.0] * 3)
check("three equal votes stand", r["status"] == "stands" and r["unanimous"])
check("higher than a published B", row("AAA", [130.0] * 3, pub="B")["status"] == "higher")
check("A/B/C and a 1-1 tie have no majority", row("ABC", [1.0, 2.0, 3.0])["status"] == "no majority"
      and row("AB", [1.0, 2.0])["majority"] is None)
r = row("AA", [130.0, 131.0])
check("one vote is incomplete; two equal votes are a majority, not unanimous",
      row("A", [130.0])["status"] == "incomplete" and r["majority"] == "A" and not r["unanimous"])

own = "C:/r/_packs/2026-W01/03/AAA"
check("own folder is fine in every spelling", not any(tv.access_flags(t, i, own) for t, i in (
    ("Read", {"file_path": "C:\\r\\_packs\\2026-W01\\03\\AAA\\step1_debate\\PROMPT.md"}),
    ("Bash", {"command": "ls /c/r/_packs/2026-W01/03/AAA/output"}),
    ("Bash", {"command": 'cd "C:/r/_packs/2026-W01/03/AAA" && ls'}),
    ("Write", {"file_path": own + "/output/dossier.md", "content": "CLAUDE.md mentions _opus_debate"}))))
repo = os.path.basename(tv.REPO)
check("our records, other votes, memory, the repo and git history are caught", all(tv.access_flags(t, i, own) for t, i in (
    ("Read", {"file_path": "C:\\r\\backend\\_opus_debate\\results_regime\\AAA.json"}),
    ("Bash", {"command": "ls /c/r/_packs/2026-W01"}),
    ("Read", {"file_path": "C:/r/_packs/2026-W01/04/AAA/output/record.json"}),
    ("Read", {"file_path": "C:/r/_packs/2026-W01/03/AAAB/x"}),
    ("Grep", {"pattern": "AAA", "path": f"C:/u/{repo}"}),
    ("Bash", {"command": "git log -- x"}), ("Read", {"file_path": "C:/u/.claude/projects/p/memory/x.md"}))))
check("the session's own tool output is not the repo",
      not tv.access_flags("Read", {"file_path": f"C:/u/.claude/projects/C--u-{repo}/s/tool-results/a.txt"}, own))


def wrow(w, s, pub, maj, px=100.0, fv=130.0, st="stands"):
    return {"week": w, "symbol": s, "published_grade": pub, "majority": maj, "price": px, "published_fair_value": fv,
            "middle_fair_value": fv, "status": st, "as_of": "2026-01-02"}


s = tv.stability([wrow("2026-W01", "X", "A", "A"), wrow("2026-W02", "X", "B", "A"), wrow("2026-W01", "Y", "A", "A"),
                  wrow("2026-W02", "Y", "B", "B", px=85.0), wrow("2026-W02", "Z", "A", "A")])
check("letter changes, and those without a moved number", s["published"] == {"pairs": 2, "changed": 2, "no_number": 1}
      and s["majority"] == {"pairs": 2, "changed": 1, "no_number": 0})

D = datetime.date
ser = {"2026-01-02": 100.0, "2026-01-30": 110.0}
check("forward return waits for the horizon", tv.forward_return(ser, "2026-01-02", 28, D(2026, 1, 29)) is None
      and round(tv.forward_return(ser, "2026-01-02", 28, D(2026, 2, 5)), 6) == 10.0)
check("a stale last close is not a return", tv.forward_return(ser, "2026-01-02", 56, D(2026, 6, 1)) is None)
g = tv.outcomes([wrow("w", "X", "A", "A"), wrow("w", "Y", "A", "B", st="lower"), wrow("w", "Z", "B", "B")],
                {("w", "X"): 9.0, ("w", "Y"): 3.0, ("w", "Z"): 0.0})
check("groups are measured against that week's average seat", g["stands"][0][2] == 5.0 and g["lower"][0][2] == -1.0)

with tempfile.TemporaryDirectory() as tmp:
    for k, v in (("PACKS", "_packs"), ("JOBS", "jobs.json"), ("WORKFLOW", "wf.js"), ("LEDGER", "led.jsonl"),
                 ("ARCHIVE", "arch"), ("OUR_BOOK", "book.json"), ("TRANSCRIPTS", "tr")):
        setattr(tv, k, os.path.join(tmp, v))
    wk = os.path.join(tmp, "2026", "Week 1")
    for sym in ("AAA", "BBB"):
        att = os.path.join(wk, sym, "step1_debate", "attachments")
        os.makedirs(att)
        tv._dump(os.path.join(att, f"inputs__{sym}.json"), {"symbol": sym, "prior_record": None})
        tv._dump(os.path.join(wk, sym, "step2_skeptic", "claude_record.json"), rec(sym, fv=150.0))
        tv._dump(os.path.join(wk, sym, "pick.json"), {"exported_at": "2026-01-02T10:00:00"})
        with open(os.path.join(wk, sym, "step1_debate", "PROMPT.md"), "w", encoding="utf-8") as f:
            f.write(f"ADAPTER\n    a/{sym}.json  ->  b\n- save to gemini/record.json\n{tv.MARK} (verbatim) ===\nDEBATE")

    def book(day):
        tv._dump(tv.OUR_BOOK, {"generated_at": day, "apex_basket": [{"symbol": "AAA"}, {"symbol": "BBB"}]})
    book("2026-01-20")
    check("an export from another run is refused", stops(lambda: tv.build(wk)))
    book("2026-01-02")
    jobs = tv.build(wk)
    check("vote 1 of every seat first",
          [(j["symbol"], j["vote"]) for j in jobs[:3]] == [("AAA", 1), ("BBB", 1), ("AAA", 2)])
    with open(os.path.join(jobs[0]["dir"], "step1_debate", "PROMPT.md"), encoding="utf-8") as f:
        txt = f.read()
    check("prompt has the pinned price and date, not our answer or Gemini's folder",
          "live_price = 100.0 USD" in txt and "VALUATION DATE is 2026-01-02" in txt and "150.0" not in txt
          and "gemini/" not in txt)

    def script():
        with open(tv.WORKFLOW, encoding="ascii") as f:
            return f.read()
    check("workflow has six debates and does not say they are held seats",
          script().count('"dir"') == 6 and not any(w in script().lower() for w in ("seat", "vote", "held", "value book")))
    check("collect without a vote leaves the ledger alone", tv.collect() == [] and not os.path.exists(tv.LEDGER))

    def log(j, *calls):
        d = os.path.join(tmp, "tr", "p", "s", "subagents", "workflows", "wf_1")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, f"agent-{j['n']}.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"message": {"content": "Read " + os.path.abspath(j["dir"]).replace("\\", "/")
                                            + "/step1_debate/PROMPT.md"}}) + "\n")
            for c in calls:
                f.write(json.dumps({"message": {"content": [{"type": "tool_use", "name": "Read",
                                                             "input": {"file_path": c}}]}}) + "\n")

    def put(j, rr):
        tv._dump(os.path.join(j["dir"], "output", "record.json"), rr)
    ja, jb = [j for j in jobs if j["symbol"] == "AAA"], [j for j in jobs if j["symbol"] == "BBB"]
    for j, fv in zip(ja, (125.0, 130.0, 135.0)):
        put(j, rec(fv=fv))
        log(j, os.path.join(j["dir"], "step1_debate", "PROMPT.md"))
    put(jb[0], rec("BBB", grade="B", em="ON_EVENT", ev="results in March"))
    log(jb[0])
    put(jb[1], rec("BBB"))
    log(jb[1], "C:/r/backend/_opus_debate/results_regime/BBB.json")
    rows = {x["symbol"]: x for x in tv.collect()}
    check("clean votes are counted", rows["AAA"]["votes"] == ["A"] * 3 and rows["AAA"]["middle_fair_value"] == 130.0
          and rows["AAA"]["published_discount_pct"] == 50.0 and all(v["audited"] for v in rows["AAA"]["vote_detail"]))
    check("a vote that opened our record and a missing vote are dropped", rows["BBB"]["votes"] == ["B"]
          and len(rows["BBB"]["dropped"]) == 2 and rows["BBB"]["status"] == "incomplete")
    tv.collect()
    check("collecting twice keeps one row per seat", len(tv.read_ledger()) == 2)
    tv.build(wk)
    check("a second build keeps finished votes and queues the missing and the rejected one",
          script().count('"dir"') == 2 and os.path.exists(os.path.join(ja[0]["dir"], "output", "record.json")))
    tv._dump(os.path.join(wk, "AAA", "step1_debate", "attachments", "inputs__AAA.json"), {"prior_record": {"verdict": "A"}})
    os.remove(tv.JOBS)
    check("an earlier answer in the pack stops the build", stops(lambda: tv.build(wk)))

print("\nALL PASS" if not fails else f"\n{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
