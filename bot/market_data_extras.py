#!/usr/bin/env python3
"""External market-data extras for the owner's Kalshi BTC 15-minute bot.

Signal-only, public endpoints, no credentials, stdlib only. Every public
function degrades to None / partial data on failure and never raises, so
the bot can call this in its snapshot path without risking the snapshot.

What it provides
----------------
1. spot_blend()        Multi-exchange BTC-USD blend (Coinbase, Kraken,
                       Bitstamp, Gemini, Binance US) as a better BRTI
                       approximation than Coinbase alone.
2. funding_oi()        Perp funding rate + open interest (OKX primary,
                       Hyperliquid + Deribit secondary; Bybit and Binance
                       global are geo-blocked from this VM: 403 / 451).
3. liquidations()      OKX public liquidation orders (real, but lagged
                       ~30+ min in testing, so flagged stale and excluded
                       from the score unless fresh).
4. get_market_extras() All of the above fetched in parallel plus a small
                       combined score in [-1, 1] and a suggested fair-
                       probability adjustment capped at +/-2 points.

BRTI honesty note: Kalshi settles KXBTC15M on CF Benchmarks' BRTI, which
is a volume-weighted average of trades on constituent exchanges over a
60-second window (with partition/outlier rules). This module's blend is
an instantaneous, sqrt-volume-weighted mean of venue mid-prices with
>0.3% outlier rejection. It tracks BRTI more closely than any single
venue when venues disagree, but it is still an approximation: no 60s
trade averaging, no official constituent list/weights, mid-price instead
of executed trades. Keep settlement_index_is_approx=true.

Sign conventions (extras score, positive = bullish / UP-leaning):
  - Funding crowding is CONTRARIAN: very positive funding (longs paying
    shorts, longs crowded) nudges bearish; negative funding (shorts
    crowded) nudges bullish. Neutral funding is ~+0.01%/8h (the interest
    component), so crowding is measured as excess over that baseline.
  - Perp premium (perp vs index) is also mildly contrarian and partly
    the same signal as funding, so it gets a small weight.
  - Liquidation imbalance is contrarian capitulation ONLY when fresh:
    heavy long liquidations = forced selling that tends to bounce.
    Stale liquidation data contributes 0.
  - Open-interest change alone has no direction (leverage building =
    fragility, not up or down). It only contributes if the caller passes
    the recent spot move, as trend confirmation.
Influence is deliberately small: prob_adj = score * 2 points, capped.
Typical readings (funding near baseline) move fair value <0.5 points.

Usage:
  market_data_extras.py            self-test: prints JSON snapshot
  from market_data_extras import get_market_extras, spot_blend
"""
import copy
import json
import math
import os
import statistics
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

DEFAULT_TIMEOUT = 2.5          # seconds per request; all fetches parallel
OUTLIER_PCT = 0.3              # reject venues >0.3% from the median
FUNDING_BASELINE_PCT_8H = 0.01  # neutral funding ~ +0.01%/8h
OKX_CTVAL_BTC = 0.01           # BTC-USDT-SWAP contract value (verified
                               # via /public/instruments, 2026-12-20)


def _with_429_backoff(make_req, timeout):
    """Run request; on HTTP 429 only, back off (Retry-After capped 2s)
    and retry up to twice. Other errors propagate as before."""
    for attempt in range(3):
        try:
            with urllib.request.urlopen(make_req(), timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 2:
                raise
            try:
                delay = min(max(float(e.headers.get("Retry-After")), 0.0), 2.0)
            except Exception:
                delay = 0.3 * (2 ** attempt)
            time.sleep(delay)


def _get_json(url, timeout=DEFAULT_TIMEOUT):
    return _with_429_backoff(lambda: urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0",
                      "Accept": "application/json"}), timeout)


def _post_json(url, body, timeout=DEFAULT_TIMEOUT):
    return _with_429_backoff(lambda: urllib.request.Request(
        url, data=json.dumps(body).encode(), method="POST",
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json",
                 "Content-Type": "application/json"}), timeout)


