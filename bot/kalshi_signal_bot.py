#!/usr/bin/env python3
"""The Prophet — signal-only bot for Kalshi's 15-minute Bitcoin up/down market (KXBTC15M).

"The Prophet" is an aspirational name the owner chose for this bot: earning
the name, one graded call at a time. It is not a claim of prophecy,
certainty, or guaranteed profit; every output shows real probabilities,
an A-D evidence grade, flip risk, and NO TRADE when value/risk fail.
Paper only; it never places trades.

It needs no Kalshi credentials. It reads Kalshi's
public market data (target, Yes/No bid/ask, close time), spot prices
(Coinbase BTC-USD), estimates a fair probability from
distance/time/volatility plus last-year BTC mean-reversion base rates,
and emits BUY / SELL (paper position) signals only when the contract
price offers an edge after Kalshi's taker fee.

Usage:
  kalshi_signal_bot.py --once      human-readable snapshot, no state writes
  kalshi_signal_bot.py --hook      JSON output, writes state/log
  kalshi_signal_bot.py --hook --dry-run   JSON output, no state writes
"""
import copy
import hashlib
import csv
import json
import math
import os
import sqlite3
import statistics
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

BASE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(BASE, "bot_state.json")
LOG_PATH = os.path.join(BASE, "bot_signals.jsonl")
SNAPSHOT_LOG_PATH = os.path.join(BASE, "bot_snapshots.jsonl")
SIGMA_CACHE_PATH = os.path.join(BASE, "sigma_cache.json")
CANDLES_15M_CACHE_PATH = os.path.join(BASE, "candles_15m_cache.json")
# Efficiency audit (v1.4.1 model frozen): caches below never change model
# math. Spot/book/flow are always fetched fresh; only bucket-aligned
# completed 15m candles and slow-moving file params are cached, always
# with age/freshness labels. PROPHET_NO_CACHE=1 disables file caches.
_NO_CACHE = os.environ.get("PROPHET_NO_CACHE") == "1"
# Set by main() for --once/--dry-run: honor the documented no-writes
# contract (caches included). Reliability fix 2026-12-20.
_NO_WRITE = os.environ.get("PROPHET_NO_WRITE") == "1"
CALIBRATION_PARAMS_PATH = os.path.join(BASE, "calibration_params.json")
CALIBRATION_PIN_PATH = os.path.join(BASE, "calibration_pin.json")
CALIBRATION_SHADOW_PATH = os.path.join(BASE, "calibration_shadow_params.json")
LEARNED_MODEL_PATH = os.path.join(BASE, "learned_model.json")
CSV_PATH = os.path.join(BASE, "btc_15m_last_year.csv")
ET = ZoneInfo("America/New_York")
BOT_NAME = "The Prophet"
BOT_TAGLINE = "Earning the name, one graded call at a time"
_FILE_CACHE = {}


def _load_json_cached(path):
    """json.load with in-process cache keyed by (mtime_ns, size).

    Returns a deep copy so callers may mutate. Raises like open/json.load
    on missing/corrupt file (callers already handle that)."""
    st = os.stat(path)
    key = (path, st.st_mtime_ns, st.st_size)
    if key not in _FILE_CACHE:
        with open(path) as f:
            _FILE_CACHE.clear()
            _FILE_CACHE[key] = json.load(f)
    return copy.deepcopy(_FILE_CACHE[key])


def bot_version():
    """Prophet version, increments each 4-market rebuild cycle."""
    try:
        return _load_json_cached(os.path.join(
            BASE, "prophet_version.json")).get("version", "1.4.0")
    except Exception:
        return "1.4.0"
PAPER_JOURNAL_DB_PATH = os.path.join(BASE, "paper_journal.db")

KALSHI = "https://api.elections.kalshi.com/trade-api/v2/markets"
SERIES = {
    "KXBTC15M": {"asset": "Bitcoin", "default_sigma15": 0.00258},
}
EDGE_MIN = 0.05          # 5c edge after fee for a normal buy signal
SETUP_EDGE_MIN = 0.02    # opening mean-reversion setup
MAX_ASK = 0.75
MAX_SPREAD = 0.04
def _env_float(name, default):
    try:
        v = float(os.environ.get(name, default))
        return v if v == v and abs(v) != float("inf") else float(default)
    except (TypeError, ValueError):
        return float(default)


# $5 book is the standing paper size (retired $2 scalp sizing removed
# 2026-12-20). Scalp exits retired: default 0 disables the scalp branch.
TRADE_SIZE_USD = _env_float("TRADE_SIZE_USD", "5")
SCALP_TARGET_PCT = _env_float("SCALP_TARGET_PCT", "0")


def _retry_after_s(exc, attempt):
    try:
        return min(max(float(exc.headers.get("Retry-After")), 0.0), 2.0)
    except Exception:
        return 0.3 * (2 ** attempt)


def get_json(url, timeout=8):
    """GET JSON; on HTTP 429 only, back off (Retry-After capped 2s) and
    retry up to twice. Other errors propagate exactly as before."""
    for attempt in range(3):
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 2:
                raise
            time.sleep(_retry_after_s(e, attempt))


def norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def taker_fee(p):
    return 0.07 * p * (1.0 - p)


# KXBTC15M fee_type is "quadratic" (fee_multiplier 1, verified via Kalshi
# series API 2026-12-20): takers pay 0.07*P*(1-P), makers pay NOTHING.
# The 0.0175 maker rate only applies to "quadratic_with_maker_fees" series.
# Override with MAKER_FEE_RATE if Kalshi ever changes this series.
MAKER_FEE_RATE = _env_float("MAKER_FEE_RATE", "0")


def maker_fee(p):
    return MAKER_FEE_RATE * p * (1.0 - p)


def calibration_param_hash():
    """Hash of approved parameter set (pin identity). Recomputed fresh
    from disk (no cache) so before/after comparison detects mutation."""
    try:
        pin = json.load(open(CALIBRATION_PIN_PATH))
        canon = json.dumps({"model_version": pin.get("model_version"),
                            "pinned_effective_s": pin.get("pinned_effective_s"),
                            "source_sha256": pin.get("source_sha256")},
                           sort_keys=True, separators=(",", ":"))
        h = hashlib.sha256(canon.encode()).hexdigest()
        return {"hash": h, "expected": pin.get("approved_parameter_set_hash"),
                "verified": h == pin.get("approved_parameter_set_hash")}
    except Exception as e:
        return {"hash": None, "expected": None, "verified": False, "error": str(e)}


def load_calibration():
    """Shrinkage from calibration.py (stated confidence vs actual outcomes).

    calibrated_fair = 0.5 + shrink * (fair - 0.5). Safe fallback shrink=1.0
    (no change) when params are missing; calibration.py itself blends the
    fitted shrink toward 1.0 while the graded sample is small.
    """
    # PINNED calibration (the owner approval 2026-12-20): live shrink comes ONLY
    # from calibration_pin.json (v1.4.1 snapshot effective_s). Report/shadow
    # params supply evidence stats (n/brier/ece) but can never move live
    # probabilities. Param changes require rebuild/approval gate.
    try:
        params = _load_json_cached(CALIBRATION_PARAMS_PATH)
    except Exception:
        params = {}
    try:
        shadow = _load_json_cached(CALIBRATION_SHADOW_PATH)
        if shadow.get("n_distinct_windows") is not None:
            params = shadow
    except Exception:
        pass
    # Fail-safe (2026-12-20): verify hash BEFORE applying pinned shrink.
    # Missing/corrupt/malformed pin or hash mismatch must NEVER fall back
    # to shadow effective_s; use neutral shrink=1.0 and flag loudly.
    _hash_check = calibration_param_hash()
    pin_status = "VERIFIED"
    integrity_incident = None
    try:
        pin = _load_json_cached(CALIBRATION_PIN_PATH)
        shrink = float(pin["pinned_effective_s"])
        if not _hash_check.get("verified"):
            raise ValueError("calibration pin hash verification failed")
        pinned = True
    except Exception as e:
        shrink = 1.0
        pinned = False
        pin = {}
        pin_status = "FAILED_SAFE_NEUTRAL"
        integrity_incident = (
            "SYSTEM INTEGRITY INCIDENT: calibration pin unavailable or "
            f"unverified ({type(e).__name__}: {e}); neutral shrink=1.0 "
            "applied, shadow params NOT used. Predictions are not "
            "v1.4.1-pinned until the pin is restored and verified.")
    try:
        return {"shrink": min(max(shrink, 0.5), 1.1),
                "pinned": pinned,
                "pin_status": pin_status,
                "integrity_incident": integrity_incident,
                "pinned_effective_s": shrink if pinned else None,
                "pin_model_version": pin.get("model_version"),
                "approved_parameter_set_hash": calibration_param_hash()["hash"],
                "param_hash_verified": calibration_param_hash()["verified"],
                "params_effective_s_shadow": params.get("effective_s"),
                "n": params.get("n"),
                "n_distinct_windows": params.get("n_distinct_windows"), "brier": (params.get("combined") or {}).get("brier", params.get("brier")),
                "ece": (params.get("combined") or {}).get("ece", params.get("ece")),
                "updated_at": params.get("updated_at")}
    except Exception:
        return {"shrink": 1.0, "pinned": False,
                "pin_status": "FAILED_SAFE_NEUTRAL",
                "integrity_incident": "SYSTEM INTEGRITY INCIDENT: "
                "calibration load failed; neutral shrink=1.0 applied.",
                "n": 0, "n_distinct_windows": 0, "brier": None, "ece": None, "updated_at": None}


def load_learned_model():
    """Learned adjustments from btc_1m_training.py, only if it beat the
    hand-built baseline out-of-sample (integrate flag set by training)."""
    # Freeze gate (2026-12-20): the integrate flag alone can never move
    # live probabilities. Explicit the owner approval marker required; while
    # v1.4.1 is frozen the learned model is ignored entirely.
    try:
        model = _load_json_cached(LEARNED_MODEL_PATH)
        if (model.get("integrate") and model.get("owner_approved") is True
                and model.get("tempering")):
            return model
    except Exception:
        pass
    return None


_SESSION_STATS = None
def load_session_context(now_et=None):
    """Time-of-day/day-of-week/session context (weak prior, capped).

    Walk-forward backtest (session_backtest_report.md): direction nudge
    improved OOS Brier only marginally/within noise, so it is applied at
    half strength, capped +/-0.75 probability points. Session expected
    volatility is the validated piece (r=0.176 OOS). Never overrides
    distance/flow/price. Returns None on any failure.
    """
    global _SESSION_STATS
    try:
        import session_feature as sf
        if _SESSION_STATS is None:
            _SESSION_STATS = sf.load_session_stats()
        ctx = sf.session_context(now_et or datetime.now(ET), stats=_SESSION_STATS)
        ctx = dict(ctx)
        raw = float(ctx.get("direction_nudge_points") or 0.0)
        ctx["direction_nudge_applied_points"] = round(max(-0.75, min(0.75, raw)), 3)
        ctx["direction_nudge_applied_cap_points"] = 0.75
        ctx["backtest_verdict"] = ("half-strength weak prior; OOS Brier 0.249968 vs "
            "0.249994 baseline (26,400 candles, within noise); session vol "
            "prediction validated r=0.176")
        ctx["liquidity_expectation"] = (
            "lower (weekend/overnight)" if ctx.get("expected_vol_ratio", 1) < 0.8
            else "higher (active session)" if ctx.get("expected_vol_ratio", 1) > 1.2
            else "typical")
        return ctx
    except Exception:
        return None


def ev_per_contract(p_win, cost, fee=None):
    """EV per contract: p(1-c) - (1-p)c - f."""
    f = taker_fee(cost) if fee is None else fee
    return p_win * (1.0 - cost) - (1.0 - p_win) * cost - f


def maker_guidance(fair, bid, ask, minutes_left, safety_margin=0.05):
    """Maker (resting limit) vs taker pricing for one side.

    Max taker price keeps ~5c safety margin after taker fee. Suggested
    maker limit rests at/inside the bid (never crossing the ask), capped
    by the same margin after maker fee (zero on KXBTC15M). Resting makes
    sense when the ask is above max taker price or the spread is wide and
    there is time to fill; the cost is fill risk / adverse selection.
    """
    if not ask:
        return None
    max_taker = fair - taker_fee(ask) - safety_margin
    max_maker = fair - maker_fee(ask) - safety_margin
    inside = (bid + 0.01) if bid else (ask - 0.01)
    limit = min(max_maker, inside, ask - 0.01) if ask > 0.01 else ask
    limit = max(0.01, math.floor(limit * 100 + 1e-6) / 100.0)
    rest = bool(minutes_left >= 3.0 and (ask > max_taker or (ask - (bid or ask)) >= 0.02))
    return {
        "taker_ask_cents": round(ask * 100, 1),
        "max_taker_price_cents": round(max_taker * 100, 1),
        "suggested_maker_limit_cents": round(limit * 100, 1),
        "maker_fee_cents_per_contract": round(maker_fee(limit) * 100, 2),
        "taker_fee_cents_per_contract": round(taker_fee(ask) * 100, 2),
        "fee_savings_cents_per_contract": round((taker_fee(ask) - maker_fee(limit)) * 100, 2),
        "price_improvement_cents": round((ask - limit) * 100, 1),
        "ev_at_ask_cents": round(ev_per_contract(fair, ask) * 100, 2),
        "ev_at_max_entry_cents": round(ev_per_contract(fair, max(0.01, max_taker)) * 100, 2),
        "safety_margin_cents": round(safety_margin * 100, 1),
        "entry_verdict": ("CONSIDER (EV positive after safety margin)"
                          if ask <= max_taker else
                          "NO TRADE at ask (EV does not clear safety margin)"),
        "rest_limit_makes_sense": rest,
        "note": ("rest a limit; you may not fill, and fills often come when "
                 "price moves against you (adverse selection)") if rest else
                "ask is within max taker price or too little time; taking is fine",
    }


def kalshi_market(series):
    data = get_json(f"{KALSHI}?series_ticker={series}&status=open&limit=10")
    now = datetime.now(timezone.utc)
    candidates = []
    for m in data.get("markets", []):
        close = datetime.fromisoformat(m["close_time"].replace("Z", "+00:00"))
        if close > now:
            candidates.append((close, m))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    close, m = candidates[0]
    minutes_left = (close - now).total_seconds() / 60.0
    return {
        "series": series,
        # >15m left means this is the NEXT window, never label current.
        "window_phase": "current" if minutes_left <= 15.0 else "next",
        "is_current_window": minutes_left <= 15.0,
        "ticker": m.get("ticker"),
        "target": float(m["floor_strike"]) if m.get("floor_strike") else None,
        "yes_bid": float(m.get("yes_bid_dollars") or 0),
        "yes_ask": float(m.get("yes_ask_dollars") or 0),
        "no_bid": float(m.get("no_bid_dollars") or 0),
        "no_ask": float(m.get("no_ask_dollars") or 0),
        "close_time": close,
        "minutes_left": minutes_left,
    }


