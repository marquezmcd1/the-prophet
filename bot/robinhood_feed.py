#!/usr/bin/env python3
"""Robinhood BTC price/chart context feed for the owner's Kalshi BTC 15m bot.

Signal/paper only. Public, unauthenticated endpoints only -- no credentials,
no cookies, no account access. Stdlib only. Every public function never
raises; failures degrade to {"available": False, ...} so the bot's snapshot
path can call this safely.

Verified live 2026-12-20 (see robinhood_feed_notes.md):
  GET https://api.robinhood.com/marketdata/forex/quotes/BTCUSD/
      -> 200, {mark_price, bid_price, ask_price, updated_at, symbol, id}
  GET https://api.robinhood.com/marketdata/forex/historicals/BTCUSD/
        ?interval=minute&span=hour&bounds=24_7
      -> 200, {data_points: [{begins_at, open/close/high/low_price,
                              volume (always 0), interpolated}]}

These are Robinhood's undocumented web-app endpoints. They work without
auth today but can change or start requiring auth without notice; treat
this feed as optional context, never a dependency. The official Robinhood
Crypto Trading API (trading.robinhood.com) requires Ed25519-signed
requests with API keys and is deliberately NOT used here.

Honesty notes:
  - Kalshi KXBTC15M settles on CF Benchmarks BRTI 60s averages. Robinhood
    is a chart/context feed only, like Coinbase in this bot.
  - Use mark_price as "price": it tracks Coinbase spot within a few bps.
  - bid_price/ask_price are Robinhood's retail executable quotes with a
    very wide spread (~190 bps total in testing, roughly +/-95 bps around
    mark). They are NOT an exchange best bid/offer -- never feed them into
    order-book / BBO logic.
  - Quote high/low/open/volume are 0 and chart volume is 0: no volume
    signal exists here.
  - Suggested influence if integrated: divergence vs the BRTI-approx blend
    beyond ~10 bps is a caution flag / confidence nudge capped at +/-1
    probability point. Never a primary signal.

Usage:
  robinhood_feed.py            self-test: prints JSON (incl. a Coinbase
                               spot comparison fetched for the test only)
  from robinhood_feed import get_robinhood_btc, compare_vs_reference
"""
import json
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

QUOTE_URL = "https://api.robinhood.com/marketdata/forex/quotes/BTCUSD/"
CHART_URL = ("https://api.robinhood.com/marketdata/forex/historicals/BTCUSD/"
             "?interval=minute&span=hour&bounds=24_7")
COINBASE_TICKER_URL = "https://api.exchange.coinbase.com/products/BTC-USD/ticker"
SOURCE = ("Robinhood public web quote/chart (mark price; context only, "
          "settlement is CF Benchmarks BRTI)")
_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/131.0.0.0 Safari/537.36"),
    "Accept": "application/json",
    "Origin": "https://robinhood.com",
    "Referer": "https://robinhood.com/",
}
STALE_AFTER_S = 120  # quote updated_at older than this is flagged stale