# --- Slow-moving data TTL cache (efficiency audit; model frozen) -------
# Funding/OI and liquidations move slowly vs a 15m window and are fetched
# by every checkpoint process; a short file TTL avoids repeat calls.
# Spot blend (price) is NEVER cached. Every cached block carries
# cache={hit, age_s, ttl_s, fetched_at_ts}; liquidation staleness is
# recomputed from the newest record on every hit so cached data can
# never masquerade as fresh. PROPHET_NO_CACHE=1 disables.
_CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "extras_cache.json")
_NO_CACHE = os.environ.get("PROPHET_NO_CACHE") == "1"
FUNDING_TTL_S = 60
LIQUIDATIONS_TTL_S = 120


def _cache_read(key, ttl_s):
    if _NO_CACHE:
        return None
    try:
        with open(_CACHE_PATH) as f:
            entry = (json.load(f) or {}).get(key)
        age = time.time() - float(entry["fetched_at_ts"])
        if entry and 0 <= age <= ttl_s:
            value = copy.deepcopy(entry["value"])
            value["cache"] = {"hit": True, "age_s": round(age, 1),
                              "ttl_s": ttl_s,
                              "fetched_at_ts": entry["fetched_at_ts"]}
            return value
    except Exception:
        pass
    return None


def _cache_write(key, value):
    if _NO_CACHE or value is None:
        return
    try:
        try:
            with open(_CACHE_PATH) as f:
                store = json.load(f) or {}
        except Exception:
            store = {}
        store[key] = {"fetched_at_ts": time.time(),
                      "value": {k: v for k, v in value.items()
                                if k != "cache"}}
        tmp = _CACHE_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(store, f)
        os.replace(tmp, _CACHE_PATH)
    except Exception:
        pass  # cache is an optimization, not a requirement


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _clamp(x, lo, hi):
    return max(lo, min(hi, x))


# --------------------------------------------------------------------------
# 1. Multi-exchange spot blend (BRTI approximation)
# --------------------------------------------------------------------------
# Each fetcher returns {exchange, price (mid), last, bid, ask,
# volume_24h_btc}. Mid-price is preferred over last trade because thin
# venues' last prints go stale (e.g. Bitstamp last was ~$20 from its own
# bid/ask in testing while the book was current).

def _spot_coinbase(timeout):
    d = _get_json("https://api.exchange.coinbase.com/products/BTC-USD/ticker", timeout)
    bid, ask = _f(d.get("bid")), _f(d.get("ask"))
    return {"exchange": "coinbase", "bid": bid, "ask": ask,
            "last": _f(d.get("price")), "volume_24h_btc": _f(d.get("volume"))}


def _spot_kraken(timeout):
    d = _get_json("https://api.kraken.com/0/public/Ticker?pair=XBTUSD", timeout)
    row = next(iter((d.get("result") or {}).values()), {})
    return {"exchange": "kraken",
            "bid": _f((row.get("b") or [None])[0]),
            "ask": _f((row.get("a") or [None])[0]),
            "last": _f((row.get("c") or [None])[0]),
            "volume_24h_btc": _f((row.get("v") or [None, None])[1])}


def _spot_bitstamp(timeout):
    d = _get_json("https://www.bitstamp.net/api/v2/ticker/btcusd/", timeout)
    return {"exchange": "bitstamp", "bid": _f(d.get("bid")), "ask": _f(d.get("ask")),
            "last": _f(d.get("last")), "volume_24h_btc": _f(d.get("volume"))}


def _spot_gemini(timeout):
    d = _get_json("https://api.gemini.com/v1/pubticker/btcusd", timeout)
    vol = d.get("volume") or {}
    return {"exchange": "gemini", "bid": _f(d.get("bid")), "ask": _f(d.get("ask")),
            "last": _f(d.get("last")), "volume_24h_btc": _f(vol.get("BTC"))}


def _spot_binance_us(timeout):
    d = _get_json("https://api.binance.us/api/v3/ticker/24hr?symbol=BTCUSD", timeout)
    return {"exchange": "binance_us", "bid": _f(d.get("bidPrice")),
            "ask": _f(d.get("askPrice")), "last": _f(d.get("lastPrice")),
            "volume_24h_btc": _f(d.get("volume"))}


_SPOT_FETCHERS = [_spot_coinbase, _spot_kraken, _spot_bitstamp,
                  _spot_gemini, _spot_binance_us]


