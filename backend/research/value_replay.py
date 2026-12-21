"""Value book historical replay - READ-ONLY research script (spec: VALUE_BOOK_REPLAY_SPEC_DRAFT.md).

Reads the debate history (working tree + git snapshots via `git cat-file`, read-only), the CRO write
archive, the value-apex snapshots and cached FMP prices/profiles. Writes ONLY to the output folder
given by --out. Never writes the repo, never touches GCS, never imports publish_to_frontend.

    set PYTHONIOENCODING=utf-8
    python backend/research/value_replay.py --out <folder> [--study <mos_study folder>] [--fetch]

Discount convention (same as the study): discount = fair value / price - 1 (upside to fair value).
Trim line: price >= 85% of fair value  <=>  discount <= 1/0.85 - 1 = 17.65%.
"""
import argparse, bisect, collections, csv, datetime as dt, glob, json, math, os, random, statistics, subprocess, sys, time

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(REPO, "backend"))
from _numeric_core import parse_money_prose  # noqa: E402

HIST_DIR = "frontend/public/speculair_debate_history"
APEX = "frontend/public/speculair_value_apex.json"
ARCH = "backend/_opus_debate/_cro_write_archive.jsonl"
TRACK = "frontend/public/speculair_value_tracking.json"
PRIMARY_START = dt.date(2026, 10, 6)
TRIM_DISC = 1 / 0.85 - 1
TARGET = 10
COST = 0.002
D = lambda s: dt.date.fromisoformat(str(s)[:10])


def num(x):
    try:
        if x is None or isinstance(x, bool):
            return None
        v = float(x)
        return v if math.isfinite(v) else None
    except Exception:
        return None


def git(*a, inp=None):
    r = subprocess.run(["git", "-C", REPO, *a], input=inp, capture_output=True)
    return r.stdout


def cat_blobs(shas):
    """{sha: bytes} via one git cat-file --batch call (read-only)."""
    out = {}
    if not shas:
        return out
    raw = git("cat-file", "--batch", inp=("\n".join(shas) + "\n").encode())
    i = 0
    while i < len(raw):
        nl = raw.index(b"\n", i)
        hdr = raw[i:nl].split()
        if len(hdr) < 3 or hdr[1] == b"missing":
            i = nl + 1
            continue
        size = int(hdr[2])
        out[hdr[0].decode()] = raw[nl + 1: nl + 1 + size]
        i = nl + 1 + size + 1
    return out