def coinbase_candles(product, hours=26, granularity=900):
    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=hours)
    url = (
        f"https://api.exchange.coinbase.com/products/{product}/candles?granularity={granularity}"
        f"&start={start.strftime('%Y-%m-%dT%H:%M:%SZ')}&end={end.strftime('%Y-%m-%dT%H:%M:%SZ')}"
    )
    raw = get_json(url)
    rows = [
        {"ts": int(c[0]), "low": float(c[1]), "high": float(c[2]),
         "open": float(c[3]), "close": float(c[4]), "volume": float(c[5])}
        for c in raw
    ]
    return sorted(rows, key=lambda r: r["ts"])


def _candles_15m_cached(now_ts=None):
    """26h of 15m candles, file-cached within the current 15m bucket.

    Equivalence: btc_context only uses *completed* candles
    (ts + 900 <= now); that set is identical for every instant inside one
    bucket, and the 26h window keeps >=2h margin beyond the 96 completed
    candles (24h) actually consumed. The forming candle in a cached copy
    is stale but is filtered out downstream, never used. A cache from a
    previous bucket is never served (no stale-as-fresh); fetch errors
    propagate exactly as an uncached fetch. Returns (rows, cache_info).
    """
    now_ts = time.time() if now_ts is None else now_ts
    bucket = int(now_ts // 900)
    if not _NO_CACHE:
        try:
            with open(CANDLES_15M_CACHE_PATH) as f:
                cached = json.load(f)
            if cached.get("bucket") == bucket and cached.get("rows"):
                return cached["rows"], {
                    "hit": True, "bucket_start_ts": bucket * 900,
                    "fetched_at_ts": cached.get("fetched_at_ts"),
                    "age_s": round(max(0.0, now_ts - float(cached["fetched_at_ts"])), 1),
                    "note": "completed-candle set identical within bucket; "
                            "forming candle excluded downstream"}
        except Exception:
            pass
    rows = coinbase_candles("BTC-USD")
    fetched_at = now_ts  # fetch-start ts; age never negative
    if not _NO_CACHE and not _NO_WRITE:
        try:
            tmp = CANDLES_15M_CACHE_PATH + ".tmp"
            with open(tmp, "w") as f:
                # Bucket of fetch *start*: if the fetch crossed a boundary
                # the copy is simply never reused in the next bucket.
                json.dump({"bucket": bucket,
                           "fetched_at_ts": fetched_at, "rows": rows}, f)
            os.replace(tmp, CANDLES_15M_CACHE_PATH)
        except Exception:
            pass  # cache is an optimization, not a requirement
    return rows, {"hit": False, "bucket_start_ts": bucket * 900,
                  "fetched_at_ts": fetched_at, "age_s": 0.0}


def _ema_series(values, period):
    if not values:
        return []
    k = 2.0 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def compute_indicators(candles_1m, spot):
    """EMA 9/21/50, VWAP, RSI 14, ATR 14, MACD from 1-minute candles.

    Prices are scaled so the last candle close matches the live spot price.
    """
    if len(candles_1m) < 55:
        return None, None, 0.0, [], "neutral", "weak"
    scale = spot / candles_1m[-1]["close"] if candles_1m[-1]["close"] else 1.0
    closes = [c["close"] * scale for c in candles_1m]
    ema9 = _ema_series(closes, 9)[-1]
    ema21 = _ema_series(closes, 21)[-1]
    ema50 = _ema_series(closes, 50)[-1]
    macd = _ema_series(closes, 12)[-1] - _ema_series(closes, 26)[-1]

    # RSI 14 (Wilder-style smoothing over the available window)
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0.0)); losses.append(max(-d, 0.0))
    avg_gain = statistics.mean(gains[-14:]) if gains else 0.0
    avg_loss = statistics.mean(losses[-14:]) if losses else 0.0
    rsi = 100.0 if avg_loss == 0 else 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)

    trs = []
    for i in range(1, len(candles_1m)):
        h = candles_1m[i]["high"] * scale; l = candles_1m[i]["low"] * scale
        pc = closes[i - 1]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    atr = statistics.mean(trs[-14:]) if trs else 0.0

    window = candles_1m[-240:]
    pv = sum(((c["high"] + c["low"] + c["close"]) / 3.0) * scale * c["volume"] for c in window)
    vol = sum(c["volume"] for c in window)
    vwap = pv / vol if vol else closes[-1]

    last = candles_1m[-1]
    last_1m = {
        "open_1m": round(last["open"] * scale, 2),
        "high_1m": round(last["high"] * scale, 2),
        "low_1m": round(last["low"] * scale, 2),
        "close_1m": round(last["close"] * scale, 2),
        "volume": round(last["volume"], 4),
    }
    # Coinbase chart levels (context feed only; Kalshi settles on CF
    # Benchmarks BRTI, not Coinbase): recent swing support/resistance.
    def _swing(rows):
        if not rows:
            return None, None
        return (round(min(c["low"] for c in rows) * scale, 2),
                round(max(c["high"] for c in rows) * scale, 2))
    sup_60, res_60 = _swing(candles_1m[-60:])
    sup_240, res_240 = _swing(candles_1m[-240:])
    indicators = {
        "ema_9": round(ema9, 2), "ema_21": round(ema21, 2), "ema_50": round(ema50, 2),
        "vwap": round(vwap, 2), "rsi_14": round(rsi, 1),
        "atr_14": round(atr, 2), "macd": round(macd, 2),
        "coinbase_chart": {
            "source": "Coinbase BTC-USD 1m candles (chart/context; settlement is CF Benchmarks BRTI)",
            "support_60m": sup_60, "resistance_60m": res_60,
            "support_240m": sup_240, "resistance_240m": res_240,
            "price_vs_vwap_pct": round((spot - vwap) / vwap * 100, 3) if vwap else None,
            "ema_stack": ("bullish" if ema9 > ema21 > ema50 else
                          "bearish" if ema9 < ema21 < ema50 else "mixed"),
        },
    }

    score = 0.0
    reasons = []
    if ema9 > ema21 > ema50:
        score += 1.5; reasons.append("EMA 9>21>50 bullish stack")
    elif ema9 < ema21 < ema50:
        score -= 1.5; reasons.append("EMA 9<21<50 bearish stack")
    if spot > vwap:
        score += 1.0; reasons.append("price above VWAP")
    elif spot < vwap:
        score -= 1.0; reasons.append("price below VWAP")
    if macd > 0:
        score += 0.5; reasons.append("MACD positive")
    elif macd < 0:
        score -= 0.5; reasons.append("MACD negative")
    if 55 <= rsi <= 70:
        score += 0.5; reasons.append(f"RSI {rsi:.0f} bullish momentum")
    elif rsi > 75:
        score -= 1.0; reasons.append(f"RSI {rsi:.0f} overbought, mean-reversion risk")
    elif 30 <= rsi <= 45:
        score -= 0.5; reasons.append(f"RSI {rsi:.0f} bearish momentum")
    elif rsi < 25:
        score += 1.0; reasons.append(f"RSI {rsi:.0f} oversold, bounce risk")

    # Each score point is worth about 1 probability point, capped at 3.
    adj = max(-0.03, min(0.03, score * 0.01))
    trend = "bullish" if score >= 1.5 else "bearish" if score <= -1.5 else "neutral"
    if abs(score) >= 3 and (rsi >= 60 or rsi <= 40):
        momentum = "strong"
    elif abs(score) >= 1.5:
        momentum = "moderate"
    else:
        momentum = "weak"
    return last_1m, indicators, adj, reasons, trend, momentum


def realized_sigma15(candles):
    rets = [(c["close"] - c["open"]) / c["open"] for c in candles if c["open"]]
    if len(rets) < 12:
        return None
    return statistics.pstdev(rets)


def btc_context():
    _t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=3) as ex:
        f_spot = ex.submit(get_json, "https://api.exchange.coinbase.com/products/BTC-USD/ticker")
        f_candles = ex.submit(_candles_15m_cached)
        f_1m = ex.submit(coinbase_candles, "BTC-USD", 5, 60)
        _ticker = f_spot.result()
        spot = float(_ticker["price"])
        _spot_ts = None
        try:
            _spot_ts = datetime.fromisoformat(
                str(_ticker.get("time")).replace("Z", "+00:00")).timestamp()
        except Exception:
            _spot_ts = None
        candles, candles_cache = f_candles.result()
        candles_1m = f_1m.result()
    _fetch_ms = round((time.perf_counter() - _t0) * 1000)
    now_ts = datetime.now(timezone.utc).timestamp()
    completed = [c for c in candles if c["ts"] + 900 <= now_ts]
    recent_sigma = realized_sigma15(completed[-96:]) if completed else None
    hist_sigma = SERIES["KXBTC15M"]["default_sigma15"]
    if os.path.exists(CSV_PATH):
        try:
            stamp = {"mtime": os.path.getmtime(CSV_PATH), "size": os.path.getsize(CSV_PATH)}
            cached = None
            if os.path.exists(SIGMA_CACHE_PATH):
                with open(SIGMA_CACHE_PATH) as f:
                    cached = json.load(f)
            if cached and cached.get("stamp") == stamp:
                hist_sigma = cached["hist_sigma"]
            else:
                with open(CSV_PATH) as f:
                    rets = []
                    for r in csv.DictReader(f):
                        o, c = float(r["open"]), float(r["close"])
                        rets.append((c - o) / o)
                if len(rets) > 1000:
                    hist_sigma = statistics.pstdev(rets)
                    if not _NO_WRITE:
                        with open(SIGMA_CACHE_PATH, "w") as f:
                            json.dump({"stamp": stamp, "hist_sigma": hist_sigma}, f)
        except Exception:
            pass
    sigma = hist_sigma if recent_sigma is None else 0.5 * hist_sigma + 0.5 * recent_sigma
    sigma = min(max(sigma, 0.0008), 0.006)

    adj = 0.0
    reasons = []
    if len(completed) >= 4:
        prior = completed[-1]
        prior_ret = (prior["close"] - prior["open"]) / prior["open"]
        hour_ret = (completed[-1]["close"] - completed[-4]["open"]) / completed[-4]["open"]
        streak_up = all(c["close"] >= c["open"] for c in completed[-3:])
        streak_down = all(c["close"] < c["open"] for c in completed[-3:])
        if prior_ret >= 0.005:
            adj -= 0.04; reasons.append(f"prior candle +{prior_ret*100:.2f}% (last year: next Up 44.0%)")
        elif prior_ret <= -0.005:
            adj += 0.04; reasons.append(f"prior candle {prior_ret*100:.2f}% (last year: next Up 55.2%)")
        if hour_ret >= 0.005:
            adj -= 0.03; reasons.append(f"prior 1h +{hour_ret*100:.2f}% (last year: next Up 45.1%)")
        elif hour_ret <= -0.005:
            adj += 0.03; reasons.append(f"prior 1h {hour_ret*100:.2f}% (last year: next Up 53.5%)")
        if streak_up:
            adj -= 0.02; reasons.append("3 straight up candles (last year: next Up 45.5%)")
        elif streak_down:
            adj += 0.02; reasons.append("3 straight down candles (last year: next Up 53.5%)")
    adj = max(-0.06, min(0.06, adj))
    last_1m, indicators, ind_adj, ind_reasons, trend, momentum = compute_indicators(candles_1m, spot)
    # Regime filter: recent realized vol vs last-year distribution
    # (15m sigma ~0.258%, median abs move 0.097%, p90 0.355%).
    vol_ratio = (recent_sigma / hist_sigma) if (recent_sigma and hist_sigma) else 1.0
    last_abs_move = 0.0
    if completed:
        c = completed[-1]
        last_abs_move = abs(c["close"] - c["open"]) / c["open"] if c["open"] else 0.0
    if vol_ratio >= 2.0 or last_abs_move >= 0.00355:
        regime_label, tempering = "spike", 0.55
    elif vol_ratio >= 1.4:
        regime_label, tempering = "volatile", 0.65
    elif trend != "neutral" and momentum in ("moderate", "strong") and vol_ratio >= 0.9:
        regime_label, tempering = "trending", 0.80
    elif vol_ratio <= 0.7:
        regime_label, tempering = "quiet", 0.85
    else:
        regime_label, tempering = "normal", 0.75
    market_regime = ("trending" if regime_label == "trending" else
                     "choppy" if regime_label in ("spike", "volatile") else
                     "ranging")
    regime = {
        "label": regime_label,
        "market_regime": market_regime,
        "vol_ratio_recent_vs_hist": round(vol_ratio, 2),
        "recent_sigma15_pct": round(recent_sigma * 100, 3) if recent_sigma else None,
        "hist_sigma15_pct": round(hist_sigma * 100, 3),
        "last_candle_abs_move_pct": round(last_abs_move * 100, 3),
        "tempering": tempering,
        "note": ("high-vol/spike: probabilities pulled harder toward 50%, "
                 "distance means less" if regime_label in ("spike", "volatile") else
                 "quiet tape: distance from target is more reliable" if regime_label == "quiet" else
                 "trending tape: momentum adjustments carry more weight" if regime_label == "trending" else
                 "normal volatility regime"),
    }
    # Regime v2 metrics (descriptive tape label; does not affect fair_up
    # beyond the existing tempering above). Lazy import + fallback so the
    # bot still runs standalone without market_regime.py.
    regime_metrics = None
    try:
        if BASE not in sys.path:
            sys.path.insert(0, BASE)
        import market_regime as _mr
        regime_metrics = _mr.compute_regime_metrics(
            candles_1m, vol_ratio=vol_ratio,
            last_candle_abs_move_pct=last_abs_move * 100,
            trend=trend,
            ema_stack=((indicators or {}).get("coinbase_chart") or {}).get("ema_stack"))
    except Exception:
        regime_metrics = None
    live = {"last_1m": last_1m, "indicators": indicators, "trend": trend,
            "momentum": momentum, "history_adj": adj, "indicator_adj": ind_adj,
            "regime": regime, "regime_metrics": regime_metrics,
            "coinbase_spot": round(spot, 2),
            "_fetch_ms": _fetch_ms, "_candles_15m_cache": candles_cache,
            "_spot_fetched_at_ts": time.time(),
            "spot_age_s": (round(time.time() - _spot_ts, 1)
                           if _spot_ts else None),
            "spot_stale": bool(_spot_ts and time.time() - _spot_ts > 90)}
    total_adj = max(-0.07, min(0.07, adj + ind_adj))
    return spot, sigma, total_adj, reasons + ind_reasons, live