def spot_blend(timeout=DEFAULT_TIMEOUT):
    """Robust multi-exchange BTC-USD blend. Returns dict or None.

    Blend = sqrt(24h volume)-weighted mean of venue mid-prices after
    rejecting venues >0.3% from the median. Sqrt weighting (same trick
    the bot uses for spot tape) lets Coinbase/Kraken count most without
    letting one venue fully dominate, unlike raw volume weighting.
    """
    t0 = time.time()
    venues, errors = [], {}
    with ThreadPoolExecutor(max_workers=len(_SPOT_FETCHERS)) as ex:
        futs = {ex.submit(f, timeout): f.__name__ for f in _SPOT_FETCHERS}
        for fut, name in futs.items():
            try:
                v = fut.result()
                bid, ask, last = v.get("bid"), v.get("ask"), v.get("last")
                if bid and ask and 0 < bid <= ask:
                    v["price"] = (bid + ask) / 2.0
                    v["price_kind"] = "mid"
                elif last:
                    v["price"] = last
                    v["price_kind"] = "last"
                else:
                    raise ValueError("no usable price")
                venues.append(v)
            except Exception as e:  # graceful: venue drops out
                errors[name.replace("_spot_", "")] = f"{type(e).__name__}: {e}"
    if not venues:
        return None
    prices = [v["price"] for v in venues]
    median = statistics.median(prices)
    inliers, outliers = [], []
    for v in venues:
        dev_pct = (v["price"] - median) / median * 100.0
        v["dev_from_median_pct"] = round(dev_pct, 4)
        (outliers if abs(dev_pct) > OUTLIER_PCT else inliers).append(v)
    if not inliers:  # pathological; fall back to median venue set
        inliers, outliers = venues, []
    # sqrt-volume weights, normalized over inliers
    raw_w = {v["exchange"]: math.sqrt(v["volume_24h_btc"])
             if v.get("volume_24h_btc") else 1.0 for v in inliers}
    w_total = sum(raw_w.values()) or 1.0
    for v in venues:
        v["weight"] = round(raw_w.get(v["exchange"], 0.0) / w_total, 4)
        v["price"] = round(v["price"], 2)
        for k in ("bid", "ask", "last"):
            if v.get(k) is not None:
                v[k] = round(v[k], 2)
        if v.get("volume_24h_btc") is not None:
            v["volume_24h_btc"] = round(v["volume_24h_btc"], 2)
    blend = sum(v["price"] * raw_w[v["exchange"]] for v in inliers) / w_total
    in_prices = sorted(v["price"] for v in inliers)
    trimmed = (statistics.mean(in_prices[1:-1])
               if len(in_prices) >= 4 else statistics.mean(in_prices))
    coinbase = next((v["price"] for v in venues if v["exchange"] == "coinbase"), None)
    spread = in_prices[-1] - in_prices[0]
    return {
        "blend_price": round(blend, 2),
        "median_price": round(median, 2),
        "trimmed_mean_price": round(trimmed, 2),
        "coinbase_only_price": coinbase,
        "blend_minus_coinbase_usd": (round(blend - coinbase, 2)
                                     if coinbase else None),
        "blend_minus_coinbase_bps": (round((blend - coinbase) / coinbase * 10000, 2)
                                     if coinbase else None),
        "venues": sorted(venues, key=lambda v: -v["weight"]),
        "outliers_rejected": [v["exchange"] for v in outliers],
        "errors": errors,
        "n_venues": len(venues),
        "n_inliers": len(inliers),
        "spread_usd": round(spread, 2),
        "spread_bps": round(spread / blend * 10000, 2) if blend else None,
        "stdev_usd": round(statistics.pstdev(in_prices), 2) if len(in_prices) > 1 else 0.0,
        "quality": ("good" if len(inliers) >= 4 else
                    "degraded" if len(inliers) >= 2 else "single_venue"),
        "is_brti_approx": True,
        "fetch_ms": round((time.time() - t0) * 1000),
    }


# --------------------------------------------------------------------------
# 2. Futures funding rate + open interest (public, no credentials)
# --------------------------------------------------------------------------
# Working from this VM (2026-12-20): OKX, Deribit, Hyperliquid.
# Geo-blocked: Bybit api.bybit.com (HTTP 403 CloudFront country block),
# Binance global spot+futures (HTTP 451 restricted location). Binance US
# has no futures API (404 on /fapi). Hyperliquid's predictedFundings also
# republishes Binance/Bybit funding, a useful cross-check, but the three
# direct venues below are enough.

