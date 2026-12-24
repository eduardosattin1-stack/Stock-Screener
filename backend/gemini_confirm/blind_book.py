"""Blind-picker test: would the second model, knowing nothing about our book, pick the same value seats?

Added 2026-12-21 (Bruno). After Gemini has valued a week's names blind (gemini/record.json per name),
ONE more agy call is given only Gemini's own records and a neutral value-book rubric - no ledger, no
held seats, none of our records or grades - and picks its own book of about 10. We then compare:
overlap with our value book against what chance would give, the seats only one side picked, and
(later, `score`) how each set performed. Paper only: it never touches a seat, a weight or a grade.

Isolation: the agy call runs with its working folder set to <week>/blind_book/, which holds only
INPUT.json and PROMPT.md, and its permissions allow reading and writing inside that folder only.
Our records sit in sibling folders it is never pointed at.

Known limits (say them whenever the result is quoted):
  - Gemini's records were built from the SAME input bundle we prepared (financial data, transcript),
    so agreement is partly shared inputs, not independent judgement;
  - the pool is the names OUR pipeline chose to debate;
  - our Director carries a ledger (it keeps seats it already holds); this picker starts from cash.
    A held seat it does not pick is therefore weaker evidence than a new seat it does not pick.

usage:
  python backend/gemini_confirm/blind_book.py build   [--week-dir PATH]   # INPUT.json + PROMPT.md (no model call)
  python backend/gemini_confirm/blind_book.py run     [--week-dir PATH]   # one agy call -> gemini_book.json
  python backend/gemini_confirm/blind_book.py compare [--week-dir PATH]   # overlap vs our book -> ledger row
  python backend/gemini_confirm/blind_book.py score                       # forward returns of every past week
  python backend/gemini_confirm/blind_book.py all     [--week-dir PATH]   # build + run + compare
"""
import argparse, datetime, glob, json, math, os, re, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)
REPO = os.path.dirname(BACKEND)
sys.path.insert(0, HERE)
sys.path.insert(0, BACKEND)
sys.path.insert(0, os.path.join(BACKEND, "_opus_debate"))
LEDGER = os.path.join(BACKEND, "_opus_debate", "_blind_book_ledger.jsonl")
INDEX = os.path.join(BACKEND, "_opus_debate", "gemini_export_index.json")
OUR_BOOK = os.path.join(REPO, "frontend", "public", "speculair_value_apex.json")
COUNTRY_CACHE = os.path.join(BACKEND, "_opus_debate", "_company_country.json")
MODEL = "gemini-4-neon-high"
TARGET_SEATS = 10
ENTRY_FLOOR_PCT = 20.0
MIN_NAMES = 30          # below this the pool is too thin for the comparison to mean anything

PROMPT = """# Build a value book from these records

You are the portfolio manager of a long-only value book. `INPUT.json` in this folder holds one row per
stock that YOUR OWN committee valued this week: its fair value, the price, the discount (already computed:
fair value / price - 1), the grade, the state of the business case, when to buy, your skeptic's verdict on
your own record, the sector and whether it is a Hong Kong / China company. Nothing else exists: there is
no prior book, no list of holdings, and no other opinion. You start from cash. Do not open any other file
or folder and do not use the web - the point is what these records alone lead you to.

Rules:
1. Eligible: grade A or B, value conviction 3 or more, discount of at least {floor:.0f}%, the business case
   not broken, and your own skeptic did not refute the record on the thesis, the moat or the catalyst.
   (A skeptic repricing with `skeptic_revised_fv_px` is not a kill: recompute the discount on the revised
   fair value and apply the {floor:.0f}% bar to that.)
2. Pick up to {seats} seats, equal weight. Fewer is fine if fewer truly qualify; do not pad.
3. Limits: at most 3 seats per sector; at most 2 Hong Kong / China companies (`china_hk` true).
4. Prefer, in this order: an intact business case over one in doubt; "buy now" over "wait"; a confirmed
   skeptic verdict over a corrected one; then the deeper discount. A discount above 60% deserves suspicion,
   not preference - say why you trust it if you seat it.
5. Use your judgement where the rules leave room, and say so in the reason.

Write `gemini_book.json` in this folder, valid JSON only:

{{"seats": [{{"symbol": "...", "reason": "one or two plain sentences: why this one"}}],
  "runner_ups": [{{"symbol": "...", "reason": "why it just missed"}}],
  "rejected_notable": [{{"symbol": "...", "reason": "a cheap-looking name you passed on, and why"}}],
  "memo": "five to ten plain sentences: how you chose, what worried you, how concentrated the book is"}}

Then reply with one line: the seat symbols, comma separated.
"""


