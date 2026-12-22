"""Two rules the value Director is told to follow, now checked by code (2026-12-21, Bruno).

Both lived only in the Director's prompt for the real-money value book:

1. NUMERIC GATE. The arithmetic / price check (`numeric_gate` on each grade-input row) demotes a gated
   seat in the regime book, but in the value book the Director merely saw the flag.
2. FLIP-FLOP RULE (value rubric rule 2, 2026-12-14). A name dropped or added within 56 days may move
   back only when a number moved. "No override" - but nothing checked it.

What this layer does, and deliberately does NOT do:
  - It only ever stops a PURCHASE. A new seat that is gated, or a re-add inside 56 days with no number
    behind it, is moved to the front of the runner-ups with a dated memo correction (the same contract
    as the fresh-view gate).
  - It never sells and never puts money back. A HELD seat that is gated, or a seat dropped inside
    56 days of its purchase with no number behind the drop, is FLAGGED (printed FAIL-LOUD, stamped in
    the memo and on the book) and left exactly as the Director wrote it. Re-seating or selling a
    held name on the real-money book is Bruno's call.
  - Missing data never tightens anything: an unknown gate, a missing price or a missing fair value
    counts as "cannot check", not as a failure.
Pure functions; the caller passes the book, the grade-input rows and the tracker. Idempotent.
Test: backend/tests/test_value_safeguards.py
"""
from datetime import datetime as _dt

FLIP_FLOP_D = 56            # days - value rubric rule 2
PRICE_MOVE_PCT = 10.0       # re-add: the price is at least this far below the exit price
FV_MOVE_PCT = 10.0          # either way: the fair value moved at least this much
GATED = ("REJECT", "EXCLUDE")


def _today(today=None):
    return today or _dt.now().strftime("%Y-%m-%d")


def _days(a, b):
    try:
        return (_dt.strptime(str(b)[:10], "%Y-%m-%d") - _dt.strptime(str(a)[:10], "%Y-%m-%d")).days
    except Exception:
        return None


def _num(x):
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def _is_new(p, held):
    return p.get("symbol") not in held and str(p.get("decision") or "").upper() in ("ADD", "RE-ADD", "")


def _fair_value(row):
    """Fair value implied by a grade-input row (price and discount computed by code), else None."""
    if not isinstance(row, dict):
        return None
    px, mos = _num(row.get("price")), _num(row.get("sop_mos_pct"))
    if px and px > 0 and mos is not None:
        return px * (1.0 + mos / 100.0)
    return _num(row.get("sop_fair_value"))


def _prepend_memo(apx, note, memo_keys, marker):
    for mk in memo_keys:
        if isinstance(apx.get(mk), str) and apx[mk]:
            if marker not in apx[mk]:
                apx[mk] = note + apx[mk]
            return


def _demote(apx, demoted):
    dsyms = {d["symbol"] for d in demoted}
    apx["apex_basket"] = [p for p in apx.get("apex_basket", []) or [] if p.get("symbol") not in dsyms]
    apx["runner_ups"] = demoted + [r for r in (apx.get("runner_ups") or [])
                                   if (r.get("symbol") if isinstance(r, dict) else r) not in dsyms]