def _funding_okx(timeout):
    """OKX BTC-USDT-SWAP: funding (8h), OI, OI history (5m), premium."""
    def funding():
        d = _get_json("https://www.okx.com/api/v5/public/funding-rate"
                      "?instId=BTC-USDT-SWAP", timeout)
        return (d.get("data") or [{}])[0]
    def oi():
        d = _get_json("https://www.okx.com/api/v5/public/open-interest"
                      "?instId=BTC-USDT-SWAP", timeout)
        return (d.get("data") or [{}])[0]
    def oi_hist():
        # rows: [ts_ms, oi_contracts, oi_btc, oi_usd], newest first, 5m
        d = _get_json("https://www.okx.com/api/v5/rubik/stat/contracts/"
                      "open-interest-history?instId=BTC-USDT-SWAP&period=5m",
                      timeout)
        return d.get("data") or []
    with ThreadPoolExecutor(max_workers=3) as ex:
        f_fund, f_oi, f_hist = ex.submit(funding), ex.submit(oi), ex.submit(oi_hist)
        fund = f_fund.result()          # funding is the must-have
        try:
            oi_row = f_oi.result()
        except Exception:
            oi_row = {}
        try:
            hist = f_hist.result()
        except Exception:
            hist = []
    out = {
        "venue": "okx",
        "instrument": "BTC-USDT-SWAP",
        "funding_pct_8h": (round(_f(fund.get("fundingRate")) * 100, 5)
                           if _f(fund.get("fundingRate")) is not None else None),
        "premium_pct": (round(_f(fund.get("premium")) * 100, 5)
                        if _f(fund.get("premium")) is not None else None),
        "next_funding_time_ms": int(fund["fundingTime"]) if fund.get("fundingTime") else None,
        "oi_btc": _f(oi_row.get("oiCcy")),
        "oi_usd": _f(oi_row.get("oiUsd")),
        "oi_change_15m_pct": None,
        "oi_change_1h_pct": None,
    }
    # OI change from history: row i is ~5*i minutes old.
    def hist_oi_btc(i):
        return _f(hist[i][2]) if len(hist) > i else None
    now_oi = hist_oi_btc(0) or out["oi_btc"]
    for key, i in (("oi_change_15m_pct", 3), ("oi_change_1h_pct", 12)):
        past = hist_oi_btc(i)
        if now_oi and past:
            out[key] = round((now_oi - past) / past * 100, 3)
    if out["oi_btc"] is not None:
        out["oi_btc"] = round(out["oi_btc"], 1)
    if out["oi_usd"] is not None:
        out["oi_usd"] = round(out["oi_usd"])
    return out


def _funding_deribit(timeout):
    d = _get_json("https://www.deribit.com/api/v2/public/ticker"
                  "?instrument_name=BTC-PERPETUAL", timeout)
    r = d.get("result") or {}
    index_px, mark_px = _f(r.get("index_price")), _f(r.get("mark_price"))
    oi_usd = _f(r.get("open_interest"))  # inverse perp: OI is USD notional
    return {
        "venue": "deribit",
        "instrument": "BTC-PERPETUAL",
        "funding_pct_8h": (round(_f(r.get("funding_8h")) * 100, 5)
                           if _f(r.get("funding_8h")) is not None else None),
        "premium_pct": (round((mark_px - index_px) / index_px * 100, 5)
                        if mark_px and index_px else None),
        "mark_price": mark_px,
        "index_price": index_px,
        "oi_btc": round(oi_usd / index_px, 1) if oi_usd and index_px else None,
        "oi_usd": round(oi_usd) if oi_usd else None,
    }