def position_size(price, trade_size_usd=None):
    """Contracts to buy so total cost incl. taker fee stays within budget."""
    budget = TRADE_SIZE_USD if trade_size_usd is None else trade_size_usd
    try:
        budget = float(budget)
    except (TypeError, ValueError):
        budget = 0.0
    per_contract = price + taker_fee(price) if price and price > 0 else 0.0
    # Never exceed budget: zero/negative budget or unaffordable contract
    # yields 0 contracts (previously max(1, ...) could overspend).
    contracts = int(budget // per_contract) if per_contract > 0 and budget > 0 else 0
    cost = round(contracts * per_contract, 2)
    return {
        "trade_size_usd": budget,
        "contracts": contracts,
        "est_cost_usd": cost,
        "max_loss_usd": cost,
        "payout_if_win_usd": float(contracts),
        "profit_if_win_usd": round(contracts - cost, 2),
    }


def send_alert_disabled(signal):
    """Disabled in the public Streamlit build: paper dashboard, no alerts."""
    return False


def _imbalance(buy, sell):
    total = buy + sell
    return (buy - sell) / total if total > 0 else 0.0


def _spot_trades_coinbase(since):
    out = []
    for t in get_json("https://api.exchange.coinbase.com/products/BTC-USD/trades?limit=500", timeout=3):
        ts = datetime.fromisoformat(t["time"].replace("Z", "+00:00")).timestamp()
        if ts >= since:
            # Coinbase "side" is the maker side: side=sell means taker bought.
            out.append((ts, float(t["size"]), t["side"] == "sell", "coinbase"))
    return out


def _spot_trades_kraken(since):
    data = get_json("https://api.kraken.com/0/public/Trades?pair=XBTUSD", timeout=3)
    rows = next(iter(data.get("result", {}).values()), [])
    return [(float(r[2]), float(r[1]), r[3] == "b", "kraken")
            for r in rows if float(r[2]) >= since]


def _spot_trades_bitstamp(since):
    data = get_json("https://www.bitstamp.net/api/v2/transactions/btcusd/?time=hour", timeout=3)
    return [(float(t["date"]), float(t["amount"]), t["type"] == "0", "bitstamp")
            for t in data if float(t["date"]) >= since]


def _spot_trades_gemini(since):
    data = get_json("https://api.gemini.com/v1/trades/btcusd?limit_trades=500", timeout=3)
    return [(t["timestampms"] / 1000.0, float(t["amount"]), t["type"] == "buy", "gemini")
            for t in data if t["timestampms"] / 1000.0 >= since]


def _spot_trades_binance_us(since):
    data = get_json("https://api.binance.us/api/v3/aggTrades?symbol=BTCUSD&limit=1000", timeout=3)
    # m=True means buyer was maker, so the taker sold.
    return [(t["T"] / 1000.0, float(t["q"]), not t["m"], "binance_us")
            for t in data if t["T"] / 1000.0 >= since]


def aggregated_spot_flow(window_minutes=5):
    """aggr.trade-style aggregated tape: buy/sell volume across exchanges."""
    now = datetime.now(timezone.utc).timestamp()
    since = now - window_minutes * 60
    fetchers = [_spot_trades_coinbase, _spot_trades_kraken, _spot_trades_bitstamp,
                _spot_trades_gemini, _spot_trades_binance_us]
    trades, exchanges = [], []
    venue_errors = []
    venue_fetch_ms = {}
    def _timed_fetch(f):
        _t = time.perf_counter()
        try:
            return f(since)
        finally:
            venue_fetch_ms[f.__name__.replace("_spot_trades_", "")] = \
                round((time.perf_counter() - _t) * 1000)
    _t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=len(fetchers)) as ex:
        # Deterministic order: results consumed in fetcher order,
        # regardless of completion order (as before).
        for f, fut in [(f, ex.submit(_timed_fetch, f)) for f in fetchers]:
            try:
                rows = fut.result()
                if rows:
                    trades.extend(rows)
                    exchanges.append(rows[0][3])
            except Exception as e:
                venue_errors.append(f"{f.__name__}: {type(e).__name__}")
                continue
    _fetch_ms = round((time.perf_counter() - _t0) * 1000)
    def stats(rows):
        vbuy = sum(v for _, v, is_buy, _ in rows if is_buy)
        vsell = sum(v for _, v, is_buy, _ in rows if not is_buy)
        return vbuy, vsell
    vbuy, vsell = stats(trades)
    vbuy_1m, vsell_1m = stats([t for t in trades if t[0] >= now - 60])
    # Equal-weight each exchange's imbalance: REST trade limits truncate
    # busy exchanges (Coinbase returns only seconds of trades), so raw
    # summed volume would let one venue dominate the read.
    per_exchange = {}
    weighted, weight_total = 0.0, 0.0
    for ex_name in exchanges:
        eb, es = stats([t for t in trades if t[3] == ex_name])
        imb = _imbalance(eb, es)
        per_exchange[ex_name] = round(imb, 3)
        # sqrt-volume weighting: busier venues count more, but one large
        # print or a truncated feed cannot dominate the whole read.
        w = math.sqrt(eb + es)
        weighted += imb * w
        weight_total += w
    spot_imbalance = (weighted / weight_total) if weight_total else 0.0
    largest = max(trades, key=lambda t: t[1], default=None)
    return {
        "window_minutes": window_minutes,
        "exchanges": sorted(exchanges),
        "buy_volume_btc": round(vbuy, 4),
        "sell_volume_btc": round(vsell, 4),
        "delta_btc": round(vbuy - vsell, 4),
        "imbalance": round(spot_imbalance, 3),
        "per_exchange_imbalance": per_exchange,
        "buy_trades": sum(1 for t in trades if t[2]),
        "sell_trades": sum(1 for t in trades if not t[2]),
        "imbalance_1m": round(_imbalance(vbuy_1m, vsell_1m), 3),
        "largest_trade_btc": round(largest[1], 4) if largest else None,
        "largest_trade_side": ("buy" if largest[2] else "sell") if largest else None,
        "largest_trade_exchange": largest[3] if largest else None,
        # Freshness (additive): age of each venue's newest print in the
        # window, so a silent/stale venue never masquerades as fresh.
        "per_exchange_last_trade_age_s": {
            name: round(time.time() - max(t[0] for t in trades if t[3] == name), 1)
            for name in exchanges},
        "venue_errors": venue_errors,
        "venue_fetch_ms": venue_fetch_ms,
        "fetched_at_ts": round(now, 3),
        "fetch_ms": _fetch_ms,
    }


def kalshi_flow(market):
    """Kalshi order-book depth imbalance + recent taker buy/sell flow."""
    ticker = market["ticker"]
    def book():
        data = get_json(f"{KALSHI}/{ticker}/orderbook?depth=10", timeout=3)
        ob = data.get("orderbook_fp") or data.get("orderbook") or {}
        yes = ob.get("yes_dollars") or ob.get("yes") or []
        no = ob.get("no_dollars") or ob.get("no") or []
        yes_depth = sum(float(level[1]) for level in yes[-5:])
        no_depth = sum(float(level[1]) for level in no[-5:])
        return yes_depth, no_depth
    def trades():
        data = get_json(f"{KALSHI}/trades?ticker={ticker}&limit=200", timeout=3)
        yes_vol = sum(float(t.get("count_fp") or t.get("count") or 0)
                      for t in data.get("trades", []) if t.get("taker_side") == "yes")
        no_vol = sum(float(t.get("count_fp") or t.get("count") or 0)
                     for t in data.get("trades", []) if t.get("taker_side") == "no")
        return yes_vol, no_vol
    result = {}
    with ThreadPoolExecutor(max_workers=2) as ex:
        fut_book, fut_trades = ex.submit(book), ex.submit(trades)
        try:
            yes_depth, no_depth = fut_book.result()
            result["book_imbalance"] = round(_imbalance(yes_depth, no_depth), 3)
            result["yes_bid_depth"] = round(yes_depth)
            result["no_bid_depth"] = round(no_depth)
        except Exception:
            result["book_imbalance"] = None
        try:
            yes_vol, no_vol = fut_trades.result()
            result["trade_imbalance"] = round(_imbalance(yes_vol, no_vol), 3)
            result["yes_taker_volume"] = round(yes_vol)
            result["no_taker_volume"] = round(no_vol)
        except Exception:
            result["trade_imbalance"] = None
    return result


def order_flow(market, spot_future=None):
    """Combined buyers-vs-sellers read: aggregated spot tape + Kalshi flow.

    Score is -1..+1; positive means buyers (Up pressure) in control.
    `spot_future` lets main() start the tape (which needs no ticker)
    before the Kalshi market returns; combine math is unchanged.
    """
    with ThreadPoolExecutor(max_workers=2) as ex:
        fut_spot = spot_future or ex.submit(aggregated_spot_flow)
        fut_kalshi = ex.submit(kalshi_flow, market)
        try:
            spot = fut_spot.result()
        except Exception:
            spot = None
        try:
            kalshi = fut_kalshi.result()
        except Exception:
            kalshi = {}
    parts = []
    if spot:
        parts.append((spot["imbalance"], 0.45))
    if kalshi.get("trade_imbalance") is not None:
        parts.append((kalshi["trade_imbalance"], 0.30))
    if kalshi.get("book_imbalance") is not None:
        parts.append((kalshi["book_imbalance"], 0.25))
    score = (sum(v * w for v, w in parts) / sum(w for _, w in parts)) if parts else 0.0
    label = ("buyers in control" if score > 0.15 else
             "sellers in control" if score < -0.15 else "balanced buyers/sellers")
    return {"score": round(score, 3), "label": label,
            "aggregated_spot": spot, "kalshi": kalshi}


# High-confidence opportunity criteria (dashboard + calls): ALL must pass.
# Deliberately strict: most windows should show "no high-confidence
# opportunity". Tune only with calibration/backtest evidence.
HC_MIN_CONFIDENCE = 0.65
HC_MIN_EDGE = 0.05          # after taker fee, at the ask
HC_MAX_FLIP_RISK = 0.35
HC_MAX_SPREAD = 0.04
HC_MIN_BOOK_DEPTH = 1000    # contracts across top Yes+No bid levels
HC_MIN_MINUTES_LEFT = 2.0
HC_MAX_MINUTES_LEFT = 13.5


def high_confidence_assessment(fair_up, market, flow, regime):
    """YES/NO high-confidence flag with plain-English pass/fail reasons."""
    side = "UP" if fair_up >= 0.5 else "DOWN"
    fair = fair_up if side == "UP" else 1.0 - fair_up
    ask = market["yes_ask"] if side == "UP" else market["no_ask"]
    bid = market["yes_bid"] if side == "UP" else market["no_bid"]
    spread = (ask - bid) if (ask and bid) else None
    edge = (fair - ask - taker_fee(ask)) if ask else None
    flip = 1.0 - fair
    kalshi_flow = (flow or {}).get("kalshi") or {}
    depth = (kalshi_flow.get("yes_bid_depth") or 0) + (kalshi_flow.get("no_bid_depth") or 0)
    flow_score = (flow or {}).get("score", 0.0)
    side_flow = flow_score if side == "UP" else -flow_score
    tau = market["minutes_left"]
    checks = [
        ("confidence >= 65%", fair >= HC_MIN_CONFIDENCE, f"{fair*100:.1f}%"),
        ("edge after fees >= 5c at ask", edge is not None and edge >= HC_MIN_EDGE,
         f"{edge*100:.1f}c" if edge is not None else "no ask"),
        ("flip risk <= 35%", flip <= HC_MAX_FLIP_RISK, f"{flip*100:.1f}%"),
        ("spread <= 4c", spread is not None and spread <= HC_MAX_SPREAD,
         f"{spread*100:.1f}c" if spread is not None else "unknown"),
        ("book depth >= 1000 contracts", depth >= HC_MIN_BOOK_DEPTH, f"{depth:.0f}"),
        ("2-13.5 minutes left", HC_MIN_MINUTES_LEFT <= tau <= HC_MAX_MINUTES_LEFT, f"{tau:.1f} min"),
        ("flow not strongly opposing", side_flow > -0.15, f"side flow {side_flow:+.2f}"),
        ("not a volatility spike regime", (regime or {}).get("label") != "spike",
         (regime or {}).get("label", "normal")),
    ]
    passed = all(ok for _, ok, _ in checks)
    failed = [name for name, ok, _ in checks if not ok]
    return {
        "is_high_confidence": passed,
        "side": side,
        "label": (f"HIGH-CONFIDENCE {'YES' if side=='UP' else 'NO'} opportunity"
                  if passed else "No high-confidence opportunity"),
        "confidence_pct": round(fair * 100, 1),
        "edge_cents": round(edge * 100, 1) if edge is not None else None,
        "checks": [{"criterion": n, "passed": bool(ok), "value": v} for n, ok, v in checks],
        "failed_criteria": failed,
        "explanation": (
            f"{side} at {fair*100:.1f}% confidence with {edge*100:.1f}c edge after fees, "
            f"flip risk {flip*100:.1f}%, liquid book. Paper trading only."
            if passed else
            f"Lean {side} ({fair*100:.1f}%), but not high-confidence: "
            + "; ".join(failed) + ". Avoid weak/uncertain signals; paper only."),
    }


def evidence_strength(calibration):
    """Confidence-in-confidence: how much graded evidence backs the model.

    Live graded evidence is tiny early on (single-digit windows), so the
    label stays weak/developing until hundreds of windows are graded.
    Backtest evidence (3,456 OOS windows/minute, 60 days) is reported
    separately and does not prove live edge after fees.
    """
    n = int((calibration or {}).get("n_distinct_windows") or 0)
    score = n / (n + 100.0) if n else 0.0
    label = ("weak" if n < 30 else "developing" if n < 100 else
             "moderate" if n < 500 else "strong")
    return {
        "live_graded_windows": n,
        "evidence_score": round(score, 3),
        "evidence_label": label,
        "backtest_oos_windows_per_minute": 3456,
        "backtest_note": ("60-day walk-forward backtest; learned model did not "
                          "beat baseline overall, baseline kept. Backtest is "
                          "not proof of live edge after fees."),
        "display": f"evidence: {label} (n={n} live graded windows)",
    }



def _clamp(x, lo, hi):
    return max(lo, min(hi, x))


def dynamic_safety_margin(calibration, regime):
    """Dynamic safety margin (probability units), shared by three_jobs
    and price_value: wider when live evidence is weak / regime hostile."""
    ev_strength = evidence_strength(calibration)
    margin = 0.05 + (0.03 if ev_strength["evidence_label"] == "weak" else
                     0.015 if ev_strength["evidence_label"] == "developing" else 0.0)
    if (regime or {}).get("label") in ("spike", "volatile"):
        margin += 0.02
    return margin