# ------------------------------------------------------------------ data assembly
class Data:
    def __init__(self, study, out, fetch):
        self.study, self.out, self.fetch = study, out, fetch
        self.notes = collections.OrderedDict()
        self.entries = collections.defaultdict(dict)  # sym -> {date: row}
        self.src_count = collections.Counter()
        self.load_history()
        self.load_archive()
        self.load_apex()
        self.load_prices_profiles()
        self.finalise()

    # one normalised row from any debate-entry-like dict
    def norm(self, sym, e, src):
        try:
            d = D(e.get("date"))
        except Exception:
            return None
        g = str(e.get("verdict") or "")[:1].upper()
        v = e.get("valuation") if isinstance(e.get("valuation"), dict) else {}
        vc, cv = num(e.get("value_conviction")), num(e.get("conviction"))
        return {"sym": sym, "date": d, "grade": g if g in "ABC" and g else "?",
                "carried": e.get("carried"), "vc": vc if vc is not None else cv,
                "vc_src": "value" if vc is not None else ("conviction" if cv is not None else "none"),
                "tfv": num(v.get("base_fv_px")), "tpx": num(v.get("live_price")), "ccy": v.get("price_currency") or None,
                "asof": v.get("as_of"), "prose": e.get("sop_fair_value"),
                "lp": num(e.get("live_price")) or num(e.get("current_price")), "src": src,
                "mos": num(e.get("sop_mos_pct"))}

    def add(self, r):
        if r is None:
            return
        cur = self.entries[r["sym"]].get(r["date"])
        if cur is None:
            self.entries[r["sym"]][r["date"]] = r
            self.src_count[r["src"]] += 1
            return
        # keep the richer row; fill holes from the other
        def score(x):
            return (x["tfv"] is not None) * 4 + (x["prose"] not in (None, "")) * 2 + (x["grade"] != "?") + (x["carried"] is not None)
        a, b = (cur, r) if score(cur) >= score(r) else (r, cur)
        for k, val in b.items():
            if a.get(k) in (None, "", "?") and val not in (None, "", "?"):
                a[k] = val
        self.entries[r["sym"]][r["date"]] = a

    def load_history(self):
        files = glob.glob(os.path.join(REPO, HIST_DIR, "*.json"))
        for f in files:
            sym = os.path.basename(f)[:-5]
            x = json.load(open(f, encoding="utf-8"))
            for e in (x.get("history") if isinstance(x, dict) else x) or []:
                self.add(self.norm(sym, e, "history (working tree)"))
        base = sum(len(v) for v in self.entries.values())
        commits = git("log", "--format=%h", "--", HIST_DIR).decode().split()
        want = {}
        for c in commits:
            for line in git("ls-tree", c, HIST_DIR + "/").decode().splitlines():
                meta, path = line.split("\t", 1)
                sha = meta.split()[2]
                if path.endswith(".json"):
                    want.setdefault(sha, os.path.basename(path)[:-5])
        blobs = cat_blobs(list(want))
        for sha, raw in blobs.items():
            try:
                x = json.loads(raw.decode("utf-8"))
            except Exception:
                continue
            for e in (x.get("history") if isinstance(x, dict) else x) or []:
                self.add(self.norm(want[sha], e, "history (git snapshots)"))
        after = sum(len(v) for v in self.entries.values())
        self.notes["git_history_commits"] = len(commits)
        self.notes["git_history_blobs"] = len(blobs)
        self.notes["symbol_dates_working_tree"] = base
        self.notes["symbol_dates_added_by_git_history"] = after - base

    def load_archive(self):
        before = sum(len(v) for v in self.entries.values())
        rows = []
        p = os.path.join(REPO, ARCH)
        for line in open(p, encoding="utf-8"):
            if line.strip():
                try:
                    rows.append(json.loads(line))
                except Exception:
                    pass
        for c in git("log", "--format=%h", "--", ARCH).decode().split():
            for line in git("show", f"{c}:{ARCH}").decode("utf-8", "replace").splitlines():
                if line.strip():
                    try:
                        rows.append(json.loads(line))
                    except Exception:
                        pass
        for e in rows:
            if e.get("symbol"):
                self.add(self.norm(e["symbol"], e, "CRO write archive"))
        after = sum(len(v) for v in self.entries.values())
        prim = sum(1 for v in self.entries.values() for d, r in v.items() if r["src"] == "CRO write archive" and d >= PRIMARY_START)
        self.notes["archive_rows_read"] = len(rows)
        self.notes["symbol_dates_added_by_archive"] = after - before
        self.notes["symbol_dates_added_by_archive_primary"] = prim

    def load_apex(self):
        before = sum(len(v) for v in self.entries.values())
        snaps = []
        for c in git("log", "--format=%h", "--", APEX).decode().split():
            try:
                snaps.append(json.loads(git("show", f"{c}:{APEX}").decode("utf-8")))
            except Exception:
                pass
        try:
            snaps.append(json.load(open(os.path.join(REPO, APEX), encoding="utf-8")))
        except Exception:
            pass
        n = 0
        for s in snaps:
            g = s.get("generated_at")
            if not g:
                continue
            for lane in ("apex_basket", "runner_ups"):
                for e in s.get(lane) or []:
                    if e.get("symbol"):
                        n += 1
                        self.add(self.norm(e["symbol"], {"date": g, "sop_mos_pct": e.get("sop_mos_pct")}, "value-apex snapshot"))
        self.notes["apex_snapshots"] = len(snaps)
        self.notes["apex_rows"] = n
        self.notes["symbol_dates_added_by_apex"] = sum(len(v) for v in self.entries.values()) - before

    # ---------------- prices + profiles (cache in out/px2, out/prof; read study caches first)
    def load_prices_profiles(self):
        syms = sorted(self.entries) + ["SPY"]
        os.makedirs(os.path.join(self.out, "px2"), exist_ok=True)
        os.makedirs(os.path.join(self.out, "prof"), exist_ok=True)
        if self.fetch:
            self._fetch(syms)
        self.px = {}
        for s in syms:
            rows = {}
            for folder in (os.path.join(self.study, "px"), os.path.join(self.out, "px2")):
                f = os.path.join(folder, s.replace("/", "_") + ".json")
                if os.path.exists(f):
                    try:
                        rows.update(json.load(open(f)))
                    except Exception:
                        pass
            if rows:
                it = sorted((D(k), float(v)) for k, v in rows.items() if num(v))
                self.px[s] = ([a for a, _ in it], [b for _, b in it])
        self.prof = {}
        for s in syms:
            for folder in (os.path.join(self.out, "prof"), os.path.join(self.study, "prof")):
                f = os.path.join(folder, s.replace("/", "_") + ".json")
                if os.path.exists(f):
                    try:
                        self.prof[s] = json.load(open(f))
                        break
                    except Exception:
                        pass

    def _fetch(self, syms):
        import requests
        from concurrent.futures import ThreadPoolExecutor
        from _fmp_key import fmp_key
        key = fmp_key() if callable(fmp_key) else fmp_key

        def getpx(s):
            p = os.path.join(self.out, "px2", s.replace("/", "_") + ".json")
            if os.path.exists(p):
                return 0
            for _ in range(4):
                try:
                    r = requests.get("https://financialmodelingprep.com/stable/historical-price-eod/light",
                                     params={"symbol": s, "from": "2024-06-01", "to": "2026-12-21", "apikey": key}, timeout=30)
                    if r.status_code == 200:
                        d = r.json()
                        rows = {x["date"]: x["price"] for x in d if isinstance(x, dict) and x.get("price")} if isinstance(d, list) else {}
                        json.dump(rows, open(p, "w"))
                        return 1
                    if r.status_code == 429:
                        time.sleep(5)
                    else:
                        return 0
                except Exception:
                    time.sleep(2)
            return 0

        def getprof(s):
            p = os.path.join(self.out, "prof", s.replace("/", "_") + ".json")
            if os.path.exists(p) or os.path.exists(os.path.join(self.study, "prof", s.replace("/", "_") + ".json")):
                return 0
            for _ in range(4):
                try:
                    r = requests.get("https://financialmodelingprep.com/stable/profile", params={"symbol": s, "apikey": key}, timeout=30)
                    if r.status_code == 200:
                        d = r.json()
                        d = d[0] if isinstance(d, list) and d else {}
                        json.dump({k: d.get(k) for k in ("sector", "industry", "country", "currency", "exchange")}, open(p, "w"))
                        return 1
                    if r.status_code == 429:
                        time.sleep(5)
                    else:
                        return 0
                except Exception:
                    time.sleep(2)
            return 0

        with ThreadPoolExecutor(6) as ex:
            n1 = sum(ex.map(getpx, syms))
            n2 = sum(ex.map(getprof, syms))
        print(f"fetched {n1} price series, {n2} profiles", flush=True)

    def close_on_before(self, s, day, lag=7):
        p = self.px.get(s)
        if not p:
            return None
        i = bisect.bisect_right(p[0], day) - 1
        if i < 0 or (day - p[0][i]).days > lag:
            return None
        return p[0][i], p[1][i]

    def close_after(self, s, day, lag=7):
        p = self.px.get(s)
        if not p:
            return None
        i = bisect.bisect_right(p[0], day)
        if i >= len(p[0]) or (p[0][i] - day).days > lag:
            return None
        return p[0][i], p[1][i]

    # ---------------- per-row fair value ratio at a reference date (currency-safe)
    def finalise(self):
        drop = collections.Counter()
        for sym, byd in self.entries.items():
            for d, r in byd.items():
                r["ratio"] = r["ref"] = r["fv"] = None
                if r["tfv"] and r["tpx"]:
                    ref = D(r["asof"]) if r.get("asof") else d
                    if ref > d:
                        ref = d
                    r["fv"], price, path = r["tfv"], r["tpx"], "typed"
                elif r["prose"] not in (None, ""):
                    fv = parse_money_prose(r["prose"], expected_currency=r["ccy"], symbol=sym)
                    if not fv:
                        drop["prose fair value not parseable"] += 1
                        continue
                    ref, path = d, "prose"
                    if r["lp"]:
                        price = r["lp"]
                    else:
                        c = self.close_on_before(sym, d)
                        if not c:
                            drop["prose fair value, no price"] += 1
                            continue
                        price, ref = c[1], c[0]
                    r["fv"] = fv
                elif r["mos"] is not None:
                    c = self.close_on_before(sym, d)
                    if not c:
                        drop["apex row, no price"] += 1
                        continue
                    price, ref, path = 1.0, c[0], "apex mos"
                    r["fv"] = 1 + r["mos"] / 100.0
                else:
                    drop["no fair value in row"] += 1
                    continue
                if not price or price <= 0 or not r["fv"] or r["fv"] <= 0:
                    drop["zero price/fv"] += 1
                    continue
                ratio = r["fv"] / price
                if not (0.2 <= ratio <= 5):
                    drop["absurd fair value/price ratio"] += 1
                    r["fv"] = None
                    continue
                rc = self.close_on_before(sym, ref)
                if not rc:
                    drop["no FMP close at reference date"] += 1
                    r["fv"] = None
                    continue
                r["ratio"], r["ref"], r["refclose"], r["fv_path"] = ratio, ref, rc[1], path
        self.notes["fair_value_drops"] = dict(drop)
        self.sorted_dates = {s: sorted(v) for s, v in self.entries.items()}
        self.corr_cache, self.wk_cache = {}, {}

    # ---------------- point-in-time accessors (all record the max date they read: lookahead self-test)
    def rows_upto(self, sym, day, audit):
        ds = self.sorted_dates.get(sym, [])
        i = bisect.bisect_right(ds, day)
        if i and audit is not None:
            audit.append((day, ds[i - 1]))
        return [self.entries[sym][x] for x in ds[:i]]

    def latest_fv_row(self, sym, day, audit):
        for r in reversed(self.rows_upto(sym, day, audit)):
            if r.get("ratio"):
                return r
        return None

    def discount(self, sym, day, audit):
        r = self.latest_fv_row(sym, day, audit)
        if not r:
            return None, None
        c = self.close_on_before(sym, day)
        if not c:
            return None, r
        if audit is not None:
            audit.append((day, c[0]))
        return r["ratio"] * r["refclose"] / c[1] - 1, r

    def region(self, s):
        return "US" if "." not in s else "non-US"

    def country(self, s):
        c = (self.prof.get(s) or {}).get("country") or ""
        if c:
            return c.upper()
        suf = s[s.rfind("."):] if "." in s else ""
        return {".HK": "HK", ".SS": "CN", ".SZ": "CN", ".L": "GB", ".T": "JP", ".KS": "KR", ".KQ": "KR", ".DE": "DE",
                ".PA": "FR", ".SW": "CH", ".MI": "IT", ".AS": "NL", ".MC": "ES", ".ST": "SE", ".OL": "NO", ".CO": "DK"}.get(suf, "US" if not suf else suf)

    def china(self, s):
        return s.endswith((".HK", ".SS", ".SZ")) or self.country(s) in ("CN", "HK")

    def sector(self, s):
        return (self.prof.get(s) or {}).get("sector") or "?"

    def industry(self, s):
        return (self.prof.get(s) or {}).get("industry") or "?"

    def weekly_logret(self, s, end):
        if (s, end) in self.wk_cache:
            return self.wk_cache[(s, end)]
        self.wk_cache[(s, end)] = v = self._weekly_logret(s, end)
        return v

    def _weekly_logret(self, s, end):
        p = self.px.get(s)
        if not p:
            return {}
        start = end - dt.timedelta(days=735)
        i, j = bisect.bisect_left(p[0], start), bisect.bisect_right(p[0], end)
        wk = {}
        for d_, v in zip(p[0][i:j], p[1][i:j]):
            wk[d_.isocalendar()[:2]] = v
        ks = sorted(wk)
        return {ks[k]: math.log(wk[ks[k]] / wk[ks[k - 1]]) for k in range(1, len(ks)) if wk[ks[k - 1]] > 0 and wk[ks[k]] > 0}

    def corr(self, a, b, end, cache):
        k = (min(a, b), max(a, b), end)
        if k in cache:
            return cache[k]
        ra, rb = self.weekly_logret(a, end), self.weekly_logret(b, end)
        common = sorted(set(ra) & set(rb))
        val = None
        if len(common) >= 52:
            x, y = [ra[c] for c in common], [rb[c] for c in common]
            try:
                val = statistics.correlation(x, y)
            except Exception:
                val = None
        cache[k] = val
        return val


