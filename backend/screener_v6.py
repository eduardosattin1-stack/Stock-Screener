#!/usr/bin/env python3
"""
Stock Screener v7.2 — 13-Factor Honest Scoring + Composite-Band Signals (Pipeline Tested)
Architecture: Two-pass (cheap screen → expensive enrichment)

Changes from v7.1:
  - Weights re-optimized on 45,338-sample backtest (2022-2025, 48 monthly windows)
    Top-20 portfolio: +35.4%/yr, +25.2% alpha vs S&P, positive in all 4 years
  - Technical cap lowered 35→25% (sweep showed 25% optimal across regimes)
  - Added 3 factors to schema: institutional_flow, sector_momentum, congressional
    (compute functions not yet implemented — factors return None and weight
    redistributes to the 10 evaluated factors until wired up)
  - Tightened signal thresholds (24% STRONG BUY was too many):
    STRONG BUY ≥0.90 | BUY ≥0.80 | WATCH ≥0.65 | HOLD ≥0.50 | SELL <0.50
  - DCF and intrinsic-value guards: skip valuation methods for financially
    weak companies (piotroski<3, altman_z<1.8, or negative ROE) — fixes
    DHER.DE-style false DCF values on junk balance sheets

Factors (13 — 3 pending compute functions, weight redistributes):
  Technical 25% | Upside 14% | Quality 12% | Proximity 12% | InstFlow 9%*
  Transcript 6% | Earnings 5% | Catalyst 5% | Institutional 3%
  SectorMom 3%* | Analyst 3% | Insider 2% | Congressional 1%*
  (* = compute function pending; weight redistributes to evaluated factors)

Modes:
  --screen (default): Full universe screen → signals
  --monitor:          Re-score portfolio positions → HOLD/TRIM/SELL/ADD actions
"""

import os, sys, json, math, time, logging, smtplib, argparse, re
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from typing import Optional

import requests
from themes_map import get_modern_theme

# v1.3.0: FMP fundamentals cache (read-through GCS cache for slow-cadence data)
try:
    from fmp_cache import cached_fmp, reset_stats as _cache_reset, log_stats as _cache_log
    HAS_FMP_CACHE = True
except ImportError:
    HAS_FMP_CACHE = False
    def cached_fmp(endpoint, symbol, fetcher, **kw): return fetcher()
    def _cache_reset(): pass
    def _cache_log(): pass

# v7.2.1: Massive options enrichment
try:
    from massive_options import enrich_stock as options_enrich_stock
    OPTIONS_AVAILABLE = False  # 2026-06-19: per-stock options moved to on-demand IBKR (ibkr_options*); ThetaData options dropped — skip the dead nightly enrichment
    import logging as _options_log
    _options_log.getLogger(__name__).info("ThetaData options enrichment DISABLED in scan — options now via IBKR on-demand")
except Exception as _options_e:
    options_enrich_stock = None
    OPTIONS_AVAILABLE = False
    import logging as _options_log
    _options_log.getLogger(__name__).warning(
        f"Massive options module FAILED to import — enrichment disabled. Error: {_options_e}"
    )

# Macro regime overlay (imported after logging init below)
HAS_MACRO = False

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

FMP_KEY = os.environ.get("FMP_API_KEY", "")
FMP = "https://financialmodelingprep.com/stable"
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "") or os.environ.get("ANTHROPIC_KEY", "")

SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASS = os.environ.get("SMTP_PASS", "")
EMAIL_TO = os.environ.get("EMAIL_TO", SMTP_USER)

RATE_LIMIT = 0.04  # seconds between API calls (3000/min on Ultimate)
RISK_FREE = 0.045  # 10yr treasury ~4.5%

# Phase 10b (2026-06): methodology spec version, stamped into methodology_picks
# and each tracking rebalance so marks booked under different specs stay
# distinguishable in the audit trail.
METHODOLOGY_VERSION = "2026-06-iv15trend"
METHODOLOGY_VERSION_NOTE = ("EPV spec fix 2026-06 (maint capex charged instead of D&A, "
                            "not on top); IV15 growth de-peaked to a per-share revenue-trend "
                            "CAGR (both endpoints at mid-cycle margin, strips peak-latest AND "
                            "trough-base EPS artifacts); IV15 saturated-cohort EPV tie-break (G3b)")

# Phase 10c (2026-06): local 10-year sovereign yields by LISTING COUNTRY, in
# decimal (4.2% -> 0.042). Quarterly-static snapshot, asof 2026-Q2 — refresh
# roughly once a quarter. Subtracting one global RISK_FREE from every name was
# a cross-sectional no-op (a rank-invariant constant), so the "EY gap" was
# really just an E/P rank; the gap only means something measured against each
# stock's own local 10y. Keyed by the Stock's ISO-2 `country`; defaults to US.
LOCAL_10Y_YIELD = {
    "US": 0.042, "DE": 0.025, "FR": 0.031, "IT": 0.036, "ES": 0.032,
    "NL": 0.027, "GB": 0.044, "CH": 0.009, "SE": 0.024, "DK": 0.026,
    "NO": 0.037, "FI": 0.029, "JP": 0.011, "HK": 0.038, "BR": 0.139,
    "CA": 0.034, "AU": 0.043,
}

def _local_risk_free(country: str) -> float:
    """Local 10y sovereign yield for a listing country (decimal); US fallback."""
    return LOCAL_10Y_YIELD.get((country or "").strip().upper(), LOCAL_10Y_YIELD["US"])

TOP_N = 15
ENRICH_TOP_N = 30  # how many stocks get expensive enrichment (transcripts)
# Seats per methodology basket in methodology_picks.json — the DEBATE UNIVERSE knob.
# Raised 20 -> 30 on 2026-07-24 (Bruno) to widen the multi-agent debate funnel: at 20 the
# 12 screens yielded 141 unique names; 30 lifts that to roughly 200-210. The diversification
# search below walks DOWN from this number, so a basket that cannot fill 30 names under the
# 30%/sector cap degrades gracefully to whatever it can build (iv15 already runs short).
PICKS_PER_METHODOLOGY = 30
SIGNAL_LOG = os.environ.get("SIGNAL_LOG", "signal_history.json")

# Apr 2026: hard filter on stocks with insufficient annual statement history.
# Bruno's call — drop any stock where len(income-statement) < MIN_YEARS_HISTORY.
# Loses recent IPOs (CRWD 2019, SNOW 2020, RBLX 2021, ARM 2023, RDDT 2024) and
# spin-offs (KVUE, GEHC, SOLV) but ensures every scored stock has a full 5-year
# history for growth CAGR, BVPS projection, ROE consistency, and quality scoring.
MIN_YEARS_HISTORY = 5

# ---------------------------------------------------------------------------
# FX conversion — fallback table only (forex endpoint is NOT on REST stable)
# ---------------------------------------------------------------------------

_FX_TO_USD = {
    "USD": 1.0, "EUR": 1.08, "GBP": 1.27, "CHF": 1.12,
    "JPY": 0.0067, "CNY": 0.14, "TWD": 0.031, "KRW": 0.00073,
    "HKD": 0.128, "INR": 0.012, "SGD": 0.75, "AUD": 0.65,
    "CAD": 0.73, "NZD": 0.60, "SEK": 0.097, "NOK": 0.093,
    "DKK": 0.145, "BRL": 0.18, "MXN": 0.058, "ZAR": 0.055,
    "THB": 0.029, "IDR": 0.000063, "MYR": 0.22, "PHP": 0.018,
    "PLN": 0.25, "CZK": 0.043, "ILS": 0.28, "SAR": 0.27,
    "AED": 0.27, "TRY": 0.031, "HUF": 0.0027,
    # 2026-08-20: minor units and gaps found while auditing non-US valuations.
    # GBp (pence) is what FMP reports for UK issuers on LSE — HSBA.L quotes
    # 1497.2 GBp, i.e. £14.97. Without this the pence figure was compared
    # against a dollar fair value and every UK name scored ~-0.99 MoS.
    # ISK was absent entirely, so 19 Iceland names hit the "unknown currency,
    # using 1.0" fallback. ZAc/ILA are the same minor-unit trap, pre-emptively.
    "GBp": 0.013643, "ISK": 0.008222, "ZAc": 0.00055, "ILA": 0.0028,
}

# These are seed values only. refresh_fx_rates() overwrites them from FMP at
# scan start — the hardcoded table had drifted badly (NOK +15.4%, CHF +12.1%,
# SEK +8.9%, EUR +8.3%, GBP +7.4% vs live on 2026-08-20), and that error lands
# directly on every non-US margin-of-safety.
FX_REFRESHED = False


def refresh_fx_rates() -> bool:
    """Refresh _FX_TO_USD from FMP's batch-forex-quotes. One call, ~1550 pairs.

    Fail-open by design: on any error the seeded table stays in place, so a
    forex outage degrades accuracy rather than breaking the scan.
    """
    global FX_REFRESHED
    data = fmp("batch-forex-quotes", {})
    if not data:
        log.warning("FX refresh FAILED — falling back to the seeded table (rates may be stale)")
        return False
    live = {}
    for row in data:
        if not isinstance(row, dict):
            continue
        sym, px = row.get("symbol") or "", row.get("price")
        if len(sym) == 6 and sym.endswith("USD") and px:
            try:
                live[sym[:3]] = float(px)
            except (TypeError, ValueError):
                continue
    if not live:
        log.warning("FX refresh returned no usable USD pairs — keeping seeded table")
        return False
    moved = []
    for ccy in list(_FX_TO_USD):
        if ccy in ("USD", "GBp", "ZAc", "ILA"):
            continue                       # minor units derived below, not quoted directly
        new_rate = live.get(ccy)
        if not new_rate:
            continue
        old_rate = _FX_TO_USD[ccy]
        if old_rate and abs(new_rate - old_rate) / old_rate > 0.02:
            moved.append(f"{ccy} {old_rate:g}->{new_rate:.5g}")
        _FX_TO_USD[ccy] = new_rate
    if live.get("GBP"):
        _FX_TO_USD["GBp"] = live["GBP"] / 100.0   # pence
    if live.get("ZAR"):
        _FX_TO_USD["ZAc"] = live["ZAR"] / 100.0   # cents
    if live.get("ILS"):
        _FX_TO_USD["ILA"] = live["ILS"] / 100.0   # agorot
    FX_REFRESHED = True
    log.info(f"FX refreshed from FMP: {len(live)} pairs"
             + (f" | >2% moves: {', '.join(moved[:8])}" if moved else ""))
    return True

def get_fx_rate(from_ccy: str, to_ccy: str) -> float:
    """Get exchange rate using fallback table only."""
    if from_ccy == to_ccy:
        return 1.0
    from_usd = _FX_TO_USD.get(from_ccy)
    to_usd = _FX_TO_USD.get(to_ccy)
    if from_usd is None or to_usd is None:
        log.warning(f"FX {from_ccy}→{to_ccy}: unknown currency, using 1.0")
        return 1.0
    if to_usd == 0:
        return 1.0
    rate = from_usd / to_usd
    return rate

# Factor weights — v7.2 ML-optimized from 45,338-sample backtest (must sum to 1.0)
# Source: nasdaq100 + sp500 + europe + asia + brazil, 2022-01 → 2025-12 (48 monthly windows)
# Top-20 portfolio: +35.4%/yr, +25.2% alpha vs S&P, positive alpha every year.
# Tech cap sweep: 15% → +40.2%/yr | 25% → +35.4%/yr (chosen) | 35% → +31.1%/yr | 52% raw → +22.7%/yr
#   Lower tech = more weight on quality/upside/proximity = better picking across regimes.
# NOTE: institutional_flow, sector_momentum, congressional don't have compute
#   functions yet. Their combined 13% weight redistributes to the 10 evaluated
#   factors (see compute_composite_v7). Effective Tech today is ~0.25/0.87≈28.7%,
#   drops to 25% once the 3 new compute functions land.
WEIGHTS = {
    "technical":          0.25,   # capped (ML raw: 52% — sweep confirmed 25% optimal)
    "upside":             0.14,   # analyst targets + DCF (ML: 10.4%)
    "quality":            0.12,   # Piotroski + Altman Z + ROE + ROIC + GM (ML: 9.3%)
    "proximity":          0.12,   # 52wk position (ML: 7.5%)
    "institutional_flow": 0.09,   # NEW — 13F flow velocity (ML: 7.3%) — COMPUTE TBD
    "transcript":         0.06,   # Claude API earnings analysis (non-backtestable)
    "earnings":           0.05,   # EPS beat rate + surprise trend (ML: 4.0%)
    "catalyst":           0.05,   # Earnings calendar + news events + analyst moves (ML: 2.1%)
    "institutional":      0.03,   # 13F positions (non-backtestable)
    "sector_momentum":    0.03,   # NEW — sector-relative momentum (ML: 3.1%) — COMPUTE TBD
    "analyst":            0.03,   # Grades + consensus (ML: 2.9%)
    "insider":            0.02,   # Insider trade statistics (ML: 0.9%)
    "congressional":      0.01,   # NEW — Senate/House trading (placeholder, REST 404) — COMPUTE TBD
}
# Sum = 1.00. Removed news (ML: 0%) and catastrophe (ML: 0.2%) — zero predictive power.

# ─── v8 Composite (Apr 2026) ────────────────────────────────────────────────
# Five-factor structure replacing the 13-factor v7 composite. Designed to
# answer Bruno's original five-factor brief: simplify, add net & FCF margin
# scoring, add growth rates, add valuation explicitly, fold smart-money flows.
# Mode-aware: same weights, but "momentum" factor swaps between bull_score
# (Momentum mode) and reversal_score (Fallen Angel mode).
WEIGHTS_V8 = {
    "momentum":    0.25,  # bull_score / reversal_score depending on mode
    "quality":     0.20,  # net margin 35% + FCF margin 35% + ROIC 30%
    "growth":      0.20,  # rev + EPS + FCF, each 60/40 TTM/3yr
    "value":       0.20,  # intrinsic upside 40% + P/FCF 30% + earnings yield 30%
    "smart_money": 0.15,  # Smart Money Score (LTR-derived 6-factor, Apr 2026)
}
# Sum = 1.00. Piotroski + Altman Z dropped from composite (visible on dashboard
# only — see compute_quality_v8). DCF + intrinsic_buffett dropped from value
# (kept on Stock dict for display but not in composite). Coverage gate retained.
#
# Apr 2026: smart_money sub-factor now sourced from compute_smart_money_score()
# (the LTR-derived 6-factor heuristic). Replaces the previous fold of
# institutional_flow + analyst + insider + transcript + earnings + congressional
# which the LTR investigation showed had little predictive power beyond the 6
# core factors that compute_smart_money_score weights.

# Threshold ladders for absolute scoring (Bruno spec: absolute, not sector-relative)
def _ladder(value, thresholds, scores):
    """Return score from a sorted threshold ladder. thresholds and scores
    must be the same length; thresholds in ascending order. Falls below the
    lowest threshold → 0.0; above the highest → top score."""
    if value is None or not isinstance(value, (int, float)):
        return 0.0
    for t, s in zip(thresholds, scores):
        if value < t:
            return s
    return scores[-1]

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("v7")

# Macro regime overlay — tilts weights based on yield curve, VIX, CPI, GDP
try:
    from macro_regime import fetch_macro_regime, fetch_macro_regime_v8, apply_macro_tilt, get_risk_free_rate
    HAS_MACRO = True
    log.info("Macro regime module loaded")
except ImportError:
    HAS_MACRO = False
    log.info("macro_regime.py not found — running without macro overlay")

HAS_ML_MODEL = False
ML_MODEL_VERSION = None  # "v3" or "v2"
ML_MODELS = None
ML_CALIBRATOR = None
ML_FEATURES = None
ML_MEDIANS = None
# v3 multi-target model dicts (None when running v2)
ML_MODELS_V3 = None
ML_CALIBRATORS_V3 = None
try:
    import joblib
    import numpy as np
    _ml_dir = os.path.dirname(os.path.abspath(__file__))
    model_path_v3 = os.path.join(_ml_dir, "time_model_v3.pkl")
    model_path_v2 = os.path.join(_ml_dir, "time_model_v2.pkl")
    if os.path.exists(model_path_v3):
        model_data = joblib.load(model_path_v3)
        ML_MODELS = model_data["models"]          # backward-compat: 3-model list
        ML_CALIBRATOR = model_data["calibrator"]   # backward-compat
        ML_FEATURES = model_data["features"]
        ML_MEDIANS = model_data["medians"]
        ML_MODELS_V3 = model_data.get("models_v3", {})
        ML_CALIBRATORS_V3 = model_data.get("calibrators_v3", {})
        ML_MODEL_VERSION = "v3"
        HAS_ML_MODEL = True
        log.info(f"ML v3 loaded: {len(ML_FEATURES)} features, "
                 f"{len(ML_MODELS_V3)} sub-models, "
                 f"OOS AUC={model_data.get('oos_auc','?')}")
    elif os.path.exists(model_path_v2):
        model_data = joblib.load(model_path_v2)
        ML_MODELS = model_data["models"]
        ML_CALIBRATOR = model_data["calibrator"]
        ML_FEATURES = model_data["features"]
        ML_MEDIANS = model_data["medians"]
        ML_MODEL_VERSION = "v2"
        HAS_ML_MODEL = True
        log.info(f"ML v2 loaded: {len(ML_FEATURES)} features, {len(ML_MODELS)} models, "
                 f"target={model_data.get('target','?')}, OOS AUC={model_data.get('oos_auc','?')}")
    else:
        log.info("time_model_v3/v2.pkl not found — hit_prob will be 0")
except ImportError as _ie:
    log.warning(f"ML model disabled — ImportError loading: {_ie}")
except Exception as e:
    log.warning(f"ML model load failed: {type(e).__name__}: {e}")

# ---------------------------------------------------------------------------
# v4 time model (June 2026) — shared-feature-module serving path.
# Auto-detect: if backend/time_model_v4.pkl exists it is PREFERRED over v3 and
# the artifact's feature list MUST equal time_model_features.FEATURES_V4
# (hard assert — raise, never median-fallback). If the v4 pkl is absent the
# v3 path above runs UNCHANGED (prod safety until v4 ships).
# ---------------------------------------------------------------------------
HAS_TIME_MODEL_FEATURES = False
tmf = None
try:
    import time_model_features as tmf
    HAS_TIME_MODEL_FEATURES = True
except Exception as _tmf_e:
    log.warning(f"time_model_features import failed — v4 serving unavailable: {_tmf_e}")

ML_MODELS_V4 = None        # {clf_*: [LGBMClassifier], reg_*: LGBMRegressor}
ML_CALIBRATORS_V4 = None   # {clf_*: IsotonicRegression}
ML_MEDIANS_V4 = None
VOL_BASELINE_V4 = None      # {regime: {edges:[...], rate:[...]}} touch rate vs f_vol_60d (holdout)

_model_path_v4 = os.path.join(os.path.dirname(os.path.abspath(__file__)), "time_model_v4.pkl")
if os.path.exists(_model_path_v4):
    # Deliberately OUTSIDE a try/except: a present-but-unserveable v4 artifact
    # must crash the scan loudly rather than silently degrade (contract C3).
    if not HAS_TIME_MODEL_FEATURES:
        raise RuntimeError(
            "time_model_v4.pkl is present but time_model_features could not be "
            "imported — refusing to serve v4 with an unverifiable feature spec"
        )
    import joblib as _joblib_v4
    _v4_data = _joblib_v4.load(_model_path_v4)
    if list(_v4_data.get("features") or []) != list(tmf.FEATURES_V4):
        raise RuntimeError(
            f"time_model_v4.pkl features != FEATURES_V4 "
            f"(spec {tmf.FEATURE_SPEC_VERSION}): pkl has "
            f"{len(_v4_data.get('features') or [])} features, spec has "
            f"{len(tmf.FEATURES_V4)} — refusing to serve (no median fallback)"
        )
    # Same dict structure as v3 (trainer keeps the models_v3/calibrators_v3 keys)
    ML_MODELS_V4 = _v4_data["models_v3"]
    ML_CALIBRATORS_V4 = _v4_data.get("calibrators_v3", {})
    ML_MEDIANS_V4 = _v4_data["medians"]
    # Vol-adjusted-edge baseline: touch rate vs realized vol from the v4 holdout
    # (shipped in time_model_v4_meta.json). Absent -> edges serve as None.
    try:
        _meta_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "time_model_v4_meta.json")
        with open(_meta_path) as _mf:
            VOL_BASELINE_V4 = json.load(_mf).get("vol_baseline")
    except Exception as _e:
        log.warning(f"vol_baseline load failed (edges will be null): {_e}")
        VOL_BASELINE_V4 = None
    ML_MODEL_VERSION = "v4"
    HAS_ML_MODEL = True
    log.info(f"ML v4 loaded: {len(tmf.FEATURES_V4)} features "
             f"(spec {tmf.FEATURE_SPEC_VERSION}), "
             f"{len(ML_MODELS_V4)} sub-models, "
             f"trained_at={_v4_data.get('trained_at', '?')}")


def _build_ml_feature_vector(stock) -> Optional[np.ndarray]:
    """Build feature vector from a Stock object for ML prediction.

    v3-LEGACY ONLY (kept verbatim for the fallback path while v4 ships).
    The v4 path never calls this — it builds features via
    time_model_features.compute_symbol_features/compute_cross_sectional_features,
    which fixes the wrong wirings here (e.g. f_sector_momentum fed a 0-1
    score instead of raw sector-median 3m returns, f_op_margin fed
    net_margin, opt_* pinned 0.0 by the predict-before-enrichment ordering).
    Returns None if model unavailable."""
    if not HAS_ML_MODEL or ML_FEATURES is None:
        return None
    try:
        factors = stock.factor_scores if hasattr(stock, 'factor_scores') else {}
        row = {}

        # Technical features from factor_scores
        tech_map = {
            "f_momentum_20d": "momentum_20d",
            "f_trend_strength": "trend_strength",
            "f_rsi": "rsi",
            "f_prox_raw": "prox_raw",
            "f_quality": "quality",
            "f_upside": "upside",
            "f_analyst": "analyst",
            "f_sector_momentum": "sector_momentum",
            "f_institutional_flow": "institutional_flow",
            "f_insider": "insider",
            "f_catalyst": "catalyst",
            "f_earnings": "earnings",
            "f_bull_score_raw": "bull_score_raw",
        }
        for feat_name, factor_key in tech_map.items():
            row[feat_name] = factors.get(factor_key)

        # Fundamental features
        fund = getattr(stock, '_fund_features', {})
        for k, v in fund.items():
            row[k] = v

        # Options features (from Massive enrichment, live at inference)
        row["opt_atm_iv"] = getattr(stock, 'options_iv_current', None) or 0.0
        row["opt_skew_25d"] = getattr(stock, 'options_skew_25d', None) or 0.0
        row["opt_total_oi"] = getattr(stock, 'options_total_open_interest', None) or 0.0
        row["opt_volume_to_oi"] = 0.0  # not available live; uses median fill
        row["opt_net_gamma"] = 0.0     # not available live; uses median fill
        row["opt_atm_vega"] = 0.0
        row["opt_atm_theta"] = 0.0

        # Engineered features
        rsi = row.get("f_rsi")
        mom = row.get("f_momentum_20d")
        roe = row.get("f_roe")
        pb = row.get("f_pb")
        rev_g = row.get("f_rev_growth")
        quality = row.get("f_quality")
        prox = row.get("f_prox_raw")

        if rsi is not None and quality is not None:
            row["f_rsi_x_quality"] = (100 - rsi) / 100 * quality
        if rsi is not None and rev_g is not None:
            row["f_rsi_x_revgrow"] = (100 - rsi) / 100 * min(rev_g, 2.0)
        if roe is not None and pb is not None and pb > 0:
            row["f_roe_over_pb"] = roe / pb
        if mom is not None:
            row["f_momentum_abs"] = abs(mom)
        if prox is not None:
            row["f_drawdown"] = 1.0 - prox

        # Build numpy vector in feature order
        vec = []
        for f in ML_FEATURES:
            val = row.get(f)
            if val is None:
                val = ML_MEDIANS.get(f, 0)
            vec.append(float(val))

        X = np.array([vec], dtype=np.float32)
        X = np.clip(X, -100, 100)
        return X
    except Exception as e:
        log.debug(f"ML feature build failed for {getattr(stock, 'symbol', '?')}: {e}")
        return None


def predict_hit_prob(stock) -> float:
    """Predict P(+20% daily high in 4 weeks) — backward-compatible single float.
    Uses v3 clf_20pct_30d if available, else v2 ensemble. Returns 0.0 if unavailable."""
    if not HAS_ML_MODEL or ML_MODELS is None:
        return 0.0
    try:
        X = _build_ml_feature_vector(stock)
        if X is None:
            return 0.0

        probs = [m.predict_proba(X)[0, 1] for m in ML_MODELS]
        raw_prob = sum(probs) / len(probs)

        if ML_CALIBRATOR is not None:
            calibrated = ML_CALIBRATOR.predict([raw_prob])[0]
            return round(float(calibrated), 4)
        return round(float(raw_prob), 4)
    except Exception as e:
        log.debug(f"ML predict failed for {getattr(stock, 'symbol', '?')}: {e}")
        return 0.0


def predict_time_model_v3(stock) -> dict:
    """Predict all v3 targets: P(touch +10/20%) at 30/60d + max drawdown.
    Returns dict with all predictions, or empty dict if v3 model unavailable."""
    result = {
        "hit_10pct_30d": 0.0,
        "hit_10pct_60d": 0.0,
        "hit_20pct_30d": 0.0,
        "hit_20pct_60d": 0.0,
        "expected_dd_30d": 0.0,
        "expected_dd_60d": 0.0,
    }
    if ML_MODEL_VERSION != "v3" or not ML_MODELS_V3:
        return result
    try:
        X = _build_ml_feature_vector(stock)
        if X is None:
            return result

        # Classification targets
        for key in ["clf_10pct_30d", "clf_10pct_60d", "clf_20pct_30d", "clf_20pct_60d"]:
            models = ML_MODELS_V3.get(key)
            cal = ML_CALIBRATORS_V3.get(key) if ML_CALIBRATORS_V3 else None
            if not models:
                continue
            if isinstance(models, list):
                probs = [m.predict_proba(X)[0, 1] for m in models]
                raw = sum(probs) / len(probs)
            else:
                raw = models.predict_proba(X)[0, 1]
            if cal is not None:
                raw = float(cal.predict([raw])[0])
            out_key = key.replace("clf_", "hit_")
            result[out_key] = round(raw, 4)

        # Regression targets (output is absolute drawdown %)
        for key in ["reg_dd_30d", "reg_dd_60d"]:
            model = ML_MODELS_V3.get(key)
            if model is None:
                continue
            dd = float(model.predict(X)[0])
            out_key = key.replace("reg_", "expected_")
            result[out_key] = round(-abs(dd), 2)  # negative convention

        return result
    except Exception as e:
        log.debug(f"v3 predict failed for {getattr(stock, 'symbol', '?')}: {e}")
        return result


def _vol_adj_edge(regime: str, p, vol):
    """Model touch-prob minus the vol-only baseline touch rate at this realized
    vol (f_vol_60d, from the v4 holdout). Positive = the model ranks the stock
    ABOVE its vol peers -> non-vol setup quality is doing the work. None when the
    baseline or vol is unavailable."""
    vb = (VOL_BASELINE_V4 or {}).get(regime)
    if not vb or vol is None or p is None:
        return None
    try:
        import bisect
        i = bisect.bisect_right(vb["edges"], float(vol))
        return round(float(p) - vb["rate"][i], 4)
    except Exception:
        return None


def predict_time_model_v4(features: dict) -> tuple[dict, int]:
    """Predict all v4 targets from a shared-builder feature dict.

    Same output shape as predict_time_model_v3 (hit_10pct_30d, hit_10pct_60d,
    hit_20pct_30d, hit_20pct_60d, expected_dd_30d, expected_dd_60d) plus the
    count of median-imputed features (build_vector's missing list) so the
    calibration tracker can persist per-signal imputation (ml_imputed_n).
    """
    result = {
        "hit_10pct_30d": 0.0,
        "hit_10pct_60d": 0.0,
        "hit_20pct_30d": 0.0,
        "hit_20pct_60d": 0.0,
        "expected_dd_30d": 0.0,
        "expected_dd_60d": 0.0,
    }
    if ML_MODEL_VERSION != "v4" or not ML_MODELS_V4:
        return result, 0

    X, missing = tmf.build_vector(features, ML_MEDIANS_V4)

    # Classification targets — models_v3-style deploy models + isotonic cals
    for key in ["clf_10pct_30d", "clf_10pct_60d", "clf_20pct_30d", "clf_20pct_60d"]:
        models = ML_MODELS_V4.get(key)
        cal = ML_CALIBRATORS_V4.get(key) if ML_CALIBRATORS_V4 else None
        if not models:
            continue
        if isinstance(models, list):
            probs = [m.predict_proba(X)[0, 1] for m in models]
            raw = sum(probs) / len(probs)
        else:
            raw = models.predict_proba(X)[0, 1]
        if cal is not None:
            raw = float(cal.predict([raw])[0])
        result[key.replace("clf_", "hit_")] = round(float(raw), 4)

    # Regression targets (output is absolute drawdown %)
    for key in ["reg_dd_30d", "reg_dd_60d"]:
        model = ML_MODELS_V4.get(key)
        if model is None:
            continue
        dd = float(model.predict(X)[0])
        result[key.replace("reg_", "expected_")] = round(-abs(dd), 2)

    return result, len(missing)


def _build_symbol_raw_inputs_v4(s):
    """Assemble a time_model_features.SymbolRawInputs for one Stock from the
    raw inputs stashed during the scan (chart bars + raw FMP statements from
    pass 1, option chain + ATM-IV history from the Massive/ThetaData
    enrichment). Returns None when there is no usable bar history."""
    ml_in = getattr(s, "_ml_inputs", None) or {}
    bars = ml_in.get("daily_bars") or []
    if not bars:
        return None
    asof = str(bars[-1].get("date") or "")[:10]
    if not asof:
        return None
    stmts = ml_in.get("statements") or {}
    return tmf.SymbolRawInputs(
        symbol=s.symbol,
        asof_date=asof,
        price=float(s.price or 0.0),
        daily_bars=bars,
        income_annual=stmts.get("income") or [],
        balance_annual=stmts.get("balance") or [],
        cashflow_annual=stmts.get("cashflow") or [],
        key_metrics_annual=stmts.get("key_metrics") or [],
        option_chain=getattr(s, "_ml_opt_chain", None),
        atm_iv_history=getattr(s, "_ml_iv_history", None),
    )


_V4_RANK_FEATURES = ("f_rsi_rank", "f_pb_rank", "f_rev_growth_rank",
                     "f_roe_rank", "f_upside_rank")


def run_v4_ml_predictions(stocks: list) -> None:
    """v4 serving pass — runs AFTER the Massive/ThetaData options enrichment
    (pipeline order fix: opt_atm_* / f_opt_iv_* now come from the real chain
    instead of the pre-enrichment 0.0 defaults).

    (a) per-symbol features via the shared builder, (b) one cross-sectional
    rank pass over the US-listed scan universe, (c) predict the pass-2
    ENRICHED cohort only and set the same Stock keys as the v3 path."""
    if ML_MODEL_VERSION != "v4" or not HAS_ML_MODEL:
        return

    try:
        # (a) per-symbol features
        per_symbol: dict = {}
        for s in stocks:
            try:
                raw = _build_symbol_raw_inputs_v4(s)
                if raw is None:
                    continue
                per_symbol[s.symbol] = tmf.compute_symbol_features(raw)
            except Exception as e:
                log.debug(f"v4 feature build failed for {s.symbol}: {e}")

        # (b) cross-sectional ranks — US-listed symbols only (no '.' in symbol),
        # matching the v4 training grid universe restriction.
        us = {sym: f for sym, f in per_symbol.items() if "." not in sym}
        sector_by_symbol = {s.symbol: (s.sector or "Unknown")
                            for s in stocks if s.symbol in us}
        n_us = len(us)
        if n_us >= tmf.MIN_CROSS_SECTION:
            per_symbol.update(tmf.compute_cross_sectional_features(us, sector_by_symbol))
        elif n_us >= 100:
            log.warning(f"v4 cross-section: only {n_us} US symbols "
                        f"(< {tmf.MIN_CROSS_SECTION}) — computing ranks over the "
                        f"partial universe; rank features may be noisier than training")
            per_symbol.update(tmf.compute_cross_sectional_features(
                us, sector_by_symbol, min_n=n_us))  # relax guard via param, no monkeypatch
        else:
            log.warning(f"v4 cross-section DEGENERATE: {n_us} US symbols (< 100) — "
                        f"median-filling rank features at 0.5; f_sector_momentum "
                        f"left to training-median imputation. Decile assignments "
                        f"for this scan are LOW CONFIDENCE.")
            for feats in per_symbol.values():
                for rf in _V4_RANK_FEATURES:
                    feats[rf] = 0.5

        # (c) predict — pass-2 ENRICHED cohort ONLY. The legacy signal_tracker
        # stages every stock with prob>0 (sized for the ~30-575 enriched
        # cohort); predicting the whole universe would stage ~2,300/night.
        # Un-enriched stocks keep prob 0.0 / dd defaults exactly like the v3
        # path. The rank pass above still ran over the full US cross-section.
        n_pred = 0
        total_imputed = 0
        p_sum = {"hit_10pct_30d": 0.0, "hit_10pct_60d": 0.0,
                 "hit_20pct_30d": 0.0, "hit_20pct_60d": 0.0}
        p_max = dict(p_sum)
        for s in stocks:
            if not getattr(s, "_enriched", False):
                continue
            feats = per_symbol.get(s.symbol)
            if feats is None:
                continue
            try:
                preds, n_imputed = predict_time_model_v4(feats)
            except Exception as e:
                log.debug(f"v4 predict failed for {s.symbol}: {e}")
                continue
            s.hit_prob_10pct_30d = preds["hit_10pct_30d"]
            s.hit_prob_10pct_60d = preds["hit_10pct_60d"]
            s.hit_prob_30d = preds["hit_20pct_30d"]
            s.hit_prob_60d = preds["hit_20pct_60d"]
            s.expected_dd_30d = preds["expected_dd_30d"]
            s.expected_dd_60d = preds["expected_dd_60d"]
            # vol-adjusted edge: model prob minus the vol-only touch baseline
            _fv = feats.get("f_vol_60d")
            s.vol_adj_edge_30d = _vol_adj_edge("p10_30", preds["hit_10pct_30d"], _fv)
            s.vol_adj_edge_60d = _vol_adj_edge("p20_60", preds["hit_20pct_60d"], _fv)
            s.hit_prob = preds["hit_20pct_30d"]  # legacy alias = clf_20pct_30d
            s.ml_imputed_n = n_imputed
            total_imputed += n_imputed
            n_pred += 1
            for k in p_sum:
                p_sum[k] += preds[k]
                p_max[k] = max(p_max[k], preds[k])

        if n_pred:
            log.info("v4 ML summary: n_predicted=%d | %s | imputed features total=%d (avg %.1f/stock)"
                     % (n_pred,
                        ", ".join(f"{k}: mean={p_sum[k] / n_pred:.3f} max={p_max[k]:.3f}"
                                  for k in p_sum),
                        total_imputed, total_imputed / n_pred))
        else:
            log.warning("v4 ML summary: 0 stocks predicted (no usable feature inputs)")
    finally:
        # Drop the per-stock ML stashes before output — ALWAYS, even when the
        # pass dies mid-flight (vars(s) feeds signal_tracker, so leaked
        # stashes would balloon its payload).
        for s in stocks:
            for attr in ("_ml_inputs", "_ml_opt_chain", "_ml_iv_history",
                         "_raw_statements", "_enriched"):
                if hasattr(s, attr):
                    delattr(s, attr)


# Portfolio state path (GCS or local)
PORTFOLIO_STATE = os.environ.get("PORTFOLIO_STATE", "portfolio_state.json")

# ---------------------------------------------------------------------------
# FMP API Client — all stable endpoints use ?symbol= query params
# ---------------------------------------------------------------------------

def fmp(endpoint: str, params: dict = None) -> Optional[list]:
    """Call FMP stable API. Returns list or None."""
    if os.environ.get("FMP_OFFLINE", "").lower() in ("1", "true", "yes"):
        log.warning(f"FMP call bypassed (offline mode): {endpoint}")
        return None
    time.sleep(RATE_LIMIT)
    url = f"{FMP}/{endpoint}"
    p = {"apikey": FMP_KEY}
    if params:
        p.update(params)
    try:
        r = requests.get(url, params=p, timeout=20)
        if r.status_code != 200:
            # v7.2.2 Apr 22: expanded diagnostic. When we get a non-200 we log
            # the full URL (apikey redacted) and a longer response body slice
            # so we can distinguish between "endpoint doesn't exist" (404 with
            # HTML or JSON error body) vs "wrong params" (400 with error msg)
            # vs "key lacks permission" (403) vs "rate limited" (429).
            redacted_url = r.url.replace(FMP_KEY, "***REDACTED***") if FMP_KEY else r.url
            log.warning(
                f"FMP {r.status_code}: {endpoint} → body={r.text[:300]!r} "
                f"url={redacted_url}"
            )
            return None
        data = r.json()
        if isinstance(data, dict) and "Error Message" in data:
            log.warning(f"FMP error: {endpoint} → {data['Error Message'][:80]}")
            return None
        if isinstance(data, dict):
            return [data]
        return data if isinstance(data, list) else None
    except Exception as e:
        log.warning(f"FMP exception {endpoint}: {e}")
        return None

# ---------------------------------------------------------------------------
# Data Model
# ---------------------------------------------------------------------------

# ── G4: Sector-methodology applicability ────────────────────────────────────
# Financial-sector companies (banks, insurance, REITs) use fundamentally
# different accounting — earnings-based DCF/EPV/Graham don't apply.
# classify once, reuse everywhere.
def _norm_industry(ind: str) -> str:
    """Lowercase + canonicalize the dash separator. FMP emits e.g. 'Insurance - Brokers'
    (spaced hyphen) while the curated sets use an em-dash, so the old exact-match path
    never matched any FMP string. Collapse any dash variant (with surrounding spaces)
    to a single em-dash so both sides agree."""
    ind = (ind or "").lower().strip()
    return re.sub(r"\s*[—–\-]\s*", "—", ind)

_FINANCIAL_INDUSTRIES = {
    "banks", "banks—diversified", "banks—regional", "credit services",
    "financial conglomerates", "financial data & stock exchanges",
    "asset management", "capital markets", "mortgage finance",
    "financial—credit services", "financial—conglomerates",
}
# NOTE: insurance BROKERS are deliberately NOT in this set — see _sector_class.
# Brokers are fee-based and valued like operating companies.
_INSURANCE_INDUSTRIES = {
    "insurance—diversified", "insurance—life", "insurance—property & casualty",
    "insurance—reinsurance", "insurance—specialty",
}
_REIT_INDUSTRIES = {
    "reit—diversified", "reit—healthcare facilities", "reit—hotel & motel",
    "reit—industrial", "reit—mortgage", "reit—office", "reit—residential",
    "reit—retail", "reit—specialty",
}
_UTILITY_INDUSTRIES = {
    "utilities—diversified", "utilities—independent power producers",
    "utilities—regulated electric", "utilities—regulated gas",
    "utilities—regulated water", "utilities—renewable",
}

# Pre-normalize the curated sets so membership tests match FMP's dash convention
# regardless of which dash the literals above happen to use.
_FINANCIAL_INDUSTRIES_N = frozenset(_norm_industry(x) for x in _FINANCIAL_INDUSTRIES)
_INSURANCE_INDUSTRIES_N = frozenset(_norm_industry(x) for x in _INSURANCE_INDUSTRIES)
_REIT_INDUSTRIES_N      = frozenset(_norm_industry(x) for x in _REIT_INDUSTRIES)
_UTILITY_INDUSTRIES_N   = frozenset(_norm_industry(x) for x in _UTILITY_INDUSTRIES)

FINANCIAL_SECTORS = {"Financial Services", "Real Estate", "Utilities"}
INSURANCE_KEYWORDS = ("insurance", "insurer", "reinsur", "assurance")

def _sector_class(s) -> str:
    """Classify a company's industry/sector into a methodology-gating bucket.
    Accepts a string (industry name) or a Stock-like object with .sector/.industry.
    Single code path so the string and object forms cannot diverge.
    """
    if isinstance(s, str):
        sec, ind = "", _norm_industry(s)
    else:
        sec = (getattr(s, "sector", "") or "").strip()
        ind = _norm_industry(getattr(s, "industry", "") or "")

    # Insurance BROKERS are fee-based intermediaries with ordinary operating-company
    # economics (no float / no reserves) — earnings-based methods apply, so classify
    # them operating, not insurance. CRVL/CorVel is FMP-tagged 'Insurance - Brokers'
    # but is a claims-services firm; AON/MMC/WTW are brokers too. This MUST precede
    # the keyword net below (which would otherwise catch the 'insurance' substring).
    if "insurance" in ind and "broker" in ind:
        return "operating"

    if ind in _INSURANCE_INDUSTRIES_N:
        return "insurance"
    if ind in _REIT_INDUSTRIES_N:
        return "reit"
    if ind in _UTILITY_INDUSTRIES_N:
        return "utility"
    if ind in _FINANCIAL_INDUSTRIES_N:
        return "financial"

    # Keyword safety net for risk-bearing insurers whose exact industry string is not
    # in the curated set (brokers already handled above).
    if any(k in ind for k in INSURANCE_KEYWORDS):
        return "insurance"

    # Sector-level fallback
    if sec == "Real Estate":
        return "reit"
    if sec == "Utilities":
        return "utility"
    if sec == "Financial Services":
        return "financial"
    return "operating"

METHOD_SECTOR_APPLICABILITY = {
    # method_key:            {operating, financial, insurance, reit, utility}
    "dcf_fcff":             {"operating": True, "financial": False, "insurance": False, "reit": False, "utility": True},
    "rd_capitalized_dcf":   {"operating": True, "financial": False, "insurance": False, "reit": False, "utility": False},
    "owner_earnings":       {"operating": True, "financial": False, "insurance": False, "reit": True,  "utility": True},
    "epv":                  {"operating": True, "financial": False, "insurance": False, "reit": False, "utility": True},
    "iv15_deep_value":      {"operating": True, "financial": False, "insurance": False, "reit": False, "utility": False},
    "graham_revised":       {"operating": True, "financial": False, "insurance": False, "reit": True,  "utility": True},  # RC3-A: Graham EPS×(8.5+2g) is meaningless on financial/insurer EPS — drop both
    "earnings_yield_gap":   {"operating": True, "financial": True,  "insurance": True,  "reit": True,  "utility": True},
    # Phase 10f/10a-2 (2026-06): EV = mcap + net debt is ill-defined for banks and
    # risk-bearing insurers (deposits/float are operating inputs, not acquisition
    # debt), so EV-based multiples are excluded there. REIT/utility stay eligible.
    "acquirers_multiple":   {"operating": True, "financial": False, "insurance": False, "reit": True,  "utility": True},
    "ev_gp":                {"operating": True, "financial": False, "insurance": False, "reit": True,  "utility": True},
    # `ev_gross_profit` is (despite the legacy key) the Novy-Marx GP/Assets QUALITY
    # rank, not an EV multiple — applicable everywhere (Phase 10a-1 relabel).
    "ev_gross_profit":      {"operating": True, "financial": True,  "insurance": True,  "reit": True,  "utility": True},
}

def _methodology_applicable(method_key: str, sector_class: str) -> bool:
    return METHOD_SECTOR_APPLICABILITY.get(method_key, {}).get(sector_class, True)


@dataclass
class Stock:
    symbol: str = ""
    price: float = 0.0
    currency: str = "USD"

    # v7.2: exchange/country/sector (populated from company-screener at universe build)
    exchange: str = ""        # e.g. "NYSE", "NASDAQ", "XETRA", "LSE"
    country: str = ""         # ISO-2 e.g. "US", "DE", "GB", "NL"
    sector: str = ""          # e.g. "Healthcare", "Technology"
    industry: str = ""        # e.g. "Semiconductors"
    theme: str = ""           # SpeculAIr Modern Theme (e.g. "AI & Semiconductors")
    company_name: str = ""    # human-readable name from FMP company-screener
                              # (used by frontend name search; May 2026 v1.2)

    # Quote
    sma50: float = 0.0
    sma200: float = 0.0
    year_high: float = 0.0
    year_low: float = 0.0
    market_cap: float = 0.0
    volume: int = 0

    # Technicals (computed from OHLCV)
    rsi: float = 50.0
    macd_signal: str = ""
    adx: float = 0.0
    bb_pct: float = 0.5
    stoch_rsi: float = 50.0
    obv_trend: str = ""
    bull_score: int = 0

    # Analyst
    target: float = 0.0
    upside: float = 0.0
    grade_buy: int = 0
    grade_total: int = 0
    grade_score: float = 0.5
    eps_beats: int = 0
    eps_total: int = 0

    # PT revision velocity (v8 Smart Money, May 11 2026): 60d % delta in
    # analyst PT consensus, derived from rolling GCS cache. None when no
    # 60d history exists yet (first 60 days after deploy, or stocks with
    # gaps). Both fields parallel: raw value for display, banded score
    # 0..1 for Smart Money composite.
    pt_velocity_60d: Optional[float] = None
    pt_velocity_score: Optional[float] = None
    # Analyst PT breadth (2026-07-08 thin-consensus fuse). Declared 2026-07-17 — these were
    # assigned as dynamic attrs (asdict() silently drops those, same bug class as consensus_fv),
    # so the fuse's disclosure fields never reached latest_global.json. The neglect-orphan
    # intake's coverage-desert leg keys off target_analyst_count == 0.
    target_analyst_count: Optional[int] = None
    target_year_avg: Optional[float] = None

    # Value / Buffett
    revenue_cagr_3y: float = 0.0
    eps_cagr_3y: float = 0.0
    roe_avg: float = 0.0
    roe_consistent: bool = False
    roic_avg: float = 0.0
    gross_margin: float = 0.0
    gross_margin_trend: str = ""
    piotroski: int = 0
    altman_z: float = 0.0
    dcf_value: float = 0.0
    owner_earnings_yield: float = 0.0
    intrinsic_buffett: float = 0.0
    intrinsic_avg: float = 0.0
    margin_of_safety: float = 0.0
    value_score: float = 0.0
    p_s: float = 0.0  # Price/Sales ratio (latest annual): local_price / revenue_per_share

    # New v6 fields
    insider_buy_ratio: float = 0.0    # acquired/disposed ratio (recent 2 quarters)
    insider_net_buys: int = 0         # net purchase transactions
    insider_score: float = 0.5        # 0-1

    inst_holders_change: float = 0.0  # QoQ change in holder count
    inst_accumulation: float = 0.0    # net shares accumulated
    inst_score: float = 0.5           # 0-1

    transcript_sentiment: float = 0.0 # -1 to 1
    transcript_summary: str = ""
    transcript_score: float = 0.5     # 0-1

    news_sentiment: float = 0.0      # -1 to 1
    news_score: float = 0.5          # 0-1

    proximity_52wk: float = 0.5      # 0 = at low, 1 = at high
    proximity_score: float = 0.5     # 0-1

    catastrophe_score: float = 1.0   # 1 = no catastrophe, 0 = full divergence

    # Earnings momentum (separate from eps_beats)
    earnings_momentum: float = 0.0   # trend in EPS surprises
    earnings_score: float = 0.5      # 0-1

    # Upside (enhanced)
    upside_score: float = 0.0        # 0-1

    # NEW v7: Quality factor
    quality_score: float = 0.0       # 0-1 (Piotroski + Altman Z + ROE + ROIC + GM)

    # NEW v7: Catalyst factor
    catalyst_score: float = 0.5      # 0-1 (earnings calendar + news events + analyst moves)
    catalyst_flags: list = field(default_factory=list)
    has_catalyst: bool = False
    days_to_earnings: int = -1

    # signal field removed v1.2 (May 2026): BUY/HOLD/SELL semantics unused
    # by runners (which sort by composite). Cohort signals are preserved:
    # signal_momentum, signal_compounder_us, signal_compounder_global.
    # Fallen-Angel cohort uses fallen_angel_flag (bool) instead of a signal.
    classification: str = ""
    reasons: list = field(default_factory=list)

    # ─── v8 fields (Apr 2026) ─────────────────────────────────────────
    # Margin-based quality components (computed from income + cashflow stmts)
    net_margin: float = 0.0          # netIncome / revenue, TTM
    fcf_margin: float = 0.0          # freeCashFlow / revenue, TTM
    # Growth — TTM YoY and 3-year CAGR for the three core metrics
    revenue_yoy: float = 0.0
    eps_yoy: float = 0.0
    fcf_yoy: float = 0.0
    fcf_cagr_3y: float = 0.0
    # Valuation ratios
    p_fcf: float = 0.0               # price / FCF per share
    earnings_yield: float = 0.0      # 1/PE; eps / price
    # Forward intrinsic from BVPS projection (already computed in get_value)
    intrinsic_bvps: float = 0.0
    bvps_recent_cagr: float = 0.0    # 3yr BVPS CAGR (used in projection)
    bvps_consistency: float = 0.0    # fraction of YoY BVPS-positive periods
    bvps_upside: float = 0.0         # display-only: BVPS-only upside %
    intrinsic_upside: float = 0.0    # Buffett 5y MoS at 10% hurdle (replaces old BVPS-blend method)
    # v8 reversal score for Fallen Angel mode
    reversal_score: int = 0

    # ─── Buffett 5-year valuation (May 2026) ─────────────────────────
    # Replaces the old BVPS-only projection. Two-method dispatch based on
    # whether BVPS×ROE compounding matches reality (capital-intensive) or
    # has decoupled (capital-light, use direct EPS CAGR).
    buffett_method: str = ""              # "bvps_roe" | "eps_cagr" | "fallback_analyst"
    buffett_g_assumed: float = 0.0        # growth rate used (clipped)
    buffett_roe_assumed: float = 0.0      # ROE used (Method A only)
    buffett_pe_median: float = 0.0        # median P/E used for terminal multiple
    buffett_eps_5y: float = 0.0           # projected EPS 5 years out
    buffett_future_price: float = 0.0     # = eps_5y × pe_median
    buffett_fair_value: float = 0.0       # discounted to today at 10% hurdle
    buffett_evaluated: bool = False
    buffett_fallback_reason: str = ""     # populated when gate fails
    # Track record arrays (11 years, oldest→newest) for stock-page tab
    buffett_history: dict = field(default_factory=dict)
    # v8 5-factor composite — populated by compute_composite_v8
    factors_v8: dict = field(default_factory=dict)
    mode: str = "momentum"           # "momentum" | "fallen_angel" — drives reversal vs bull score
    # ─── Option B (Apr 2026): dual-mode composites for UI toggle ─────
    # Both modes computed for every stock so frontend can toggle without
    # re-scanning. `composite` defaults to momentum view (matches existing
    # screener table sort). Each mode also retains its own factors dict
    # for the 5-axis radar.
    factors_v8_momentum: dict = field(default_factory=dict)
    factors_v8_fallen_angel: dict = field(default_factory=dict)

    # ─── 9 Valuation Methodologies fields (May 2026) ──────────────────
    rd_capitalized_dcf: float = 0.0
    owner_earnings: float = 0.0
    epv_value: float = 0.0
    graham_revised: float = 0.0
    iv15_deep_value: float = 0.0

    dcf_fcff_mos: float = -1.0
    earnings_yield_gap_mos: float = -1.0
    ev_gross_profit_mos: float = -1.0
    rd_capitalized_dcf_mos: float = -1.0
    owner_earnings_mos: float = -1.0
    epv_mos: float = -1.0
    graham_revised_mos: float = -1.0
    acquirers_multiple_mos: float = -1.0
    iv15_deep_value_mos: float = -1.0
    ev_gp_mos: float = -1.0     # Phase 10a-2: TRUE EV/Gross Profit (12th basket)

    # 10th/11th baskets (convergence + fundamental momentum). These were assigned
    # as dynamic attrs in save_methodology_picks, which asdict() silently drops —
    # declared here so the per-stock values reach latest_global.json (the stock
    # page's Methodologies tab reads them). Assignment happens in
    # save_methodology_picks BEFORE save_scan_to_gcs serializes the rows.
    consensus_fv: float = 0.0     # convergence: median of up to 11 FV estimates
    consensus_mos: float = -1.0   # -1.0 = did not qualify (agreement/MoS/history floors)
    momentum_mos: float = -1.0    # fundamental-momentum composite score (NOT a MoS); -1.0 = out of scope/gated
    momentum_fv: float = 0.0      # analyst target used as the momentum basket's FV

    net_debt_local: float = 0.0
    ebit_local: float = 0.0
    depreciation_local: float = 0.0
    net_debt: float = 0.0
    ebit: float = 0.0
    depreciation: float = 0.0
    gross_profit: float = 0.0
    total_assets: float = 0.0
    eps_latest: float = 0.0
    fx_to_report: float = 1.0
    fx_to_price: float = 1.0
    gp_ta: float = 0.0
    ey_gap: float = 0.0
    acquirers_multiple: float = 999.0
    ev_gp: float = 999.0        # Phase 10a-2: (market_cap + net_debt) / gross_profit

    # G1: cyclical-peak normalization
    cycle_flag: str = "NORMAL"          # NORMAL | PEAK_CYCLE | TROUGH_CYCLE | INSUFFICIENT_HISTORY
    peak_margin_sigma: float = 0.0      # latest op margin vs own multi-year mean, in std devs
    norm_scale: float = 1.0             # normalized_ebit / smoothed_ebit (1.0 = no distortion)

    # G2a: structural break / history sufficiency
    years_history: int = 99             # count of standalone annual statements used (99 = safe default)
    structural_break: bool = False      # ipoDate within N years OR share-count discontinuity
    structural_break_reason: str = ""   # e.g. "ipo_2024-02" | "share_count_jump_2025" | ""
    # Basket audit 2026-11-13, fix 3 (declared fields so asdict() keeps them in the scan JSON):
    statement_shares: float = 0.0       # diluted weighted shares from the latest annual statement
    share_count_ratio: Optional[float] = None   # statement_shares / (market value / price); None = not checkable
    basket_exclusion: str = ""          # non-empty = barred from every basket, with the reason
    ipo_date: str = ""                  # from FMP company profile

    # G3: growth / terminal sanity
    forward_eps_growth: float = 0.0     # consensus forward trajectory; negative = decline
    iv15_nogrowth_agreement: bool = True   # IV15 deep-value agrees with no-growth check
    iv15_saturated: bool = False        # IV15 MOS pegged at the 0.95 clamp

    # G4: sector-methodology applicability
    sector_class: str = "operating"     # "operating" | "financial" | "insurance" | "reit" | "utility"
    methodology_applicable: bool = True # is THIS methodology valid for THIS sector_class?

    # ML probability prediction (GBM model, P(+10% in 60d))
    # Apr 2026: still computed and written to JSON for diagnostic purposes,
    # but no longer rendered on the dashboard. The LTR investigation showed
    # per-stock probabilities aren't trustworthy at the 0.65 AUC ceiling.
    # The Smart Money Score below is the heuristic the dashboard surfaces
    # in its place.
    hit_prob: float = 0.0            # 0-1, from trained model; 0 if model not loaded

    # v3 multi-target time model predictions (May 2026)
    hit_prob_10pct_30d: float = 0.0  # P(touch +10% in 30 trading days)
    hit_prob_10pct_60d: float = 0.0  # P(touch +10% in 60 trading days)
    hit_prob_30d: float = 0.0        # P(touch +20% in 30 trading days)
    hit_prob_60d: float = 0.0        # P(touch +20% in 60 trading days)
    expected_dd_30d: float = 0.0     # expected max drawdown in 30d (%)
    expected_dd_60d: float = 0.0     # expected max drawdown in 60d (%)
    vol_adj_edge_30d: Optional[float] = None  # p10 minus the vol-only touch baseline (>0 = beats vol)
    vol_adj_edge_60d: Optional[float] = None  # p20 minus the vol-only touch baseline (>0 = beats vol)
    # v4 (June 2026): number of median-imputed features behind this stock's
    # prediction (build_vector missing-list length). None = not v4-predicted.
    # Persisted so the calibration tracker can flag rows predicted off medians.
    ml_imputed_n: Optional[int] = None

    # Smart Money Score (Apr 2026) — LTR-derived weighted factor score.
    # Pass-2 only: institutional_flow + congressional are US-only/pass-2-only
    # data, so this is None for pass-1 rows and non-US stocks.
    smart_money_score: Optional[float] = None
    smart_money_components: dict = field(default_factory=dict)
    smart_money_weight: float = 0.0  # fraction of 1.0 weight evaluated

    # Factor breakdown for transparency
    factor_scores: dict = field(default_factory=dict)

    # v7.1: Factor coverage — how many factors had real data vs defaulting to neutral
    factor_coverage: int = 0               # count of factors with real evaluation (0-10)
    factor_coverage_pct: float = 0.0       # coverage as fraction (0.0-1.0)
    factors_evaluated: list = field(default_factory=list)   # names of factors with real data
    factors_missing: list = field(default_factory=list)     # names of factors with no data

    # v7.2.1 Apr 21: Massive options enrichment (populated for top-30 in Pass 2).
    options_iv_current: float = None
    options_iv_rank: float = None
    options_iv_samples: int = 0
    options_spread: dict = None
    
    # v7.2.3 Apr 22: expanded Options signals
    options_pc_ratio: float = None
    options_pc_oi_ratio: float = None
    options_skew_25d: float = None
    options_total_open_interest: int = None
    options_iv_30d: float = None
    options_iv_60d: float = None
    options_iv_90d: float = None
    options_term_structure: str = None
    options_implied_earnings_move: dict = None

    # Legacy tradier_* aliases removed May 2026 — all consumers now use
    # the options_* field names directly (signal_tracker.py, frontend).
    # Data comes from massive_options.py (Polygon.io), not Tradier.

    # ─── v8 Compounder mode (May 2026, v1.1 May 11) ────────────────────────
    # Universe-rank-based composite. Raw PIT inputs are computed per-stock
    # in get_value(); the score is computed at end of screen() across the
    # qualified cohort. Two parallel cohorts: US-listed and Global.
    #
    # v1.1 changes vs v1.0:
    #   - ROE: 1-yr PIT → 3-yr strict average (cyclical-rebound fix)
    #   - US cohort: SP500-member gate → country=='US' + mcap>=$2B
    #     (FMP's sp500-constituent was missing MRVL; new gate is more robust
    #      and includes mid-caps like ONTO, PENG)
    #   - Field rename for clarity: compounder_score → compounder_score_us
    #
    # roe_compounder:               3-YEAR AVERAGE of (netIncome / equity),
    #                               capped at 1.0 per-year. Requires all 3
    #                               years to have eq > 0 (strict). Universe-
    #                               independent — same for both cohorts.
    # pb_compounder:                local_price / (equity / shares_diluted), 1-yr
    # opmargin_delta_compounder:    (op_income/rev current) − (op_income/rev prior), 1-yr
    # compounder_score_us:          equal-weight blend (ROE/PB-inv/OpMd ranks)
    #                               within US-listed cohort
    # compounder_rank_us:           1-indexed rank within US cohort
    # signal_compounder_us:         "QUALIFIED" | "DISQUALIFIED"
    # compounder_score_global:      same blend, Global cohort (ex Fin/Ins/HC,
    #                               any country, any mcap)
    # compounder_rank_global:       1-indexed rank within Global cohort
    # signal_compounder_global:     "QUALIFIED" | "DISQUALIFIED"
    # fallen_angel_flag:            informational alert — rev_growth >15%,
    #                               RSI<40, composite<0.50, price>$1, vol>100K
    roe_compounder: Optional[float] = None
    pb_compounder: Optional[float] = None
    opmargin_delta_compounder: Optional[float] = None
    compounder_score_us: Optional[float] = None
    compounder_rank_us: Optional[int] = None
    signal_compounder_us: str = "DISQUALIFIED"
    fallen_angel_flag: bool = False

    compounder_score_global: Optional[float] = None
    compounder_rank_global: Optional[int] = None
    signal_compounder_global: str = "DISQUALIFIED"

    # v1.2 (May 2026): per-factor percentile breakdown for the stock detail page
    # Compounder card. Each value is this stock's rank-percentile within its
    # cohort (1.0 = best in cohort on that factor, 0.0 = worst). The composite
    # score is the equal-weight mean of the three. Populated by
    # _rank_compounder_cohort for stocks that qualify; None otherwise.
    cmp_us_roe_pct: Optional[float] = None
    cmp_us_pb_pct: Optional[float] = None
    cmp_us_opd_pct: Optional[float] = None
    cmp_global_roe_pct: Optional[float] = None
    cmp_global_pb_pct: Optional[float] = None
    cmp_global_opd_pct: Optional[float] = None

# ---------------------------------------------------------------------------
# 1. Stock Discovery (unchanged from v5)
# ---------------------------------------------------------------------------

REGIONS = {
    "nasdaq100": [("NASDAQ", None, 5_000_000_000, 100)],
    # v1.2 (May 2026): limits bumped from 500 → 5000 per exchange. FMP's
    # company-screener returns results in an internal order that's not
    # strictly market-cap descending — at limit=500 some $10B+ names like
    # ONTO and ALAB were silently excluded. 5000 effectively captures all
    # of NYSE/NASDAQ ≥$1B. No FMP cost change (one call per exchange).
    "sp500": [
        ("NASDAQ", None, 1_000_000_000, 5000),
        ("NYSE", None, 1_000_000_000, 5000)
    ],
    # 2026-04-23: US mid-cap universes, $2B-$10B market cap.
    # 5-tuples: (exchange, country, min_cap, max_cap, limit).
    # get_symbols below handles both 4-tuple and 5-tuple variants.
    #
    # 2026-04-25: Combined "midcap" region — single scan over NYSE + NASDAQ
    # midcaps. Produces latest_midcap.json which feeds strategy_basket.py.
    # Schedule weekly Mon 06:00 CET via Cloud Scheduler.
    "midcap": [
        ("NYSE",   "US", 2_000_000_000, 10_000_000_000, 300),
        ("NASDAQ", "US", 2_000_000_000, 10_000_000_000, 300),
    ],
    "midcap_nyse":   [("NYSE",   "US", 2_000_000_000, 10_000_000_000, 300)],
    "midcap_nasdaq": [("NASDAQ", "US", 2_000_000_000, 10_000_000_000, 300)],
    # 2026-08-13: Europe widened to every FMP-supported European venue, and two
    # long-standing bugs fixed. Previously this list covered 11 exchanges and
    # produced ~450 names; it now covers 18 and produces ~950.
    #
    #   1. LSE was passed country="UK" — the code FMP uses in available-exchanges
    #      for the *venue*. The company-screener `country` filter matches the
    #      *issuer* country, which FMP reports as ISO-2 "GB". So every LSE call
    #      returned 0 rows and the entire UK market has been silently absent
    #      (the 2026-08-10 scan has 5 GB names, all cross-listings, and no .L
    #      suffix at all). Fixed to "GB" → 62 names.
    #   2. Brussels (BRU), Lisbon (LIS), Dublin (DUB), Vienna (VIE), Warsaw
    #      (WSE), Athens (ATH) and Iceland (ICE) were never configured, so
    #      Euronext Brussels large caps (ABI.BR/AB InBev, KBC, UCB, Ageas,
    #      Solvay, Umicore) could not appear in any scan. Prague (PRA) is
    #      supported by FMP but returns 0 names ≥$1B, so it is left out.
    #
    # CORRECTED 2026-11-13 (basket audit): the EUROPEAN limits below sit above the observed row
    # counts, but several others BIND - the 2026-11-07 scan held exactly 100 SIX, 100 JPX, 200 HKSE,
    # 50 KSC and 50 SAO names. Those lists are "the top N by market value", so a name near the
    # cut-off flickers in and out of the scan. get_symbols now logs a warning whenever a limit
    # binds, and held names are re-scanned regardless (_held_names_to_rescan). Raising a limit
    # grows the universe (run time, vendor calls) and is a deliberate decision, not a bug fix.
    # Market cap is the other gate (there is deliberately no volume filter).
    "europe": [
        ("LSE", "GB", 1_000_000_000, 300),   # was country="UK" → 0 rows
        ("XETRA", "DE", 1_000_000_000, 300), # Lowered floor, higher stock limit (DHER)
        ("PAR", "FR", 1_000_000_000, 300),
        ("AMS", "NL", 1_000_000_000, 100),   # Raised from 500M — filters illiquid B-shares
        ("BRU", "BE", 1_000_000_000, 100),   # NEW — Euronext Brussels
        ("MIL", "IT", 1_000_000_000, 100),
        ("BME", "ES", 1_000_000_000, 100),
        ("SIX", "CH", 1_000_000_000, 100),
        ("STO", "SE", 1_000_000_000, 300),   # Raised from 500M
        ("OSL", "NO", 1_000_000_000, 150),   # Raised from 500M
        ("CPH", "DK", 1_000_000_000, 100),   # Raised from 500M
        ("HEL", "FI", 1_000_000_000, 100),   # Raised from 500M
        ("LIS", "PT", 1_000_000_000, 50),    # NEW — Euronext Lisbon
        ("DUB", "IE", 1_000_000_000, 50),    # NEW — Euronext Dublin
        ("VIE", "AT", 1_000_000_000, 100),   # NEW — Vienna
        ("WSE", "PL", 1_000_000_000, 100),   # NEW — Warsaw
        ("ATH", "GR", 1_000_000_000, 50),    # NEW — Athens
        ("ICE", "IS", 1_000_000_000, 50),    # NEW — Iceland
    ],
    "asia": [
        ("JPX", "JP", 5_000_000_000, 100),
        # HKSE: no country filter — most major HKSE listings are mainland
        # Chinese companies (country=CN) e.g. 9988.HK (BABA), 0700.HK (Tencent),
        # 3690.HK (Meituan), 9618.HK (JD.com). Filtering by country=HK would
        # miss all of them. Limit raised to 200 since this universe is bigger.
        ("HKSE", None, 5_000_000_000, 200),
        ("KSC", "KR", 5_000_000_000, 50),
    ],
    "brazil": [("SAO", "BR", 1_000_000_000, 50)],
    "global": None,  # Will now include EVERY region above
}

# 2026-08-18: THERE IS NO VOLUME FILTER ON THE UNIVERSE QUERY. Do not add one.
#
# FMP's `volume` field is a live intraday counter that it ZEROES after the
# session. The nightly runs at 22:00 UTC, squarely inside that dead window, so
# `volumeMoreThan` rejected almost the entire universe — this is what collapsed
# the scan to 54/75/173/429/521 names on 08-07, 08-11, 08-12, 08-13 and 08-18,
# and it was misdiagnosed for days as FMP flakiness or a lapsed subscription.
#
# Measured at 22:13 UTC on 2026-08-18, same key, same endpoint, same instant:
#   NVDA / AAPL / GOOGL / GOOGL all report  volume = 0
#   NASDAQ/US  volumeMoreThan=100k ->    4 names     no filter ->  917
#   NYSE/US    volumeMoreThan=100k ->   62 names     no filter -> 1189
#   XETRA/DE   volumeMoreThan=20k  ->   12 names     no filter ->  135
#   LSE/GB     (already floor-less) -> 194 names     no filter ->  194  <-- control
# LSE was the accidental control: its floor was set to 0 back on 08-13 for an
# unrelated data defect, and it was the ONLY venue that stayed healthy that
# night. That is the proof — the filter is the cause, not the tape.
#
# batch-quote is zeroed in the same window and exposes no avgVolume, so NO
# live-volume liquidity screen is possible at scan time. Liquidity is carried
# instead by the gates that use STABLE fields: marketCap >= $1B, price > $1,
# isActivelyTrading. Cost of dropping it: universe 3063 -> 3586 (+17%), and it
# now builds identically at any hour of the day.

# v7.2: module-level caches for sector data (populated at scan start, read many times)
SECTOR_MAP: dict[str, str] = {}           # {sym: "Technology"}  from company-screener
INDUSTRY_MAP: dict[str, str] = {}         # {sym: "Semiconductors"} from company-screener
SECTOR_PERF_CACHE: dict[str, float] = {}  # {"Technology": 0.0842}  60d cumulative return
SECTOR_EXCHANGE_MAP: dict[str, str] = {}  # {sym: "NASDAQ"}  needed for sector perf calls
COUNTRY_MAP: dict[str, str] = {}          # {sym: "US"} ISO-2 country code, for filter/display
COMPANY_NAME_MAP: dict[str, str] = {}     # {sym: "NVIDIA Corp"} for frontend name search (v1.2 May 2026)
EARNINGS_CAL_CACHE: dict[str, list] = {}  # {sym: [events]} 90-day forward earnings, populated lazily

# v8 Compounder v1.1 (May 11 2026): SP500_MEMBERS cache + preload_sp500_members()
# removed. The US cohort gate is now country=='US' + market_cap >= $2B + sector
# ex Fin/Ins/HC (see compute_compounder_universe_scores). The prior SP500-member
# gate was abandoned because FMP's sp500-constituent endpoint had data-quality
# issues (e.g. MRVL was missing from its response). The new gate is more robust
# and also includes mid-caps (ONTO, PENG) that the SP500 wouldn't have caught.

# PT revision velocity now uses FMP price-target-summary endpoint directly
# via get_analyst(), dropping the local caching bootstrap.

HELD_RESCAN_MAX = 120      # safety valve: never let a corrupt state file balloon the universe


def _held_names_to_rescan(already: set) -> list:
    """Symbols that are HELD - in last week's baskets or seated in a published book - but absent from
    this week's universe lists. Each is confirmed with the vendor's profile (still trading, priced)
    and gets its sector / exchange / country / name recorded exactly as a screener row would.
    Read-only on GCS. Returns [] when nothing is held outside the lists or the state is unreadable."""
    held = set()
    picks = gcs_download("scans/methodology_picks.json") or {}
    for meth in (picks.get("methodologies") or {}).values():
        for p in (meth.get("picks") or []):
            if isinstance(p, dict) and p.get("symbol"):
                held.add(p["symbol"])
    for path in ("scans/speculair_apex_tracking.json", "scans/speculair_value_tracking.json"):
        trk = gcs_download(path) or {}
        held |= set((trk.get("positions") or {}).keys())
    missing = sorted(s for s in held if s not in already and not _non_ordinary_listing(s))
    if len(missing) > HELD_RESCAN_MAX:
        log.warning(f"  universe: {len(missing)} held names outside the lists - capping the rescan at "
                    f"{HELD_RESCAN_MAX} (check the state files)")
        missing = missing[:HELD_RESCAN_MAX]
    out = []
    for sym in missing:
        prof = fmp("profile", {"symbol": sym})
        d = prof[0] if isinstance(prof, list) and prof else None
        if not d or not d.get("isActivelyTrading", True) or not (d.get("price") or 0) > 0:
            continue                        # genuinely gone - the tracker prices its exit (fix 4)
        if d.get("isEtf") or d.get("isFund"):
            continue
        out.append(sym)
        if d.get("sector"):
            SECTOR_MAP[sym] = d["sector"]
        if d.get("industry"):
            INDUSTRY_MAP[sym] = d["industry"]
        SECTOR_EXCHANGE_MAP[sym] = d.get("exchange") or d.get("exchangeShortName") or ""
        if d.get("country"):
            COUNTRY_MAP[sym] = str(d["country"]).upper()
        if d.get("companyName"):
            COMPANY_NAME_MAP[sym] = d["companyName"]
    return out


def get_symbols(region: str) -> list[str]:
    """Fetch universe of symbols for a region/index using FMP company-screener.
    v7.2: also populates SECTOR_MAP and SECTOR_EXCHANGE_MAP as a side effect."""
    # Targeted custom symbols support for verification protocol
    if "," in region or region.upper() in {"CALM", "BULL", "PLX.PA", "CRVL", "PRG", "JXN", "CS.PA", "ACA.PA", "CMCSA"}:
        return [s.strip().upper() for s in region.split(",")]

    # If "global", iterate through every defined list in REGIONS
    if region == "global":
        syms = []
        # Dynamically include every key that has a list of configs
        for r_name, config in REGIONS.items():
            if config is not None:
                syms.extend(get_symbols(r_name))
        return list(dict.fromkeys(syms))
    # 2026-04-23: "midcap" combined universe — NYSE + NASDAQ $2-10B US.
    if region == "midcap":
        syms = []
        for r in ["midcap_nyse", "midcap_nasdaq"]:
            syms.extend(get_symbols(r))
        return list(dict.fromkeys(syms))

    configs = REGIONS.get(region)
    if configs is None:
        configs = [(region.upper(), None, 1_000_000_000, 50)]

    # v1.2 (May 2026): REQUIRES_ALLOWLIST gate removed (Bruno Option A).
    # The sp500 region used to require strategy_allowlists/sp500.txt at
    # runtime, blocking scans if the file was missing. With allowlists
    # retired entirely, that check is dead.

    # 2026-05-05: sectors hard-excluded for the sp500 momentum universe.
    # Per v1.0 strategy: no Financials, no Insurance, no REITs, no Utilities.
    # Applied as a defense-in-depth strip *after* FMP returns results, in
    # addition to the allowlist intersection below.
    EXCLUDED_SECTORS = {"Financial Services", "Real Estate", "Utilities"}

    symbols = []
    for cfg_tuple in configs:
        # 2026-04-23: support both 4-tuple (existing: exchange, country,
        # min_cap, limit) and 5-tuple (new: exchange, country, min_cap,
        # max_cap, limit). Added for midcap universes ($2B-$10B band).
        if len(cfg_tuple) == 5:
            exchange, country, min_cap, max_cap, limit = cfg_tuple
        else:
            exchange, country, min_cap, limit = cfg_tuple
            max_cap = None
        params = {
            "exchange": exchange, "marketCapMoreThan": min_cap,
            "priceMoreThan": 1,            # filter penny stocks
            "isActivelyTrading": "true", "isEtf": "false", "isFund": "false",
            "limit": limit,
        }
        if max_cap is not None:
            params["marketCapLowerThan"] = max_cap
        if country: params["country"] = country
        # 2026-05-05: for sp500, force country=US and exclude alt share classes
        # (defense-in-depth — the allowlist already restricts to US SP500
        # tickers, but if the file is malformed we don't want non-US ADRs
        # leaking through).
        if region == "sp500":
            params["country"] = "US"
            params["includeAllShareClasses"] = "false"
        # 2026-08-13: retry implausibly-thin pulls.
        #
        # FMP's company-screener intermittently answers HTTP 200 with a near-empty
        # list — no 429, no error body, nothing fmp() can flag. It hit 3 of the
        # last 24 nightly runs (08-07, 08-11, 08-12), collapsing the universe from
        # ~2500 to 54/173/75 and publishing that over a good scan. Diagnostics:
        # the same key and params returned 1036 NASDAQ rows at midday, and two
        # identical back-to-back calls during the 08-12 run returned 3 then 4
        # rows — a transient upstream fault, not a filter or credential problem.
        #
        # A retry can't fix FMP, but the fault is brief, so re-asking usually
        # lands on a healthy response. The publish guard in save_scan_to_gcs is
        # the real backstop for when it doesn't.
        MIN_PLAUSIBLE = 5
        data = fmp("company-screener", params)
        for attempt in range(2):
            if data and len(data) >= MIN_PLAUSIBLE:
                break
            log.warning(
                f"  {exchange}/{country or 'all'}: {len(data) if data else 0} rows "
                f"— implausibly thin, retrying ({attempt + 1}/2)"
            )
            time.sleep(2 ** attempt)
            data = fmp("company-screener", params)
        if data:
            batch = []
            for d in data:
                sym = d.get("symbol")
                if not sym:
                    continue
                sec = d.get("sector") or ""
                # 2026-05-05: post-fetch sector strip for sp500. Catches
                # any name that slipped into FMP's screener under the
                # excluded-sector umbrella (Financial Services / REIT /
                # Utility) before we intersect with the allowlist.
                if region == "sp500" and sec in EXCLUDED_SECTORS:
                    continue
                batch.append(sym)
                # v7.2: preserve sector + exchange + country for scoring and UI filters
                if sec:
                    SECTOR_MAP[sym] = sec
                ind = d.get("industry") or ""
                if ind:
                    INDUSTRY_MAP[sym] = ind
                SECTOR_EXCHANGE_MAP[sym] = d.get("exchangeShortName") or exchange
                co = d.get("country") or country or ""
                if co:
                    COUNTRY_MAP[sym] = co.upper()
                # v1.2 (May 2026): persist companyName for frontend name search.
                # FMP's company-screener returns this field — zero new API calls.
                cn = d.get("companyName") or ""
                if cn:
                    COMPANY_NAME_MAP[sym] = cn
            log.info(f"  {exchange}/{country or 'all'}: {len(batch)} stocks")
            # Fix 2 (2026-11-13): say so when the row limit BINDS. The 2026-11-07 scan held exactly
            # 200 HKSE, 100 JPX, 100 SIX, 50 KSC and 50 SAO names - their limits - so those lists
            # are "the top N by market value", and a name near the cut-off drops in and out week to
            # week. Raising a limit is a universe-size (run time and cost) decision, so it is only
            # reported here; held names are protected separately by _held_names_to_rescan.
            if len(data) >= limit:
                log.warning(f"  {exchange}/{country or 'all'}: row limit {limit} BINDS - this list is the "
                            f"top {limit} by market value, names near the cut-off will flicker")
            symbols.extend(batch)

    # v1.2 (May 2026): allowlist intersect REMOVED per Bruno's Option A.
    # Allowlists existed to support the v1.0 BORING strategy (Piotroski≤3 +
    # validated universe). BORING is retired. The remaining strategies
    # (Compounder/Momentum/FA) have their own cohort gates (sector ex
    # Fin/Ins/HC, mcap thresholds, etc.) — those are the real "validated
    # universe" filters now. Allowlist plumbing is legacy.
    #
    # Also removed: the REQUIRES_ALLOWLIST gate higher up — sp500 region
    # no longer needs an external allowlist since universe-build now catches
    # the full NYSE/NASDAQ ≥$1B set via limit=5000.

    symbols = list(dict.fromkeys(symbols))
    # Fix 3 (2026-11-13): lines that are not a company's ordinary share never enter the scan.
    _dropped = [s for s in symbols if _non_ordinary_listing(s)]
    if _dropped:
        log.info(f"  universe: dropped {len(_dropped)} non-ordinary listing(s): {_dropped[:12]}")
        symbols = [s for s in symbols if not _non_ordinary_listing(s)]
    # Fix 2 (2026-11-13): HELD NAMES ARE ALWAYS RE-SCANNED. A name that sits in a basket or holds a
    # seat in a published book must not lose its data because it slipped under a universe floor or
    # past a capped exchange list this week.
    if region == "global":
        try:
            _extra = _held_names_to_rescan(set(symbols))
        except Exception as _e:
            log.warning(f"  universe: held-name rescan list unavailable ({_e})")
            _extra = []
        if _extra:
            log.info(f"  universe: +{len(_extra)} held name(s) outside this week's lists re-scanned: {_extra[:20]}")
            symbols.extend(_extra)

    return symbols

# ---------------------------------------------------------------------------
# v7.2: Sector performance bulk fetcher (1 call per sector, shared across universe)
# ---------------------------------------------------------------------------

def preload_sector_performance(days: int = 60):
    """Populate SECTOR_PERF_CACHE with cumulative N-day return per sector.
    Called once at scan start. ~11 API calls total for standard US sectors.
    For each sector present in SECTOR_MAP, fetch daily performance and sum changes."""
    from datetime import datetime, timedelta
    if not SECTOR_MAP:
        log.info("  Sector perf: no stocks in SECTOR_MAP yet, skipping preload")
        return
    sectors_needed = set(s for s in SECTOR_MAP.values() if s)
    if not sectors_needed:
        return
    # Only fetch NASDAQ performance — FMP endpoint is US-centric, and EU/Asia
    # sectors lack a reliable sector-performance endpoint on stable REST.
    # For non-NASDAQ stocks, sector_momentum will degrade to neutral (0.5).
    to_date = datetime.now().strftime("%Y-%m-%d")
    from_date = (datetime.now() - timedelta(days=days + 30)).strftime("%Y-%m-%d")
    for sector in sectors_needed:
        data = fmp("historical-sector-performance", {
            "sector": sector,
            "from": from_date, "to": to_date,
            "exchange": "NASDAQ",
        })
        if data and isinstance(data, list):
            # Sort newest-first, take last N trading days
            sorted_data = sorted(data, key=lambda x: x.get("date", ""), reverse=True)[:days]
            cumulative = sum(float(d.get("averageChange") or 0) for d in sorted_data) / 100
            SECTOR_PERF_CACHE[sector] = cumulative
    log.info(f"  Sector perf preloaded: {len(SECTOR_PERF_CACHE)} sectors "
             f"(range {min(SECTOR_PERF_CACHE.values()):+.1%} to "
             f"{max(SECTOR_PERF_CACHE.values()):+.1%})" if SECTOR_PERF_CACHE
             else "  Sector perf preloaded: empty")


# preload_sp500_members() removed May 11 2026 — see SP500_MEMBERS comment above.

# ---------------------------------------------------------------------------
# 2. Quote
# ---------------------------------------------------------------------------

def get_quote(sym: str) -> Optional[dict]:
    data = fmp("quote", {"symbol": sym})
    if not data:
        return None
    return _parse_quote(data[0])

def _parse_quote(q: dict) -> dict:
    return {
        "price": float(q.get("price", 0)),
        "sma50": float(q.get("priceAvg50", 0)),
        "sma200": float(q.get("priceAvg200", 0)),
        "year_high": float(q.get("yearHigh", 0)),
        "year_low": float(q.get("yearLow", 0)),
        "market_cap": float(q.get("marketCap", 0)),
        "volume": int(q.get("volume", 0)),
        "avg_volume": int(q.get("avgVolume", 0)),
        "currency": q.get("currency", "USD"),
    }

def get_quotes_batch(symbols: list[str]) -> dict[str, dict]:
    """Fetch quotes. Tries batch endpoint first, falls back to single quotes."""
    results = {}
    first_batch = symbols[:10]
    csv = ",".join(first_batch)
    test = fmp("batch-quote", {"symbols": csv})
    use_batch = test is not None and len(test) > 0

    if use_batch:
        log.info("batch-quote endpoint available — using batch mode")
        for q in test:
            sym = q.get("symbol", "")
            if sym and float(q.get("price", 0)) > 0:
                results[sym] = _parse_quote(q)
        for i in range(10, len(symbols), 10):
            batch = symbols[i:i+10]
            data = fmp("batch-quote", {"symbols": ",".join(batch)})
            if data:
                for q in data:
                    sym = q.get("symbol", "")
                    if sym and float(q.get("price", 0)) > 0:
                        results[sym] = _parse_quote(q)
    else:
        log.info("batch-quote not available — falling back to single quotes")
        for sym in symbols:
            q = get_quote(sym)
            if q and q["price"] > 0:
                results[sym] = q

    log.info(f"Quotes loaded: {len(results)}/{len(symbols)}")
    return results

# ---------------------------------------------------------------------------
# 3. Technicals — computed from OHLCV chart data
# ---------------------------------------------------------------------------

def get_chart(sym: str, days: int = 200) -> Optional[list]:
    # v4 ML (June 2026): the v4 serving path passes days=420 explicitly at the
    # call site (the shared feature builder needs ≥ 253 trading bars for
    # f_momentum_12m + warm-up margin for the 252-bar 52wk rolling stats).
    # Default stays 200 so the v3 prod path keeps its original window. Same
    # single FMP historical-price-eod/full call — only the from-date moves.
    start = (datetime.now() - timedelta(days=days + 30)).strftime("%Y-%m-%d")
    end = datetime.now().strftime("%Y-%m-%d")
    data = fmp("historical-price-eod/full", {"symbol": sym, "from": start, "to": end})
    if not data or len(data) < 30:
        return None
    data.sort(key=lambda x: x.get("date", ""))
    return data

def compute_rsi(closes: list, period: int = 14) -> float:
    if len(closes) < period + 1:
        return 50.0
    gains, losses = [], []
    for i in range(1, len(closes)):
        delta = closes[i] - closes[i-1]
        gains.append(max(delta, 0))
        losses.append(max(-delta, 0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))

def compute_macd(closes: list) -> dict:
    def ema(data, n):
        if len(data) < n:
            return data[:]
        result = [sum(data[:n]) / n]
        mult = 2 / (n + 1)
        for i in range(n, len(data)):
            result.append((data[i] - result[-1]) * mult + result[-1])
        return result
    if len(closes) < 35:
        return {"signal": "neutral", "histogram": 0}
    ema12 = ema(closes, 12)
    ema26 = ema(closes, 26)
    min_len = min(len(ema12), len(ema26))
    macd_line = [ema12[-(min_len - i)] - ema26[-(min_len - i)] for i in range(min_len)]
    signal_line = ema(macd_line, 9)
    if len(signal_line) < 2 or len(macd_line) < 2:
        return {"signal": "neutral", "histogram": 0}
    hist_now = macd_line[-1] - signal_line[-1]
    hist_prev = macd_line[-2] - signal_line[-2] if len(macd_line) > 2 and len(signal_line) > 2 else hist_now
    if hist_prev < 0 and hist_now > 0:
        sig = "bullish_cross"
    elif hist_prev > 0 and hist_now < 0:
        sig = "bearish_cross"
    elif hist_now > 0:
        sig = "bullish"
    else:
        sig = "bearish"
    return {"signal": sig, "histogram": hist_now}

def compute_adx(highs, lows, closes, period=14):
    # Clamp to the shortest series before indexing — compute_obv_trend already
    # does this and compute_adx did not, which is why ragged inputs crashed
    # here rather than degrading. Callers should pass aligned lists; this is
    # the backstop that keeps one malformed symbol from killing a whole scan.
    n = min(len(highs), len(lows), len(closes))
    if n < period * 2:
        return 0.0
    tr_list, plus_dm, minus_dm = [], [], []
    for i in range(1, n):
        h, l, pc = highs[i], lows[i], closes[i-1]
        tr_list.append(max(h - l, abs(h - pc), abs(l - pc)))
        up = highs[i] - highs[i-1]
        down = lows[i-1] - lows[i]
        plus_dm.append(up if up > down and up > 0 else 0)
        minus_dm.append(down if down > up and down > 0 else 0)
    def smooth(data, n):
        s = [sum(data[:n])]
        for i in range(n, len(data)):
            s.append(s[-1] - s[-1]/n + data[i])
        return s
    atr = smooth(tr_list, period)
    s_plus = smooth(plus_dm, period)
    s_minus = smooth(minus_dm, period)
    min_len = min(len(atr), len(s_plus), len(s_minus))
    if min_len < period:
        return 0.0
    dx_list = []
    for i in range(min_len):
        if atr[i] == 0:
            continue
        di_plus = 100 * s_plus[i] / atr[i]
        di_minus = 100 * s_minus[i] / atr[i]
        denom = di_plus + di_minus
        dx_list.append(abs(di_plus - di_minus) / denom * 100 if denom else 0)
    if len(dx_list) < period:
        return 0.0
    return sum(dx_list[-period:]) / period

def compute_bollinger(closes, period=20, std_mult=2):
    if len(closes) < period:
        return 0.5
    sma = sum(closes[-period:]) / period
    std = (sum((c - sma)**2 for c in closes[-period:]) / period) ** 0.5
    upper = sma + std_mult * std
    lower = sma - std_mult * std
    width = upper - lower
    if width == 0:
        return 0.5
    return (closes[-1] - lower) / width

def compute_stoch_rsi(closes, rsi_period=14, stoch_period=14):
    if len(closes) < rsi_period + stoch_period:
        return 50.0
    rsi_vals = []
    for i in range(rsi_period + 1, len(closes) + 1):
        rsi_vals.append(compute_rsi(closes[:i], rsi_period))
    if len(rsi_vals) < stoch_period:
        return 50.0
    recent = rsi_vals[-stoch_period:]
    lo, hi = min(recent), max(recent)
    if hi == lo:
        return 50.0
    return (rsi_vals[-1] - lo) / (hi - lo) * 100

def compute_obv_trend(closes, volumes, lookback=20):
    min_len = min(len(closes), len(volumes))
    if min_len < lookback + 1:
        return "flat"
    closes = closes[:min_len]
    volumes = volumes[:min_len]
    obv = [0]
    for i in range(1, len(closes)):
        if closes[i] > closes[i-1]:
            obv.append(obv[-1] + volumes[i])
        elif closes[i] < closes[i-1]:
            obv.append(obv[-1] - volumes[i])
        else:
            obv.append(obv[-1])
    if len(obv) < lookback:
        return "flat"
    recent = obv[-lookback:]
    slope = (recent[-1] - recent[0]) / max(abs(recent[0]), 1)
    if slope > 0.05:
        return "rising"
    elif slope < -0.05:
        return "falling"
    return "flat"

def get_technicals(sym: str, quote: dict) -> Optional[dict]:
    # v4 ML (June 2026): fetch 420 calendar days ONLY when the v4 artifact is
    # live; the v3 prod path keeps its original 200-day fetch + memory profile.
    chart = get_chart(sym, days=420 if ML_MODEL_VERSION == "v4" else 200)
    if not chart:
        return None
    # Pass-1 indicator math must stay bit-identical to v3 prod scoring: under
    # v4, slice the wider fetch back to the exact v3 calendar window (200d +
    # get_chart's 30d from-date buffer) BEFORE computing indicators —
    # RSI/MACD smoothing, OBV-trend and StochRSI are history-length
    # dependent. The full 420-day list rides ONLY in the _ml stash (_chart).
    bars = chart
    if ML_MODEL_VERSION == "v4":
        _v3_start = (datetime.now() - timedelta(days=200 + 30)).strftime("%Y-%m-%d")
        bars = [d for d in chart if str(d.get("date", "")) >= _v3_start]
    # 2026-08-18: build all five series from ONE filtered bar list so they stay
    # index-aligned. They used to be filtered independently (`for d in bars if
    # d.get("high")`), so a bar with a present close but a missing/zero high,
    # low or volume made `highs` shorter than `closes` — and compute_adx walks
    # `range(1, len(closes))` indexing highs[i], so it raised IndexError and
    # killed the entire scan. Surfaced when LSE joined the universe: FMP's UK
    # data carries zeroed OHLCV fields (the same defect that makes FMP's volume
    # surface unusable), so .L names hit it immediately.
    ohlc = [d for d in bars if d.get("close") and d.get("high") and d.get("low")]
    closes = [float(d["close"]) for d in ohlc]
    highs = [float(d["high"]) for d in ohlc]
    lows = [float(d["low"]) for d in ohlc]
    volumes = [int(d.get("volume") or 0) for d in ohlc]
    if len(closes) < 30:
        return None

    price = quote["price"]
    sma50 = quote["sma50"]
    sma200 = quote["sma200"]
    rsi = compute_rsi(closes)
    macd = compute_macd(closes)
    adx = compute_adx(highs, lows, closes)
    bb_pct = compute_bollinger(closes)
    stoch = compute_stoch_rsi(closes)
    obv = compute_obv_trend(closes, volumes)
    sma20 = sum(closes[-20:]) / 20 if len(closes) >= 20 else closes[-1]

    # Bull score: 10 signals
    score = 0
    reasons = []
    if price > sma50 > 0:
        score += 1; reasons.append(">SMA50")
    if sma50 > sma200 > 0:
        score += 1; reasons.append("Golden cross")
    if 40 < rsi < 70:
        score += 1; reasons.append(f"RSI {rsi:.0f}")
    if macd["signal"] in ("bullish", "bullish_cross"):
        score += 1; reasons.append(f"MACD {macd['signal']}")
    if adx > 20:
        score += 1; reasons.append(f"ADX {adx:.0f}")
    if 0.3 < bb_pct < 0.8:
        score += 1; reasons.append(f"BB%B {bb_pct:.2f}")
    if price > sma20:
        score += 1; reasons.append(">SMA20")
    if 20 < stoch < 80:
        score += 1; reasons.append(f"StochRSI {stoch:.0f}")
    if obv == "rising":
        score += 1; reasons.append("OBV rising")
    if quote["year_high"] > 0 and price > quote["year_high"] * 0.85:
        score += 1; reasons.append("Near 52wk high")

    # ---------------------------------------------------------------------
    # v8: Reversal score (10 signals) — for Fallen Angel mode
    # Mirrors bull_score structure but scores reversal SETUPS (oversold
    # bounces, MA reclaims, off-the-low patterns) rather than trend
    # continuation. Used by v8 Fallen Angel mode; Momentum mode keeps using
    # bull_score. Both scores are computed and returned; the consuming mode
    # picks which to weight in the composite.
    # ---------------------------------------------------------------------
    rev_score = 0
    rev_reasons = []
    year_low = quote.get("year_low", 0)

    # Historical indicator state (4w / 8w lookbacks) — recompute on
    # truncated arrays. ~20 trading days = 4 calendar weeks.
    if len(closes) > 35:
        rsi_4w = compute_rsi(closes[:-20])
        rsi_8w_min = min(compute_rsi(closes[:-i]) for i in (5, 10, 15, 20, 25, 30, 35, 40)
                         if len(closes) > i + 15) if len(closes) > 50 else rsi
        rsi_8w_min = min(rsi_8w_min, rsi)
    else:
        rsi_4w = rsi
        rsi_8w_min = rsi

    if len(closes) > 55:
        macd_4w = compute_macd(closes[:-20])
        bb_4w = compute_bollinger(closes[:-20])
        stoch_4w_min = min(compute_stoch_rsi(closes[:-i]) for i in (5, 10, 15, 20)
                           if len(closes) > i + 28)
        stoch_4w_min = min(stoch_4w_min, stoch)
    else:
        macd_4w = {"signal": "neutral", "histogram": 0}
        bb_4w = bb_pct
        stoch_4w_min = stoch

    sma50_20ago = sum(closes[-70:-20]) / 50 if len(closes) >= 70 else sma50

    # 10w EMA (~50 trading days)
    if len(closes) >= 50:
        ema10w = sum(closes[:50]) / 50
        mult = 2 / (51)
        for c in closes[50:]:
            ema10w = (c - ema10w) * mult + ema10w
        # 10w EMA value 4w ago, for reclaim detection
        ema10w_4w = sum(closes[:50]) / 50
        for c in closes[50:-20] if len(closes) > 70 else closes[50:]:
            ema10w_4w = (c - ema10w_4w) * mult + ema10w_4w
    else:
        ema10w = closes[-1]
        ema10w_4w = closes[-1]

    # 1. RSI reclaiming from oversold
    if 30 < rsi < 50 and rsi_8w_min < 30:
        rev_score += 1; rev_reasons.append(f"RSI reclaim {rsi:.0f} (was <{rsi_8w_min:.0f})")
    # 2. MACD cross up from negative
    if macd["signal"] == "bullish_cross" or (macd["histogram"] > 0 and macd_4w["histogram"] < 0):
        rev_score += 1; rev_reasons.append("MACD reversal")
    # 3. Reclaim 10w EMA (Bruno's v8 fallen-angel trigger)
    if price > ema10w and len(closes) >= 70 and closes[-21] < ema10w_4w:
        rev_score += 1; rev_reasons.append("Reclaim 10w EMA")
    # 4. Off 52w low (15-30%) — out of basement, not yet extended
    if year_low > 0:
        off_low_pct = (price - year_low) / year_low
        if 0.15 < off_low_pct < 0.30:
            rev_score += 1; rev_reasons.append(f"+{off_low_pct*100:.0f}% off low")
    # 5. 50d SMA flattening or curling up
    if sma50 >= sma50_20ago * 0.995:
        rev_score += 1; rev_reasons.append("50d SMA stable/up")
    # 6. ADX in trend-establishing range (15-25)
    if 15 < adx < 25:
        rev_score += 1; rev_reasons.append(f"ADX {adx:.0f}")
    # 7. BB%B exiting lower band
    if 0.2 < bb_pct < 0.5 and bb_4w < 0.2:
        rev_score += 1; rev_reasons.append("BB%B reclaim")
    # 8. StochRSI cross up from oversold
    if stoch > 20 and stoch_4w_min < 20:
        rev_score += 1; rev_reasons.append("StochRSI reclaim")
    # 9. OBV inflecting up
    if obv == "rising":
        rev_score += 1; rev_reasons.append("OBV rising")
    # 10. Below 200d but above 50d — fallen-angel territory with recovery
    if 0 < sma200 and price < sma200 and price > sma50 > 0:
        rev_score += 1; rev_reasons.append("Below 200d, above 50d")

    out = {
        "rsi": rsi, "macd_signal": macd["signal"], "adx": adx,
        "bb_pct": bb_pct, "stoch_rsi": stoch, "obv_trend": obv,
        "bull_score": score, "bull_reasons": reasons,
        # v8: reversal score for Fallen Angel mode
        "reversal_score": rev_score, "reversal_reasons": rev_reasons,
        # v7: include quote fields for signal classification
        "sma50": sma50, "sma200": sma200, "price": price,
        "year_high": quote.get("year_high", 0),
        "year_low": quote.get("year_low", 0),
    }
    # v4 ML (June 2026): raw OHLCV bars (full 420-day fetch) ride along so the
    # shared feature builder gets daily_bars without a second FMP fetch.
    # v4-ONLY so the v3 prod path keeps its memory profile. Internal key —
    # stripped with s._raw before output (never serialized).
    if ML_MODEL_VERSION == "v4":
        out["_chart"] = chart
    return out

# ---------------------------------------------------------------------------
# 4. Analyst (targets + grades + earnings)
# ---------------------------------------------------------------------------

def get_analyst(sym: str) -> dict:
    result = {"target": 0, "upside": 0, "grade_score": 0.5, "_grade_evaluated": False,
              "grade_buy": 0, "grade_total": 0, "eps_beats": 0, "eps_total": 0,
              "eps_surprises": [],
              # v7.2.1 Apr 20 — forward estimates (enrichment only, no score change yet).
              # Blend into Upside factor at July 2026 review, after live calibration data.
              "forward_eps_fy1": 0, "forward_eps_fy2": 0,
              "forward_revenue_fy1": 0, "forward_revenue_fy2": 0,
              "forward_pe": 0, "forward_eps_growth": 0,
              "estimates_analysts_fy1": 0,
              }  # track individual surprise magnitudes

    # Price target consensus (v1.3.2: cached, 3-day TTL)
    pt = cached_fmp(
        "price-target-consensus", sym,
        lambda: fmp("price-target-consensus", {"symbol": sym}),
    )
    if pt and pt[0].get("targetConsensus"):
        result["target"] = float(pt[0]["targetConsensus"])

    # Grades (recent 90 days) — v1.3.2: cached, 3-day TTL
    grades = cached_fmp(
        "grades", sym,
        lambda: fmp("grades", {"symbol": sym, "limit": 30}),
    )
    if grades:
        cutoff = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
        recent = [g for g in grades if g.get("date", "") >= cutoff]
        if recent:
            buy_grades = {"Buy", "Strong Buy", "Outperform", "Overweight", "Market Outperform", "Positive"}
            buys = sum(1 for g in recent if g.get("newGrade", "") in buy_grades)
            result["grade_buy"] = buys
            result["grade_total"] = len(recent)
            result["grade_score"] = buys / len(recent) if recent else 0.5
            result["_grade_evaluated"] = True

    # Earnings beats + surprise magnitudes
    earnings = fmp("earnings", {"symbol": sym, "limit": 8})
    if earnings:
        for e in earnings:
            actual = e.get("epsActual")
            est = e.get("epsEstimated")
            if actual is not None and est is not None:
                result["eps_total"] += 1
                act_f, est_f = float(actual), float(est)
                if act_f >= est_f:
                    result["eps_beats"] += 1
                # Store surprise % for momentum calculation
                if est_f != 0:
                    surprise_pct = (act_f - est_f) / abs(est_f)
                else:
                    surprise_pct = 1.0 if act_f > 0 else 0.0
                result["eps_surprises"].append(surprise_pct)

    # Forward analyst estimates (fiscal-year-ahead EPS / revenue)
    # Endpoint returns years from oldest to newest historical estimates; the
    # first entries are current/future FYs. We sort by date desc and pick the
    # two nearest future years relative to today.
    try:
        est = fmp("analyst-estimates", {"symbol": sym, "period": "annual", "limit": 10})
        if est and isinstance(est, list):
            today_str = datetime.now().strftime("%Y-%m-%d")
            future = [e for e in est if str(e.get("date", "")) >= today_str]
            future.sort(key=lambda e: e.get("date", ""))
            if len(future) >= 1:
                fy1 = future[0]
                result["forward_eps_fy1"] = float(fy1.get("epsAvg") or 0)
                result["forward_revenue_fy1"] = float(fy1.get("revenueAvg") or 0)
                result["estimates_analysts_fy1"] = int(fy1.get("numAnalystsEps") or 0)
            if len(future) >= 2:
                fy2 = future[1]
                result["forward_eps_fy2"] = float(fy2.get("epsAvg") or 0)
                result["forward_revenue_fy2"] = float(fy2.get("revenueAvg") or 0)
                # Forward EPS growth rate (FY2 vs FY1)
                if result["forward_eps_fy1"] > 0:
                    result["forward_eps_growth"] = (
                        (result["forward_eps_fy2"] - result["forward_eps_fy1"])
                        / result["forward_eps_fy1"]
                    )
    except Exception as e:
        log.debug(f"analyst-estimates failed for {sym}: {e}")

    # PT revision velocity (v1.3 May 2026): compute from FMP's
    # stable price-target-summary endpoint. Removes need for 60d bootstrap.
    # NOTE the metric compares lastQuarterAvgPriceTarget vs lastYearAvgPriceTarget — the historical
    # "pt_velocity_60d" field name / "(60d)" UI label are legacy misnomers.
    result["pt_velocity_60d"] = None
    result["pt_velocity_score"] = None
    result["target_analyst_count"] = None
    result["target_year_avg"] = None
    if result["target"] > 0:
        try:
            pt_sum = fmp("price-target-summary", {"symbol": sym})
            if pt_sum and isinstance(pt_sum, list) and len(pt_sum) > 0:
                summary = pt_sum[0]
                last_q = float(summary.get("lastQuarterAvgPriceTarget") or 0)
                last_y = float(summary.get("lastYearAvgPriceTarget") or 0)
                q_n = int(summary.get("lastQuarterCount") or 0)
                y_n = int(summary.get("lastYearCount") or 0)
                # THIN-COVERAGE FUSE (2026-07-08, KBR incident): with a single PT in the quarter
                # window, "consensus" degenerates to one analyst (FMP consensus=median=high=low) and
                # the velocity reads a fake -29% "collapse" (n=1 qtr avg vs n=5 yr avg) that zeroed a
                # 10%-weight factor AND armed the debate's bear case. Expose the counts + trailing-yr
                # avg so downstream (UI marker, debate bundle) can label a thin consensus, and skip
                # the velocity entirely below 2 quarter prints (coverage noise, not revision signal).
                result["target_analyst_count"] = q_n
                if last_y > 0 and y_n:
                    result["target_year_avg"] = round(last_y, 2)
                if last_q > 0 and last_y > 0 and q_n >= 2:
                    velocity = (last_q - last_y) / last_y
                    score = _ladder(
                        velocity,
                        [-0.05, 0.0, 0.05, 0.10],
                        [0.0, 0.25, 0.5, 0.75, 1.0],
                    )
                    result["pt_velocity_60d"] = round(velocity, 4)
                    result["pt_velocity_score"] = round(score, 4)
        except Exception as e:
            log.debug(f"pt velocity fetch failed for {sym}: {e}")

    return result

# ---------------------------------------------------------------------------
# 5. Value / Buffett Layer
# ---------------------------------------------------------------------------

def safe_cagr(start, end, years):
    if not start or not end or start <= 0 or end <= 0 or years <= 0:
        return 0.0
    return (end / start) ** (1 / years) - 1

def _stmts_newest_first(rows) -> list:
    """Newest-first COPY of an FMP annual-statement list for the shared
    time-model feature builder (time_model_features expects newest-first;
    get_value sorts the cached lists ascending in place, so snapshot here)."""
    if not rows:
        return []
    return sorted([r for r in rows if isinstance(r, dict)],
                  key=lambda x: x.get("date") or "", reverse=True)


def get_value(sym: str, price: float, price_currency: str = "USD", forward_eps_growth: float = 0.0) -> dict:
    """Full Buffett value analysis with FX-aware intrinsic value calculation.

    Apr 2026: hard filter — if FMP returns fewer than MIN_YEARS_HISTORY
    annual income statements, this function returns the default v dict
    augmented with `_insufficient_history=True`. The screen loop checks
    that flag and skips the stock (recent IPOs, spin-offs, etc.).
    """
    # Default share count — assigned from income statements below (~L1801/L1982).
    # Initialize here so the normalized-EPS path (~L2252) can't raise UnboundLocalError
    # for symbols whose data path skips both assignment branches (this crash silently
    # aborted every scan since 05-28 via run_scan_job's except/continue).
    shares = 0.0
    v = {
        "revenue_cagr_3y": 0, "eps_cagr_3y": 0,
        "roe_avg": 0, "roe_consistent": False, "roic_avg": 0,
        "gross_margin": 0, "gross_margin_trend": "unknown",
        "piotroski": 0, "altman_z": 0,
        "dcf_value": 0, "owner_earnings_yield": 0,
        "intrinsic_buffett": 0, "intrinsic_bvps": 0, "intrinsic_avg": 0,
        "bvps_cagr_10y": 0.0, "bvps_consistency": 0.0, "bvps_recent_cagr": 0.0,
        "margin_of_safety": 0, "value_score": 0, "p_s": 0,
        "classification": "UNKNOWN",
        "_insufficient_history": False,
        "rd_capitalized_dcf": 0.0,
        "owner_earnings": 0.0,
        "epv_value": 0.0,
        "graham_revised": 0.0,
        "iv15_deep_value": 0.0,
        "dcf_fcff_mos": -1.0,
        "rd_capitalized_dcf_mos": -1.0,
        "owner_earnings_mos": -1.0,
        "epv_mos": -1.0,
        "graham_revised_mos": -1.0,
        "iv15_deep_value_mos": -1.0,
        "cycle_flag": "NORMAL",          # G1
        "peak_margin_sigma": 0.0,        # G1
        "norm_scale": 1.0,               # G1
        # G2a: structural break / history sufficiency
        "years_history": 99,             # safe default — guards only bite on affirmative set
        "structural_break": False,
        "structural_break_reason": "",
        "ipo_date": "",
        # G3: growth / terminal sanity
        "forward_eps_growth": 0.0,
        "iv15_nogrowth_agreement": True,  # safe default — no demotion unless affirmatively set
        "iv15_saturated": False,
        # G4: sector class (populated per-stock from industry)
        "sector_class": "operating",
        "sector": "",
        "industry": "",
        "companyName": "",
        "net_debt_local": 0.0,
        "ebit_local": 0.0,
        "depreciation_local": 0.0,
        "net_debt": 0.0,
        "ebit": 0.0,
        "depreciation": 0.0,
        "gross_profit": 0.0,
        "total_assets": 0.0,
        "eps_latest": 0.0,
        "fx_to_report": 1.0,
        "fx_to_price": 1.0,
        "price_currency": price_currency,
    }
    if price <= 0:
        return v

    # Income statements (15 years) — v1.3.1: cached, 5-day TTL
    inc = cached_fmp(
        "income-statement", sym,
        lambda: fmp("income-statement", {"symbol": sym, "period": "annual", "limit": 15}),  # was 5: matched the bs/cf/ratios depth (11) and stops the live scan clobbering income-statement history (enables PIT replay)
    )

    # Apr 2026: 5-year history hard filter. Drop stocks where FMP returns fewer
    # than MIN_YEARS_HISTORY annual statements. This filters recent IPOs and
    # spin-offs that don't have a full 5-year fundamental history.
    if not inc or len(inc) < MIN_YEARS_HISTORY:
        v["_insufficient_history"] = True
        # v4 ML: expose what raw statements we DO have before bailing —
        # the stock stays in the scan ("Keep it!" below) and the shared
        # feature builder degrades gracefully on partial inputs.
        v["_raw_statements"] = {
            "income": _stmts_newest_first(inc),
            "balance": [], "cashflow": [], "key_metrics": [],
            "financial_scores": None,
        }
        log.info(f"  {sym}: insufficient history ({len(inc) if inc else 0} years "
                 f"< {MIN_YEARS_HISTORY} required) — skipping")
        return v

    # 2026-08-20: resolve the TRUE price currency before any FX math.
    #
    # price_currency arrives from q.get("currency", "USD"), but FMP's
    # batch-quote payload carries NO currency field — so every stock on earth
    # was silently treated as USD-priced. Consequences measured on the
    # 2026-08-20 scan: 814 of 1881 non-US names (43.3%) had margin_of_safety
    # pinned <= -0.95, against 0.4% of US names. Tokyo 92%, Sao Paulo 88%,
    # London 73%, Stockholm 69%. HSBA.L quotes 1497.2 GBp (£14.97 ~ $19) and
    # was compared against a $20 EPV as though it were $1497. Toyota was worse:
    # reported_ccy JPY vs an assumed-USD price made fx_to_report 149.25, which
    # multiplied an already-JPY price and drove its intrinsic values negative.
    #
    # The profile endpoint has the field and get_value ALREADY fetches profile
    # further down (for ipoDate/sector/industry) through cached_fmp — so
    # pulling it up here is a cache hit, not a new call.
    #
    # This must be per-symbol, never a venue->currency map: LSE mixes them.
    # HSBA.L is GBp while 0LQQ.L (a US cross-listing) is USD.
    try:
        _prof = cached_fmp("profile", sym, lambda: fmp("profile", {"symbol": sym}))
        _pc = (_prof[0].get("currency") if _prof and isinstance(_prof, list) and _prof else None)
        if _pc and _pc in _FX_TO_USD:
            price_currency = _pc
        elif _pc:
            log.warning(f"  {sym}: profile currency {_pc!r} not in the FX table — "
                        f"treating price as {price_currency}")
    except Exception as e:
        log.warning(f"  {sym}: could not resolve price currency ({e}) — assuming {price_currency}")
    v["price_currency"] = price_currency

    # Detect reporting currency early
    reported_ccy = price_currency
    if inc and len(inc) >= 1:
        rc = inc[0].get("reportedCurrency") or inc[-1].get("reportedCurrency")
        if rc:
            reported_ccy = rc
    fx_to_report = get_fx_rate(price_currency, reported_ccy)
    fx_to_price = get_fx_rate(reported_ccy, price_currency)
    need_fx = reported_ccy != price_currency
    local_price = price * fx_to_report if need_fx else price
    if inc and len(inc) >= 2:
        inc.sort(key=lambda x: x.get("date", ""))
        revs = [float(x.get("revenue", 0)) for x in inc]
        eps_list = [float(x.get("epsDiluted", 0)) for x in inc]
        gp_list = [float(x.get("grossProfit", 0)) for x in inc]

        n = len(revs)
        if n >= 4 and revs[0] > 0:
            v["revenue_cagr_3y"] = safe_cagr(revs[-4], revs[-1], 3)
        elif n >= 2 and revs[0] > 0:
            v["revenue_cagr_3y"] = safe_cagr(revs[0], revs[-1], n - 1)
        if n >= 4 and eps_list[-4] > 0 and eps_list[-1] > 0:
            v["eps_cagr_3y"] = safe_cagr(eps_list[-4], eps_list[-1], 3)

        if revs[-1] > 0 and gp_list[-1] > 0:
            v["gross_margin"] = gp_list[-1] / revs[-1]
 
        # P/S ratio (latest annual). local_price is already in reported_ccy
        # (set above via fx_to_report) and revs[-1] is in reported_ccy too,
        # so revenue/share is in reported_ccy/share and local_price /
        # rev_per_share is unitless. Uses diluted share count when present;
        # falls back to basic shares.
        latest_shares = float(inc[-1].get("weightedAverageShsOutDil") or inc[-1].get("weightedAverageShsOut") or 0)
        if latest_shares > 0 and revs[-1] > 0:
            rev_per_share = revs[-1] / latest_shares
            if rev_per_share > 0:
                v["p_s"] = local_price / rev_per_share
        margins = [gp / rev if rev > 0 else 0 for gp, rev in zip(gp_list, revs)]
        if len(margins) >= 3:
            if margins[-1] > margins[-3] + 0.02:
                v["gross_margin_trend"] = "expanding"
            elif margins[-1] < margins[-3] - 0.02:
                v["gross_margin_trend"] = "contracting"
            else:
                v["gross_margin_trend"] = "stable"

    # Key metrics (v1.3.0: cached — quarterly data, 5-day TTL)
    km = cached_fmp(
        "key-metrics", sym,
        lambda: fmp("key-metrics", {"symbol": sym, "period": "annual", "limit": 5}),
    )
    if km:
        km.sort(key=lambda x: x.get("date", ""))
        roes = [float(x.get("returnOnEquity", 0)) for x in km]
        roics = [float(x.get("returnOnInvestedCapital", 0)) for x in km]
        if roes:
            v["roe_avg"] = sum(roes) / len(roes)
            v["roe_consistent"] = all(r > 0.15 for r in roes)
        if roics:
            v["roic_avg"] = sum(roics) / len(roics)

    # ------------------- PATCHED: Financial scores (Bulletproofed for v7) -------------------
    # v1.3.0: cached — quarterly data, 5-day TTL
    scores = cached_fmp(
        "financial-scores", sym,
        lambda: fmp("financial-scores", {"symbol": sym}),
    )
    if scores and scores[0]:
        v["piotroski"] = int(scores[0].get("piotroskiScore") or 0)
        v["altman_z"] = float(scores[0].get("altmanZScore") or 0)

    # ------------------- v7.2 PATCH: DCF Section (guarded) -------------------
    # FMP DCF is unguarded at source: returns large positive values for companies
    # that are unprofitable or have negative equity (e.g. DHER.DE showing €138 DCF
    # at €20 price). Gate DCF on baseline financial health.
    # Guard uses "known weak" semantic — if data is missing (piotroski=0 or
    # altman_z=0 from default init), we don't penalize; only skip when we have
    # positive evidence of weakness.
    dcf = fmp("discounted-cash-flow", {"symbol": sym})
    if dcf and dcf[0]:
        raw_dcf = float(dcf[0].get("dcf") or 0)
        weak_financial_health = (
            (0 < v["piotroski"] < 3) or
            (0 < v["altman_z"] < 1.8) or
            (v["roe_avg"] < 0)
        )
        if weak_financial_health and raw_dcf > 0:
            log.info(f"  {sym}: DCF guarded (piotroski={v['piotroski']}, "
                     f"altman_z={v['altman_z']:.2f}, roe={v['roe_avg']:.2%}) — "
                     f"raw DCF {raw_dcf:.2f} → 0")
            raw_dcf = 0
        if need_fx and raw_dcf > 0:
            ratio = raw_dcf / price if price > 0 else 0
            if 0.1 < ratio < 10:
                v["dcf_value"] = raw_dcf * fx_to_report
            else:
                v["dcf_value"] = raw_dcf
        else:
            v["dcf_value"] = raw_dcf

    # ------------------- PATCHED: Owner earnings Section (Bulletproofed) -------------------
    oe = fmp("owner-earnings", {"symbol": sym, "limit": 4})
    if oe:
        annual_oe_ps = sum(float(x.get("ownersEarningsPerShare") or 0) for x in oe)
        if local_price > 0:
            v["owner_earnings_yield"] = annual_oe_ps / local_price

    # Intrinsic value — Buffett earnings growth method (v7.2 — guarded)
    # Same guard as DCF: positive EPS alone isn't enough, also need baseline
    # health. Prevents speculative growth projections on distressed companies.
    if inc and len(inc) >= 2:
        inc.sort(key=lambda x: x.get("date", ""))
        latest_eps = float(inc[-1].get("epsDiluted", 0))
        weak_financial_health = (
            (0 < v["piotroski"] < 3) or
            (0 < v["altman_z"] < 1.8) or
            (v["roe_avg"] < 0)
        )
        if latest_eps > 0 and not weak_financial_health:
            base_growth = min(v["revenue_cagr_3y"], 0.30)
            growth_rates = [base_growth * (0.8 ** i) for i in range(5)]
            future_eps = latest_eps
            for g in growth_rates:
                future_eps *= (1 + max(g, 0.03))
            terminal_pe = min(max(15, 1 / max(RISK_FREE, 0.03)), 30)
            future_price = future_eps * terminal_pe
            v["intrinsic_buffett"] = future_price / (1.10 ** 5)
        elif latest_eps > 0 and weak_financial_health:
            log.info(f"  {sym}: Buffett intrinsic guarded (weak health) — "
                     f"skipping despite positive EPS")

    # ------------------- v8: BVPS Forward Projection (simplified) -------------------
    # Replaces v7.2's 10-year-with-terminal-P/B-and-discount-back formula.
    # New: intrinsic_bvps = BVPS_now * (1 + g_bvps) ** BVPS_PROJ_YEARS
    # where g_bvps = clip(3yr BVPS CAGR, 2%, 15%). No terminal P/B multiplier,
    # no discount-back. Plain compound forward projection of book value.
    # Combined with analyst consensus target in compute_upside_score (v8).
    # Guards retained: declined 3+ years → skip; negative equity → skip;
    # weak financial health → skip. Bvps_consistency kept for diagnostic.
# ──────────────────────────────────────────────────────────────────
    # May 2026: Buffett 5-year valuation (replaces the BVPS-only forward
    # projection). Pulls 11 years of statements + ratios, computes medians
    # and CAGRs, stores a track record array for the stock-page tab, and
    # runs the two-method projection.
    # ──────────────────────────────────────────────────────────────────
    # v1.3.1: cached — quarterly data, 5-day TTL
    bs = cached_fmp(
        "balance-sheet-statement", sym,
        lambda: fmp("balance-sheet-statement", {"symbol": sym, "period": "annual", "limit": 11}),
    )
    ratios = cached_fmp(
        "ratios", sym,
        lambda: fmp("ratios", {"symbol": sym, "period": "annual", "limit": 11}),
    )
    cf = cached_fmp(
        "cash-flow-statement", sym,
        lambda: fmp("cash-flow-statement", {"symbol": sym, "period": "annual", "limit": 11}),
    )

    history_rows = []  # built oldest→newest, capped at 11
    if bs and inc and len(bs) >= 5 and len(inc) >= 5:
        bs_sorted = sorted(bs, key=lambda x: x.get("date", ""))
        inc_sorted = sorted(inc, key=lambda x: x.get("date", ""))
        ratios_by_year = {}
        if ratios:
            for r in ratios:
                yr = (r.get("date") or "")[:4]
                if yr:
                    ratios_by_year[yr] = r
        cf_by_year = {}
        if cf:
            for c in cf:
                yr = (c.get("date") or "")[:4]
                if yr:
                    cf_by_year[yr] = c

        # Align income + balance by year
        bs_by_year = {(r.get("date") or "")[:4]: r for r in bs_sorted}
        for inc_row in inc_sorted:
            yr = (inc_row.get("date") or "")[:4]
            if not yr or yr not in bs_by_year:
                continue
            bs_row = bs_by_year[yr]
            r_row = ratios_by_year.get(yr, {})
            cf_row = cf_by_year.get(yr, {})

            equity = float(bs_row.get("totalStockholdersEquity") or 0)
            shares = float(inc_row.get("weightedAverageShsOutDil") or 0)
            ni = float(inc_row.get("netIncome") or 0)
            eps = float(inc_row.get("epsDiluted") or 0)
            rev = float(inc_row.get("revenue") or 0)
            div_paid = abs(float(cf_row.get("commonDividendsPaid") or 0))  # paid is negative in FMP
            dps = (div_paid / shares) if shares > 0 else 0
            bvps = (equity / shares) if shares > 0 and equity > 0 else 0
            pe = float(r_row.get("priceToEarningsRatio") or 0)
            history_rows.append({
                "year": yr, "bvps": bvps, "eps": eps, "dps": dps,
                "shares_mm": shares / 1e6 if shares else 0,
                "revenue_mm": rev / 1e6 if rev else 0,
                "net_income_mm": ni / 1e6 if ni else 0,
                "equity_mm": equity / 1e6 if equity else 0,
                "pe": pe if pe > 0 else None,
            })

    # Take last 5 years for projection math (most recent 5 entries)
    recent5 = history_rows[-5:] if len(history_rows) >= 5 else history_rows
    bvps_latest = recent5[-1]["bvps"] if recent5 else 0
    eps_latest = recent5[-1]["eps"] if recent5 else 0

    # Eligibility — count POSITIVE-EPS years in last 5
    eps_positive_years_5y = sum(1 for r in recent5 if r["eps"] > 0)

    # 5y CAGRs (need first and last positive)
    bvps_cagr_5y = None
    if len(recent5) >= 4 and recent5[0]["bvps"] > 0 and recent5[-1]["bvps"] > 0:
        years_span = len(recent5) - 1
        bvps_cagr_5y = safe_cagr(recent5[0]["bvps"], recent5[-1]["bvps"], years_span)

    eps_cagr_5y = None
    if len(recent5) >= 4 and recent5[0]["eps"] > 0 and recent5[-1]["eps"] > 0:
        years_span = len(recent5) - 1
        eps_cagr_5y = safe_cagr(recent5[0]["eps"], recent5[-1]["eps"], years_span)

    # Median ROE over last 5 years (skip years with negative equity)
    roe_series = []
    for r in recent5:
        if r["equity_mm"] > 0 and r["net_income_mm"]:
            roe_series.append(r["net_income_mm"] / r["equity_mm"])
    roe_median_5y = sorted(roe_series)[len(roe_series) // 2] if roe_series else None

    # Median payout (display + retention identity check)
    payout_series = []
    for r in recent5:
        if r["eps"] > 0 and r["dps"] >= 0:
            payout_series.append(min(r["dps"] / r["eps"], 1.5))
    payout_median_5y = sorted(payout_series)[len(payout_series) // 2] if payout_series else 0

    # Median P/E over last 5 years (filter null/negative and outliers > 100x)
    pe_series_5y = [r["pe"] for r in recent5 if r["pe"] is not None and 0 < r["pe"] < 100]
    pe_median_5y = sorted(pe_series_5y)[len(pe_series_5y) // 2] if len(pe_series_5y) >= 3 else None

    # Median Book Yield (EPS / prior BVPS) over last 5 years
    book_yield_series = []
    recent6 = history_rows[-6:] if len(history_rows) >= 6 else history_rows
    for i in range(1, len(recent6)):
        prev_bvps = recent6[i-1]["bvps"]
        eps = recent6[i]["eps"]
        if prev_bvps > 0:
            book_yield_series.append(eps / prev_bvps)
    book_yield_median_5y = sorted(book_yield_series)[len(book_yield_series) // 2] if book_yield_series else None

    # Persist to v dict for compute_buffett_valuation + downstream display
    v["bvps_latest"] = round(bvps_latest, 2)
    v["eps_latest"] = round(eps_latest, 2)
    v["bvps_cagr_5y"] = round(bvps_cagr_5y, 4) if bvps_cagr_5y is not None else None
    v["eps_cagr_5y"] = round(eps_cagr_5y, 4) if eps_cagr_5y is not None else None
    v["roe_median_5y"] = round(roe_median_5y, 4) if roe_median_5y is not None else None
    v["pe_median_5y"] = round(pe_median_5y, 2) if pe_median_5y is not None else None
    v["payout_median_5y"] = round(payout_median_5y, 4)
    v["book_yield_median_5y"] = round(book_yield_median_5y, 4) if book_yield_median_5y is not None else None
    v["eps_positive_years_5y"] = eps_positive_years_5y

    # Run Buffett valuation (gate-aware; falls through with _evaluated=False on failure)
    buf = compute_buffett_valuation(v, sym, local_price, hurdle=0.10)
    v["buffett_evaluated"] = buf["_evaluated"]
    v["buffett_fallback_reason"] = buf["fallback_reason"]
    v["buffett_method"] = buf["method"]
    v["buffett_g_assumed"] = buf["g_assumed"]
    v["buffett_roe_assumed"] = buf["roe_assumed"]
    v["buffett_pe_median"] = buf["pe_median"]
    v["buffett_eps_5y"] = buf["eps_5y"]
    v["buffett_future_price"] = buf["future_price"]
    v["buffett_fair_value"] = buf["fair_value"]
    v["buffett_upside_pct"] = buf["upside_pct"]

    # Convert future_price + fair_value to price currency for display if FX-mismatched
    if need_fx and buf["_evaluated"]:
        v["buffett_future_price"] *= fx_to_price
        v["buffett_fair_value"] *= fx_to_price

    # Track record array — last 11 years (oldest first)
    v["buffett_history"] = {
        "rows": history_rows,
        "medians": {
            "roe": v["roe_median_5y"],
            "payout": v["payout_median_5y"],
            "pe": v["pe_median_5y"],
        },
        "cagrs": {
            "bvps_5y": v["bvps_cagr_5y"],
            "eps_5y": v["eps_cagr_5y"],
        },
    }

    # Legacy field — retain for any downstream code still reading it.
    # Now points to Buffett fair_value so anything reading intrinsic_avg
    # gets the new methodology automatically.
    v["intrinsic_avg"] = v["buffett_fair_value"] if buf["_evaluated"] else 0
    # 2026-08-20: compare against `price`, NOT `local_price`. intrinsic_avg is
    # buffett_fair_value, which was just converted INTO the price currency
    # (~L2456), while local_price is in the REPORTED currency. Mixing them made
    # HSBA.L read +500% (capped) once the currency fix gave it a real GBp price.
    # Invisible until now because price == local_price whenever the two
    # currencies match, which was every US name and — before the currency
    # resolution landed — every name, since price_currency always defaulted USD.
    # Every OTHER local_price use is a ratio of two reported-currency figures
    # (p_s, p_fcf, pb_compounder, earnings_yield, owner_earnings_yield) and is
    # correct as written; this was the only mismatch.
    if v["intrinsic_avg"] > 0 and price > 0:
        v["margin_of_safety"] = (v["intrinsic_avg"] - price) / price
    else:
        v["margin_of_safety"] = 0

    # ──────────────────────────────────────────────────────────────────
    # v8 (Apr 2026): Margin, growth, and valuation-ratio fields
    # Bruno's five-factor brief requires net margin, FCF margin, and three
    # growth rates (revenue/EPS/FCF) in the composite. These are computed
    # from the same income+cashflow data already loaded above, plus one
    # extra cashflow fetch. Stored on the v dict and surfaced on Stock for
    # compute_composite_v8 to read directly.
    # ──────────────────────────────────────────────────────────────────
    v["net_margin"] = 0.0
    v["fcf_margin"] = 0.0
    v["revenue_yoy"] = 0.0
    v["eps_yoy"] = 0.0
    v["fcf_yoy"] = 0.0
    v["fcf_cagr_3y"] = 0.0
    v["p_fcf"] = 0.0
    v["p_s"] = 0.0
    v["earnings_yield"] = 0.0

    # Net margin (most-recent year)
    if inc and len(inc) >= 1:
        latest_inc = inc[-1]  # already sorted oldest→newest above
        rev_latest = float(latest_inc.get("revenue") or 0)
        ni_latest = float(latest_inc.get("netIncome") or 0)
        eps_latest = float(latest_inc.get("epsDiluted") or 0)
        if rev_latest > 0:
            v["net_margin"] = ni_latest / rev_latest
        if local_price > 0 and eps_latest > 0:
            v["earnings_yield"] = eps_latest / local_price
        # P/S — price / sales per share (Apr 2026)
        shares_latest = float(latest_inc.get("weightedAverageShsOutDil") or 0)
        if shares_latest > 0 and rev_latest > 0 and local_price > 0:
            v["p_s"] = local_price / (rev_latest / shares_latest)

    # Revenue and EPS growth — TTM YoY (most-recent two annual rows)
    if inc and len(inc) >= 2:
        rev_curr = float(inc[-1].get("revenue") or 0)
        rev_prev = float(inc[-2].get("revenue") or 0)
        if rev_prev > 0:
            v["revenue_yoy"] = (rev_curr - rev_prev) / rev_prev
        eps_curr = float(inc[-1].get("epsDiluted") or 0)
        eps_prev = float(inc[-2].get("epsDiluted") or 0)
        if eps_prev > 0 and eps_curr > 0:
            v["eps_yoy"] = (eps_curr - eps_prev) / eps_prev

    # FCF — v1.3.1: cached (same cache key as the limit=11 call above; superset is fine)
    cf = cached_fmp(
        "cash-flow-statement", sym,
        lambda: fmp("cash-flow-statement", {"symbol": sym, "period": "annual", "limit": 5}),
    )
    if cf and len(cf) >= 1:
        cf.sort(key=lambda x: x.get("date", ""))  # oldest → newest
        fcf_series = [float(x.get("freeCashFlow") or 0) for x in cf]
        # FCF margin (latest)
        if inc and len(inc) >= 1:
            rev_latest = float(inc[-1].get("revenue") or 0)
            if rev_latest > 0 and fcf_series[-1]:
                v["fcf_margin"] = fcf_series[-1] / rev_latest
        # FCF YoY
        if len(fcf_series) >= 2 and fcf_series[-2] > 0:
            v["fcf_yoy"] = (fcf_series[-1] - fcf_series[-2]) / fcf_series[-2]
        # FCF 3yr CAGR
        if len(fcf_series) >= 4 and fcf_series[-4] > 0 and fcf_series[-1] > 0:
            v["fcf_cagr_3y"] = safe_cagr(fcf_series[-4], fcf_series[-1], 3)
        # P/FCF — needs FCF per share
        if local_price > 0 and fcf_series[-1] > 0 and inc:
            shares = float(inc[-1].get("weightedAverageShsOutDil") or 0)
            if shares > 0:
                fcf_per_share = fcf_series[-1] / shares
                if fcf_per_share > 0:
                    v["p_fcf"] = local_price / fcf_per_share

    # v4 ML serving (June 2026): expose the four RAW FMP statement payloads
    # (+ financial-scores) for the shared time-model feature builder
    # (time_model_features). The builder needs the actual statement rows
    # newest-first, NOT the derived value_data lookalikes — this is what fixes
    # the computed-wrong live features (f_op_margin fed net_margin, f_fcf_yield
    # fed FCF/revenue, f_roe fed 3y-avg, piotroski/altman fed FMP's real scores
    # instead of the training proxies, etc.). Internal key — rides on the
    # value dict into s._raw / s._ml_inputs, never serialized.
    v["_raw_statements"] = {
        "income": _stmts_newest_first(inc),
        "balance": _stmts_newest_first(bs),
        "cashflow": _stmts_newest_first(cf),
        "key_metrics": _stmts_newest_first(km),
        "financial_scores": (scores[0] if scores and scores[0] else None),
    }

    # Convert intrinsic values to price currency for display.
    # Note: buffett_future_price + buffett_fair_value were already converted
    # above inside the Buffett block. dcf_value + intrinsic_buffett + 
    # intrinsic_avg are kept for backward-compat but no longer drive scoring.
    if need_fx:
        for key in ("dcf_value", "intrinsic_buffett"):
            if v.get(key, 0) > 0:
                v[key] *= fx_to_price

    # Sanity check: MoS should be between -1 and +10
    if abs(v["margin_of_safety"]) > 10:
        log.warning(f"  {sym}: MoS {v['margin_of_safety']:.0%} looks wrong, capping at ±500%")
        v["margin_of_safety"] = max(-5.0, min(5.0, v["margin_of_safety"]))

    # Value score (0-1)
    vs = 0.0
    mos = v["margin_of_safety"]
    vs += min(max(mos, 0), 0.5) * 0.6
    if v["roe_consistent"]: vs += 0.1
    if v["roe_avg"] > 0.15: vs += 0.05
    if v["roic_avg"] > 0.12: vs += 0.05
    if v["gross_margin"] > 0.40: vs += 0.05
    if v["gross_margin_trend"] == "expanding": vs += 0.05
    if v["piotroski"] >= 7: vs += 0.05
    elif v["piotroski"] >= 5: vs += 0.02
    if v["altman_z"] > 3.0: vs += 0.05
    elif v["altman_z"] > 1.8: vs += 0.02
    if v["revenue_cagr_3y"] > 0.15: vs += 0.1
    elif v["revenue_cagr_3y"] > 0.08: vs += 0.05
    if v["eps_cagr_3y"] > 0.15: vs += 0.1
    elif v["eps_cagr_3y"] > 0.08: vs += 0.05
    if v["owner_earnings_yield"] > RISK_FREE: vs += 0.1
    elif v["owner_earnings_yield"] > RISK_FREE * 0.5: vs += 0.05
    v["value_score"] = min(vs, 1.0)

    # Classification
    if v["margin_of_safety"] > 0.30 and v["roe_avg"] > 0.10:
        v["classification"] = "DEEP_VALUE"
    elif v["margin_of_safety"] > 0.10 and v["piotroski"] >= 5:
        v["classification"] = "VALUE"
    elif v["revenue_cagr_3y"] > 0.20 and v["gross_margin"] > 0.50:
        v["classification"] = "QUALITY_GROWTH"
    elif v["revenue_cagr_3y"] > 0.15:
        v["classification"] = "GROWTH"
    elif v["roe_avg"] < 0 or (v["margin_of_safety"] < -0.20
          and not (v["piotroski"] >= 7 and v["gross_margin"] > 0.50)):
        v["classification"] = "SPECULATIVE"
    else:
        v["classification"] = "NEUTRAL"

    # ──────────────────────────────────────────────────────────────────
    # v8 Compounder mode (May 2026) — raw PIT inputs for universe ranking.
    # The actual score (compounder_score_*) is computed at end of screen()
    # across the qualified cohort; here we just emit the three raw metrics.
    # All three are None on failure — the universe-ranker excludes any
    # stock missing any of them.
    #
    # v1.1 (May 11 2026): roe_compounder switched from 1-year PIT to 3-YEAR
    # STRICT AVERAGE. v1.0 review found cyclical-rebound stocks dominating
    # the top picks: CAG (+231% NI YoY) and EXE (+36.5pp OpMd from oil-price
    # recovery). Per-year ROE is still capped at 1.0 before averaging; the
    # average is mean of 3 years. Strict means ALL 3 years need eq > 0,
    # else None. This departs from the handover-validated 1-yr spec —
    # paper-track as discovery, not validation, and revisit in 6 weeks.
    # ──────────────────────────────────────────────────────────────────
    v["roe_compounder"] = None
    v["pb_compounder"] = None
    v["opmargin_delta_compounder"] = None

    # ROE: 3-YEAR STRICT AVERAGE. Requires 3 aligned annual reports with
    # eq > 0 in EVERY year. Per-year cap at 1.0 still applied before mean.
    if bs and inc and len(bs) >= 3 and len(inc) >= 3:
        bs_sorted_c = sorted(bs, key=lambda x: x.get("date", ""))
        # inc is sorted oldest→newest above (line ~1234)
        roes = []
        for i in range(-3, 0):
            ni_i = float(inc[i].get("netIncome") or 0)
            eq_i = float(bs_sorted_c[i].get("totalStockholdersEquity") or 0)
            if eq_i <= 0:
                roes = []
                break
            roes.append(min(ni_i / eq_i, 1.0))
        if len(roes) == 3:
            v["roe_compounder"] = sum(roes) / 3

    # P/B and OpMargin-delta — unchanged. P/B is point-in-time by design.
    # OpMargin-delta is also a "change" metric where smoothing would defeat
    # the purpose. If post-launch top picks remain dominated by margin
    # rebounds (e.g. EXE), revisit to smooth OpMd similarly.
    if bs and inc and len(bs) >= 1 and len(inc) >= 1:
        bs_sorted_c = sorted(bs, key=lambda x: x.get("date", ""))
        latest_bs = bs_sorted_c[-1]
        latest_inc = inc[-1]
        eq = float(latest_bs.get("totalStockholdersEquity") or 0)
        sh = float(latest_inc.get("weightedAverageShsOutDil")
                   or latest_inc.get("weightedAverageShsOut") or 0)
        if eq > 0 and sh > 0 and local_price > 0:
            bvps = eq / sh
            if bvps > 0:
                v["pb_compounder"] = local_price / bvps

    # ─── 9 Valuation Methodologies (May 2026) ─────────────────────────
    # Phase 10g note: these are the LEGACY 9 single-method value lenses. The
    # full basket set is now 12 — convergence (10th), fundamental_momentum
    # (11th) and ev_gp (12th, true EV/Gross Profit) are derived later in
    # save_methodology_picks, not here.
    if bs and cf and len(bs) >= 1 and len(cf) >= 1:
        bs_sorted = sorted(bs, key=lambda x: x.get("date", ""))
        cf_sorted = sorted(cf, key=lambda x: x.get("date", ""))
        inc_sorted = sorted(inc, key=lambda x: x.get("date", ""))
        
        latest_bs = bs_sorted[-1]
        latest_cf = cf_sorted[-1]
        latest_inc = inc_sorted[-1]
        
        # 1. Gather fields in reported (local) currency
        # ── STABILIZATION (May 2026): use 3-year averages for volatile inputs ──
        # Single-year FCF, NI, EBIT can swing 50-100% YoY due to capex cycles,
        # working capital, or one-off items. Averaging over up to 3 years
        # dampens noise and prevents MOS from jumping 80+pp between scans.
        def _avg_field(rows, field, fallback=0.0):
            """Average a field over the last N rows, skipping zeros/nulls."""
            vals = [float(r.get(field) or 0) for r in rows]
            non_zero = [v for v in vals if v != 0]
            return sum(non_zero) / len(non_zero) if non_zero else fallback

        def _avg_field_abs(rows, field, fallback=0.0):
            """Average of absolute values (for capex which FMP reports as negative)."""
            vals = [abs(float(r.get(field) or 0)) for r in rows]
            non_zero = [v for v in vals if v != 0]
            return sum(non_zero) / len(non_zero) if non_zero else fallback

        # Use last 3 years of data for smoothing (or fewer if unavailable)
        recent_inc = inc_sorted[-3:] if len(inc_sorted) >= 3 else inc_sorted
        recent_cf = cf_sorted[-3:] if len(cf_sorted) >= 3 else cf_sorted
        recent_bs = bs_sorted[-3:] if len(bs_sorted) >= 3 else bs_sorted

        # Smoothed inputs (3-year averages)
        net_income = _avg_field(recent_inc, "netIncome")
        ebit = _avg_field(recent_inc, "operatingIncome")
        depreciation = _avg_field(recent_cf, "depreciationAndAmortization",
                                  _avg_field(recent_cf, "depreciation"))
        capex = _avg_field_abs(recent_cf, "capitalExpenditure")
        fcf = _avg_field(recent_cf, "freeCashFlow")
        rd_expense = _avg_field(recent_inc, "researchAndDevelopmentExpenses")

        # ── G1: Cyclical-peak normalization context ──────────────────────
        # The 3yr smoothing above only normalizes if the window spans a trough.
        # When the abnormal period is >=3 years (CALM avian-flu super-cycle) the
        # "smoothed" base is still a peak. Compute a long-window normalized
        # operating margin and flag peaks. Flag-don't-zero: raw FVs unchanged.
        import statistics as _stats

        def _op_margins(rows, lookback=10):
            out = []
            for r in rows[-lookback:]:
                rev = float(r.get("revenue") or 0)
                oi = float(r.get("operatingIncome") or 0)
                if rev > 0:
                    out.append(oi / rev)
            return out

        op_margins = _op_margins(inc_sorted, lookback=10)
        latest_revenue = float(latest_inc.get("revenue") or 0)
        latest_op_margin = (
            float(latest_inc.get("operatingIncome") or 0) / latest_revenue
            if latest_revenue > 0 else 0.0
        )

        cycle_flag = "NORMAL"
        peak_margin_sigma = 0.0
        norm_op_margin = latest_op_margin  # default if insufficient history

        if len(op_margins) >= 5:
            norm_op_margin = _stats.median(op_margins)
            m_mean = _stats.mean(op_margins)
            m_std = _stats.pstdev(op_margins) if len(op_margins) > 1 else 0.0
            if m_std > 0:
                peak_margin_sigma = (latest_op_margin - m_mean) / m_std

        # norm_scale: ratio of median-margin (mid-cycle) EBIT to current EBIT.
        # <1.0 means current earnings sit ABOVE mid-cycle (peak risk → demote).
        normalized_ebit = norm_op_margin * latest_revenue
        norm_scale = (normalized_ebit / ebit) if ebit > 0 and normalized_ebit > 0 else 1.0
        norm_scale = max(0.05, min(2.0, norm_scale))   # guard against extreme ratios

        # G1 (Fork B, May 2026): flag PEAK_CYCLE on EITHER the z-score OR the robust
        # median-based norm_scale. The σ test alone misses sustained multi-year peaks
        # (e.g. CALM's avian-flu super-cycle): the elevated years contaminate the 10yr
        # mean/σ and dilute the z-score (CALM read σ=1.33 < 1.5 → NORMAL), while
        # norm_scale stays robust (CALM=0.61 → earnings ~64% above mid-cycle). A
        # PEAK_CYCLE flag then triggers the MOS normalization in the ranking loop.
        # TROUGH stays σ-only (norm_scale>1.0 is benign, not a risk to demote).
        NORM_SCALE_PEAK = 0.75   # current EBIT > 1.33× mid-cycle → treat as peak
        if len(op_margins) >= 5:
            if peak_margin_sigma > 1.5 or norm_scale < NORM_SCALE_PEAK:
                cycle_flag = "PEAK_CYCLE"
            elif peak_margin_sigma < -1.5:
                cycle_flag = "TROUGH_CYCLE"
        else:
            cycle_flag = "INSUFFICIENT_HISTORY"   # G2 will harden the demotion of these

        v["cycle_flag"] = cycle_flag
        v["peak_margin_sigma"] = round(peak_margin_sigma, 2)
        v["norm_scale"] = round(norm_scale, 3)

        # ── G2a: Structural break / history sufficiency ──────────────────
        # Flag companies with structural discontinuities that make historical
        # data unreliable for projection: recent IPOs, spin-offs, massive
        # share-count jumps (dilution/reverse-splits).
        v["years_history"] = len(inc_sorted)
        structural_break = False
        structural_break_reason = ""

        # IPO recency check: fetch company profile for ipoDate
        try:
            profile = cached_fmp(
                "profile", sym,
                lambda: fmp("profile", {"symbol": sym}),
            )
            if profile and isinstance(profile, list) and len(profile) > 0:
                ipo_str = profile[0].get("ipoDate") or ""
                v["ipo_date"] = ipo_str
                # Populate sector, industry, companyName, and sector_class
                industry_str = profile[0].get("industry") or ""
                sector_str = profile[0].get("sector") or ""
                company_name_str = profile[0].get("companyName") or ""
                v["industry"] = industry_str
                v["sector"] = sector_str
                v["companyName"] = company_name_str
                v["sector_class"] = _sector_class(industry_str)
                if ipo_str:
                    try:
                        ipo_dt = datetime.strptime(ipo_str, "%Y-%m-%d")
                        years_since_ipo = (datetime.now() - ipo_dt).days / 365.25
                        if years_since_ipo < 5:
                            structural_break = True
                            structural_break_reason = f"ipo_{ipo_str[:7]}"
                            log.info(f"  {sym}: G2a structural break — IPO {ipo_str} ({years_since_ipo:.1f}y ago)")
                    except ValueError:
                        pass  # unparseable date — not a break
        except Exception as e:
            log.debug(f"  {sym}: G2a profile fetch failed: {e}")

        # Share-count discontinuity: >50% YoY jump in diluted shares
        if not structural_break and len(inc_sorted) >= 2:
            for i in range(1, len(inc_sorted)):
                shares_curr = float(inc_sorted[i].get("weightedAverageShsOutDil") or
                                    inc_sorted[i].get("weightedAverageShsOut") or 0)
                shares_prev = float(inc_sorted[i-1].get("weightedAverageShsOutDil") or
                                    inc_sorted[i-1].get("weightedAverageShsOut") or 0)
                if shares_prev > 0 and shares_curr > 0:
                    ratio = shares_curr / shares_prev
                    if ratio > 1.5 or ratio < 0.5:  # >50% increase or >50% decrease
                        yr = (inc_sorted[i].get("date") or "")[:4]
                        structural_break = True
                        structural_break_reason = f"share_count_jump_{yr}"
                        log.info(f"  {sym}: G2a structural break — share count {ratio:.2f}x in {yr}")
                        break

        v["structural_break"] = structural_break
        v["structural_break_reason"] = structural_break_reason

        # Normalized EPS for Graham (replaces eps_latest peak-year bypass).
        # Preserve the smoothed net-income / ebit relationship to back out a
        # normalized net income, then per-share it.
        _ni_to_ebit = (net_income / ebit) if ebit > 0 else 0.75  # after-tax fallback
        normalized_net_income = normalized_ebit * _ni_to_ebit
        eps_normalized = (normalized_net_income / shares) if shares > 0 else eps_latest
        v["eps_normalized"] = round(eps_normalized, 4)

        # Point-in-time balance sheet items (latest year — averaging doesn't
        # make sense for stock variables like debt and equity)
        total_assets = float(latest_bs.get("totalAssets") or 0)
        total_equity = float(latest_bs.get("totalStockholdersEquity") or 0)
        current_assets = float(latest_bs.get("totalCurrentAssets") or 0)
        current_liabilities = float(latest_bs.get("totalCurrentLiabilities") or 0)
        long_term_debt = float(latest_bs.get("longTermDebt") or 0)
        shares = float(latest_inc.get("weightedAverageShsOutDil") or latest_inc.get("weightedAverageShsOut") or 0)
        
        # Latest annual EPS (point-in-time for Graham formula)
        eps_latest = float(latest_inc.get("epsDiluted") or latest_inc.get("eps") or 0)
        v["eps_latest"] = eps_latest
        v["statement_shares"] = shares      # fix 3: checked against market value / price downstream

        # Store raw local inputs for leverage gate (latest year, not averaged)
        # FIX (2026-06, AUDIT_PIPELINE_REPORT.md): net debt = total debt − (cash + ST investments),
        # the standard definition. The prior formula (LTD − working capital) sign-flipped into a
        # fake "net cash" for names with large inventory/receivables — ~30 corpus sign-flips.
        total_debt = float(latest_bs.get("totalDebt") or 0)
        if total_debt <= 0:
            total_debt = long_term_debt + float(latest_bs.get("shortTermDebt") or 0)
        cash_sti = float(latest_bs.get("cashAndShortTermInvestments") or 0)
        if cash_sti <= 0:
            cash_sti = (float(latest_bs.get("cashAndCashEquivalents") or 0)
                        + float(latest_bs.get("shortTermInvestments") or 0))
        net_debt_local = total_debt - cash_sti
        v["net_debt_local"] = net_debt_local
        v["ebit_local"] = float(latest_inc.get("operatingIncome") or 0)
        v["depreciation_local"] = float(latest_cf.get("depreciationAndAmortization") or latest_cf.get("depreciation") or 0)
        
        # Store converted to price currency
        v["net_debt"] = net_debt_local * fx_to_price
        v["ebit"] = ebit * fx_to_price
        v["depreciation"] = depreciation * fx_to_price
        v["gross_profit"] = float(latest_inc.get("grossProfit") or 0) * fx_to_price
        v["total_assets"] = total_assets * fx_to_price
        v["fx_to_report"] = fx_to_report
        v["fx_to_price"] = fx_to_price
        
        # 1yr Revenue growth
        rev_growth_1yr = 0.0
        if len(inc_sorted) >= 2:
            rev_c = float(inc_sorted[-1].get("revenue") or 0)
            rev_p = float(inc_sorted[-2].get("revenue") or 0)
            if rev_p > 0:
                rev_growth_1yr = (rev_c - rev_p) / rev_p
                
        # 3yr EPS growth
        eps_growth_3y = v.get("eps_cagr_3y", 0.0)

        # IV15 DE-PEAKED growth (2026-06): project IV15 on the DURABLE per-share growth, with
        # neither the peak NOR the trough cycle position. Carrying BOTH 3yr CAGR endpoints at
        # the through-cycle median margin makes the margin (and the ni/ebit + share conversion)
        # cancel, so the de-peaked normalized-EPS growth reduces to a per-share REVENUE-trend
        # CAGR. This strips a peak latest EPS (CALM ~+109% raw → trend) AND a margin-depressed
        # TROUGH base (UPBD/CMCSA's fake ~70-80% measured off a 2022 trough year). It does NOT
        # extrapolate 15yr of margin expansion (prudent for deep value); a purely price/revenue-
        # driven cyclical (CALM) still reads elevated — the PEAK_CYCLE demotion handles that
        # residual. Falls back to raw eps_cagr_3y when history is short. IV15-ONLY — Graham et
        # al. keep the raw eps_growth_3y. (CAGR is endpoint-based, so a longer WINDOW would not
        # de-peak; normalizing BOTH endpoints does — see the median/norm_scale cycle layer.)
        iv15_eps_growth = eps_growth_3y
        if len(inc_sorted) >= 4:
            def _rev_ps(_r):
                _rv = float(_r.get("revenue") or 0)
                _sh = float(_r.get("weightedAverageShsOutDil") or _r.get("weightedAverageShsOut") or 0)
                return (_rv / _sh) if (_rv > 0 and _sh > 0) else 0.0
            _rps_latest, _rps_base = _rev_ps(inc_sorted[-1]), _rev_ps(inc_sorted[-4])
            if _rps_latest > 0 and _rps_base > 0:
                iv15_eps_growth = safe_cagr(_rps_base, _rps_latest, 3)
        v["iv15_eps_growth"] = round(iv15_eps_growth, 4)

        # Helper for MoS — capped to [-1.0, +0.95] for sanity.
        # Uncapped, (FV-Price)/FV can go to -∞ when FV→0, producing
        # meaningless values like -269% that distort exit metrics.
        def calc_mos(fv, pr):
            if fv <= 0:
                return -1.0
            return max(-1.0, min(0.95, (fv - pr) / fv))

        # ROE — use 5-year median when available (much more stable than 1yr)
        roe_median = v.get("roe_median_5y")
        roe = roe_median if roe_median is not None else (
            net_income / total_equity if total_equity > 0 else 0.0
        )

        # 1. DCF-FCFF
        wacc = 0.10
        growth_est = min(max(roe * 0.5, 0.03), 0.25)
        projected_fcff = fcf
        pv_stage1 = 0.0
        curr_fcff = projected_fcff
        for yr in range(1, 6):
            curr_fcff *= (1 + growth_est * (0.85 ** yr))
            pv_stage1 += curr_fcff / ((1 + wacc) ** yr)
        terminal_fcff = curr_fcff * (1 + 0.025)
        terminal_value = terminal_fcff / (wacc - 0.025)
        pv_terminal = terminal_value / ((1 + wacc) ** 5)
        eq_val = pv_stage1 + pv_terminal - net_debt_local
        fv_dcf_local = eq_val / shares if shares > 0 else 0.0
        v["dcf_value"] = fv_dcf_local * fx_to_price
        v["dcf_fcff_mos"] = calc_mos(v["dcf_value"], price)

        # 2. R&D Capitalized DCF
        adj_net_income = net_income + rd_expense - (rd_expense / 5.0)
        adj_assets = total_assets + rd_expense * 2.5
        adj_equity = total_equity + rd_expense * 2.5
        adj_roe = adj_net_income / adj_equity if adj_equity > 0 else 0.0
        growth_rd = min(max(adj_roe * 0.4, 0.03), 0.20)
        pv_stage1_rd = 0.0
        earn = adj_net_income
        for yr in range(1, 8):
            earn *= (1 + growth_rd * (0.9 ** yr))
            pv_stage1_rd += earn / ((1 + wacc) ** yr)
        terminal_rd = earn * (1 + 0.025) / (wacc - 0.025)
        pv_terminal_rd = terminal_rd / ((1 + wacc) ** 7)
        fv_rd_local = (pv_stage1_rd + pv_terminal_rd) / shares if shares > 0 else 0.0
        v["rd_capitalized_dcf"] = fv_rd_local * fx_to_price
        v["rd_capitalized_dcf_mos"] = calc_mos(v["rd_capitalized_dcf"], price)

        # 3. Owner Earnings Yield
        g_rev = min(max(rev_growth_1yr, 0.0), 1.0)
        maint_capex = capex - capex * (g_rev / (1 + g_rev)) if capex > 0 else 0.0
        if maint_capex <= 0:
            maint_capex = capex * 0.7
        oe = net_income + depreciation - maint_capex
        growth_oe = min(max(roe * 0.4, 0.02), 0.15)
        pv_stage1_oe = 0.0
        oe_t = oe
        for yr in range(1, 11):
            oe_t *= (1 + growth_oe * (0.9 ** yr))
            pv_stage1_oe += oe_t / ((1 + wacc) ** yr)
        terminal_oe = oe_t * 1.025 / (wacc - 0.025)
        pv_terminal_oe = terminal_oe / ((1 + wacc) ** 10)
        fv_oe_local = (pv_stage1_oe + pv_terminal_oe) / shares if shares > 0 else 0.0
        v["owner_earnings"] = fv_oe_local * fx_to_price
        v["owner_earnings_mos"] = calc_mos(v["owner_earnings"], price)
        if shares > 0 and local_price > 0:
            v["owner_earnings_yield"] = (oe / shares) / local_price

        # 4. EPV (Greenwald)
        # Phase 10b (2026-06, methodology_version 2026-06-epv2): Greenwald charges
        # MAINTENANCE capex INSTEAD of accounting D&A, not on top of it:
        #   adjusted = EBIT + D&A − maint capex
        # The old form (EBIT − maint capex) left D&A inside EBIT AND subtracted
        # maint capex again — double-charging capital intensity and structurally
        # punishing D&A-heavy names. Note the fallback below (maint_capex_epv =
        # depreciation when the growth-proxy estimate is unusable) then yields
        # adjusted = EBIT exactly, which is the intended Greenwald default.
        maint_capex_epv = capex - capex * (g_rev / (1 + g_rev)) if capex > 0 else 0.0
        if maint_capex_epv <= 0:
            maint_capex_epv = depreciation if depreciation > 0 else capex * 0.7
        adjusted_earnings = ebit + depreciation - maint_capex_epv
        nopat = adjusted_earnings * (1 - 0.21)
        enterprise_epv = nopat / wacc
        equity_epv = enterprise_epv - net_debt_local
        fv_epv_local = equity_epv / shares if shares > 0 else 0.0
        v["epv_value"] = fv_epv_local * fx_to_price
        v["epv_mos"] = calc_mos(v["epv_value"], price)

        # 5. Graham Revised
        # FIX: negative/zero growth should use g=0 (8.5× P/E), not g=5 (18.5× P/E).
        # A company with shrinking earnings shouldn't get a premium growth multiple.
        g_graham = max(0.0, min(20.0, eps_growth_3y * 100)) if eps_growth_3y > 0 else 0.0
        # G1: use normalized EPS so a peak-year EPS doesn't inflate Graham FV.
        # eps_normalized falls back to eps_latest when history is insufficient.
        graham_eps_base = eps_normalized if eps_normalized > 0 else eps_latest
        fv_graham_local = graham_eps_base * (8.5 + 2 * g_graham)
        v["graham_revised"] = fv_graham_local * fx_to_price
        v["graham_revised_mos"] = max(-1.0, min(0.95, 1.0 - (price / v["graham_revised"]))) if v["graham_revised"] > 0 else -1.0

        # 6. IV15 Deep Value
        # Tightened cap from 40% → 20%: a 40% CAGR for 15 years is unrealistic.
        # Growth = the DE-PEAKED iv15_eps_growth (mid-cycle EPS endpoint), not raw eps_growth_3y.
        g_blend = min(0.20, max(0.02, iv15_eps_growth))
        terminal_mult = min(20.0, max(8.0, g_blend * 100 * 2))
        terminal_fcf = fcf * ((1 + g_blend) ** 15)
        terminal_mcap = terminal_fcf * terminal_mult
        if shares > 0:
            # 8.137 ≈ (1.15)^15 — discounts the 15-year terminal value at a
            # 15% annual return hurdle rate.
            IV15_HURDLE_DIVISOR = 1.15 ** 15  # ≈ 8.137
            fv_iv15_local = terminal_mcap / (shares * IV15_HURDLE_DIVISOR)
        else:
            fv_iv15_local = 0.0
        v["iv15_deep_value"] = fv_iv15_local * fx_to_price
        v["iv15_deep_value_mos"] = max(-1.0, min(0.95, 1.0 - (price / v["iv15_deep_value"]))) if v["iv15_deep_value"] > 0 else -1.0

        # ── G3: growth / terminal sanity ────────────────────
        v["iv15_nogrowth_agreement"] = (v["epv_mos"] > 0) and (v["iv15_deep_value_mos"] > 0)
        v["iv15_saturated"] = (iv15_eps_growth >= 0.20) or (v["iv15_deep_value_mos"] >= 0.95)
        v["forward_eps_growth"] = round(forward_eps_growth, 4)
        v["forward_declining"] = (forward_eps_growth <= -0.10)

    return v

# ---------------------------------------------------------------------------
# 6. NEW: Insider Activity (FMP insider-trading/statistics)
# ---------------------------------------------------------------------------

def get_insider_activity(sym: str) -> dict:
    """Insider score from OPEN-MARKET transactions only (P-Purchase / S-Sale).

    FIX (2026-06, AUDIT_PIPELINE_REPORT.md): the prior version used the insider-trading/statistics
    endpoint, whose totalAcquired aggregates ALL acquisition codes — A-Award grants, M-Exempt
    option exercises, F-InKind tax events — so the "buy ratio" was structurally >=1 from routine
    comp flow even when there were ZERO real purchases (and the `elif total_acquired>0: 5.0` branch
    manufactured a strong-buy from pure grants). 83/159 audited names had a published "insider
    buying" tell with 0 real open-market buys. We now count ONLY P-Purchase (acquisition) and
    S-Sale (disposition) line items.
    """
    result = {"buy_ratio": 0.0, "net_buys": 0, "score": 0.5, "_evaluated": False,
              "open_market_buys": 0, "open_market_sells": 0,
              "buy_shares": 0, "sell_shares": 0}

    data = fmp("insider-trading/search", {"symbol": sym, "page": 0, "limit": 100})
    if not isinstance(data, list) or not data:
        return result
    result["_evaluated"] = True

    buys = sells = 0
    buy_sh = sell_sh = 0.0
    for t in data:
        tt = str(t.get("transactionType") or "").strip().upper()
        ad = str(t.get("acquisitionOrDisposition") or t.get("acquistionOrDisposition") or "").strip().upper()
        try:
            sh = float(t.get("securitiesTransacted") or 0)
        except (TypeError, ValueError):
            sh = 0.0
        if tt.startswith("P-PURCHASE") and ad == "A":      # genuine open-market buy
            buys += 1
            buy_sh += sh
        elif tt.startswith("S-SALE") and ad == "D":         # genuine open-market sale
            sells += 1
            sell_sh += sh

    result["open_market_buys"] = buys
    result["open_market_sells"] = sells
    result["buy_shares"] = int(buy_sh)
    result["sell_shares"] = int(sell_sh)
    result["net_buys"] = buys - sells

    # buy_ratio on real open-market SHARES only; 0.0 when there are no genuine purchases
    if sell_sh > 0:
        result["buy_ratio"] = buy_sh / sell_sh
    elif buy_sh > 0:
        result["buy_ratio"] = 5.0   # genuine buying, no sales — now a REAL signal

    # Score 0-1 from open-market share flow only
    if buys == 0 and sells == 0:
        result["score"] = 0.5       # no open-market activity → neutral, not "buying"
    elif buy_sh > 2 * sell_sh:
        result["score"] = 1.0
    elif buy_sh > sell_sh:
        result["score"] = 0.75
    elif sell_sh > 2 * buy_sh:
        result["score"] = 0.15
    else:
        result["score"] = 0.4

    return result

# ---------------------------------------------------------------------------
# 7. NEW: News Sentiment (FMP search-stock-news)
# ---------------------------------------------------------------------------

def get_news_sentiment(sym: str) -> dict:
    """Fetch recent stock news and estimate sentiment from title keywords."""
    result = {"sentiment": 0.0, "score": 0.5, "count": 0}

    data = fmp("news/stock", {"symbols": sym, "limit": 15})
    if not data:
        return result

    # Simple keyword-based sentiment (no external NLP needed)
    positive_words = {
        "upgrade", "beat", "beats", "surpass", "surge", "soar", "rally", "gain",
        "bullish", "growth", "profit", "outperform", "buy", "strong", "record",
        "breakout", "momentum", "expand", "raise", "boost", "optimistic",
        "dividend", "buyback", "innovation", "breakthrough", "approve", "launch",
    }
    negative_words = {
        "downgrade", "miss", "misses", "decline", "drop", "fall", "crash",
        "bearish", "loss", "underperform", "sell", "weak", "warning", "risk",
        "lawsuit", "investigation", "fraud", "bankruptcy", "layoff", "cut",
        "tariff", "sanction", "recall", "concern", "uncertainty", "plunge",
    }

    scores = []
    for article in data:
        title = (article.get("title", "") + " " + article.get("text", "")[:200]).lower()
        pos = sum(1 for w in positive_words if w in title)
        neg = sum(1 for w in negative_words if w in title)
        total = pos + neg
        if total > 0:
            scores.append((pos - neg) / total)
        else:
            scores.append(0)

    result["count"] = len(data)
    if scores:
        result["sentiment"] = sum(scores) / len(scores)  # -1 to 1
        # Map sentiment to 0-1 score
        result["score"] = min(max((result["sentiment"] + 1) / 2, 0), 1)

    return result

# ---------------------------------------------------------------------------
# 8. NEW: 52-Week Proximity
# ---------------------------------------------------------------------------

def compute_52wk_proximity(quote: dict) -> dict:
    """How close is price to 52wk high? Higher = more bullish."""
    result = {"proximity": 0.5, "score": 0.5}

    yh = quote.get("year_high", 0)
    yl = quote.get("year_low", 0)
    price = quote.get("price", 0)

    if yh > yl > 0 and price > 0:
        # 0 = at 52wk low, 1 = at 52wk high
        result["proximity"] = (price - yl) / (yh - yl)

        # Score: favor stocks near highs but not extreme
        prox = result["proximity"]
        if prox > 0.95:
            result["score"] = 0.7   # at high, might be stretched
        elif prox > 0.80:
            result["score"] = 1.0   # strong, near high
        elif prox > 0.60:
            result["score"] = 0.8   # healthy position
        elif prox > 0.40:
            result["score"] = 0.5   # mid-range
        elif prox > 0.20:
            result["score"] = 0.3   # near lows, might be catching a knife
        else:
            result["score"] = 0.15  # at bottom

    return result

# ---------------------------------------------------------------------------
# 9. NEW: Earnings Momentum
# ---------------------------------------------------------------------------

def compute_earnings_momentum(analyst: dict) -> dict:
    """Score based on EPS beat rate AND improving surprise trend."""
    result = {"momentum": 0.0, "score": 0.5, "_evaluated": False}

    eps_total = analyst.get("eps_total", 0)
    eps_beats = analyst.get("eps_beats", 0)
    surprises = analyst.get("eps_surprises", [])

    if eps_total == 0:
        return result

    # Beat rate component (60% of score)
    beat_rate = eps_beats / eps_total
    beat_component = beat_rate  # 0-1

    # Trend component (40%): are surprises getting bigger/more positive?
    trend_component = 0.5
    if len(surprises) >= 4:
        # surprises are newest-first from FMP, so reverse for chronological
        chron = list(reversed(surprises))
        recent_avg = sum(chron[-2:]) / 2
        earlier_avg = sum(chron[:2]) / 2
        if recent_avg > earlier_avg + 0.02:
            trend_component = 0.9  # improving
        elif recent_avg > earlier_avg - 0.02:
            trend_component = 0.5  # stable
        else:
            trend_component = 0.2  # deteriorating
        result["momentum"] = recent_avg - earlier_avg

    result["score"] = beat_component * 0.6 + trend_component * 0.4
    result["_evaluated"] = True
    return result

# ---------------------------------------------------------------------------
# 10. NEW: Upside Potential (enhanced with DCF cross-check)
# ---------------------------------------------------------------------------
def project_future_eps_buffett(value_data: dict, sym: str) -> tuple:
    """5-year EPS projection.
    
    Returns (eps_5y, method_name, g_capped, _evaluated, fallback_reason).
    method_name is "eps_cagr". On gate failure returns
    (None, None, None, False, reason_string).
    """
    eps_today = value_data.get("eps_latest", 0)
    bvps_cagr_5y = value_data.get("bvps_cagr_5y")
    eps_cagr_5y = value_data.get("eps_cagr_5y")
    book_yield_median_5y = value_data.get("book_yield_median_5y")
    eps_positive = value_data.get("eps_positive_years_5y", 0)

    # Gate: need solid 5y history
    if eps_positive < 4:
        return None, None, None, False, f"only {eps_positive}/5 profitable years"
    if eps_today <= 0:
        return None, None, None, False, "current EPS not positive"

    # g: should be the smallest CAGR between EPS, book yield or BVPS.
    cagrs = []
    if bvps_cagr_5y is not None: cagrs.append(bvps_cagr_5y)
    if eps_cagr_5y is not None: cagrs.append(eps_cagr_5y)
    if book_yield_median_5y is not None: cagrs.append(book_yield_median_5y)
    
    g_best = min(cagrs) if cagrs else 0.05
    g_capped = max(0.02, min(g_best, 0.25))

    eps_5y = eps_today * (1 + g_capped) ** 5

    return eps_5y, "eps_cagr", g_capped, True, None


def compute_buffett_valuation(value_data: dict, sym: str,
                              current_price: float, hurdle: float = 0.10) -> dict:
    """Full Value 5y valuation. Returns dict with all fields needed by
    Stock dataclass. _evaluated=False with fallback_reason on gate failure.
    """
    eps_5y, method, g_capped, evaluated, reason = project_future_eps_buffett(value_data, sym)
    if not evaluated:
        return {"_evaluated": False, "fallback_reason": reason,
                "method": "", "g_assumed": 0.0, "roe_assumed": 0.0,
                "pe_median": 0.0, "eps_5y": 0.0, "future_price": 0.0,
                "fair_value": 0.0, "upside_pct": 0.0}

    pe_median = value_data.get("pe_median_5y")
    if pe_median is None or pe_median <= 0:
        return {"_evaluated": False, "fallback_reason": "no usable P/E history",
                "method": "", "g_assumed": 0.0, "roe_assumed": 0.0,
                "pe_median": 0.0, "eps_5y": 0.0, "future_price": 0.0,
                "fair_value": 0.0, "upside_pct": 0.0}
    pe_capped = max(8.0, min(pe_median, 50.0))

    future_price = eps_5y * pe_capped
    fair_value = future_price / (1 + hurdle) ** 5
    upside_pct = (fair_value - current_price) / current_price * 100 if current_price > 0 else 0

    return {
        "_evaluated": True, "fallback_reason": "",
        "method": method,
        "g_assumed": round(g_capped, 4),
        "roe_assumed": 0.0,
        "pe_median": round(pe_capped, 2),
        "eps_5y": round(eps_5y, 2),
        "future_price": round(future_price, 2),
        "fair_value": round(fair_value, 2),
        "upside_pct": round(upside_pct, 2),
    }
                                
def compute_upside_score(analyst: dict, value: dict, price: float) -> dict:
    """v9 (May 2026): Buffett 5-year MoS at 10% hurdle drives the score.
    Two-method projection (BVPS×ROE or direct EPS CAGR) dispatched in
    project_future_eps_buffett. Analyst target shown side-by-side as
    1-year sanity check. Gate failure falls back to analyst-only with
    a flag the UI surfaces.

    Fields returned:
      consensus_upside       analyst-target upside % (display, 1y horizon)
      buffett_upside         Buffett 5y MoS at 10% hurdle (score driver)
      intrinsic_upside       same as buffett_upside (legacy field name)
      score                  0-1 ladder
      _evaluated             True if EITHER Buffett OR analyst gave us something
      _valuation_method      "buffett" | "fallback_analyst" | "none"
      _fallback_reason       why Buffett gate failed (if relevant)
    """
    result = {"score": 0.0, "consensus_upside": 0, "buffett_upside": 0,
              "intrinsic_upside": 0, "_evaluated": False,
              "_valuation_method": "none", "_fallback_reason": ""}

    if price <= 0:
        return result

    # Analyst-target upside (always shown as 1-year sanity check)
    target = analyst.get("target", 0)
    if target > 0:
        result["consensus_upside"] = round((target - price) / price * 100, 2)

    buffett_evaluated = value.get("buffett_evaluated", False)

    if buffett_evaluated:
        # Primary path: Buffett 5y MoS drives score
        upside_pct = value.get("buffett_upside_pct", 0)
        result["buffett_upside"] = round(upside_pct, 2)
        result["intrinsic_upside"] = round(upside_pct, 2)
        result["_evaluated"] = True
        result["_valuation_method"] = "buffett"
    elif target > 0:
        # Fallback: analyst-only. Flag for UI.
        upside_pct = result["consensus_upside"]
        result["intrinsic_upside"] = upside_pct
        result["_evaluated"] = True
        result["_valuation_method"] = "fallback_analyst"
        result["_fallback_reason"] = value.get("buffett_fallback_reason",
                                               "Buffett gate failed")
    else:
        # No usable signal at all
        return result

    # Score ladder — same as before, applied to whichever upside_pct we got
    upside_pct = result["intrinsic_upside"]
    if upside_pct > 30:    result["score"] = 1.0
    elif upside_pct > 15:  result["score"] = 0.85
    elif upside_pct > 0:   result["score"] = 0.6
    elif upside_pct > -15: result["score"] = 0.35
    elif upside_pct > -30: result["score"] = 0.15
    else:                  result["score"] = 0.0

    return result

# ---------------------------------------------------------------------------
# 11. NEW: Catastrophe Detector (divergence-based)
# ---------------------------------------------------------------------------

def compute_catastrophe(tech: dict, value: dict, analyst: dict, insider: dict) -> dict:
    """
    Detects when multiple signals diverge dangerously.
    Returns score 0-1: 1.0 = healthy, 0.0 = catastrophe.
    Unlike v5 penalty, this is a standalone factor (5% weight).
    """
    result = {"score": 1.0, "flags": []}

    # Financial distress
    az = value.get("altman_z", 0)
    if 0 < az < 1.8:
        result["score"] -= 0.25
        result["flags"].append(f"Altman Z {az:.1f} (distress)")

    # Fundamental weakness
    pio = value.get("piotroski", 0)
    if pio <= 2:
        result["score"] -= 0.20
        result["flags"].append(f"Piotroski {pio}/9")

    # Technical extreme
    rsi = tech.get("rsi", 50)
    if rsi > 85:
        result["score"] -= 0.15
        result["flags"].append(f"RSI {rsi:.0f} (overbought)")
    elif rsi < 15:
        result["score"] -= 0.15
        result["flags"].append(f"RSI {rsi:.0f} (oversold)")

    # Earnings misses
    eps_total = analyst.get("eps_total", 0)
    eps_beats = analyst.get("eps_beats", 0)
    if eps_total >= 3 and eps_beats == 0:
        result["score"] -= 0.15
        result["flags"].append("0 EPS beats in 3+ quarters")

    # Insider exodus
    ins_score = insider.get("score", 0.5)
    if ins_score <= 0.15:
        result["score"] -= 0.15
        result["flags"].append("Heavy insider selling")

    # Bull-value divergence: technicals bearish but looks cheap, or vice versa
    bull = tech.get("bull_score", 5)
    mos = value.get("margin_of_safety", 0)
    if bull >= 8 and mos < -0.30:
        result["score"] -= 0.10
        result["flags"].append("Tech bullish but 30%+ overvalued")
    elif bull <= 2 and mos > 0.50:
        result["score"] -= 0.10
        result["flags"].append("Deep value but no momentum")

    result["score"] = max(result["score"], 0.0)
    return result

# ---------------------------------------------------------------------------
# 11b. NEW v7: Quality Factor (Piotroski + Altman Z + ROE + ROIC + GM)
# ---------------------------------------------------------------------------

def compute_quality_score(value: dict) -> dict:
    """
    Quality factor: combines financial health metrics into a single 0-1 score.
    ML backtest found this is the #2 predictor of outperformance.

    Strict precondition (2026-04-23): piotroski and altman_z must be present
    and non-None. Callers upstream now gate on this. If we reach here with
    None, upstream is broken — fail loudly rather than silently defaulting.
    """
    if value.get("piotroski") is None:
        raise ValueError(
            "compute_quality_score called with missing piotroski; "
            "upstream data-quality gate should have excluded this row."
        )
    # altman_z may be None for Financial Services / Real Estate sectors
    # where Altman's model doesn't apply. Redistribute its weight to
    # Piotroski (the primary quality signal) when that happens.
    result = {"score": 0.0}

    pio = value["piotroski"]
    az = value.get("altman_z")   # None for excluded sectors
    roe = value.get("roe_avg", 0)
    roic = value.get("roic_avg", 0)
    gm = value.get("gross_margin", 0)

    # Piotroski (40% of quality) — strongest single predictor
    result["score"] += (pio / 9) * 0.40

    # Piotroski weight redistributes from 40% -> 60% when Altman Z is
    # unavailable (Financial Services / Real Estate sectors, or non-USD
    # reporters). Adjust Piotroski scoring post-hoc, then skip Altman term.
    if az is None:
        # Subtract the 0.40*Piotroski already added above, re-add at 0.60
        pio = value["piotroski"]
        result["score"] += (pio / 9) * 0.20   # 0.60 - 0.40 = 0.20 bump
    else:
        # Altman Z (20%) — bankruptcy risk filter
        result["score"] += min(az / 20, 1.0) * 0.20

    # ROE (15%) — profitability
    result["score"] += min(max(roe, 0) / 0.30, 1.0) * 0.15

    # ROIC (10%) — capital efficiency
    result["score"] += min(max(roic, 0) / 0.20, 1.0) * 0.10

    # Gross margin (15%) — competitive moat
    result["score"] += min(gm / 0.60, 1.0) * 0.15

    result["score"] = min(result["score"], 1.0)
    return result

# ---------------------------------------------------------------------------
# 11c. NEW v7: Catalyst Factor (event-driven scoring)
# ---------------------------------------------------------------------------

def compute_catalyst_score(sym: str, analyst: dict = None) -> dict:
    """
    Catalyst factor: detects upcoming events that could move the stock.
    Scans: earnings calendar, recent analyst moves, M&A/activist news,
    congressional trading, dividend changes.

    Returns score 0-1: 0.5 = neutral (no events), >0.6 = positive catalyst,
    <0.35 = negative catalyst (downgrades, miss-prone earnings).
    """
    result = {"score": 0.5, "flags": [], "has_catalyst": False,
              "is_risky": False, "days_to_earnings": -1, "_evaluated": False}
    today = datetime.now()
    today_str = today.strftime("%Y-%m-%d")

    # ─── A) Upcoming Earnings ───────────────────────────────────
    # FMP /stable/earnings-calendar does NOT honor a symbol filter — it
    # returns the global calendar for a date range. Fetch 90 days forward
    # ONCE per scan and cache per-symbol. Use date() arithmetic (not datetime)
    # so a same-day scan doesn't read as "-1d" due to time-of-day drift.
    today_date = today.date()

# Populate cache on first call: paginate through 90 days of global earnings.
    # FMP's earnings-calendar appears to cap responses (~700 rows per day across
    # all global exchanges). At 90 days that's tens of thousands of events —
    # without pagination, late dates / less-liquid symbols get silently dropped.
    # May 2026 fix: walk the window in 14-day chunks. CVS was missing from
    # same-day scans despite FMP having the data — repro confirmed via MCP.
    if not EARNINGS_CAL_CACHE:
        chunk_days = 14
        chunks_fetched = 0
        for offset in range(0, 90, chunk_days):
            chunk_start = (today + timedelta(days=offset)).strftime("%Y-%m-%d")
            chunk_end = (today + timedelta(days=min(offset + chunk_days, 90))).strftime("%Y-%m-%d")
            chunk = fmp("earnings-calendar", {"from": chunk_start, "to": chunk_end})
            if chunk and isinstance(chunk, list):
                chunks_fetched += 1
                for ev in chunk:
                    s_ev = ev.get("symbol") or ""
                    d_ev = ev.get("date") or ""
                    if s_ev and d_ev >= today_str:
                        EARNINGS_CAL_CACHE.setdefault(s_ev, []).append(ev)
        for s_ev in EARNINGS_CAL_CACHE:
            EARNINGS_CAL_CACHE[s_ev].sort(key=lambda e: e.get("date", ""))
        if EARNINGS_CAL_CACHE:
            log.info(f"  Earnings calendar cached: {len(EARNINGS_CAL_CACHE)} symbols "
                     f"with upcoming earnings in next 90d ({chunks_fetched}/7 chunks fetched)")
        else:
            # Cache is empty for THIS scan but don't sentinel-block — the
            # per-symbol fallback below will catch real upcoming earnings.
            log.warning("  Earnings calendar bulk fetch returned no usable data; "
                        "relying on per-symbol fallback")

    sym_events = EARNINGS_CAL_CACHE.get(sym, [])
    days_until = None
    if sym_events:
        e = sym_events[0]
        report_date = e.get("date", "")
        try:
            days_until = (datetime.strptime(report_date, "%Y-%m-%d").date() - today_date).days
        except Exception:
            days_until = None

    # May 2026 — the bulk earnings-calendar endpoint serves stale dates for
    # some symbols. Repro: CVS bulk returned 2026-06-11, per-symbol returned
    # 2026-05-06 (FMP's lastUpdated confirms 05-06 is current). When bulk
    # says earnings is >14 days out, verify with per-symbol — for stocks
    # actually reporting in <2 weeks, the bulk's stale date hides the catalyst
    # entirely. The 14-day threshold matches the "earnings in N days" UI gate.
    needs_verification = (
        days_until is None or days_until > 14
    )
    if needs_verification:
        sym_cal = None
        try:
            sym_cal = fmp("earnings", {"symbol": sym, "limit": 4})
        except Exception:
            sym_cal = None
        if sym_cal and isinstance(sym_cal, list):
            future_events = sorted(
                [ev for ev in sym_cal if (ev.get("date") or "") >= today_str],
                key=lambda ev: ev.get("date", ""),
            )
            if future_events:
                e_auth = future_events[0]
                report_date_auth = e_auth.get("date", "")
                try:
                    days_until_auth = (datetime.strptime(report_date_auth, "%Y-%m-%d").date() - today_date).days
                except Exception:
                    days_until_auth = None
                # Use the per-symbol date when it's sooner than the bulk's date
                # (or when bulk had nothing). Never let a stale far-out date
                # override an imminent earnings event.
                if days_until_auth is not None and (
                    days_until is None or days_until_auth < days_until
                ):
                    days_until = days_until_auth
                    # Backfill the cache with the authoritative event for any
                    # later code paths in the same scan that read it.
                    EARNINGS_CAL_CACHE[sym] = [e_auth]

    if days_until is not None:
        result["days_to_earnings"] = days_until
      
        if 0 <= days_until <= 14:
            # Check beat history from analyst data or fresh fetch
            eps_beats = (analyst or {}).get("eps_beats", 0)
            eps_total = (analyst or {}).get("eps_total", 0)

            if eps_total == 0:
                # Fetch if not provided
                hist = fmp("earnings", {"symbol": sym, "limit": 8})
                if hist:
                    for h in hist:
                        a, e2 = h.get("epsActual"), h.get("epsEstimated")
                        if a is not None and e2 is not None:
                            eps_total += 1
                            if float(a) >= float(e2):
                                eps_beats += 1

            beat_rate = eps_beats / eps_total if eps_total > 0 else 0.5

            if beat_rate >= 0.875:
                result["score"] += 0.30
                result["flags"].append(f"Earnings in {days_until}d, {eps_beats}/{eps_total} beat streak")
            elif beat_rate >= 0.75:
                result["score"] += 0.20
                result["flags"].append(f"Earnings in {days_until}d, {eps_beats}/{eps_total} beats")
            elif beat_rate >= 0.5:
                result["score"] += 0.10
                result["flags"].append(f"Earnings in {days_until}d, mixed history")
            else:
                result["score"] -= 0.10
                result["flags"].append(f"⚠ Earnings in {days_until}d, MISS-PRONE ({eps_beats}/{eps_total})")


    # ─── B) Recent Analyst Moves (last 7 days) ─────────────────
    # v1.3.2: cached, 3-day TTL (same cache as get_analyst grades call; limit=30 superset is fine)
    grades = cached_fmp(
        "grades", sym,
        lambda: fmp("grades", {"symbol": sym, "limit": 10}),
    )
    if grades:
        cutoff = (today - timedelta(days=7)).strftime("%Y-%m-%d")
        recent = [g for g in grades if g.get("date", "") >= cutoff]

        upgrades = sum(1 for g in recent if g.get("action") == "upgrade")
        downgrades = sum(1 for g in recent if g.get("action") == "downgrade")

        if upgrades >= 2:
            result["score"] += 0.20
            result["flags"].append(f"{upgrades} upgrades in 7d")
        elif upgrades == 1:
            result["score"] += 0.10
            result["flags"].append(f"1 upgrade in 7d")

        if downgrades >= 2:
            result["score"] -= 0.25
            result["flags"].append(f"⚠ {downgrades} downgrades in 7d")
        elif downgrades == 1:
            result["score"] -= 0.15
            result["flags"].append(f"⚠ 1 downgrade in 7d")

    # ─── C) M&A / Activist / Major Event News (last 14 days) ──
    # v7.2: FMP's REST path `news/stock?symbols=X` is the symbol-filtered
    # endpoint per FMP docs (https://site.financialmodelingprep.com/developer/
    # docs/stable/search-stock-news → example URL uses /stable/news/stock).
    #
    # Earlier in this session I misdiagnosed this via an MCP tool call — the
    # MCP tool has its own endpoint name `stock-news` that maps to the
    # unfiltered global feed, and `search-stock-news` (MCP name) that maps to
    # the REST path `news/stock`. The REST-side path `news/search-stock-news`
    # does NOT exist — it 404s. Cloud Run logs confirmed this with thousands
    # of "FMP 404: news/search-stock-news → []" lines per scan.
    #
    # Keep per-article symbol verification as belt-and-suspenders.
    #
    # v7.2.1 (Apr 20): tightened M&A keyword set. Previously fired on single
    # words like "deal", "bid", "offer", "stake" — all common in routine
    # financial news (analyst price targets, position disclosures, routine
    # announcements). False positives on INVA, CVS, others. Now requires
    # phrases that are genuinely M&A-specific or a confirmed activist action.
    news = fmp("news/stock", {"symbols": sym, "limit": 10})
    if news:
        cutoff = (today - timedelta(days=14)).strftime("%Y-%m-%d")
        # M&A / activist — must be PHRASES, not single ambiguous words
        ma_phrases = [
            "acquisition of", "acquires ", "to acquire",
            "merger with", "merger agreement", "to merge",
            "buyout", "takeover bid", "tender offer",
            "activist investor", "activist campaign", "activist stake",
            "proxy fight", "hostile bid",
            "spin-off", "spinoff", "spin off",
            "definitive agreement", "strategic alternatives",
            "going private", "leveraged buyout", "lbo ",
        ]
        pos_kw = {"approval", "fda", "patent", "contract", "partnership",
                  "launch", "breakthrough", "record revenue"}
        neg_kw = {"lawsuit", "investigation", "fraud", "recall",
                  "warning", "subpoena", "sec inquiry", "delisting"}

        sym_upper = sym.upper()
        for article in news:
            # Guard: if endpoint ever returns unrelated symbols, skip them.
            art_sym = (article.get("symbol", "") or "").upper()
            if art_sym and art_sym != sym_upper:
                continue
            pub = article.get("publishedDate", "")[:10]
            if pub < cutoff:
                continue
            title = (article.get("title", "") + " " + article.get("text", "")[:300]).lower()

            completed_phrases = [
                "completes acquisition", "completes merger", "closes merger",
                "closes acquisition", "closed acquisition", "closed merger",
                "merger closed", "acquisition closed", "acquisition completed",
                "merger completed", "deal closed", "deal completed",
                "completes buyout", "buyout completed", "buyout closed"
            ]
            
            is_completed = any(cp in title for cp in completed_phrases)
            if is_completed:
                result["score"] -= 0.35
                result["flags"].append("Post-event M&A/buyout (already closed/completed)")
                break

            if any(ph in title for ph in ma_phrases):
                result["score"] += 0.25
                result["flags"].append("M&A/activist activity detected")
                break
            if any(kw in title for kw in pos_kw):
                result["score"] += 0.10
                result["flags"].append("Positive catalyst in news")
            if any(kw in title for kw in neg_kw):
                result["score"] -= 0.15
                result["flags"].append("⚠ Negative event in news")

    # ─── D) Congressional Trading (last 30 days) ──────────────

        pass

    # Clamp and set flags
    result["score"] = min(max(result["score"], 0.0), 1.0)
    result["has_catalyst"] = result["score"] > 0.65
    result["is_risky"] = result["score"] < 0.35

    # Catalyst is evaluated if ANY data source returned something
    # (even if no events found — absence of events IS information)
    result["_evaluated"] = bool(EARNINGS_CAL_CACHE or grades or news)

    return result

# ---------------------------------------------------------------------------
# 11d. Smart Money Score (Apr 2026) — LTR-derived weighted factor score
#
# Locked in after the LTR investigation: lambdarank v2 and v3 runs on the
# 247K-row scan_cache panel (test window July 2024 - Feb 2025) consistently
# identified six factors as the only ones carrying real ranking signal.
# Weights below are the average of v2 and v3 feature importance, with the
# four core factors (instflow + trend + inst + quality) accounting for 88%.
#
# NO weight redistribution — missing factors don't add to the score.
#   - US stocks with full coverage:                      0.0 -> 1.00
#   - US stocks missing congressional + sector_momentum: max 0.88
#   - Non-US stocks (institutional_flow unavailable):    score = None
#
# The lack of redistribution is intentional. The score's ceiling itself
# encodes coverage — a 0.55 with full coverage is a different beast from
# a 0.55 where 12% of weight is unfilled. Cross-stock comparison stays
# honest without renormalization tricks.
#
# Pass-2 only: institutional_flow + congressional require US-only pass-2
# enrichment, so smart_money_score is None for pass-1 rows below top-30.
#
# Apr 2026: this score now ALSO drives the v8 composite's smart_money sub-
# factor (see compute_composite_v8). Replaces the previous fold of
# institutional_flow + analyst + insider + transcript + earnings + congressional
# which the LTR investigation showed had little predictive power beyond the 6
# factors weighted here.
# ---------------------------------------------------------------------------

SMART_MONEY_WEIGHTS = {
    "institutional_flow":  0.25,  # 13F flow velocity (US-only, pass-2)
    "trend_strength":      0.25,  # (sma50 - sma200) / sma200
    "institutional":       0.20,  # 13F static accumulation (US-only, pass-2)
    "pt_velocity":         0.10,  # analyst PT velocity (via FMP summary API)
    "quality":             0.10,  # Piotroski + Altman + ROE + ROIC + GM
    "sector_momentum":     0.05,  # stock 60d vs sector 60d (NASDAQ only)
    "congressional":       0.05,  # Senate + House trades (US-only, pass-2)
}
SMART_MONEY_CORE = {"institutional_flow", "trend_strength",
                    "institutional", "quality"}


def compute_smart_money_score(institutional_flow: dict, institutional: dict,
                              quality: dict, sector_momentum: dict,
                              congressional: dict, sma50: float,
                              sma200: float,
                              pt_velocity_score: Optional[float] = None) -> dict:
    """Weighted sum across 7 factors. Returns:
        {score, _evaluated, components, weight_evaluated, missing}

    v1.3 (May 14 2026): Dropped transcript from smart money entirely per user
    request. Kept pt_velocity but replaced the 60d local cache bootstrap
    with a direct call to FMP's stable/price-target-summary endpoint.
    Maintained the softened trend confirmation multiplier (floor 0.30).

    v1.1 (May 11 2026): added pt_velocity (analyst PT 60d % delta) at 10%
    weight. instflow 30→25, trend 28→23, rest unchanged. PT velocity is
    None during bootstrap (first ~60 days of scans) and for stocks with
    no current PT — same "evaluated factors only" pattern as other factors.

    May 2026 (Option C): no core-4 gate. Every stock with at least one
    available factor gets a score. Pass-1 stocks naturally cap below
    pass-2 stocks because available weights sum to ≤ 0.45 vs 1.00
    full-coverage. The score's weight_evaluated already encodes coverage —
    no need for a binary gate on top.

    Trend confirmation multiplier (the key Option C fix):
    when institutional_flow is available, the trend_strength contribution
    is scaled by min(1.0, inst_flow.score * 2):
      - inst_flow = 0.5 (neutral)        → multiplier = 1.0  (full credit)
      - inst_flow = 0.25 (mild distrib)  → multiplier = 0.5  (half credit)
      - inst_flow = 0.0 (strong distrib) → multiplier = 0.0  (no credit)
      - inst_flow = 1.0 (accumulation)   → multiplier = 1.0  (capped)
    Strong distribution kills trend's contribution; neutral or accumulation
    lets trend through unmolested. Fixes the bull-trap pattern where MPWR-
    style names ranked top of SMART$ while institutions were exiting:
    distribution + uptrend now scores like distribution alone.

    When institutional_flow is unavailable (pass-1 stocks), no multiplier
    fires — trend contributes raw. Doesn't create gameability because
    pass-1 stocks already cap at ~0.45 from missing weights.

    score is None ONLY when zero factors are evaluated (extreme edge case
    of missing SMA + missing quality + missing PT). For pass-1 stocks the
    typical output is score ≈ 0.20-0.45 from trend + quality + sector_mom.
    """
    components = {}

    # Institutional flow — must compute first since trend uses it
    if institutional_flow and institutional_flow.get("_evaluated"):
        components["institutional_flow"] = institutional_flow.get("score", 0)

    # Trend strength — apply distribution-aware multiplier when inst_flow present
    if sma50 > 0 and sma200 > 0:
        ts = (sma50 - sma200) / sma200
        trend_raw = _ladder(
            ts,
            [-0.10, -0.02, 0.02, 0.10],
            [0.0, 0.20, 0.50, 0.75, 1.0],
        )
        # v1.2 (May 14 2026): softened trend confirmation multiplier.
        # Old formula: min(1.0, inst_flow * 2) — inst_flow=0.2 → mult=0.4,
        # which wiped 60% of trend. Normal institutional rebalancing was
        # being treated as a strong distribution signal. New formula floors
        # the multiplier at 0.30: only truly extreme distribution (inst_flow
        # near 0.0) cuts trend significantly.
        if "institutional_flow" in components:
            trend_mult = min(1.0, 0.30 + components["institutional_flow"] * 1.4)
        else:
            trend_mult = 1.0
        components["trend_strength"] = trend_raw * trend_mult

    # Institutional accumulation
    if institutional and institutional.get("_evaluated"):
        components["institutional"] = institutional.get("score", 0.5)

    # PT revision velocity (v1.1 May 2026) — None means not yet evaluable
    # (bootstrap period or stock has no current PT). Pattern matches other
    # factors: drop from components rather than substituting a neutral 0.5.
    if pt_velocity_score is not None:
        components["pt_velocity"] = pt_velocity_score

    # Quality — Piotroski + Altman + ROE + ROIC + GM blend
    if quality and quality.get("score") is not None:
        components["quality"] = quality["score"]

    # Optional factors — added only if evaluated
    if sector_momentum and sector_momentum.get("_evaluated"):
        components["sector_momentum"] = sector_momentum.get("score", 0.5)
    if congressional and congressional.get("_evaluated"):
        components["congressional"] = congressional.get("score", 0.5)

    # Edge case: zero factors evaluated → None (no SMA + no quality + no flow)
    if not components:
        return {
            "score": None,
            "_evaluated": False,
            "components": {},
            "weight_evaluated": 0.0,
            "missing": sorted(SMART_MONEY_WEIGHTS.keys()),
        }

    # Weighted sum — NO redistribution. Coverage encoded in score ceiling.
    score = sum(SMART_MONEY_WEIGHTS[k] * v for k, v in components.items())
    weight_used = sum(SMART_MONEY_WEIGHTS[k] for k in components)

    return {
        "score": round(score, 4),
        "_evaluated": True,
        "components": {k: round(v, 4) for k, v in components.items()},
        "weight_evaluated": round(weight_used, 4),
        "missing": sorted(set(SMART_MONEY_WEIGHTS.keys()) - components.keys()),
    }

# ---------------------------------------------------------------------------
# 12. Transcript Sentiment (Claude API) — EXPENSIVE, pass-2 only
# ---------------------------------------------------------------------------

def get_transcript_sentiment(sym: str) -> dict:
    """Fetch latest earnings transcript and analyze with Claude API.
    
    Caching: results are stored in GCS keyed by {symbol}_{year}_Q{quarter}.
    Transcripts are quarterly — no need to re-analyze on every scan.
    At 30 runs/day × 30 stocks, this saves ~870 API calls/day after first run.
    """
    result = {"sentiment": 0.0, "summary": "", "score": 0.5, "_evaluated": False}

    if not ANTHROPIC_KEY:
        log.info(f"  {sym}: no ANTHROPIC_KEY, skipping transcript")
        return result

    # Get latest transcript
    now = datetime.now()
    year = now.year
    # Try current year quarters from most recent backward
    transcript = None
    transcript_year = None
    transcript_quarter = None
    for q in [4, 3, 2, 1]:
        for y in [year, year - 1]:
            # v1.3.1: cached per-quarter, 90-day TTL. Default-arg trick
            # prevents closure from capturing mutated loop variables.
            data = cached_fmp(
                "earning-call-transcript", sym,
                lambda y=y, q=q: fmp("earning-call-transcript", {"symbol": sym, "year": y, "quarter": q}),
                cache_key_suffix=f"{y}Q{q}",
            )
            if data and data[0].get("content"):
                transcript = data[0]
                transcript_year = y
                transcript_quarter = q
                break
        if transcript:
            break

    if not transcript:
        log.info(f"  {sym}: no transcript found")
        return result

    # ── Cache check: skip Claude API if we already analyzed this transcript ──
    cache_key = f"transcript_cache/{sym}_{transcript_year}_Q{transcript_quarter}.json"
    cached = gcs_download(cache_key)
    if cached and cached.get("_evaluated"):
        log.info(f"  {sym}: transcript cache HIT ({transcript_year} Q{transcript_quarter})")
        return cached

    # ── Cache miss: call Claude API ──
    content = transcript.get("content", "")[:8000]  # limit tokens

    try:
        resp = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": ANTHROPIC_KEY,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": "claude-sonnet-4-6",
                "max_tokens": 300,
                "messages": [{"role": "user", "content": f"""Analyze this earnings call transcript for {sym}. Return ONLY a JSON object with:
- "sentiment": float from -1.0 (very bearish) to 1.0 (very bullish) based on management tone, guidance, and confidence
- "summary": string, one-sentence key takeaway (max 100 chars)
- "confidence_signals": list of 2-3 specific bullish/bearish signals you detected

Focus on: forward guidance strength, margin commentary, demand trends, management confidence vs hedging language.

Transcript excerpt:
{content}"""}],
            },
            timeout=30,
        )
        if resp.status_code == 200:
            api_data = resp.json()
            text = ""
            for block in api_data.get("content", []):
                if block.get("type") == "text":
                    text += block.get("text", "")

            # Parse JSON from response
            text = text.strip()
            if text.startswith("```"):
                text = text.split("```")[1]
                if text.startswith("json"):
                    text = text[4:]
            parsed = json.loads(text.strip())
            result["sentiment"] = float(parsed.get("sentiment", 0))
            result["summary"] = parsed.get("summary", "")[:100]
            result["confidence_signals"] = parsed.get("confidence_signals", [])
            # Map -1..1 to 0..1
            result["score"] = min(max((result["sentiment"] + 1) / 2, 0), 1)
            result["_evaluated"] = True
            result["_cached_at"] = now.isoformat()
            result["_transcript_period"] = f"{transcript_year} Q{transcript_quarter}"
            log.info(f"  {sym}: transcript sentiment={result['sentiment']:.2f} ({transcript_year} Q{transcript_quarter})")

            # ── Write to cache ──
            gcs_upload(cache_key, result)
        else:
            log.warning(f"  {sym}: Claude API {resp.status_code} — {resp.text[:120]}")
    except json.JSONDecodeError:
        log.warning(f"  {sym}: failed to parse Claude response")
    except Exception as e:
        log.warning(f"  {sym}: transcript analysis error: {e}")

    return result

# ---------------------------------------------------------------------------
# 13. NEW: Institutional Flows (FMP 13F symbol-positions-summary)
# ---------------------------------------------------------------------------

# v1.2 (May 2026): consolidate the FMP positions-summary call. Previously
# get_institutional_flows() and compute_institutional_flow() each made the
# same FMP call independently — double the API cost per stock with identical
# results. Now both read from this module-level cache, populated on first
# request per symbol.
_INST_POSITIONS_SUMMARY_CACHE: dict[str, dict] = {}


def _fetch_institutional_positions_summary(sym: str) -> Optional[dict]:
    """Cached fetch of FMP institutional-ownership/symbol-positions-summary.
    Returns the single summary dict for the most recent quarter with data
    (one quarter back, then two if empty), or None if no data is available
    (non-US stock or unlisted).

    Cached per-symbol for the duration of the scan — same call returns
    instantly on second use.
    """
    if sym in _INST_POSITIONS_SUMMARY_CACHE:
        return _INST_POSITIONS_SUMMARY_CACHE[sym]

    # 13F filings lag ~45 days past quarter-end. Start one quarter back.
    now = datetime.now()
    cur_q = (now.month - 1) // 3 + 1
    q = cur_q - 1 if cur_q > 1 else 4
    y = now.year if cur_q > 1 else now.year - 1

    # v1.3.2: cached, 5-day TTL with per-quarter suffix
    data = cached_fmp(
        "institutional-ownership/symbol-positions-summary", sym,
        lambda y=y, q=q: fmp("institutional-ownership/symbol-positions-summary",
                             {"symbol": sym, "year": y, "quarter": q}),
        cache_key_suffix=f"{y}Q{q}",
    )
    if not data:
        # One more quarter back as a fallback
        q = q - 1 if q > 1 else 4
        y = y if q != 4 else y - 1
        data = cached_fmp(
            "institutional-ownership/symbol-positions-summary", sym,
            lambda y=y, q=q: fmp("institutional-ownership/symbol-positions-summary",
                                 {"symbol": sym, "year": y, "quarter": q}),
            cache_key_suffix=f"{y}Q{q}",
        )

    if not data or not isinstance(data, list) or not data:
        _INST_POSITIONS_SUMMARY_CACHE[sym] = None
        return None

    # Fetch YoY data (same quarter, previous year) to smooth out seasonal rebalancing
    yoy_data = cached_fmp(
        "institutional-ownership/symbol-positions-summary", sym,
        lambda y=y-1, q=q: fmp("institutional-ownership/symbol-positions-summary",
                             {"symbol": sym, "year": y, "quarter": q}),
        cache_key_suffix=f"{y-1}Q{q}",
    )
    yoy_summary = yoy_data[0] if yoy_data and isinstance(yoy_data, list) else None

    # Stash both the summary dict and the YoY summary
    cached = {"summary": data[0], "year": y, "quarter": q, "yoy_summary": yoy_summary}
    _INST_POSITIONS_SUMMARY_CACHE[sym] = cached
    return cached


def get_institutional_flows(sym: str) -> dict:
    """Check institutional ownership changes. Score 0-1.

    v7.2 fix: 13F filings lag 45 days past quarter-end. Starting at CURRENT
    quarter always returns None. The positions-summary endpoint already
    contains QoQ change fields, so we only need ONE quarter's summary.

    Starts one quarter back (most recent that should be reported) and falls
    back further if empty.

    v7.2.1 Apr 20 — smart-money concentration layer:
    Pull the per-holder 13F extract. Compute top-5 holder share of total 13F
    holdings + the QoQ change in that concentration. Rising concentration
    among top holders = smart money accumulating; falling = distribution.
    Blended into score at 20% weight (small contribution so composite
    distribution isn't disrupted mid-regime).
    """
    result = {"holders_change": 0.0, "accumulation": 0.0, "score": 0.5, "_evaluated": False,
              # New fields (exposed to frontend + future ML retrain)
              "top5_concentration": 0.0,       # % of total 13F holdings held by top 5
              "top5_concentration_delta": 0.0, # QoQ change in that %
              "top_holders": [],               # list of {name, ownership, delta} dicts
              }

    # v1.2: use shared cache instead of direct FMP call
    cached = _fetch_institutional_positions_summary(sym)
    if not cached:
        return result  # non-US or unlisted

    d = cached["summary"]
    yoy = cached.get("yoy_summary")
    y = cached["year"]
    q = cached["quarter"]

    # v1.3 YoY Comparison: Smooths out routine quarter-to-quarter rebalancing
    # by comparing the current quarter against the same quarter from the prior year.
    if yoy:
        last_holders = float(yoy.get("investorsHolding") or 0)
        curr_holders = float(d.get("investorsHolding") or 0)
        holders_delta = curr_holders - last_holders

        last_own_pct = float(yoy.get("ownershipPercent") or 0)
        curr_own_pct = float(d.get("ownershipPercent") or 0)
        own_pct_delta = curr_own_pct - last_own_pct
    else:
        # Fallback to QoQ if YoY data missing
        last_holders = float(d.get("lastInvestorsHolding") or 0)
        holders_delta = float(d.get("investorsHoldingChange") or 0)
        own_pct_delta = float(d.get("ownershipPercentChange") or 0)

    result["holders_change"] = (holders_delta / last_holders) if last_holders > 0 else 0.0
    result["accumulation"] = own_pct_delta / 100.0

    # ─── Smart-money concentration layer ───
    # Pull per-holder extract for same quarter we just used (consistent data).
    # Keep limit tight (top 10) — we only need top-5 aggregation.
    try:
        holders = fmp(
            "institutional-ownership/extract-analytics/holder",
            {"symbol": sym, "year": y, "quarter": q, "limit": 10},
        )
    except Exception:
        holders = None

    if holders and isinstance(holders, list):
        # Sort by ownership (percent-of-float), take top 5
        top5 = sorted(
            holders, key=lambda h: float(h.get("ownership") or 0), reverse=True
        )[:5]
        if top5:
            total_own = sum(float(h.get("ownership") or 0) for h in top5)
            total_own_last = sum(float(h.get("lastOwnership") or 0) for h in top5)
            result["top5_concentration"] = round(total_own, 2)
            result["top5_concentration_delta"] = round(total_own - total_own_last, 2)
            result["top_holders"] = [
                {
                    "name": h.get("investorName") or h.get("investorname") or "Unknown",
                    "ownership": round(float(h.get("ownership") or 0), 2),
                    "delta_pp": round(
                        float(h.get("ownership") or 0) - float(h.get("lastOwnership") or 0), 2
                    ),
                    "shares_change_pct": round(
                        float(h.get("changeInSharesNumberPercentage") or 0), 2
                    ),
                    "is_new": bool(h.get("isNew")),
                }
                for h in top5
            ]

    # ─── Score: continuous function (80% weight) ──────────────────────
    # v1.2 (May 14 2026): replaced coarse 5-bucket ladder with continuous
    # linear scoring. The old ladder had cliff effects: a stock at acc=0.0099
    # scored 0.50, at acc=0.0101 scored 0.75 — a 50% jump for a 0.01pp
    # change. Continuous scoring eliminates these artifacts.
    #
    # Accumulation score: maps ±6pp ownership change to 0-1 linearly (widened for YoY).
    # Holders change score: maps ±15% holder count change to 0-1 linearly (widened for YoY).
    # Blend: 60% accumulation (% of float) + 40% holder count change.
    acc = result["accumulation"]
    hc = result["holders_change"]
    acc_score = max(0.05, min(1.0, 0.5 + acc * 8.33))    # ±0.06 = full range (YoY calibrated)
    hc_score  = max(0.05, min(1.0, 0.5 + hc * 3.33))     # ±0.15 = full range (YoY calibrated)
    base_score = 0.60 * acc_score + 0.40 * hc_score

    # ─── Smart-money layer (20% weight) ───
    # Concentration change: continuous mapping, ±3pp = full range
    conc_delta = result["top5_concentration_delta"]
    conc_score = max(0.05, min(1.0, 0.5 + conc_delta / 6.0))

    # Blend: 80% existing logic, 20% concentration
    result["score"] = round(0.8 * base_score + 0.2 * conc_score, 3)

    result["_evaluated"] = True
    return result

# ---------------------------------------------------------------------------
# 13a. v7.2 NEW: Institutional Flow Factor (13F velocity, US-only)
# ---------------------------------------------------------------------------

def compute_institutional_flow(sym: str) -> dict:
    """Score QoQ flow velocity from 13F positions-summary.

    Distinct from `get_institutional_flows` (the "institutional" factor, 3%) —
    that scores static ownership accumulation. This scores FLOW VELOCITY:
    rate of new positions opening, closing, and ownership-% shifts.

    US-only: positions-summary returns empty for non-US stocks, so we
    gracefully return _evaluated=False and weight redistributes.

    Score components:
      - Net new/closed positions (40%): new - closed, normalized
      - Increased vs reduced positions (25%)
      - Ownership % change (25%): institutions taking more of the float
      - Put/call ratio change (10%, inverse): falling P/C = bullish options
    """
    result = {"score": 0.5, "_evaluated": False,
              "new_positions_change": 0, "closed_positions_change": 0,
              "ownership_pct_change": 0.0, "put_call_delta": 0.0}

    # v1.2: use shared cache (same FMP call used by get_institutional_flows)
    cached = _fetch_institutional_positions_summary(sym)
    if not cached:
        return result  # US-only or FMP returned empty

    d = cached["summary"]
    yoy = cached.get("yoy_summary")

    # v1.3 YoY Comparison
    if yoy:
        new_pos_change = float(d.get("newPositions") or 0) - float(yoy.get("newPositions") or 0)
        closed_pos_change = float(d.get("closedPositions") or 0) - float(yoy.get("closedPositions") or 0)
        inc_pos_change = float(d.get("increasedPositions") or 0) - float(yoy.get("increasedPositions") or 0)
        red_pos_change = float(d.get("reducedPositions") or 0) - float(yoy.get("reducedPositions") or 0)
        own_pct_change = float(d.get("ownershipPercent") or 0) - float(yoy.get("ownershipPercent") or 0)
        pc_ratio_change = float(d.get("putCallRatio") or 0) - float(yoy.get("putCallRatio") or 0)
    else:
        new_pos_change = float(d.get("newPositionsChange") or 0)
        closed_pos_change = float(d.get("closedPositionsChange") or 0)
        inc_pos_change = float(d.get("increasedPositionsChange") or 0)
        red_pos_change = float(d.get("reducedPositionsChange") or 0)
        own_pct_change = float(d.get("ownershipPercentChange") or 0)
        pc_ratio_change = float(d.get("putCallRatioChange") or 0)

    result["new_positions_change"] = new_pos_change
    result["closed_positions_change"] = closed_pos_change
    result["ownership_pct_change"] = own_pct_change
    result["put_call_delta"] = pc_ratio_change

    # ─── Score components (each 0-1, weighted into composite) ───
    # A) Net position flow: net new openings as fraction of openings
    net_pos = new_pos_change - closed_pos_change
    gross_pos = abs(new_pos_change) + abs(closed_pos_change)
    if gross_pos > 0:
        net_pos_score = 0.5 + 0.5 * max(-1, min(1, net_pos / gross_pos))
    else:
        net_pos_score = 0.5

    # B) Increased vs reduced: same logic
    net_change = inc_pos_change - red_pos_change
    gross_change = abs(inc_pos_change) + abs(red_pos_change)
    if gross_change > 0:
        change_score = 0.5 + 0.5 * max(-1, min(1, net_change / gross_change))
    else:
        change_score = 0.5

    # C) Ownership % change: institutions taking/giving up share of float
    # ±3 percentage points is a strong signal; scale linearly
    own_pct_score = 0.5 + max(-0.5, min(0.5, own_pct_change / 6.0))

    # D) Put/call ratio change (inverse — falling P/C = bullish options)
    # ±0.3 is a strong shift
    pc_score = 0.5 - max(-0.5, min(0.5, pc_ratio_change / 0.6))

    result["score"] = (
        net_pos_score * 0.40 +
        change_score * 0.25 +
        own_pct_score * 0.25 +
        pc_score * 0.10
    )
    result["score"] = max(0.0, min(1.0, result["score"]))
    result["_evaluated"] = True
    return result

# ---------------------------------------------------------------------------
# 13b. v7.2 NEW: Sector Momentum Factor (stock vs sector 60d return)
# ---------------------------------------------------------------------------

def compute_sector_momentum(sym: str, price: float, sma50: float,
                            sma200: float, year_high: float, year_low: float) -> dict:
    """Score stock's 60d momentum relative to its sector average.

    Requires SECTOR_MAP[sym] and SECTOR_PERF_CACHE[sector] to be populated
    (both handled in universe build + preload_sector_performance).

    Score interpretation:
      - Stock outperforms sector by >10%: score → 1.0 (leader)
      - Stock matches sector: score → 0.5 (neutral)
      - Stock lags sector by >10%: score → 0.0 (laggard)
    """
    result = {"score": 0.5, "_evaluated": False,
              "sector": "", "stock_60d": 0.0, "sector_60d": 0.0, "spread": 0.0}

    sector = SECTOR_MAP.get(sym, "")
    if not sector or sector not in SECTOR_PERF_CACHE:
        return result  # sector unknown or not preloaded (EU/Asia stocks)

    # Estimate stock 60d return from SMA50 (close proxy for 60-trading-day avg)
    # We don't have a direct 60d return without fetching history, but since SMA50
    # is already in the quote, using (price - sma50) / sma50 is a good stand-in.
    if sma50 <= 0 or price <= 0:
        return result
    stock_60d_proxy = (price - sma50) / sma50

    sector_60d = SECTOR_PERF_CACHE[sector]
    spread = stock_60d_proxy - sector_60d

    result["sector"] = sector
    result["stock_60d"] = round(stock_60d_proxy, 4)
    result["sector_60d"] = round(sector_60d, 4)
    result["spread"] = round(spread, 4)

    # Map spread to 0-1 score. ±20% spread is extreme; use tanh-like scaling.
    # spread = +0.20 → score ≈ 1.0 (sector leader)
    # spread =  0.00 → score = 0.5 (neutral)
    # spread = -0.20 → score ≈ 0.0 (sector laggard)
    result["score"] = 0.5 + max(-0.5, min(0.5, spread / 0.40))
    result["_evaluated"] = True
    return result

# ---------------------------------------------------------------------------
# 13c. v7.2 NEW: Congressional Trading Factor (Senate + House, US-only)
# ---------------------------------------------------------------------------

def compute_congressional(sym: str) -> dict:
    """Score recent Senate + House trading activity.

    FMP stable REST endpoints: `senate-trades` and `house-trades` (confirmed
    per FMP docs, Apr 2026). Earlier v7.2 used `senate-trading`/`house-trading`
    which returned 404 — fixed. Backtest data treated f_congressional as
    constant 0.5, so live signal is novel.

    Scoring:
      - Net buys > net sells, recent-weighted → bullish (>0.5)
      - Opposite → bearish (<0.5)
      - No recent activity → neutral (0.5), _evaluated=False
    """
    result = {"score": 0.5, "_evaluated": False,
              "net_buys": 0, "net_sells": 0, "days_since_last": -1}

    # FMP stable REST endpoints are `senate-trades` and `house-trades` (per FMP docs)
    # — NOT `senate-trading`/`house-trading` which return 404.
    # v1.3.2: cached, 5-day TTL. Empty arrays for non-US tickers are cached too.
    senate = cached_fmp(
        "senate-trades", sym,
        lambda: fmp("senate-trades", {"symbol": sym}),
    ) or []
    house = cached_fmp(
        "house-trades", sym,
        lambda: fmp("house-trades", {"symbol": sym}),
    ) or []
    if not isinstance(senate, list): senate = []
    if not isinstance(house, list): house = []
    all_trades = senate + house
    if not all_trades:
        return result  # no coverage, non-US, or no activity

    # Only count trades in the last 180 days, weight by recency
    today = datetime.now()
    cutoff = (today - timedelta(days=180)).strftime("%Y-%m-%d")
    recent = [t for t in all_trades
              if (t.get("transactionDate") or "") >= cutoff]
    if not recent:
        # Activity exists but nothing recent — treat as no signal but evaluated
        return result

    # Compute days since most recent transaction for optional display
    try:
        latest_date = max(t.get("transactionDate", "") for t in recent)
        result["days_since_last"] = (today - datetime.strptime(latest_date, "%Y-%m-%d")).days
    except (ValueError, TypeError):
        pass

    # Weight each trade by: recency (exponential decay, 90-day half-life)
    # and buy/sell direction. "Purchase" → positive, "Sale"/"Sale (Partial)" → negative.
    bullish_weight = 0.0
    bearish_weight = 0.0
    for t in recent:
        t_date = t.get("transactionDate", "")
        t_type = (t.get("type") or "").lower()
        try:
            days_ago = (today - datetime.strptime(t_date, "%Y-%m-%d")).days
        except (ValueError, TypeError):
            continue
        decay = 0.5 ** (days_ago / 90.0)  # half-life 90 days

        if "purchase" in t_type:
            bullish_weight += decay
            result["net_buys"] += 1
        elif "sale" in t_type:
            bearish_weight += decay
            result["net_sells"] += 1

    total = bullish_weight + bearish_weight
    if total > 0:
        # Score: pure ratio of bullish weight to total weight
        result["score"] = bullish_weight / total
        result["_evaluated"] = True

    return result

# ---------------------------------------------------------------------------
# 14. Composite Score & Signal (v7.2 — DEPRECATED v1.2 May 2026)
# ---------------------------------------------------------------------------
# v7 13-factor composite is no longer used downstream. The only reason this
# function still runs is to populate `factor_scores` dict — which feeds the
# ML model's 13-feature vector (see predict_hit_prob). Truly removing v7
# requires rewriting the ML feature builder to source features directly from
# raw inputs. Scheduled for v1.3.
#
# In the meantime:
#   - composite_v7 still emitted on every stock (diagnostic only; runners ignore)
#   - signal_v7 ignored (no longer assigned to Stock; was BUY/HOLD/SELL)
#   - factor_scores still populated (feeds ML model — DO NOT REMOVE)

ALL_FACTORS = ["technical", "quality", "upside", "proximity", "catalyst",
               "transcript", "institutional", "analyst", "insider", "earnings",
               # v7.2 additions — compute functions pending; return None for now
               "institutional_flow", "sector_momentum", "congressional"]

def compute_composite_v7(
    tech: dict, analyst: dict, value: dict, price: float,
    insider: dict, proximity: dict, earnings: dict,
    upside: dict, quality: dict = None,
    catalyst: dict = None, transcript: dict = None,
    institutional: dict = None,
    institutional_flow: dict = None,
    sector_momentum: dict = None,
    congressional: dict = None,
    weights: dict = None,
) -> tuple:
    """
    13-factor composite (v7.2). Returns (composite, signal, factor_scores, reasons, coverage).

    Factors with no real data are set to None and their weight is redistributed
    to evaluated factors. No free 0.5 for unevaluated factors.

    v7.2 additions (any missing will have weight redistributed):
      - institutional_flow: 13F velocity (US-only, pass-2)
      - sector_momentum: stock return vs sector 60d (requires SECTOR_PERF_CACHE)
      - congressional: Senate + House disclosures (US-only, pass-2)

    Coverage dict: {count, pct, evaluated: [...], missing: [...]}
    """
    base_weights = weights or WEIGHTS

    factors = {}

    # ─── Factor evaluation (None = no real data, weight will be redistributed) ───

    # 1. Technical (35%) — always available (from OHLCV chart)
    factors["technical"] = tech["bull_score"] / 10

    # 2. Quality (14%) — always available (from financial statements)
    if quality and quality.get("score") is not None:
        factors["quality"] = quality["score"]
    else:
        factors["quality"] = None

    # 3. Upside (10%) — available if analyst target OR DCF exists
    if upside.get("_evaluated", False):
        factors["upside"] = upside.get("score", 0)
    else:
        factors["upside"] = None

    # 4. Proximity (8%) — always available (from quote data)
    factors["proximity"] = proximity.get("score", 0.5)

    # 5. Catalyst (8%) — None if no API data returned
    if catalyst and catalyst.get("_evaluated", False):
        factors["catalyst"] = catalyst["score"]
    else:
        factors["catalyst"] = None

    # 6. Transcript (7%) — None if not fetched or Claude API failed
    if transcript and transcript.get("_evaluated", False):
        factors["transcript"] = transcript["score"]
    else:
        factors["transcript"] = None

    # 7. Institutional (5%) — None if not fetched (pass-2 only) or no data
    if institutional and institutional.get("_evaluated", False):
        factors["institutional"] = institutional["score"]
    else:
        factors["institutional"] = None

    # 8. Analyst (5%) — None if no recent grades in last 90 days
    if analyst.get("_grade_evaluated", False):
        factors["analyst"] = analyst["grade_score"]
    else:
        factors["analyst"] = None

    # 9. Insider (4%) — None if FMP returned no insider trade data
    if insider.get("_evaluated", False):
        factors["insider"] = insider["score"]
    else:
        factors["insider"] = None

    # 10. Earnings (4%) — None if no EPS history available
    if earnings.get("_evaluated", False):
        factors["earnings"] = earnings["score"]
    else:
        factors["earnings"] = None

    # ─── v7.2 NEW factors (13-factor composite) ─────────────────────
    # Each compute function sets _evaluated=True if it got real data;
    # otherwise the factor is None and weight redistributes to others.

    # 11. Institutional Flow (9%) — 13F velocity (US-only, pass-2 only)
    if institutional_flow and institutional_flow.get("_evaluated", False):
        factors["institutional_flow"] = institutional_flow["score"]
    else:
        factors["institutional_flow"] = None

    # 12. Sector Momentum (3%) — stock 60d return vs sector average
    if sector_momentum and sector_momentum.get("_evaluated", False):
        factors["sector_momentum"] = sector_momentum["score"]
    else:
        factors["sector_momentum"] = None

    # 13. Congressional (1%) — Senate + House trading (US-only, pass-2 only)
    if congressional and congressional.get("_evaluated", False):
        factors["congressional"] = congressional["score"]
    else:
        factors["congressional"] = None

    # ─── Coverage tracking ───
    evaluated = [f for f in ALL_FACTORS if factors.get(f) is not None]
    missing = [f for f in ALL_FACTORS if factors.get(f) is None]
    coverage = {
        "count": len(evaluated),
        "total": len(ALL_FACTORS),
        "pct": len(evaluated) / len(ALL_FACTORS),
        "evaluated": evaluated,
        "missing": missing,
    }

    # ─── Weight redistribution for missing factors ───
    active_weights = {}
    missing_weight = 0
    for factor, weight in base_weights.items():
        if factors.get(factor) is not None:
            active_weights[factor] = weight
        else:
            missing_weight += weight
            factors[factor] = 0.0  # placeholder (won't affect composite — weight is 0)

    if missing_weight > 0 and active_weights:
        total_active = sum(active_weights.values())
        for factor in active_weights:
            active_weights[factor] += missing_weight * (active_weights[factor] / total_active)
    else:
        active_weights = base_weights.copy()

    # Compute weighted composite (only evaluated factors contribute)
    composite = sum(factors[f] * active_weights.get(f, 0) for f in base_weights
                    if factors.get(f) is not None)

    # Set missing factors to None for frontend (radar chart renders null as dashed/gray)
    # This MUST happen AFTER composite calculation
    for f in missing:
        factors[f] = None

    # Collect reasons
    reasons = []
    if catalyst and catalyst.get("flags"):
        reasons.extend(catalyst["flags"])

    # ─── Signal Classification (v7.1 — composite-band driven) ───────────
    # Backtest proof (15,120 samples, 24 months):
    #   - Composite bands predict outcomes; categorical momentum rules don't
    #   - >0.90: 72% P(+10% 60d) | 0.85-0.90: 53% | 0.75-0.85: 53%
    #   - 0.65-0.75: 44% | <0.65: diminishing returns
    #   - Old v6 BUY/WATCH/HOLD labels all clustered at 56-57% — no differentiation
    # Bearish override remains as safety net for technical breakdowns.

    # Bearish safety net — catches stocks in freefall regardless of fundamentals
    sma50 = tech.get("sma50", 0)
    sma200 = tech.get("sma200", 0)
    price_val = tech.get("price", 0) or value.get("price", 0) or price
    trend_str = (sma50 - sma200) / sma200 if sma200 > 0 else 0
    momentum = (price_val - sma50) / sma50 if sma50 > 0 else 0
    yh = tech.get("year_high", 0)
    yl = tech.get("year_low", 0)
    prox_raw = (price_val - yl) / (yh - yl) if yh > yl > 0 else 0.5
    bull = tech["bull_score"]

    bearish_count = sum([
        trend_str < -0.05,          # downtrend
        momentum < -0.10,           # price well below SMA50
        prox_raw < 0.25,            # near 52wk low
        bull <= 2,                  # no technical support
        composite < 0.30,           # weak composite
    ])

    # ─── Coverage gate: thin-data stocks can't get BUY/STRONG BUY ───
    # Prevents stocks with only 3-4 evaluated factors from inflating via
    # weight redistribution. Requires 7+ factors for full composite range.
    # NOTE: total is 13 in v7.2 but 3 factors have no compute yet → cap is
    # effectively 10 evaluated max; gate still triggers when <7 of 10 have data.
    MIN_COVERAGE_FOR_FULL_SCORE = 7
    COVERAGE_CAP = 0.75  # max composite when coverage < threshold

    if coverage["count"] < MIN_COVERAGE_FOR_FULL_SCORE:
        composite = min(composite, COVERAGE_CAP)
        if composite == COVERAGE_CAP:
            reasons.append(f"COVERAGE CAP: only {coverage['count']}/{coverage['total']} factors evaluated")

    # ─── Signal Classification (v7.2 — tightened thresholds) ────────────
    # Backtest-calibrated P(+10% 60d) by composite band:
    #   ≥0.90: 72% hit | 0.85-0.90: 53% | 0.75-0.85: 44-53% | 0.65-0.75: 43%
    # Old v7.1 thresholds (0.85/0.70/0.55) put the 53%-tier in STRONG BUY,
    # producing 24% STRONG BUY rate. v7.2 reserves STRONG BUY for the
    # genuine 72%-hit tier and compresses intermediate bands accordingly.
    # Bearish override remains as safety net regardless of composite.
    if bearish_count >= 3 or composite < 0.30:
        signal = "SELL"
    elif composite >= 0.90:
        signal = "STRONG BUY"
    elif composite >= 0.80:
        signal = "BUY"
    elif composite >= 0.65:
        signal = "WATCH"
    elif composite >= 0.50:
        signal = "HOLD"
    else:
        signal = "SELL"

    # ─── Catalyst display annotation (NOT a signal override) ───
    has_catalyst = (catalyst or {}).get("has_catalyst", False)
    is_risky = (catalyst or {}).get("is_risky", False)
    if has_catalyst and signal in ("STRONG BUY", "BUY"):
        reasons.append("CATALYST: " + ", ".join((catalyst or {}).get("flags", [])))
    if is_risky and signal in ("STRONG BUY", "BUY", "WATCH"):
        reasons.append("⚠ RISK: " + ", ".join((catalyst or {}).get("flags", [])))

    return composite, signal, factors, reasons, coverage

# ---------------------------------------------------------------------------
# 14b. Composite v8 — Five-factor (Apr 2026)
# ---------------------------------------------------------------------------
# Bruno's five-factor brief, locked in this session:
#   Momentum 25%   — bull_score (Momentum mode) or reversal_score (Fallen Angel)
#   Quality 20%    — net margin 35% + FCF margin 35% + ROIC 30%
#                    Piotroski + Altman dropped from composite, kept on dashboard
#   Growth 20%     — revenue + EPS + FCF, each = 60% TTM YoY + 40% 3yr CAGR
#   Value 20%      — intrinsic upside 40% + P/FCF 30% + earnings yield 30%
#                    Intrinsic = avg(BVPS-projected, analyst consensus)
#                    DCF + intrinsic_buffett dropped from composite
#   Smart Money 15% — Smart Money Score (LTR-derived 6-factor heuristic, Apr 2026)
#                     Replaces previous fold of inst_flow + analyst + insider +
#                     transcript + earnings + congressional which the LTR
#                     investigation showed had little marginal predictive power
#                     beyond the 6 factors compute_smart_money_score weights.
# Absolute thresholds (not sector-relative). Coverage gate retained.
# ---------------------------------------------------------------------------

def _score_growth(yoy, cagr_3y):
    """Score a growth metric as 60/40 TTM-YoY / 3yr-CAGR blend.
    Bruno spec: >25% top, 15-25%, 8-15%, 3-8%, 0-3%, <0%."""
    def _to_score(g):
        if g is None:
            return None
        if g < 0:    return 0.0
        if g < 0.03: return 0.15
        if g < 0.08: return 0.30
        if g < 0.15: return 0.50
        if g < 0.25: return 0.75
        return 1.0
    s_yoy = _to_score(yoy) if yoy is not None else None
    s_cagr = _to_score(cagr_3y) if cagr_3y is not None else None
    if s_yoy is None and s_cagr is None:
        return None
    if s_yoy is None:
        return s_cagr
    if s_cagr is None:
        return s_yoy
    return 0.6 * s_yoy + 0.4 * s_cagr


def compute_quality_v8(value: dict) -> dict:
    """v8 Quality: net margin (35%) + FCF margin (35%) + ROIC (30%).
    Piotroski/Altman are NOT in the composite — they remain on the Stock
    dict and dashboard for visual sanity-checks only.
    Returns {"score": float|None, "_evaluated": bool, ...components}."""
    nm = value.get("net_margin")
    fm = value.get("fcf_margin")
    roic = value.get("roic_avg")
    # Net margin ladder (absolute): >20% best, 10-20%, 5-10%, 0-5%, <0%
    nm_score = _ladder(nm, [0.0, 0.05, 0.10, 0.20], [0.0, 0.25, 0.5, 0.75, 1.0])
    # FCF margin ladder: >15%, 8-15%, 3-8%, 0-3%, <0%
    fm_score = _ladder(fm, [0.0, 0.03, 0.08, 0.15], [0.0, 0.25, 0.5, 0.75, 1.0])
    # ROIC ladder: >20%, 15-20%, 10-15%, 5-10%, <5%
    rc_score = _ladder(roic, [0.05, 0.10, 0.15, 0.20], [0.0, 0.25, 0.5, 0.75, 1.0])
    components = []
    weight_used = 0
    if nm is not None:
        components.append(("net_margin", nm_score, 0.35))
        weight_used += 0.35
    if fm is not None:
        components.append(("fcf_margin", fm_score, 0.35))
        weight_used += 0.35
    if roic is not None and roic != 0:
        components.append(("roic", rc_score, 0.30))
        weight_used += 0.30
    if weight_used == 0:
        return {"score": None, "_evaluated": False,
                "net_margin": nm, "fcf_margin": fm, "roic": roic}
    score = sum(s * (w / weight_used) for _, s, w in components)
    return {"score": round(score, 4), "_evaluated": True,
            "net_margin": nm, "fcf_margin": fm, "roic": roic,
            "net_margin_score": nm_score, "fcf_margin_score": fm_score,
            "roic_score": rc_score}


def compute_growth_v8(value: dict) -> dict:
    """v8 Growth: revenue + EPS + FCF, each = 60/40 TTM-YoY / 3yr-CAGR.
    Each sub-metric weighted 33/33/34. Sub-metric returns None if both
    YoY and 3yr are missing → weight redistributed."""
    rev = _score_growth(value.get("revenue_yoy"), value.get("revenue_cagr_3y"))
    eps = _score_growth(value.get("eps_yoy"), value.get("eps_cagr_3y"))
    fcf = _score_growth(value.get("fcf_yoy"), value.get("fcf_cagr_3y"))
    components = []
    weight_used = 0
    if rev is not None:
        components.append(("revenue", rev, 0.33)); weight_used += 0.33
    if eps is not None:
        components.append(("eps", eps, 0.33)); weight_used += 0.33
    if fcf is not None:
        components.append(("fcf", fcf, 0.34)); weight_used += 0.34
    if weight_used == 0:
        return {"score": None, "_evaluated": False}
    score = sum(s * (w / weight_used) for _, s, w in components)
    return {"score": round(score, 4), "_evaluated": True,
            "revenue_score": rev, "eps_score": eps, "fcf_score": fcf}


def compute_value_v8(value: dict, upside: dict) -> dict:
    """v8 Value: intrinsic upside (40%) + P/FCF (30%) + earnings yield (30%).
    Intrinsic upside uses the combined BVPS+analyst figure already produced
    by compute_upside_score (renamed: result['intrinsic_upside'])."""
    # Intrinsic upside ladder: from compute_upside_score in % (e.g. +25 = 25%)
    iu_pct = upside.get("intrinsic_upside") if upside else None
    iu_score = _ladder(iu_pct, [-30, -15, 0, 15, 30],
                       [0.0, 0.15, 0.35, 0.6, 0.85, 1.0])
    # P/FCF: lower is better. <15 = best, 15-25, 25-40, 40-60, >60 worst
    p_fcf = value.get("p_fcf")
    if p_fcf is None or p_fcf <= 0:
        pf_score = None
    else:
        # invert: small ratio → high score
        if p_fcf < 15:    pf_score = 1.0
        elif p_fcf < 25:  pf_score = 0.75
        elif p_fcf < 40:  pf_score = 0.5
        elif p_fcf < 60:  pf_score = 0.25
        else:             pf_score = 0.0
    # Earnings yield: >8% best, 5-8%, 3-5%, 1-3%, <1%
    ey = value.get("earnings_yield")
    if ey is None or ey <= 0:
        ey_score = None
    else:
        ey_score = _ladder(ey, [0.01, 0.03, 0.05, 0.08],
                           [0.0, 0.25, 0.5, 0.75, 1.0])

    components = []
    weight_used = 0
    if iu_score is not None and upside and upside.get("_evaluated"):
        components.append(("intrinsic_upside", iu_score, 0.40))
        weight_used += 0.40
    if pf_score is not None:
        components.append(("p_fcf", pf_score, 0.30))
        weight_used += 0.30
    if ey_score is not None:
        components.append(("earnings_yield", ey_score, 0.30))
        weight_used += 0.30
    if weight_used == 0:
        return {"score": None, "_evaluated": False}
    score = sum(s * (w / weight_used) for _, s, w in components)
    return {"score": round(score, 4), "_evaluated": True,
            "intrinsic_upside_score": iu_score, "p_fcf_score": pf_score,
            "earnings_yield_score": ey_score}


def qualifies_momentum_v8(tech: dict, value: dict, market_cap: float = 0) -> tuple:
    """Universe gate for Momentum mode. Stocks failing the gate get a `None`
    composite for this mode and are filtered out of the Momentum-sorted list.
    Returns (passes_bool, list_of_failure_reasons).

    Gate criteria (Apr 2026, locked):
      • price > sma_200       — trend intact
      • off-52wk-high ≤ 25%   — not deeply broken; some pullback OK
      • bull_score ≥ 5/10     — minimum technical confirmation
      • revenue_yoy ≥ -10%    — not actively melting (allows mature/cyclical)

    Symmetric in spirit to the FA gate: each gate enforces a structural
    setup, not a fundamental quality threshold (those are scored, not gated).
    """
    fails = []
    price = tech.get("price", 0) or 0
    sma200 = tech.get("sma200", 0) or 0
    yh = tech.get("year_high", 0) or 0
    yl = tech.get("year_low", 0) or 0
    bull = tech.get("bull_score", 0) or 0
    rev_yoy = value.get("revenue_yoy") if value.get("revenue_yoy") is not None else 0

    if price <= 0 or sma200 <= 0:
        fails.append("missing_price_or_sma200")
    elif price < sma200:
        fails.append("below_sma200")

    if yh > 0:
        off_high = (yh - price) / yh
        if off_high > 0.25:
            fails.append(f"off_52wh_{off_high*100:.0f}%")
    else:
        fails.append("missing_year_high")

    if bull < 5:
        fails.append(f"bull_score_{bull}")

    if rev_yoy < -0.10:
        fails.append(f"rev_yoy_{rev_yoy*100:.0f}%")

    return (len(fails) == 0, fails)


def qualifies_fallen_angel_v8(tech: dict, value: dict, raw_quality: dict,
                              market_cap: float = 0) -> tuple:
    """=== DISABLED v1.2 (May 2026) === Preserved for revival.

    The FA gate diverged from the FA flag (in compute_fallen_angel_flags):
    gate described "quality-deep-value oversold" (Pio≥7 + Altman Z>2.5 +
    drawdown>35% + ROE>12%), flag describes "high-growth oversold"
    (rev>15% + RSI<40 + composite<0.50). Different stocks. Bruno chose the
    flag as the single source of truth (May 11 2026). compute_composite_v8
    no longer calls this gate; every stock gets a composite_fallen_angel.
    Basket selection by paper_strategy_runner_fa via fallen_angel_flag.

    To revive: remove the early `return (True, [])` below; the original
    gate body follows for reference.
    """
    return (True, [])
    # ─── Original gate (preserved below, never reached) ───
    # fails = []
    # price = tech.get("price", 0) or 0
    # sma200 = tech.get("sma200", 0) or 0
    # yh = tech.get("year_high", 0) or 0
    # pio = raw_quality.get("piotroski", 0) if raw_quality else 0
    # altz = raw_quality.get("altman_z", 0) if raw_quality else 0
    # roe = value.get("roe_avg", 0) if value else 0
    #
    # if price <= 0 or yh <= 0:
    #     fails.append("missing_price_or_high")
    # else:
    #     drawdown = (yh - price) / yh
    #     if drawdown < 0.35:
    #         fails.append(f"drawdown_only_{drawdown*100:.0f}%")
    #
    # if sma200 <= 0:
    #     fails.append("missing_sma200")
    # elif price >= sma200:
    #     fails.append("above_sma200")
    #
    # if pio < 7:
    #     fails.append(f"piotroski_{pio}")
    # if altz < 2.5:
    #     fails.append(f"altman_z_{altz:.2f}")
    # if roe < 0.12:
    #     fails.append(f"roe_avg_{roe*100:.0f}%")
    # if market_cap > 0 and market_cap < 2e9:
    #     fails.append(f"mkt_cap_{market_cap/1e9:.1f}B")
    #
    # return (len(fails) == 0, fails)


def compute_composite_v8(
    tech: dict, value: dict, upside: dict,
    smart_money: dict = None,
    mode: str = "momentum",
    raw_quality: dict = None, market_cap: float = 0,
) -> tuple:
    """Five-factor composite (v8). Returns (composite, signal, factors_v8,
    reasons, coverage).

    Mode-aware: 'momentum' uses bull_score; 'fallen_angel' uses reversal_score.
    Each sub-factor is None when no real data → weight redistributes across
    evaluated factors. Coverage gate caps composite at 0.75 if <4/5 evaluated.

    Apr 2026: smart_money sub-factor now sourced from the LTR-derived Smart
    Money Score (compute_smart_money_score). Replaces the previous fold of
    inst_flow + analyst + insider + transcript + earnings + congressional.
    `smart_money` arg is the dict returned by compute_smart_money_score.

    v1.2 (May 2026):
      - Fallen-Angel gate REMOVED: every stock gets a composite_fallen_angel
        score. Basket selection is done by paper_strategy_runner_fa via
        `fallen_angel_flag` (computed in compute_fallen_angel_flags). The
        prior gate (Piotroski≥7 + Altman Z>2.5 + drawdown>35% + ROE>12%)
        described "quality-deep-value oversold" while the flag describes
        "high-growth oversold" — different stocks. Bruno's call: flag is
        the source of truth, gate is dead.
      - Signal simplified to QUALIFIED / DISQUALIFIED. The prior
        BUY/HOLD/SELL/WATCH/STRONG BUY classification was confusing and
        unused by runners (which sort by composite, not signal).
      - Bearish safety net dropped (was: cap composite + force SELL when
        3+ of trend/momentum/prox/bull/composite were bearish). Composite
        now stands on its own; runners trust their cohort gates.
    Universe gate retained for momentum mode (qualifies_momentum_v8).
    """
    if mode == "fallen_angel":
        passes, gate_fails = True, []
    else:
        passes, gate_fails = qualifies_momentum_v8(tech, value, market_cap)

    f = {}

    # 1. Momentum — mode-dependent
    if mode == "fallen_angel":
        rev = tech.get("reversal_score", 0)
        f["momentum"] = rev / 10 if rev is not None else None
    else:
        bull = tech.get("bull_score", 0)
        f["momentum"] = bull / 10 if bull is not None else None

    # 2. Quality
    q = compute_quality_v8(value)
    f["quality"] = q["score"]

    # 3. Growth
    g = compute_growth_v8(value)
    f["growth"] = g["score"]

    # 4. Value
    val_block = compute_value_v8(value, upside)
    f["value"] = val_block["score"]

    # 5. Smart Money — sourced from compute_smart_money_score (LTR-derived)
    if smart_money and smart_money.get("_evaluated"):
        f["smart_money"] = smart_money.get("score")
    else:
        f["smart_money"] = None

    # ─── Coverage tracking ───
    evaluated = [k for k, v in f.items() if v is not None]
    missing = [k for k, v in f.items() if v is None]
    coverage = {
        "count": len(evaluated),
        "total": 5,
        "pct": len(evaluated) / 5,
        "evaluated": evaluated,
        "missing": missing,
    }

    # ─── Weight redistribution ───
    active = {k: WEIGHTS_V8[k] for k in evaluated}
    if active:
        missing_weight = sum(WEIGHTS_V8[k] for k in missing)
        total_active = sum(active.values())
        if missing_weight > 0:
            for k in active:
                active[k] += missing_weight * (active[k] / total_active)
        composite = sum(f[k] * active[k] for k in evaluated)
    else:
        composite = 0.0

    # ─── Coverage gate ───
    MIN_COVERAGE_V8 = 4
    COVERAGE_CAP_V8 = 0.75
    reasons = []
    if coverage["count"] < MIN_COVERAGE_V8:
        composite = min(composite, COVERAGE_CAP_V8)
        if composite == COVERAGE_CAP_V8:
            reasons.append(f"COVERAGE CAP: only {coverage['count']}/5 factors evaluated")

    if not passes:
        gate_msg = "GATE: " + ", ".join(gate_fails[:3])
        return (composite, "DISQUALIFIED", f, [gate_msg] + reasons, coverage)

    # v1.2 (May 2026): bearish safety override + BUY/HOLD/SELL signal
    # classification removed (Bruno #6 + #A.1). Stock score now stands as
    # computed; runners filter by their own cohort gates (Compounder flag,
    # FA flag, Momentum gate above) and sort by composite directly.
    return composite, "QUALIFIED", f, reasons, coverage

# ---------------------------------------------------------------------------
# v8 Compounder universe scoring (May 2026)
# ---------------------------------------------------------------------------
# Universe ranks ROE / P/B / OpMargin_delta across the qualified cohort
# (SP500 ex Financial Services / Insurance / Healthcare; equity > 0 implicit
# via roe/pb being None when equity ≤ 0). Equal-weight blend → 0..1 score.
# Stocks outside cohort get signal_compounder_us / _global = "DISQUALIFIED".
COMPOUNDER_EXCLUDED_SECTORS: set = {"Financial Services", "Insurance", "Healthcare"}
COMPOUNDER_US_MIN_MCAP: float = 2_000_000_000  # $2B floor for US cohort (v1.1)
# v1.2 (May 2026): switched US cohort gate from country=='US' to US-listed
# exchange. Catches foreign-domiciled non-ADR common shares listed on US
# exchanges: WIX (IL), Coupang (KR), MNDY (IL), Sea/SE (SG), NU (KY), GRAB
# (KY), CYBR (IL). Side effect: includes ADRs (TSM, BABA, ASML, NVO) — these
# are real common-stock equivalents and acceptable in the universe. Sector
# + mcap + metric gates still apply.
COMPOUNDER_US_EXCHANGES: set = {
    "NYSE", "NASDAQ", "AMEX", "NYSE Arca", "NYSEArca", "BATS",
    "NASDAQ Global Select", "NASDAQ Global Market", "NASDAQ Capital Market",
}


def _rank_compounder_cohort(cohort: list, score_attr: str, rank_attr: str,
                            signal_attr: str, label: str) -> None:
    """Shared helper: assigns score/rank/signal attributes for one cohort.
    Mutates each Stock in the cohort. Empty cohort is a no-op."""
    if not cohort:
        log.info(f"  Compounder/{label}: empty cohort — no scores assigned")
        return

    n = len(cohort)
    denom = max(n - 1, 1)

    sorted_roe = sorted(cohort, key=lambda x: x.roe_compounder, reverse=True)
    sorted_pb = sorted(cohort, key=lambda x: x.pb_compounder)              # lower better
    sorted_opd = sorted(cohort, key=lambda x: x.opmargin_delta_compounder, reverse=True)
    roe_idx = {s.symbol: i for i, s in enumerate(sorted_roe)}
    pb_idx = {s.symbol: i for i, s in enumerate(sorted_pb)}
    opd_idx = {s.symbol: i for i, s in enumerate(sorted_opd)}

    # v1.2 (May 2026): expose per-factor percentile breakdown alongside the
    # composite score so the frontend stock page can render a Compounder
    # breakdown card showing each factor's contribution. Field names use the
    # score_attr prefix so US and Global don't collide:
    #   compounder_score_us       → cmp_us_roe_pct, cmp_us_pb_pct, cmp_us_opd_pct
    #   compounder_score_global   → cmp_global_roe_pct, cmp_global_pb_pct, cmp_global_opd_pct
    # Note: percentiles, not raw values — they encode this stock's RANK in the
    # cohort (1.0 = best in cohort, 0.0 = worst). Score = mean of the three.
    factor_prefix = score_attr.replace("compounder_score_", "cmp_")
    scored = []
    for s in cohort:
        roe_p = 1.0 - (roe_idx[s.symbol] / denom)
        pb_p = 1.0 - (pb_idx[s.symbol] / denom)
        opd_p = 1.0 - (opd_idx[s.symbol] / denom)
        score = (roe_p + pb_p + opd_p) / 3.0
        setattr(s, score_attr, round(score, 4))
        setattr(s, f"{factor_prefix}_roe_pct", round(roe_p, 4))
        setattr(s, f"{factor_prefix}_pb_pct", round(pb_p, 4))
        setattr(s, f"{factor_prefix}_opd_pct", round(opd_p, 4))
        setattr(s, signal_attr, "QUALIFIED")
        scored.append(s)

    scored.sort(key=lambda x: getattr(x, score_attr), reverse=True)
    for i, s in enumerate(scored):
        setattr(s, rank_attr, i + 1)

    top5 = [(s.symbol, getattr(s, score_attr)) for s in scored[:5]]
    log.info(f"  Compounder/{label} cohort: {n} qualified — top-5 {top5}")


def compute_compounder_universe_scores(stocks: list) -> None:
    """Mutates stocks: assigns BOTH US and Global Compounder scores in one pass.
    Runs once after all per-stock fundamentals exist.

    US cohort:     listed on a US exchange (NYSE/NASDAQ/AMEX/etc.), mcap >=
                   COMPOUNDER_US_MIN_MCAP ($2B), ex Fin/Ins/HC, all 3 metrics
                   present. v1.2 (May 2026): switched from country=='US' to
                   exchange-based — catches WIX, Coupang, MNDY, etc. (foreign-
                   domiciled non-ADR common shares on US exchanges). Now also
                   includes ADRs (TSM/BABA/ASML/NVO) as a side effect; these
                   are legitimate common-stock equivalents.
    Global cohort: ex Fin/Ins/HC, all 3 metrics present (no exchange/mcap gate).
    """
    us_cohort = []
    global_cohort = []
    counters = {"excluded_sector": 0, "missing_metric": 0,
                "us_failed_exchange": 0, "us_failed_mcap": 0,
                "global_qualified": 0, "us_qualified": 0}

    for s in stocks:
        # Reset both signals every call (stocks may move in/out between scans).
        s.signal_compounder_us = "DISQUALIFIED"
        s.signal_compounder_global = "DISQUALIFIED"

        if s.sector in COMPOUNDER_EXCLUDED_SECTORS:
            counters["excluded_sector"] += 1
            continue
        if (s.roe_compounder is None or s.pb_compounder is None
                or s.opmargin_delta_compounder is None):
            counters["missing_metric"] += 1
            continue

        # Global cohort: every qualifying stock ex Fin/Ins/HC.
        global_cohort.append(s)
        counters["global_qualified"] += 1

        # US cohort: subset listed on a US exchange + mcap >= $2B.
        exch = (s.exchange or "").strip()
        if exch not in COMPOUNDER_US_EXCHANGES:
            counters["us_failed_exchange"] += 1
            continue
        mcap = s.market_cap or 0
        if mcap < COMPOUNDER_US_MIN_MCAP:
            counters["us_failed_mcap"] += 1
            continue
        us_cohort.append(s)
        counters["us_qualified"] += 1

    log.info(
        f"  Compounder cohorts: "
        f"US={counters['us_qualified']}, "
        f"Global={counters['global_qualified']} "
        f"(excluded: sector={counters['excluded_sector']}, "
        f"missing_metric={counters['missing_metric']}, "
        f"us_failed_exchange={counters['us_failed_exchange']}, "
        f"us_failed_mcap={counters['us_failed_mcap']})"
    )

    _rank_compounder_cohort(
        us_cohort,
        score_attr="compounder_score_us",
        rank_attr="compounder_rank_us",
        signal_attr="signal_compounder_us",
        label="US",
    )
    _rank_compounder_cohort(
        global_cohort,
        score_attr="compounder_score_global",
        rank_attr="compounder_rank_global",
        signal_attr="signal_compounder_global",
        label="Global",
    )


def compute_fallen_angel_flags(stocks: list) -> None:
    """Informational alert flag — NOT a portfolio gate. Per v8 handover:
    rev_growth_1y > 15% AND RSI < 40 AND composite < 0.50 AND price > $1
    AND volume > 100K. Frontend may surface as a small badge.
    """
    count = 0
    for s in stocks:
        rev_yoy = s.revenue_yoy or 0.0
        if (rev_yoy > 0.15
                and s.rsi and s.rsi < 40
                and s.price > 1
                and s.volume > 100_000):
            s.fallen_angel_flag = True
            count += 1
    log.info(f"  Fallen Angel alerts: {count} stocks flagged")


# ---------------------------------------------------------------------------
# 15. Main Screening Loop (Two-Pass Architecture)
# ---------------------------------------------------------------------------
def _compute_fund_features_for_ml(sym, price, value_data):
    """Extract fundamental features for ML model from already-loaded value data."""
    r = {}
    roe = value_data.get("roe_compounder")
    if roe is not None:
        r["f_roe"] = min(roe, 1.0) if roe > 0 else max(roe, -1.0)
    pb = value_data.get("pb_compounder")
    if pb is not None and pb > 0:
        r["f_pb"] = pb
    r["f_op_margin"] = value_data.get("net_margin")
    r["f_op_margin_delta"] = value_data.get("opmargin_delta_compounder")
    r["f_rev_growth"] = value_data.get("revenue_yoy")
    r["f_eps_growth"] = value_data.get("eps_yoy")
    r["f_buyback_yield"] = 0
    r["f_piotroski_pit"] = value_data.get("piotroski", 0)
    az = value_data.get("altman_z", 0)
    r["f_altman_z_pit"] = min(max(az, 0), 20) if az else 0
    r["f_current_ratio"] = 0
    r["f_ps"] = value_data.get("p_s", 0)
    r["f_pe"] = 0
    ey = value_data.get("earnings_yield", 0)
    if ey and ey > 0:
        r["f_pe"] = 1.0 / ey
    r["f_fcf_yield"] = value_data.get("fcf_margin", 0)
    r["f_gross_margin"] = value_data.get("gross_margin", 0)
    r["f_net_margin"] = value_data.get("net_margin", 0)
    r["f_roa"] = 0
    r["f_debt_equity"] = 0
    return r
  
def screen(symbols: list[str], top_n: int = TOP_N) -> list[Stock]:
    log.info(f"Pass 1: Cheap screen on {len(symbols)} stocks")
    quotes = get_quotes_batch(symbols)

    pass1 = []
    for sym, q in quotes.items():
        if q["price"] <= 0:
            continue

        # Pass 1: cheap data only
        # 2026-08-18: contain per-symbol failures. A single IndexError in
        # get_technicals (ragged OHLCV from one bad LSE listing) propagated out
        # of screen() and aborted the whole run — and run_scan_job swallows the
        # exception and exits 0, so the job reported EXECUTION_SUCCEEDED while
        # publishing nothing for five nights. One unusable symbol must cost us
        # that symbol's technicals, not the scan. None falls through to the
        # neutral defaults already defined below.
        try:
            tech = get_technicals(sym, q)
        except Exception as e:
            log.warning(f"  {sym}: technicals failed ({type(e).__name__}: {e}) — neutral defaults")
            tech = None
        if not tech:
            tech = {
                "rsi": 50.0, "macd_signal": "neutral", "adx": 0.0, "bb_pct": 0.5,
                "stoch_rsi": 50.0, "obv_trend": "flat", "bull_score": 0, "bull_reasons": [],
                "reversal_score": 0, "reversal_reasons": []
            }

        analyst = get_analyst(sym)

        # 5-year history filter (legacy) — no longer drops recent IPOs/spin-offs.
        # They stay in the scan for UI deep-dives and Theme discovery. The
        # downstream Compounder/Momentum runner models naturally gate them out if
        # fundamental data is missing.
        value = get_value(sym, q["price"], q.get("currency", "USD"), analyst.get("forward_eps_growth", 0.0))
        if value.get("_insufficient_history"):
            pass # Keep it!

        # Compute pass-1 sub-scores
        proximity = compute_52wk_proximity(q)
        earnings = compute_earnings_momentum(analyst)
        upside = compute_upside_score(analyst, value, q["price"])

        # Quality is the v7 13-factor input. Ensure piotroski is an int.
        if value.get("piotroski") is None:
            value["piotroski"] = 0
            value["altman_z"] = 0
        quality = compute_quality_score(value)

        # Catalyst (cheap-ish) — uses cached earnings calendar
        catalyst = compute_catalyst_score(sym, analyst)

        # NEW v7.2 cheap-pass factors:
        # • sector_momentum requires SECTOR_PERF_CACHE (preloaded once at scan start)
        # • institutional_flow + congressional are pass-2 only (US-only, slow)
        sec_mom = compute_sector_momentum(sym, q["price"], q.get("sma50", 0),
                                          q.get("sma200", 0),
                                          q.get("year_high", 0), q.get("year_low", 0))

        # May 2026: institutional + insider + congressional moved from pass-2
        # to pass-1 so every stock gets a full Smart Money Score and a
        # populated SentimentCard. Cost: ~6 extra FMP calls per stock
        # (positions-summary x2, holder-extract, insider-stats, senate-trades,
        # house-trades). At 0.04s rate limit ≈ 0.24s/stock added.
        # Transcripts (Claude API) + news stay in pass-2.
        # v1.2 (May 2026): get_institutional_flows and compute_institutional_flow
        # now share a single positions-summary fetch via
        # _fetch_institutional_positions_summary (deduplicated).
        inst_flow = compute_institutional_flow(sym)
        inst = get_institutional_flows(sym)
        cong = compute_congressional(sym)
        insider = get_insider_activity(sym)

        # Build Stock
        s = Stock(symbol=sym, price=q["price"], currency=q.get("currency", "USD"))
        s.exchange = SECTOR_EXCHANGE_MAP.get(sym, "")
        s.country = COUNTRY_MAP.get(sym, "")
        s.sector = SECTOR_MAP.get(sym, "") or value.get("sector") or ""
        s.industry = INDUSTRY_MAP.get(sym, "") or value.get("industry") or ""
        s.theme = get_modern_theme(s.industry)
        s.company_name = COMPANY_NAME_MAP.get(sym, "") or value.get("companyName") or ""
        s.sma50 = q.get("sma50", 0); s.sma200 = q.get("sma200", 0)
        s.year_high = q.get("year_high", 0); s.year_low = q.get("year_low", 0)
        s.market_cap = q.get("market_cap", 0); s.volume = q.get("volume", 0)
        s.rsi = tech["rsi"]; s.macd_signal = tech["macd_signal"]
        s.adx = tech["adx"]; s.bb_pct = tech["bb_pct"]; s.stoch_rsi = tech["stoch_rsi"]
        s.obv_trend = tech["obv_trend"]; s.bull_score = tech["bull_score"]
        s.reversal_score = tech.get("reversal_score", 0)
        s.target = analyst["target"]; s.upside = upside["consensus_upside"]
        s.grade_buy = analyst["grade_buy"]; s.grade_total = analyst["grade_total"]
        s.grade_score = analyst["grade_score"]
        s.eps_beats = analyst["eps_beats"]; s.eps_total = analyst["eps_total"]
        # PT revision velocity (Smart Money v1.1)
        s.pt_velocity_60d = analyst.get("pt_velocity_60d")
        s.pt_velocity_score = analyst.get("pt_velocity_score")
        # thin-consensus disclosure (2026-07-08): how many PTs the "consensus" actually contains
        s.target_analyst_count = analyst.get("target_analyst_count")
        s.target_year_avg = analyst.get("target_year_avg")
        s.revenue_cagr_3y = value["revenue_cagr_3y"]
        s.eps_cagr_3y = value["eps_cagr_3y"]
        s.roe_avg = value["roe_avg"]; s.roe_consistent = value["roe_consistent"]
        s.roic_avg = value["roic_avg"]
        s.gross_margin = value["gross_margin"]
        s.gross_margin_trend = value["gross_margin_trend"]
        s.piotroski = value["piotroski"]; s.altman_z = value["altman_z"]
        s.dcf_value = value["dcf_value"]
        s.owner_earnings_yield = value["owner_earnings_yield"]
        s.intrinsic_buffett = value["intrinsic_buffett"]
        s.intrinsic_avg = value["intrinsic_avg"]
        s.margin_of_safety = value["margin_of_safety"]
        s.value_score = value["value_score"];
        s.p_s = value["p_s"]
        s.proximity_52wk = proximity["proximity"]; s.proximity_score = proximity["score"]
        s.earnings_momentum = earnings["momentum"]; s.earnings_score = earnings["score"]
        s.upside_score = upside["score"]
        s.quality_score = quality["score"]
        s.catalyst_score = catalyst["score"]
        s.catalyst_flags = catalyst["flags"]
        s.has_catalyst = catalyst["has_catalyst"]
        s.days_to_earnings = catalyst.get("days_to_earnings", -1)

        # Pass-1 institutional + insider (moved from pass-2 in May 2026).
        # Pass-2 will overwrite with the same values for enriched stocks —
        # idempotent. Non-enriched stocks now have these fields populated
        # in the scan JSON, which feeds the SentimentCard for all stocks.
        s.insider_buy_ratio = insider["buy_ratio"]
        s.insider_net_buys = insider["net_buys"]
        s.insider_score = insider["score"]
        s.inst_holders_change = inst["holders_change"]
        s.inst_accumulation = inst["accumulation"]
        s.inst_score = inst["score"]

        # ─── v8 fields populated from value ───

        # ─── v8 fields populated from value ───
        s.net_margin = value.get("net_margin", 0.0)
        s.fcf_margin = value.get("fcf_margin", 0.0)
        s.revenue_yoy = value.get("revenue_yoy", 0.0)
        s.eps_yoy = value.get("eps_yoy", 0.0)
        s.fcf_yoy = value.get("fcf_yoy", 0.0)
        s.fcf_cagr_3y = value.get("fcf_cagr_3y", 0.0)
        s.p_fcf = value.get("p_fcf", 0.0)
        s.p_s = value.get("p_s", 0.0)
        s.earnings_yield = value.get("earnings_yield", 0.0)
        s.intrinsic_bvps = value.get("intrinsic_bvps", 0.0)
        s.bvps_recent_cagr = value.get("bvps_recent_cagr", 0.0)
        s.bvps_consistency = value.get("bvps_consistency", 0.0)
        s.bvps_upside = upside.get("buffett_upside", 0.0)  # repurposed for backward compat
        s.intrinsic_upside = upside.get("intrinsic_upside", 0.0)
        # v8 Compounder mode raw inputs (May 2026) — score computed at end
        # of screen() across the qualified cohort, not per-stock here.
        s.roe_compounder = value.get("roe_compounder")
        s.pb_compounder = value.get("pb_compounder")
        s.opmargin_delta_compounder = value.get("opmargin_delta_compounder")
        # Buffett 5y valuation (May 2026)
        s.buffett_method = value.get("buffett_method", "")
        s.buffett_g_assumed = value.get("buffett_g_assumed", 0.0)
        s.buffett_roe_assumed = value.get("buffett_roe_assumed", 0.0)
        s.buffett_pe_median = value.get("buffett_pe_median", 0.0)
        s.buffett_eps_5y = value.get("buffett_eps_5y", 0.0)
        s.buffett_future_price = value.get("buffett_future_price", 0.0)
        s.buffett_fair_value = value.get("buffett_fair_value", 0.0)
        s.buffett_evaluated = value.get("buffett_evaluated", False)
        s.buffett_fallback_reason = value.get("buffett_fallback_reason", "")
        s.buffett_history = value.get("buffett_history", {})
        
        # Wire 9 valuation methodologies fields
        s.rd_capitalized_dcf = value.get("rd_capitalized_dcf", 0.0)
        s.owner_earnings = value.get("owner_earnings", 0.0)
        s.epv_value = value.get("epv_value", 0.0)
        s.graham_revised = value.get("graham_revised", 0.0)
        s.iv15_deep_value = value.get("iv15_deep_value", 0.0)
        
        s.dcf_fcff_mos = value.get("dcf_fcff_mos", -1.0)
        s.rd_capitalized_dcf_mos = value.get("rd_capitalized_dcf_mos", -1.0)
        s.owner_earnings_mos = value.get("owner_earnings_mos", -1.0)
        s.epv_mos = value.get("epv_mos", -1.0)
        s.graham_revised_mos = value.get("graham_revised_mos", -1.0)
        s.iv15_deep_value_mos = value.get("iv15_deep_value_mos", -1.0)
        # G1:
        s.cycle_flag = value.get("cycle_flag", "NORMAL")
        s.peak_margin_sigma = value.get("peak_margin_sigma", 0.0)
        s.norm_scale = value.get("norm_scale", 1.0)

        # G2a: structural break / history sufficiency
        s.years_history = value.get("years_history", 99)
        s.structural_break = value.get("structural_break", False)
        s.structural_break_reason = value.get("structural_break_reason", "")
        s.ipo_date = value.get("ipo_date", "")

        # G3: growth / terminal sanity
        s.forward_eps_growth = value.get("forward_eps_growth", 0.0)
        s.iv15_nogrowth_agreement = value.get("iv15_nogrowth_agreement", True)
        s.iv15_saturated = value.get("iv15_saturated", False)

        # G4: sector-methodology applicability
        s.sector_class = value.get("sector_class", "operating")
        
        s.net_debt_local = value.get("net_debt_local", 0.0)
        s.ebit_local = value.get("ebit_local", 0.0)
        s.depreciation_local = value.get("depreciation_local", 0.0)
        s.net_debt = value.get("net_debt", 0.0)
        s.ebit = value.get("ebit", 0.0)
        s.depreciation = value.get("depreciation", 0.0)
        s.gross_profit = value.get("gross_profit", 0.0)
        s.total_assets = value.get("total_assets", 0.0)
        s.eps_latest = value.get("eps_latest", 0.0)
        s.fx_to_report = value.get("fx_to_report", 1.0)
        s.fx_to_price = value.get("fx_to_price", 1.0)
        # The quote payload has no currency field, so Stock.currency was "USD"
        # on all 3589 rows (including pence-quoted LSE names). Use the value
        # resolved from the profile instead, so the UI can render the right
        # unit and downstream consumers can convert.
        s.currency = value.get("price_currency", s.currency)
        # Fix 3 (2026-11-13): after the currency is resolved, check that the statements describe
        # THIS listed line. A mismatch bars the name from every basket; its values are still stored.
        s.statement_shares = value.get("statement_shares", 0.0) or 0.0
        s.basket_exclusion, s.share_count_ratio = _basket_exclusion(
            s.symbol, s.market_cap, s.price, s.currency, s.statement_shares)

        # Override method label when upside used the analyst fallback
        if upside.get("_valuation_method") == "fallback_analyst":
            s.buffett_method = "fallback_analyst"
            if not s.buffett_fallback_reason:
                s.buffett_fallback_reason = upside.get("_fallback_reason", "")

        # Stash raw scores for pass-2 composite (deferred until enrichment)
        s._raw = {
            "tech": tech, "analyst": analyst, "value": value,
            "proximity": proximity, "earnings": earnings,
            "upside": upside, "quality": quality, "catalyst": catalyst,
            "sec_mom": sec_mom,
            "inst_flow": inst_flow, "inst": inst,
            "cong": cong, "insider": insider,
        }

        # v4 ML (June 2026): raw inputs for the shared feature builder.
        # Stashed on a SEPARATE attr because s._raw is dropped at the end of
        # pass 2, while the v4 feature build runs after the options
        # enrichment (pipeline order fix). Bars are slimmed to the 6 fields
        # the builder uses to keep the whole-universe stash small. Gated on
        # the v4 artifact so the v3 prod path keeps its memory profile.
        if ML_MODEL_VERSION == "v4":
            s._raw_statements = value.get("_raw_statements") or {}
            _chart = tech.get("_chart") or []
            s._ml_inputs = {
                "daily_bars": [
                    {"date": b.get("date"), "open": b.get("open"),
                     "high": b.get("high"), "low": b.get("low"),
                     "close": b.get("close"), "volume": b.get("volume")}
                    for b in _chart if b.get("close")
                ],
                "statements": s._raw_statements,
            }
        pass1.append(s)

    log.info(f"Pass 1 complete: {len(pass1)} stocks scored cheaply")

    # Pass 2: enrich top stocks with expensive data (transcripts, institutional)
    # Sort by pass-1 cheap-data composite to pick enrichment candidates
    def cheap_score(s):
        # Quick-and-dirty pass-1 ranking score: bull_score + proximity + upside + quality
        return (s.bull_score / 10) + s.proximity_score + s.upside_score + s.quality_score

    pass1.sort(key=cheap_score, reverse=True)

    # Pass 2 enrichment cohort: top-30 by cheap composite UNION stocks with
    # intrinsic_upside ≥ 20%. The top-30 catches momentum leaders that may
    # have compressed upside; the upside floor catches deep-value names that
    # cheap_score under-ranks. Dedup preserves order (top-30 first).
    UPSIDE_FLOOR_PCT = 20.0
    top_n_pool = pass1[:ENRICH_TOP_N]
    top_n_syms = {s.symbol for s in top_n_pool}
    upside_extra = [
        s for s in pass1[ENRICH_TOP_N:]
        if s.intrinsic_upside is not None
        and s.intrinsic_upside >= UPSIDE_FLOOR_PCT
        and s.symbol not in top_n_syms
    ]
    enrich_pool = top_n_pool + upside_extra
    log.info(
        f"Pass 2 cohort: top-{ENRICH_TOP_N} ({len(top_n_pool)}) "
        f"+ upside≥{UPSIDE_FLOOR_PCT:.0f}% extras ({len(upside_extra)}) "
        f"= {len(enrich_pool)} stocks"
    )

    enriched_results = []
    _options_spread_ok = 0
    _options_spread_fail = 0
    _options_iv_ok = 0
    for s in enrich_pool:
        sym = s.symbol
        raw = s._raw

        # Pass-2 enrichment: only truly expensive calls remain (transcript
        # hits Claude API, news is pass-2 to save FMP quota). insider, inst,
        # inst_flow, cong all moved to pass-1 in May 2026.
        insider = raw["insider"]
        inst = raw["inst"]
        inst_flow = raw["inst_flow"]
        cong = raw["cong"]
        # Retired (Jun 2026): transcript-sentiment (Claude API), news re-fetch, and catastrophe
        # were composite-era enrichment whose outputs are dead (news_*, catastrophe_score,
        # transcript_score never read) or superseded by the Speculair opus dossier. Removed to
        # stop the redundant per-stock Claude + FMP calls. (Composite/ML/factors stay until the
        # frontend is reworked off the composite screener.)

        # Populate enriched fields on Stock
        s.insider_buy_ratio = insider["buy_ratio"]
        s.insider_net_buys = insider["net_buys"]
        s.insider_score = insider["score"]
        s.inst_holders_change = inst["holders_change"]
        s.inst_accumulation = inst["accumulation"]
        s.inst_score = inst["score"]

        # Smart Money Score (Apr 2026) — must be computed BEFORE compute_composite_v8
        # since v8 now reads its smart_money sub-factor from this score.
        # None for non-US stocks (institutional_flow data unavailable).
        sec_mom = raw["sec_mom"]
        sm = compute_smart_money_score(
            institutional_flow=inst_flow,
            institutional=inst,
            quality=raw["quality"],
            sector_momentum=sec_mom,
            congressional=cong,
            sma50=raw["tech"].get("sma50", 0),
            sma200=raw["tech"].get("sma200", 0),
            # THIS stock's pass-1 analyst data. `analyst` (bare) here would be
            # the variable leaked from the LAST pass-1 loop iteration — that bug
            # zeroed the pt_velocity component for every enriched stock.
            pt_velocity_score=raw["analyst"].get("pt_velocity_score"),
        )
        s.smart_money_score = sm["score"]
        s.smart_money_components = sm["components"]
        s.smart_money_weight = sm["weight_evaluated"]

        # Compute v7 composite (13-factor, retained for diagnostics)
        composite_v7, _signal_v7, factors_v7, reasons_v7, coverage_v7 = compute_composite_v7(
            raw["tech"], raw["analyst"], raw["value"], s.price,
            insider, raw["proximity"], raw["earnings"],
            raw["upside"], raw["quality"], raw["catalyst"],
            None, inst, inst_flow, sec_mom, cong,   # transcript-sentiment retired
        )

        # Compute v8 composite — both modes (Option B: dual mode for UI toggle)
        comp_mom, sig_mom, factors_mom, reasons_mom, coverage_mom = compute_composite_v8(
            raw["tech"], raw["value"], raw["upside"],
            smart_money=sm,
            mode="momentum",
            raw_quality=raw["value"], market_cap=s.market_cap,
        )
        comp_fa, sig_fa, factors_fa, reasons_fa, coverage_fa = compute_composite_v8(
            raw["tech"], raw["value"], raw["upside"],
            smart_money=sm,
            mode="fallen_angel",
            raw_quality=raw["value"], market_cap=s.market_cap,
        )

        s.factor_scores = factors_v7        # legacy 13-factor for radar
        s.factors_v8 = factors_mom          # default v8 view = momentum
        s.factors_v8_momentum = factors_mom
        s.factors_v8_fallen_angel = factors_fa
        s.reasons = raw["tech"].get("bull_reasons", []) + reasons_mom
        s.factor_coverage = coverage_v7["count"]
        s.factor_coverage_pct = coverage_v7["pct"]
        s.factors_evaluated = coverage_v7["evaluated"]
        s.factors_missing = coverage_v7["missing"]
        s.mode = "momentum"  # default; frontend can flip via toggle

        # ML probability + fundamental features for ML model.
        # v4 (June 2026): when the v4 artifact is live, prediction is DEFERRED
        # until after the Massive/ThetaData options enrichment (pipeline order
        # fix — see run_v4_ml_predictions). The legacy v3/v2 path below runs
        # UNCHANGED when the v4 pkl is absent.
        if ML_MODEL_VERSION == "v4":
            # Mark the pass-2 enriched cohort: run_v4_ml_predictions predicts
            # ONLY these stocks (the legacy signal_tracker stages every stock
            # with prob>0 — universe-wide predictions would flood it). Marker
            # is dropped in run_v4_ml_predictions' cleanup.
            s._enriched = True
        else:
            if HAS_ML_MODEL:
                s._fund_features = _compute_fund_features_for_ml(s.symbol, s.price, raw["value"])
            s.hit_prob = predict_hit_prob(s)
            # v3 multi-target predictions (30d/60d probability + drawdown)
            if ML_MODEL_VERSION == "v3":
                v3_preds = predict_time_model_v3(s)
                s.hit_prob_10pct_30d = v3_preds["hit_10pct_30d"]
                s.hit_prob_10pct_60d = v3_preds["hit_10pct_60d"]
                s.hit_prob_30d = v3_preds["hit_20pct_30d"]
                s.hit_prob_60d = v3_preds["hit_20pct_60d"]
                s.expected_dd_30d = v3_preds["expected_dd_30d"]
                s.expected_dd_60d = v3_preds["expected_dd_60d"]


        # Drop the _raw stash before output
        if hasattr(s, "_raw"):
            delattr(s, "_raw")

        enriched_results.append(s)



    # Pass 1 stocks NOT enriched still get a v7-only composite (cheap data only,
    # composite-band signal). They appear in the bottom of the JSON table for
    # context but with v8 factors null. This matches the user's request to
    # show enriched stocks at top; non-enriched still display.
    enriched_syms = {s.symbol for s in enrich_pool}
    non_enriched = [s for s in pass1 if s.symbol not in enriched_syms]
    for s in non_enriched:
        raw = s._raw
        # May 2026: pass-1 now has full institutional/insider/congressional.
        # Only transcript remains pass-2-only at this layer.
        composite_v7, signal_v7, factors_v7, reasons_v7, coverage_v7 = compute_composite_v7(
            raw["tech"], raw["analyst"], raw["value"], s.price,
            raw["insider"], raw["proximity"], raw["earnings"], raw["upside"],
            raw["quality"], raw["catalyst"],
            None, raw["inst"], raw["inst_flow"], raw["sec_mom"], raw["cong"],
        )
        # Smart Money Score now fully populated for non-enriched stocks too.
        # v1.3: transcript removed from SMART$ — pass-1 vs pass-2 difference
        # now comes from pt_velocity_score (available only after get_analyst).
        sm = compute_smart_money_score(
            institutional_flow=raw["inst_flow"],
            institutional=raw["inst"],
            quality=raw["quality"],
            sector_momentum=raw["sec_mom"],
            congressional=raw["cong"],
            sma50=raw["tech"].get("sma50", 0),
            sma200=raw["tech"].get("sma200", 0),
            # get_analyst() DOES run in pass-1 (the old None + "no get_analyst()
            # call" comment was wrong) — use the stashed per-stock value.
            pt_velocity_score=raw["analyst"].get("pt_velocity_score"),
        )
        s.smart_money_score = sm["score"]      # None — core-4 not met
        s.smart_money_components = sm["components"]
        s.smart_money_weight = sm["weight_evaluated"]

        # v8 composite without pass-2 enrichment
        comp_mom, sig_mom, factors_mom, _r_mom, _cov_mom = compute_composite_v8(
            raw["tech"], raw["value"], raw["upside"],
            smart_money=sm,
            mode="momentum",
            raw_quality=raw["value"], market_cap=s.market_cap,
        )
        comp_fa, sig_fa, factors_fa, _r_fa, _cov_fa = compute_composite_v8(
            raw["tech"], raw["value"], raw["upside"],
            smart_money=sm,
            mode="fallen_angel",
            raw_quality=raw["value"], market_cap=s.market_cap,
        )
        s.factor_scores = factors_v7
        s.factors_v8 = factors_mom
        s.factors_v8_momentum = factors_mom
        s.factors_v8_fallen_angel = factors_fa
        s.reasons = raw["tech"].get("bull_reasons", []) + reasons_v7
        s.factor_coverage = coverage_v7["count"]
        s.factor_coverage_pct = coverage_v7["pct"]
        s.factors_evaluated = coverage_v7["evaluated"]
        s.factors_missing = coverage_v7["missing"]
        s.hit_prob = 0.0  # not enriched

        if hasattr(s, "_raw"):
            delattr(s, "_raw")

    # Combine enriched + non-enriched, sort by symbol ascending
    all_results = enriched_results + non_enriched
    all_results.sort(key=lambda s: s.symbol)

    # ─── Massive options enrichment (ALL US stocks) ───
    if OPTIONS_AVAILABLE and options_enrich_stock:
        log.info("Massive Options: enriching ALL US stocks with options data...")
        for s in all_results:
            if s.country == "US":
                try:
                    _earnings_date = None
                    if hasattr(s, 'days_to_earnings') and s.days_to_earnings is not None and s.days_to_earnings >= 0:
                        _earnings_date = (datetime.now() + timedelta(days=s.days_to_earnings)).strftime("%Y-%m-%d")
                    
                    # v4: prediction runs AFTER this enrichment, so hit_prob_60d
                    # is still 0.0 here — match the v3 de-facto behavior instead
                    # (every enriched stock had hit_prob_60d>0 → 60 DTE; rest 35).
                    if ML_MODEL_VERSION == "v4":
                        _target_dte = 60 if getattr(s, "_enriched", False) else 35
                    else:
                        _target_dte = 60 if getattr(s, "hit_prob_60d", 0.0) > 0.0 else 35
                    options_data = options_enrich_stock(
                        symbol=s.symbol,
                        composite=0.0,
                        hit_prob=s.hit_prob,
                        earnings_date=_earnings_date,
                        collect_term_structure=True,
                        collect_earnings_move=True,
                        target_dte=_target_dte,
                        # v4-only: full-chain fetch + ml_chain/iv-history stash.
                        # False (default) = pre-v4 windowed prod behavior.
                        ml_features=(ML_MODEL_VERSION == "v4"),
                    )
                    if options_data:
                        s.options_iv_current = options_data.get("iv_current")
                        s.options_iv_rank = options_data.get("iv_rank")
                        s.options_iv_samples = options_data.get("iv_samples", 0)
                        s.options_spread = options_data.get("spread")
                        if s.options_spread:
                            _options_spread_ok += 1
                        else:
                            _options_spread_fail += 1
                        if s.options_iv_current is not None:
                            _options_iv_ok += 1
                        s.options_pc_ratio = options_data.get("pc_ratio")
                        s.options_pc_oi_ratio = options_data.get("pc_oi_ratio")
                        s.options_skew_25d = options_data.get("skew_25d")
                        s.options_total_open_interest = options_data.get("total_open_interest")
                        s.options_iv_30d = options_data.get("iv_30d")
                        s.options_iv_60d = options_data.get("iv_60d")
                        s.options_iv_90d = options_data.get("iv_90d")
                        s.options_term_structure = options_data.get("term_structure")
                        s.options_implied_earnings_move = options_data.get("implied_earnings_move")
                        # v4 ML (June 2026): reuse this single ThetaData fetch
                        # for the shared feature builder — full chain in the
                        # builder's flat contract + the GCS ATM-IV history
                        # already read by the enrichment. No refetch.
                        if ML_MODEL_VERSION == "v4":
                            s._ml_opt_chain = options_data.get("ml_chain") or None
                            s._ml_iv_history = options_data.get("ml_atm_iv_history") or None
                except Exception as e:
                    log.warning(f"  {s.symbol}: Massive Options enrichment failed: {e}")
                    
        if _options_iv_ok > 0 or _options_spread_ok > 0 or _options_spread_fail > 0:
            log.info(f"Massive Options summary: IV={_options_iv_ok}, "
                     f"spreads={_options_spread_ok}/{_options_spread_ok + _options_spread_fail} "
                     f"({_options_spread_fail} failed)")
        # v4 ML diagnostic: per-scan count of chains that normalized to EMPTY
        # under the builder ATM-IV definition (e.g. NaN/large iv_error rows
        # filtered out, thin strikes) — these stocks get no builder IV sample.
        try:
            from massive_options import get_empty_builder_chain_count
            _n_empty_chains = get_empty_builder_chain_count()
            if _n_empty_chains:
                log.info(f"Massive Options: {_n_empty_chains} chains normalized "
                         f"to EMPTY under the builder ATM-IV definition this scan")
        except ImportError:
            pass

    # ─── v4 time-model predictions (June 2026) ───
    # PIPELINE ORDER FIX: ML prediction now runs AFTER the options enrichment
    # so opt_atm_iv/vega/theta + f_opt_iv_rank/momentum come from the real
    # chain instead of the pre-enrichment 0.0/None defaults, and the
    # cross-sectional rank features are computed over the full scan universe.
    if ML_MODEL_VERSION == "v4":
        try:
            run_v4_ml_predictions(all_results)
        except Exception:
            log.exception("v4 ML prediction pass failed — predictions left at 0.0")

    # v8 Compounder universe scoring (May 2026, v1.1) — runs once after every
    # stock has its raw PIT inputs (roe_compounder / pb_compounder /
    # opmargin_delta_compounder) populated. Stocks outside each qualified
    # cohort get signal_compounder_us / _global = 'DISQUALIFIED' and the
    # corresponding score/rank = None. See compute_compounder_universe_scores
    # for the US (country+mcap) and Global cohort definitions.
    log.info("v8 Compounder: ranking US + Global cohorts")
    compute_compounder_universe_scores(all_results)

    # v8 Fallen Angel alert flag (May 2026) — informational only.
    log.info("v8 Fallen Angel: flagging alert candidates")
    compute_fallen_angel_flags(all_results)

    # Macro regime overlay (v8) — fetch at scan-end so it's one-time per scan.
    # Returns dict with regime, score, sub_scores, features. Failure is non-
    # fatal: the scan results are valid without macro; the frontend ribbon
    # simply won't render.
    macro_data = None
    if HAS_MACRO:
        try:
            macro_data = fetch_macro_regime_v8(fmp)
            log.info(f"Macro v8: {macro_data.get('regime', '?')} "
                     f"(score={macro_data.get('score', '?')})")
        except Exception as e:
            log.warning(f"Macro regime v8 fetch failed (non-fatal): {e}")

    return all_results, macro_data

# ---------------------------------------------------------------------------
# 16. Output / Reporting
# ---------------------------------------------------------------------------

def format_report(stocks: list[Stock], top_n: int = TOP_N, region: str = "", macro: dict = None) -> str:
    lines = []
    lines.append("=" * 100)
    lines.append(f"CB SCREENER v7.2 — {region.upper() if region else 'GLOBAL'}")
    lines.append(f"Run: {datetime.now().strftime('%Y-%m-%d %H:%M UTC')}")
    lines.append("=" * 100)

    # Top picks (show first top_n stocks in the scan list)
    top = stocks[:top_n]
    lines.append(f"\nTOP {len(top)} BY SYMBOL:\n")
    lines.append(f"{'#':>3} {'SYM':<10} {'PRICE':>10} {'MOS':>6} {'CLASS':<14} {'BULL':>5} {'UPS%':>6} {'QUAL':>5} {'COV':>4}")
    lines.append("-" * 90)
    for i, s in enumerate(top, 1):
        lines.append(
            f"{i:>3} {s.symbol:<10} {s.price:>10,.2f} {s.margin_of_safety:>6.2f} "
            f"{s.classification:<14} {s.bull_score:>5} {s.upside:>+6.1f} "
            f"{s.quality_score:>5.2f} {s.factor_coverage:>2}/{len(ALL_FACTORS):<2}"
        )

    # v1.2 (May 2026): "SIGNAL DISTRIBUTION" section removed — signal field
    # (BUY/HOLD/SELL) eliminated. Composite distribution can be inferred from
    # the TOP listing above.

    return "\n".join(lines)


def send_email(subject: str, body: str):
    if not (SMTP_USER and SMTP_PASS and EMAIL_TO):
        log.info("SMTP not configured — email skipped")
        return
    try:
        msg = MIMEText(body, "plain")
        msg["Subject"] = subject
        msg["From"] = SMTP_USER
        msg["To"] = EMAIL_TO
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as smtp:
            smtp.starttls()
            smtp.login(SMTP_USER, SMTP_PASS)
            smtp.send_message(msg)
        log.info(f"Email sent to {EMAIL_TO}")
    except Exception as e:
        log.warning(f"Email failed: {e}")


def log_signals(stocks: list[Stock], path: str = SIGNAL_LOG):
    """Append today's high-MoS stocks to history JSON. Used for hit-rate tracking."""
    today = datetime.now().strftime("%Y-%m-%d")
    record = {
        "date": today,
        "signals": [
            {
                "symbol": s.symbol,
                "margin_of_safety": round(s.margin_of_safety, 4),
                "price": s.price,
                "classification": s.classification,
                "factor_coverage": s.factor_coverage,
                "factor_coverage_pct": round(s.factor_coverage_pct, 4),
            }
            for s in stocks if s.margin_of_safety >= 0.20
        ],
    }
    history = []
    if os.path.exists(path):
        try:
            with open(path) as f:
                history = json.load(f)
        except json.JSONDecodeError:
            log.warning(f"signal_history.json corrupt — starting fresh")
    history.append(record)
    with open(path, "w") as f:
        json.dump(history, f, indent=2)
    log.info(f"Signal history updated: {path}")


# ---------------------------------------------------------------------------
# 17. GCS Upload
# ---------------------------------------------------------------------------

GCS_BUCKET = os.environ.get("GCS_BUCKET", "screener-signals-carbonbridge")


def gcs_upload(blob_path: str, payload: dict, compact: bool = False) -> bool:
    """Upload JSON payload to GCS. Returns True on success.

    compact=True drops indentation — use it for the big machine-read payloads
    (the scan blobs). 2026-08-18: the 3063-stock scan OOM-killed the container
    here. upload_from_string materialises the WHOLE serialised document in
    memory on top of the payload dict, and indent=2 on ~3000 objects x ~200
    fields was inflating that string to ~35MB of mostly whitespace. Nothing
    reads these files by eye, and the frontend downloads latest_global.json
    whole, so compact is smaller AND faster for every consumer.
    """
    try:
        from google.cloud import storage
        client = storage.Client()
        bucket = client.bucket(GCS_BUCKET)
        blob = bucket.blob(blob_path)
        dumped = (json.dumps(payload, default=str, separators=(",", ":"))
                  if compact else json.dumps(payload, default=str, indent=2))
        blob.upload_from_string(dumped, content_type="application/json")
        del dumped
        return True
    except Exception as e:
        log.warning(f"GCS upload failed ({blob_path}): {e}")
        return False


def gcs_download(blob_path: str) -> Optional[dict]:
    """Download JSON payload from GCS. Returns dict or None on failure."""
    try:
        from google.cloud import storage
        client = storage.Client()
        bucket = client.bucket(GCS_BUCKET)
        blob = bucket.blob(blob_path)
        if not blob.exists():
            return None
        text = blob.download_as_text()
        return json.loads(text)
    except Exception as e:
        log.debug(f"GCS download miss/failed ({blob_path}): {e}")
        return None


# 2026-08-13: publish guard. A scan whose universe collapsed must not overwrite
# a good one — the site, the monitor and signal_tracker all read latest_*.json.
#
# On 08-11 and 08-12 a 173- and a 75-name scan replaced a 2500-name scan and
# the job still reported EXECUTION_SUCCEEDED, because nothing downstream of
# get_symbols knows how big the universe is supposed to be. This is the same
# fail-open principle the debt-cycle layer already follows: an upstream data
# outage must degrade loudly, never silently.
#
# The watermark is a tiny sidecar rather than a read of latest_{region}.json,
# which is ~28MB and would cost a full download per scan just to read one int.
UNIVERSE_COLLAPSE_RATIO = 0.6   # publish blocked below 60% of the last good count


def _watermark_path(region: str) -> str:
    return f"scans/_universe_watermark_{region}.json"


PUBLISH_BLOCKED: list[str] = []   # regions the guard refused to publish; run_scan_job exits 1 on these


def _check_universe_watermark(stocks: list, region: str) -> bool:
    """True if this scan may publish. Fail-open: no watermark yet → allow."""
    if os.environ.get("SCAN_FORCE_PUBLISH", "").lower() in ("1", "true", "yes"):
        log.warning(f"Publish guard BYPASSED via SCAN_FORCE_PUBLISH ({len(stocks)} stocks)")
        return True
    mark = gcs_download(_watermark_path(region))
    prev = (mark or {}).get("stock_count")
    if not prev:
        log.info(f"Publish guard: no watermark for {region} yet — allowing {len(stocks)} stocks")
        return True
    floor = int(prev * UNIVERSE_COLLAPSE_RATIO)
    if len(stocks) < floor:
        log.error(
            f"PUBLISH BLOCKED: {region} scan has {len(stocks)} stocks, below {floor} "
            f"({UNIVERSE_COLLAPSE_RATIO:.0%} of last good {prev} on {(mark or {}).get('scan_date')}). "
            f"First thing to check: a volumeMoreThan filter must NOT be in the universe query — "
            f"FMP zeroes its volume field after the session and the nightly runs inside that "
            f"window, which caused every collapse up to 2026-08-18. latest_{region}.json left "
            f"untouched. "
            f"Re-run, or set SCAN_FORCE_PUBLISH=1 if the universe really did shrink this much."
        )
        if region not in PUBLISH_BLOCKED:
            PUBLISH_BLOCKED.append(region)
        return False
    return True


def save_scan_to_gcs(stocks: list[Stock], region: str = "global", macro: dict = None):
    """Save scan results to GCS — both as latest_{region} and dated archive."""
    if not _check_universe_watermark(stocks, region):
        return
    # 2026-05-05: scan_date is a full tz-aware ISO timestamp again. Frontend
    # parses this with `new Date(...).toLocaleString(...)` to render the
    # "last scan" label; if it's a date-only string (YYYY-MM-DD) JS interprets
    # it as UTC midnight and shows ~02:00 CEST regardless of when the scan ran.
    # The previously-introduced `scan_timestamp` field was never read by the
    # frontend, so just put the timestamp back in `scan_date` and drop the
    # extra field. Downstream consumers (monitor, portfolio, weekly email)
    # that expect a full ISO string keep working.
    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    payload = {
        "scan_date": now.isoformat(),
        "region": region,
        "stock_count": len(stocks),
        "stocks": [asdict(s) for s in stocks],
    }
    # Macro regime overlay — embedded at top level so the frontend MacroRibbon
    # can render the current macro landscape without a separate API call.
    if macro:
        payload["macro"] = {
            "regime":     macro.get("regime"),
            "score":      macro.get("score"),
            "sub_scores": macro.get("sub_scores"),
            "version":    macro.get("version", "v7"),
        }
    # Write to local file
    try:
        local_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "frontend", "public", f"latest_{region}.json")
        os.makedirs(os.path.dirname(local_path), exist_ok=True)
        with open(local_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, default=str, indent=2)
        log.info(f"Saved latest_{region} scan results locally to {local_path}")
        
        # Also write legacy latest.json pointer locally for compatibility if applicable
        if region in ("nasdaq100", "sp500"):
            legacy_path = os.path.join(os.path.dirname(local_path), "latest.json")
            with open(legacy_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, default=str, indent=2)
    except Exception as e:
        log.error(f"Failed to write local scan JSON files: {e}")

    # Latest
    gcs_upload(f"scans/latest_{region}.json", payload, compact=True)
    # Dated archive
    gcs_upload(f"scans/{today}_{region}.json", payload, compact=True)
    # Legacy "latest.json" pointer (keeps older frontend versions working)
    if region in ("nasdaq100", "sp500"):
        gcs_upload("scans/latest.json", payload, compact=True)
    log.info(f"GCS upload complete: scans/latest_{region}.json + dated archive")

    # Advance the collapse-guard watermark only after a successful publish.
    gcs_upload(_watermark_path(region), {
        "stock_count": len(stocks),
        "scan_date": payload["scan_date"],
    })

    # Post-scan hook: update P20 cycles, rolling health, and history
    try:
        import signal_tracker
        stock_dicts = [vars(s) if hasattr(s, '__dataclass_fields__') else s for s in stocks]
        signal_tracker.update_from_scan(stock_dicts, region)
    except Exception as e:
        log.warning(f"signal_tracker update_from_scan failed: {e}")


# ---------------------------------------------------------------------------
# 18. Portfolio Monitor Mode
# ---------------------------------------------------------------------------

def monitor_portfolio(state_path: str = PORTFOLIO_STATE):
    """
    Re-score current portfolio holdings.

    Apr 2026: monitor mode does NOT apply the 5-year history filter — by the
    time a position is held, the scan-time filter has already passed (or the
    user added the position deliberately, e.g. a recent IPO they're tracking).
    """
    log.info(f"Monitor mode: loading portfolio from {state_path}")

    state = gcs_download("portfolio/state.json")
    if not state:
        # local fallback
        if os.path.exists(state_path):
            with open(state_path) as f:
                state = json.load(f)
        else:
            log.warning("No portfolio state — nothing to monitor")
            return []

    positions = state.get("positions", [])
    if not positions:
        log.info("Portfolio empty — nothing to monitor")
        return []

    log.info(f"Re-scoring {len(positions)} positions")

    # Pull symbol list and current state
    symbols = [p["symbol"] for p in positions]
    quotes = get_quotes_batch(symbols)

    monitor_results = []
    for pos in positions:
        sym = pos["symbol"]
        q = quotes.get(sym)
        if not q or q["price"] <= 0:
            log.warning(f"  {sym}: no quote, skipping")
            continue

        tech = get_technicals(sym, q)
        if not tech:
            continue

        analyst = get_analyst(sym)
        # Note: monitor mode bypasses the 5-year hard filter (by definition the
        # position is already held). _insufficient_history flag is ignored here.
        value = get_value(sym, q["price"], q.get("currency", "USD"), analyst.get("forward_eps_growth", 0.0))
        proximity = compute_52wk_proximity(q)
        earnings_block = compute_earnings_momentum(analyst)
        upside = compute_upside_score(analyst, value, q["price"])
        # Quality requires Piotroski; if missing, monitor mode will return
        # a degraded composite but won't error out — wrap in try/except.
        if value.get("piotroski") is None:
            log.warning(f"  {sym}: missing Piotroski; using neutral quality score")
            quality = {"score": 0.5, "_evaluated": False}
        else:
            quality = compute_quality_score(value)
        catalyst = compute_catalyst_score(sym, analyst)
        sec_mom = compute_sector_momentum(sym, q["price"], q.get("sma50", 0),
                                          q.get("sma200", 0),
                                          q.get("year_high", 0), q.get("year_low", 0))
        # Pass-2 enrichment
        insider = get_insider_activity(sym)
        inst = get_institutional_flows(sym)
        inst_flow = compute_institutional_flow(sym)
        cong = compute_congressional(sym)
        # transcript-sentiment retired (Jun 2026) — composite-era enrichment, now redundant.

        # Smart Money Score for monitor (same inputs as scan pass-2)
        sm = compute_smart_money_score(
            institutional_flow=inst_flow,
            institutional=inst,
            quality=quality,
            sector_momentum=sec_mom,
            congressional=cong,
            sma50=q.get("sma50", 0),
            sma200=q.get("sma200", 0),
            pt_velocity_score=analyst.get("pt_velocity_score"),
        )

        # v7 13-factor composite (kept for diagnostics)
        composite_v7, signal_v7, factors_v7, reasons_v7, coverage_v7 = compute_composite_v7(
            tech, analyst, value, q["price"],
            insider, proximity, earnings_block, upside,
            quality, catalyst, None, inst, inst_flow, sec_mom, cong,   # transcript retired
        )
        # v8 momentum composite (default mode for monitor)
        composite, signal, factors_v8, reasons, coverage = compute_composite_v8(
            tech, value, upside,
            smart_money=sm,
            mode="momentum",
            raw_quality=value, market_cap=q.get("market_cap", 0),
        )

        # Compute action: HOLD / TRIM / SELL / ADD based on composite drift
        entry_composite = pos.get("entry_composite", 0.7)
        cost_basis = pos.get("cost_basis", q["price"])
        pnl_pct = (q["price"] - cost_basis) / cost_basis if cost_basis > 0 else 0

        action = "HOLD"
        action_reasons = []
        if signal == "SELL":
            action = "SELL"
            action_reasons.append("Signal flipped to SELL")
        elif composite < 0.50 and entry_composite > 0.75:
            action = "TRIM"
            action_reasons.append(f"Composite dropped {entry_composite:.2f} → {composite:.2f}")
        elif pnl_pct < -0.20 and signal in ("HOLD", "WATCH"):
            action = "TRIM"
            action_reasons.append(f"Down {pnl_pct:.0%} with weak signal")
        elif composite > 0.85 and pnl_pct > 0.5:
            action = "TRIM"
            action_reasons.append(f"Take partial profits — up {pnl_pct:.0%}")
        elif signal == "STRONG BUY" and pnl_pct < 0.05:
            action = "ADD"
            action_reasons.append("STRONG BUY signal still active")

        monitor_results.append({
            "symbol": sym,
            "price": q["price"],
            "cost_basis": cost_basis,
            "pnl_pct": round(pnl_pct, 4),
            "shares": pos.get("shares", 0),
            "entry_date": pos.get("entry_date", ""),
            "entry_composite": entry_composite,
            "current_composite": round(composite, 4),
            "current_composite_v7": round(composite_v7, 4),
            "current_signal": signal,
            "action": action,
            "action_reasons": action_reasons,
            "factor_coverage": coverage["count"],
            "factor_coverage_pct": round(coverage["pct"], 4),
            "smart_money_score": sm["score"],
            "smart_money_components": sm["components"],
            "smart_money_weight": sm["weight_evaluated"],
        })

    # Persist monitor snapshot
    today = datetime.now().strftime("%Y-%m-%d")
    payload = {
        "monitor_date": today,
        "monitor_timestamp": datetime.now().isoformat(),
        "positions": monitor_results,
    }
    gcs_upload("portfolio/monitor.json", payload)
    log.info(f"Monitor complete: {len(monitor_results)} positions re-scored")

    return monitor_results


# ---------------------------------------------------------------------------
# 18b. Paper-Trading Tracking State Helpers
# ---------------------------------------------------------------------------

_TRACKING_LOCAL_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "frontend", "public", "methodology_tracking.json"
)


def _load_tracking_state() -> Optional[dict]:
    """Load methodology_tracking.json from local disk (primary) or GCS (fallback)."""
    # Try local first
    try:
        if os.path.exists(_TRACKING_LOCAL_PATH):
            with open(_TRACKING_LOCAL_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data and "tracking_year" in data:
                log.info(f"Loaded tracking state from local (year={data['tracking_year']})")
                return data
    except Exception as e:
        log.warning(f"Failed to read local tracking state: {e}")

    # Fallback to GCS
    try:
        data = gcs_download("scans/methodology_tracking.json")
        if data and "tracking_year" in data:
            log.info(f"Loaded tracking state from GCS (year={data['tracking_year']})")
            return data
    except Exception as e:
        log.debug(f"GCS tracking state not available: {e}")

    return None


def _save_tracking_state(tracking: dict, no_gcs: bool):
    """Persist tracking state to local disk and GCS."""
    tracking["last_updated"] = datetime.now(timezone.utc).isoformat() + "Z"
    try:
        os.makedirs(os.path.dirname(_TRACKING_LOCAL_PATH), exist_ok=True)
        with open(_TRACKING_LOCAL_PATH, "w", encoding="utf-8") as f:
            json.dump(tracking, f, indent=2)
        log.info(f"Saved tracking state locally to {_TRACKING_LOCAL_PATH}")
    except Exception as e:
        log.error(f"Failed to write local tracking state: {e}")

    if not no_gcs:
        try:
            gcs_upload("scans/methodology_tracking.json", tracking)
            log.info("Uploaded tracking state to GCS scans/methodology_tracking.json")
        except Exception as e:
            log.warning(f"GCS upload of tracking state failed: {e}")


# ── Basket audit 2026-11-13, fix 4: price a held name the scan no longer lists ───────────────
# A held name missing from a scan used to be marked at its last known price - a 0% return for the
# period - both when a period closed and when it exited. Names go missing because they FELL (under
# the universe floor, or out of a capped exchange list), so the 0% flattered the record: the 35
# priceable cases since 2026-09-22 averaged -6.7% and year-to-date was overstated in 8 of 12 baskets
# by 0.8 to 2.7 points (TEAM was booked as a +16.3% exit; it was -21.5%). Such a name is now marked at
# the vendor's own last quote. The 0% carry survives only as the last resort, and stays flagged.
VANISHED_PRICE_BAND = 3.0   # a quote beyond x3 or /3 of the last known price is a unit glitch, not a
                            # return (50GP.L read 77 -> 0.77 -> 74.75: pounds against pence)


def _vendor_last_closes(symbols) -> dict:
    """{symbol: last price} from the vendor's batch quote, for held names absent from this scan.
    Best-effort: {} for anything it cannot price. Never raises."""
    out = {}
    syms = sorted({s for s in (symbols or []) if s})
    for i in range(0, len(syms), 50):
        try:
            rows = fmp("batch-quote", {"symbols": ",".join(syms[i:i + 50])}) or []
        except Exception as e:
            log.warning(f"  tracking: vendor quote for vanished holdings failed ({e})")
            rows = []
        for q in rows if isinstance(rows, list) else []:
            try:
                px = float(q.get("price") or 0)
            except (TypeError, ValueError):
                px = 0.0
            if q.get("symbol") and px > 0:
                out[q["symbol"]] = px
    return out


def _vanished_mark(sym: str, last_known: float, fallback_px: dict):
    """(mark, source) for a held name absent from the scan.
    source = "vendor_quote" when the vendor still prices it inside the plausibility band, else
    "last_known" (the old 0% carry) - which callers must flag, never present as a real mark."""
    px = (fallback_px or {}).get(sym)
    if px and last_known and last_known > 0 \
            and (1.0 / VANISHED_PRICE_BAND) <= (px / last_known) <= VANISHED_PRICE_BAND:
        return float(px), "vendor_quote"
    return last_known, "last_known"


def _append_rebalance_to_tracking(tracking: dict, methodology_picks: dict,
                                   rebalance_date: str,
                                   stock_map: Optional[dict] = None,
                                   fallback_px: Optional[dict] = None):
    """Update paper-tracking state for each methodology.

    Rebalances are booked on a BI-WEEKLY cadence (since 2026-07-20, Bruno's
    call; calendar-month first-scan before) — the first run >=14 days after the
    last BOOKED rebalance, plus the first run ever for a methodology. On every
    other day the tracked book is frozen; daily runs only mark the open period
    to market so the live YTD keeps moving with prices. The daily ranking
    wobble at the #20 boundary still never churns the book between rebalances.
    NOTE: the 2021-2025 baselines were replayed on a ~monthly PIT cadence, so
    live-vs-baseline comparisons straddle a cadence change at 2026-07-20 (the
    tracking JSON's rebalance_cadence field records this).

    Args:
        stock_map: {symbol: Stock} map from all scanned stocks (not just picks).
                   Provides current prices for YTD marks and accurate exit prices.

    On a rebalance day, for each methodology:
      1. Close the prior period — fold its equal-weight return into realized_ytd
      2. Identify entries (new) and exits (removed, with realized return)
      3. Rebuild current_holdings, snapshotting period_start_price = today's price
    Every run (rebalance or not):
      4. Recompute the live ytd_return = realized periods chained with the open one
    """
    if "methodologies" not in tracking:
        tracking["methodologies"] = {}

    # Current prices for YTD marks + exit pricing
    price_map = {sym: s.price for sym, s in (stock_map or {}).items()}
    # Fix 4: held names the scan no longer lists are priced from the vendor's own quote. Callers may
    # pass fallback_px (tests do); otherwise it is fetched once for every vanished holding.
    _held_missing = sorted({h["symbol"]
                            for m in (tracking.get("methodologies") or {}).values()
                            for h in (m.get("current_holdings") or [])
                            if h.get("symbol") and h["symbol"] not in price_map})
    if fallback_px is None:
        fallback_px = _vendor_last_closes(_held_missing) if _held_missing else {}
    if _held_missing:
        log.info(f"Tracking: {len(_held_missing)} held name(s) absent from this scan; "
                 f"{sum(1 for s in _held_missing if s in fallback_px)} priced from the vendor quote")
    REBALANCE_CADENCE_DAYS = 14   # bi-weekly since 2026-07-20 (was calendar-month first-scan)

    methodology_metrics = {
        "dcf_fcff":            "dcf_fcff_mos",
        "earnings_yield_gap":  "earnings_yield_gap_mos",
        "ev_gross_profit":     "ev_gross_profit_mos",
        "rd_capitalized_dcf":  "rd_capitalized_dcf_mos",
        "owner_earnings":      "owner_earnings_mos",
        "epv":                 "epv_mos",
        "graham_revised":      "graham_revised_mos",
        "acquirers_multiple":  "acquirers_multiple_mos",
        "iv15_deep_value":     "iv15_deep_value_mos",
        # Phase 10g: explicit entries for baskets 10-12 — these previously fell
        # through to the undocumented `.get(key, "mos")` fallback.
        "convergence":         "consensus_mos",
        "fundamental_momentum": "momentum_mos",
        "ev_gp":               "ev_gp_mos",
    }

    rebalanced_keys = 0
    for key, meth_data in methodology_picks.items():
        picks = meth_data.get("picks", [])
        if key not in tracking["methodologies"]:
            tracking["methodologies"][key] = {
                "rebalances": [],
                "current_holdings": [],
                "all_exits_2026": [],
                "ytd_return": 0.0,
                "realized_ytd": 0.0,
                "tracking_start": rebalance_date,
                "rebalance_count": 0
            }

        meth_track = tracking["methodologies"][key]
        meth_track.setdefault("realized_ytd", 0.0)
        metric_field = methodology_metrics.get(key, "mos")

        # ── Bi-weekly cadence gate: rebalance once >=14 days have passed since the
        #    last BOOKED rebalance (self-healing across skipped scans/holidays).
        #    Cadence changed 2026-07-20 from calendar-month first-scan (Bruno). ──
        rebs = meth_track.get("rebalances", [])
        existing_dates = {r["date"] for r in rebs}
        if not rebs:
            is_rebalance_day = True
        else:
            try:
                _days_since = (datetime.strptime(rebalance_date, "%Y-%m-%d")
                               - datetime.strptime(rebs[-1]["date"], "%Y-%m-%d")).days
            except (ValueError, KeyError):
                _days_since = REBALANCE_CADENCE_DAYS   # unparseable legacy date: rebalance rather than freeze
            is_rebalance_day = _days_since >= REBALANCE_CADENCE_DAYS
        # Operator override: FORCE_REBALANCE=1 books an OFF-CADENCE rebalance (e.g. to adopt a
        # methodology fix immediately instead of waiting out the 14-day window). A forced
        # rebalance appends to rebalances[], so it RESTARTS the 14-day clock from its date.
        # Still subject to the same-date double-book guard below, so re-running it is idempotent.
        if os.environ.get("FORCE_REBALANCE", "").strip().lower() in ("1", "true", "yes"):
            is_rebalance_day = True
        if rebalance_date in existing_dates:
            is_rebalance_day = False   # never double-book the same date

        if is_rebalance_day and picks:
            prev_holdings = {h["symbol"]: h for h in meth_track.get("current_holdings", [])}
            prev_syms = set(prev_holdings.keys())
            new_syms = {p["symbol"] for p in picks}

            # 1. Close the prior period into realized_ytd (equal-weight, marked at
            #    today's price for every name held during the period that closed).
            #    Only when an in-year period exists — the first rebalance of a year
            #    (tracking start or post-rollover) has no prior period to close, so
            #    last year's return is never folded into the new year.
            if rebs and prev_holdings:
                period_rets = []
                for sym, h in prev_holdings.items():
                    psp = h.get("period_start_price") or h.get("entry_price")
                    mark = price_map.get(sym)
                    if mark is None:
                        # Phase 10e (survivorship): a held name absent from the
                        # scan (delisted/acquired) must not silently shrink the
                        # equal-weight denominator. Fix 4 (2026-11-13): mark it at
                        # the vendor's last quote; the 0% carry at its last known
                        # price is only the last resort.
                        mark, _src = _vanished_mark(sym, psp, fallback_px)
                    if psp and psp > 0 and mark:
                        period_rets.append((mark - psp) / psp)
                if period_rets:
                    period_ret = sum(period_rets) / len(period_rets)
                    meth_track["realized_ytd"] = round(
                        (1.0 + meth_track["realized_ytd"]) * (1.0 + period_ret) - 1.0, 4)

            # 2a. Entries: in new portfolio but not previously held
            entries = []
            for p in picks:
                if p["symbol"] not in prev_syms:
                    entries.append({
                        "symbol": p["symbol"],
                        "price": p["price"],
                        "date": rebalance_date,
                        "entry_metric": p.get("entry_metric", p.get("mos", 0.0))
                    })

            # 2b. Exits: previously held but not in new portfolio
            exits = []
            for sym, h in prev_holdings.items():
                if sym not in new_syms:
                    # Phase 10e (survivorship): RC2 used to SKIP the exit entirely
                    # when the symbol was absent from the scan — so takeover gains
                    # and delisting losses never booked, biasing the record toward
                    # survivors. Book the exit at the last known price instead
                    # (period_start_price, else entry_price) and flag it
                    # "unpriced_exit" so the audit trail shows no live mark existed.
                    unpriced = sym not in price_map
                    _exit_src = "scan"
                    if unpriced:
                        _last = h.get("period_start_price") or h.get("entry_price") or 0.0
                        exit_price, _exit_src = _vanished_mark(sym, _last, fallback_px)
                        exit_price = exit_price or 0.0
                        unpriced = _exit_src != "vendor_quote"   # only a 0% carry is "unpriced"
                        log.warning(f"  {key}: {sym} exited but absent from scan (delisted/acquired?) — "
                                    + ("booking exit at the vendor's last quote" if not unpriced
                                       else "no vendor quote either: booking exit at last known price"))
                        exit_metric = 0.0
                    else:
                        exit_price = price_map[sym]
                        exit_metric = getattr(stock_map[sym], metric_field, 0.0)
                    entry_p = h.get("entry_price", exit_price)
                    entry_m = h.get("entry_metric", 0.0)
                    perf = (exit_price - entry_p) / entry_p if entry_p > 0 else 0.0
                    exit_rec = {
                        "symbol": sym,
                        "entry_price": round(entry_p, 4),
                        "entry_date": h.get("entry_date", ""),
                        "entry_metric": round(entry_m, 4),
                        "exit_price": round(exit_price, 4),
                        "exit_date": rebalance_date,
                        "exit_metric": round(exit_metric, 4),
                        "return": round(perf, 4)
                    }
                    if unpriced:
                        exit_rec["unpriced_exit"] = True
                    if _exit_src == "vendor_quote":
                        exit_rec["exit_price_source"] = "vendor_quote"   # absent from the scan, still priced
                    exits.append(exit_rec)
                    meth_track.setdefault("all_exits_2026", []).append(exit_rec)

            # 3. Rebuild holdings; snapshot period_start_price = today's price so
            #    the next period's open mark and close chain from this rebalance.
            new_holdings = []
            count = len(picks)
            weight = 1.0 / count if count > 0 else 0.0
            for p in picks:
                sym = p["symbol"]
                start_price = round(p["price"], 4)
                if sym in prev_holdings:
                    # Carry forward original entry; re-base the period start price
                    new_holdings.append({
                        "symbol": sym,
                        "entry_price": prev_holdings[sym]["entry_price"],
                        "entry_date": prev_holdings[sym]["entry_date"],
                        "entry_metric": prev_holdings[sym].get("entry_metric", p.get("entry_metric", p.get("mos", 0.0))),
                        "period_start_price": start_price,
                        "weight": round(weight, 4)
                    })
                else:
                    new_holdings.append({
                        "symbol": sym,
                        "entry_price": start_price,
                        "entry_date": rebalance_date,
                        "entry_metric": round(p.get("entry_metric", p.get("mos", 0.0)), 4),
                        "period_start_price": start_price,
                        "weight": round(weight, 4)
                    })

            meth_track["rebalances"].append({
                "date": rebalance_date,
                "holdings": [p["symbol"] for p in picks],
                "entries": entries,
                "exits": exits,
                # Phase 10b: stamp the spec version so marks booked before/after
                # the EPV fix stay distinguishable (note in tracking.version_notes).
                "methodology_version": METHODOLOGY_VERSION
            })
            meth_track["current_holdings"] = new_holdings
            meth_track["rebalance_count"] = len(meth_track["rebalances"])
            rebalanced_keys += 1

        # Backfill period_start_price on legacy holdings (pre-fix it was null, which froze the
        # open-period YTD mark AND the frontend per-pick performance at +0.0%). entry_price is the
        # best proxy when the field was never snapshotted; the cadence gate won't rebuild these
        # holdings until the next bi-weekly rebalance, so do it on every run.
        for _h in meth_track.get("current_holdings", []):
            if _h.get("period_start_price") is None and _h.get("entry_price"):
                _h["period_start_price"] = round(float(_h["entry_price"]), 4)
        # 4. Always refresh the live YTD mark (open period since last rebalance).
        meth_track["ytd_return"] = _compute_ytd_return(meth_track, price_map, fallback_px)
        # 4b. Persist the nightly NAV point (base-100 on the tracking year) — the
        #     per-basket pages chart this series. A same-date re-run replaces the
        #     point instead of duplicating it; capped at ~3 years of dailies.
        _hist = meth_track.setdefault("nav_history", [])
        _pt = {"date": rebalance_date,
               "nav": round(100.0 * (1.0 + meth_track["ytd_return"]), 3),
               "ytd": meth_track["ytd_return"],
               "rebalanced": rebalance_date in {r["date"] for r in meth_track.get("rebalances", [])}}
        if _hist and _hist[-1].get("date") == rebalance_date:
            _hist[-1] = _pt
        else:
            _hist.append(_pt)
        del _hist[:-800]

    tracking["holdings_status"] = "live"   # clear the stale 'pre_fix_a_fallback' flag once backfilled
    # Phase 10b: tracking-level spec version + human-readable rebalance note, so
    # the audit trail records WHEN the EPV spec changed and what it means.
    tracking["methodology_version"] = METHODOLOGY_VERSION
    tracking.setdefault("version_notes", {})[METHODOLOGY_VERSION] = METHODOLOGY_VERSION_NOTE
    tracking["rebalance_cadence"] = "biweekly-14d since 2026-07-20 (calendar-month before)"
    # Machine-readable twin of the prose stamp — the /basket pages read this for
    # their "rotates every N days" copy + next-rebalance estimate.
    tracking["rebalance_cadence_days"] = REBALANCE_CADENCE_DAYS
    log.info(f"Tracking: {rebalanced_keys}/{len(methodology_picks)} methodologies "
             f"rebalanced on {rebalance_date} (bi-weekly 14d cadence); YTD marks refreshed for all")


def _compute_ytd_return(meth_track: dict, price_map: Optional[dict] = None,
                        fallback_px: Optional[dict] = None) -> float:
    """Live YTD = realized return from closed periods compounded with the open one.

    ``realized_ytd`` chains the equal-weight return of every completed monthly
    period (folded in at rebalance time by the caller). The open period is the
    equal-weight mean of (current_price - period_start_price) / period_start_price
    across the current holdings, using ``price_map`` for live prices. Older
    holdings that predate the period_start_price field fall back to entry_price,
    so a freshly-deployed book immediately reports its entry→current return.
    """
    realized = meth_track.get("realized_ytd", 0.0)
    holdings = meth_track.get("current_holdings", [])
    if not holdings:
        return round(realized, 4)

    price_map = price_map or {}
    open_rets = []
    for h in holdings:
        psp = h.get("period_start_price") or h.get("entry_price")
        cur = price_map.get(h["symbol"])
        if cur is None and fallback_px is not None:
            # Fix 4: a held name absent from the scan used to be DROPPED from the open-period mean
            # (the close then counted it at 0%). It now stays in the mean, at the vendor's last quote
            # where one exists and at its last known price otherwise - the same rule as the close.
            cur, _ = _vanished_mark(h["symbol"], psp, fallback_px)
        if psp and psp > 0 and cur:
            open_rets.append((cur - psp) / psp)
    open_ret = sum(open_rets) / len(open_rets) if open_rets else 0.0

    return round((1.0 + realized) * (1.0 + open_ret) - 1.0, 4)


def _rollover_tracking_year(tracking: dict, new_year: int):
    """Finalize the tracking year and roll into baseline history.

    1. Move each methodology's ytd_return into baseline_history[old_year]
    2. Drop the oldest baseline year to keep a 5-year window
    3. Reset tracking_year to new_year
    4. Clear rebalances, carry forward current_holdings
    """
    old_year = tracking.get("tracking_year", new_year - 1)
    log.info(f"Rolling over tracking year {old_year} → {new_year}")

    baseline = tracking.setdefault("baseline_history", {})
    year_returns = {}
    for key, meth in tracking.get("methodologies", {}).items():
        year_returns[key] = round(meth.get("ytd_return", 0.0), 4)
    baseline[str(old_year)] = year_returns

    # Keep only last 5 years in baseline
    years_sorted = sorted(baseline.keys())
    while len(years_sorted) > 5:
        oldest = years_sorted.pop(0)
        del baseline[oldest]
        log.info(f"  Dropped baseline year {oldest}")

    # Reset for new year
    tracking["tracking_year"] = new_year
    for key, meth in tracking.get("methodologies", {}).items():
        meth["rebalances"] = []
        meth["all_exits_2026"] = []
        meth["ytd_return"] = 0.0
        meth["realized_ytd"] = 0.0
        meth["tracking_start"] = ""
        meth["rebalance_count"] = 0
        # nav_history is base-100 on the tracking YEAR — stale points would chart
        # a false cliff across the rollover, so the series restarts with the year
        meth["nav_history"] = []
        # current_holdings carry forward as the starting portfolio; their
        # period_start_price is re-based on the first rebalance of the new year

    log.info(f"Rollover complete. Baseline now covers: {sorted(baseline.keys())}")


def _rank_ey_gap(all_results: list):
    """Phase 10c: EY gap vs the LOCAL 10y sovereign yield (LOCAL_10Y_YIELD,
    asof 2026-Q2), keyed by listing country. The old global RISK_FREE constant
    shifted every name equally — a cross-sectional no-op that reduced the
    "gap" to a pure E/P rank. Local yields restore cross-border comparability
    (a 5% EY means something different vs Bunds at 2.5% than vs Treasuries at
    4.2%). Sets s.ey_gap and the centered-rank earnings_yield_gap_mos (±0.125).
    """
    valid_ey_gap = []
    for s in all_results:
        ey = (s.eps_latest * s.fx_to_price) / s.price if s.price > 0 else 0.0
        s.ey_gap = ey - _local_risk_free(getattr(s, "country", ""))
        if _excluded_from_baskets(s):                  # fix 3: EPS is not this line's EPS - never ranked
            s.earnings_yield_gap_mos = -1.0
            continue
        valid_ey_gap.append(s)

    valid_ey_gap.sort(key=lambda x: x.ey_gap)
    N = len(valid_ey_gap)
    for i, s in enumerate(valid_ey_gap):
        rank_pct = i / (N - 1) if N > 1 else 0.5
        s.earnings_yield_gap_mos = (rank_pct - 0.5) * 0.25
    return valid_ey_gap


# ── Basket audit 2026-11-13, fix 1: ONE unit for enterprise value ───────────────────────────
# FMP quotes the PRICE of a pence-quoted London stock in pence but reports marketCap in POUNDS.
# The 2026-08-20 currency fix scaled the statement figures into the PRICE currency (net_debt, ebit
# and gross_profit are x100 for a GBp name: fx_to_price = 100), and the two enterprise-value ranks
# then added pounds to pence. Rightmove read EV/EBIT 0.016 against a real ~14.8, and any UK name
# with net cash above 1% of its market value got a NEGATIVE enterprise value, which sorts first.
# Pence names are 5% of the scan (178 of 3,430 on 2026-11-07) but were 24 of 30 acquirers_multiple
# picks and 29 of 30 ev_gp picks. Every enterprise value must go through _market_cap_in_price_units.
# ZAc / ILA carry the same factor by the vendor's convention; the universe holds none today.
_MINOR_UNIT_QUOTE = {"GBp": 100.0, "GBX": 100.0, "ZAc": 100.0, "ILA": 100.0}


def _market_cap_in_price_units(s) -> float:
    """Market value in the unit net_debt / ebit / gross_profit are stored in (the price currency)."""
    mc = getattr(s, "market_cap", 0.0) or 0.0
    return float(mc) * _MINOR_UNIT_QUOTE.get(getattr(s, "currency", "") or "", 1.0)


# ── Basket audit 2026-11-13, fix 3: is this listed line what the statements describe? ───────
# Every per-share method divides company-level statements by the statement share count and
# compares the result with THIS line's price. Three ways that goes wrong were found in the baskets:
#   (a) a stale share count - SBSP3.SA is valued on 684m shares while its own market value and
#       price imply 3,517m, so every per-share value is 5.1x too high (in five baskets at 73-94%);
#       8035.T the same at 4.9x, PAH3.DE at exactly 2.0x, DRX.L at ~90x;
#   (b) a second share class or a preference share valued on the whole group's accounts
#       (50GP.L = Croda 5.9% preference shares, LISP.SW = one tenth of a Lindt registered share);
#   (c) a second listing of the same company holding its own seat (82020.HK is the yuan counter
#       of 2020.HK, ANTA Sports).
# (a) and most of (b) show up as a gap between the statement share count and market value / price.
# On the 2026-11-07 scan 3,060 of 3,275 checkable names sit within 0.8-1.25x; the band below keeps
# ordinary buybacks and issuance in and excludes about 50 names (1.5%). The scan's own structural-
# break test (`ratio < 0.5`) missed an exact halving - hence the explicit, slightly wider band.
# What this CANNOT see: a preference share or a note whose vendor market value matches its own
# price and count (ATH-PA) and that carries no symbol pattern. That needs the vendor's security
# type, which the scan does not fetch.
SHARE_COUNT_BAND = (0.55, 1.8)        # statement shares / (market value / price); outside = excluded
MISSING_SCAN_GRACE = 2                # fix 2: scans a held name may be absent before it leaves a basket
_US_PREFERRED = re.compile(r"-P[A-Z]?$")          # ATH-PA, CTA-PA: US preferred series
_HK_RMB_COUNTER = re.compile(r"^8\d{4}\.HK$")     # 82020.HK: yuan counter of an HK-dollar listing


def _non_ordinary_listing(symbol: str) -> str:
    """Reason string when the SYMBOL alone marks a line that is not the company's ordinary share,
    else "". Deliberately narrow: only patterns that are unambiguous."""
    sym = str(symbol or "")
    if _US_PREFERRED.search(sym):
        return "US preferred share series"
    if _HK_RMB_COUNTER.match(sym):
        return "yuan counter of a Hong Kong dollar listing"
    return ""


def _basket_exclusion(symbol, market_cap, price, currency, statement_shares):
    """(reason, ratio). reason "" = eligible. ratio = statement shares / implied shares, or None
    when it cannot be computed (missing data never excludes a name by itself)."""
    why = _non_ordinary_listing(symbol)
    ratio = None
    try:
        mc = float(market_cap or 0) * _MINOR_UNIT_QUOTE.get(currency or "", 1.0)
        px = float(price or 0)
        sh = float(statement_shares or 0)
        if mc > 0 and px > 0 and sh > 0:
            ratio = sh / (mc / px)
    except (TypeError, ValueError):
        ratio = None
    if not why and ratio is not None and not (SHARE_COUNT_BAND[0] <= ratio <= SHARE_COUNT_BAND[1]):
        why = (f"statement share count is {ratio:.2f}x the count implied by market value and price "
               f"(allowed {SHARE_COUNT_BAND[0]}-{SHARE_COUNT_BAND[1]}x)")
    return why, (round(ratio, 4) if ratio is not None else None)


def _excluded_from_baskets(s) -> bool:
    """Fix 3: a name whose statements do not describe the listed line takes no part in any rank
    or basket. Its valuations are still computed and stored - only basket eligibility changes."""
    return bool(getattr(s, "basket_exclusion", ""))


def _rank_ev_gp(all_results: list):
    """Phase 10a-2 (12th basket): TRUE EV / Gross Profit multiple, mirroring the
    Acquirer's Multiple convention. ev_gp = (market_cap + net_debt) / gross_profit
    (price currency), ranked ASCENDING — cheapest first. Eligibility: gross_profit
    > 0, market_cap > 0, and net_debt NOT None (a missing balance sheet makes the
    name ineligible — null net debt must never be treated as zero debt). Negative
    EV (net cash > mcap) sorts first by construction: the cheapest possible.
    Ineligible names park at ev_gp=999 / mos=-1.0 like acquirers_multiple, so the
    basket loop's `> -1.0` filter drops them. Centered-rank mos spans ±0.20.
    """
    qualified_evgp = []
    for s in all_results:
        nd = getattr(s, "net_debt", None)
        gp = getattr(s, "gross_profit", 0.0)
        mc = _market_cap_in_price_units(s)             # fix 1: same unit as nd and gp
        if (gp or 0.0) > 0.0 and (mc or 0.0) > 0.0 and nd is not None and not _excluded_from_baskets(s):
            s.ev_gp = (mc + nd) / gp
            qualified_evgp.append(s)
        else:
            s.ev_gp = 999.0
            s.ev_gp_mos = -1.0

    qualified_evgp.sort(key=lambda x: x.ev_gp)   # ascending — cheapest first
    M = len(qualified_evgp)
    for j, s in enumerate(qualified_evgp):
        rank_pct = j / (M - 1) if M > 1 else 0.5
        s.ev_gp_mos = (0.5 - rank_pct) * 0.4
    return qualified_evgp


def _apply_mos_floor(key: str, candidates: list) -> list:
    """Phase 10d: MoS > 0 floor — never fill a basket below zero effective
    margin of safety just to reach 20 names. For the centered-rank methods this
    keeps only the above-median half, which is the point: the "cheapest
    available" name that is still expensive is not a pick. _temp_mos includes
    the incumbency hysteresis boost, so a marginal incumbent lifted just above
    0 by the boost staying in the book is accepted churn-damping.

    fundamental_momentum is exempt: momentum_mos is a 0..~1.3 composite growth
    score, NOT a margin of safety — a >0 floor is meaningless there (every
    qualifier is already > 0 by construction) and the sleeve is intentionally
    uncapped/thematic. convergence needs no exemption: its _conv_score ranking
    is strictly positive for qualifiers (MoS ≥ 15% and agreement ≥ 0.60).
    """
    if key == "fundamental_momentum":
        return candidates
    return [s for s in candidates if s._temp_mos > 0]


# ── Plausibility + agreement ranking (2026-11-28, Bruno, after the Week 48 basket audit) ──────────
# Three independent checks of the 235 basket names (the Opus debates, per-name agent checks and a
# blind Gemini pass) found that inside the six earnings / cash-flow baskets the SIZE of the discount
# ranks nothing: 0 of 42 names priced >80% below fair value held up, the top half by screen discount
# debated no cheaper than the bottom half (13% vs 12%), and the extreme claims were broken inputs - an
# unadjusted spin-off (CTVA, 2026-10-01), an unadjusted 8:1 split (SNDK), amortisation counted twice
# (KD), a DCF run on a holding company (IEP). What did carry signal was AGREEMENT: names several
# methods agree on were the best group after debate (42% at a 20%+ debated discount vs 18%). So these
# baskets now (1) refuse a fair value above 3x the price unless two OTHER methods independently see a
# 10-67% discount, (2) drop names with a spin-off inside SPINOFF_LOOKBACK_D (pre-spin cash flows against
# a post-spin price), and (3) rank on how many methods agree first, capped discount second.
PLAUSIBLE_MOS_MAX = 1.0 - 1.0 / 3.0          # margin of safety at a fair value of 3x the price
AGREE_MOS_MIN = 0.10                          # a method "agrees" at a 10%..67% discount
AGREE_RANK_CAP = 4                            # beyond four agreeing methods, more adds nothing
AGREE_MODELS = ("dcf_fcff_mos", "rd_capitalized_dcf_mos", "owner_earnings_mos", "epv_mos",
                "iv15_deep_value_mos", "acquirers_multiple_mos", "ev_gp_mos", "earnings_yield_gap_mos")
AGREEMENT_RANKED = {"dcf_fcff", "rd_capitalized_dcf", "owner_earnings", "epv",
                    "graham_revised", "iv15_deep_value"}
SPINOFF_LOOKBACK_D = 450
# TRIED AND REJECTED 2026-12-07 - do not re-add without a new replay. The second model's audit showed the
# four cash-flow models share inputs, so "methods agree" lets one bad input vote several times (JET2.L:
# 7 methods on a fair value 9x its price). Counting the cash-flow family ONCE plus the three relative-value
# ranks looked better on a rank correlation (313 independently valued names: top 60 at +12.3% vs +5.8%),
# but a replay of the 2026-11-21 scan through the real basket builder did not hold up: the names it
# added (+5.8% median verified discount, 8 valued) were no better than the names it dropped (+4.8%, 35
# valued, including WIE.VI +27%, ITV.L +22%, TKA.VI +21%), the debate pool shrank from 182 to 167 unique
# names, and JET2.L went from 5 baskets to 8 because its relative ranks are cheap too. Ranking cannot
# repair a corrupted input; that needs the input fixed (half-year TTM, debt and minority deductions).


def _agreeing_models(s, exclude: str = None) -> int:
    """How many valuation methods (graham excluded - its claims held 0 of 30 times) see a plausible
    10%..67% discount on this name. `exclude` leaves out the basket's own method."""
    n = 0
    for f in AGREE_MODELS:
        if f == exclude:
            continue
        v = getattr(s, f, None)
        if isinstance(v, (int, float)) and AGREE_MOS_MIN <= v <= PLAUSIBLE_MOS_MAX:
            n += 1
    return n


def _recent_spinoffs(symbols, lookback_d: int = SPINOFF_LOOKBACK_D, today=None) -> dict:
    """{SYMBOL: date} for spin-offs inside the lookback. FMP /stable/splits lists spin-offs as well as
    stock splits (splitType). Pure splits are left to the 3x gate: FMP restates statement history for
    them, and an unadjusted one shows up as an implausible fair value. Any failure -> {} (fail open)."""
    from concurrent.futures import ThreadPoolExecutor
    if not symbols or os.environ.get("FMP_OFFLINE", "").lower() in ("1", "true", "yes"):
        return {}
    cutoff = ((today or datetime.now(timezone.utc)) - timedelta(days=lookback_d)).strftime("%Y-%m-%d")

    def one(sym):
        rows = fmp("splits", {"symbol": sym}) or []
        hits = [str(r.get("date") or "")[:10] for r in rows if isinstance(r, dict)
                and "spin" in str(r.get("splitType") or "").lower()
                and str(r.get("date") or "")[:10] >= cutoff]
        return sym, (max(hits) if hits else None)

    try:
        with ThreadPoolExecutor(max_workers=6) as ex:
            return {s: d for s, d in ex.map(one, sorted(set(symbols))) if d}
    except Exception as e:
        log.warning(f"spin-off check skipped ({e}) - no names excluded for a recent spin-off")
        return {}


def save_methodology_picks(all_results: list[Stock], no_gcs: bool):
    """Generate and serialize the portfolio picks for the 12 methodologies to GCS and local public folder."""
    # 1. Compute cross-sectional ranking logic for the rank-based methods:
    #    GP/Assets quality rank, EY Gap, Acquirer's Multiple, true EV/GP.
    # Gross Profitability (GP/Assets) — Phase 10a-1: the JSON key stays
    # `ev_gross_profit` for tracking continuity, but the metric ranked here has
    # ALWAYS been gross_profit / total_assets (Novy-Marx gross profitability, a
    # QUALITY factor), never an EV multiple — only the display name was wrong.
    # The true EV/GP multiple is the separate `ev_gp` basket (12th).
    valid_gp_ta = []
    for s in all_results:
        # Phase 10a-1 eligibility: zero/missing-asset names used to park at
        # gp_ta=0 mid-pack; exclude them from the ranked pool instead
        # (mos stays -1.0 so the basket loop never sees them as candidates).
        if s.total_assets and s.total_assets > 0 and s.gross_profit is not None and not _excluded_from_baskets(s):
            s.gp_ta = s.gross_profit / s.total_assets
            valid_gp_ta.append(s)
        else:
            s.gp_ta = 0.0
            s.ev_gross_profit_mos = -1.0

    valid_gp_ta.sort(key=lambda x: x.gp_ta)
    N = len(valid_gp_ta)
    for i, s in enumerate(valid_gp_ta):
        rank_pct = i / (N - 1) if N > 1 else 0.5
        s.ev_gross_profit_mos = (rank_pct - 0.5) * 0.3

    # EY Gap — Phase 10c: ranked vs LOCAL 10y yields (see _rank_ey_gap)
    _rank_ey_gap(all_results)

    # True EV / Gross Profit (Phase 10a-2, 12th basket — see _rank_ev_gp)
    _rank_ev_gp(all_results)

    # Acquirer's Multiple
    qualified_am = []
    for s in all_results:
        ev = _market_cap_in_price_units(s) + (s.net_debt or 0.0)   # fix 1: same unit as net_debt / ebit
        ebit = s.ebit or 0.0
        if ev > 0.0 and ebit > 0.0 and not _excluded_from_baskets(s):
            multiple = ev / ebit
            if 0.0 < multiple <= 100.0:
                s.acquirers_multiple = multiple
                qualified_am.append(s)
            else:
                s.acquirers_multiple = 999.0
                s.acquirers_multiple_mos = -1.0
        else:
            s.acquirers_multiple = 999.0
            s.acquirers_multiple_mos = -1.0
            
    qualified_am.sort(key=lambda x: x.acquirers_multiple)
    M = len(qualified_am)
    for j, s in enumerate(qualified_am):
        rank_pct = j / (M - 1) if M > 1 else 0.5
        s.acquirers_multiple_mos = (0.5 - rank_pct) * 0.4

    # 2. Portfolio selection logic
    def passes_leverage_gate(s) -> bool:
        ebitda = (s.ebit_local or 0.0) + (s.depreciation_local or 0.0)
        net_debt = s.net_debt_local or 0.0
        if ebitda <= 0.0:
            return net_debt <= 0.0
        return (net_debt / ebitda) < 3.0

    def get_best_portfolio_of_size(candidates, target_T):
        # Sector cap: max 30% of portfolio per sector (was 50%)
        # Value traps cluster in the same sector — tighter cap ensures diversification
        limit = max(1, round(target_T * 0.3))
        portfolio = []
        sector_counts = {}
        for s in candidates:
            sec = s.sector or "Unknown"
            if sector_counts.get(sec, 0) < limit:
                portfolio.append(s)
                sector_counts[sec] = sector_counts.get(sec, 0) + 1
                if len(portfolio) == target_T:
                    return portfolio
        return None

    # Load previous picks to maintain entry_price, entry_date, and entry_metric.
    # Local repo copy first, GCS fallback — the SAME dual path _load_tracking_state
    # uses. The Cloud Run container has no frontend/ directory, so the local-only
    # read left prev_picks_map empty on every nightly scan: incumbent hysteresis
    # never applied, entry_price/date reset to the scan day for all ~240 picks,
    # and the exits list never populated (found 2026-07-16 — every entry_date in
    # the live file was that day's date).
    prev_picks_map = {} # methodology_path -> ticker -> {entry_price, entry_date, entry_metric}
    local_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "frontend", "public", "methodology_picks.json")
    old_data = None
    try:
        if os.path.exists(local_path):
            with open(local_path, "r", encoding="utf-8") as f:
                old_data = json.load(f)
            if old_data:
                log.info("Loaded previous methodology picks from local file")
    except Exception as e:
        log.warning(f"Failed to read local previous picks: {e}")
    if not (old_data and "methodologies" in old_data):
        try:
            old_data = gcs_download("scans/methodology_picks.json")
            if old_data and "methodologies" in old_data:
                log.info("Loaded previous methodology picks from GCS")
        except Exception as e:
            log.warning(f"GCS previous picks not available: {e}")
    # Fix 2 (2026-11-13): the FULL previous pick, so a held name that is missing from this scan can
    # be carried for a grace period instead of silently dropping out (see MISSING_SCAN_GRACE).
    prev_full_picks = {}  # methodology -> ticker -> the previous pick dict, verbatim
    scanned_syms = {s.symbol for s in all_results}
    if old_data and "methodologies" in old_data:
        for meth_path, meth_val in old_data["methodologies"].items():
            prev_picks_map[meth_path] = {}
            prev_full_picks[meth_path] = {p["symbol"]: p for p in meth_val.get("picks", [])
                                          if isinstance(p, dict) and "symbol" in p}
            for p in meth_val.get("picks", []):
                if "symbol" in p:
                    prev_picks_map[meth_path][p["symbol"]] = {
                        "entry_price": p.get("entry_price"),
                        "entry_date": p.get("entry_date"),
                        "entry_metric": p.get("entry_metric")
                    }
    else:
        log.warning("No previous methodology picks found (local or GCS) — entry "
                    "preservation, incumbent hysteresis, and exits will all reset this run")

    methodology_fields = {
        "dcf_fcff": ("dcf_fcff_mos", "dcf_value"),
        "earnings_yield_gap": ("earnings_yield_gap_mos", None),
        "ev_gross_profit": ("ev_gross_profit_mos", None),
        "rd_capitalized_dcf": ("rd_capitalized_dcf_mos", "rd_capitalized_dcf"),
        "owner_earnings": ("owner_earnings_mos", "owner_earnings"),
        "epv": ("epv_mos", "epv_value"),
        "graham_revised": ("graham_revised_mos", "graham_revised"),
        "acquirers_multiple": ("acquirers_multiple_mos", None),
        # 12th basket (June 2026, Phase 10a-2): TRUE EV / Gross Profit —
        # (market_cap + net_debt) / gross_profit ranked cheapest-first. Distinct
        # from `ev_gross_profit`, which (despite the legacy key) ranks the
        # Novy-Marx GP/Assets QUALITY factor.
        "ev_gp": ("ev_gp_mos", None),
        "iv15_deep_value": ("iv15_deep_value_mos", "iv15_deep_value"),
        # 10th basket (June 2026): cross-method valuation agreement. consensus_mos is
        # computed below and left at -1.0 unless the name clears the agreement / MoS /
        # history floors, so the loop's `> -1.0` filter selects exactly the qualifiers.
        "convergence": ("consensus_mos", "consensus_fv"),
        # 11th basket (June 2026): fundamental momentum, physical hard-tech only. Screened
        # on growth + acceleration + analyst-revision + quality (ROIC), NOT margin of safety.
        # momentum_mos holds the composite score (−1.0 unless it clears the gates); fv = target.
        "fundamental_momentum": ("momentum_mos", "momentum_fv"),
    }

    methodology_metrics = {
        "dcf_fcff":            "dcf_fcff_mos",
        "earnings_yield_gap":  "earnings_yield_gap_mos",
        "ev_gross_profit":     "ev_gross_profit_mos",
        "rd_capitalized_dcf":  "rd_capitalized_dcf_mos",
        "owner_earnings":      "owner_earnings_mos",
        "epv":                 "epv_mos",
        "graham_revised":      "graham_revised_mos",
        "acquirers_multiple":  "acquirers_multiple_mos",
        "ev_gp":               "ev_gp_mos",
        "iv15_deep_value":     "iv15_deep_value_mos",
        "convergence":         "consensus_mos",
        "fundamental_momentum": "momentum_mos",
    }

    # ── Convergence basket (10th source, June 2026): cross-method valuation agreement ──
    # The 9 single-method baskets reward a name with ONE outsized MoS (e.g. KSS ~80% on
    # DCF alone but only ~12% on the cross-method consensus). The convergence basket
    # instead rewards names where INDEPENDENT methods CLUSTER on a fair value — a far
    # more robust signal even at moderate MoS ("20–40% across the board" beats
    # "80% on one"). For each name we gather up to 11 fair-value estimates:
    #   • the 6 absolute-method FVs (DCF, R&D-cap DCF, owner-earnings, EPV, Graham, IV15)
    #   • Buffett intrinsic (buffett_fair_value)
    #   • analyst consensus price target (target)
    #   • 3 derived from the multiple-method MoS: price × (1 + MoS)
    # consensus = median of the estimates; agreement = fraction within ±25% of it.
    # A name qualifies (consensus_mos set; else -1.0 so the basket loop's `> -1.0`
    # filter drops it) when ≥6 estimates exist, agreement ≥ 0.60, consensus MoS ≥ 15%,
    # and years_history ≥ 5 (the consensus leans on earnings-based FVs that need history).
    def _conv_median(xs):
        ys = sorted(xs); n = len(ys); m = n // 2
        return ys[m] if (n % 2) else (ys[m - 1] + ys[m]) / 2.0
    _CONV_FV_FIELDS = ("dcf_value", "rd_capitalized_dcf", "owner_earnings",
                       "epv_value", "graham_revised", "iv15_deep_value", "buffett_fair_value")
    _CONV_DERIVE_MOS = ("acquirers_multiple_mos", "earnings_yield_gap_mos", "ev_gross_profit_mos")
    CONV_AGREE_FLOOR, CONV_MOS_FLOOR, CONV_BAND, CONV_MIN_VOTES, CONV_SCORE_CAP = 0.60, 0.15, 0.25, 6, 0.50
    for s in all_results:
        s.consensus_fv = 0.0
        s.consensus_mos = -1.0
        s._conv_score = -1.0
        s._conv_agree = 0.0
        s._conv_votes = 0
        try:
            p = s.price or 0.0
            if p <= 0:
                continue
            ests = []
            for f in _CONV_FV_FIELDS:
                v = getattr(s, f, 0.0) or 0.0
                if v > 0:
                    ests.append(float(v))
            t = getattr(s, "target", 0.0) or 0.0          # analyst consensus price target
            if t > 0:
                ests.append(float(t))
            for mf in _CONV_DERIVE_MOS:
                mv = getattr(s, mf, -1.0)
                if mv is not None and mv > -1.0:
                    ests.append(p * (1.0 + mv))
            if len(ests) < CONV_MIN_VOTES:
                continue
            med = _conv_median(ests)
            if med <= 0:
                continue
            agree = sum(1 for v in ests if abs(v - med) / med <= CONV_BAND) / len(ests)
            mos = (med - p) / p
            s.consensus_fv = round(med, 4)
            s._conv_agree = round(agree, 4)
            s._conv_votes = len(ests)
            if (agree >= CONV_AGREE_FLOOR and mos >= CONV_MOS_FLOOR
                    and getattr(s, "years_history", 99) >= 5):
                s.consensus_mos = mos
                # Ranking score (scheme C): reward cross-method agreement (squared)
                # while capping MoS at CONV_SCORE_CAP so a lone extreme MoS can't buy a
                # top slot on magnitude alone. The displayed MoS and fair_value stay the
                # real consensus values — this score only orders the basket.
                s._conv_score = min(mos, CONV_SCORE_CAP) * agree * agree
        except Exception:
            pass

    # ── Fundamental Momentum basket (11th source, June 2026): physical hard-tech ─────────
    # Intrinsic models can't price hypergrowth, so AI/datacenter, nuclear/SMR, robotics,
    # rare-earth, defence and electrification leaders never surface in the value baskets
    # even when their growth is real and accelerating. This basket screens those PHYSICAL
    # hard-tech waves on FUNDAMENTAL momentum (Novy-Marx: earnings/revision momentum drives
    # price momentum) — growth + 3yr-sustained + analyst-revision velocity + margin — gated
    # by POSITIVE ROIC so it captures durable compounders, not pre-revenue speculation
    # (which the gates drop, same as ALAB). Scope = curated hard-tech themes OR physical
    # frontier industries (catches rare-earth/nuclear mis-tagged Commodities, networking
    # hardware mis-tagged Broad Market); pure SaaS is intentionally excluded. momentum_mos
    # holds the composite score (−1.0 if it fails the gates → dropped by the `> -1.0`
    # filter); momentum_fv = analyst target. NOT a margin of safety — a distinct growth lens.
    _FM_THEMES = {"AI & Semiconductors", "Electrification & Clean Energy",
                  "Space & Defense", "Infrastructure & Industrials"}
    _FM_KW = ("semiconductor", "aerospace", "defense", "defence", "uranium", "nuclear",
              "rare earth", "robot", "computer hardware", "communication equipment",
              "electrical equipment")
    FM_GROWTH, FM_CAGR, FM_GM, FM_ROIC = 0.15, 0.10, 0.30, 0.0

    def _fm_in_scope(s):
        if (getattr(s, "theme", "") or "") in _FM_THEMES:
            return True
        ind = (getattr(s, "industry", "") or "").lower()
        return any(kw in ind for kw in _FM_KW)

    for s in all_results:
        s.momentum_mos = -1.0
        s.momentum_fv = 0.0
        try:
            p = s.price or 0.0
            rev = getattr(s, "revenue_yoy", 0.0) or 0.0
            gm = getattr(s, "gross_margin", 0.0) or 0.0
            roic = getattr(s, "roic_avg", 0.0) or 0.0
            cagr = getattr(s, "revenue_cagr_3y", 0.0) or 0.0
            tgt = getattr(s, "target", 0.0) or 0.0
            if p <= 0 or not _fm_in_scope(s):
                continue
            if not (rev >= FM_GROWTH and cagr >= FM_CAGR and gm >= FM_GM
                    and roic >= FM_ROIC and tgt > 0):
                continue
            growth = min(rev, 0.60) / 0.60
            sustained = min(cagr, 0.40) / 0.40
            quality = min(roic, 0.40) / 0.40
            revision = getattr(s, "pt_velocity_score", 0.0) or 0.0   # 0-1 analyst PT velocity
            margin = min(gm, 0.70) / 0.70
            base = 0.28 * growth + 0.16 * sustained + 0.24 * quality + 0.18 * revision + 0.14 * margin
            asup = max(0.7, min(tgt / p, 1.3))                       # analyst PT support
            s.momentum_mos = round(base * asup, 4)                   # composite FMS: rank + qualify
            s.momentum_fv = round(tgt, 4)
        except Exception:
            pass

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    methodology_picks = {}

    # ── Rotation hysteresis (May 2026) ──────────────────────────────────
    # Without hysteresis, a stock can enter and exit within 2 weeks from
    # scan-to-scan noise in MOS. Incumbent holdings get a small MOS boost
    # (HYSTERESIS_BOOST) so a challenger must be meaningfully better to
    # displace them. This reduces turnover without sacrificing signal.
    # Boost = 10% of each method's max MOS amplitude, so incumbency is the SAME
    # relative strength everywhere. Rank methods are compressed (ev_gross_profit
    # ±0.15, ey_gap ±0.125, acquirers + the new ev_gp ±0.20), so the old flat 0.05
    # was ~3x too strong and cemented below-median incumbents (ev_gross_profit:
    # 24.5mo avg hold, -42% DD).
    HYST_FRAC = 0.10
    _MOS_AMPLITUDE = {"ev_gross_profit": 0.15, "earnings_yield_gap": 0.125,
                      "acquirers_multiple": 0.20, "ev_gp": 0.20}
    def _hyst_boost(k):
        return HYST_FRAC * _MOS_AMPLITUDE.get(k, 0.50)  # absolute methods: 0.10*0.50 = 0.05 (unchanged)

    # Spin-off check, one FMP call per name. 2026-12-07: EVERY basket, not only the six earnings / cash-flow
    # ones - CTVA was dropped from those on 2026-11-29 but stayed in acquirers_multiple and ev_gp, where its
    # pre-spin operating profit was still being set against the post-spin price.
    _spin_pool = [s.symbol for s in all_results if not _excluded_from_baskets(s)]
    recent_spinoffs = _recent_spinoffs(_spin_pool)
    log.info(f"spin-off check: {len(_spin_pool)} names looked up, {len(recent_spinoffs)} with a spin-off in "
             f"{SPINOFF_LOOKBACK_D}d: {dict(sorted(recent_spinoffs.items()))}")
    for _s in all_results:
        _d = recent_spinoffs.get(_s.symbol)
        _s.recent_spinoff = _d or ""
    gate_drops = {k: {"implausible": [], "spinoff": []} for k in methodology_fields}

    for key, (mos_field, fv_field) in methodology_fields.items():
        # Build set of currently-held symbols for this methodology
        incumbent_syms = set()
        if key in prev_picks_map:
            incumbent_syms = set(prev_picks_map[key].keys())

        # Earnings-based methods whose MOS rides on the (possibly peak) earnings
        # base. Asset/multiple methods (acquirers_multiple, ev_gross_profit,
        # earnings_yield_gap, ev_gp) are less sensitive — exclude from normalization.
        EARNINGS_BASED = {
            "dcf_fcff", "rd_capitalized_dcf", "owner_earnings",
            "epv", "graham_revised", "iv15_deep_value",
        }

        candidates = []
        for s in all_results:
            mos_val = getattr(s, mos_field, -1.0)
            if _excluded_from_baskets(s):
                continue        # fix 3: the statements do not describe this listed line
            if mos_val is not None and mos_val > -1.0:
                # G4: Sector-methodology applicability
                sc = _sector_class(s)
                applicable = _methodology_applicable(key, sc)
                s._sector_class = sc
                s._methodology_applicable = applicable
                if not applicable:
                    continue

                # G2a: Exclude earnings-based methodologies for broken-history/insufficient-history setups
                if key in EARNINGS_BASED and (getattr(s, "structural_break", False) or getattr(s, "years_history", 99) < 5):
                    continue

                # G2b (May 2026): Exclude earnings-based methods when consensus forward
                # EPS is in steep decline. These methods' MOS rides on an earnings base
                # that is actively evaporating, so a high trailing-MOS is illusory
                # (e.g. CALM at a cyclical peak with −50% forward EPS). Asset/multiple
                # methods (acquirers_multiple, ev_gross_profit, earnings_yield_gap,
                # ev_gp) are NOT in EARNINGS_BASED and so are exempt by construction.
                FORWARD_DECLINE_GATE = -0.25   # forward EPS growth ≤ −25% → drop
                if key in EARNINGS_BASED and getattr(s, "forward_eps_growth", 0.0) <= FORWARD_DECLINE_GATE:
                    continue

                # G3: zero-growth agreement check and saturated cap (<= 0.50) for IV15
                if key == "iv15_deep_value":
                    if not getattr(s, "iv15_nogrowth_agreement", True):
                        continue
                    if getattr(s, "iv15_saturated", False):
                        mos_val = min(0.50, mos_val)
                        s.iv15_deep_value_mos = min(0.50, s.iv15_deep_value_mos)

                # convergence (10th basket) bakes its own gating into consensus_mos
                # (-1.0 when it fails); multi-method agreement is a stronger quality
                # signal than the crude leverage/Piotroski floors, and the net-debt/
                # EBITDA gate misreads insurers (float ≠ operating debt) — would falsely
                # drop the exact financials this basket is meant to surface.
                if key in ("convergence", "fundamental_momentum") or (passes_leverage_gate(s) and (s.piotroski or 0) >= 3):
                    # G1: for earnings-based methods, rank PEAK_CYCLE names on
                    # their NORMALIZED MOS so peak earnings can't buy a top slot.
                    eff_mos = mos_val
                    if (key in EARNINGS_BASED
                            and getattr(s, "cycle_flag", "NORMAL") == "PEAK_CYCLE"):
                        ns = getattr(s, "norm_scale", 1.0) or 1.0
                        if ns > 0:
                            eff_mos = max(-1.0, min(0.95, 1.0 - (1.0 - mos_val) / ns))
                    boost = _hyst_boost(key) if s.symbol in incumbent_syms else 0.0
                    s._temp_mos = eff_mos + boost
                    # G3b (Phase 10h): IV15 saturated-cohort tie-break. The 0.50 cap above
                    # collapses every NORMAL-cycle saturated name to an identical eff_mos, so
                    # cheapness order is lost and selection falls to arbitrary scan order
                    # (the 0.95→0.50 wall just moved). Re-introduce a value order using EPV
                    # MoS — a ZERO-GROWTH co-method (already required > 0 by the
                    # iv15_nogrowth_agreement gate) that the saturated 15yr FCF extrapolation
                    # CANNOT corrupt. Confine the nudge to a sub-cap band (width 0.04, < the
                    # 0.05 incumbency boost) so a capped name can NEVER cross above a
                    # genuinely-cheaper non-saturated name, and SKIP PEAK_CYCLE names so their
                    # norm_scale penalty above keeps cyclical-peak earnings ranked LOW.
                    if (key == "iv15_deep_value" and getattr(s, "iv15_saturated", False)
                            and getattr(s, "cycle_flag", "NORMAL") != "PEAK_CYCLE"):
                        epv_q = max(0.0, min(1.0, getattr(s, "epv_mos", 0.0) or 0.0))
                        s._temp_mos = (eff_mos - 0.04 * (1.0 - epv_q)) + boost
                    if key == "convergence":
                        # rank by the composite agreement score (set in the consensus
                        # block above), not raw MoS; MoS-unit hysteresis doesn't apply.
                        s._temp_mos = getattr(s, "_conv_score", mos_val)
                    # a spin-off inside the lookback leaves pre-spin figures against a post-spin price:
                    # out of every basket (2026-12-07; was the six agreement-ranked baskets only)
                    if getattr(s, "recent_spinoff", ""):
                        gate_drops[key]["spinoff"].append(s.symbol)
                        continue
                    if key in AGREEMENT_RANKED:
                        n_other = _agreeing_models(s, exclude=mos_field)
                        # a fair value above 3x the price stands only if two OTHER methods agree
                        if eff_mos > PLAUSIBLE_MOS_MAX and n_other < 2:
                            gate_drops[key]["implausible"].append(s.symbol)
                            continue
                        # the basket's own method counts only when its discount is itself plausible
                        # (2026-12-07: it used to count at any size, so the published number and the
                        # ranking number disagreed)
                        own_ok = AGREE_MOS_MIN <= eff_mos <= PLAUSIBLE_MOS_MAX and key != "graham_revised"
                        s._agree_rank = min(n_other + (1 if own_ok else 0), AGREE_RANK_CAP)
                        s._temp_mos = min(s._temp_mos, PLAUSIBLE_MOS_MAX + boost)
                    candidates.append(s)

        if key in AGREEMENT_RANKED:
            # agreement first, capped discount (incl. the incumbency boost) second
            candidates.sort(key=lambda x: (x._agree_rank, x._temp_mos), reverse=True)
            log.info(f"  {key}: agreement ranking - dropped {len(gate_drops[key]['implausible'])} "
                     f"implausible (>3x, <2 other methods agree) and {len(gate_drops[key]['spinoff'])} "
                     f"recent spin-off(s) {gate_drops[key]['spinoff']}")
        else:
            if gate_drops[key]["spinoff"]:
                log.info(f"  {key}: dropped recent spin-off(s) {gate_drops[key]['spinoff']}")
            candidates.sort(key=lambda x: x._temp_mos, reverse=True)

        # Phase 10d: MoS > 0 floor before taking top-N (see _apply_mos_floor —
        # fundamental_momentum exempt: its score is not a margin of safety).
        candidates = _apply_mos_floor(key, candidates)

        # Fix 2 (2026-11-13): A NAME MISSING FROM ONE SCAN IS "NO DATA", NOT AN EXIT. Since the
        # 2026-09-22 rebuild roughly half of all basket exits were held names that were simply
        # absent from that week's scan (an exchange list capped at its row limit, a market value
        # hovering at the universe floor, a vendor hiccup) - and 2618.HK, a value seat, was absent
        # from 3 of 8 scans, each time losing its seat and its entry date. A held name the scan
        # does not list keeps its seat, carried verbatim from the previous file, for up to
        # MISSING_SCAN_GRACE consecutive scans; only then does it leave. Carried names use seats, so
        # the basket never exceeds PICKS_PER_METHODOLOGY.
        carried_picks = []
        for _sym in sorted(incumbent_syms):
            if _sym in scanned_syms or _non_ordinary_listing(_sym):
                continue
            _prev = dict((prev_full_picks.get(key) or {}).get(_sym) or {})
            _n_miss = int(_prev.get("missing_scans") or 0) + 1
            if _prev and _n_miss <= MISSING_SCAN_GRACE:
                _prev["missing_scans"] = _n_miss
                _prev["carried_missing_scan"] = True
                carried_picks.append(_prev)
        if carried_picks:
            log.info(f"  {key}: {len(carried_picks)} held name(s) absent from this scan carried "
                     f"(grace {MISSING_SCAN_GRACE} scans): {[c['symbol'] for c in carried_picks]}")
        seats = max(0, PICKS_PER_METHODOLOGY - len(carried_picks))

        if key == "fundamental_momentum":
            # Thematic sleeve: hard-tech is Tech-concentrated by design, so the 30%/sector
            # diversification cap (built for value baskets) gutted it (20 qualifiers → 6,
            # dropping the AI/semis core: AVGO/ASML/AMD/ARM/MPWR…). Take the top names by
            # score, UNCAPPED — concentration in the leading wave is the strategy here.
            portfolio = candidates[:seats]
        else:
            portfolio = None
            for target_T in range(min(seats, len(candidates)), 0, -1):
                portfolio = get_best_portfolio_of_size(candidates, target_T)
                if portfolio:
                    break
            if not portfolio:
                portfolio = []

        portfolio_symbols = set(s.symbol for s in portfolio) | {c["symbol"] for c in carried_picks}
        metric_field = methodology_metrics[key]
        
        # Load previous exits to keep history of recent exits
        prev_exits = []
        try:
            if old_data and "methodologies" in old_data and key in old_data["methodologies"]:
                prev_exits = old_data["methodologies"][key].get("exits", [])
        except Exception:
            pass

        # Identify new exits: any stock in previous picks that is not in the new portfolio
        new_exits = []
        if key in prev_picks_map:
            for old_sym, old_val in prev_picks_map[key].items():
                if old_sym not in portfolio_symbols:
                    # RC2 (May 2026): exit price must come from the live scan; skip if
                    # absent (mock data) rather than recording a fake 0% at the stale
                    # entry price. In production every symbol is present in all_results.
                    live = next((s for s in all_results if s.symbol == old_sym), None)
                    if live is None:
                        log.warning(f"  {key}: {old_sym} exited but absent from scan (mock data?) — exit not recorded")
                        continue
                    exit_price = live.price
                    exit_metric = getattr(live, metric_field, 0.0)
                    entry_p = old_val.get("entry_price") or exit_price
                    entry_m = old_val.get("entry_metric") or 0.0
                    perf = (exit_price - entry_p) / entry_p if entry_p > 0 else 0.0
                    new_exits.append({
                        "symbol": old_sym,
                        "entry_price": round(entry_p, 4),
                        "entry_date": old_val.get("entry_date") or today_str,
                        "entry_metric": round(entry_m, 4),
                        "exit_price": round(exit_price, 4),
                        "exit_date": today_str,
                        "exit_metric": round(exit_metric, 4),
                        "performance": round(perf, 4)
                    })
                    
        # Combine new exits and previous exits (preventing duplicates)
        combined_exits = list(new_exits)
        existing_keys = set((e["symbol"], e["exit_date"]) for e in new_exits)
        for pe in prev_exits:
            pe_key = (pe["symbol"], pe.get("exit_date", ""))
            if pe_key not in existing_keys:
                combined_exits.append(pe)
        # Limit to last 15 exits
        final_exits = combined_exits[:15]

        picks = []
        count = len(portfolio) + len(carried_picks)      # fix 2: carried names hold seats too
        weight = 1.0 / count if count > 0 else 0.0
        total_mos = 0.0
        for s in portfolio:
            mos_val = getattr(s, mos_field)
            raw_metric = getattr(s, metric_field, 0.0)
            if fv_field:
                fv_val = getattr(s, fv_field)
            else:
                fv_val = s.price * (1 + mos_val)
                
            entry_p = s.price
            entry_d = today_str
            entry_m = raw_metric
            if key in prev_picks_map and s.symbol in prev_picks_map[key]:
                old_p = prev_picks_map[key][s.symbol].get("entry_price")
                old_d = prev_picks_map[key][s.symbol].get("entry_date")
                old_m = prev_picks_map[key][s.symbol].get("entry_metric")
                if old_p is not None:
                    entry_p = old_p
                if old_d is not None:
                    entry_d = old_d
                if old_m is not None:
                    entry_m = old_m
                
            _price = s.price or 0.0
            _sma200 = getattr(s, "sma200", 0) or 0.0
            _yr_high = getattr(s, "year_high", 0) or 0.0
            picks.append({
                "symbol": s.symbol,
                "weight": round(weight, 4),
                "mos": round(mos_val, 4),
                "price": round(s.price, 4),
                "entry_price": round(entry_p, 4),
                "entry_date": entry_d,
                "entry_metric": round(entry_m, 4),
                "fair_value": round(fv_val, 4),
                # cross-method consensus context — the convergence basket's core signal,
                # and informative for every basket (how many methods agree, how tightly):
                "consensus_agreement": getattr(s, "_conv_agree", None),
                "consensus_votes": getattr(s, "_conv_votes", None),
                # 2026-11-28: how many methods see a plausible 10-67% discount (the basket's ranking key
                # in the six earnings / cash-flow baskets); null for the other baskets
                "methods_agree": (_agreeing_models(s) if key in AGREEMENT_RANKED else None),
                # 2026-12-07: the number the basket was actually ranked on (capped at AGREE_RANK_CAP)
                "agree_rank": (getattr(s, "_agree_rank", None) if key in AGREEMENT_RANKED else None),
                "sector": s.sector or "Unknown",
                # G1 — travels into methodology_picks.json → debate → Director:
                "cycle_flag": getattr(s, "cycle_flag", "NORMAL"),
                "peak_margin_sigma": getattr(s, "peak_margin_sigma", 0.0),
                "norm_scale": getattr(s, "norm_scale", 1.0),
                # G2/G3/G4:
                "mos_source": mos_field,
                "years_history": getattr(s, "years_history", 99),
                "structural_break": getattr(s, "structural_break", False),
                "structural_break_reason": getattr(s, "structural_break_reason", ""),
                "forward_eps_growth": getattr(s, "forward_eps_growth", 0.0),
                "iv15_nogrowth_agreement": getattr(s, "iv15_nogrowth_agreement", True),
                "iv15_saturated": getattr(s, "iv15_saturated", False),
                "sector_class": getattr(s, "_sector_class", "operating"),
                "methodology_applicable": getattr(s, "_methodology_applicable", True),
                # Director entry-timing (PROMPT_CORRECTIONS momentum→Director).
                # All sourced from confirmed-persisted Stock attributes.
                "technical_signal": getattr(s, "bull_score", 0),
                "reversal_score": getattr(s, "reversal_score", 0),
                "rsi": getattr(s, "rsi", 50.0),
                # Trend proxy: % above/below 200-day SMA (negative = below trend = falling knife risk)
                "price_vs_sma200": round((_price - _sma200) / _sma200, 4) if _sma200 > 0 else None,
                # Drawdown proxy: % off 52-week high (deep negative = washed out)
                "pct_off_52w_high": round((_price - _yr_high) / _yr_high, 4) if _yr_high > 0 else None,
            })
            total_mos += mos_val

        # Fix 2: held names absent from this scan ride along verbatim (last scanned price and
        # metric), flagged so every reader can see the figures are a scan old.
        for _c in carried_picks:
            _c["weight"] = round(weight, 4)
            picks.append(_c)
            total_mos += float(_c.get("mos") or 0.0)

        avg_mos = total_mos / count if count > 0 else 0.0
        methodology_picks[key] = {
            "picks": picks,
            "exits": final_exits,
            "average_mos": round(avg_mos, 4)
        }


    # -----------------------------------------------------------------------
    # Paper-trading tracker: append rebalance, compute YTD, enrich picks
    # -----------------------------------------------------------------------
    now = datetime.now(timezone.utc)
    tracking = _load_tracking_state()
    current_year = now.year

    # Year-end rollover: if tracking_year < current year, finalize & reset
    if tracking and tracking.get("tracking_year", current_year) < current_year:
        _rollover_tracking_year(tracking, current_year)

    if tracking and tracking.get("tracking_year") == current_year:
        # Build stock map from all_results for accurate exit pricing and metrics
        _stock_map = {s.symbol: s for s in all_results}
        _append_rebalance_to_tracking(tracking, methodology_picks, today_str,
                                      stock_map=_stock_map)
        # Enrich methodology_picks with tracking metadata
        for key in methodology_picks:
            meth_tracking = tracking.get("methodologies", {}).get(key, {})
            methodology_picks[key]["ytd_return"] = round(meth_tracking.get("ytd_return", 0.0), 4)
            methodology_picks[key]["tracking_start"] = meth_tracking.get("tracking_start", today_str)
            methodology_picks[key]["rebalance_count"] = meth_tracking.get("rebalance_count", 0)
        # Save updated tracking state
        _save_tracking_state(tracking, no_gcs)
    else:
        log.info("No tracking state found or year mismatch — skipping tracking update")

    payload_picks = {
        "last_updated": now.isoformat() + "Z",
        # Phase 10b: spec version of the generator (EPV maint-capex fix etc. —
        # see METHODOLOGY_VERSION_NOTE / tracking.version_notes for the change log).
        "methodology_version": METHODOLOGY_VERSION,
        "methodologies": methodology_picks
    }

    # Write to local file
    try:
        local_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "frontend", "public", "methodology_picks.json")
        os.makedirs(os.path.dirname(local_path), exist_ok=True)
        with open(local_path, "w", encoding="utf-8") as f:
            json.dump(payload_picks, f, indent=2)
        log.info(f"Saved methodology picks locally to {local_path}")
    except Exception as e:
        log.error(f"Failed to write local methodology_picks.json: {e}")

    # Write to GCS if not no_gcs
    if not no_gcs:
        try:
            gcs_upload("scans/methodology_picks.json", payload_picks)
            log.info("Uploaded methodology picks to GCS scans/methodology_picks.json")
        except Exception as e:
            log.warning(f"GCS upload of methodology picks failed: {e}")


# ---------------------------------------------------------------------------
# 19. Main Entry Point
# ---------------------------------------------------------------------------

def _mark_speculair_nav():
    """Nightly mark-to-market of the Speculair Apex + Value books — a deterministic chained NAV + one
    daily history point per book, so both sparklines draw DAILY. Constituent RE-GRADING (running the
    Opus value/regime directors) stays in the weekly LOCAL Claude-Code run; this nightly step only
    MARKS the already-published held names to tonight's prices. Best-effort — never breaks the scan."""
    try:
        import live_debate_engine as _E
    except Exception as e:
        log.warning(f"Speculair NAV mark skipped (engine import failed): {e}")
        return
    pub = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "frontend", "public")
    for label, src, gpath, lname, embed_key in [
        ("apex", "scans/speculair_baskets.json", "scans/speculair_apex_tracking.json",
         "speculair_apex_tracking.json", "apex_tracking"),
        ("value", "scans/speculair_value_apex.json", "scans/speculair_value_tracking.json",
         "speculair_value_tracking.json", "value_tracking"),
        # Future Resources Lane A (FUTURE_RESOURCES_SPEC.md §7): self-no-ops until the first
        # fr-publish lands the payload in GCS — until then the missing-book skip below fires.
        # KEPT DELIBERATELY after the Mining/FDT split (FUTURE_RESOURCES_SPLIT_SPEC §B): the FR
        # freeze renames the payload's picks array `apex_basket` -> `final_holdings`, so this tuple
        # then finds no constituents and self-no-ops forever. Removing it would be a third,
        # unsanctioned edit to this file AND would silently stop marking the book before the freeze.
        ("future_resources", "scans/speculair_future_resources.json",
         "scans/speculair_future_resources_tracking.json",
         "speculair_future_resources_tracking.json", "fr_tracking"),
        # The two books the Future Resources split produces (FUTURE_RESOURCES_SPLIT_SPEC §B — these
        # two additions are the ONLY sanctioned edit to this file for the whole split). Both
        # self-no-op until their maiden mining-publish / fdt-publish lands the payload in GCS.
        ("mining", "scans/speculair_mining.json",
         "scans/speculair_mining_tracking.json",
         "speculair_mining_tracking.json", "mining_tracking"),
        ("fdt", "scans/speculair_fdt.json",
         "scans/speculair_fdt_tracking.json",
         "speculair_fdt_tracking.json", "fdt_tracking"),
    ]:
        try:
            book = gcs_download(src)
            src_is_gcs = bool(book)
            if not book:
                lf = os.path.join(pub, os.path.basename(src))
                book = json.load(open(lf, encoding="utf-8")) if os.path.exists(lf) else {}
            picks = (book or {}).get("apex_basket") or []
            if not picks:
                log.info(f"Speculair {label} NAV mark skipped — no published constituents")
                continue
            s = _E._update_apex_tracking(picks, push_gcs=True, gcs_path=gpath, local_name=lname)
            log.info(f"Speculair {label} NAV marked: nav={s.get('nav')} "
                     f"since={s.get('since_inception_pct')}% open={s.get('n_open')} closed={s.get('n_closed')}")
            # Refresh the EMBEDDED tracking summary the frontend cards read, so the displayed NAV
            # stays nightly-fresh between weekly publishes (the now-disabled Cloud Run debate used
            # to do this as a side effect of rewriting the whole file). Surgical: only the tracking
            # key(s) change, every other published field is preserved; only when the book came from
            # GCS (never re-upload a stale local fallback over production).
            if src_is_gcs and isinstance(book, dict) and s:
                book[embed_key] = s
                if label == "apex" and isinstance(book.get("weights"), dict) and book["weights"]:
                    try:
                        sw = _E._update_apex_tracking(picks, push_gcs=True, weights=book["weights"],
                                                      gcs_path="scans/speculair_apex_tracking_weighted.json",
                                                      local_name="speculair_apex_tracking_weighted.json")
                        if sw:
                            book["apex_tracking_weighted"] = sw
                    except Exception as e:
                        log.warning(f"Speculair weighted apex NAV mark failed: {e}")
                if label == "value" and isinstance(book.get("weights"), dict) and book["weights"]:
                    try:
                        sw = _E._update_apex_tracking(picks, push_gcs=True, weights=book["weights"],
                                                      gcs_path="scans/speculair_value_tracking_weighted.json",
                                                      local_name="speculair_value_tracking_weighted.json")
                        if sw:
                            book["value_tracking_weighted"] = sw
                    except Exception as e:
                        log.warning(f"Speculair weighted value NAV mark failed: {e}")
                gcs_upload(src, book)
                log.info(f"Speculair {label} embedded tracking refreshed in {src}")
        except Exception as e:
            log.warning(f"Speculair {label} NAV mark failed: {e}")


def main():
    parser = argparse.ArgumentParser(description="CB Screener v7.2 — 13-factor + dual-mode v8")
    parser.add_argument("--region", default="nasdaq100",
                        help="nasdaq100 | sp500 | europe | asia | brazil | midcap | global")
    parser.add_argument("--monitor", action="store_true",
                        help="Run portfolio monitor mode (re-score current holdings)")
    parser.add_argument("--top", type=int, default=TOP_N,
                        help="Top N stocks to display in report")
    parser.add_argument("--no-email", action="store_true",
                        help="Skip email send (default: enabled if SMTP configured)")
    parser.add_argument("--no-gcs", action="store_true",
                        help="Skip GCS upload (local testing)")
    args = parser.parse_args()

    if args.monitor:
        results = monitor_portfolio()
        if results:
            print(json.dumps(results, indent=2))
        return

    # Build universe + preload sector performance + scan
    log.info(f"Region: {args.region}")

    symbols = get_symbols(args.region)
    log.info(f"Universe: {len(symbols)} stocks")

    # Preload sector performance (one-time, used by compute_sector_momentum)
    preload_sector_performance(days=60)

    # Live FX before any valuation math — the seeded table had drifted up to
    # 15% and that error lands straight on every non-US margin-of-safety.
    refresh_fx_rates()

    # v8 Compounder v1.1 (May 11 2026): SP500 preload removed — US cohort now
    # uses country=='US' + mcap>=$2B gate, no external membership list needed.

    # v1.2 (May 2026): clear institutional positions-summary cache so that
    # successive scans in the same Python process (rare, but possible in
    # Cloud Run Jobs that re-invoke main()) don't reuse stale 13F data.
    _INST_POSITIONS_SUMMARY_CACHE.clear()

    # v1.3.0: reset FMP cache stats before scan
    _cache_reset()

    # Run two-pass scan (returns tuple: stocks + macro regime data)
    stocks, macro = screen(symbols, top_n=args.top)
    log.info(f"Scan complete: {len(stocks)} stocks scored")

    # v1.3.0: log FMP cache hit/miss summary
    _cache_log()

    # Format + send + persist
    report = format_report(stocks, top_n=args.top, region=args.region, macro=macro)
    print(report)

    if not args.no_email:
        send_email(f"CB Screener v7.2 — {args.region} ({datetime.now():%Y-%m-%d})", report)

    log_signals(stocks)

    # 2026-08-19: check the universe BEFORE anything reaches GCS.
    #
    # The guard used to live only inside save_scan_to_gcs, which runs AFTER
    # save_methodology_picks has already uploaded scans/methodology_picks.json
    # and scans/methodology_tracking.json. So on the 08-18 collapse the guard
    # correctly refused to publish latest_global.json — three seconds after a
    # 521-name universe had rebuilt the 12 methodology baskets in GCS and
    # gutted three of them (fundamental_momentum 0 picks, iv15_deep_value 1,
    # convergence 1). Protecting the scan blob alone is not protecting the data.
    #
    # save_methodology_picks still RUNS when blocked — it assigns the dynamic
    # convergence/fundamental-momentum attrs the Stock rows need (see the note
    # on consensus_fv) — but with GCS writes suppressed. The NAV mark is gated
    # too: it prices off scans/latest_global.json, which a blocked publish
    # leaves stale, so marking would stamp today's point at stale prices.
    publish_ok = args.no_gcs or _check_universe_watermark(stocks, args.region)

    save_methodology_picks(stocks, args.no_gcs or not publish_ok)

    if not args.no_gcs and publish_ok:
        save_scan_to_gcs(stocks, region=args.region, macro=macro)

    # Nightly mark-to-market of the Speculair Apex + Value books — the daily NAV mark so the
    # sparklines draw every night (constituent re-grading stays weekly + local). Fires on any real
    # scan (not gated to one region) so it can't silently no-op if the scheduled job isn't
    # region=global; it prices the held names off scans/latest_global.json (the freshest full
    # cross-market set, incl. European legs) and is idempotent within a day, so extra region runs
    # just re-stamp the same day's point. Best-effort — never breaks the scan.
    if not args.no_gcs and publish_ok:
        _mark_speculair_nav()


if __name__ == "__main__":
    main()
# cache bust 1778544443