def build_prediction(fair_up):
    """Always-directional prediction. A prediction is NOT a trade: the
    final recommendation may still be NO TRADE on price/risk grounds."""
    up_pct = round(_clamp(float(fair_up), 0.0, 1.0) * 100, 1)
    down_pct = round(100.0 - up_pct, 1)
    direction = "UP" if up_pct >= 50.0 else "DOWN"
    other = "DOWN" if direction == "UP" else "UP"
    conf = up_pct if direction == "UP" else down_pct
    other_pct = down_pct if direction == "UP" else up_pct
    return {
        "direction": direction,
        "label": f"{direction} {conf:.1f}%",
        "up_pct": up_pct,
        "down_pct": down_pct,
        "confidence_pct": conf,
        "display": f"{direction} {conf:.1f}% · {other} {other_pct:.1f}%",
    }


def signal_strength(calibration, agreement_score, regime, flow):
    """A-D evidence grade: quality of evidence, NOT probability.

    Exact shared formula (journal/dashboard use the same):
      sample      40 * min(n_live_graded, 500) / 500
      calibration brier None -> 5; else 25*clamp(1-max(0,brier-0.15)/0.10,0,1)
                  minus ECE penalty 5*min(ece/0.20,1) if ece present, floor 0
      agreement   20 * agreement_score (0.5 if none)
      data/regime start 15; spike -8, volatile -4; missing order_flow -4,
                  missing extras -2, missing robinhood -2; floor 0
    Grades: A score>=80 & n>=300 & agreement>=0.65; B score>=60 & n>=100
    & agreement>=0.55; C score>=40 & n>=30; else D. Small live samples
    therefore grade D honestly no matter how confident one call looks.
    """
    calibration = calibration or {}
    n = calibration.get("n_distinct_windows")
    if n is None:
        n = calibration.get("n") or 0
    n = int(n or 0)
    brier = calibration.get("brier")
    ece = calibration.get("ece")
    agreement = 0.5 if agreement_score is None else _clamp(float(agreement_score), 0.0, 1.0)

    sample_pts = 40.0 * min(n, 500) / 500.0
    if brier is None:
        calibration_pts = 5.0
    else:
        calibration_pts = 25.0 * _clamp(1.0 - max(0.0, float(brier) - 0.15) / 0.10, 0.0, 1.0)
        if ece is not None:
            calibration_pts -= 5.0 * min(float(ece) / 0.20, 1.0)
        calibration_pts = max(0.0, calibration_pts)
    agreement_pts = 20.0 * agreement

    flow = flow or {}
    has_order_flow = bool(flow) and bool(
        flow.get("aggregated_spot") or (flow.get("kalshi") or {}))
    has_extras = bool(flow.get("extras"))
    rh = flow.get("robinhood") or {}
    has_robinhood = bool(rh) and rh.get("available") is not False
    regime_label = (regime or {}).get("label")
    data_regime_pts = 15.0
    if regime_label == "spike":
        data_regime_pts -= 8.0
    elif regime_label == "volatile":
        data_regime_pts -= 4.0
    if not has_order_flow:
        data_regime_pts -= 4.0
    if not has_extras:
        data_regime_pts -= 2.0
    if not has_robinhood:
        data_regime_pts -= 2.0
    data_regime_pts = max(0.0, data_regime_pts)

    score = sample_pts + calibration_pts + agreement_pts + data_regime_pts
    if score >= 80 and n >= 300 and agreement >= 0.65:
        grade, label = "A", "strong historical support"
    elif score >= 60 and n >= 100 and agreement >= 0.55:
        grade, label = "B", "good evidence"
    elif score >= 40 and n >= 30:
        grade, label = "C", "mixed evidence"
    else:
        grade, label = "D", "weak evidence"
    return {
        "grade": grade,
        "label": label,
        "score": round(score, 1),
        "components": {
            "sample": round(sample_pts, 1),
            "calibration": round(calibration_pts, 1),
            "agreement": round(agreement_pts, 1),
            "data_regime": round(data_regime_pts, 1),
        },
        "evidence_n": n,
        "calibration_brier": brier,
        "calibration_ece": ece,
        "agreement_score": round(agreement, 3),
        "thresholds": {
            "formula": ("score = 40*min(n,500)/500 + calibration (brier None=>5; "
                        "else 25*clamp(1-max(0,brier-0.15)/0.10,0,1) - "
                        "5*min(ece/0.20,1) if ece, floor 0) + 20*agreement "
                        "(0.5 if none) + data/regime (15; spike -8, volatile -4, "
                        "missing order_flow -4, extras -2, robinhood -2; floor 0)"),
            "A": "score>=80 and n>=300 and agreement>=0.65",
            "B": "score>=60 and n>=100 and agreement>=0.55",
            "C": "score>=40 and n>=30",
            "D": "otherwise (including small live samples, however confident the call)",
        },
        "explanation": (
            f"Grade {grade} ({label}): evidence score {score:.1f}/100 from "
            f"n={n} live graded windows, calibration brier "
            f"{brier if brier is not None else 'unavailable'}"
            f"{f', ECE {ece}' if ece is not None else ''}, indicator agreement "
            f"{agreement:.2f}, regime {regime_label or 'unknown'}. The grade "
            f"measures how much graded evidence backs the model, not the "
            f"probability of this call."),
    }


def _direction_from_score(value, threshold):
    if value is None:
        return "NEUTRAL"
    if value > threshold:
        return "UP"
    if value < -threshold:
        return "DOWN"
    return "NEUTRAL"


def disagreement_assessment(direction, spot, target, live, flow, regime, session=None):
    """Per-indicator supporting/contradicting read vs the prediction.

    Missing data is NEUTRAL with value "unavailable" — never fabricated.
    agreement_score = weighted supporting / (supporting + contradicting),
    neutrals excluded; 0.5 when nothing directional is available.
    """
    live = live or {}
    flow = flow or {}
    indicators = live.get("indicators") or {}
    chart = indicators.get("coinbase_chart") or {}
    extras = flow.get("extras") or {}
    funding_oi = extras.get("funding_oi") or {}
    liquidations = extras.get("liquidations") or {}
    kalshi = flow.get("kalshi") or {}
    agg_spot = flow.get("aggregated_spot") or {}
    robinhood = flow.get("robinhood") or {}
    rows = []

    def add(name, signal, value, weight):
        relation = ("neutral" if signal == "NEUTRAL" else
                    "supporting" if signal == direction else "contradicting")
        rows.append({"name": name, "signal": signal, "value": value,
                     "relation": relation, "weight": weight})

    trend = live.get("trend")
    add("BTC price trend",
        {"bullish": "UP", "bearish": "DOWN"}.get(trend, "NEUTRAL"),
        trend if trend else "unavailable", 3.0)

    stack = chart.get("ema_stack")
    if stack is None and indicators.get("ema_9") is not None:
        e9, e21, e50 = indicators["ema_9"], indicators["ema_21"], indicators["ema_50"]
        stack = ("bullish" if e9 > e21 > e50 else
                 "bearish" if e9 < e21 < e50 else "mixed")
    add("EMA stack",
        {"bullish": "UP", "bearish": "DOWN"}.get(stack, "NEUTRAL"),
        (f"{stack} (EMA9 {indicators.get('ema_9')}, EMA21 {indicators.get('ema_21')}, "
         f"EMA50 {indicators.get('ema_50')})" if stack else "unavailable"), 2.0)

    vwap = indicators.get("vwap")
    if vwap and spot:
        add("VWAP", "UP" if spot > vwap else "DOWN" if spot < vwap else "NEUTRAL",
            f"spot ${spot:,.2f} vs VWAP ${vwap:,.2f} ({(spot-vwap)/vwap*100:+.3f}%)", 2.0)
    else:
        add("VWAP", "NEUTRAL", "unavailable", 2.0)

    rsi = indicators.get("rsi_14")
    if rsi is None:
        add("RSI", "NEUTRAL", "unavailable", 1.0)
    else:
        sig = ("DOWN" if rsi > 75 else "UP" if rsi < 25 else
               "UP" if rsi >= 55 else "DOWN" if rsi <= 45 else "NEUTRAL")
        add("RSI", sig, f"RSI14 {rsi:.1f}", 1.0)

    macd = indicators.get("macd")
    if macd is None:
        add("MACD", "NEUTRAL", "unavailable", 1.0)
    else:
        add("MACD", "UP" if macd > 0 else "DOWN" if macd < 0 else "NEUTRAL",
            f"MACD {macd:+.2f}", 1.0)

    flow_score = flow.get("score") if flow else None
    if flow_score is None:
        add("Order flow (combined)", "NEUTRAL", "unavailable", 3.0)
    else:
        add("Order flow (combined)", _direction_from_score(flow_score, 0.10),
            f"{flow.get('label', 'flow')} (score {flow_score:+.2f})", 3.0)

    imb = agg_spot.get("imbalance")
    if imb is None:
        add("Aggregated spot tape", "NEUTRAL", "unavailable", 2.0)
    else:
        add("Aggregated spot tape", _direction_from_score(imb, 0.10),
            f"imbalance {imb:+.3f} across {', '.join(agg_spot.get('exchanges') or []) or 'exchanges'}", 2.0)

    book = kalshi.get("book_imbalance")
    if book is None:
        add("Kalshi book", "NEUTRAL", "unavailable", 2.5)
    else:
        add("Kalshi book", _direction_from_score(book, 0.10),
            f"book imbalance {book:+.3f} (Yes depth {kalshi.get('yes_bid_depth')}, "
            f"No depth {kalshi.get('no_bid_depth')})", 2.5)

    taker = kalshi.get("trade_imbalance")
    if taker is None:
        add("Kalshi taker flow", "NEUTRAL", "unavailable", 2.5)
    else:
        add("Kalshi taker flow", _direction_from_score(taker, 0.10),
            f"taker imbalance {taker:+.3f} (Yes vol {kalshi.get('yes_taker_volume')}, "
            f"No vol {kalshi.get('no_taker_volume')})", 2.5)

    oi_change = funding_oi.get("oi_change_15m_pct")
    if oi_change is None:
        add("Open interest change", "NEUTRAL", "unavailable", 1.0)
    elif abs(oi_change) < 0.05 or not spot or not target:
        add("Open interest change", "NEUTRAL",
            f"OI {oi_change:+.3f}% in 15m (too small to read direction)", 1.0)
    elif oi_change > 0:
        # Rising OI = new money behind the current leader vs target.
        add("Open interest change", "UP" if spot >= target else "DOWN",
            f"OI {oi_change:+.3f}% in 15m (rising OI behind current leader)", 1.0)
    else:
        add("Open interest change", "NEUTRAL",
            f"OI {oi_change:+.3f}% in 15m (falling OI = unwinding, no clear direction)", 1.0)

    funding = funding_oi.get("funding_pct_8h")
    crowding = funding_oi.get("crowding_score")
    if funding is None and crowding is None:
        add("Funding rate (contrarian)", "NEUTRAL", "unavailable", 1.0)
    else:
        if crowding is None:
            crowding = math.tanh(((funding or 0.01) - 0.01) / 0.02)
        # Contrarian crowding: very positive funding (longs crowded) is
        # DOWN pressure; negative funding (shorts crowded) is UP pressure;
        # near the +0.01%/8h baseline is neutral.
        sig = "DOWN" if crowding >= 0.4 else "UP" if crowding <= -0.4 else "NEUTRAL"
        add("Funding rate (contrarian)", sig,
            f"funding {funding:+.4f}%/8h vs +0.01% baseline, crowding {crowding:+.2f}"
            if funding is not None else f"crowding {crowding:+.2f}", 1.0)

    liq_1h = liquidations.get("last_1h") or {}
    liq_imb = liq_1h.get("imbalance")
    liq_total = liq_1h.get("total_liq_usd") or 0
    if (not liquidations or liquidations.get("stale") or liq_imb is None
            or liq_total < 250_000):
        why = ("unavailable" if not liquidations else
               f"unavailable (stale, newest {liquidations.get('newest_age_min')} min old)"
               if liquidations.get("stale") else
               "unavailable (fresh but under $250k in 1h, too small to read)")
        add("Liquidations", "NEUTRAL", why, 1.0)
    else:
        # Long-liquidation heavy = forced selling / capitulation bounce bias.
        add("Liquidations", _direction_from_score(liq_imb, 0.20),
            f"fresh 1h liquidations ${liq_total:,}, imbalance {liq_imb:+.2f} "
            f"(long-heavy = bounce bias)", 1.0)

    if spot and target:
        add("CF Benchmark/BRTI-approx movement",
            "UP" if spot > target else "DOWN" if spot < target else "NEUTRAL",
            f"settlement estimate ${spot:,.2f} vs target ${target:,.2f} "
            f"({spot-target:+,.2f}); BRTI approximation, not official BRTI", 3.0)
    else:
        add("CF Benchmark/BRTI-approx movement", "NEUTRAL", "unavailable", 3.0)

    rh_diff = (robinhood.get("vs_reference") or {}).get("diff_bps")
    if not robinhood or robinhood.get("available") is False or rh_diff is None:
        add("Robinhood divergence", "NEUTRAL", "unavailable", 1.0)
    else:
        add("Robinhood divergence", _direction_from_score(rh_diff, 10.0),
            f"Robinhood {rh_diff:+.1f} bps vs reference "
            f"({(robinhood.get('vs_reference') or {}).get('label', 'context only')})", 1.0)

    regime_label = (regime or {}).get("label")
    market_regime = (regime or {}).get("market_regime")
    if not regime_label:
        add("Market regime", "NEUTRAL", "unavailable", 1.0)
    elif regime_label == "trending" and trend in ("bullish", "bearish"):
        add("Market regime", "UP" if trend == "bullish" else "DOWN",
            f"trending/{market_regime} with {trend} trend", 1.0)
    else:
        add("Market regime", "NEUTRAL",
            f"{regime_label}/{market_regime} (no directional read; "
            f"{'volatility weakens distance signals' if regime_label in ('spike','volatile') else 'context only'})", 1.0)

    sup_w = sum(r["weight"] for r in rows if r["relation"] == "supporting")
    con_w = sum(r["weight"] for r in rows if r["relation"] == "contradicting")
    agreement = sup_w / (sup_w + con_w) if (sup_w + con_w) > 0 else 0.5
    if session:
        nudge = session.get("direction_nudge_applied_points", 0.0)
        add("Time/session base rate",
            "UP" if nudge > 0.15 else "DOWN" if nudge < -0.15 else "NEUTRAL",
            f"{session.get('weekday_name')} {session.get('session')} ({session.get('day_type')}): "
            f"hour up {session.get('hour_up_rate',0)*100:.1f}% (n={session.get('n_hour')}), "
            f"session up {session.get('session_up_rate',0)*100:.1f}% (n={session.get('n_session')}), "
            f"weekday up {session.get('weekday_up_rate',0)*100:.1f}% (n={session.get('n_weekday')}); "
            f"nudge {nudge:+.2f}pp capped, expected vol {session.get('expected_vol_ratio')}x",
            0.5)
    else:
        add("Time/session base rate", "NEUTRAL", "unavailable", 0.5)
    supporting = [r["name"] for r in rows if r["relation"] == "supporting"]
    contradicting = [r["name"] for r in rows if r["relation"] == "contradicting"]
    neutral = [r["name"] for r in rows if r["relation"] == "neutral"]
    return {
        "indicators": rows,
        "agreement_score": round(agreement, 3),
        "correlation_note": (
            "Panel rows are NOT independent evidence: BTC trend, EMA stack, "
            "VWAP, MACD, RSI and BRTI-approx movement are all transforms of "
            "the same price path (measured correlations in "
            "indicator_contributions.md), and order-flow/tape/book/taker "
            "rows overlap similarly. Agreement score is a weighted display "
            "summary, not a count of independent confirmations; do not "
            "raise confidence as if each supporting row were new evidence."),
        "supporting": supporting,
        "contradicting": contradicting,
        "neutral": neutral,
        "summary": (f"{len(supporting)} supporting, {len(contradicting)} contradicting, "
                    f"{len(neutral)} neutral/unavailable vs {direction}; weighted "
                    f"agreement {agreement:.2f}."),
    }


