"""Run the Gemini second opinion for one exported week with the Antigravity CLI (agy), unattended.

Added 2026-12-18 (Bruno: "the prompt on Claude can call agy automatically next time"). Replaces opening
the week folder in Antigravity by hand. One agy call per name (fresh context each), WORKERS in
parallel, in this order:
  1. names Gemini started but did not finish (record.json, no run.json): only the missing steps;
  2. names held in a book (from gemini_export_index.json, value book first) - quota may run out;
  3. everything else in picks.json order.
Stops handing out names when the weekly Gemini quota (`agy usage`) is at or below --floor %.
At the end it writes GEMINI_DONE.json (completed / partial / failed / not_reached), which the next
weekly prep (or pickup_week.py) collects. It never pushes anything.

The agy process runs inside the week folder only (blind: nothing there says what we hold), with a
throw-away settings file allowing just the FMP MCP, web reads, file reads, python, and writes under
the week folder. Headless agy auto-denies anything else.

usage:
  python backend/gemini_confirm/run_agy.py                 # latest week folder, run it
  python backend/gemini_confirm/run_agy.py --dry-run       # print the plan + checks, spend nothing
  python backend/gemini_confirm/run_agy.py --week-dir "C:/Users/Bruno/Documents/Speculair/2026/Week 51"
"""
import argparse, datetime, glob, hashlib, json, os, re, subprocess, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)
INDEX = os.path.join(BACKEND, "_opus_debate", "gemini_export_index.json")
SPECULAIR = os.path.join(os.path.expanduser("~"), "Documents", "Speculair")
AGY_MCP_CONFIGS = [os.path.join(os.path.expanduser("~"), ".gemini", "config", "mcp_config.json"),
                   os.path.join(os.path.expanduser("~"), ".gemini", "antigravity-ide", "mcp_config.json")]
OUTPUTS = ["record.json", "dossier.md", "skeptic_on_claude.json", "run.json"]

_lock = threading.Lock()
_log_path = None


