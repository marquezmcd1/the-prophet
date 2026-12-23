#!/usr/bin/env python3
"""Market regime detector v2 for The Prophet (Kalshi BTC 15m, paper only).

Descriptive label only: TRENDING / RANGING / CHOPPY / HIGH_VOLATILITY.

This module NEVER changes the direction probability. The v1.4.1 fair_up
pipeline (distance/time/volatility core, existing regime tempering in
kalshi_signal_bot.btc_context, market-mid blend, flow/extras/session
nudges, calibration shrinkage) is untouched; regime v2 is an additional
explanation/context layer so the owner can see *what kind of tape* a call was
made in, and so per-regime performance can be measured honestly over time
(see probability_quality.py report).

Thresholds (explicit, fixed in advance, NOT fitted to outcomes)
----------------------------------------------------------------
Priority order: HIGH_VOLATILITY > TRENDING > CHOPPY > RANGING.

1. HIGH_VOLATILITY if either:
   - vol_ratio >= 1.40  (recent 24h sigma15 / last-year sigma15; this is
     the bot's existing "volatile" boundary, spike is >= 2.0), or
   - last completed 15m candle |move| >= 0.355% (last-year p90 absolute
     15m move; the bot's existing spike trigger).
   Note: in the recent 62 days this fired ~32% of minute-1 windows
   (recent vol ran above the last-year baseline, median vol_ratio 1.08);
   the thresholds stay anchored to the last-year distribution so the
   label keeps an absolute meaning instead of renormalizing away a
   genuinely volatile period.
2. TRENDING if all of:
   - efficiency_ratio_60m >= 0.25  (|net 60m move| / sum of |1m moves|;
     1.0 = perfectly straight line, ~0 = round trip; 0.25 is ~p89 of the
     62-day historical distribution, median 0.105 — threshold set from the
     metric distribution, not from outcomes),
   - |ret_60m| >= 0.15%  (the move is material, ~0.6x a typical 15m sigma
     accumulated over an hour), and
   - EMA stack aligned with the 60m move (bullish stack + up move, or
     bearish stack + down move; live trend label used as fallback).
3. CHOPPY if either:
   - flip_rate_60m >= 0.55  (fraction of adjacent 1m returns that change
     sign over the last 60 minutes; 0.5 is a coin-flip tape), or
   - efficiency_ratio_60m < 0.15 AND vol_ratio >= 0.90 (lots of movement,
     no net progress, at/above normal volatility).
4. RANGING otherwise (quiet/normal tape without a dominant trend or
   whipsaw signature).

Missing metrics never fabricate a label: the classifier falls back to the
v1 regime label mapping (spike/volatile -> HIGH_VOLATILITY, trending ->
TRENDING, quiet/normal -> RANGING) and says so in ``reasons`` with
``metrics_complete: False``.

Pure stdlib, no network, deterministic.
"""
from __future__ import annotations

import json
import math
import os
import statistics
import sys

BASE = os.path.dirname(os.path.abspath(__file__))

LABELS = ("TRENDING", "RANGING", "CHOPPY", "HIGH_VOLATILITY")

THRESHOLDS = {
    "high_volatility": {
        "vol_ratio_min": 1.40,
        "last_candle_abs_move_pct_min": 0.355,
        "rule": "vol_ratio >= 1.40 OR last 15m |move| >= 0.355% (last-year p90)",
    },
    "trending": {
        "efficiency_ratio_60m_min": 0.25,
        "abs_ret_60m_pct_min": 0.15,
        "ema_alignment_required": True,
        "rule": ("efficiency_ratio_60m >= 0.25 AND |ret_60m| >= 0.15% AND "
                 "EMA stack aligned with the 60m move"),
    },
    "choppy": {
        "flip_rate_60m_min": 0.55,
        "low_efficiency_max": 0.15,
        "low_efficiency_vol_ratio_min": 0.90,
        "rule": ("flip_rate_60m >= 0.55 OR (efficiency_ratio_60m < 0.15 "
                 "AND vol_ratio >= 0.90)"),
    },
    "ranging": {
        "rule": "none of the above fired",
    },
    "priority": "HIGH_VOLATILITY > TRENDING > CHOPPY > RANGING",
}

_V1_FALLBACK = {
    "spike": "HIGH_VOLATILITY",
    "volatile": "HIGH_VOLATILITY",
    "trending": "TRENDING",
    "quiet": "RANGING",
    "normal": "RANGING",
    "choppy": "CHOPPY",
    "ranging": "RANGING",
}