def latest_week_dir():
    import run_agy
    return run_agy.latest_week_dir()


def week_label(week_dir):
    m = re.search(r"(\d{4}).Week (\d+)$", week_dir.replace("\\", "/"))
    return f"{m.group(1)}-W{int(m.group(2)):02d}" if m else os.path.basename(week_dir)


def _load(path, default=None):
    try:
        # utf-8-sig: Gemini sometimes saves with a byte-order mark. Plain utf-8 then failed silently and a
        # REFUTED review was handed to the picker as "not run" (CURY.L, 2026-W52).
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return default


def _num(x):
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def _china(sym, countries):
    try:
        import _value_safeguards as vs
        return bool(vs.is_china_hk(sym, (countries or {}).get(sym)))
    except Exception:
        return str(sym).upper().endswith((".HK", ".SS", ".SZ"))


def side_rows(week_dir, side):
    """Typed rows from one side's records for a week: side 'gemini' (gemini/record.json) or 'ours'
    (step2_skeptic/claude_record.json - never shown to the picker, used only for the comparison)."""
    rel = ("gemini", "record.json") if side == "gemini" else ("step2_skeptic", "claude_record.json")
    countries = _load(COUNTRY_CACHE, {}) or {}
    out = {}
    for d in sorted(glob.glob(os.path.join(week_dir, "*", *rel))):
        sym = os.path.basename(os.path.dirname(os.path.dirname(d)))
        rec = _load(d)
        val = rec.get("valuation") if isinstance(rec, dict) and isinstance(rec.get("valuation"), dict) else {}
        fv, px = _num(val.get("base_fv_px")), _num(val.get("live_price"))
        if not (fv and px and fv > 0 and px > 0 and 0.2 < fv / px < 5):
            continue
        out[sym] = {"symbol": sym, "sector": rec.get("sector"), "price": px, "fair_value": fv,
                    "discount_pct": round((fv / px - 1) * 100, 1), "grade": rec.get("verdict"),
                    "business_case": rec.get("thesis_state"), "value_conviction": rec.get("value_conviction"),
                    "china_hk": _china(sym, countries)}
    return out


def eligible(r):
    """The mechanical bar, identical for both sides: grade A or B, value conviction 3+, discount at
    least the entry floor, business case not broken."""
    return (r.get("grade") in ("A", "B") and (_num(r.get("value_conviction")) or 0) >= 3
            and r["discount_pct"] >= ENTRY_FLOOR_PCT and str(r.get("business_case") or "").upper() != "BROKEN")


def mechanical_book(rows, seats=TARGET_SEATS, held=(), max_new=None):
    """Deterministic book from one side's rows: eligible names, deepest discount first (today's value
    rule), at most 3 per sector and 2 Hong Kong / China companies. `held` seats are kept first (they
    count toward the limits); `max_new` caps additions. No correlation cap (needs price history)."""
    book = [s for s in held if s in rows]
    sec, cn = {}, 0
    for s in book:
        sec[rows[s].get("sector")] = sec.get(rows[s].get("sector"), 0) + 1
        cn += bool(rows[s].get("china_hk"))
    added = 0
    for r in sorted((r for r in rows.values() if eligible(r) and r["symbol"] not in book),
                    key=lambda r: -r["discount_pct"]):
        if len(book) >= seats or (max_new is not None and added >= max_new):
            break
        if sec.get(r.get("sector"), 0) >= 3 or (r.get("china_hk") and cn >= 2):
            continue
        book.append(r["symbol"])
        sec[r.get("sector")] = sec.get(r.get("sector"), 0) + 1
        cn += bool(r.get("china_hk"))
        added += 1
    return book


