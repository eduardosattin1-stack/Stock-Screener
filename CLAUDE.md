# CB Screener — repo memory

## Macro stack: THREE axes, not two (since 2026-07-27)

1. **Risk regime** — `backend/macro_regime.py` → `RISK_ON|NEUTRAL|CAUTIOUS|RISK_OFF`
2. **Growth × inflation quadrant** — same file → `GOLDILOCKS|REFLATION|STAGFLATION|RISK_OFF`
3. **Dalio debt-cycle phase** — `backend/debt_cycle.py` (SEPARATE module, deliberately) →
   `EXPANSION|DISCIPLINE|FORCING|MONETIZATION`, path-dependent state machine with 2-publish
   hysteresis, one legal step per weekly publish.

All three ride the v7 snapshot `backend/_opus_debate/macro_regime.json`
(written by `weekly_opus_refresh._write_macro_regime`, the ONLY call site that
advances the phase state machine). Read `MACRO_REGIME_DIRECTOR_LOGIC.md` for the
full wiring before touching any of it.

### Debt-cycle layer — decisions locked by Bruno (2026-07-27)

- **FORK 1/A — separate file.** `debt_cycle.py` must stay standalone (own GCS cache,
  own fetchers, spliced into BOTH v7 and v8 fetchers via `_attach_debt_cycle`).
  Rationale: the quadrant lives only in v7 and would have been silently stripped by a
  v8 switch; a separate module can't be lost that way. Do not fold it into
  `macro_regime.py`.
- **FORK 2/B → ADVISORY (amended 2026-07-27 after the ux-revamp merge).** Bruno:
  *"the macro should give us trends/direction, not weigh on the picks."* The phase NEVER
  gates eligibility, never touches conviction, and — while `_post_common.EQUAL_WEIGHT_BOOKS`
  is True — **moves no published weight either.** `_regime_post.duration_cap_entries` still
  trims `size_units_effective` (lowest-conviction story seats toward a 0.1u floor, never
  demotes) and stamps `duration_cap_effect: "advisory"`, so the audit trail and
  `_cycle_ledger.jsonl` accumulate the evidence; the published book stays 1/n. Note the
  secular-theme and correlation caps are inert in exactly the same way — this is not
  special to the cycle layer.
  **How macro actually reaches the book:** `risk_stance` (posture), the STEP-3a
  entry-discount floor (≥20% GOLDILOCKS/REFLATION · ≥25% STAGFLATION · ≥30% RISK_OFF —
  a bar to clear, not a weight), the horizon stretch (12 → 18-24mo in DISCIPLINE/FORCING),
  and `phase_fit` as judgement input to the Director. That's it.
  Flipping `EQUAL_WEIGHT_BOOKS` off makes every cap live again — that is a SIZING change,
  not a display change. Score `_cycle_ledger.jsonl` first.
- **FORK 3/A — auction fetcher built.** TreasuryDirect 10y/30y results feed
  `auction_quality`. Saturday job BEFORE the weekly routine:
  `python backend/debt_cycle.py fetch-auctions`
  (gcloud: schedule `0 5 * * 6`, Europe/Amsterdam — one hour before `paper-all-friday`'s
  Saturday 06:30 slot). Self-heals inline when the cache is >8 days stale.
- **Fork 4 — yes.** A phase transition forces a live-Director re-run outside the 30-day
  cost-guard (`live_debate_engine._phase_transition_check`; last-seen phase stamped as
  `director_last_phase` in the speculair output).
- **Payback-speed label** (`duration_bucket`: cash_now / payback_2_3y / story / **unknown**)
  is DETERMINISTIC (`debt_cycle.duration_bucket`, from scan `p_fcf`/`fcf_margin`).
  Director may override only with a written dated justification; unjustified overrides
  are dropped. This is the first macro-adjacent field with numeric sizing authority —
  treat changes to it as cap changes, not cosmetics.