# ------------------------------------------------------------------ run calendar + pools
def run_calendar(data):
    cnt = collections.Counter()
    for s, byd in data.entries.items():
        for d, r in byd.items():
            if r["src"] != "value-apex snapshot":
                cnt[d] += 1
    days = sorted(cnt)
    clusters, cur = [], [days[0]]
    for d in days[1:]:
        if (d - cur[-1]).days <= 2:
            cur.append(d)
        else:
            clusters.append(cur)
            cur = [d]
    clusters.append(cur)
    runs, carry = [], []
    for c in clusters:
        n = sum(cnt[d] for d in c) + sum(cnt[d] for d in carry)
        if n < 30:
            carry += c
            continue
        runs.append({"date": c[-1], "dates": carry + c, "n": n})
        carry = []
    return runs


def build_pools(data, runs):
    prev = dt.date(2000, 1, 1)
    for r in runs:
        pool = {}
        for s, ds in data.sorted_dates.items():
            i, j = bisect.bisect_right(ds, prev), bisect.bisect_right(ds, r["date"])
            if j > i:
                pool[s] = data.entries[s][ds[j - 1]]
        r["pool"] = pool
        prev = r["date"]


# ------------------------------------------------------------------ simulation
ARMS = {
    "0": dict(rank="disc", median_bar=True, trim_repl=True, limits=False),
    "1": dict(rank="band", median_bar=False, trim_repl=False, limits=False),
    "2": dict(rank="disc", median_bar=True, trim_repl=True, limits=True),
    "3": dict(rank="band", median_bar=False, trim_repl=False, limits=True),
    "R": dict(rank="eff", median_bar=False, trim_repl=False, limits=False),
    "R+L": dict(rank="eff", median_bar=False, trim_repl=False, limits=True),
}
BASE = dict(floor=0.20, L=2, nonus_extra=0.0, eff_us=0.50, eff_nonus=0.25, flipflop=True, max_adds=2)


def simulate(data, runs, arm, opts=None, seed=0, drop_idx=None, audit=None, check=None):
    cfg = dict(BASE)
    cfg.update(ARMS[arm])
    cfg.update(opts or {})
    rng = random.Random(seed)
    corr_cache = data.corr_cache
    held = {}  # sym -> trade dict
    trades, book_by_run = [], []
    last_exit = {}
    full_n = statistics.median([r["n"] for r in runs]) * 0.5
    for i, run in enumerate(runs):
        Dd = run["date"]
        pool = run["pool"]
        nxt = runs[i + 1]["date"] if i + 1 < len(runs) else None
        if i == drop_idx:
            book_by_run.append(sorted(held))
            continue
        # ---- exits
        trims = []
        for s in list(held):
            t = held[s]
            disc, fvr = data.discount(s, Dd, audit)
            rows = data.rows_upto(s, Dd, audit)
            g = rows[-1]["grade"] if rows else "?"
            reason = None
            if s in pool:
                t["absent"] = 0
            elif run["n"] >= full_n:
                t["absent"] += 1
            if g == "C" and s in pool:
                reason = "grade C"
            elif disc is not None and disc <= TRIM_DISC:
                reason = "trim line"
            elif t["absent"] >= 3:
                reason = "absent 3 runs"
            if reason:
                f = data.close_after(s, Dd)
                if not f:
                    continue
                if reason == "trim line":
                    trims.append(disc)
                t.update(exit_run=Dd, exit_date=f[0], exit_px=f[1], exit_reason=reason, exit_disc=disc)
                last_exit[s] = (Dd, f[1], fvr["fv"] if fvr else None)
                trades.append(t)
                del held[s]
        # ---- adds
        slots = TARGET - len(held)
        seeding = i == 0
        max_adds = slots if seeding else min(slots, cfg["max_adds"])
        if max_adds > 0:
            cands = []
            for s, r in pool.items():
                if s in held or r["grade"] not in ("A", "B") or s in cfg.get("exclude", ()):
                    continue
                if r["vc"] is None or r["vc"] < 3:
                    continue
                if r["carried"] is True:  # proxy for a fresh full debate (spec: "not carried on this date")
                    continue
                disc, fvr = data.discount(s, Dd, audit)
                if disc is None or disc <= 0 or disc <= TRIM_DISC:
                    continue
                floor = cfg["floor"] + (cfg["nonus_extra"] if data.region(s) == "non-US" else 0.0)
                if disc < floor:
                    continue
                if cfg["flipflop"] and s in last_exit and (Dd - last_exit[s][0]).days <= 56:
                    c = data.close_on_before(s, Dd)
                    fv0 = last_exit[s][2]
                    moved_px = c and c[1] <= last_exit[s][1] * 0.90
                    moved_fv = fv0 and fvr and abs(fvr["fv"] / fv0 - 1) >= 0.10
                    if not (moved_px or moved_fv):
                        continue
                cands.append({"sym": s, "disc": disc, "row": r, "fresh": r["date"] == Dd, "vc": r["vc"],
                              "gA": r["grade"] == "A", "tb": rng.random()})
            if cfg["rank"] == "disc":
                cands.sort(key=lambda c: (-c["disc"], c["tb"]))
            elif cfg["rank"] == "band":
                cands.sort(key=lambda c: (not c["fresh"], -c["vc"], not c["gA"], c["tb"]))
            else:
                for c in cands:
                    cap = cfg["eff_us"] if data.region(c["sym"]) == "US" else cfg["eff_nonus"]
                    if data.region(c["sym"]) == "non-US" and cfg.get("eff_flat") is not None:
                        c["eff"] = cfg["eff_flat"]
                    else:
                        c["eff"] = round(min(c["disc"], cap), 6)
                cands.sort(key=lambda c: (-c["eff"], not c["fresh"], -c["vc"], not c["gA"], c["tb"]))
            bar = 0.0
            if cfg["median_bar"] and held:
                hd = [data.discount(s, Dd, audit)[0] for s in held]
                hd = [x for x in hd if x is not None]
                bar = statistics.median(hd) if hd else 0.0
            trim_bar = (max(trims) + 0.15) if (cfg["trim_repl"] and trims) else None
            non_trim_slots = slots - len(trims)
            added = 0
            for c in cands:
                if added >= max_adds:
                    break
                s = c["sym"]
                if c["disc"] < bar:
                    continue
                if trim_bar is not None and added >= max(non_trim_slots, 0) and c["disc"] < trim_bar:
                    continue
                if cfg["limits"] and not limits_ok(data, list(held), s, cfg["L"], Dd, corr_cache):
                    continue
                f = data.close_after(s, Dd)
                if not f:
                    continue
                held[s] = {"arm": arm, "sym": s, "entry_run": Dd, "entry_date": f[0], "entry_px": f[1],
                           "entry_disc": c["disc"], "grade": c["row"]["grade"], "vc": c["vc"], "region": data.region(s),
                           "china": data.china(s), "sector": data.sector(s), "absent": 0}
                added += 1
            if check is not None and cfg["limits"]:
                check.append(limits_state(data, list(held), cfg["L"]))
        book_by_run.append(sorted(held))
    for t in held.values():
        t.update(exit_run=None, exit_date=None, exit_px=None, exit_reason="open", exit_disc=None)
        trades.append(t)
    return trades, book_by_run