def _chance(k, pool, ours, drawn):
    exp = drawn * ours / pool if pool else float("nan")
    return round(exp, 2), round(_hyper_p_at_least(k, pool, ours, drawn), 4) if pool else float("nan")


def mechanical_compare(week_dir):
    """Stateless, apples to apples: the SAME mechanical rule applied from cash to Gemini's records and
    to ours, on the names both sides valued. Returns a dict for the ledger row."""
    g, o = side_rows(week_dir, "gemini"), side_rows(week_dir, "ours")
    common = sorted(set(g) & set(o))
    g = {s: g[s] for s in common}
    o = {s: o[s] for s in common}
    gb, ob = mechanical_book(g), mechanical_book(o)
    both = sorted(set(gb) & set(ob))
    elig_either = {s for s in common if eligible(g[s]) or eligible(o[s])}
    full = _chance(len(both), len(common), len(ob), len(gb))
    narrow = _chance(len(both), len(elig_either), len(ob), len(gb)) if elig_either else (float("nan"), float("nan"))
    return {"names_valued_by_both": len(common), "eligible_gemini": sum(eligible(r) for r in g.values()),
            "eligible_ours": sum(eligible(r) for r in o.values()), "eligible_either": len(elig_either),
            "gemini_book": gb, "our_book": ob, "both": both,
            "only_ours": sorted(set(ob) - set(gb)), "only_gemini": sorted(set(gb) - set(ob)),
            "overlap": len(both), "chance_full_pool": {"expected": full[0], "p_at_least": full[1]},
            "chance_eligible_pool": {"expected": narrow[0], "p_at_least": narrow[1]},
            "entry_px": {s: g[s]["price"] for s in sorted(set(gb) | set(ob))}}