- **`story` vs `unknown` is load-bearing — do not collapse them.** screener_v6 defaults
  `p_fcf`/`fcf_margin` to 0.0, so a name with no cash-flow data is byte-identical to one
  with genuinely no FCF. The first build collapsed both to `story`, and a thin scan pinned
  the ENTIRE book to the 0.1u floor under the DISCIPLINE cap — a data gap tightening the
  book, which the fail-open rule forbids. `unknown` sits OUTSIDE the story cap and prints
  a WARN. Regression test: "a no-FCF-data book is NOT trimmed by the story cap".

### Invariants (do not break)

- Sub-score convention is INVERTED vs macro_regime.py: higher = later in cycle / more stress.
- Gold / reserve assets are a falsification check ONLY, never a scored input
  (momentum-loop guard — it would have bought the Jan-2026 gold top).
- Fail-open: `UNKNOWN` phase = loosest caps + no stance modifier. A data outage must
  never tighten the book. `_write_macro_regime` warns FAIL-LOUD when publishing UNKNOWN.
- Phase citations are NOT valid `delta_justification` for conviction moves
  (`_regime_post._dated_fact_outside_phase`). Macro reaches weights via the caps, never conviction.
- Cap thresholds in `PHASE_DURATION_CAPS` are hand-tuned priors; the track record that
  will justify changing them is `backend/_opus_debate/_cycle_ledger.jsonl` (one row per
  publish, includes the realized duration mix). Score it quarterly.
- FRED series (DFII30, HY OAS, WALCL, interest/receipts) come via keyless fredgraph CSV;
  this sandbox's proxy blocks FRED/TreasuryDirect (403), production does not. The real-rate
  master dial has an FMP fallback (nominal 30y − `inflationRate`, which is market-implied
  expected inflation ~2.3%, NOT realized CPI).

### Quadrant inputs — repaired 2026-10-12 (do not regress)

- From the day it shipped (2026-07-16) to 2026-10-12 the quadrant ran on a **0.5 CPI no-data
  default + a hardcoded Q4-2025 GDP seed** and printed GOLDILOCKS every week (true tape: CPI
  +3.35% y/y, accelerating). Root cause: FMP `economic-indicators` ignores from/to WINDOWS
  (0-1 rows) but answers POINT queries (from == to). `_fetch_monthly_series` now backfills by
  point query (v7 + v8 + historical). Never re-add hardcoded macro seeds.
- Quadrant inflation axis = CPI y/y level + 6m-annualized trend (`cpi_measures`, matched by
  DATE — Oct-2025 CPI was never published). Growth axis = REAL GDP, annualized, live paths only
  (historical/backtest keep nominal QoQ). `quadrant_inputs` carries provenance; when it is not
  ok the quadrant publishes UNKNOWN (fail-open) and `_write_macro_regime` FAIL-LOUDs; the
  briefing shows "QUADRANT · INPUTS STALE" instead of a label-derived guess.
  Mid-week repair without ticking the cycle: `weekly_opus_refresh.py macro-refresh`.
- `debt_cycle.advance_state` is a no-op within 4 days of the last tick (same weekly publish):
  a re-prep after a paused run can no longer add a week or a second hysteresis tick.
- `inflation_resilience` (`backend/inflation_resilience.py`, Bruno-approved 2026-10-12):
  deterministic per-name label from the 2021-22 gross-margin path (resilient/mixed/exposed/
  unknown) -> `_opus_debate/inflation_resilience.json`, read by macro_fit + the Director as a
  JUDGEMENT input only (FORK 2/B: no weight, no gate, no conviction; unknown never a penalty).
  Thresholds are priors — score them before giving the label teeth.

### Held-seat re-debate triggers (2026-10-19, `backend/_seat_triggers.py`)