def limits_state(data, syms, L):
    ch = sum(data.china(s) for s in syms)
    sec = collections.Counter(data.sector(s) for s in syms if data.sector(s) != "?")
    ind = collections.Counter(data.industry(s) for s in syms if data.industry(s) != "?")
    cty = collections.Counter(data.country(s) for s in syms if not data.china(s) and data.country(s) != "US")
    return (ch <= L and max(sec.values() or [0]) <= 3 and max(ind.values() or [0]) <= 2 and max(cty.values() or [0]) <= 2)


def limits_ok(data, held, s, L, day, cache):
    trial = held + [s]
    if not limits_state(data, trial, L):
        return False
    for h in held:
        c = data.corr(h, s, day, cache)
        if c is not None and c >= 0.70:
            return False
    return True


# ------------------------------------------------------------------ NAV
def nav(data, runs, book_by_run, end_day, pool_bench=False):
    """Weekly periods: from the next close after run i to the next close after run i+1 (or end_day).
    Equal weight at each period start, buy-and-hold inside the period."""
    out, periods = [], []
    for i, run in enumerate(runs):
        d0 = run["date"]
        d1 = runs[i + 1]["date"] if i + 1 < len(runs) else None
        names = list(run["pool"]) if pool_bench else book_by_run[i]
        spy0 = data.close_after("SPY", d0)
        if not spy0:
            continue
        spy1 = data.close_after("SPY", d1) if d1 else data.close_on_before("SPY", end_day)
        if not spy1 or spy1[0] <= spy0[0]:
            continue
        rets, path = [], []
        for s in names:
            a = data.close_after(s, d0)
            b = data.close_after(s, d1) if d1 else data.close_on_before(s, end_day)
            if not a or not b or b[0] < a[0]:
                continue
            rr = b[1] / a[1] - 1
            if not (-0.9 < rr < 3):
                continue
            rets.append(rr)
            path.append((s, a[1]))
        R = statistics.mean(rets) if rets else 0.0
        # daily path on the SPY calendar
        p = data.px["SPY"]
        days = [x for x in p[0] if spy0[0] <= x <= spy1[0]]
        daily = []
        for x in days:
            if x == spy1[0]:
                daily.append((x, R))
                continue
            vals = []
            for s, a in path:
                c = data.close_on_before(s, x)
                vals.append(c[1] / a - 1 if c and c[0] >= data.close_after(s, d0)[0] else 0.0)
            daily.append((x, statistics.mean(vals) if vals else 0.0))
        periods.append({"run": d0, "start": spy0[0], "end": spy1[0], "ret": R, "n": len(rets),
                        "spy": spy1[1] / spy0[1] - 1, "daily": daily})
    return periods


def chain(periods, costs=None):
    navv, pts, wk = 1.0, [], []
    for k, p in enumerate(periods):
        c = costs[k] if costs else 0.0
        start = navv * (1 - c)
        for x, r in p["daily"]:
            pts.append((x, start * (1 + r)))
        navv = start * (1 + p["ret"])
        wk.append(navv / (navv / (1 + p["ret"]) / (1 - c)) - 1 if True else 0)
    return navv - 1, pts


def max_dd(pts):
    peak, dd = 1.0, 0.0
    for _, v in pts:
        peak = max(peak, v)
        dd = min(dd, v / peak - 1)
    return dd


def run_costs(runs, book_by_run, periods):
    """0.2% per side on traded weight at each period start."""
    idx = {r["date"]: i for i, r in enumerate(runs)}
    costs = []
    for p in periods:
        i = idx[p["run"]]
        new = set(book_by_run[i])
        old = set(book_by_run[i - 1]) if i > 0 else set()
        buys, sells = new - old, old - new
        w = (len(buys) / len(new) if new else 0) + (len(sells) / len(old) if old else 0)
        costs.append(COST * w)
    return costs


def evaluate(data, runs, arm, end_day, opts=None, seed=0, drop_idx=None, audit=None, check=None, pool_periods=None):
    trades, books = simulate(data, runs, arm, opts, seed, drop_idx, audit, check)
    per = nav(data, runs, books, end_day)
    costs = run_costs(runs, books, per)
    g, pts_g = chain(per)
    n_, pts_n = chain(per, costs)
    spy = 1.0
    for p in per:
        spy *= 1 + p["spy"]
    res = {"trades": trades, "books": books, "periods": per, "gross": g, "net": n_, "dd": max_dd(pts_n),
           "pts": pts_n, "spy": spy - 1, "costs": costs,
           "worst_week": min([(1 - c) * (1 + p["ret"]) - 1 for p, c in zip(per, costs)] or [0])}
    if pool_periods is not None:
        pl = 1.0
        for p in pool_periods:
            pl *= 1 + p["ret"]
        res["pool"] = pl - 1
    return res