def numeric_gate_check(apx, rows_by_sym, held, today=None, memo_keys=("value_memo",)):
    """A NEW seat whose record failed the arithmetic / price check goes to the runner-ups; a HELD seat
    that failed it is flagged and left alone. Returns (demoted symbols, flagged held symbols)."""
    held = set(held or ())
    demoted, flagged = [], []
    for p in list(apx.get("apex_basket", []) or []):
        sym = p.get("symbol")
        row = (rows_by_sym or {}).get(sym) or {}
        gate = str(row.get("numeric_gate") or "").upper()
        if not gate.startswith(GATED):
            continue
        why = ", ".join(str(x) for x in (row.get("numeric_gate_reasons") or [])[:3]) or gate
        if _is_new(p, held):
            p["numeric_gate_demoted"] = True
            p["seat_status"] = "NOT SEATED - the record failed the arithmetic / price check"
            p["numeric_gate_note"] = why
            demoted.append(p)
        else:
            p["numeric_gate_flag"] = why
            flagged.append(sym)
    day = _today(today)
    if demoted:
        _demote(apx, demoted)
        _prepend_memo(apx, (
            f"[POST-LAYER CORRECTION - {day}] New seat(s) moved to runner-ups because the record behind them "
            "failed the arithmetic / price check: "
            + ", ".join(f"{d['symbol']} ({d['numeric_gate_note']})" for d in demoted)
            + ". Any sentence below that describes one of them as added or seated is superseded - the "
            "apex_basket field above is the book.\n\n"), memo_keys, "failed the arithmetic / price check")
        apx["numeric_gate_demoted"] = sorted(d["symbol"] for d in demoted)
        print(f"WARN numeric-gate (value): {apx['numeric_gate_demoted']} moved to runner-ups - new seat(s) "
              "on a record that failed the arithmetic / price check")
    if flagged:
        apx["numeric_gate_flagged_held"] = sorted(flagged)
        print(f"FAIL-LOUD numeric-gate (value): HELD seat(s) {sorted(flagged)} rest on a record that failed "
              "the arithmetic / price check - left in the book; Bruno decides")
    if not demoted and not flagged:
        print("numeric-gate (value): every seat rests on a record that passed the arithmetic / price check")
    return [d["symbol"] for d in demoted], flagged


CHINA_HK_MAX_SEATS = 2      # Bruno, 2026-12-21: at most 2 Hong Kong / China seats; applies to NEW seats only
CHINA_SUFFIXES = (".HK", ".SS", ".SZ")
CHINA_COUNTRIES = ("CN", "HK", "MO")
# economic China exposure the profile country misses (PDD's profile says Ireland)
CHINA_BY_NAME = ("PDD",)


def is_china_hk(symbol, country=None):
    """True when the COMPANY is a Hong Kong / mainland China exposure: a .HK / .SS / .SZ listing, a
    profile country of CN / HK / MO (this is what catches US-listed names such as DDL), or a name on
    the short override list. An unknown country on another listing is False (never tightens)."""
    s = str(symbol or "").upper()
    if s.endswith(CHINA_SUFFIXES) or s in CHINA_BY_NAME:
        return True
    return str(country or "").strip().upper() in CHINA_COUNTRIES


def china_hk_limit_check(apx, held, country_of=None, limit=CHINA_HK_MAX_SEATS, today=None,
                         memo_keys=("value_memo",)):
    """Hard seat limit on Hong Kong / China exposure, counted by company, for NEW seats only.

    Why a seat count: the book is equal-weighted, so the Director's unit cap (1.5 units) moves no
    weight - three seats sized 0.5 units "met" it and were 33% of the real-money book (2026-12-21).
    Held seats are never touched, even above the limit (grandfathered). A new Hong Kong / China seat
    is allowed only while the Hong Kong / China seats still in the book AFTER this run's exits number
    fewer than `limit`; so trimming one of three held seats does not open a slot. Overflow goes to
    the runner-ups with a dated memo correction. country_of: callable(symbol) -> ISO country or None.
    Returns (demoted symbols, Hong Kong / China seats left in the book)."""
    held = set(held or ())
    country_of = country_of or (lambda sym: None)
    china = lambda p: is_china_hk(p.get("symbol"), country_of(p.get("symbol")))   # noqa: E731
    seats = list(apx.get("apex_basket", []) or [])
    count = sum(1 for p in seats if p.get("symbol") in held and china(p))
    kept_new, demoted = [], []
    for p in seats:
        if p.get("symbol") in held or not china(p):
            continue
        if count < limit:
            count += 1
            kept_new.append(p["symbol"])
        else:
            p["china_hk_limit_demoted"] = True
            p["seat_status"] = f"NOT SEATED - the book already holds {count} Hong Kong / China seat(s) (limit {limit})"
            demoted.append(p)
    day = _today(today)
    if demoted:
        _demote(apx, demoted)
        _prepend_memo(apx, (
            f"[POST-LAYER CORRECTION - {day}] New seat(s) moved to runner-ups under the Hong Kong / China seat "
            f"limit (at most {limit} seats, counted by company; held seats are not affected): "
            + ", ".join(d["symbol"] for d in demoted)
            + f". The book holds {count} such seat(s). Any sentence below that describes one of them as added "
            "or seated is superseded - the apex_basket field above is the book.\n\n"),
            memo_keys, "under the Hong Kong / China seat limit")
        apx["china_hk_limit_demoted"] = sorted(d["symbol"] for d in demoted)
        print(f"WARN China/HK limit (value): {apx['china_hk_limit_demoted']} moved to runner-ups - the book "
              f"already holds {count} Hong Kong / China seat(s), limit {limit} for new seats")
    names = [p["symbol"] for p in apx.get("apex_basket", []) or [] if china(p)]
    apx["china_hk_seats"] = names
    if not demoted:
        over = f" (above the limit of {limit}: held seats are grandfathered, no new one may be added)" \
            if len(names) > limit else ""
        print(f"China/HK limit (value): {len(names)} seat(s) {names}{over}")
    return [d["symbol"] for d in demoted], names