def load_journal_baseline(ticker, db_path=None):
    """Earliest paper-journal row for this ticker, read-only.

    Original calls are preferred over later checkpoints. Returns None
    when the journal DB/table/row does not exist (standalone package).
    Never writes: sqlite URI mode=ro.
    """
    path = db_path or PAPER_JOURNAL_DB_PATH
    if not ticker or not os.path.exists(path):
        return None
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            row = con.execute(
                "SELECT kind, call, confidence_pct, recorded_at FROM journal "
                "WHERE ticker = ? ORDER BY CASE WHEN kind = 'original' THEN 0 "
                "ELSE 1 END, recorded_at ASC, id ASC LIMIT 1", (ticker,)).fetchone()
        finally:
            con.close()
    except Exception:
        return None
    if not row or row[1] not in ("UP", "DOWN"):
        return None
    return {"source": "paper_journal.db (read-only)", "kind": row[0],
            "call": row[1], "confidence_pct": row[2], "recorded_at": row[3]}


def reversal_warning(current_call, fair_up, spot, target, flow, regime,
                     flip_risk_pct, baseline=None):
    """Reversal risk vs the original journal call for this window.

    Scoring: flip vs baseline +40; confidence deterioration vs baseline
    >=10pts +20, >=5 +10 (side-confidence of the baseline call now);
    settlement estimate crossed target against baseline +20; sudden
    opposing flow side_flow<-0.30 +15, <-0.15 +8 (vs baseline call if
    present else current call); regime spike +15, volatile +8;
    |OI change 15m| >=0.5% +10, >=0.25% +5; flip risk >=45% +15,
    >=35% +8. Cap 100. LOW <25, ELEVATED 25-49, HIGH >=50.
    """
    flow = flow or {}
    factors = []
    score = 0

    def add(factor, points, detail):
        nonlocal score
        if points:
            score += points
            factors.append({"factor": factor, "points": points, "detail": detail})

    flipped = bool(baseline and baseline.get("call") in ("UP", "DOWN")
                   and baseline["call"] != current_call)
    if baseline and baseline.get("call") in ("UP", "DOWN"):
        base_call = baseline["call"]
        if flipped:
            add("direction flip vs baseline", 40,
                f"original call {base_call}, current call {current_call}")
        base_conf = baseline.get("confidence_pct")
        now_side_conf = (fair_up * 100 if base_call == "UP"
                         else (1.0 - fair_up) * 100)
        if base_conf is not None:
            deterioration = float(base_conf) - now_side_conf
            if deterioration >= 10:
                add("confidence deterioration", 20,
                    f"{base_call} confidence {float(base_conf):.1f}% -> {now_side_conf:.1f}% "
                    f"({deterioration:.1f} pts)")
            elif deterioration >= 5:
                add("confidence deterioration", 10,
                    f"{base_call} confidence {float(base_conf):.1f}% -> {now_side_conf:.1f}% "
                    f"({deterioration:.1f} pts)")
        if spot and target and ((base_call == "UP" and spot < target)
                                or (base_call == "DOWN" and spot > target)):
            add("settlement estimate crossed target against baseline", 20,
                f"estimate ${spot:,.2f} is on the wrong side of target "
                f"${target:,.2f} for the original {base_call} call")
        reference_call = base_call
    else:
        baseline = None
        reference_call = current_call

    flow_score = flow.get("score")
    if flow_score is not None:
        side_flow = flow_score if reference_call == "UP" else -flow_score
        if side_flow < -0.30:
            add("sudden opposing flow", 15,
                f"flow score {flow_score:+.2f} strongly opposes {reference_call} "
                f"(side flow {side_flow:+.2f})")
        elif side_flow < -0.15:
            add("sudden opposing flow", 8,
                f"flow score {flow_score:+.2f} opposes {reference_call} "
                f"(side flow {side_flow:+.2f})")

    regime_label = (regime or {}).get("label")
    if regime_label == "spike":
        add("volatility spike regime", 15, "spike regime: distance means less, flips are likelier")
    elif regime_label == "volatile":
        add("volatile regime", 8, "volatile regime: reversal risk elevated")

    oi_change = ((flow.get("extras") or {}).get("funding_oi") or {}).get("oi_change_15m_pct")
    if oi_change is not None:
        if abs(oi_change) >= 0.5:
            add("large open interest change", 10, f"OI {oi_change:+.3f}% in 15m")
        elif abs(oi_change) >= 0.25:
            add("open interest change", 5, f"OI {oi_change:+.3f}% in 15m")

    if flip_risk_pct is not None:
        if flip_risk_pct >= 45:
            add("high flip risk", 15, f"flip risk {flip_risk_pct:.1f}%")
        elif flip_risk_pct >= 35:
            add("elevated flip risk", 8, f"flip risk {flip_risk_pct:.1f}%")

    score = min(100, score)
    level = "LOW" if score < 25 else "ELEVATED" if score < 50 else "HIGH"
    return {
        "level": level,
        "score": score,
        "factors": factors,
        "baseline": baseline,
        "current_call": current_call,
        "flipped": flipped,
        "note": (None if baseline else
                 "no paper-journal baseline for this ticker (standalone or "
                 "first read); scored vs current call only"),
    }


def break_even_price(prob):
    """Price c where prob = c + taker_fee(c), solved iteratively.

    E.g. prob 0.72 -> ~0.706 (70.6c): paying the full 72c loses to fees.
    """
    p = _clamp(float(prob), 0.0, 1.0)
    lo, hi = 0.0, 1.0
    for _ in range(60):
        mid = (lo + hi) / 2.0
        if mid + taker_fee(mid) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0


def price_value_assessment(fair_up, market, calibration, regime):
    """Per-side price/value: break-even, max acceptable, EV at ask.

    Max acceptable uses the same dynamic safety margin as three_jobs
    (dynamic_safety_margin). Sufficient value: ask <= max acceptable
    AND EV at ask >= margin. Prediction side is recommended_side, but
    sufficient_value can still be false -> NO TRADE territory.
    """
    margin = dynamic_safety_margin(calibration, regime)
    sides = {}
    for side_name, prob, bid, ask in (
            ("YES", fair_up, market.get("yes_bid"), market.get("yes_ask")),
            ("NO", 1.0 - fair_up, market.get("no_bid"), market.get("no_ask"))):
        if ask:
            max_acceptable = prob - taker_fee(ask) - margin
            ev = ev_per_contract(prob, ask)
            sufficient = bool(ask <= max_acceptable and ev >= margin)
        else:
            # No ask quoted: solve c = prob - margin - fee(c) iteratively.
            max_acceptable = break_even_price(max(0.0, prob - margin))
            ev = None
            sufficient = False
        sides[side_name] = {
            "prob_pct": round(prob * 100, 1),
            "ask_cents": round(ask * 100, 1) if ask else None,
            "bid_cents": round(bid * 100, 1) if bid else None,
            "break_even_cents": round(break_even_price(prob) * 100, 1),
            "max_acceptable_cents": round(max_acceptable * 100, 1),
            "ev_at_ask_cents": round(ev * 100, 2) if ev is not None else None,
            "sufficient_value": sufficient,
        }
    recommended = "YES" if fair_up >= 0.5 else "NO"
    rec = sides[recommended]
    if rec["ask_cents"] is None:
        verdict = f"NO TRADE: no {recommended} ask quoted; cannot verify value."
    elif rec["sufficient_value"]:
        verdict = (f"{recommended} offers sufficient value: ask {rec['ask_cents']:.1f}c "
                   f"<= max acceptable {rec['max_acceptable_cents']:.1f}c and EV "
                   f"{rec['ev_at_ask_cents']:+.1f}c clears the {margin*100:.1f}c safety "
                   f"margin (paper only; other risk checks still apply).")
    else:
        verdict = (f"NO TRADE on price: {recommended} ask {rec['ask_cents']:.1f}c vs "
                   f"break-even {rec['break_even_cents']:.1f}c and max acceptable "
                   f"{rec['max_acceptable_cents']:.1f}c (EV {rec['ev_at_ask_cents']:+.1f}c, "
                   f"needs >= {margin*100:.1f}c margin). Direction can be right and "
                   f"the price still wrong.")
    return {
        "YES": sides["YES"],
        "NO": sides["NO"],
        "recommended_side": recommended,
        "sufficient_value": rec["sufficient_value"],
        "safety_margin_cents": round(margin * 100, 1),
        "verdict": verdict,
    }


def build_explanation(prediction, spot, target, minutes_left, disagreement,
                      strength, flip, reversal, regime, price_value,
                      final_recommendation=None, uncertainty=None,
                      regime_v2=None):
    """Plain-English explanation generated from the actual values."""
    direction = prediction["direction"]
    distance = (spot - target) if (spot and target) else None
    regime_label = (regime or {}).get("label", "unknown")
    market_regime = (regime or {}).get("market_regime", "unknown")
    by_name = {r["name"]: r for r in disagreement.get("indicators", [])}

    def describe(names):
        return [f"{n}: {by_name[n]['value']}" for n in names if n in by_name]

    if distance is None:
        spot = spot or 0.0; target = target or 0.0; distance = spot - target
    why = (
        f"The Prophet predicts {direction} ({prediction['display']}) with "
        f"{minutes_left:.1f} minutes left: settlement estimate "
        f"${spot:,.2f} is ${abs(distance):,.2f} "
        f"{'above' if distance >= 0 else 'below'} the ${target:,.2f} target, "
        f"and weighted indicator agreement is "
        f"{disagreement.get('agreement_score', 0.5):.2f}. Evidence grade "
        f"{strength['grade']} ({strength['label']}, n={strength['evidence_n']} "
        f"live graded windows) — the grade rates the evidence behind the "
        f"model, not this call's probability. Regime: {regime_label}/"
        f"{market_regime}. Flip risk {flip['flip_risk_pct']}% for the "
        f"current leader {flip['leader']}; reversal warning "
        f"{reversal['level']} ({reversal['score']}/100)."
        + (f" Final recommendation: {final_recommendation} — a directional "
           f"prediction is not automatically a trade."
           if final_recommendation else "")
        + (f" Uncertainty: UP {uncertainty['up_pct']}% with 80% interval "
           f"{uncertainty['ci_low_pct']}-{uncertainty['ci_high_pct']}% "
           f"(comparable n={uncertainty.get('comparable_n')}, evidence "
           f"grade {uncertainty.get('evidence_grade')}); tape regime v2: "
           f"{(regime_v2 or {}).get('label', 'unknown')} (descriptive, does "
           f"not move the probability)."
           if uncertainty else ""))
    supporting = describe(disagreement.get("supporting", [])) or [
        "No indicator currently supports the prediction direction."]
    contradicting = describe(disagreement.get("contradicting", [])) or [
        "No indicator currently contradicts the prediction direction."]
    wrong = [
        f"Flip risk is {flip['flip_risk_pct']}%: the side currently winning "
        f"({flip['leader']}) can still lose by the close, especially with "
        f"{minutes_left:.1f} minutes left.",
        "Settlement is the official CF Benchmarks BRTI (with final-minute "
        "averaging), not Coinbase/Robinhood/our blend; the estimate can "
        "differ from the official index near the target.",
    ]
    if disagreement.get("contradicting"):
        wrong.append("Contradicting evidence is real: "
                     + ", ".join(disagreement["contradicting"]) + ".")
    if regime_label in ("spike", "volatile"):
        wrong.append(f"{regime_label} volatility regime: distance from target "
                     f"means less and late reversals are more likely.")
    if reversal["level"] in ("ELEVATED", "HIGH"):
        wrong.append(f"Reversal warning {reversal['level']}: "
                     + "; ".join(f["detail"] for f in reversal["factors"]) + ".")
    if strength["grade"] in ("C", "D"):
        wrong.append(f"Evidence grade {strength['grade']} with only "
                     f"n={strength['evidence_n']} live graded windows: the "
                     f"model itself is not yet proven live, so stated "
                     f"probabilities may be miscalibrated.")
    rec_side = price_value["recommended_side"]
    rec = price_value[rec_side]
    improve_weaken = [
        f"Would improve: distance from target widening in the {direction} "
        f"direction, order flow and Kalshi taker flow confirming {direction}, "
        f"and agreement rising above {disagreement.get('agreement_score', 0.5):.2f}.",
        f"Would weaken: settlement estimate crossing the target, opposing "
        f"flow strengthening, or a shift into a spike/volatile regime.",
        (f"Price: {rec_side} ask {rec['ask_cents']}c vs max acceptable "
         f"{rec['max_acceptable_cents']}c — value "
         f"{'already sufficient' if rec['sufficient_value'] else 'only becomes sufficient at or below max acceptable'}; "
         f"break-even is {rec['break_even_cents']}c after taker fees."
         if rec["ask_cents"] is not None else
         f"Price: no {rec_side} ask quoted, so value cannot be verified."),
        f"Grade improves only with more graded live windows and good "
        f"calibration (currently n={strength['evidence_n']}); one confident "
        f"call does not raise the grade.",
    ]
    return {
        "why_direction": why,
        "supporting_evidence": supporting,
        "contradicting_evidence": contradicting,
        "what_could_make_wrong": wrong,
        "what_would_improve_or_weaken": improve_weaken,
    }