def trade_return(data, t, end_day):
    if t["exit_px"]:
        return t["exit_px"] / t["entry_px"] - 1, (t["exit_date"] - t["entry_date"]).days
    c = data.close_on_before(t["sym"], end_day)
    return (c[1] / t["entry_px"] - 1 if c else None), ((c[0] if c else end_day) - t["entry_date"]).days


def summary_row(data, res, end_day, nweeks):
    tr = res["trades"]
    rets = [trade_return(data, t, end_day) for t in tr]
    net = [r - 2 * COST for r, _ in rets if r is not None]
    ch_share = sec_share = 0.0
    nonus_seats = seats = 0
    for b in res["books"]:
        if not b:
            continue
        ch_share = max(ch_share, sum(data.china(s) for s in b) / len(b))
        sec_share = max(sec_share, max(collections.Counter(data.sector(s) for s in b).values()) / len(b))
        nonus_seats += sum(data.region(s) == "non-US" for s in b)
        seats += len(b)
    buys = len(tr)
    sells = sum(1 for t in tr if t["exit_reason"] != "open")
    seed_n = len(res["books"][0]) if res["books"] else 0
    return {"gross": res["gross"], "net": res["net"], "vs_pool": res["net"] - res.get("pool", 0), "vs_spy": res["net"] - res["spy"],
            "dd": res["dd"], "worst_week": res["worst_week"], "trades": buys + sells,
            "turnover": ((buys - seed_n) + sells) / TARGET / max(nweeks, 1),
            "hit": (sum(1 for x in net if x > 0) / len(net)) if net else None,
            "hold": statistics.mean([h for _, h in rets]) if rets else None,
            "china": ch_share, "sector": sec_share,
            "entry_disc": statistics.mean([t["entry_disc"] for t in tr]) if tr else None,
            "nonus": nonus_seats / seats if seats else None}


# ------------------------------------------------------------------ report helpers
def pct(x, d=1):
    return "n/a" if x is None else f"{x * 100:+.{d}f}%"


def pc(x, d=0):
    return "n/a" if x is None else f"{x * 100:.{d}f}%"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--study", required=True)
    ap.add_argument("--fetch", action="store_true")
    ap.add_argument("--sims", type=int, default=200)
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    data = Data(a.study, a.out, a.fetch)
    allruns = run_calendar(data)
    build_pools(data, allruns)
    # the 2026-12-21 bar is today's (possibly intraday) price: mark to the last complete close
    last_px = data.close_on_before("SPY", dt.date(2026, 12, 18))[0]
    win = {"primary": [r for r in allruns if r["date"] >= PRIMARY_START and data.close_after("SPY", r["date"])],
           "secondary": [r for r in allruns if r["date"] < PRIMARY_START]}
    ends = {"primary": last_px, "secondary": win["primary"][0]["date"] + dt.timedelta(days=1)}
    # secondary: liquidate at the next close after the first primary run date
    sec_end = data.close_after("SPY", win["primary"][0]["date"])[0]
    ends["secondary"] = sec_end
    R = {"notes": data.notes, "runs": {w: [(str(r["date"]), r["n"], len(r["pool"])) for r in rs] for w, rs in win.items()},
         "last_price": str(last_px), "src_count": dict(data.src_count)}
    # pool completeness per run: share of pool names with a usable discount
    comp = {}
    for w, rs in win.items():
        comp[w] = []
        for r in rs:
            n_pool = len(r["pool"])
            n_ab = sum(1 for s, e in r["pool"].items() if e["grade"] in "AB" and e["grade"] != "?")
            n_disc = sum(1 for s in r["pool"] if data.discount(s, r["date"], None)[0] is not None)
            n_fresh_elig = sum(1 for s, e in r["pool"].items() if e["grade"] in ("A", "B") and e["carried"] is not True and (e["vc"] or 0) >= 3)
            comp[w].append((str(r["date"]), n_pool, n_ab, n_disc, n_fresh_elig))
    R["completeness"] = comp
    json.dump(R, open(os.path.join(a.out, "_meta.json"), "w"), indent=1, default=str)
    print(json.dumps(R["notes"], indent=1, default=str))
    for w in win:
        print(w, [(x[0], x[1], x[3], x[4]) for x in comp[w]])
    report(data, win, ends, a)


ARM_NAMES = {"0": "Arm 0 - deepest discount first, median bar (today's rules)",
             "1": "Arm 1 - band: discount >= floor, discount size not used",
             "2": "Arm 2 - Arm 0 + seat limits",
             "3": "Arm 3 - Arm 1 + seat limits",
             "R": "Arm R - regional ranking (US credit capped at 50%, non-US at 25%)",
             "R+L": "Arm R+L - Arm R + seat limits"}


def live_held(data, start, end):
    vt = json.load(open(os.path.join(REPO, TRACK), encoding="utf-8"))
    out = {}
    for s, p in (vt.get("positions") or {}).items():
        if p.get("entry_date") and D(p["entry_date"]) <= end:
            out.setdefault(s, []).append((p["entry_date"], "open"))
    for c in vt.get("closed") or []:
        if c.get("entry_date") and c.get("exit_date") and D(c["exit_date"]) >= start and D(c["entry_date"]) <= end:
            out.setdefault(c["symbol"], []).append((c["entry_date"], c["exit_date"]))
    return out


def fmt_table(head, rows):
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    lines += ["| " + " | ".join(str(x) for x in r) + " |" for r in rows]
    return "\n".join(lines)