def _drop_number(sym, row, skeptic_verdict, fv_then):
    """The number that allows dropping a seat bought less than 56 days ago, or None."""
    row = row or {}
    if row.get("exit_breach"):
        return "it closed at or below the exit price set at purchase"
    if row.get("trim_line_hit"):
        return "at its trim line"
    if str(row.get("thesis_state") or "").upper() == "BROKEN":
        return "the business case is graded broken"
    if str(row.get("numeric_gate") or "").upper().startswith(GATED):
        return "the record failed the arithmetic / price check"
    if str(row.get("forensic_gate") or "").upper() == "EXCLUDE":
        return "the forensic check excludes it"
    if str(row.get("funded_solvency") or "").lower() == "weak":
        return "funded leverage is graded weak"
    if str(skeptic_verdict or "").upper() == "REFUTED":
        return "the skeptic refuted it"
    fv_now = _fair_value(row)
    if fv_now and fv_then and abs(fv_now / fv_then - 1.0) * 100.0 >= FV_MOVE_PCT:
        return f"fair value moved {(fv_now / fv_then - 1.0) * 100.0:+.0f}% since it was bought"
    return None


def flip_flop_check(apx, rows_by_sym, tracker, prior_book=None, skeptic=None, fv_at=None,
                    today=None, memo_keys=("value_memo",)):
    """Value rubric rule 2.

    RE-ADD: a new seat that was sold less than FLIP_FLOP_D days ago needs a number: the price is at
    least PRICE_MOVE_PCT below the exit price, or the fair value is at least FV_MOVE_PCT away from the
    one at the exit. Without it the seat goes to the runner-ups.
    DROP: a seat bought less than FLIP_FLOP_D days ago that the Director left out needs a number too
    (trim line, broken thesis, a gate, weak funded leverage, a skeptic refutation, fair value moved
    10%). Without it the drop is FLAGGED - never reversed here.

    tracker: the value tracking file ({positions: {sym: {entry_date, entry_price}}, closed: [...]}).
    prior_book: symbols seated before this run (default: tracker positions).
    skeptic: {sym: verdict}; fv_at: callable(sym, date) -> fair value on or before that date, or None.
    Returns (demoted re-adds, flagged drops)."""
    day = _today(today)
    tracker = tracker or {}
    positions = tracker.get("positions") or {}
    held = set(prior_book) if prior_book is not None else set(positions)
    last_exit = {}
    for c in tracker.get("closed") or []:
        s = c.get("symbol")
        if s and (s not in last_exit or str(c.get("exit_date") or "") > str(last_exit[s].get("exit_date") or "")):
            last_exit[s] = c
    fv_at = fv_at or (lambda sym, date: None)
    demoted = []
    for p in list(apx.get("apex_basket", []) or []):
        sym = p.get("symbol")
        if sym in held or sym not in last_exit:
            continue
        c = last_exit[sym]
        age = _days(c.get("exit_date"), day)
        if age is None or age >= FLIP_FLOP_D:
            continue
        row = (rows_by_sym or {}).get(sym) or {}
        px, exit_px = _num(row.get("price")), _num(c.get("exit_price"))
        fv_now, fv_then = _fair_value(row), fv_at(sym, c.get("exit_date"))
        number = None
        if px and exit_px and px <= exit_px * (1.0 - PRICE_MOVE_PCT / 100.0):
            number = f"the price is {(1.0 - px / exit_px) * 100.0:.0f}% below the exit price"
        elif fv_now and fv_then and abs(fv_now / fv_then - 1.0) * 100.0 >= FV_MOVE_PCT:
            number = f"fair value moved {(fv_now / fv_then - 1.0) * 100.0:+.0f}% since the exit"
        if number:
            p["flip_flop_number"] = number
            continue
        if not (px and exit_px):
            p["flip_flop_unchecked"] = "no price or exit price to compare"      # cannot check: never tightens
            continue
        p["flip_flop_demoted"] = True
        p["seat_status"] = "NOT SEATED - sold less than 56 days ago and no number has moved"
        p["flip_flop_note"] = (f"sold {age} days ago at {exit_px:g}, now {px:g} "
                               f"({(px / exit_px - 1.0) * 100.0:+.1f}%)")
        demoted.append(p)
    flagged = []
    seated = {p.get("symbol") for p in apx.get("apex_basket", []) or []}
    for sym in sorted(held - seated):
        pos = positions.get(sym) or {}
        age = _days(pos.get("entry_date"), day)
        if age is None or age >= FLIP_FLOP_D:
            continue
        number = _drop_number(sym, (rows_by_sym or {}).get(sym), (skeptic or {}).get(sym),
                              fv_at(sym, pos.get("entry_date")))
        if number is None:
            flagged.append({"symbol": sym, "held_days": age})
    if demoted:
        _demote(apx, demoted)
        _prepend_memo(apx, (
            f"[POST-LAYER CORRECTION - {day}] Re-add(s) moved to runner-ups under the flip-flop rule (a name "
            f"sold less than {FLIP_FLOP_D} days ago may come back only when a number moved): "
            + ", ".join(f"{d['symbol']} ({d['flip_flop_note']})" for d in demoted)
            + ". Any sentence below that describes one of them as added or seated is superseded - the "
            "apex_basket field above is the book.\n\n"), memo_keys, "under the flip-flop rule")
        apx["flip_flop_demoted"] = sorted(d["symbol"] for d in demoted)
        print(f"WARN flip-flop (value): {apx['flip_flop_demoted']} moved to runner-ups - sold less than "
              f"{FLIP_FLOP_D} days ago and no number has moved")
    if flagged:
        apx["flip_flop_flagged_drops"] = flagged
        _prepend_memo(apx, (
            f"[POST-LAYER FLAG - {day}] Dropped less than {FLIP_FLOP_D} days after purchase with no number "
            "behind the drop that this layer can verify: "
            + ", ".join(f"{f['symbol']} (held {f['held_days']} days)" for f in flagged)
            + ". The drop stands as written; the flip-flop rule asks for a number on the decision line.\n\n"),
            memo_keys, "with no number behind the drop")
        print(f"FAIL-LOUD flip-flop (value): {[f['symbol'] for f in flagged]} dropped inside {FLIP_FLOP_D} days "
              "of purchase with no verifiable number - the drop stands; Bruno decides")
    if not demoted and not flagged:
        print(f"flip-flop (value): no add or drop inside {FLIP_FLOP_D} days without a number")
    return [d["symbol"] for d in demoted], [f["symbol"] for f in flagged]