def log(msg):
    line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    with _lock:
        print(line, flush=True)
        if _log_path:
            with open(_log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")


def latest_week_dir():
    dirs = [d for d in glob.glob(os.path.join(SPECULAIR, "*", "Week *")) if os.path.isfile(os.path.join(d, "picks.json"))]
    if not dirs:
        sys.exit("no exported week folder found under " + SPECULAIR)

    def key(d):
        m = re.search(r"(\d{4}).Week (\d+)$", d.replace("\\", "/"))
        return (int(m.group(1)), int(m.group(2))) if m else (0, 0)
    return max(dirs, key=key)


def pick_order(week_dir):
    p = json.load(open(os.path.join(week_dir, "picks.json"), encoding="utf-8"))
    p = p if isinstance(p, list) else p.get("picks", [])
    return [x if isinstance(x, str) else (x.get("symbol") or x.get("ticker")) for x in p]


def week_label(week_dir):
    m = re.search(r"(\d{4}).Week (\d+)$", week_dir.replace("\\", "/"))
    return f"{m.group(1)}-W{int(m.group(2)):02d}" if m else os.path.basename(week_dir)


def held_books(label):
    try:
        return json.load(open(INDEX, encoding="utf-8")).get(label, {}).get("books", {})
    except Exception:
        return {}


def state(week_dir, s):
    g = os.path.join(week_dir, s, "gemini")
    fs = set(os.listdir(g)) if os.path.isdir(g) else set()
    if "run.json" in fs:
        return "done"
    return "partial" if "record.json" in fs else "todo"


def run_status(week_dir, s):
    try:
        return json.load(open(os.path.join(week_dir, s, "gemini", "run.json"), encoding="utf-8")).get("status")
    except Exception:
        return None


def quota():
    try:
        out = subprocess.run(["agy", "usage"], capture_output=True, text=True, timeout=120).stdout
        m = re.search(r"Gemini Models\s+Weekly Limit Remaining\s+(\d+)%", out)
        return int(m.group(1)) if m else None
    except Exception:
        return None


def check_fmp_key():
    """agy's FMP MCP had a rotated-out key until 2026-12-18 (every call 401'd, Gemini fell back to web
    search). Warn if it drifts again. Never prints the key."""
    try:
        sys.path.insert(0, BACKEND)
        from _fmp_key import fmp_key
        cur = fmp_key()
    except Exception:
        return "WARN: could not read the repo FMP key to compare"
    h = lambda k: hashlib.sha256(k.encode()).hexdigest()
    for p in AGY_MCP_CONFIGS:
        try:
            srv = (json.load(open(p, encoding="utf-8")).get("mcpServers") or {}).get("fmp_server")
        except Exception:
            continue
        k = ((srv or {}).get("env") or {}).get("FMP_API_KEY")
        if k and h(k) != h(cur):
            return f"WARN: agy's FMP key in {p} is not the repo's current key - FMP calls will 401"
    return "fmp key: agy matches the repo"


def settings_file(week_dir):
    wd = os.path.abspath(week_dir)
    allow = ["mcp(fmp_server/*)", "read_url(*)", "read_file(*)", "write_file(" + wd + "\\*)",
             "command(python)", "command(py)"]
    f = tempfile.NamedTemporaryFile("w", suffix="_agy_settings.json", delete=False, encoding="utf-8")
    json.dump({"permissions": {"allow": allow}}, f)
    f.close()
    return f.name


def prompt(s, st, model):
    common = (f" Write only inside {s}/gemini. Do not touch any other name and do not write GEMINI_DONE.json."
              f" In {s}/gemini/run.json set \"model\" to \"{model}\" (the model you are actually running as)."
              f" When finished, reply with one line: the status from {s}/gemini/run.json.")
    if st == "partial":
        return (f"Read MASTER_PROMPT.md in this folder in full. The name {s} was started in an earlier session:"
                f" its gemini folder already has some of the step outputs. Do NOT redo or rewrite the files that"
                f" already exist. Finish only the steps that are still missing for {s} (step 3 applies only when"
                f" MASTER_PROMPT.md says it does), then write {s}/gemini/run.json as step 4 describes; in its"
                f" notes say which steps were finished in this later session." + common)
    return (f"Read MASTER_PROMPT.md in this folder in full and carry it out for ONE name only: {s}. Do steps 1"
            f" to 4 for {s} exactly as MASTER_PROMPT.md describes (finish and save step 1 before you open"
            f" {s}/step2_skeptic) and write {s}/gemini/run.json." + common)


def write_done(week_dir, names, attempted, model, stop_why):
    comp, part, fail, nr = [], [], [], []
    for s in names:
        st = run_status(week_dir, s)
        if st == "complete":
            comp.append(s)
        elif st == "partial":
            part.append(s)
        elif st or s in attempted:
            fail.append(s)
        else:
            nr.append(s)
    d = {"week": week_label(week_dir), "completed": comp, "partial": part, "failed": fail, "not_reached": nr,
         "finished_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
         "notes": f"Written by backend/gemini_confirm/run_agy.py (agy CLI, {model}). Stop reason: {stop_why or 'all names done'}."}
    with open(os.path.join(week_dir, "GEMINI_DONE.json"), "w", encoding="utf-8") as f:
        json.dump(d, f, indent=2)
    return d


def main():
    global _log_path
    try:
        sys.stdout.reconfigure(errors="replace")  # detached on a cp1252 console
    except Exception:
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--week-dir")
    ap.add_argument("--model", default="gemini-4-neon-high")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--floor", type=int, default=3, help="stop when the weekly Gemini quota is <= this %% "
                    "(3 leaves room for the one blind-book call at the end)")
    ap.add_argument("--timeout", default="2h", help="agy --print-timeout per name")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    week_dir = os.path.abspath(a.week_dir or latest_week_dir())
    label = week_label(week_dir)
    if os.path.exists(os.path.join(week_dir, "GEMINI_DONE.json")) and not a.dry_run:
        sys.exit(f"{week_dir} already has GEMINI_DONE.json - nothing to do (delete it only if you mean to resume)")
    names = pick_order(week_dir)
    books = held_books(label)
    # queue order (2026-12-21): value seats, other seats, then names WE graded A or B, then the rest - so
    # a short quota still covers the names that could be seated. Our grade only orders the queue here;
    # it is never written into the week folder.
    def _our_grade(s):
        try:
            return str(json.load(open(os.path.join(BACKEND, "_opus_debate", "results_regime", s + ".json"),
                                      encoding="utf-8")).get("verdict") or "")[:1].upper()
        except Exception:
            return ""
    _grades = {s: _our_grade(s) for s in names}
    rank = lambda s: 0 if "value" in books.get(s, []) else (1 if books.get(s) else (2 if _grades.get(s) in ("A", "B") else 3))
    partial = [s for s in names if state(week_dir, s) == "partial"]
    todo = sorted([s for s in names if state(week_dir, s) == "todo"], key=lambda s: (rank(s), names.index(s)))
    queue = partial + todo
    done = len(names) - len(queue)

    _log_path = None if a.dry_run else os.path.join(BACKEND, "_opus_debate", f"_agy_{label}.log")
    q = quota()
    log(f"agy week {label}: {len(names)} names, {done} done, {len(partial)} partial, {len(todo)} to do; "
        f"model {a.model}; workers {a.workers}; weekly Gemini quota {q}% (floor {a.floor}%)")
    log(check_fmp_key())
    log("held first: " + ", ".join(s for s in todo if rank(s) < 2)
        + f" | then {sum(1 for s in todo if rank(s) == 2)} name(s) we graded A or B, then {sum(1 for s in todo if rank(s) == 3)} other(s)")
    if q is None:
        log("WARN: could not read `agy usage` - is agy installed and logged in?")
    if a.dry_run:
        log("dry run: queue = " + ", ".join(queue))
        return

    settings = settings_file(week_dir)
    outdir = os.path.join(tempfile.gettempdir(), f"agy_{label}")
    os.makedirs(outdir, exist_ok=True)
    attempted, stop = set(), {"why": None}
    fails = {"n": 0}

    def run_one(s):
        st = state(week_dir, s)
        if st == "done":
            return True
        t0 = time.time()
        log(f"START {s} ({st})")
        with open(os.path.join(outdir, s + ".json"), "w", encoding="utf-8") as fo, \
                open(os.path.join(outdir, s + ".err"), "w", encoding="utf-8") as fe:
            subprocess.run(["agy", "--model", a.model, "--mode", "auto", "--settings", settings,
                            "--print-timeout", a.timeout, "--output-format", "json", "-p", prompt(s, st, a.model)],
                           cwd=week_dir, stdout=fo, stderr=fe)
        ok = state(week_dir, s) == "done"
        log(f"{'DONE' if ok else 'FAIL'} {s} in {(time.time() - t0) / 60:.0f} min")
        return ok

    def worker():
        while True:
            with _lock:
                if stop["why"] or not queue:
                    return
                s = queue.pop(0)
            qq = quota()
            if qq is not None and qq <= a.floor:
                with _lock:
                    stop["why"] = stop["why"] or f"weekly Gemini quota at {qq}%"
                return
            with _lock:
                attempted.add(s)
            ok = run_one(s)
            with _lock:
                fails["n"] = 0 if ok else fails["n"] + 1
                if fails["n"] >= 3:
                    stop["why"] = "3 names failed in a row"

    threads = [threading.Thread(target=worker) for _ in range(a.workers)]
    for t in threads:
        t.start()
        time.sleep(20)
    for t in threads:
        t.join()
    d = write_done(week_dir, names, attempted, a.model, stop["why"])
    try:
        os.remove(settings)
    except OSError:
        pass
    log(f"END {label}: completed {len(d['completed'])}, partial {len(d['partial'])}, failed {len(d['failed'])}, "
        f"not reached {len(d['not_reached'])}; stop: {stop['why'] or 'all names done'}; quota {quota()}%")
    log("GEMINI_DONE.json written - the next weekly prep collects it (or run pickup_week.py)")
    # BLIND-PICKER TEST (2026-12-21, paper only): one more call picks a book from Gemini's own records,
    # then the comparison with our book is logged. Never blocks or changes anything.
    try:
        r = subprocess.run([sys.executable, os.path.join(HERE, "blind_book.py"), "all", "--week-dir", week_dir,
                            "--model", a.model], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=3600)
        for line in (r.stdout or "").strip().splitlines()[-14:]:
            log("  " + line[:300])
        if r.returncode != 0:
            log("  WARN blind book failed: " + (r.stderr or "").strip()[-200:])
    except Exception as e:
        log(f"  WARN blind book skipped ({type(e).__name__}: {str(e)[:120]})")


if __name__ == "__main__":
    main()