def three_jobs_assessment(fair_up, market, flow, regime, calibration, hc,
                          prediction=None, strength=None):
    """Separate jobs: A predict, B value, C protect bankroll.

    Strong direction never automatically becomes a trade: final trade
    recommendation is NO_TRADE unless value + risk checks all pass.
    Paper only; position/daily limits are hypothetical guardrails.
    """
    side = "UP" if fair_up >= 0.5 else "DOWN"
    fair = fair_up if side == "UP" else 1.0 - fair_up
    ask = market["yes_ask"] if side == "UP" else market["no_ask"]
    bid = market["yes_bid"] if side == "UP" else market["no_bid"]
    ev = ev_per_contract(fair, ask) if ask else None
    ev_strength = evidence_strength(calibration)
    margin = dynamic_safety_margin(calibration, regime)
    pricing = maker_guidance(fair, bid, ask, market["minutes_left"], margin) if ask else None
    kalshi_flow = (flow or {}).get("kalshi") or {}
    depth = (kalshi_flow.get("yes_bid_depth") or 0) + (kalshi_flow.get("no_bid_depth") or 0)
    spread = (ask - bid) if (ask and bid) else None
    checks = [
        {"check": "direction confirmation", "passed": bool(fair >= 0.55),
         "value": f"{side} {fair*100:.1f}%"},
        {"check": "entry price (ask <= dynamic max entry)",
         "passed": bool(pricing and ask <= pricing["max_taker_price_cents"] / 100.0),
         "value": f"ask {ask*100:.0f}c vs max {pricing['max_taker_price_cents']:.0f}c" if pricing else "no ask"},
        {"check": "liquidity (depth>=1000, spread<=4c)",
         "passed": bool(depth >= 1000 and spread is not None and spread <= 0.04),
         "value": f"depth {depth:.0f}, spread {spread*100:.1f}c" if spread is not None else f"depth {depth:.0f}"},
        {"check": "flip risk <= 35%", "passed": bool((1.0 - fair) <= 0.35),
         "value": f"{(1.0-fair)*100:.1f}%"},
        {"check": "fee-adjusted edge (EV clears safety margin)",
         "passed": bool(ev is not None and ev >= margin),
         "value": f"EV {ev*100:.1f}c vs margin {margin*100:.1f}c" if ev is not None else "no ask"},
        {"check": "high-confidence criteria", "passed": bool(hc and hc.get("is_high_confidence")),
         "value": (hc or {}).get("label", "unknown")},
    ]
    trade_ok = all(c["passed"] for c in checks)
    return {
        "A_predict_direction": {"side": side, "probability_pct": round(fair * 100, 1),
                                "flip_risk_pct": round((1.0 - fair) * 100, 1),
                                "evidence": ev_strength,
                                "prediction": prediction,
                                "signal_strength": strength},
        "B_calculate_value": {"ask_cents": round(ask * 100, 1) if ask else None,
                              "ev_at_ask_cents": round(ev * 100, 2) if ev is not None else None,
                              "dynamic_safety_margin_cents": round(margin * 100, 1),
                              "max_entry_cents": pricing["max_taker_price_cents"] if pricing else None,
                              "maker_limit_cents": pricing["suggested_maker_limit_cents"] if pricing else None},
        "C_protect_bankroll": {
            "paper_only": True,
            "max_paper_stake_usd_per_trade": 10.0,
            "daily_paper_loss_limit_usd": 30.0,
            "liquidity_depth_contracts": round(depth),
            "no_trade_conditions": [c["check"] for c in checks if not c["passed"]],
        },
        "trade_quality_checks": checks,
        "final_recommendation": (f"PAPER TRADE {side} (hypothetical only)" if trade_ok
                                 else "NO TRADE"),
        "framing": ("Probability, pricing and risk-management system; paper "
                    "only until repeatable edge after fees is demonstrated."),
    }


def flip_risk(fair_up, spot, target):
    """Flip risk = minority probability (standing rule, 2026-12-20).

    Leader is the probability leader, so risk is always <=50% and
    coherent with the directional call. Distance is context only."""
    leader = "UP" if fair_up >= 0.5 else "DOWN"
    risk = min(fair_up, 1.0 - fair_up)
    label = "low" if risk < 0.15 else "moderate" if risk < 0.35 else "high"
    return {"leader": leader, "flip_risk_pct": round(risk * 100, 1),
            "flip_risk_label": label,
            "distance_usd": round(spot - target, 2) if target else None}


def load_state():
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH) as f:
                state = json.load(f)
            if not isinstance(state, dict):
                raise ValueError("state is not an object")
            return state
        except Exception as e:
            # Never silently reset: flag corruption so duplicate sends /
            # lost paper positions are visible, not hidden.
            print(f"WARNING: bot_state.json corrupt/unreadable ({e}); "
                  "starting from empty state — paper positions and sent "
                  "history may be lost.", file=sys.stderr)
            return {"sent": [], "paper_positions": {},
                    "_state_corrupt": True, "_state_error": str(e)}
    return {"sent": [], "paper_positions": {}}


def save_state(state):
    """Atomic state write (tmp + os.replace); no torn files on crash."""
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_PATH)


def _market_regime_v2(live, regime):
    """Descriptive regime v2 label (TRENDING/RANGING/CHOPPY/HIGH_VOLATILITY).

    Context only: never feeds fair_up. Falls back to a v1-label mapping
    with metrics_complete=False when market_regime.py is unavailable.
    """
    try:
        if BASE not in sys.path:
            sys.path.insert(0, BASE)
        import market_regime as _mr
        return _mr.classify_regime_v2((live or {}).get("regime_metrics"), regime)
    except Exception:
        label = {"spike": "HIGH_VOLATILITY", "volatile": "HIGH_VOLATILITY",
                 "trending": "TRENDING"}.get((regime or {}).get("label"),
                                              "RANGING")
        return {"label": label, "source": "v1_fallback_module_unavailable",
                "metrics_complete": False, "metrics": {},
                "reasons": ["market_regime.py unavailable; mapped from v1 "
                            "regime label, not measured"],
                "note": "Descriptive only; does not change fair_up."}


def _probability_uncertainty(fair_up, minutes_left, strength, calibration):
    """Validated uncertainty interval around the already-computed fair_up.

    Describes uncertainty only (probability_quality.py); fair_up itself is
    the unchanged v1.4.1 value. Any failure returns a uniform-prior
    fallback interval rather than touching the probability.
    """
    try:
        if BASE not in sys.path:
            sys.path.insert(0, BASE)
        import probability_quality as _pq
        return _pq.interval_for(
            fair_up, minutes_left,
            evidence_grade=(strength or {}).get("grade"),
            live_graded_windows=(calibration or {}).get("n_distinct_windows"))
    except Exception:
        return {"up_pct": round(fair_up * 100, 1), "ci_low_pct": 10.0,
                "ci_high_pct": 90.0, "interval_level": 0.80,
                "method": "uniform-prior fallback (probability_quality.py "
                          "unavailable)",
                "comparable_n": 0, "evidence_grade": "D",
                "explanation": (f"UP {fair_up*100:.1f}% (80% interval "
                                "10-90%, uniform-prior fallback; comparable-"
                                "window table unavailable).")}