A held seat gets a light weekly update (delta) unless a trigger forces a FULL re-debate. Beyond the
existing ones (wash-out, dated catalyst, escalation, 91-day refresh, new transcript), three fixes:
1. **Price** is measured from the last FULL debate (`full_debate_px`, stamped by lane-stamp;
   older seats fall back to the close on `last_full_debate`). Delta agents restate
   `valuation.live_price` weekly, so the old check only saw week-over-week moves (INTU +19% read +5.6%).
2. **Results release** from FMP reported-earnings dates, so names without an FMP transcript
   (HK/KS listings) re-underwrite on their own results.
3. **Macro change**: the quadrant or debt-cycle phase differs from the read at the seat's last full
   debate (`macro_at_full_debate`) AND the seat is exposed (its debate called macro a tailwind or
   headwind; inflation-exposed margins into REFLATION/STAGFLATION; a story-duration name into
   DISCIPLINE/FORCING). Runs in prep AFTER `_write_macro_regime`. Capped at `MACRO_U_CAP` per run,
   oldest first. It re-checks the thesis only and never gates, weights or touches conviction
   (FORK 2/B); an UNKNOWN read never triggers.

### Reliability fixes — approved by Bruno 2026-11-12 (do not regress)

Bruno follows the **value book with real money**. `SPECULAIR_RELIABILITY_REVIEW_2026-11-12.md` has
the evidence (34 scored run dates): the debate is a reliable **filter** (pass grades and value
conviction ≤2 lag on almost every date) but does **not rank the top** (A no better than B,
conviction 4 no better than 3, the value Director's score ran backwards in its own book).

- **Value seats re-underwrite monthly.** `_seat_triggers.value_seat_refresh`: a seat in the value
  book gets a FULL debate once its last one is older than `VALUE_SEAT_FULL_D` (28) days. The
  91-day `FULL_REFRESH_D` stays for every other seat. (DUE.DE had gone 78 days.)
- **Second opinion is fed back, not discarded.** Prep collects the latest finished Gemini week
  itself (`_second_opinion_blocks`), a repricing / disagreement / material skeptic correction
  forces a full re-debate (`second_opinion_trigger`, fires once), and the claim rides in the
  bundle as `second_opinion` — step `1d` of the debate prompt makes the agent VERIFY each number
  against the primary source. It is a claim, never a fact; never average the two fair values.
- **Value Director ranks by `sop_mos_pct`**, not `value_score`; the bar for adding a seat is the
  median `sop_mos_pct` of held seats. `value_score` is still emitted but is not a seat bar.
- **Fresh view for NEW seats** (`_post_common.fresh_view_gate`, `FRESH_VIEW_D` = 21): a name not
  already held needs a full debate ≤21 days old. `value-post` demotes a violator to runner-ups,
  stamps a dated memo correction, and writes `_fresh_view_requests.json`, which prep reads to
  schedule the full debate. Held seats are never touched by this gate.
- **Prep fails loudly BEFORE it archives.** `_run_in_flight` refuses a second prep while another
  run started <24h ago and has not published (`_run_state.json`; override `SPECULAIR_TAKEOVER=1`,
  never unattended). `_prep_live_inputs` reads + validates the five live GCS inputs (retries, then
  `gcloud storage cat`) and exits with nothing changed if any is unreadable (override
  `SPECULAIR_ALLOW_DEGRADED_PREP=1`, attended only). Tracked positions are unioned into the
  universe; a ledger listing 0 held seats against a live book prints FAIL-LOUD.
  **Never move a GCS read in prep back below the self-clean.**
- **Signal scorecard**: `python backend/weekly_opus_refresh.py signal-score` appends one row per
  run to `_opus_debate/_signal_scorecard.jsonl`. The fair-value gap had only **2** scoreable dates
  when it was given the ranking job — if the scorecard prints `WARN: the fair-value gap is NOT
  ranking outcomes`, revisit that rule before anything else.
- **TreasuryDirect renamed its auction fields** (`auctionDate` → `competitiveAuctionCloseDate`,
  `indirectBidderAccepted` → `indirectBiddersCompetitiveParAwarded`, `totalAccepted` →
  `grandTotalParAwarded`); the parser silently returned 0 rows from 2026-07-27 to 2026-11-12 and
  `auction_quality` published as a 0.5 default. `_parse_auction_rows` reads both spellings.
- None of this gives macro or any cap new teeth (FORK 2/B untouched). Not done, still open from the
  review: regional macro inputs, a base-currency view, and hard country / currency / single-name
  limits — those are sizing changes and need Bruno's explicit call.

### Second opinion on every debated pick + disagreement ledger (2026-11-19, do not regress)

Bruno: "disagreements backed by dated evidence are where the value is" - they must cover every debated
pick, not only the ~10 seats.
- `gemini_confirm/export_week.py` exports every name debated this run (`--scope debated`, default; full
  debates + seat updates + every seat). The week folder must not reveal what we hold: books live in
  `_opus_debate/gemini_export_index.json`, and `capture_prompts.mjs` filters PRIOR_SEATS / SKEPTIC_LANES /
  SKEPTIC_HINTS / RECHECK_INFO to the one symbol. `strip_inputs` nulls prior_record, washout,
  second_opinion and dossier; `leak_scan` stops the export on any leak (the second_opinion block leaked
  Claude's base value into Week 47 until 2026-11-19).
- `pickup_week.py` + `_disagree.py` classify each name (kill / fact / new_fact / judgement / agree) and keep
  `_opus_debate/_disagreements.jsonl` (one row per name per Gemini week; resolved by our next full
  debate's typed `second_opinion_check`, step 1d of the debate prompt).
- Non-seat names with an evidence-backed dispute (kill / fact / new_fact) get at most
  `_seat_triggers.SECOND_OPINION_U_CAP` (10) full re-debates per run, SPLIT 5/5 (Bruno 2026-11-21):
  half to UPSIDE disputes (the second model values it >15% higher, backed by a disputed input or a newer
  dated fact - possible missed buys), half to PROTECTIVE ones (kills first); unused slots are lent across.
  Slot winners are unioned into the universe even when the week's screen dropped them. A pure judgement
  split never buys a slot. Advisory only: none of this moves a seat, weight, grade or conviction.
- Kinds are judged by MEASURED effect, not the second model's own "material" label (Week 47: it called
  70 of 70 corrections material). `fact_disputes` fields are `record_value` (ours) / `source_value`
  (the filing); Week 47 used ambiguous ours/theirs, mapped theirs->record and flagged `orientation_assumed`.
- **Gemini runs unattended via the agy CLI (2026-12-18).** `backend/gemini_confirm/run_agy.py` (runbook STEP 3B3,
  launched detached after the export): one agy call per name, 3 in parallel, half-finished names then held seats
  (value first) then the rest; stops at 2% weekly Gemini quota and writes `GEMINI_DONE.json` with `not_reached`.
  Model `gemini-4-neon-high` (Argon is retired). Narrow allow-list, never `--dangerously-skip-permissions`; it
  never pushes. agy's FMP key lives in `~\.gemini\config\mcp_config.json` + `antigravity-ide\mcp_config.json`
  and was a rotated-out key (every call 401) until 2026-12-18 - the dry run warns if it drifts again.
- **Blind-picker test (2026-12-21, Bruno; paper only).** `backend/gemini_confirm/blind_book.py`, called by
  `run_agy.py` when the Gemini run ends. Question: knowing nothing about our book, would the second model pick
  the same value seats? Three tracks, all logged to `_opus_debate/_blind_book_ledger.jsonl`:
  (1) AGENT - one agy call inside `<week>/blind_book/` (only `INPUT.json` built from Gemini's own records +
  a neutral rubric; reads / writes nothing outside that folder; `leak_check` stops the hand-off);
  (2) MECHANICAL - the same deterministic rule (grade A/B, value conviction 3+, discount >= 20%, deepest
  first, <=3 per sector, <=2 Hong Kong / China) applied from cash to Gemini's records and to ours, so the
  comparison is like for like; (3) CARRIED - two paper books under that rule carried week to week
  (`_blind_book_shadow.json`, rebuilt from the week folders on every call). Overlap is always quoted
  against chance twice: drawing from every valued name and from the eligible names only. `score` prints
  forward returns for both / only ours / only Gemini. Read with care: both models read the SAME input
  bundle, the pool is our own selection, and a week is ~10 seats. Never feed it into a seat, weight or grade
  without Bruno's call. Test: `backend/tests/test_blind_book.py`.
- Antigravity instructions: `gemini_confirm/GEMINI_MASTER_PROMPT.md` (copied into each week folder) and
  `gemini_confirm/INDEPENDENT_CHECK_HANDOVER.md`. Tests: `backend/tests/test_disagreements.py`,
  `backend/tests/test_gemini_export_blind.py`.

### Screen checks in prep (2026-11-28, Bruno, after the Week 48 basket audit)

Three independent checks of the 235 basket names (our debates, agent checks, Gemini) agreed: the screen
picks the cheap side of the market (blind control test: median +6% vs -4.5% for matched non-basket names)
but the SIZE of its discount ranks nothing - 0 of 42 names it called >80% undervalued held up, and the six
earnings / cash-flow baskets held in about 2 of 167 entries. Results: `_opus_debate/basket_screen_check_2026-11-27.csv`,
`_opus_debate/screen_control_test_2026-11-27.json`, `Documents\Speculair\2026\Week 48 baskets\`.
- `graham_revised` joins `fundamental_momentum` in prep's `RETIRED_METHS` (debate universe only; the scan
  still emits both baskets) and is dropped from the compounder-discount lane's model count.
- Intake ranks on basket AGREEMENT (2 baskets +2, 3+ +3, convergence +1), and a name whose only screen
  support is a fair value above `SCREEN_FV_FLAG_X` (3x) its price loses 3.
- `_screen_checks` adds a "SCREEN DATA CHECKS" block to the bundle's metrics for >3x fair values, splits and
  spin-offs in the last 450 days (FMP `/stable/splits`, which also lists spin-offs), and a screen price far
  from the live quote. Advisory only: no grade, weight, seat or conviction. Test: `backend/tests/test_screen_checks.py`.
- Scan side (built 2026-11-28 on ux-revamp, live only after a deploy to main - Bruno's call):
  `save_methodology_picks` ranks the six earnings / cash-flow baskets (`AGREEMENT_RANKED`, graham included -
  it stays a published basket) on how many methods see a plausible 10-67% discount first, capped discount
  second; drops a fair value above 3x the price unless two OTHER methods agree; drops names with a spin-off
  in `SPINOFF_LOOKBACK_D` (450d). Each pick publishes `methods_agree`. Rank baskets and convergence unchanged.
  Replay of the 2026-11-21 scan, judged by independent valuations: the 24 names it dropped had a median
  -1.9% (62% not cheap), the 18 it added +3.5% (35% not cheap); six-basket entries 6.9% -> 9.0% median.
  A real but modest gain - the larger defects (financials in non-financial baskets, debt/minorities,
  European by-nature gross profit) are untouched. Test: `backend/tests/test_basket_agreement.py`.

- 2026-12-07, after the second model's audit of the live scan: spin-offs are now dropped from EVERY basket
  (CTVA had stayed in `acquirers_multiple` and `ev_gp`), and each pick publishes `agree_rank`, the number it
  was ranked on. **Tried and rejected, do not re-add without a new replay:** ranking on "independent votes"
  (cash-flow family counted once + the relative-value ranks) and ranking on a conservative cross-family fair
  value. The first looked better on a rank correlation but in a replay its additions (+5.8% median verified
  discount) were no better than its removals (+4.8%), the pool shrank 182 -> 167 and JET2.L went from 5
  baskets to 8; the second correlated worse (+0.31-0.34) than plain agreement (+0.44). Financials and
  insurers were NOT excluded: on 313 independently valued names they are no worse than operating companies.
  Ranking cannot repair a corrupted input - the open work is the inputs (debt / lease / minority
  deductions, one-off earnings, duplicate listings), one fix at a time, each with a replay.
- **Half-year reporters (2026-12-07).** The second model blamed the baskets' JET2.L / Geely values on summing
  four "quarters" of a half-year reporter. Not so: screener_v6 uses ANNUAL statements only. The bug was in the
  DEBATE input: `_ttm_block` summed 4 vendor rows = two years for 54 of 220 names (Geely trailing EPS 2.99 vs
  1.50). Every trailing figure now goes through `_numeric_core.trailing_window` (period-end spacing decides 4
  quarters / 2 half-years / 1 year; irregular spacing = no figure; all-zero cash-flow rows = no data). Never
  sum `rows[:4]` again. Test: `backend/tests/test_trailing_window.py`.

### Value-book trim-out, ledger fills, manual runs (2026-11-30, Bruno)

- **Trim-out (value Director rubric, rule 1b; amended 2026-12-14).** A held seat at or above its trim line
  (`trim_line_hit`, price >= 85% of fair value) MAY be trimmed out with or without a replacement (Bruno: "if the
  director has changed his mind, trimming is ok"). A newcomer in its place must be graded buy-now on a full debate
  <=21 days old, sit >=15 points deeper in `sop_mos_pct`, and break no sector / theme / cluster limit counted after
  the seat leaves; one newcomer may replace two trimmed seats when it needs both to fit. At most 2 per run.
- **Flip-flop rule (rule 2, 2026-12-14).** What Bruno wants to avoid is add / drop / add again without numbers.
  A name dropped or added within 56 days may move back only when a number moved (price >=10% below the exit,
  fair value >=10% higher or lower on a dated filing, thesis break, gate, forensic / solvency flip, skeptic kill,
  trim line), written on the decision line. No override. Prompt-only: no code check yet.
  These are membership rules on the real-money book: change the numbers only on Bruno's call.
- **Director ledger carries the tracker's fills.** `write_director_ledger` prints each held seat's buy
  price, date, last mark and return, and resolves a pending order whose gate is already met (the tracker
  only books a fill at publish, after the Director has written).
- **The weekly run is manual.** The in-app `speculair-opus-weekly` task is disabled; its SKILL.md is the
  runbook. `_run_state.json` records prepped / debated / published and a published run releases the lock.
  `_opus_debate/_debate_requests.json` queues names for one full debate outside the screen.

### Basket 13 runs inside the weekly run (2026-12-08, Bruno)

- One prompt: `basket13-redebate`, `basket13-daily-mark` and `catalyst-watch-regime-refresh` are disabled;
  their steps are STEP 0B / 1B / 3D / 3E of the `speculair-opus-weekly` runbook. `backend/_basket13_weekly.py
  plan` says what is due: prices + open seats every run, market brief and new candidates every 13 days, the
  ~3,000-name sweep every 27 days (always last, after every book is published).
- **`CATALYST_WATCH_REGIME.md` is read by EVERY stock debate** (BRIEF, seat updates, Director), not only by
  Basket 13. Do not drop the brief refresh; the light form keeps the blind tripwire auditor and a refuter.
- A new seat's event must fall within `_basket13_inject.MAX_MILESTONE_DAYS` (183). It replaced "within 2026",
  which would have blocked every new seat from January.
- `_basket13_weekly.py score` measures closed picks from FIRST purchase (the 2026-07-28 re-founding restamped
  open seats). On 2026-12-08: 22 closed, 13 made money, average -0.9%, -3.1 points against SPY. At 40 closed
  picks Bruno decides keep or retire. Test: `backend/tests/test_basket13_weekly.py`.

### Run archive + two value-book checks in code (2026-12-21, do not regress)

- **Run archive.** `weekly_opus_refresh.archive_run_inputs()` (called at the end of `value-publish`; verb
  `archive-run`) keeps one dated, compressed copy per run under `_opus_debate/_run_archive/<date>/`: the value
  candidate table (`value_grade_input.json`), both books, both skeptic result files, the Director ledger, the
  macro read and every full debate record. Never prune it. Why: the value-book replay of 2026-12-21 could not
  be built for June-September - the candidate table was overwritten weekly, the per-name history keeps 12
  entries (230 names were at the cap) and the bucket has no object versioning.
- **`_opus_debate/_value_safeguards.py`**, run by `_value_post.py` after the fresh-view gate. Both rules were
  prompt-only on the real-money book. (1) Numeric gate: a NEW seat on a REJECT / EXCLUDE record goes to
  runner-ups. (2) Flip-flop rule (56 days): a re-add needs the price >=10% below the exit or the fair value
  moved >=10%, else runner-ups. **It only ever stops a purchase**: a gated HELD seat, or a seat dropped inside
  56 days with no verifiable number, is printed FAIL-LOUD and stamped in the memo, never sold or re-seated -
  that stays Bruno's call. Missing data never tightens. Test: `backend/tests/test_value_safeguards.py`.
- **Hong Kong / China seat limit: 2 seats, NEW seats only (Bruno, 2026-12-21).** `china_hk_limit_check` in
  the same module, run last by `_value_post.py`. Counted by COMPANY: a .HK / .SS / .SZ listing, an FMP profile
  country of CN / HK / MO (catches US-listed names - DDL lost 26% in every replay arm), or the short override
  list (PDD's profile says Ireland). Held seats are grandfathered even above 2; a newcomer is seated only while
  fewer than 2 remain after the run's exits, else runner-ups + memo. Countries are cached in
  `_opus_debate/_company_country.json`; unknown = not China (never tightens). Why a seat count: under equal
  weighting three seats at 0.5 units "met" the 1.5-unit cap and were 33% of the real-money book. The number 2
  is Bruno's; change it only on his call.
- **Ranking left alone on purpose.** `backend/research/value_replay.py` (six rule sets, Oct-Dec 2026) could
  not tell today's deepest-discount-first ranking from any alternative; a plain discount band did worse and a
  US-ranked / non-US-capped rule turned into a US-only book. Do not change the ranking without a new replay on
  the run archive. NOT decided, still Bruno's call: seat limits for sectors, industries, other countries and
  correlated pairs (prompt-only today).

### Exit price set at purchase - value book (2026-12-22, Bruno, do not regress)

`backend/_opus_debate/_value_exit_floor.py`; store `_value_exit_floors.json` (one entry per purchase).
- **Anchor.** `entry_exit_px` is fixed when a seat opens (`thesis_break_px`, else the bear case). Bad news or a
  re-debate NEVER lowers it - 8 of the 9 seats held on 2026-12-22 had seen it lowered since purchase. Down only for
  a split / spin-off / special dividend; up only when a full debate after a new results release raises the bear
  case >=15%. Copied to `positions[sym].entry_exit_px` at publish.
- **Breach** (a daily close or the live quote at or below it): prep forces a FULL re-debate, bundle block
  `exit_breach`, prompt step 1e asks for INTACT + buy now with primary-source solvency proof, or BROKEN. `value-post`
  puts a warning on top of the memo; a wait grade or missing proof prints FAIL-LOUD as unresolved. **Code never sells,
  re-grades or moves a seat.** After a proven re-affirmation it asks again on a further 10% fall. No cap on wide
  exits (BCRX, SWON): the ordinary price-move trigger already forces a re-debate long before.
- **Paper line** `shadow_stop` in the value payload: sold at the NEXT close, 0.2% cost, cash at 0% to the weekly
  reset, 56-day lockout. Never replace the published NAV with it. Backfill: 51 of 57 purchases had a recoverable
  price; ONE breached (1698.HK, which then gained 22%); paper line -0.16% vs published. No evidence either way yet.
- **Percentage stops were tested and rejected** (57 trades, 135 wider names): no level improved the average.
- `exits_block` could never print EXIT_REVIEW (a breached floor was classed as invalid); fixed for every book.
- `exit_breach` is in the blind-export null list: it would tell Gemini we hold the name.
- `weekly_opus_refresh.py` changes directory to the REAL backend on import: a scratch copy does not isolate it.
Test: `backend/tests/test_value_exit_floor.py`

### Three-vote check on the value seats (2026-12-25, Bruno; paper only)

`backend/gemini_confirm/three_votes.py` (runbook STEP 3D2): `build` -> Workflow -> `collect` -> `score`. Every value
seat is debated three more times from the week's blind export (no earlier answer), at the published price; votes,
majority and middle fair value go to `_opus_debate/_three_votes_ledger.jsonl` beside the published grade.
- **Paper only.** No pipeline step reads the ledger. Whether a majority should ever replace the continuity rule
  (step 1c of the debate prompt) is Bruno's call, after the score has enough weeks.
- Vote letters go through the pipeline's own `derive_grade`, so they compare like for like. The votes skip the skeptic.
- Votes run in `/_packs/` (git-ignored) and are audited from the agents' transcripts: one that opened a record of
  ours, another vote, memory or git history is dropped and queued again.
- **Never write a vote result, or an expectation about one, in this file or in MEMORY.md**: debate agents load both.
Test: `backend/tests/test_three_votes.py`.

### One prose money parser (2026-12-21, do not regress)

`backend/_money_prose.py` is the ONLY parser of fair-value sentences. `_numeric_core.parse_money_prose`,
`weekly_opus_refresh._val_money` and `publish_to_frontend.target_px` all delegate to it (three drifting copies
before). The old copies read "4,000p" as 2, "KRW 140,000" as 70, averaged a fair value with the live price
quoted in the same sentence and ignored the currency: within 5% of the typed number on 90% of US rows but
only 63% of non-US rows; now 96% / 95% on every row. Pass `symbol=` (and the record's `price_currency`) so
the listing's own currency wins; a sentence with only a foreign currency returns None. HKEX yuan counters
(8xxxx.HK) map to CNY in `implied_currency`. Typed `valuation.base_fv_px` always beats prose - every book
input tries it first (the mining / FDT input was still prose-first until this date). Fix parsing there only,
and score any change against typed `base_fv_px`. Test: `backend/tests/test_money_prose.py`.

## Other standing notes

- `apply_macro_tilt` / `regime_composite_floor` in `macro_regime.py` are imported but
  never called (known dead wiring — see MACRO_REGIME_DIRECTOR_LOGIC.md §9). Decide
  wire-or-delete before adding anything near them.
- Tests: `python backend/tests/test_debt_cycle.py` (fixture = the 2026-07 tape;
  must read DISCIPLINE), `python backend/tests/test_macro_inputs.py` (fixture = the
  2026-10-12 tape; must read REFLATION), `python backend/tests/test_seat_triggers.py`,
  `python backend/tests/test_reliability_fixes.py` (the 2026-11-12 fixes; also checks the rendered
  weekly workflow is valid, ASCII-only JavaScript), `python backend/tests/test_disagreements.py`,
  `python backend/tests/test_gemini_export_blind.py` and `python backend/_opus_debate/test_regime_post.py`.
  `_opus_debate/test_caps.py` fails on "weights sum to 1.0" (equal-weight rounding) — pre-existing.
  On Windows set `PYTHONIOENCODING=utf-8` or the arrow glyphs crash the cp1252 console.