def _funding_hyperliquid(timeout):
    d = _post_json("https://api.hyperliquid.xyz/info",
                   {"type": "metaAndAssetCtxs"}, timeout)
    universe, ctxs = d[0]["universe"], d[1]
    idx = [u["name"] for u in universe].index("BTC")
    c = ctxs[idx]
    hourly = _f(c.get("funding"))       # Hyperliquid funding is HOURLY
    oi_btc, mark = _f(c.get("openInterest")), _f(c.get("markPx"))
    return {
        "venue": "hyperliquid",
        "instrument": "BTC-PERP",
        "funding_pct_8h": round(hourly * 8 * 100, 5) if hourly is not None else None,
        "funding_pct_1h": round(hourly * 100, 5) if hourly is not None else None,
        "premium_pct": (round(_f(c.get("premium")) * 100, 5)
                        if _f(c.get("premium")) is not None else None),
        "mark_price": mark,
        "oracle_price": _f(c.get("oraclePx")),
        "oi_btc": round(oi_btc, 1) if oi_btc else None,
        "oi_usd": round(oi_btc * mark) if oi_btc and mark else None,
    }


_FUNDING_FETCHERS = [("okx", _funding_okx, 0.5),
                     ("hyperliquid", _funding_hyperliquid, 0.3),
                     ("deribit", _funding_deribit, 0.2)]


def crowding_score(funding_pct_8h):
    """Map funding (%/8h) to crowding in [-1, 1].

    0 at the neutral +0.01%/8h baseline; +1 = longs extremely crowded
    (~+0.05%/8h or more); -1 = shorts extremely crowded (~-0.03%/8h).
    tanh keeps ordinary readings small: +0.02%/8h -> +0.46.
    """
    if funding_pct_8h is None:
        return None
    excess = funding_pct_8h - FUNDING_BASELINE_PCT_8H
    return round(math.tanh(excess / 0.02), 3)


def funding_oi(timeout=DEFAULT_TIMEOUT):
    """Aggregate funding + OI across working venues. Dict or None."""
    cached = _cache_read("funding_oi", FUNDING_TTL_S)
    if cached is not None:
        return cached
    t0 = time.time()
    venues, errors = [], {}
    with ThreadPoolExecutor(max_workers=len(_FUNDING_FETCHERS)) as ex:
        futs = {ex.submit(f, timeout): (name, w)
                for name, f, w in _FUNDING_FETCHERS}
        for fut, (name, weight) in futs.items():
            try:
                v = fut.result()
                v["weight"] = weight
                v["crowding"] = crowding_score(v.get("funding_pct_8h"))
                venues.append(v)
            except Exception as e:
                errors[name] = f"{type(e).__name__}: {e}"
    if not venues:
        return None
    def wavg(key):
        parts = [(v[key], v["weight"]) for v in venues if v.get(key) is not None]
        return (sum(x * w for x, w in parts) / sum(w for _, w in parts)
                if parts else None)
    agg_funding = wavg("funding_pct_8h")
    agg_premium = wavg("premium_pct")
    okx = next((v for v in venues if v["venue"] == "okx"), {})
    result = {
        "venues": venues,
        "errors": errors,
        "unavailable": {
            "bybit": "HTTP 403 CloudFront country block from this VM",
            "binance_global_futures": "HTTP 451 restricted location",
            "binance_us_futures": "no futures API (404)",
        },
        "funding_pct_8h": round(agg_funding, 5) if agg_funding is not None else None,
        "funding_baseline_pct_8h": FUNDING_BASELINE_PCT_8H,
        "crowding_score": crowding_score(agg_funding),
        "premium_pct": round(agg_premium, 5) if agg_premium is not None else None,
        "total_oi_btc": round(sum(v["oi_btc"] for v in venues if v.get("oi_btc")), 1),
        "total_oi_usd": round(sum(v["oi_usd"] for v in venues if v.get("oi_usd"))),
        # OI change is OKX-only (only venue with a public history endpoint
        # that worked); treat as representative, not market-wide.
        "oi_change_15m_pct": okx.get("oi_change_15m_pct"),
        "oi_change_1h_pct": okx.get("oi_change_1h_pct"),
        "fetch_ms": round((time.time() - t0) * 1000),
        "cache": {"hit": False, "age_s": 0.0, "ttl_s": FUNDING_TTL_S,
                  "fetched_at_ts": time.time()},
    }
    _cache_write("funding_oi", result)
    return result


# --------------------------------------------------------------------------
# 3. Liquidation flow
# --------------------------------------------------------------------------
# Only OKX has a working public REST liquidation feed from this VM, and
# in testing its newest record was ~36 minutes old (100 records spanned
# ~2h). That is far too stale to time a 15-minute market, so the data is
# returned with an explicit age/stale flag and the combined score only
# uses it if the newest record is <10 minutes old. Bybit/Binance
# liquidation endpoints are geo-blocked (403/451); Deribit and
# Hyperliquid expose no public REST liquidation history. No fake data.