def evaluate(market, spot, sigma, adj, reasons, live=None, flow=None):
    tau = market["minutes_left"]
    target = market["target"]
    sigma_eff = sigma * math.sqrt(max(tau, 0.05) / 15.0)
    if market["series"] == "KXBTC15M" and tau <= 1.5:
        sigma_eff *= 0.6  # final-minute averaging partly locks the result
    z = math.log(spot / target) / sigma_eff if target and sigma_eff else 0.0
    # Historical adjustment is an opening-window effect; decay it as time passes.
    adj_now = adj * min(max(tau / 15.0, 0.0), 1.0)
    model_up = min(max(norm_cdf(z) + adj_now, 0.01), 0.99)
    # Temper the lognormal model (fat tails / jump risk pull fair value
    # toward 50%) and blend with the market mid as a sanity check against
    # efficient market makers. Without this the bot invents huge fake
    # edges in the last minutes of a window.
    regime = (live or {}).get("regime") or {}
    session = load_session_context()
    learned = load_learned_model()
    tempering = regime.get("tempering", 0.75)
    _tempering_regime = tempering  # replay record only; math unchanged
    if session:
        # Session expected-volatility tempering, bounded: quiet sessions
        # (weekend/overnight) make distance more reliable, active sessions
        # less. Factor itself display-validated only, so clamp tightly.
        tempering = min(max(tempering * min(max(float(session.get(
            "vol_tempering_factor") or 1.0), 0.92), 1.08), 0.4), 0.95)
    _tempering_after_session = tempering  # replay record only
    if learned:
        # Learned tempering replaces the hand-set value only when training
        # proved it out-of-sample; regime still scales it relatively.
        _lt = learned.get("tempering")
        if isinstance(_lt, dict):
            _lt = _lt.get("learned", _lt.get("baseline"))
        try:
            _lt = float(_lt)
        except (TypeError, ValueError):
            _lt = None
        if _lt is not None:
            tempering = min(max(_lt * (tempering / 0.75), 0.4), 0.95)
    tempered_up = 0.5 + (model_up - 0.5) * tempering
    market_mid_up = None
    if market["yes_bid"] and market["yes_ask"]:
        market_mid_up = (market["yes_bid"] + market["yes_ask"]) / 2.0
        fair_up = 0.65 * tempered_up + 0.35 * market_mid_up
    else:
        fair_up = tempered_up
    _blended_up = fair_up  # replay record only
    # Buyers-vs-sellers flow nudges fair value by at most 2.5 points.
    flow_score = (flow or {}).get("score", 0.0)
    flow_adj = max(-0.025, min(0.025, flow_score * 0.025))
    fair_up = min(max(fair_up + flow_adj, 0.01), 0.99)
    # Futures funding/OI/liquidation extras: capped at +/-2 points.
    extras = (flow or {}).get("extras") or {}
    extras_adj = max(-0.02, min(0.02, float(extras.get("prob_adj") or 0.0)))
    fair_up = min(max(fair_up + extras_adj, 0.01), 0.99)
    # Robinhood chart/price divergence vs reference: context only, capped
    # at +/-1 point and only when divergence exceeds ~10 bps. Kalshi
    # settles on CF Benchmarks BRTI, not Robinhood/Coinbase.
    robinhood = (flow or {}).get("robinhood") or {}
    rh_adj = max(-0.01, min(0.01, float(robinhood.get("prob_adj") or 0.0)))
    fair_up = min(max(fair_up + rh_adj, 0.01), 0.99)
    # Time-of-day/day-of-week/session weak prior: half-strength, capped
    # +/-0.75 points (walk-forward marginal/within noise; see
    # session_backtest_report.md). Never overrides distance/flow/price.
    session_adj = 0.0
    if session:
        session_adj = max(-0.0075, min(0.0075,
            float(session.get("direction_nudge_applied_points") or 0.0) / 100.0))
        fair_up = min(max(fair_up + session_adj, 0.01), 0.99)
    # Calibration shrinkage from graded calls/snapshots (fallback 1.0).
    calibration = load_calibration()
    pre_calibration_up = fair_up
    fair_up = min(max(0.5 + calibration["shrink"] * (fair_up - 0.5), 0.01), 0.99)
    _hash_after = calibration_param_hash()
    calibration["param_hash_before"] = calibration.get("approved_parameter_set_hash")
    calibration["param_hash_after"] = _hash_after["hash"]
    calibration["param_hash_unchanged"] = (
        calibration["param_hash_before"] == _hash_after["hash"]
        and _hash_after["verified"])
    if not calibration["param_hash_unchanged"]:
        calibration["param_hash_flag"] = (
            "UNEXPECTED_CALIBRATION_HASH_DIFFERENCE")
    fair_down = 1.0 - fair_up
    flip = flip_risk(fair_up, spot, target)
    if flow:
        reasons = list(reasons) + [
            f"buyers/sellers: {flow['label']} (flow score {flow_score:+.2f})",
            f"flip risk {flip['flip_risk_pct']}% ({flip['flip_risk_label']}) for current leader {flip['leader']}",
        ]
    # The Prophet upgrades: prediction (always directional, != trade),
    # A-D evidence grade, disagreement, reversal warning vs the original
    # journal call, per-side price/value, plain-English explanation.
    prediction = build_prediction(fair_up)
    disagreement = disagreement_assessment(
        prediction["direction"], spot, target, live, flow, regime, session)
    strength = signal_strength(calibration, disagreement["agreement_score"],
                               regime, flow)
    reversal = reversal_warning(
        prediction["direction"], fair_up, spot, target, flow, regime,
        flip["flip_risk_pct"], load_journal_baseline(market["ticker"]))
    price_value = price_value_assessment(fair_up, market, calibration, regime)
    hc = high_confidence_assessment(fair_up, market, flow, regime)
    three_jobs = three_jobs_assessment(fair_up, market, flow, regime,
                                       calibration, hc, prediction, strength)
    # Data-quality gate (2026-12-20): stale spot (>90s), next-window
    # market, missing target, or failed calibration pin can never
    # produce a PAPER TRADE. Fresh normal path is unchanged.
    _dq_issues = []
    if (live or {}).get("spot_stale"):
        _dq_issues.append(f"spot stale ({(live or {}).get('spot_age_s')}s > 90s)")
    if market.get("is_current_window") is False:
        _dq_issues.append("next-window market, not current window")
    if not target:
        _dq_issues.append("target unavailable")
    if calibration.get("pin_status") == "FAILED_SAFE_NEUTRAL":
        _dq_issues.append("calibration pin failed safe-neutral")
    if _dq_issues and three_jobs["final_recommendation"] != "NO TRADE":
        three_jobs["final_recommendation"] = "NO TRADE"
        three_jobs["C_protect_bankroll"]["no_trade_conditions"] = (
            three_jobs["C_protect_bankroll"].get("no_trade_conditions", [])
            + _dq_issues)
    three_jobs["data_quality"] = {
        "ok": not _dq_issues, "issues": _dq_issues,
        "spot_age_s": (live or {}).get("spot_age_s"),
        "window_phase": market.get("window_phase", "current"),
        "actionable": not _dq_issues}
    # Phase 2/3 descriptive layers, computed AFTER fair_up is final and
    # never fed back into it (v1.4.1 probability unchanged).
    regime_v2 = _market_regime_v2(live, regime)
    uncertainty = _probability_uncertainty(fair_up, tau, strength, calibration)
    explanation = build_explanation(
        prediction, spot, target, tau, disagreement, strength, flip,
        reversal, regime, price_value, three_jobs["final_recommendation"],
        uncertainty=uncertainty, regime_v2=regime_v2)
    snap = {
        "bot_name": BOT_NAME,
        "bot_version": bot_version(),
        "tagline": BOT_TAGLINE,
        "prediction": prediction,
        "signal_strength": strength,
        "disagreement": disagreement,
        "reversal_warning": reversal,
        "price_value": price_value,
        "explanation": explanation,
        "final_recommendation": three_jobs["final_recommendation"],
        "asset": SERIES[market["series"]]["asset"],
        "series": market["series"],
        "ticker": market["ticker"],
        "target": target,
        "spot": round(spot, 2),
        "distance_pct": round((spot - target) / target * 100, 3) if target else None,
        "minutes_left": round(tau, 1),
        "close_et": market["close_time"].astimezone(ET).strftime("%I:%M %p %Z"),
        "yes_bid": market["yes_bid"], "yes_ask": market["yes_ask"],
        "no_bid": market["no_bid"], "no_ask": market["no_ask"],
        "sigma15_pct": round(sigma * 100, 3),
        "model_up_pct": round(model_up * 100, 1),
        "fair_up_pct": round(fair_up * 100, 1),
        "fair_down_pct": round(fair_down * 100, 1),
        "history_adj_pts": round(adj_now * 100, 1),
        "indicators": (live or {}).get("indicators"),
        "trend": (live or {}).get("trend"),
        "momentum": (live or {}).get("momentum"),
        "reasons": reasons,
        "regime": regime or None,
        "market_regime_v2": regime_v2,
        "probability_uncertainty": uncertainty,
        "session": session,
        "session_adj_pts": round(session_adj * 100, 3),
        "tempering": round(tempering, 3),
        "learned_model_applied": bool(learned),
        "extras_adj_pts": round(extras_adj * 100, 2),
        "robinhood": robinhood or None,
        "robinhood_adj_pts": round(rh_adj * 100, 2),
        "pre_calibration_fair_up_pct": round(pre_calibration_up * 100, 1),
        "calibration": calibration,
        "high_confidence": hc,
        "pricing": {
            "UP": maker_guidance(fair_up, market["yes_bid"], market["yes_ask"], tau),
            "DOWN": maker_guidance(fair_down, market["no_bid"], market["no_ask"], tau),
        },
        "evidence": evidence_strength(calibration),
        "three_jobs": three_jobs,
        "flip_risk_pct": flip["flip_risk_pct"],
        "flip_risk_label": flip["flip_risk_label"],
        "leader": flip["leader"],
        "order_flow": flow,
        # Replay preservation (2026-12-20, additive only): full-precision
        # inputs + intermediates so the recorded fair_up can be replayed
        # exactly from the capture/journal snapshot. Probability math
        # above is unchanged (v1.4.1 frozen); these fields are records,
        # never inputs to fair_up.
        "sigma15_pct_full": sigma * 100,
        "model_up_pct_full": model_up * 100,
        "history_adj_pts_full": adj_now * 100,
        "total_adj_pts": adj * 100,
        "pre_calibration_fair_up_pct_full": pre_calibration_up * 100,
        "tempering_final": tempering,
        "replay": {
            "schema": "prophet_replay_v1",
            "note": ("exact replay of recorded fair_up from these "
                     "full-precision inputs/intermediates; see "
                     "replay_reproducibility_note.md"),
            "inputs": {
                "series": market["series"], "ticker": market["ticker"],
                "spot": spot, "target": target,
                "minutes_left": tau,
                "sigma15": sigma, "sigma15_pct": sigma * 100,
                "total_adj": adj,
                "history_adj": (live or {}).get("history_adj"),
                "indicator_adj": (live or {}).get("indicator_adj"),
                "yes_bid": market["yes_bid"], "yes_ask": market["yes_ask"],
                "no_bid": market["no_bid"], "no_ask": market["no_ask"],
                "regime_tempering": _tempering_regime,
                "session_vol_tempering_factor":
                    (session or {}).get("vol_tempering_factor"),
                "learned_model_applied": bool(learned),
                "flow_score": flow_score,
                "extras_prob_adj": extras.get("prob_adj"),
                "robinhood_prob_adj": robinhood.get("prob_adj"),
                "session_direction_nudge_applied_points":
                    (session or {}).get(
                        "direction_nudge_applied_points"),
                "calibration_shrink": calibration.get("shrink"),
                "calibration_param_hash":
                    calibration.get("approved_parameter_set_hash"),
            },
            "intermediates": {
                "sigma_eff": sigma_eff, "z": z,
                "adj_now": adj_now,
                "model_up": model_up, "model_up_pct": model_up * 100,
                "tempering_regime": _tempering_regime,
                "tempering_after_session": _tempering_after_session,
                "tempering_final": tempering,
                "tempered_up": tempered_up,
                "market_mid_up": market_mid_up,
                "blend_weights": ({"tempered": 0.65, "market_mid": 0.35}
                                  if market_mid_up is not None else
                                  {"tempered": 1.0, "market_mid": 0.0}),
                "blended_up": _blended_up,
                "flow_adj": flow_adj, "extras_adj": extras_adj,
                "robinhood_adj": rh_adj, "session_adj": session_adj,
                "total_adj_pts": adj * 100,
                "history_adj_pts": adj_now * 100,
                "pre_calibration_fair_up": pre_calibration_up,
                "pre_calibration_fair_up_pct": pre_calibration_up * 100,
                "calibration_shrink": calibration.get("shrink"),
                "fair_up": fair_up, "fair_up_pct": fair_up * 100,
                "fair_down_pct": fair_down * 100,
            },
        },
        "data_quality": three_jobs.get("data_quality"),
        "window_phase": market.get("window_phase", "current"),
    }
    # Legacy signals gated (2026-12-20): BUY only when the unified
    # final recommendation is PAPER TRADE for that same side; the old
    # 30%-fair / 2c-setup / tau-14.5 path can no longer contradict
    # NO TRADE. WATCH only for the probability leader at >=55% (WAIT).
    _final = three_jobs["final_recommendation"]
    _paper_side = _final.split()[2] if _final.startswith("PAPER TRADE") else None
    signals = []
    for side, fair, ask, bid in (
        ("UP", fair_up, market["yes_ask"], market["yes_bid"]),
        ("DOWN", fair_down, market["no_ask"], market["no_bid"]),
    ):
        if not ask or ask > MAX_ASK:
            continue
        spread = ask - bid if bid else 1.0
        edge = fair - ask - taker_fee(ask)
        hist_adj = (live or {}).get("history_adj", adj)
        setup = (
            tau >= 11.5 and ask <= 0.52 and edge >= SETUP_EDGE_MIN
            and ((side == "UP" and hist_adj >= 0.03) or (side == "DOWN" and hist_adj <= -0.03))
        )
        # Strong flow against the side raises the required edge by 2c.
        side_flow = flow_score if side == "UP" else -flow_score
        opposing_flow = side_flow < -0.30
        edge_needed = EDGE_MIN + (0.02 if opposing_flow else 0.0)
        if _paper_side == side and 2.0 <= tau <= 13.5 and spread <= MAX_SPREAD and fair >= 0.55 and edge >= edge_needed:
            signals.append({
                "action": "BUY", "side": side, "asset": snap["asset"],
                "ticker": market["ticker"], "limit_price": ask,
                "fair_pct": round(fair * 100, 1), "edge_cents": round(edge * 100, 1),
                "target": target, "spot": snap["spot"],
                "minutes_left": snap["minutes_left"], "close_et": snap["close_et"],
                "kind": "opening mean-reversion setup" if setup and edge < EDGE_MIN else "model edge vs contract price",
                "reasons": reasons,
                "flip_risk_pct": round((1.0 - fair) * 100, 1),
                "buyers_sellers": (flow or {}).get("label"),
                "flow_score": flow_score,
                "maker_guidance": maker_guidance(fair, bid, ask, tau),
                **position_size(ask),
            })
    if not signals:
        # Pre-signal: edge is building but not yet at the buy threshold.
        # Gives the owner time to rest a limit order at the max price worth
        # paying before the market reprices.
        for side, fair, ask, bid in (
            ("UP", fair_up, market["yes_ask"], market["yes_bid"]),
            ("DOWN", fair_down, market["no_ask"], market["no_bid"]),
        ):
            if not ask or ask > MAX_ASK:
                continue
            spread = ask - bid if bid else 1.0
            edge = fair - ask - taker_fee(ask)
            if (side == prediction["direction"] and fair >= 0.55
                    and 3.0 <= tau <= 13.5 and spread <= MAX_SPREAD
                    and 0.03 <= edge < EDGE_MIN):
                max_price = max(0.01, fair - taker_fee(ask) - EDGE_MIN)
                signals.append({
                    "action": "WATCH", "side": side, "asset": snap["asset"],
                    "ticker": market["ticker"], "limit_price": round(max_price, 3),
                    "current_ask": ask,
                    "fair_pct": round(fair * 100, 1), "edge_cents": round(edge * 100, 1),
                    "target": target, "spot": snap["spot"],
                    "minutes_left": snap["minutes_left"], "close_et": snap["close_et"],
                    "kind": "pre-signal: edge building, rest a limit order at limit_price",
                    "reasons": reasons,
                    "flip_risk_pct": round((1.0 - fair) * 100, 1),
                    "buyers_sellers": (flow or {}).get("label"),
                    "flow_score": flow_score,
                    "maker_guidance": maker_guidance(fair, bid, ask, tau),
                    **position_size(round(max_price, 3)),
                })
                break
    return snap, signals, fair_up


def sell_signals(market, snap, fair_up, state):
    out = []
    pos = state.get("paper_positions", {}).get(market["ticker"])
    if not pos:
        return out
    side = pos["side"]
    fair_side = fair_up if side == "UP" else 1.0 - fair_up
    bid = market["yes_bid"] if side == "UP" else market["no_bid"]
    tau = market["minutes_left"]
    reason = None
    contracts0 = pos.get("contracts") or position_size(pos["entry"])["contracts"]
    entry_cost0 = pos.get("cost_usd") or round(contracts0 * (pos["entry"] + taker_fee(pos["entry"])), 2)
    proceeds0 = contracts0 * (bid - taker_fee(bid)) if bid else 0
    if (SCALP_TARGET_PCT > 0 and bid and entry_cost0
            and proceeds0 >= entry_cost0 * (1.0 + SCALP_TARGET_PCT / 100.0)):
        reason = f"scalp target hit: +{SCALP_TARGET_PCT:g}% quick profit, take it and move on"
    elif bid >= 0.90:
        reason = "bid at/above 90c: lock in rather than risk a late flip for the last few cents"
    elif bid > pos["entry"] and fair_side <= bid - 0.04:
        reason = "market bid is above model fair value: take profit"
    elif fair_side < 0.35 and tau < 8 and bid >= fair_side - 0.02:
        # Only cut when the market still pays near fair value. If the bid is
        # far below fair (cheap lottery position), selling locks in a loss
        # the model says is not worth taking; hold instead.
        reason = "model probability collapsed below 35% and bid is near fair value: invalidation, cut the paper position"
    elif tau <= 1.0 and bid >= fair_side + 0.03:
        reason = "final minute and bid above fair value: sell into it"
    if reason and bid:
        contracts = pos.get("contracts") or position_size(pos["entry"])["contracts"]
        entry_cost = pos.get("cost_usd") or round(contracts * (pos["entry"] + taker_fee(pos["entry"])), 2)
        proceeds = round(contracts * (bid - taker_fee(bid)), 2)
        out.append({
            "action": "SELL", "side": side, "asset": snap["asset"],
            "ticker": market["ticker"], "limit_price": bid,
            "entry_price": pos["entry"], "fair_pct": round(fair_side * 100, 1),
            "target": market["target"], "spot": snap["spot"],
            "minutes_left": snap["minutes_left"], "close_et": snap["close_et"],
            "kind": "paper position exit", "reasons": [reason],
            "flip_risk_pct": round((1.0 - fair_side) * 100, 1),
            "buyers_sellers": ((snap.get("order_flow") or {}).get("label")),
            "contracts": contracts, "est_proceeds_usd": proceeds,
            "est_profit_usd": round(proceeds - entry_cost, 2),
        })
    return out


