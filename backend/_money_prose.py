"""One prose money parser for the whole pipeline (2026-12-21).

Reads ONE per-share price out of a fair-value sentence written by a debate agent, e.g.
  '$78-88 (base case ~$82)'                                   -> 82
  '4,888p per share'                                          -> 4888
  'About RMB 8.5 per share, equal to roughly HK$10.0 (range HK$9.5-10.5)'  with .HK -> 10.0
  'HK$21.90 per share, against a live price of HK$15.11'      -> 21.9
  'KRW 140,000'                                               -> 140000

Why it exists: there were three near-identical copies (_numeric_core.parse_money_prose,
weekly_opus_refresh._val_money, publish_to_frontend.target_px). The first two split '4,000p' into
4 and 0 and returned the "midpoint" 2, averaged a fair value with the live price quoted in the same
sentence, and took the first number whatever its currency. Measured 2026-12-21 against typed
base_fv_px: within 5% on 90% of US rows but only 63% of non-US rows.

Rules, in order:
  1. thousands separators are removed ('140,000' -> 140000);
  2. everything after a comparison anchor ('against a live price', 'vs', 'above the' ...) is ignored;
  3. percentages, multiples (8.5x), years and totals in millions / billions are not prices;
  4. with an expected currency (or a ticker to imply one) the numbers written IN that currency win;
     pounds are turned into pence for a pence-quoted London line; if every number carries a
     DIFFERENT explicit currency the answer is None (a wrong-currency fair value is worse than none);
  5. among what is left: the number tagged 'base' wins, then the one followed by 'per share', then
     the first; two numbers joined by an explicit range connector ('-', 'to', 'between .. and ..')
     give their midpoint.
Typed valuation.base_fv_px always beats this parser: callers must try the typed number first.
"""
import re

# currency words -> ISO-style code ("GBp" = pence). Longest alternatives first in the regex below.
_PREFIX = {
    "HK$": "HKD", "HKD": "HKD", "US$": "USD", "USD": "USD", "C$": "CAD", "CA$": "CAD", "CAD": "CAD",
    "A$": "AUD", "AU$": "AUD", "AUD": "AUD", "S$": "SGD", "SGD": "SGD", "R$": "BRL", "BRL": "BRL",
    "NT$": "TWD", "MX$": "MXN", "MXN": "MXN",
    "RMB": "CNY", "CNY": "CNY", "CNH": "CNY", "YUAN": "CNY",
    "KRW": "KRW", "WON": "KRW", "JPY": "JPY", "YEN": "JPY",
    "EUR": "EUR", "GBP": "GBP", "GBX": "GBp", "GBPENCE": "GBp",
    "CHF": "CHF", "SEK": "SEK", "NOK": "NOK", "DKK": "DKK", "PLN": "PLN", "ISK": "ISK", "INR": "INR",
    "ZAR": "ZAR",
    "$": "$", "£": "GBP", "€": "EUR", "¥": "JPY", "₩": "KRW",
}
_SUFFIX = {
    "p": "GBp", "pence": "GBp", "gbx": "GBp", "won": "KRW", "yen": "JPY", "yuan": "CNY", "rmb": "CNY",
    "euros": "EUR", "euro": "EUR", "eur": "EUR", "usd": "USD", "hkd": "HKD", "krw": "KRW", "jpy": "JPY",
    "sek": "SEK", "nok": "NOK", "dkk": "DKK", "chf": "CHF", "pln": "PLN", "cad": "CAD", "aud": "AUD",
    "dollars": "$", "dollar": "$", "kr": "KR", "zloty": "PLN", "francs": "CHF", "kronor": "SEK", "kroner": "KR",
}
_DOLLAR = ("USD", "CAD", "AUD", "HKD", "SGD", "TWD", "MXN", "BRL")
_KRONA = ("SEK", "NOK", "DKK", "ISK")

_PFX_RE = "|".join(sorted((re.escape(k) for k in _PREFIX), key=len, reverse=True))
_SFX_RE = "|".join(sorted((re.escape(k) for k in _SUFFIX), key=len, reverse=True))
_TOKEN = re.compile(
    r"(?P<pfx>(?<![A-Za-z])(?:" + _PFX_RE + r"))?\s?[~\u2248]?\s?"
    r"(?P<num>\d+(?:\.\d+)?)"
    r"(?P<tail>\s?(?:%|x\b|times\b|bn\b|billion\b|m\b|mn\b|million\b|trillion\b|tn\b|k\b|bps\b|bp\b))?"
    r"(?:\s?(?:(?:danish|swedish|norwegian|swiss|korean|japanese|chinese|polish|hong kong|us)\s)?"
    r"(?P<sfx>(?:" + _SFX_RE + r"))\b)?",
    re.I)