def liquidations(timeout=DEFAULT_TIMEOUT, limit=100):
    """OKX BTC liquidation orders, aggregated. Dict or None."""
    cached = _cache_read("liquidations", LIQUIDATIONS_TTL_S)
    if cached is not None and cached.get("_newest_ts"):
        # Recompute age/stale from the newest record: cached data must
        # never masquerade as fresh.
        age_min = (time.time() - cached["_newest_ts"]) / 60.0
        cached["newest_age_min"] = round(age_min, 1)
        cached["stale"] = age_min > 10
        return cached
    t0 = time.time()
    try:
        d = _get_json("https://www.okx.com/api/v5/public/liquidation-orders"
                      f"?instType=SWAP&instFamily=BTC-USDT&state=filled"
                      f"&limit={limit}", timeout)
        details = (d.get("data") or [{}])[0].get("details") or []
    except Exception:
        return None
    if not details:
        return None
    now = time.time()
    rows = []
    for x in details:
        ts = _f(x.get("ts"))
        sz_contracts, bk_px = _f(x.get("sz")), _f(x.get("bkPx"))
        if ts is None or sz_contracts is None or bk_px is None:
            continue
        btc = sz_contracts * OKX_CTVAL_BTC
        rows.append({"ts": ts / 1000.0, "pos_side": x.get("posSide"),
                     "btc": btc, "usd": btc * bk_px})
    if not rows:
        return None
    newest_age_min = (now - max(r["ts"] for r in rows)) / 60.0

    def window(hours):
        sel = [r for r in rows if r["ts"] >= now - hours * 3600]
        long_usd = sum(r["usd"] for r in sel if r["pos_side"] == "long")
        short_usd = sum(r["usd"] for r in sel if r["pos_side"] == "short")
        total = long_usd + short_usd
        return {
            "n": len(sel),
            "long_liq_usd": round(long_usd),
            "short_liq_usd": round(short_usd),
            "total_liq_usd": round(total),
            # +1 = all long liquidations (forced selling), -1 = all short
            "imbalance": round((long_usd - short_usd) / total, 3) if total else None,
        }
    result = {
        "source": "okx BTC-USDT-SWAP liquidation-orders (public)",
        "n_records": len(rows),
        "newest_age_min": round(newest_age_min, 1),
        "oldest_age_hours": round((now - min(r["ts"] for r in rows)) / 3600, 2),
        "stale": newest_age_min > 10,
        "last_1h": window(1),
        "last_2h": window(2),
        "unavailable": {
            "bybit": "HTTP 403 country block; liquidation feed is websocket-only",
            "binance_global": "HTTP 451 restricted location",
            "deribit_hyperliquid": "no public REST liquidation history",
        },
        "limitation": ("OKX feed lagged ~36 min in testing; context only, "
                       "not usable for 15m timing unless fresh."),
        "fetch_ms": round((time.time() - t0) * 1000),
        "_newest_ts": max(r["ts"] for r in rows),
        "cache": {"hit": False, "age_s": 0.0, "ttl_s": LIQUIDATIONS_TTL_S,
                  "fetched_at_ts": time.time()},
    }
    _cache_write("liquidations", result)
    return result


# --------------------------------------------------------------------------
# 4. Combined extras score
# --------------------------------------------------------------------------