def live_format(market, snap, live, recommendation, limit_price=None, edge_cents=None, sizing=None):
    """Snapshot in the owner's Kalshi live 15-minute market JSON format."""
    asset_key = "bitcoin"
    last_1m = (live or {}).get("last_1m") or {}
    # Recommendation can never contradict final_recommendation.
    _final = snap.get("final_recommendation") or "NO TRADE"
    if _final == "NO TRADE" and str(recommendation).startswith("BUY"):
        recommendation = "WAIT"
    elif _final.startswith("PAPER TRADE"):
        recommendation = f"BUY_{_final.split()[2]}"
    if not market.get("target"):
        recommendation = "NOT_ACTIONABLE"
    signal = {
        "trend": (live or {}).get("trend", "neutral"),
        "momentum": (live or {}).get("momentum", "weak"),
        "recommendation": recommendation,
        "fair_up_pct": snap["fair_up_pct"],
        "fair_down_pct": snap["fair_down_pct"],
    }
    if limit_price is not None:
        signal["limit_price"] = limit_price
    if edge_cents is not None:
        signal["edge_cents"] = edge_cents
    signal["bot_name"] = BOT_NAME
    signal["bot_version"] = bot_version()
    signal["tagline"] = BOT_TAGLINE
    signal["prediction"] = snap.get("prediction")
    signal["signal_strength"] = snap.get("signal_strength")
    signal["disagreement"] = snap.get("disagreement")
    signal["reversal_warning"] = snap.get("reversal_warning")
    signal["price_value"] = snap.get("price_value")
    signal["explanation"] = snap.get("explanation")
    signal["final_recommendation"] = snap.get("final_recommendation")
    signal["high_confidence"] = snap.get("high_confidence")
    signal["evidence"] = snap.get("evidence")
    signal["three_jobs"] = snap.get("three_jobs")
    signal["regime"] = snap.get("regime")
    signal["market_regime_v2"] = snap.get("market_regime_v2")
    signal["probability_uncertainty"] = snap.get("probability_uncertainty")
    signal["session"] = snap.get("session")
    signal["session_adj_pts"] = snap.get("session_adj_pts")
    signal["calibration"] = snap.get("calibration")
    signal["pricing"] = snap.get("pricing")
    signal["extras"] = ((snap.get("order_flow") or {}).get("extras"))
    signal["robinhood"] = snap.get("robinhood")
    # Replay preservation (additive): intermediates live_format used to
    # strip; captures/journal raw now carry them at full precision.
    for _k in ("sigma15_pct", "model_up_pct", "history_adj_pts",
               "pre_calibration_fair_up_pct", "tempering",
               "sigma15_pct_full", "model_up_pct_full",
               "history_adj_pts_full", "total_adj_pts",
               "pre_calibration_fair_up_pct_full", "tempering_final",
               "replay", "distance_pct", "minutes_left", "spot",
               "target", "indicators", "reasons"):
        if snap.get(_k) is not None:
            signal[_k] = snap.get(_k)
    signal["data_quality"] = snap.get("data_quality") or {
        "ok": False, "issues": ["data_quality not recorded by bot"],
        "spot_age_s": (live or {}).get("spot_age_s"),
        "window_phase": market.get("window_phase", "current"),
        "actionable": False}
    signal["window_phase"] = snap.get("window_phase")
    signal["flip_risk_pct"] = snap.get("flip_risk_pct")
    signal["flip_risk_label"] = snap.get("flip_risk_label")
    signal["leader"] = snap.get("leader")
    signal["buyers_sellers"] = ((snap.get("order_flow") or {}).get("label"))
    signal["order_flow"] = snap.get("order_flow")
    if sizing:
        signal.update({k: sizing[k] for k in
                       ("trade_size_usd", "contracts", "est_cost_usd", "profit_if_win_usd")
                       if k in sizing})
    # Live ticker cards: Kalshi reference + aggregated spot (aggr.trade-style).
    # NOTE: aggr.trade has no public API; its browser connects directly to
    # exchange websockets. Our aggregate is our own multi-exchange tape and
    # must never be labeled as aggr.trade itself.
    _detail = snap.get("settlement_index_detail") or {}
    _venues = _detail.get("venues") or []
    _agg = ((snap.get("order_flow") or {}).get("aggregated_spot")) or {}
    _settle = snap.get("settlement_index", snap["spot"])
    _agg_price = _detail.get("price") or _settle
    _div_bps = (round((_agg_price - _settle) / _settle * 10000, 2)
                if _settle and _agg_price else None)
    tickers = {
        "kalshi": {
            "label": "Kalshi BTC 15m",
            "source": "Kalshi official market data; settlement estimate is a "
                      "BRTI approximation (official settlement: CF Benchmarks BRTI)",
            "market_ticker": market["ticker"],
            "target": market["target"],
            "settlement_estimate": _settle,
            "settlement_is_approx": True,
            "distance_usd": (round(_settle - market["target"], 2)
                             if market.get("target") else None),
            "distance_pct": (round((_settle - market["target"]) / market["target"] * 100, 4)
                             if market.get("target") else None),
            "yes_bid": market["yes_bid"], "yes_ask": market["yes_ask"],
            "no_bid": market["no_bid"], "no_ask": market["no_ask"],
            "seconds_remaining": int(market["minutes_left"] * 60),
        },
        "aggregated_spot": {
            "label": "Aggregated spot (aggr.trade-style)",
            "source": "Our multi-exchange tape (Coinbase/Kraken/Bitstamp/Gemini/"
                      "Binance US). aggr.trade offers no public API, so this is "
                      "not aggr.trade data.",
            "price": _agg_price,
            "per_exchange": [{"exchange": v.get("exchange"), "price": v.get("price")}
                             for v in _venues],
            "buy_volume_btc_5m": _agg.get("buy_volume_btc"),
            "sell_volume_btc_5m": _agg.get("sell_volume_btc"),
            "delta_btc_5m": _agg.get("delta_btc"),
            "imbalance_5m": _agg.get("imbalance"),
            "divergence_vs_kalshi_ref_bps": _div_bps,
        },
    }
    return {
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tickers": tickers,
        asset_key: {
            "price": snap["spot"],
            "open_1m": last_1m.get("open_1m"),
            "high_1m": last_1m.get("high_1m"),
            "low_1m": last_1m.get("low_1m"),
            "close_1m": last_1m.get("close_1m"),
            "volume": last_1m.get("volume"),
        },
        "indicators": (live or {}).get("indicators"),
        "kalshi": {
            "market_ticker": market["ticker"],
            "opening_target": market["target"],
            "settlement_index": snap.get("settlement_index", snap["spot"]),
            "settlement_index_is_approx": True,
            "settlement_index_detail": snap.get("settlement_index_detail"),
            "yes_bid": market["yes_bid"], "yes_ask": market["yes_ask"],
            "no_bid": market["no_bid"], "no_ask": market["no_ask"],
            "seconds_remaining": int(market["minutes_left"] * 60),
        },
        "signal": signal,
    }


def main():
    hook_mode = "--hook" in sys.argv
    dry_run = "--dry-run" in sys.argv or not hook_mode
    global _NO_WRITE
    if dry_run:
        _NO_WRITE = True  # --once/--dry-run: no state or cache writes
    state = load_state()
    sent = set(state.get("sent", []))
    snapshots, new_signals = [], []

    for series, ctx_fn in (("KXBTC15M", btc_context),):
        _t_start = time.perf_counter()
        _timing = {}
        def _timed(name, fn, *a):
            _t = time.perf_counter()
            try:
                return fn(*a)
            finally:
                _timing[name] = round((time.perf_counter() - _t) * 1000)
        def _extras():
            try:
                if BASE not in sys.path:
                    sys.path.insert(0, BASE)
                import market_data_extras
                raw = market_data_extras.get_market_extras()
                if not raw:
                    return None
                blend = raw.get("spot_blend") or {}
                score_block = raw.get("extras") or {}
                return {
                    "spot_blend": {**blend, "price": blend.get("blend_price")},
                    "funding_oi": raw.get("funding_oi"),
                    "liquidations": raw.get("liquidations"),
                    "score": score_block.get("score"),
                    "prob_adj": score_block.get("prob_adj"),
                    "prob_adj_pts": score_block.get("prob_adj_pts"),
                    "components": score_block.get("components"),
                    "reasons": score_block.get("reasons"),
                    "total_fetch_ms": raw.get("total_fetch_ms"),
                    "_timing_ms": raw.get("_timing_ms"),
                    "_cache": raw.get("_cache"),
                }
            except Exception:
                return None
        def _robinhood():
            try:
                if BASE not in sys.path:
                    sys.path.insert(0, BASE)
                import robinhood_feed
                return robinhood_feed.get_robinhood_btc()
            except Exception:
                return None
        # Overlap: ctx/extras/Robinhood do not need the Kalshi market, so
        # they start immediately; only order_flow waits for the ticker.
        # Same fetches, same math -- just no longer serialized behind the
        # Kalshi market call. Results consumed in fixed order.
        ex = ThreadPoolExecutor(max_workers=5)
        fut_ctx = ex.submit(_timed, "btc_context", ctx_fn)
        fut_extras = ex.submit(_timed, "extras", _extras)
        fut_rh = ex.submit(_timed, "robinhood", _robinhood)
        fut_tape = ex.submit(_timed, "spot_tape", aggregated_spot_flow)
        try:
            market = _timed("kalshi_market", kalshi_market, series)
        except Exception as e:
            ex.shutdown(wait=False, cancel_futures=True)
            snapshots.append({"asset": SERIES[series]["asset"], "error": f"Kalshi fetch failed: {e}",
                              "_timing_ms": dict(_timing)})
            continue
        if market is None:
            ex.shutdown(wait=False, cancel_futures=True)
            snapshots.append({"asset": SERIES[series]["asset"], "status": "no open 15-minute market (closed)",
                              "_timing_ms": dict(_timing)})
            continue
        fut_flow = ex.submit(_timed, "order_flow", order_flow, market, fut_tape)
        try:
            spot, sigma, adj, reasons, live = fut_ctx.result()
        except Exception as e:
            ex.shutdown(wait=False, cancel_futures=True)
            snapshots.append({"asset": SERIES[series]["asset"], "error": f"spot fetch failed: {e}",
                              "_timing_ms": dict(_timing)})
            continue
        try:
            flow = fut_flow.result()
        except Exception:
            flow = None
        try:
            extras = fut_extras.result(timeout=6)
        except Exception:
            extras = None
        try:
            rh = fut_rh.result(timeout=6)
        except Exception:
            rh = None
        ex.shutdown(wait=False)
        # BRTI approximation: multi-exchange blend for distance/settlement
        # estimate when available and sane vs Coinbase spot; still approx
        # (BRTI is volume-weighted constituents + 60s averaging).
        effective_spot, settlement_detail = spot, None
        if extras:
            if flow is not None:
                flow["extras"] = extras
            blend = (extras.get("spot_blend") or {}).get("price")
            if blend and abs(blend - spot) / spot < 0.005:
                effective_spot = float(blend)
                settlement_detail = extras.get("spot_blend")
        if rh and flow is not None:
            rh_block = {k: rh.get(k) for k in
                        ("available", "price", "mark_price", "bid", "ask",
                         "spread_bps", "quote_age_s", "stale", "source", "error")}
            rh_block["note"] = ("Robinhood mark price is a chart/context feed; "
                                "Kalshi settles on CF Benchmarks BRTI. Retail "
                                "bid/ask spread is wide, not an exchange book.")
            if rh.get("available") and rh.get("price"):
                diff_bps = (rh["price"] - effective_spot) / effective_spot * 10000
                rh_block["vs_reference"] = {
                    "reference": "multi-exchange BRTI approximation" if settlement_detail else "Coinbase spot",
                    "diff_usd": round(rh["price"] - effective_spot, 2),
                    "diff_bps": round(diff_bps, 2),
                    "label": ("aligned" if abs(diff_bps) < 3 else
                              "slight premium/discount" if abs(diff_bps) <= 10 else
                              "divergent" if abs(diff_bps) <= 25 else "strongly divergent"),
                }
                excess = max(0.0, abs(diff_bps) - 10.0)
                rh_block["prob_adj"] = round(
                    (1 if diff_bps > 0 else -1) * min(excess / 15.0, 1.0) * 0.01, 4)
                chart = rh.get("chart_points") or []
                if chart:
                    closes = [c.get("close") for c in chart if c.get("close")]
                    if closes:
                        rh_block["chart_1h"] = {
                            "points": len(closes),
                            "first_close": closes[0], "last_close": closes[-1],
                            "change_pct": round((closes[-1] - closes[0]) / closes[0] * 100, 3),
                            "high": max(closes), "low": min(closes),
                        }
            flow["robinhood"] = rh_block
        snap, buys, fair_up = _timed("evaluate", evaluate, market, effective_spot, sigma, adj, reasons, live, flow)
        snap["coinbase_spot"] = round(spot, 2)
        snap["settlement_index"] = round(effective_spot, 2)
        snap["settlement_index_detail"] = settlement_detail
        sells = sell_signals(market, snap, fair_up, state)
        all_sigs = buys + sells
        if sells:
            recommendation = f"SELL_{sells[0]['side']}"
            rec_limit, rec_edge, rec_sizing = sells[0]["limit_price"], None, sells[0]
        elif buys and buys[0]["action"] == "BUY":
            recommendation = f"BUY_{buys[0]['side']}"
            rec_limit, rec_edge, rec_sizing = buys[0]["limit_price"], buys[0].get("edge_cents"), buys[0]
        elif buys:
            recommendation = f"WATCH_{buys[0]['side']}"
            rec_limit, rec_edge, rec_sizing = buys[0]["limit_price"], buys[0].get("edge_cents"), buys[0]
        else:
            recommendation, rec_limit, rec_edge, rec_sizing = "WAIT", None, None, None
        snap["live_format"] = live_format(market, snap, live, recommendation, rec_limit, rec_edge, rec_sizing)
        # Stage instrumentation + freshness (additive, non-breaking).
        # Cached inputs always carry hit/age labels; spot/book/flow are
        # fetched fresh every snapshot and stamped as such.
        _timing["total"] = round((time.perf_counter() - _t_start) * 1000)
        snap["_timing_ms"] = dict(_timing)
        snap["_freshness"] = {
            "snapshot_started_at_ts": round(time.time() - _timing["total"] / 1000.0, 3),
            "spot_book_flow": "fresh fetch this snapshot (never cached)",
            "candles_15m_cache": (live or {}).get("_candles_15m_cache"),
            "extras_cache": (extras or {}).get("_cache") if extras else None,
            "robinhood_quote_age_s": (rh or {}).get("quote_age_s") if rh else None,
            "robinhood_stale": (rh or {}).get("stale") if rh else None,
            "tape_last_trade_age_s": ((flow or {}).get("aggregated_spot") or {}).get(
                "per_exchange_last_trade_age_s"),
        }
        snap["live_format"]["_timing_ms"] = snap["_timing_ms"]
        snap["live_format"]["_freshness"] = snap["_freshness"]
        snapshots.append(snap)
        for sig in all_sigs:
            sig["live_format"] = snap["live_format"]
            key = f"{sig['ticker']}:{sig['action']}:{sig['side']}"
            if key in sent:
                continue
            sig["key"] = key
            sig["time_et"] = datetime.now(ET).strftime("%Y-%m-%d %I:%M:%S %p %Z")
            new_signals.append(sig)
            if not dry_run:
                sent.add(key)
                if sig["action"] == "BUY":
                    state.setdefault("paper_positions", {})[sig["ticker"]] = {
                        "side": sig["side"], "entry": sig["limit_price"], "time_et": sig["time_et"],
                        "contracts": sig.get("contracts"), "cost_usd": sig.get("est_cost_usd"),
                    }
                elif sig["action"] == "SELL":
                    state.get("paper_positions", {}).pop(sig["ticker"], None)

    # Drop paper positions whose market has closed.
    if not dry_run:
        open_tickers = {s.get("ticker") for s in snapshots}
        for ticker in list(state.get("paper_positions", {})):
            if ticker not in open_tickers:
                state["paper_positions"].pop(ticker, None)
        state["sent"] = sorted(sent)[-500:]
        save_state(state)
        for sig in new_signals:
            send_alert_disabled(sig)
        if new_signals:
            with open(LOG_PATH, "a") as f:
                for sig in new_signals:
                    f.write(json.dumps(sig) + "\n")
        # Log every live snapshot so predictions can later be graded and
        # the model calibrated against actual Kalshi outcomes.
        try:
            if os.path.exists(SNAPSHOT_LOG_PATH) and os.path.getsize(SNAPSHOT_LOG_PATH) > 50_000_000:
                os.replace(SNAPSHOT_LOG_PATH, SNAPSHOT_LOG_PATH + ".old")
            with open(SNAPSHOT_LOG_PATH, "a") as f:
                for snap in snapshots:
                    if snap.get("live_format"):
                        f.write(json.dumps({
                            "logged_at": datetime.now(timezone.utc).isoformat(),
                            "snapshot": snap["live_format"],
                            "fair_up_pct": snap.get("fair_up_pct"),
                            "raw_fair_up_pct": snap.get("pre_calibration_fair_up_pct"),
                            "model_up_pct": snap.get("model_up_pct"),
                        }) + "\n")
        except Exception:
            pass

    if hook_mode:
        print(json.dumps({"signals": new_signals, "markets": snapshots}))
    else:
        for s in snapshots:
            print(json.dumps(s.get("live_format", s), indent=2))
        if new_signals:
            print("\nSIGNALS:")
            for sig in new_signals:
                print(json.dumps(sig, indent=2))
        else:
            print("\nNo buy/sell signal right now. No-trade is the call.")


if __name__ == "__main__":
    main()