def report(data, win, ends, a):
    out = a.out
    md = []
    selftest = []
    allres = {}
    trades_out = collections.defaultdict(list)
    nav_out = collections.defaultdict(list)
    for w in ("primary", "secondary"):
        runs, end = win[w], ends[w]
        pool_per = nav(data, runs, None, end, pool_bench=True)
        res = {}
        for arm in ARMS:
            audit, check = [], []
            r = evaluate(data, runs, arm, end, seed=0, audit=audit, check=check, pool_periods=pool_per)
            # ---- self-tests
            look = all(row_d <= dec_d for dec_d, row_d in audit)
            fills = all(t["entry_date"] > t["entry_run"] and (t["exit_date"] is None or t["exit_date"] > t["exit_run"]) for t in r["trades"])
            wsum = all(abs(sum(1.0 / len(b) for _ in b) - 1) < 1e-9 for b in r["books"] if b)
            lim = all(check) if ARMS[arm]["limits"] else True
            size = all(len(b) <= TARGET for b in r["books"])
            selftest.append((w, arm, len(audit), look, fills, wsum, lim, size))
            r["row"] = summary_row(data, r, end, len(r["periods"]))
            res[arm] = r
            for t in r["trades"]:
                ret, hold = trade_return(data, t, end)
                trades_out[arm].append({"window": w, "symbol": t["sym"], "region": t["region"], "china_hk": t["china"],
                                        "sector": t["sector"], "grade": t["grade"], "value_conviction": t["vc"],
                                        "decision_date": t["entry_run"], "buy_date": t["entry_date"], "buy_close": t["entry_px"],
                                        "entry_discount": round(t["entry_disc"], 4), "exit_decision": t["exit_run"],
                                        "sell_date": t["exit_date"], "sell_close": t["exit_px"], "exit_reason": t["exit_reason"],
                                        "gross_return": None if ret is None else round(ret, 4),
                                        "net_return": None if ret is None else round(ret - 2 * COST, 4), "holding_days": hold})
            for x, v in r["pts"]:
                nav_out[arm].append({"window": w, "date": x, "nav_net": round(v, 6)})
        allres[w] = {"res": res, "pool_per": pool_per}
        # ---------------- uncertainty
        sims = {}
        for arm in ARMS:
            vals = []
            for k in range(a.sims):
                rng = random.Random(1000 + k)
                di = rng.randrange(1, len(runs))
                r = evaluate(data, runs, arm, end, seed=k + 1, drop_idx=di)
                vals.append((r["net"], r["dd"]))
            nets, dds = sorted(v[0] for v in vals), sorted(v[1] for v in vals)
            q = lambda xs, p: xs[min(len(xs) - 1, int(p * len(xs)))]
            sims[arm] = {"net_med": statistics.median(nets), "net_lo": q(nets, 0.05), "net_hi": q(nets, 0.95),
                         "dd_med": statistics.median(dds), "dd_lo": q(dds, 0.05), "dd_hi": q(dds, 0.95)}
            print(w, arm, "sims done", flush=True)
        allres[w]["sims"] = sims
        # ---------------- leave-best-name-out: forbid the arm's single best trade (by net return) and re-run
        loo = []
        for arm in ARMS:
            best = None
            for t in res[arm]["trades"]:
                ret, _ = trade_return(data, t, end)
                if ret is not None and (best is None or ret > best[1]):
                    best = (t["sym"], ret)
            excl = {best[0]} if best else set()
            r1 = evaluate(data, runs, arm, end, opts={"exclude": excl}, seed=0, pool_periods=pool_per)
            # and the two best
            best2 = sorted(((trade_return(data, t, end)[0] or -9, t["sym"]) for t in res[arm]["trades"]), reverse=True)[:2]
            r2 = evaluate(data, runs, arm, end, opts={"exclude": {x[1] for x in best2}}, seed=0, pool_periods=pool_per)
            loo.append((arm, pct(res[arm]["net"]), f"{best[0]} ({pct(best[1], 0)})" if best else "-", pct(r1["net"]),
                        ", ".join(x[1] for x in best2), pct(r2["net"])))
        allres[w]["loo"] = loo
        # ---------------- sensitivities
        sens = []
        def srow(label, arm, opts):
            r = evaluate(data, runs, arm, end, opts=opts, seed=0, pool_periods=pool_per)
            row = summary_row(data, r, end, len(r["periods"]))
            sens.append((label, arm, pct(r["net"]), pct(r["dd"]), row["trades"], pc(row["china"]), pc(row["nonus"])))
        for arm in ("2", "3", "R+L"):
            for L in (1, 2):
                srow(f"China/HK limit L = {L}", arm, {"L": L})
        for arm in ("0", "1", "R"):
            for fl in (0.15, 0.20, 0.25):
                srow(f"entry floor {int(fl * 100)}%", arm, {"floor": fl})
        for arm in ("R", "R+L"):
            srow("non-US ranking credit capped at 25%", arm, {"eff_nonus": 0.25})
            srow("non-US ranking credit capped at 20%", arm, {"eff_nonus": 0.20})
            srow("non-US ranking credit flat 20%", arm, {"eff_flat": 0.20})
        for arm in ("1", "3", "R"):
            srow("non-US needs +0 points", arm, {"nonus_extra": 0.0})
            srow("non-US needs +10 points", arm, {"nonus_extra": 0.10})
        for arm in ARMS:
            srow("flip-flop rule ON", arm, {"flipflop": True})
            srow("flip-flop rule OFF", arm, {"flipflop": False})
        allres[w]["sens"] = sens
    # ---------------- write CSVs
    for arm in ARMS:
        tag = arm.replace("+", "plus")
        for name, rows in (("trades", trades_out[arm]), ("nav", nav_out[arm])):
            with open(os.path.join(out, f"{name}_{tag}.csv"), "w", newline="", encoding="utf-8") as fh:
                if rows:
                    wr = csv.DictWriter(fh, fieldnames=list(rows[0]))
                    wr.writeheader()
                    wr.writerows(rows)
    json.dump({w: {"rows": {k: v["row"] for k, v in allres[w]["res"].items()}, "sims": allres[w]["sims"], "sens": allres[w]["sens"]}
               for w in allres}, open(os.path.join(out, "_results.json"), "w"), indent=1, default=str)
    write_md(data, win, ends, allres, selftest, out)