def extras_score(funding, liq, spot_change_15m_pct=None):
    """Combined score in [-1, 1] (+ = bullish) + capped prob adjustment.

    Components (weights renormalized over whatever data is present):
      funding contrarian   0.55   -crowding_score
      premium contrarian   0.15   -tanh(premium_pct / 0.10)
      liquidation capitul. 0.20   +imbalance, only if fresh & >= $250k/1h
      OI trend confirm     0.10   only if caller passes spot move:
                                  sign(spot move) * tanh(|oi_chg_1h|/1%)
    prob_adj_pts = score * 2, hard-capped at +/-2 points.
    """
    parts, reasons = [], []
    if funding and funding.get("crowding_score") is not None:
        c = funding["crowding_score"]
        parts.append((-c, 0.55, "funding_contrarian"))
        reasons.append(
            f"funding {funding['funding_pct_8h']:+.4f}%/8h "
            f"(baseline +0.01), crowding {c:+.2f} -> contrarian {-c:+.2f}")
    if funding and funding.get("premium_pct") is not None:
        p = funding["premium_pct"]
        v = -math.tanh(p / 0.10)  # wide scale: discounts persist in downtrends
        parts.append((v, 0.15, "premium_contrarian"))
        reasons.append(f"perp premium {p:+.4f}% -> contrarian {v:+.2f}")
    if liq and not liq.get("stale"):
        w1 = liq.get("last_1h") or {}
        if w1.get("imbalance") is not None and (w1.get("total_liq_usd") or 0) >= 250_000:
            parts.append((w1["imbalance"], 0.20, "liquidation_capitulation"))
            reasons.append(
                f"fresh liquidations 1h ${w1['total_liq_usd']:,}, "
                f"imbalance {w1['imbalance']:+.2f} (long-liq heavy = bounce bias)")
    elif liq:
        reasons.append(
            f"liquidations stale (newest {liq.get('newest_age_min')} min old), "
            "excluded from score")
    if (spot_change_15m_pct is not None and funding
            and funding.get("oi_change_1h_pct") is not None):
        oi = funding["oi_change_1h_pct"]
        v = math.copysign(math.tanh(abs(oi) / 1.0), spot_change_15m_pct) \
            if spot_change_15m_pct else 0.0
        parts.append((v, 0.10, "oi_trend_confirmation"))
        reasons.append(
            f"OI 1h {oi:+.2f}% with spot 15m {spot_change_15m_pct:+.2f}% "
            f"-> trend confirmation {v:+.2f}")
    if not parts:
        return {"score": 0.0, "prob_adj_pts": 0.0, "prob_adj": 0.0,
                "components": {}, "reasons": reasons or ["no extras data"]}
    score = sum(v * w for v, w, _ in parts) / sum(w for _, w, _ in parts)
    score = _clamp(score, -1.0, 1.0)
    adj_pts = _clamp(score * 2.0, -2.0, 2.0)
    return {
        "score": round(score, 3),
        "prob_adj_pts": round(adj_pts, 2),
        "prob_adj": round(adj_pts / 100.0, 4),
        "components": {name: round(v, 3) for v, _, name in parts},
        "reasons": reasons,
    }


def get_market_extras(timeout=DEFAULT_TIMEOUT, spot_change_15m_pct=None):
    """Everything, fetched in parallel. Never raises.

    Suggested bot integration: run alongside order_flow() in the existing
    ThreadPoolExecutor; use spot_blend.blend_price as the settlement-
    index approximation (still approx) and add extras.prob_adj to fair
    probability (already capped at +/-0.02). Total added latency is the
    slowest single venue, ~0.5-1.5s observed, bounded by `timeout`.
    """
    t0 = time.time()
    blend = funding = liq = None
    _timing = {}
    def _timed(name, fn):
        _t = time.perf_counter()
        try:
            return fn(timeout)
        finally:
            _timing[name] = round((time.perf_counter() - _t) * 1000)
    with ThreadPoolExecutor(max_workers=3) as ex:
        f_blend = ex.submit(_timed, "spot_blend", spot_blend)
        f_fund = ex.submit(_timed, "funding_oi", funding_oi)
        f_liq = ex.submit(_timed, "liquidations", liquidations)
        for fut, attr in ((f_blend, "blend"), (f_fund, "funding"), (f_liq, "liq")):
            try:
                val = fut.result()
            except Exception:
                val = None
            if attr == "blend":
                blend = val
            elif attr == "funding":
                funding = val
            else:
                liq = val
    _timing["total"] = round((time.time() - t0) * 1000)
    return {
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "spot_blend": blend,
        "funding_oi": funding,
        "liquidations": liq,
        "extras": extras_score(funding, liq, spot_change_15m_pct),
        "total_fetch_ms": _timing["total"],
        "_timing_ms": _timing,
        "_cache": {
            "spot_blend": "never cached (fresh price)",
            "funding_oi": (funding or {}).get("cache"),
            "liquidations": (liq or {}).get("cache"),
        },
    }


if __name__ == "__main__":
    print(json.dumps(get_market_extras(), indent=2))