def _get_json(url, timeout):
    """GET JSON; on HTTP 429 only, back off (Retry-After capped 2s) and
    retry up to twice. Quote/chart are never cached (freshness labels
    quote_age_s/stale already travel with the result)."""
    for attempt in range(3):
        req = urllib.request.Request(url, headers=_HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 2:
                raise
            try:
                delay = min(max(float(e.headers.get("Retry-After")), 0.0), 2.0)
            except Exception:
                delay = 0.3 * (2 ** attempt)
            time.sleep(delay)


def _f(value):
    """float(value) if positive and finite-ish, else None."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def _parse_ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _fetch_quote(timeout):
    d = _get_json(QUOTE_URL, timeout)
    if not isinstance(d, dict):
        raise ValueError("quote payload is not an object")
    price = _f(d.get("mark_price"))
    if price is None:
        raise ValueError("quote payload has no usable mark_price")
    return {
        "price": round(price, 2),
        "bid": (round(_f(d.get("bid_price")), 2)
                if _f(d.get("bid_price")) else None),
        "ask": (round(_f(d.get("ask_price")), 2)
                if _f(d.get("ask_price")) else None),
        "updated_at": d.get("updated_at"),
        "symbol": d.get("symbol"),
    }


def _fetch_chart(timeout, max_points=60):
    d = _get_json(CHART_URL, timeout)
    points = d.get("data_points") if isinstance(d, dict) else None
    if not isinstance(points, list) or not points:
        raise ValueError("chart payload has no data_points")
    out = []
    for p in points:
        if not isinstance(p, dict):
            continue
        close = _f(p.get("close_price"))
        if close is None or not p.get("begins_at"):
            continue
        out.append({
            "timestamp": p["begins_at"],
            "close": round(close, 2),
            "open": (round(_f(p.get("open_price")), 2)
                     if _f(p.get("open_price")) else None),
            "high": (round(_f(p.get("high_price")), 2)
                     if _f(p.get("high_price")) else None),
            "low": (round(_f(p.get("low_price")), 2)
                    if _f(p.get("low_price")) else None),
            "interpolated": bool(p.get("interpolated")),
        })
    if not out:
        raise ValueError("chart payload has no usable points")
    return out[-max_points:]


def get_robinhood_btc(timeout=2.5):
    """Fetch Robinhood BTC mark price + recent 1m chart closes.

    Returns a dict that always has: available (bool), price, bid, ask,
    chart_points (list of {timestamp, close, open, high, low,
    interpolated}, oldest first), source, fetched_at (ISO UTC), error
    (None on full success). Extra keys: mark_price (== price),
    quote_updated_at, quote_age_s, stale, spread_usd, spread_bps,
    latency_ms. Never raises. If only the chart succeeds, price falls
    back to the last chart close and error notes the partial failure.
    """
    started = time.time()
    result = {
        "available": False,
        "price": None,
        "mark_price": None,
        "bid": None,
        "ask": None,
        "chart_points": [],
        "source": SOURCE,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "quote_updated_at": None,
        "quote_age_s": None,
        "stale": None,
        "spread_usd": None,
        "spread_bps": None,
        "latency_ms": None,
        "error": None,
    }
    errors = []
    quote = chart = None
    _timing = {}
    def _timed(name, fn):
        _t = time.perf_counter()
        try:
            return fn(timeout)
        finally:
            _timing[name] = round((time.perf_counter() - _t) * 1000)
    try:
        with ThreadPoolExecutor(max_workers=2) as ex:
            f_quote = ex.submit(_timed, "quote", _fetch_quote)
            f_chart = ex.submit(_timed, "chart", _fetch_chart)
            try:
                quote = f_quote.result()
            except Exception as e:  # noqa: BLE001 - degrade, never raise
                errors.append(f"quote: {type(e).__name__}: {e}")
            try:
                chart = f_chart.result()
            except Exception as e:  # noqa: BLE001
                errors.append(f"chart: {type(e).__name__}: {e}")
    except Exception as e:  # noqa: BLE001 - executor itself failed
        errors.append(f"fetch: {type(e).__name__}: {e}")

    if chart:
        result["chart_points"] = chart
    if quote:
        result["price"] = result["mark_price"] = quote["price"]
        result["bid"] = quote["bid"]
        result["ask"] = quote["ask"]
        result["quote_updated_at"] = quote["updated_at"]
        ts = _parse_ts(quote["updated_at"])
        if ts is not None:
            age = max(0.0, (datetime.now(timezone.utc) - ts).total_seconds())
            result["quote_age_s"] = round(age, 1)
            result["stale"] = age > STALE_AFTER_S
        if quote["bid"] and quote["ask"] and quote["ask"] > quote["bid"]:
            spread = quote["ask"] - quote["bid"]
            result["spread_usd"] = round(spread, 2)
            result["spread_bps"] = round(spread / quote["price"] * 1e4, 1)
    elif chart:
        # Partial success: last 1m close stands in for the mark price.
        result["price"] = result["mark_price"] = chart[-1]["close"]

    result["available"] = result["price"] is not None
    result["error"] = "; ".join(errors) if errors else None
    result["latency_ms"] = round((time.time() - started) * 1000)
    result["_timing_ms"] = dict(_timing)
    return result


def compare_vs_reference(robinhood_price, reference_price):
    """Divergence of Robinhood mark vs a reference (Coinbase/BRTI blend).

    Returns {diff_usd, diff_bps, label, direction}. Labels by |diff_bps|:
    aligned <3, slight 3-10, divergent 10-25, strongly_divergent >25,
    unavailable when either price is missing/invalid. Never raises.
    """
    rh, ref = _f(robinhood_price), _f(reference_price)
    if rh is None or ref is None:
        return {"diff_usd": None, "diff_bps": None,
                "label": "unavailable", "direction": None}
    diff = rh - ref
    bps = diff / ref * 1e4
    a = abs(bps)
    if a < 3:
        label = "aligned"
    elif a <= 10:
        label = "slight"
    elif a <= 25:
        label = "divergent"
    else:
        label = "strongly_divergent"
    return {
        "diff_usd": round(diff, 2),
        "diff_bps": round(bps, 2),
        "label": label,
        "direction": ("robinhood_higher" if diff > 0 else
                      "robinhood_lower" if diff < 0 else "equal"),
    }


def _self_test():
    rh = get_robinhood_btc()
    coinbase_price = None
    coinbase_error = None
    try:
        d = _get_json(COINBASE_TICKER_URL, 2.5)
        coinbase_price = _f(d.get("price")) if isinstance(d, dict) else None
        if coinbase_price is not None:
            coinbase_price = round(coinbase_price, 2)
    except Exception as e:  # noqa: BLE001 - self-test only
        coinbase_error = f"{type(e).__name__}: {e}"
    print(json.dumps({
        "robinhood": rh,
        "coinbase_price": coinbase_price,
        "coinbase_error": coinbase_error,
        "comparison_vs_coinbase": compare_vs_reference(
            rh.get("price"), coinbase_price),
    }, indent=2))


if __name__ == "__main__":
    _self_test()