_ANCHOR = re.compile(
    r"\b(?:against|versus|vs\.?|compared (?:with|to)|relative to|above the|below the|over the|"
    r"under the|from the|current price|live price|last close|today'?s price|market price|"
    r"share price of|trading at|trades at|closing price|closed at)\b", re.I)
_RANGE_JOIN = re.compile(r"^\s*(?:-|–|—|to|and)\s*$", re.I)
_PER_SHARE = re.compile(r"^\s*(?:per|a|/)\s*(?:[a-z]+\s)?(?:share|sh\b|ads|adr)", re.I)
_BASE_BEFORE = re.compile(r"base(?:[\s-]*case)?(?:\s+(?:fair\s+)?value)?[\s:~=(]*"
                          r"(?:(?:of|is|at|about|around|roughly|approximately|approx\.?|near)\s*)*[~\s]*$", re.I)


def _norm_ccy(code):
    if not code:
        return None
    s = str(code).strip()
    if s in ("GBp", "GBX", "GBx", "gbx", "GBPENCE"):
        return "GBp"
    return s.upper()


def _matches(tok_ccy, want):
    """How well a token's currency fits the wanted one: 2 exact, 1 compatible/untagged, 0 foreign."""
    if tok_ccy is None:
        return 1
    if tok_ccy == want:
        return 2
    if tok_ccy == "$":
        return 2 if want == "USD" else (1 if want in _DOLLAR else 0)
    if tok_ccy == "KR":
        return 2 if want in _KRONA else 0
    if want == "GBp" and tok_ccy == "GBP":
        return 2                      # pounds on a pence line: scaled x100 by the caller
    if want == "GBP" and tok_ccy == "GBp":
        return 2                      # pence on a pounds line: scaled /100
    return 0


_EARN_BEFORE = re.compile(r"\b(?:eps|dps|earnings per share|dividend(?:s)? per share|dividend of)\b[^0-9.;]{0,14}$", re.I)
_EARN_AFTER = re.compile(r"^\s?(?:(?:per|a)\s+share\s+)?(?:of|in)\s+(?:[a-z-]+\s+){0,4}"
                         r"(?:earnings|eps|dividends?|free cash flow|cash flow|net cash|excess cash|cash|profit|book value)\b", re.I)