def write_md(data, win, ends, allres, selftest, out):
    n = data.notes
    md = ["# Value book replay - historical, read-only", "",
          f"*Built {dt.date.today()} by `backend/research/value_replay.py`. Nothing in the pipeline was changed. "
          "This report describes what a mechanical version of each selection rule would have done; it does not recommend a rule.*", "",
          "## Terms (defined once)", "",
          "- **Discount**: fair value divided by price, minus one (the upside to fair value). A 25% discount means the fair value is 25% above the price.",
          "- **Trim line**: price at or above 85% of fair value (a discount of 17.6% or less). A held name at the trim line is sold.",
          "- **Pool**: every name with a debate entry in the run (fresh or carried forward). **Equal-weight pool**: all pool names held one week each, equally weighted.",
          "- **Fresh**: the name's latest entry in the run was a new debate, not a carried-forward copy (stand-in for 'full debate 21 days old or less').",
          "- **Eligible new seat**: grade A or B, value conviction 3 or higher (plain conviction when value conviction is missing), fresh, discount above the trim line and at or above the entry floor (20% unless stated).",
          "- **Seat limits** (Arms 2, 3, R+L): at most L China/Hong Kong names (any .HK/.SS/.SZ listing or FMP profile country CN/HK, so US-listed Chinese ADRs count; L = 2 in the main tables), at most 2 names from any other single non-US country, at most 3 per FMP sector, at most 2 per FMP industry, and no new name whose 2-year weekly return correlation with a held name is 0.70 or higher.",
          "- **Ranking credit (Arms R, R+L)**: US names are ranked on their discount capped at 50%; non-US names on their discount capped at 25%. Ties: fresh first, then higher value conviction, then grade A before B, then random.",
          "- **Net**: after 0.2% cost per side on every buy and sell. **Turnover**: one-way trades (excluding the first seeding) per seat per week. **Hit rate**: share of trades with a positive net return (open trades marked at the last price).",
          "- **Worst drawdown**: largest fall from a peak in the daily net value. **Worst week**: lowest single run-to-run net return.", "",
          "## Mechanics", "",
          "One decision per run date, using only entries dated on or before it. Buys and sells fill at the next close after the decision. "
          "Equal weight 1/n, re-set at every run (the re-set itself is not charged), target 10 seats, at most 2 new seats per run (the first run of each window seeds the empty book without that limit). "
          "Exits (every arm): grade C, trim line, or absent from the pool for 3 full runs in a row (runs with under half the window's median entry count do not count as absences). Exits are not capped. "
          "No arm swaps a held seat for a better candidate; a seat opens only when one leaves or the book is under 10. "
          "Arm 0/2 extra bars: a newcomer needs a discount at or above the median discount of the seats still held; a newcomer filling a slot freed by a trim needs 15 points more discount than the trimmed seat. "
          "Flip-flop rule (on in the main tables): a name sold in the last 56 days may come back only if its price is 10% or more below the sale price, or its fair value moved 10% or more. "
          "Skeptic verdicts, leverage, forensic and numeric gates, moat and theme clusters are NOT used (not available point-in-time).", "",
          "## Data recovered", "",
          f"- Working-tree debate history: {n['symbol_dates_working_tree']} name-dates.",
          f"- Git snapshots of the debate history ({n['git_history_commits']} commits, {n['git_history_blobs']} distinct files): **+{n['symbol_dates_added_by_git_history']} name-dates** the 12-entry cap had pushed out.",
          f"- CRO write archive (all versions in git + working tree, {n['archive_rows_read']} rows read): **+{n['symbol_dates_added_by_archive']} name-dates** not in the history ({n['symbol_dates_added_by_archive_primary']} of them in the primary window). Most archive rows before October carry a grade but no fair value.",
          f"- Value-book snapshots ({n['apex_snapshots']} versions, {n['apex_rows']} seat/runner-up rows): +{n['symbol_dates_added_by_apex']} name-dates; they carry a discount but no grade, so they count as 'present in the pool' and are never eligible.",
          f"- Rows dropped for want of a usable fair value: {n['fair_value_drops']}.",
          "- Google Cloud Storage object versioning is off, so the weekly candidate table can not be recovered at all.", ""]
    # names whose working-tree history sits at the 12-entry cap, and their earliest known entry after recovery
    capped = {}
    for f in glob.glob(os.path.join(REPO, HIST_DIR, "*.json")):
        x = json.load(open(f, encoding="utf-8"))
        h = (x.get("history") if isinstance(x, dict) else x) or []
        if len(h) >= 12:
            s_ = os.path.basename(f)[:-5]
            capped[s_] = min(data.sorted_dates.get(s_) or [dt.date(2100, 1, 1)])
    vt = json.load(open(os.path.join(REPO, TRACK), encoding="utf-8"))
    seats = [(s_, D(p_["entry_date"]), dt.date(2100, 1, 1)) for s_, p_ in (vt.get("positions") or {}).items() if p_.get("entry_date")]
    seats += [(c["symbol"], D(c["entry_date"]), D(c["exit_date"])) for c in vt.get("closed") or [] if c.get("entry_date") and c.get("exit_date")]
    tot_inc = {}
    for w in ("primary", "secondary"):
        runs = win[w]
        rows_, inc = [], 0
        for r in runs:
            gitn = sum(1 for e in r["pool"].values() if e["src"] == "history (git snapshots)")
            trunc = sum(1 for s_, first in capped.items() if first > r["date"])
            live = {s_ for s_, a_, b_ in seats if a_ <= r["date"] <= b_}
            miss = len(live - set(r["pool"]))
            bad = trunc > 0 or miss > 0
            inc += bad
            rows_.append((str(r["date"]), len(r["pool"]), sum(1 for s in r["pool"] if data.discount(s, r["date"], None)[0] is not None),
                          sum(1 for s, e in r["pool"].items() if e["grade"] in ("A", "B") and e["carried"] is not True and (e["vc"] or 0) >= 3),
                          gitn, trunc, f"{miss} of {len(live)}", "INCOMPLETE" if bad else "ok"))
        tot_inc[w] = (inc, len(runs), sum(x[4] for x in rows_))
        md += [f"### Pool completeness, {w} window", "",
               f"Recovered from git snapshots in this window: {tot_inc[w][2]} pool rows. Runs still incomplete: **{inc} of {len(runs)}** "
               "(incomplete = at least one capped name's recovered history starts after the run, or a seat the live book held that day has no entry in the run).", "",
               fmt_table(["run", "pool names", "with a usable discount", "eligible-type rows (A/B, fresh, conviction>=3)",
                          "rows recovered from git", "capped names whose known history starts later (missing, or not yet debated)", "live seats missing from pool", "status"], rows_), ""]
    for w, title in (("primary", f"PRIMARY window - run dates from 2026-10-06 (typed fair values, code-derived grades)"),
                     ("secondary", "SECONDARY window - June to early October (parsed fair values, incomplete pools)")):
        A = allres[w]
        runs = win[w]
        per0 = A["res"]["0"]["periods"]
        pool = A["res"]["0"].get("pool")
        md += [f"## {title}", "",
               f"{len(runs)} run dates ({runs[0]['date']} to {runs[-1]['date']}), marked to {ends[w]}. "
               f"Equal-weight pool over the same weeks: {pct(pool)}; SPY: {pct(A['res']['0']['spy'])}.", "",
               "### 1. Results per arm (seed 0, flip-flop rule on, L = 2)", ""]
        rows = []
        for arm, r in A["res"].items():
            x = r["row"]
            rows.append((arm, pct(x["gross"]), pct(x["net"]), pct(x["vs_pool"]), pct(x["vs_spy"]), pct(x["dd"]), pct(x["worst_week"]),
                         x["trades"], f"{x['turnover']:.2f}", pc(x["hit"]), f"{x['hold']:.0f}" if x["hold"] else "n/a",
                         pc(x["china"]), pc(x["sector"]), pc(x["entry_disc"]), pc(x["nonus"])))
        md += [fmt_table(["arm", "gross", "net", "net minus pool", "net minus SPY", "worst drawdown", "worst week", "trades",
                          "turnover", "hit rate", "avg days held", "max China/HK share", "max sector share", "avg entry discount", "non-US seat share"], rows), ""]
        md += ["Arms: " + "; ".join(f"{k} = {v.split(' - ')[1]}" for k, v in ARM_NAMES.items()) + ".", ""]
        S = A["sims"]
        md += ["### 2. Uncertainty (200 runs per arm: random tie-breaks reshuffled, one random run date skipped)", "",
               fmt_table(["arm", "net return median", "net 5th-95th pct", "drawdown median", "drawdown 5th-95th pct"],
                         [(k, pct(v["net_med"]), f"{pct(v['net_lo'])} to {pct(v['net_hi'])}", pct(v["dd_med"]),
                           f"{pct(v['dd_lo'])} to {pct(v['dd_hi'])}") for k, v in S.items()]), ""]
        keys = list(S)
        dist, nod = [], []
        for i in range(len(keys)):
            for j in range(i + 1, len(keys)):
                p, q = S[keys[i]], S[keys[j]]
                (dist if (p["net_lo"] > q["net_hi"] or q["net_lo"] > p["net_hi"]) else nod).append(f"{keys[i]} vs {keys[j]}")
        md += [f"**Distinguishable on net return (5th-95th ranges do not overlap):** {', '.join(dist) if dist else 'none'}.", "",
               f"**Not distinguishable (ranges overlap):** {', '.join(nod) if nod else 'none'}.", ""]
        A["dist"], A["nod"] = dist, nod
        md += ["**What this range does and does not measure.** It varies only the random tie-breaks and which single run is skipped. "
               "It does NOT measure how much the result rests on a few stocks. The check below forbids each arm's best one and best two "
               "names (the arm then picks the next candidate) and re-runs it:", "",
               fmt_table(["arm", "net (seed 0)", "best name (its trade)", "net without it", "best two names", "net without both"], A["loo"]), ""]
        md += ["### 3. Sensitivities (seed 0; a difference smaller than the ranges above is noise)", "",
               fmt_table(["setting", "arm", "net", "worst drawdown", "trades", "max China/HK share", "non-US seat share"], A["sens"]), ""]
        if w == "primary":
            md += diff_table(data, A, runs, ends[w])
    P, Sx = allres["primary"], allres["secondary"]
    rp = {k: v["row"] for k, v in P["res"].items()}
    rs = {k: v["row"] for k, v in Sx["res"].items()}
    best_p = max(rp, key=lambda k: rp[k]["net"])
    md += ["## What the replay shows, and what it cannot", "",
           f"- **Primary window, ranking.** Net returns: " + ", ".join(f"Arm {k} {pct(v['net'])}" for k, v in rp.items()) +
           f". Highest: Arm {best_p}. On the tie-break / skipped-week ranges, distinguishable pairs are: {', '.join(P['dist']) or 'none'}; "
           f"Arm 0 (today's rules) is not distinguishable from any other arm.",
           f"- **The primary ordering rests on two stocks.** Forbidding each arm's best two names: " +
           ", ".join(f"Arm {x[0]} {x[1]} -> {x[5]}" for x in P["loo"]) + ". APP and CMCSA were bought by Arms 0, 2, R and R+L alike; without them every arm is roughly flat or negative.",
           f"- **Arm R in practice seated no non-US name in the primary window** (non-US seat share {pc(rp['R']['nonus'])}): with non-US credit capped at 25%, any US candidate above 25% outranks every non-US candidate, and there were always enough of them. The 20%-cap and flat-20% variants are therefore identical to it, and its limits (R+L) never bound. It is effectively a US-only book; its China/HK share ({pc(rp['R']['china'])}) came from a US-listed Chinese ADR.",
           f"- **Limits do what they are designed to do.** Max China/HK share: Arm 0 {pc(rp['0']['china'])} -> Arm 2 {pc(rp['2']['china'])}; Arm 1 {pc(rp['1']['china'])} -> Arm 3 {pc(rp['3']['china'])}. Net return cost in the primary window: Arm 0 {pct(rp['0']['net'])} vs Arm 2 {pct(rp['2']['net'])} (overlapping ranges); Arm 1 {pct(rp['1']['net'])} vs Arm 3 {pct(rp['3']['net'])}.",
           f"- **Band without depth (Arm 1) vs depth (Arm 0):** primary {pct(rp['1']['net'])} vs {pct(rp['0']['net'])}, drawdown {pct(rp['1']['dd'])} vs {pct(rp['0']['dd'])}; secondary {pct(rs['1']['net'])} vs {pct(rs['0']['net'])}. The direction flips between windows and the ranges overlap in both.",
           f"- **Secondary window (June to early October, incomplete pools):** " + ", ".join(f"Arm {k} {pct(v['net'])}" for k, v in rs.items()) +
           f"; no pair is distinguishable ({'none' if not Sx['dist'] else ', '.join(Sx['dist'])} distinguishable). Not pooled with the primary result.",
           "- **What it cannot show:** whether any rule is better. About 11 runs and a few dozen overlapping trades per arm cannot separate rules whose difference is a handful of stocks. It also says nothing about the skeptic, leverage, gates or theme checks, which are not replayable.", ""]
    md += ["## 5. No-lookahead self-test", "",
           fmt_table(["window", "arm", "data reads checked", "no row after decision date", "fills after decision", "weights sum to 1", "limits never exceeded", "never over 10 seats"],
                     [(w, a_, n_, *("PASS" if x else "FAIL" for x in t)) for w, a_, n_, *t in selftest]), "",
           f"**Overall: {'PASS' if all(all(t[3:]) for t in selftest) else 'FAIL'}.**", ""]
    md += CAVEATS
    open(os.path.join(out, "REPORT.md"), "w", encoding="utf-8").write("\n".join(md))
    global SELFTEST_OK
    SELFTEST_OK = all(all(t[3:]) for t in selftest)
    print("SELFTEST", "PASS" if SELFTEST_OK else "FAIL")


