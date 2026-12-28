"""Three-vote check on the value seats (Bruno, 2026-12-25). PAPER ONLY.

Question: does the published grade of a seat we hold still stand when our own debate is run again
WITHOUT its earlier answer? Every value seat is debated three times from the week's blind export
(no prior verdict, wash-out level, second opinion, dossier or exit block) at one pinned price. The
three votes, their majority and the middle fair value are logged NEXT TO the published grade and
scored against later prices. Nothing here writes a record, seat, weight, grade or site file, and no
pipeline step reads the ledger.

  python backend/gemini_confirm/three_votes.py build      packs + workflow for the exported week
  (run the printed workflow with the Workflow tool)
  python backend/gemini_confirm/three_votes.py collect    check, audit and log the votes
  python backend/gemini_confirm/three_votes.py score      later returns + week-to-week stability

`build` is safe to repeat: a finished vote at the same price is kept, only missing ones are queued.
"""
import argparse
import copy
import datetime
import glob
import json
import os
import re
import shutil
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)
REPO = os.path.dirname(BACKEND)
ROOT = os.path.join(BACKEND, "_opus_debate")
for _p in (HERE, BACKEND, ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

VOTES = 3
PACKS = os.path.join(REPO, "_packs")                       # git-ignored; away from every record we keep
JOBS = os.path.join(ROOT, "_three_votes_jobs.json")
WORKFLOW = os.path.join(ROOT, "_three_votes_workflow.js")
LEDGER = os.path.join(ROOT, "_three_votes_ledger.jsonl")
ARCHIVE = os.path.join(ROOT, "_blind_repeat")
OUR_BOOK = os.path.join(REPO, "frontend", "public", "speculair_value_apex.json")
TRANSCRIPTS = os.path.join(os.path.expanduser("~"), ".claude", "projects")
MARK = "=== ORIGINAL PRODUCTION PROMPT"
PRICE_TOL = 0.005
MOVE_PCT = 10.0                                            # "a number moved" (same 10% as the flip-flop rule)
HORIZONS = (28, 56)
MIN_WEEKS, MIN_NAMES = 8, 15                               # below this, score says "too early"

RUN_NOTES = """=== RUN NOTES (read first; they win over the prompt below) ===
- Your folder is {folder}. Every path below is relative to it. The production paths map as:
{maps}
- Save the dossier to output/dossier.md and the record to output/record.json (valid JSON, exact step-7 schema). Any working file also goes in output/, never in a shared temporary or scratchpad folder.
- VALUATION DATE is {as_of}. Use live_price = {price} {currency} as the live quote. Ignore any price, news or filing dated after {as_of}.
- Work ONLY from this folder plus primary sources (FMP MCP tools, WebSearch, WebFetch, Quartr). Do NOT open, list or search any other local folder, repository file, git history or memory file, and do not use any remark about this company or about held positions that appears in project instructions or memory: form the view from the evidence only. Do not spawn other agents.
- No earlier view of this company is supplied. Steps 1c and 1d do not apply when their block is null.
"""


def _load(path, default=None):
    try:
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return default


def _dump(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _num(x):
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def _val(rec):
    v = rec.get("valuation") if isinstance(rec, dict) else None
    return v if isinstance(v, dict) else {}


def _record_price(rec):
    v = _val(rec)
    return (_num(v.get("live_price")) or _num(rec.get("live_price")),
            v.get("price_currency") or rec.get("price_currency"))


# ---------------------------------------------------------------- votes

def vote_problem(rec, job):
    """Why a finished vote cannot count (None = usable)."""
    if not isinstance(rec, dict):
        return "no readable record"
    if str(rec.get("symbol") or "").upper() != job["symbol"].upper():
        return f"record is for {rec.get('symbol')}"
    px, cur = _record_price(rec)
    fv = _num(_val(rec).get("base_fv_px"))
    if not px or abs(px / job["price"] - 1) > PRICE_TOL:
        return f"used price {px}, not {job['price']}"
    if cur and job.get("currency") and str(cur) != str(job["currency"]):
        return f"used currency {cur}, not {job['currency']}"
    if not fv or not 0.2 < fv / px < 5:
        return f"fair value {fv} is missing or implausible"
    if str(rec.get("verdict") or "")[:1].upper() not in ("A", "B", "C"):
        return "no grade"
    return None


def vote_of(rec, quadrant):
    """One usable record -> a typed vote. The letter goes through the pipeline's own derive_grade, so
    a vote and a published grade follow one rule. Works on a copy."""
    import _post_common as pc
    r = copy.deepcopy(rec)
    agent = str(r.get("verdict") or "")[:1].upper()
    pc.derive_grade(r, quadrant=quadrant)
    v = _val(r)
    return {"grade": str(r.get("verdict") or "")[:1].upper(), "grade_agent": agent,
            "business_case": r.get("thesis_state"), "entry": r.get("entry_mode"),
            "fair_value": _num(v.get("base_fv_px")), "bear": _num(v.get("bear_px")),
            "value_conviction": _num(r.get("value_conviction"))}


def summarise(job, published, votes, dropped=()):
    """The ledger row for one seat. `votes` = usable typed votes; a majority needs two equal letters."""
    px = job["price"]
    pf = _num(_val(published).get("base_fv_px"))
    letters = [v["grade"] for v in votes]
    top = max(set(letters), key=letters.count) if letters else None
    majority = top if top and letters.count(top) >= 2 else None
    fvs = [v["fair_value"] for v in votes]
    mid = statistics.median(fvs) if len(fvs) >= 2 else None
    pub = str(published.get("verdict") or "")[:1].upper() or None
    status = ("incomplete" if len(votes) < 2 or not pub else "no majority" if not majority else
              "stands" if majority == pub else "lower" if majority > pub else "higher")
    return {"week": job["week"], "as_of": job["as_of"], "symbol": job["symbol"], "price": px,
            "currency": job.get("currency"), "published_grade": pub, "published_fair_value": pf,
            "published_discount_pct": round((pf / px - 1) * 100, 1) if pf else None,
            "votes": letters, "majority": majority, "unanimous": len(votes) == VOTES and len(set(letters)) == 1,
            "status": status, "middle_fair_value": mid,
            "blind_discount_pct": round((mid / px - 1) * 100, 1) if mid else None,
            "fair_value_spread_pct": round((max(fvs) / min(fvs) - 1) * 100, 1) if len(fvs) >= 2 else None,
            "vote_detail": votes, "dropped": list(dropped)}


def read_ledger(path=None):
    path = path or LEDGER
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def write_rows(rows, path=None):
    """One row per week and symbol; a repeated collect replaces that week. Unreadable ledger = stop."""
    path = path or LEDGER
    weeks = {r["week"] for r in rows}
    keep = [r for r in read_ledger(path) if r["week"] not in weeks] + rows
    keep.sort(key=lambda r: (r["week"], r["symbol"]))
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for r in keep:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(tmp, path)
    return keep


# ---------------------------------------------------------------- build

def make_pack(src, dst, job):
    """Copy one name's blind step1_debate folder and put the run notes in front of the prompt."""
    import export_week
    shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(os.path.join(src, "step1_debate"), os.path.join(dst, "step1_debate"))
    os.makedirs(os.path.join(dst, "output"))
    p = os.path.join(dst, "step1_debate", "PROMPT.md")
    with open(p, encoding="utf-8") as f:
        text = f.read()
    if MARK not in text:
        raise SystemExit(f"STOP: {job['symbol']} export has no production prompt marker")
    j = text.index(MARK)
    maps = "\n".join(line for line in text[:j].split("\n") if "->" in line)
    with open(p, "w", encoding="utf-8") as f:
        f.write(RUN_NOTES.format(folder=os.path.abspath(dst).replace("\\", "/"), maps=maps, as_of=job["as_of"],
                                 price=job["price"], currency=job.get("currency") or "") + text[j:])
    leaks = export_week.leak_scan(os.path.join(dst, "step1_debate", "attachments"))
    if leaks:
        shutil.rmtree(dst, ignore_errors=True)
        raise SystemExit(f"LEAK in the blind pack for {job['symbol']} - build stopped: {leaks}")


def workflow_js(jobs):
    """ASCII-only script. Vote 1 of every seat comes first, so an interrupted run still covers the book."""
    rows = [{"n": j["n"], "dir": os.path.abspath(j["dir"]).replace("\\", "/")} for j in jobs]
    return ("export const meta = {\n  name: 'independent-debates',\n"
            "  description: 'Independent debates from self-contained folders (paper record only)',\n"
            "  phases: [{ title: 'Debate', model: 'opus' }],\n}\n"
            "const JOBS = " + json.dumps(rows, ensure_ascii=True) + "\n"
            "phase('Debate')\n"
            "await parallel(JOBS.map(j => () => agent(\n"
            "  'Read ' + j.dir + '/step1_debate/PROMPT.md in full and carry it out exactly, obeying its RUN NOTES "
            "section (which files you may read, the valuation date and price, where to save). Write output/dossier.md "
            "and output/record.json in ' + j.dir + '. When both are saved and record.json parses as valid JSON, "
            "reply exactly: DONE',\n"
            "  { label: 'debate:' + j.n, phase: 'Debate', agentType: 'general-purpose', model: 'opus' })))\n"
            "return 'DONE'\n")


def build(week_dir):
    import blind_book
    import _post_common as pc
    week = blind_book.week_label(week_dir)
    book = _load(OUR_BOOK, {}) or {}
    gen = str(book.get("generated_at") or "")[:10]
    seats = [p["symbol"] for p in book.get("apex_basket") or []]
    if not seats:
        raise SystemExit("STOP three-vote: the published value book has no seats")
    ready, missing = [], []
    for sym in sorted(seats):
        src = os.path.join(week_dir, sym)
        rec = _load(os.path.join(src, "step2_skeptic", "claude_record.json"))
        px, cur = _record_price(rec) if isinstance(rec, dict) else (None, None)
        if not (px and os.path.isdir(os.path.join(src, "step1_debate"))):
            missing.append(sym)
            continue
        as_of = str((_load(os.path.join(src, "pick.json"), {}) or {}).get("exported_at") or gen)[:10]
        ready.append((sym, src, px, cur, as_of))
    if missing:
        print(f"WARN three-vote: no export folder or price for {missing} - not voted on")
    # the week folder must belong to the run that published this book
    day = datetime.date.fromisoformat
    stale = [r for r in ready if not gen or abs((day(r[4]) - day(gen)).days) > 3]
    if stale or not ready:
        raise SystemExit(f"STOP three-vote: export {week} is not from the run that published the value book "
                         f"({gen or 'no date'}). Run export_week.py first.")
    old = _load(JOBS, {}) or {}
    old_jobs = {j["n"]: j for j in old.get("jobs", [])} if old.get("week") == week else {}
    jobs, todo, n = [], [], 0
    for vote in range(1, VOTES + 1):
        for sym, src, px, cur, as_of in ready:
            n += 1
            job = {"n": f"{n:02d}", "vote": vote, "symbol": sym, "week": week, "as_of": as_of, "price": px,
                   "currency": cur, "dir": os.path.join(PACKS, week, f"{n:02d}", sym),
                   "week_dir": os.path.abspath(week_dir)}
            o = old_jobs.get(job["n"])
            if (o and all(o.get(k) == job[k] for k in ("symbol", "as_of", "price"))
                    and vote_problem(_load(os.path.join(job["dir"], "output", "record.json")), job) is None):
                job["built_at"] = o["built_at"]
            else:
                make_pack(src, job["dir"], job)
                job["built_at"] = datetime.datetime.now().isoformat(timespec="seconds")
                todo.append(job)
            jobs.append(job)
    _dump(JOBS, {"week": week, "quadrant": pc.current_quadrant(ROOT), "missing": missing, "jobs": jobs})
    print(f"three-vote {week}: {len(ready)} seat(s) x {VOTES}, {len(jobs) - len(todo)} vote(s) already done, "
          f"{len(todo)} to run")
    if todo:
        with open(WORKFLOW, "w", encoding="ascii", newline="\n") as f:
            f.write(workflow_js(todo))
        print(f"THREE_VOTES_WORKFLOW={WORKFLOW}")
    return jobs


# ---------------------------------------------------------------- audit + collect

FORBIDDEN = re.compile(r"_opus_debate|results_regime|speculair|MEMORY\.md|/memory/|CLAUDE\.md|_blind_repeat|_packs"
                       r"|/" + re.escape(os.path.basename(REPO)) + r"\b|\bgit (log|show|diff|grep)\b", re.I)
FILE_TOOLS = ("Read", "Grep", "Glob", "Bash", "PowerShell", "Write", "Edit")


def access_flags(tool, inp, own):
    """True when a file tool touched anything of ours outside the agent's own folder."""
    if tool not in FILE_TOOLS:
        return False
    if tool in ("Write", "Edit"):
        inp = {"p": (inp or {}).get("file_path")}          # the text it writes may quote anything
    z = json.dumps(inp or {}, ensure_ascii=False).replace("\\\\", "/")
    own = own.replace("\\", "/").rstrip("/")
    for p in (own, re.sub(r"^([A-Za-z]):", lambda m: "/" + m[1].lower(), own)):
        z = re.sub(re.escape(p) + r"(?=[/\\\"'\s;)]|$)", "OWN", z, flags=re.I)
    return bool(FORBIDDEN.search(z))


def audit(jobs, root=None):
    """{n: {"found", "flags", "shared_temp"}} from the agents' own transcripts. A transcript older than
    the job's pack belongs to an earlier attempt and is ignored."""
    out = {j["n"]: {"found": False, "flags": [], "shared_temp": False, "models": []} for j in jobs}
    own = {j["n"]: os.path.abspath(j["dir"]).replace("\\", "/") for j in jobs}
    built = {j["n"]: datetime.datetime.fromisoformat(j["built_at"]).timestamp() for j in jobs}
    want = {p.lower(): n for n, p in own.items()}
    pat = re.compile(r"[A-Za-z]:/[^\"'\s]*?/_packs/[^/\"'\s]+/\d+/[^/\"'\s]+")
    for f in glob.glob(os.path.join(root or TRANSCRIPTS, "*", "*", "subagents", "**", "*.jsonl"), recursive=True):
        try:
            changed = os.path.getmtime(f)
            if changed < min(built.values()):
                continue
            me = None
            with open(f, encoding="utf-8", errors="replace") as fh:
                for i, line in enumerate(fh):
                    if me is None:
                        m = pat.search(line.replace("\\\\", "/"))
                        me = want.get(m[0].lower()) if m else None
                        if me and changed < built[me]:
                            break
                        if me:
                            out[me]["found"] = True
                        elif i > 5:
                            break
                    if me is not None:
                        for m in re.findall(r'"model":\s?"(claude-[^"]+)"', line):
                            if m not in out[me]["models"]:
                                out[me]["models"].append(m)
                    if me is None or '"tool_use"' not in line:
                        continue
                    try:
                        content = (json.loads(line).get("message") or {}).get("content")
                    except Exception:
                        continue
                    for b in content if isinstance(content, list) else []:
                        if not (isinstance(b, dict) and b.get("type") == "tool_use"):
                            continue
                        if access_flags(b.get("name"), b.get("input"), own[me]):
                            out[me]["flags"].append(f"{b['name']} {json.dumps(b.get('input'))[:160]}")
                        elif b.get("name") in FILE_TOOLS and "scratchpad" in json.dumps(b.get("input")).lower():
                            out[me]["shared_temp"] = True
        except OSError:
            continue
    return out


def collect():
    spec = _load(JOBS)
    if not spec or not spec.get("jobs"):
        raise SystemExit("three-vote: nothing built yet")
    jobs, week = spec["jobs"], spec["week"]
    seen = audit(jobs)
    by_sym, unaudited, shared, rejected = {}, [], [], []
    for j in jobs:
        slot = by_sym.setdefault(j["symbol"], {"job": j, "votes": [], "dropped": []})
        out = os.path.join(j["dir"], "output")
        rec = _load(os.path.join(out, "record.json"))
        why, a = vote_problem(rec, j), seen[j["n"]]
        if why is None and a["flags"]:
            why = "opened a file outside its folder: " + a["flags"][0]
            rejected.append(os.path.join(out, "record.json"))
        if why:
            slot["dropped"].append({"vote": j["vote"], "why": why})
            continue
        v = vote_of(rec, spec.get("quadrant"))
        v.update(vote=j["vote"], audited=a["found"], models=a["models"])
        slot["votes"].append(v)
        if not a["found"]:
            unaudited.append(f"{j['n']} {j['symbol']}")
        if a["shared_temp"]:
            shared.append(f"{j['n']} {j['symbol']}")
        keep = os.path.join(ARCHIVE, week, f"{j['n']}_{j['symbol']}")
        os.makedirs(keep, exist_ok=True)
        for name in ("record.json", "dossier.md"):
            if os.path.exists(os.path.join(out, name)):
                shutil.copy2(os.path.join(out, name), os.path.join(keep, name))
    if any(s["votes"] for s in by_sym.values()):
        rows = []
        for sym, s in sorted(by_sym.items()):
            pub = _load(os.path.join(s["job"]["week_dir"], sym, "step2_skeptic", "claude_record.json"), {}) or {}
            rows.append(summarise(s["job"], pub, s["votes"], s["dropped"]))
        write_rows(rows)
        show(rows)
        print(f"  ledger -> {LEDGER}")
    else:
        rows = []
        print("WARN three-vote: no usable vote yet - ledger unchanged")
    for sym, s in sorted(by_sym.items()):
        for d in s["dropped"]:
            print(f"  WARN {sym} vote {d['vote']} not counted: {d['why']}")
    if unaudited:
        print(f"  WARN file-access log not found for {len(unaudited)} vote(s): {unaudited}")
    if shared:
        print(f"  NOTE {len(shared)} vote(s) used a shared temporary folder: {shared}")
    for p in rejected:                                     # so the next build queues that vote again
        os.replace(p, p.replace("record.json", "record.rejected.json"))
    return rows


def show(rows):
    def pct(x):
        return "-" if x is None else f"{x:+.0f}%"
    print(f"three-vote check {rows[0]['week']} (paper only; no seat, grade or weight changes):")
    print("  seat        published  votes  majority       published gap  middle gap  value spread")
    for r in rows:
        print(f"  {r['symbol']:11} {r['published_grade'] or '-':9}  {'/'.join(r['votes']) or '-':5}  "
              f"{(r['majority'] or '-') + ' ' + r['status']:14} {pct(r['published_discount_pct']):>12}  "
              f"{pct(r['blind_discount_pct']):>10}  {pct(r['fair_value_spread_pct']):>12}")


# ---------------------------------------------------------------- score

def stability(rows):
    """Week-to-week letter changes on seats voted in consecutive ledger weeks: how often each side
    changed its mind, and how often with neither price nor its own fair value moved by MOVE_PCT."""
    out = {k: {"pairs": 0, "changed": 0, "no_number": 0} for k in ("published", "majority")}
    weeks = sorted({r["week"] for r in rows})
    idx = {(r["week"], r["symbol"]): r for r in rows}
    for a, b in zip(weeks, weeks[1:]):
        for (w, s), r1 in idx.items():
            r2 = idx.get((b, s)) if w == a else None
            if not r2:
                continue
            for side, g, f in (("published", "published_grade", "published_fair_value"),
                               ("majority", "majority", "middle_fair_value")):
                if not (r1.get(g) and r2.get(g)):
                    continue
                o = out[side]
                o["pairs"] += 1
                if r1[g] != r2[g]:
                    o["changed"] += 1
                    moved = [abs(y / x - 1) * 100 for x, y in ((r1["price"], r2["price"]), (r1.get(f), r2.get(f)))
                             if x and y]
                    o["no_number"] += all(m < MOVE_PCT for m in moved)
    return out


def forward_return(series, as_of, days, today=None):
    """Price return from the last close on or before as_of to the one on or before as_of + days, from
    ONE split-adjusted series. None until the horizon has passed or when either close is >7 days off."""
    d0 = datetime.date.fromisoformat(as_of)
    d1 = d0 + datetime.timedelta(days=days)
    if d1 > (today or datetime.date.today()):
        return None

    def at(d):
        c = [(k, v) for k, v in series.items() if k <= d.isoformat() and v]
        if not c:
            return None
        k, v = max(c)
        return v if (d - datetime.date.fromisoformat(k)).days <= 7 else None
    a, b = at(d0), at(d1)
    return (b / a - 1) * 100 if a and b else None


def outcomes(rows, returns):
    """Seats whose published A the majority confirmed against those it marked lower, each measured
    against the average of all seats voted on that week (so the market's move cancels).
    returns = {(week, symbol): pct}."""
    groups = {"stands": [], "lower": []}
    for w in sorted({r["week"] for r in rows}):
        wk = [(r, returns.get((w, r["symbol"]))) for r in rows if r["week"] == w]
        wk = [(r, x) for r, x in wk if x is not None]
        if len(wk) < 3:
            continue
        mean = sum(x for _, x in wk) / len(wk)
        for r, x in wk:
            if r["published_grade"] == "A" and r["status"] in groups:
                groups[r["status"]].append((w, r["symbol"], x - mean))
    return groups


def _series(sym, start, key):
    import urllib.parse
    import urllib.request
    q = urllib.parse.urlencode({"symbol": sym, "from": start, "apikey": key})
    try:
        with urllib.request.urlopen("https://financialmodelingprep.com/stable/historical-price-eod/full?" + q,
                                    timeout=30) as f:
            return {str(r["date"])[:10]: _num(r.get("close")) for r in json.load(f) if r.get("date")}
    except Exception as e:
        print(f"  price history failed for {sym} ({type(e).__name__})")
        return {}


def score():
    rows = read_ledger()
    if not rows:
        print("three-vote score: no ledger yet")
        return
    n = {s: sum(r["status"] == s for r in rows) for s in ("stands", "lower", "higher", "no majority", "incomplete")}
    print(f"three-vote score (paper only): {len({r['week'] for r in rows})} week(s), {len(rows)} seat-weeks, "
          f"{len({r['symbol'] for r in rows})} companies")
    print("  majority against the published grade: " + ", ".join(f"{k} {v}" for k, v in n.items()))
    st = stability(rows)
    for side, name in (("published", "published grade"), ("majority", "majority vote")):
        s = st[side]
        print(f"  {name}: changed {s['changed']} of {s['pairs']} week-to-week, {s['no_number']} of those with no "
              f"{MOVE_PCT:.0f}% move in price or fair value")
    today = datetime.date.today()
    first = min(datetime.date.fromisoformat(r["as_of"]) for r in rows)
    due = first + datetime.timedelta(days=min(HORIZONS))
    if due > today:
        print(f"  returns: first ones are due {due}")
        return
    from _fmp_key import fmp_key
    key = fmp_key()
    if not key:
        print("  returns: not scored, no FMP key")
        return
    start = (first - datetime.timedelta(days=10)).isoformat()
    hist = {s: _series(s, start, key) for s in sorted({r["symbol"] for r in rows})}

    def cell(v):
        return (f"{sum(x[2] for x in v) / len(v):+.1f} points (n={len(v)}, {len({x[1] for x in v})} companies)"
                if v else "none")
    for h in HORIZONS:
        g = outcomes(rows, {(r["week"], r["symbol"]): forward_return(hist[r["symbol"]], r["as_of"], h) for r in rows})
        used = g["stands"] + g["lower"]
        if not used:
            print(f"  {h} days: nothing to score yet")
            continue
        print(f"  {h} days later, against that week's average seat: published A confirmed {cell(g['stands'])} | "
              f"published A marked lower {cell(g['lower'])}")
        if len({x[0] for x in used}) < MIN_WEEKS or len({x[1] for x in used}) < MIN_NAMES:
            print(f"    too early to judge: needs {MIN_WEEKS} scored weeks and {MIN_NAMES} companies")
    print("  The same seats repeat every week and the windows overlap, so n overstates the evidence. "
          "Price only, no dividends.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("verb", choices=("build", "collect", "score"))
    ap.add_argument("--week-dir")
    a = ap.parse_args()
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    if a.verb == "build":
        import run_agy
        build(os.path.abspath(a.week_dir or run_agy.latest_week_dir()))
    elif a.verb == "collect":
        collect()
    else:
        score()


if __name__ == "__main__":
    main()