def _tokens(txt, stem=None):
    out = []
    for m in _TOKEN.finditer(txt):
        if m.group("tail"):
            continue                                   # 21%, 8.5x, $8,337M: not a per-share price
        pfx = m.group("pfx")
        sfx = m.group("sfx")
        ccy = None
        if pfx:
            ccy = _PREFIX.get(pfx.upper(), _PREFIX.get(pfx))
        if sfx:
            s_ccy = _SUFFIX.get(sfx.lower())
            # '£12.50p' never happens; a suffix refines an untagged number, and 'p' after a number wins
            if ccy is None or s_ccy == "GBp":
                ccy = s_ccy
        try:
            val = float(m.group("num"))
        except ValueError:
            continue
        if ccy is None and val == int(val) and 1900 <= val <= 2100:
            continue                                   # a year
        if stem and ccy is None and m.group("num") == stem:
            continue                                   # the stock's own code ('81810' in '(81810.HK)')
        before = txt[max(0, m.start() - 18):m.start()].lower()
        after = txt[m.end():m.end() + 14]
        if _EARN_BEFORE.search(txt[max(0, m.start() - 34):m.start()]) or _EARN_AFTER.match(txt[m.end():m.end() + 70]):
            continue                                   # 'EPS ~CHF 10', '$4.08 of clean trailing earnings power'
        if re.search(r"\b(?:q[1-4]|fy|h[12])\s?$", before) or re.search(r"^\s?(?:%|percent)", after):
            continue
        if re.search(r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s?$", before) \
                or re.match(r"\s?(?:january|february|march|april|may|june|july|august|september|october|"
                            r"november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\b", after, re.I):
            continue                                   # a day of the month
        out.append({"v": val, "ccy": ccy, "s": m.start(), "e": m.end(),
                    "base": bool(_BASE_BEFORE.search(re.sub(r"(?:" + _PFX_RE + r")\s?$", "", txt[max(0, m.start() - 40):m.start()], flags=re.I))), "per_share": bool(_PER_SHARE.match(after))})
    # '$12-13' / '9.5-10.5 HKD': both ends of an explicit range share the one currency that was written
    for i in range(len(out) - 1):
        a, b = out[i], out[i + 1]
        if (a["ccy"] is None) != (b["ccy"] is None):
            gap = re.sub(r"(?:" + _PFX_RE + r")\s?$", "", txt[a["e"]:b["s"]], flags=re.I)
            if _RANGE_JOIN.match(gap):
                a["ccy"] = b["ccy"] = a["ccy"] or b["ccy"]
    return out


def parse_money_prose(s, expected_currency=None, symbol=None):
    """One per-share price from a fair-value sentence, or None. See the module docstring.
    expected_currency: the listing's quote currency ('GBp' for a pence line); symbol: used to imply it
    when the currency is not given ('.HK' -> HKD). With neither, the parse is currency-blind."""
    if s is None:
        return None
    if isinstance(s, (int, float)) and not isinstance(s, bool):
        return float(s) if s > 0 else None
    txt = str(s)
    if not txt.strip():
        return None
    txt = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", txt)             # 140,000 -> 140000
    want = _norm_ccy(expected_currency)
    if want is None and symbol:
        try:
            import _numeric_core as _nc
            want = _norm_ccy(_nc.implied_currency(str(symbol).upper()))   # bare US ticker -> USD
        except Exception:
            want = None
    cut = _ANCHOR.search(txt)
    head = txt[:cut.start()] if cut and cut.start() > 0 else txt
    stem = None
    if symbol:
        _m = re.match(r"^(\d{4,6})\.", str(symbol))
        stem = _m.group(1) if _m else None
    toks = _tokens(head, stem)
    if not toks and head is not txt:
        toks = _tokens(txt, stem)                                       # the anchor came first: use it all
        head = txt
    if not toks:
        return None
    # '$32 per share (base case; range $30 to $35)': the number BEFORE '(base case' is the base figure
    for t in ([] if any(x["base"] for x in toks) else toks):
        if re.match(r"\s*(?:per share|a share)?\s*\(?\s*base\b", head[t["e"]:t["e"] + 24], re.I):
            t["base"] = True

    scale = {}
    if want:
        fit = [(_matches(t["ccy"], want), t) for t in toks]
        best = max(f for f, _ in fit)
        if best == 0:
            return None                                           # every number is in another currency
        toks = [t for f, t in fit if f == best]
        for t in toks:
            if want == "GBp" and t["ccy"] == "GBP":
                scale[id(t)] = 100.0
            elif want == "GBP" and t["ccy"] == "GBp":
                scale[id(t)] = 0.01

    def val(t):
        return t["v"] * scale.get(id(t), 1.0)

    def with_range(i):
        """toks[i], or the midpoint when it opens an explicit 'lo - hi' range."""
        t = toks[i]
        if i + 1 < len(toks):
            n = toks[i + 1]
            gap = head[t["e"]:n["s"]]
            gap = re.sub(r"(?:" + _PFX_RE + r")\s?$", "", gap, flags=re.I)
            if _RANGE_JOIN.match(gap) and val(t) < val(n) <= val(t) * 3:
                return round((val(t) + val(n)) / 2.0, 4)
        return val(t)

    for i, t in enumerate(toks):
        if t["base"]:
            return val(t)
    for i, t in enumerate(toks):
        # 'CHF 64. Published NAV of CHF 71.00 a share ...': a later sentence is commentary, not the answer
        if t["per_share"] and (i == 0 or ". " not in head[toks[0]["e"]:t["s"]]):
            return with_range(i) if not (i > 0 and _RANGE_JOIN.match(
                re.sub(r"(?:" + _PFX_RE + r")\s?$", "", head[toks[i - 1]["e"]:t["s"]], flags=re.I))) \
                else round((val(toks[i - 1]) + val(t)) / 2.0, 4)
    v = with_range(0)
    return v if v and v > 0 else None