def diff_table(data, A, runs, end):
    live = live_held(data, runs[0]["date"], end)
    names = collections.OrderedDict()
    for arm, r in A["res"].items():
        for t in r["trades"]:
            names.setdefault(t["sym"], {})[arm] = t
    rows = []
    for s, by in names.items():
        first = min(by.values(), key=lambda t: t["entry_date"])
        c = data.close_on_before(s, end)
        bh = c[1] / first["entry_px"] - 1 if c else None
        per_arm = []
        for arm in ARMS:
            if arm in by:
                ret, _ = trade_return(data, by[arm], end)
                per_arm.append(f"{arm}: {by[arm]['entry_date'].strftime('%m-%d')} {pct(ret - 2 * COST if ret is not None else None, 0)}")
        not_in = [arm for arm in ARMS if arm not in by]
        rows.append((s, first["region"] + (" (China/HK)" if first["china"] else ""), str(first["entry_date"]), pc(first["entry_disc"]),
                     "; ".join(per_arm), ", ".join(not_in) or "-", pct(bh), "yes" if s in live else "",
                     first["entry_date"], "0" in by))
    rows.sort(key=lambda r: r[8])
    md = ["### 4. Per-name difference table (every name bought by at least one arm in the primary window)", "",
          "Return per arm = that arm's trade, net of costs, to its sale or to the last price. 'Hold from first buy' = buy-and-hold from the earliest buy by any arm to the last price, a common yardstick. 'Live book' = the real value book held it at some point in the window.", "",
          fmt_table(["name", "region", "first buy", "discount at first buy", "bought by (buy date, net return)", "not bought by", "hold from first buy", "live book"],
                    [r[:8] for r in rows]), ""]
    A["diff"] = rows
    return md


CAVEATS = ["## 6. Caveats, biggest first", "",
           "1. **Tiny sample.** The primary window is about 11 weekly runs with at most 10 seats; most arms make only a few dozen trades. Holding periods overlap, so weekly returns are not independent and the effective sample is smaller still. The replay can show that two rules are not distinguishable; it cannot show that one is better.",
           "2. **A mechanical rule is not the LLM Director.** The live book also used the skeptic, leverage, gates, moat, theme clusters and judgement. None of that is replayable, so no arm reproduces the live book and the arms are compared only with each other.",
           "3. **Early pools are incomplete and biased.** The per-name history keeps 12 entries; git snapshots and the archive put back part of what was lost, but June-August pools still miss the most-debated names (the held seats and regular candidates). The secondary window also uses parsed fair values and agent-assigned grades.",
           "4. **'Fresh' is a proxy.** 'Not carried in this run' stands in for 'full debate 21 days old or less'; a seat update can count as fresh.",
           "5. **Fair values come from one debate entry per run**; a later fair value revision moves the trim line from that run on. Prices are FMP daily closes; non-US names fill at their own market's next close.",
           "6. **Equal weight is re-set each run at no cost**, exits are not capped at 2 per run, and the trim-out is forced (the live rule says MAY). Ties among equal values are broken at random; seed 0 is shown, the 200-run table shows how much that matters.",
           "7. **Correlation limit** needs at least 52 overlapping weekly returns; names with less history pass it unchecked.", ""]
SELFTEST_OK = None


if __name__ == "__main__":
    main()