def build(week_dir):
    """Write blind_book/INPUT.json (Gemini's own records only) and PROMPT.md. Returns the rows."""
    countries = _load(COUNTRY_CACHE, {}) or {}
    rows, skipped = [], []
    for d in sorted(glob.glob(os.path.join(week_dir, "*", "gemini", "record.json"))):
        sym = os.path.basename(os.path.dirname(os.path.dirname(d)))
        rec = _load(d)
        if not isinstance(rec, dict):
            skipped.append((sym, "unreadable record"))
            continue
        val = rec.get("valuation") if isinstance(rec.get("valuation"), dict) else {}
        fv, px = _num(val.get("base_fv_px")), _num(val.get("live_price"))
        if not (fv and px and fv > 0 and px > 0 and 0.2 < fv / px < 5):
            skipped.append((sym, "no usable fair value / price"))
            continue
        sk_f = os.path.join(os.path.dirname(d), "skeptic_on_gemini.json")
        sk = _load(sk_f)
        if not isinstance(sk, dict):
            if os.path.exists(sk_f):
                print(f"  WARN: {sym} has a review file that cannot be read - passed on as unreadable, not as 'not run'")
            sk = {"verdict": "unreadable"} if os.path.exists(sk_f) else {}
        rows.append({
            "symbol": sym,
            "company": ((_load(os.path.join(week_dir, sym, "pick.json"), {}) or {}).get("listing") or {}).get("company"),
            "sector": rec.get("sector"),
            "currency": val.get("price_currency") or rec.get("price_currency"),
            "price": px, "fair_value": fv, "adverse_case_price": _num(val.get("bear_px")),
            "discount_pct": round((fv / px - 1) * 100, 1),
            "grade": rec.get("verdict"), "business_case": rec.get("thesis_state"),
            "when_to_buy": rec.get("entry_mode"), "wait_for": rec.get("entry_event") or rec.get("entry_level_px"),
            "value_conviction": rec.get("value_conviction"), "value_conviction_blocker": rec.get("value_conviction_blocker"),
            "moat": rec.get("moat"), "moat_trend": rec.get("moat_trend"),
            "skeptic_verdict": sk.get("verdict") or "not run", "skeptic_scope": sk.get("kill_scope"),
            "skeptic_revised_fv_px": _num(sk.get("revised_fv_px")),
            "china_hk": _china(sym, countries),
            "conclusion": str(rec.get("moderator_conclusion") or "")[:600],
        })
    out = os.path.join(week_dir, "blind_book")
    os.makedirs(out, exist_ok=True)
    json.dump({"week": week_label(week_dir), "rows": rows}, open(os.path.join(out, "INPUT.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    open(os.path.join(out, "PROMPT.md"), "w", encoding="utf-8").write(PROMPT.format(floor=ENTRY_FLOOR_PCT, seats=TARGET_SEATS))
    leak_check(out)
    print(f"blind-book build {week_label(week_dir)}: {len(rows)} name(s) -> {out} | skipped {len(skipped)} {skipped[:6]}")
    return rows


def leak_check(folder):
    """The blind folder must not mention our model, our books or what we hold."""
    txt = open(os.path.join(folder, "INPUT.json"), encoding="utf-8").read() + open(os.path.join(folder, "PROMPT.md"), encoding="utf-8").read()
    # whole words only: "CapEx" is not "apex"
    bad = [w for w in ("claude", "apex", "held seat", "our record", "first model", "speculair", "opus")
           if re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", txt.lower())]
    if bad:
        raise SystemExit(f"LEAK in the blind-book folder: {bad} - not handing it to the model")


def run(week_dir, model=MODEL, timeout="45m"):
    out = os.path.join(week_dir, "blind_book")
    if not os.path.exists(os.path.join(out, "INPUT.json")):
        build(week_dir)
    n = len((_load(os.path.join(out, "INPUT.json"), {}) or {}).get("rows") or [])
    if n < MIN_NAMES:
        print(f"blind-book run skipped: only {n} valued name(s) (< {MIN_NAMES}) - the pool is too thin")
        return None
    book_f = os.path.join(out, "gemini_book.json")
    if os.path.exists(book_f):
        os.replace(book_f, book_f + ".prev")
    wd = os.path.abspath(out)
    sf = tempfile.NamedTemporaryFile("w", suffix="_agy_blind.json", delete=False, encoding="utf-8")
    json.dump({"permissions": {"allow": ["read_file(" + wd + "\\*)", "write_file(" + wd + "\\*)"]}}, sf)
    sf.close()
    prompt = ("Read PROMPT.md in this folder in full and carry it out using only INPUT.json in this folder. "
              "Write gemini_book.json here. Do not read anything outside this folder and do not use the web.")
    try:
        r = subprocess.run(["agy", "--model", model, "--mode", "auto", "--settings", sf.name, "--print-timeout", timeout,
                            "--output-format", "json", "-p", prompt], cwd=wd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        open(os.path.join(out, "run_stdout.json"), "w", encoding="utf-8").write(r.stdout or "")
        if r.stderr:
            open(os.path.join(out, "run_stderr.txt"), "w", encoding="utf-8").write(r.stderr)
    finally:
        try:
            os.remove(sf.name)
        except OSError:
            pass
    book = _load(book_f)
    if not (isinstance(book, dict) and isinstance(book.get("seats"), list)):
        print(f"blind-book run: no usable gemini_book.json ({(r.stderr or r.stdout or '')[-200:].strip()})")
        return None
    book["model"] = model
    book["picked_at"] = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    json.dump(book, open(book_f, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"blind-book run {week_label(week_dir)}: {len(book['seats'])} seat(s) {[s.get('symbol') for s in book['seats']]}")
    return book


def _hyper_p_at_least(k, pool, ours, drawn):
    """P(overlap >= k) when `drawn` names are picked at random from `pool`, of which `ours` are our seats."""
    def c(n, r):
        return math.comb(n, r) if 0 <= r <= n else 0
    tot = c(pool, drawn)
    return sum(c(ours, i) * c(pool - ours, drawn - i) for i in range(k, min(ours, drawn) + 1)) / tot if tot else float("nan")


def our_seats(week_dir):
    """Our value seats: the published book now, and the seats recorded when this week was exported."""
    pub = _load(OUR_BOOK, {}) or {}
    now = [p.get("symbol") for p in (pub.get("apex") or pub.get("apex_basket") or []) if isinstance(p, dict) and p.get("symbol")]
    idx = ((_load(INDEX, {}) or {}).get(week_label(week_dir)) or {}).get("books") or {}
    at_export = sorted(s for s, b in idx.items() if "value" in (b or []))
    return at_export or now, now


def compare(week_dir, append=True):
    out = os.path.join(week_dir, "blind_book")
    inp = (_load(os.path.join(out, "INPUT.json"), {}) or {}).get("rows") or []
    book = _load(os.path.join(out, "gemini_book.json"))
    if not inp:
        print("blind-book compare: nothing to compare (run `build` first)")
        return None
    agent_ran = isinstance(book, dict) and isinstance(book.get("seats"), list)
    if not agent_ran:
        book = {"seats": [], "model": None, "memo": ""}
        print("blind-book compare: no agent book for this week - mechanical track only")
    by = {r["symbol"]: r for r in inp}
    pool = set(by)
    theirs = [s.get("symbol") for s in book.get("seats", []) if isinstance(s, dict) and s.get("symbol") in pool]
    ours_all, ours_now = our_seats(week_dir)
    ours = [s for s in ours_all if s in pool]
    elig = [r["symbol"] for r in inp if eligible(r)]
    both = sorted(set(theirs) & set(ours))
    n_pool = len(set(elig) | set(ours) | set(theirs))          # the names either side could have seated
    expect = len(theirs) * len(ours) / n_pool if n_pool else float("nan")
    p = _hyper_p_at_least(len(both), n_pool, len(ours), len(theirs)) if n_pool else float("nan")
    mech = mechanical_compare(week_dir)
    full_exp = round(len(theirs) * len(ours) / len(pool), 2) if pool else None
    row = {"week": week_label(week_dir), "compared_at": datetime.datetime.now().strftime("%Y-%m-%d"),
           "agent_ran": agent_ran, "mechanical": mech, "overlap_expected_full_pool": full_exp,
           "model": book.get("model"), "pool": len(pool), "eligible_by_rule": len(elig),
           "our_seats": ours, "our_seats_not_in_pool": sorted(set(ours_all) - pool),
           "gemini_seats": theirs, "both": both, "only_ours": sorted(set(ours) - set(theirs)),
           "only_gemini": sorted(set(theirs) - set(ours)), "overlap": len(both),
           "overlap_expected_by_chance": round(expect, 2), "p_overlap_at_least_this_by_chance": round(p, 4),
           "entry_px": {s: by[s]["price"] for s in sorted(set(theirs) | set(ours))},
           "gemini_discount_pct": {s: by[s]["discount_pct"] for s in sorted(set(theirs) | set(ours))},
           "gemini_view_of_our_seats": {s: {"grade": by[s].get("grade"), "business_case": by[s].get("business_case"),
                                              "skeptic": by[s].get("skeptic_verdict"), "discount_pct": by[s]["discount_pct"],
                                              "eligible_by_rule": s in elig} for s in ours},
           "memo": str(book.get("memo") or "")[:1500]}
    m = mech
    print(f"blind book {row['week']} - MECHANICAL track (same rule on both sides, from cash, {m['names_valued_by_both']} names valued by both):")
    print(f"  Gemini's records -> {m['gemini_book']}")
    print(f"  our records      -> {m['our_book']}")
    print(f"  in both: {m['overlap']} {m['both']} | chance, drawing from all {m['names_valued_by_both']} names: "
          f"{m['chance_full_pool']['expected']} expected | drawing from the {m['eligible_either']} eligible names: "
          f"{m['chance_eligible_pool']['expected']} expected (chance of {m['overlap']}+: "
          f"{(m['chance_eligible_pool']['p_at_least'] or 0) * 100:.1f}%)")
    print(f"  only ours: {m['only_ours']} | only Gemini: {m['only_gemini']}")
    if not agent_ran:
        _save_row(out, row, append)
        return row
    print(f"blind book {row['week']} - AGENT track ({row['model']}): pool {row['pool']} names, {row['eligible_by_rule']} eligible by the rule")
    print(f"  our value seats in the pool ({len(ours)}): {ours}")
    print(f"  Gemini's blind book   ({len(theirs)}): {theirs}")
    print(f"  in both ({len(both)}): {both} | by chance you would expect {row['overlap_expected_by_chance']} "
          f"(chance of {len(both)} or more: {p * 100:.1f}%)")
    print(f"  only ours: {row['only_ours']}")
    print(f"  only Gemini: {row['only_gemini']}")
    for s in row["only_ours"]:
        v = row["gemini_view_of_our_seats"][s]
        print(f"    {s}: Gemini has it at grade {v['grade']}, business case {v['business_case']}, skeptic {v['skeptic']}, "
              f"discount {v['discount_pct']:+.0f}%" + ("" if v["eligible_by_rule"] else " - not eligible under the rule"))
    _save_row(out, row, append)
    return row


def _save_row(out, row, append=True):
    os.makedirs(out, exist_ok=True)
    json.dump(row, open(os.path.join(out, "COMPARISON.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    if append:
        rows = [json.loads(l) for l in open(LEDGER, encoding="utf-8")] if os.path.exists(LEDGER) else []
        rows = sorted([r for r in rows if r.get("week") != row["week"]] + [row], key=lambda r: r["week"])
        with open(LEDGER, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        print(f"  ledger: {len(rows)} week(s) -> {LEDGER}")


SHADOW = os.path.join(BACKEND, "_opus_debate", "_blind_book_shadow.json")
TRIM_DISCOUNT_PCT = (1 / 0.85 - 1) * 100      # price at 85% of fair value = 17.6% discount left


def shadow():
    """Two paper books carried week to week under the SAME mechanical rule - one built only from
    Gemini's records, one only from ours - so holding-period inertia is the same on both sides.
    Each seeds from cash on the first exported week that has Gemini records, then every later week:
    sell a seat that side now grades C, calls broken, or sees at its trim line; keep the rest (a seat
    not valued that week is kept); add at most 2 from that side's ranking, to 10 seats. Rebuilt from
    scratch on every call, so it is always consistent with the week folders on disk. Paper only."""
    import run_agy
    weeks = sorted((d for d in glob.glob(os.path.join(run_agy.SPECULAIR, "*", "Week *"))
                    if glob.glob(os.path.join(d, "*", "gemini", "record.json"))),
                   key=lambda d: week_label(d))
    state = {"gemini": {}, "ours": {}}
    log = {"gemini": [], "ours": []}
    hist = []
    for wd in weeks:
        g, o = side_rows(wd, "gemini"), side_rows(wd, "ours")
        common = set(g) & set(o)
        if len(common) < MIN_NAMES:
            continue
        wk = week_label(wd)
        for side, rows in (("gemini", {s: g[s] for s in common}), ("ours", {s: o[s] for s in common})):
            book = state[side]
            for s in list(book):
                r = rows.get(s)
                if r and (r.get("grade") == "C" or str(r.get("business_case") or "").upper() == "BROKEN"
                          or r["discount_pct"] <= TRIM_DISCOUNT_PCT):
                    why = "trim line" if r["discount_pct"] <= TRIM_DISCOUNT_PCT else "graded C / broken"
                    log[side].append({"symbol": s, "entry_week": book[s]["week"], "entry_px": book[s]["px"],
                                      "exit_week": wk, "exit_px": g[s]["price"], "why": why,
                                      "return_pct": round((g[s]["price"] / book[s]["px"] - 1) * 100, 1)})
                    del book[s]
            absent = sum(1 for s in book if s not in rows)          # kept, but not valued this week
            new = mechanical_book(rows, seats=TARGET_SEATS - absent, held=list(book),
                                  max_new=None if not book and not log[side] else 2)
            for s in new:
                if s not in book:
                    book[s] = {"week": wk, "px": g[s]["price"]}          # both sides marked on Gemini's price
        hist.append({"week": wk, "gemini": sorted(state["gemini"]), "ours": sorted(state["ours"]),
                     "both": sorted(set(state["gemini"]) & set(state["ours"]))})
    out = {"built_at": datetime.datetime.now().strftime("%Y-%m-%d"), "weeks": hist,
           "open": state, "closed": log}
    json.dump(out, open(SHADOW, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"blind-book shadow: {len(hist)} week(s) -> {SHADOW}")
    for h in hist:
        print(f"  {h['week']}: Gemini-records book {len(h['gemini'])} seats, our-records book {len(h['ours'])} seats, "
              f"{len(h['both'])} in both {h['both']}")
    return out


def score():
    """Forward return of each side's seats since the week's entry prices (same listing, so units cancel)."""
    if not os.path.exists(LEDGER):
        print("blind-book score: no ledger yet")
        return
    import urllib.request
    from _fmp_key import fmp_key
    key = fmp_key()
    rows = [json.loads(l) for l in open(LEDGER, encoding="utf-8")]
    syms = sorted({s for r in rows for s in r.get("entry_px", {})})
    px = {}
    for i in range(0, len(syms), 40):
        try:
            d = json.load(urllib.request.urlopen(
                "https://financialmodelingprep.com/stable/batch-quote?symbols=" + ",".join(syms[i:i + 40]) + "&apikey=" + key, timeout=30))
            px.update({q["symbol"]: q.get("price") for q in d if q.get("symbol")})
        except Exception as e:
            print(f"  quote fetch failed for a chunk ({type(e).__name__})")

    def ret(names, entry):
        v = [(px[s] / entry[s] - 1) * 100 for s in names if _num(px.get(s)) and _num(entry.get(s))]
        return (round(sum(v) / len(v), 1), len(v)) if v else (None, 0)
    print("blind-book score (equal-weight return since each week's entry prices; small samples):")
    print("  week      | both           | only ours      | only Gemini    | our book | Gemini's book")
    for r in rows:
        e = r.get("entry_px", {})
        cells = [ret(r.get(k, []), e) for k in ("both", "only_ours", "only_gemini", "our_seats", "gemini_seats")]
        print("  " + r["week"] + "  | " + " | ".join(
            (f"{c[0]:+5.1f}% (n={c[1]})" if c[0] is not None else "   -   (n=0)").ljust(14) for c in cells))
    print("  only-ours vs only-Gemini is the informative pair: it is where the two models disagreed.")
    print("  MECHANICAL track (same rule, both sides, from cash each week):")
    print("  week      | both           | only ours      | only Gemini")
    for r in rows:
        m = r.get("mechanical") or {}
        e = m.get("entry_px", {})
        cells = [ret(m.get(k, []), e) for k in ("both", "only_ours", "only_gemini")]
        print("  " + r["week"] + "  | " + " | ".join(
            (f"{c[0]:+5.1f}% (n={c[1]})" if c[0] is not None else "   -   (n=0)").ljust(14) for c in cells))
    sh = _load(SHADOW)
    if isinstance(sh, dict):
        need = sorted({s for side in ("gemini", "ours") for s in sh["open"][side]} - set(px))
        for i in range(0, len(need), 40):
            try:
                d = json.load(urllib.request.urlopen(
                    "https://financialmodelingprep.com/stable/batch-quote?symbols=" + ",".join(need[i:i + 40]) + "&apikey=" + key, timeout=30))
                px.update({q["symbol"]: q.get("price") for q in d if q.get("symbol")})
            except Exception:
                pass
        print("  CARRIED paper books (same mechanical rule, each side's own records, since " + (sh["weeks"][0]["week"] if sh["weeks"] else "-") + "):")
        for side, name in (("gemini", "built from Gemini's records"), ("ours", "built from our records")):
            op = [(px[s] / v["px"] - 1) * 100 for s, v in sh["open"][side].items() if _num(px.get(s))]
            cl = [c["return_pct"] for c in sh["closed"][side]]
            allr = op + cl
            print(f"    {name}: {len(op)} open, {len(cl)} closed, average return per seat "
                  + (f"{sum(allr) / len(allr):+.1f}%" if allr else "-"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("verb", choices=("build", "run", "compare", "shadow", "score", "all"))
    ap.add_argument("--week-dir")
    ap.add_argument("--model", default=MODEL)
    a = ap.parse_args()
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    if a.verb == "score":
        return score()
    if a.verb == "shadow":
        return shadow()
    wd = os.path.abspath(a.week_dir or latest_week_dir())
    if a.verb in ("build", "all"):
        build(wd)
    if a.verb in ("run", "all"):
        if run(wd, model=a.model) is None and a.verb == "all":
            return
    if a.verb in ("compare", "all"):
        compare(wd)
        shadow()


if __name__ == "__main__":
    main()