def _f(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def compute_regime_metrics(candles_1m, vol_ratio=None,
                           last_candle_abs_move_pct=None, trend=None,
                           ema_stack=None):
    """Regime metrics from trailing 1m candles (oldest -> newest).

    candles_1m: list of dicts with at least ``close`` (``open`` used when
    present). Only the last 61 closes are used for the 60m metrics, so the
    caller controls "as of when" by truncating the list — historical
    backtests pass candles strictly up to the checkpoint.
    Returns a metrics dict; unavailable metrics are None, never invented.
    """
    closes = []
    for c in candles_1m or []:
        v = _f((c or {}).get("close"))
        if v:
            closes.append(v)
    metrics = {
        "vol_ratio": _f(vol_ratio),
        "last_candle_abs_move_pct": _f(last_candle_abs_move_pct),
        "efficiency_ratio_60m": None,
        "flip_rate_60m": None,
        "ret_60m_pct": None,
        "range_60m_pct": None,
        "ema_stack": ema_stack,
        "trend": trend,
        "candles_used": min(len(closes), 61),
    }
    if len(closes) >= 16:
        window = closes[-61:]
        rets = [window[i] - window[i - 1] for i in range(1, len(window))]
        path = sum(abs(r) for r in rets)
        net = window[-1] - window[0]
        metrics["efficiency_ratio_60m"] = (abs(net) / path) if path else 0.0
        metrics["ret_60m_pct"] = net / window[0] * 100.0 if window[0] else None
        metrics["range_60m_pct"] = ((max(window) - min(window)) / window[0] * 100.0
                                    if window[0] else None)
        signs = [1 if r > 0 else -1 if r < 0 else 0 for r in rets]
        nonzero = [s for s in signs if s]
        if len(nonzero) >= 10:
            flips = sum(1 for i in range(1, len(nonzero))
                        if nonzero[i] != nonzero[i - 1])
            metrics["flip_rate_60m"] = flips / (len(nonzero) - 1)
    return metrics


def classify_regime_v2(metrics=None, v1_regime=None):
    """Classify tape from metrics. Descriptive only; changes no probability.

    metrics: dict as from compute_regime_metrics (any subset; missing
    values are treated as unavailable, not zero).
    v1_regime: existing bot regime dict ({label, market_regime, ...}) used
    for vol_ratio / last-move defaults and as the labeled fallback.
    """
    metrics = dict(metrics or {})
    v1 = v1_regime or {}
    if metrics.get("vol_ratio") is None:
        metrics["vol_ratio"] = _f(v1.get("vol_ratio_recent_vs_hist"))
    if metrics.get("last_candle_abs_move_pct") is None:
        metrics["last_candle_abs_move_pct"] = _f(v1.get("last_candle_abs_move_pct"))

    vol_ratio = _f(metrics.get("vol_ratio"))
    last_abs = _f(metrics.get("last_candle_abs_move_pct"))
    eff = _f(metrics.get("efficiency_ratio_60m"))
    flip = _f(metrics.get("flip_rate_60m"))
    ret60 = _f(metrics.get("ret_60m_pct"))
    stack = metrics.get("ema_stack")
    trend = metrics.get("trend")

    reasons = []
    fired = []

    # 1. HIGH_VOLATILITY
    hv = False
    if vol_ratio is not None and vol_ratio >= THRESHOLDS["high_volatility"]["vol_ratio_min"]:
        hv = True
        reasons.append(f"vol_ratio {vol_ratio:.2f} >= 1.40 (recent sigma15 vs last-year)")
    if last_abs is not None and last_abs >= THRESHOLDS["high_volatility"]["last_candle_abs_move_pct_min"]:
        hv = True
        reasons.append(f"last 15m |move| {last_abs:.3f}% >= 0.355% (last-year p90)")
    if hv:
        fired.append("HIGH_VOLATILITY")

    # 2. TRENDING
    aligned = False
    align_detail = "EMA stack/trend unavailable"
    if ret60 is not None and ret60 != 0:
        want = "bullish" if ret60 > 0 else "bearish"
        if stack in ("bullish", "bearish", "mixed"):
            aligned = stack == want
            align_detail = f"EMA stack {stack} vs 60m move {'up' if ret60 > 0 else 'down'}"
        elif trend in ("bullish", "bearish", "neutral"):
            aligned = trend == want
            align_detail = f"trend {trend} vs 60m move {'up' if ret60 > 0 else 'down'}"
    trending = bool(
        eff is not None and eff >= THRESHOLDS["trending"]["efficiency_ratio_60m_min"]
        and ret60 is not None and abs(ret60) >= THRESHOLDS["trending"]["abs_ret_60m_pct_min"]
        and aligned)
    if trending:
        fired.append("TRENDING")
        reasons.append(
            f"efficiency_ratio_60m {eff:.2f} >= 0.25, |ret_60m| {abs(ret60):.3f}% "
            f">= 0.15%, {align_detail} (aligned)")

    # 3. CHOPPY
    choppy = False
    if flip is not None and flip >= THRESHOLDS["choppy"]["flip_rate_60m_min"]:
        choppy = True
        reasons.append(f"flip_rate_60m {flip:.2f} >= 0.55 (1m sign changes)")
    if (eff is not None and eff < THRESHOLDS["choppy"]["low_efficiency_max"]
            and vol_ratio is not None
            and vol_ratio >= THRESHOLDS["choppy"]["low_efficiency_vol_ratio_min"]):
        choppy = True
        reasons.append(
            f"efficiency_ratio_60m {eff:.2f} < 0.15 with vol_ratio "
            f"{vol_ratio:.2f} >= 0.90 (movement without progress)")
    if choppy:
        fired.append("CHOPPY")

    metrics_complete = all(v is not None for v in (vol_ratio, eff, flip, ret60))
    if fired:
        label = fired[0]  # priority order above
        source = "metrics"
    elif metrics_complete:
        label = "RANGING"
        source = "metrics"
        reasons.append(
            f"no rule fired: vol_ratio {vol_ratio:.2f} < 1.40, efficiency "
            f"{eff:.2f}, flip_rate {flip:.2f}, |ret_60m| {abs(ret60):.3f}%")
    else:
        v1_label = (v1.get("label") or v1.get("market_regime") or "").lower()
        label = _V1_FALLBACK.get(v1_label, "RANGING")
        source = "v1_fallback_metrics_incomplete"
        missing = [name for name, v in (
            ("vol_ratio", vol_ratio), ("efficiency_ratio_60m", eff),
            ("flip_rate_60m", flip), ("ret_60m_pct", ret60)) if v is None]
        reasons.append(
            f"metrics incomplete (missing {', '.join(missing)}); label mapped "
            f"from v1 regime '{v1_label or 'unknown'}' -> {label}, not measured")

    return {
        "label": label,
        "source": source,
        "metrics_complete": metrics_complete,
        "metrics": {
            "vol_ratio": round(vol_ratio, 3) if vol_ratio is not None else None,
            "last_candle_abs_move_pct": (round(last_abs, 3)
                                         if last_abs is not None else None),
            "efficiency_ratio_60m": round(eff, 3) if eff is not None else None,
            "flip_rate_60m": round(flip, 3) if flip is not None else None,
            "ret_60m_pct": round(ret60, 3) if ret60 is not None else None,
            "range_60m_pct": (round(_f(metrics.get("range_60m_pct")), 3)
                              if _f(metrics.get("range_60m_pct")) is not None else None),
            "ema_stack": stack,
            "trend": trend,
        },
        "thresholds": THRESHOLDS,
        "rules_fired": fired,
        "reasons": reasons,
        "v1_regime_label": v1.get("label"),
        "v1_market_regime": v1.get("market_regime"),
        "note": ("Descriptive tape label only. It does not change fair_up; "
                 "the only regime effect on probability remains the existing "
                 "v1.4.1 tempering. Per-regime performance is measured in "
                 "probability_quality.md."),
    }


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    # Smoke/demo: classify a synthetic quiet tape and a synthetic trend.
    quiet = [{"close": 100.0 + 0.01 * math.sin(i)} for i in range(61)]
    trend = [{"close": 100.0 * (1.00008 ** i)} for i in range(61)]
    out = {
        "quiet_demo": classify_regime_v2(compute_regime_metrics(
            quiet, vol_ratio=0.6, last_candle_abs_move_pct=0.05,
            trend="neutral", ema_stack="mixed")),
        "trend_demo": classify_regime_v2(compute_regime_metrics(
            trend, vol_ratio=1.0, last_candle_abs_move_pct=0.10,
            trend="bullish", ema_stack="bullish")),
    }
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
