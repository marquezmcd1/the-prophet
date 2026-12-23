#!/usr/bin/env python3
"""Session / time-of-day feature for The Prophet Kalshi BTC 15m bot.

Paper-only context feature. Pure stdlib, no network, deterministic.

What this module does
---------------------
1. ``classify_session(dt_et)`` buckets an Eastern timestamp into one of seven
   clock sessions (plus weekday/weekend):

       ET hour (candle start)   session
       ----------------------   -------------------
       20:00-23:59              Asia            (Asia open, ET evening)
       00:00-02:59              overnight       (late-Asia tail)
       03:00-07:59              Europe
       08:00-11:59              US premarket-open
       12:00-14:59              US midday
       15:00-16:59              US close
       17:00-19:59              evening

   These are fixed ET *clock* buckets, not true exchange hours: real
   Asia/Europe sessions shift by an hour against ET across DST changes.
   Fixed buckets keep the feature deterministic and testable; the cost is
   ~1h of session-boundary blur for half the year.

2. ``compute_session_stats`` / ``load_session_stats`` build historical base
   rates from ``btc_15m_last_year.csv`` (up rate = close >= open, matching
   ``btc_15m_summary.md``; median / p90 absolute 15m move in %) grouped by
   ET hour, ET weekday, session, day type, and session x day type.
   Results are cached to ``session_stats.json`` keyed by the CSV's sha256,
   so a refreshed CSV automatically invalidates the cache.

3. ``session_context(now_et)`` returns everything a coordinator needs to
   integrate: session, hour/weekday/weekend flags, the three base rates
   with their n's, expected median/p90 absolute move, an expected-vol
   ratio vs overall, a vol tempering factor, and a capped direction
   nudge in probability points.

Direction nudge formula (documented, deliberately weak)
-------------------------------------------------------
For each grouping i in {hour, session, weekday}:

    dev_i        = 100 * (rate_i - overall_rate)          [probability points]
    shrink_i     = n_i / (n_i + 1000)                     [small-n shrinkage]
    z_i          = |rate_i - overall_rate|
                   / sqrt(overall_rate*(1-overall_rate)/n_i)
    stability_i  = z_i / (z_i + 1)                        [noise discount:
                                                            z=1 -> 0.50, z=2 -> 0.67]
    component_i  = w_i * dev_i * shrink_i * stability_i
    w            = {hour: 0.45, session: 0.25, weekday: 0.15}

    direction_nudge_points = clamp(sum(component_i), -1.5, +1.5)

Weights sum to 0.85 (< 1) because hour and session are collinear (session
is a function of hour) and must not double-count the same effect. The
nudge is in probability points: +1.0 means "add 1.0pp to P(Up)" (0.01 in
probability), *if* the walk-forward backtest in ``session_backtest.py``
says it earns that. Check ``session_backtest_report.md`` for the verdict
before wiring the nudge into any score; the vol/context fields are safe
to display regardless.

Volatility fields
-----------------
``median_abs_move_pct`` / ``p90_abs_move_pct`` come from the
session x day-type cell (e.g. "US premarket-open|weekday"), because
weekend US-hours vol is roughly half of weekday vol; pooling would badly
misstate both. Falls back to the pooled session cell if the cell n < 200.

    expected_vol_ratio   = cell median abs move / overall median abs move
    vol_tempering_factor = clamp(1/sqrt(expected_vol_ratio), 0.80, 1.15)

``expected_vol_ratio`` is a sigma multiplier (scale a baseline 15m sigma
by it). ``vol_tempering_factor`` is the inverse-square-root form for
shrinking a directional edge/confidence deviation in high-vol sessions
(multiply ``p - 0.5`` or a score by it); it is capped so quiet sessions
can only amplify by 15%.

CLI
---
    python3 session_feature.py                 # context for now (ET), JSON
    python3 session_feature.py --at 2026-12-21T10:15:00   # naive = ET
    python3 session_feature.py --rebuild-stats # force cache rebuild

INTEGRITY GATE (F1, 2026-12-20): session_stats.json is a LIVE bot input.
The bot's load_session_stats() never rewrites it: a valid live cache is
returned as-is (frozen values stay effective even if the CSV changed).
--rebuild-stats / --csv / --cache targeting the live cache writes only
session_stats.json.staging unless authorized via integrity_gate.py
(enable switch + approval marker, scope=session_stats_rebuild);
authorized rebuild writes live atomically + audit-logs hashes.
Non-live (custom/temp) cache paths are research outputs, ungated.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import statistics
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import integrity_gate as _gate
DEFAULT_CSV = os.path.join(HERE, "btc_15m_last_year.csv")
DEFAULT_CACHE = os.path.join(HERE, "session_stats.json")
SCHEMA_VERSION = 1

SESSIONS = (
    "Asia",
    "Europe",
    "US premarket-open",
    "US midday",
    "US close",
    "evening",
    "overnight",
)
WEEKDAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday",
                 "Friday", "Saturday", "Sunday")

# ET hour -> session. Every hour 0-23 appears exactly once.
_HOUR_TO_SESSION = {}
for _h in range(20, 24):
    _HOUR_TO_SESSION[_h] = "Asia"
for _h in range(0, 3):
    _HOUR_TO_SESSION[_h] = "overnight"
for _h in range(3, 8):
    _HOUR_TO_SESSION[_h] = "Europe"
for _h in range(8, 12):
    _HOUR_TO_SESSION[_h] = "US premarket-open"
for _h in range(12, 15):
    _HOUR_TO_SESSION[_h] = "US midday"
for _h in range(15, 17):
    _HOUR_TO_SESSION[_h] = "US close"
for _h in range(17, 20):
    _HOUR_TO_SESSION[_h] = "evening"
assert sorted(_HOUR_TO_SESSION) == list(range(24))

NUDGE_WEIGHTS = {"hour": 0.45, "session": 0.25, "weekday": 0.15}
NUDGE_CAP_POINTS = 1.5
NUDGE_SHRINK_K = 1000.0
MIN_CELL_N_FOR_VOL = 200


def _to_et(dt: datetime) -> datetime:
    """Aware dt -> ET; naive dt is assumed to already be ET wall time."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=ET)
    return dt.astimezone(ET)


def classify_session(dt_et: datetime) -> dict:
    """Classify an Eastern timestamp.

    Returns dict with keys: session (one of SESSIONS), day_type
    ("weekday"/"weekend"), is_weekend (bool), weekday (0=Mon..6=Sun),
    weekday_name, hour (0-23 ET). Naive input is treated as ET.
    """
    dt = _to_et(dt_et)
    weekday = dt.weekday()
    is_weekend = weekday >= 5
    return {
        "session": _HOUR_TO_SESSION[dt.hour],
        "day_type": "weekend" if is_weekend else "weekday",
        "is_weekend": is_weekend,
        "weekday": weekday,
        "weekday_name": WEEKDAY_NAMES[weekday],
        "hour": dt.hour,
    }


def session_name(dt_et: datetime) -> str:
    """Just the session label, e.g. "US premarket-open"."""
    return classify_session(dt_et)["session"]


# --------------------------------------------------------------------------
# Historical stats
# --------------------------------------------------------------------------

def load_candles(csv_path: str = DEFAULT_CSV) -> list[dict]:
    """Load 15m candles sorted by time. Each: ts_utc, dt_et, open, close,
    ret_pct, abs_ret_pct, up (close >= open)."""
    candles = []
    with open(csv_path, newline="") as f:
        for row in csv.DictReader(f):
            ts = datetime.fromisoformat(row["timestamp_utc"])
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            open_, close = float(row["open"]), float(row["close"])
            ret_pct = (close - open_) / open_ * 100.0
            candles.append({
                "ts_utc": ts,
                "dt_et": ts.astimezone(ET),
                "open": open_,
                "close": close,
                "ret_pct": ret_pct,
                "abs_ret_pct": abs(ret_pct),
                "up": close >= open_,
            })
    candles.sort(key=lambda c: c["ts_utc"])
    return candles


def _percentile(sorted_vals: list[float], q: float) -> float:
    """Linear-interpolation percentile (numpy default method)."""
    if not sorted_vals:
        return float("nan")
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = q * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac


def _summarize(candles: list[dict]) -> dict:
    n = len(candles)
    if n == 0:
        return {"n": 0, "up_rate": None, "mean_ret_pct": None,
                "median_abs_move_pct": None, "p90_abs_move_pct": None,
                "mean_abs_move_pct": None}
    abs_moves = sorted(c["abs_ret_pct"] for c in candles)
    return {
        "n": n,
        "up_rate": round(sum(1 for c in candles if c["up"]) / n, 6),
        "mean_ret_pct": round(statistics.fmean(c["ret_pct"] for c in candles), 6),
        "median_abs_move_pct": round(statistics.median(abs_moves), 6),
        "p90_abs_move_pct": round(_percentile(abs_moves, 0.90), 6),
        "mean_abs_move_pct": round(statistics.fmean(abs_moves), 6),
    }


def compute_session_stats(candles: list[dict],
                          source: dict | None = None) -> dict:
    """Base rates by hour / weekday / session / day type / session x day type.

    Pure function of the candle list (used by the backtest on train slices,
    which is what makes the walk-forward honest). JSON-serializable.
    """
    by_hour: dict[str, list] = {str(h): [] for h in range(24)}
    by_weekday: dict[str, list] = {str(d): [] for d in range(7)}
    by_session: dict[str, list] = {s: [] for s in SESSIONS}
    by_day_type: dict[str, list] = {"weekday": [], "weekend": []}
    by_session_day_type: dict[str, list] = {
        f"{s}|{t}": [] for s in SESSIONS for t in ("weekday", "weekend")}

    for c in candles:
        cls = classify_session(c["dt_et"])
        by_hour[str(cls["hour"])].append(c)
        by_weekday[str(cls["weekday"])].append(c)
        by_session[cls["session"]].append(c)
        by_day_type[cls["day_type"]].append(c)
        by_session_day_type[f"{cls['session']}|{cls['day_type']}"].append(c)

    stats = {
        "schema_version": SCHEMA_VERSION,
        "source": source or {},
        "overall": _summarize(candles),
        "by_hour": {k: _summarize(v) for k, v in by_hour.items()},
        "by_weekday": {
            k: {**_summarize(v), "weekday_name": WEEKDAY_NAMES[int(k)]}
            for k, v in by_weekday.items()},
        "by_session": {k: _summarize(v) for k, v in by_session.items()},
        "by_day_type": {k: _summarize(v) for k, v in by_day_type.items()},
        "by_session_day_type": {
            k: _summarize(v) for k, v in by_session_day_type.items()},
    }
    return stats


def _csv_fingerprint(csv_path: str) -> str:
    h = hashlib.sha256()
    with open(csv_path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


_STATS_MEMO = {}


def _is_live_cache(cache_path) -> bool:
    return bool(cache_path) and os.path.abspath(cache_path) == os.path.abspath(DEFAULT_CACHE)


def load_session_stats(csv_path: str = DEFAULT_CSV,
                       cache_path: str = DEFAULT_CACHE,
                       use_cache: bool = True,
                       write_cache: bool = True) -> dict:
    """Load session stats, integrity-gated for the LIVE cache (F1).

    Live cache (DEFAULT_CACHE): a valid cached file is returned as-is --
    frozen values stay effective and the bot never rewrites it, even if
    the CSV fingerprint changed. Recompute (use_cache=False, i.e.
    --rebuild-stats, or missing/corrupt live cache) writes live ONLY if
    authorized via integrity_gate (scope=session_stats_rebuild, audit-
    logged); otherwise the recomputed stats go to
    session_stats.json.staging and are returned for display/research
    while the live file is untouched.
    Non-live cache paths (custom/temp research): previous behavior --
    cache hit on CSV sha256, else recompute + rewrite that cache.
    Raises only if the CSV itself is unreadable (and no valid live
    cache exists to fall back on)."""
    live = _is_live_cache(cache_path)
    if use_cache:
        try:
            _cs, _ks = os.stat(csv_path), os.stat(cache_path)
            _key = (csv_path, _cs.st_mtime_ns, _cs.st_size,
                    cache_path, _ks.st_mtime_ns, _ks.st_size, live)
        except OSError:
            _key = None
        if _key is not None and _key in _STATS_MEMO:
            return _STATS_MEMO[_key]
    else:
        _key = None
    cached = None
    if cache_path and os.path.exists(cache_path):
        try:
            with open(cache_path) as f:
                _c = json.load(f)
            if _c.get("schema_version") == SCHEMA_VERSION:
                cached = _c
        except (OSError, ValueError):
            cached = None
    fingerprint = None
    try:
        fingerprint = _csv_fingerprint(csv_path)
    except OSError:
        if live and cached is not None:
            return cached  # frozen live stats survive a missing CSV
        raise
    if use_cache and cached is not None:
        if live:
            # Frozen live input: never auto-rewrite, never silently move
            # to recomputed values. Authorized --rebuild-stats is the
            # only path that updates it.
            if cached.get("source", {}).get("sha256") != fingerprint:
                print("session_feature: live session_stats.json frozen "
                      "(CSV fingerprint differs; authorized "
                      "--rebuild-stats required to update)",
                      file=sys.stderr)
            if _key is not None:
                _STATS_MEMO.clear(); _STATS_MEMO[_key] = cached
            return cached
        if cached.get("source", {}).get("sha256") == fingerprint:
            if _key is not None:
                _STATS_MEMO.clear(); _STATS_MEMO[_key] = cached
            return cached

    candles = load_candles(csv_path)
    source = {
        "csv_name": os.path.basename(csv_path),
        "sha256": fingerprint,
        "rows": len(candles),
        "first_ts_utc": candles[0]["ts_utc"].isoformat() if candles else None,
        "last_ts_utc": candles[-1]["ts_utc"].isoformat() if candles else None,
        "up_definition": "close >= open (candle start time, ET grouping)",
    }
    stats = compute_session_stats(candles, source=source)
    if write_cache and cache_path:
        text = json.dumps(stats, indent=2, sort_keys=True) + "\n"
        try:
            if live:
                base_dir = os.path.dirname(os.path.abspath(cache_path))
                authorized, reason, written = _gate.write_gated(
                    base_dir, _gate.SCOPE_SESSION_STATS,
                    {cache_path: text}, detail={"csv": csv_path})
                if not authorized:
                    print(f"session_feature: STAGING ONLY (live "
                          f"session_stats.json untouched): {reason}; "
                          f"wrote {written}", file=sys.stderr)
            else:
                _gate.atomic_write(cache_path, text)
        except OSError:
            pass  # cache is an optimization, not a requirement
    return stats


# --------------------------------------------------------------------------
# Direction nudge
# --------------------------------------------------------------------------

def _nudge_component(rate, n, overall_rate, weight, shrink_k,
                     use_shrinkage, use_stability):
    if rate is None or not n:
        return {"rate": rate, "n": n or 0, "dev_points": 0.0, "z": 0.0,
                "shrink": 0.0, "stability": 0.0, "weight": weight,
                "points": 0.0}
    dev_points = 100.0 * (rate - overall_rate)
    shrink = n / (n + shrink_k) if use_shrinkage else 1.0
    se = math.sqrt(max(overall_rate * (1.0 - overall_rate), 1e-12) / n)
    z = abs(rate - overall_rate) / se
    stability = z / (z + 1.0) if use_stability else 1.0
    return {
        "rate": rate, "n": n,
        "dev_points": round(dev_points, 4),
        "z": round(z, 3),
        "shrink": round(shrink, 4),
        "stability": round(stability, 4),
        "weight": weight,
        "points": weight * dev_points * shrink * stability,
    }


def direction_nudge(stats: dict, hour: int, weekday: int, session: str,
                    cap_points: float = NUDGE_CAP_POINTS,
                    shrink_k: float = NUDGE_SHRINK_K,
                    weights: dict | None = None,
                    use_shrinkage: bool = True,
                    use_stability: bool = True) -> dict:
    """Capped direction nudge in probability points (see module docstring).

    ``weights`` may override NUDGE_WEIGHTS (backtest variants use this for
    hour-only / weekday-only / session-only). Returns
    {points, raw_points, cap_points, components{hour,session,weekday}}.
    """
    weights = {**NUDGE_WEIGHTS, **(weights or {})}
    overall_rate = stats["overall"]["up_rate"]
    cells = {
        "hour": stats["by_hour"][str(hour)],
        "session": stats["by_session"][session],
        "weekday": stats["by_weekday"][str(weekday)],
    }
    components = {
        name: _nudge_component(cell["up_rate"], cell["n"], overall_rate,
                               weights[name], shrink_k,
                               use_shrinkage, use_stability)
        for name, cell in cells.items()
    }
    raw = sum(c["points"] for c in components.values())
    for c in components.values():
        c["points"] = round(c["points"], 4)
    return {
        "points": round(max(-cap_points, min(cap_points, raw)), 4),
        "raw_points": round(raw, 4),
        "cap_points": cap_points,
        "components": components,
    }


# --------------------------------------------------------------------------
# Coordinator-facing context
# --------------------------------------------------------------------------

def session_context(now_et: datetime | None = None,
                    stats: dict | None = None,
                    csv_path: str = DEFAULT_CSV,
                    cache_path: str = DEFAULT_CACHE) -> dict:
    """Session/time context for a moment (default: now ET).

    Pass ``stats`` to avoid disk I/O (e.g. loaded once at bot startup).
    Naive ``now_et`` is treated as ET wall time; aware input is converted.

    Key fields for integration:
      session, day_type, is_weekend, weekday, weekday_name, hour, minute
      overall_up_rate, hour_up_rate, weekday_up_rate, session_up_rate
      n_overall, n_hour, n_weekday, n_session, n_session_day_type
      median_abs_move_pct, p90_abs_move_pct   (session x day-type cell)
      expected_vol_ratio                       (sigma multiplier vs overall)
      vol_tempering_factor                     (multiply p-0.5 / score by)
      direction_nudge_points                   (pp to add to P(Up), +-1.5 cap;
                                                only if backtest verdict allows)
      direction_nudge_components, interpretation, warnings
    """
    now = _to_et(now_et) if now_et is not None else datetime.now(ET)
    if stats is None:
        stats = load_session_stats(csv_path=csv_path, cache_path=cache_path)

    cls = classify_session(now)
    overall = stats["overall"]
    hour_cell = stats["by_hour"][str(cls["hour"])]
    weekday_cell = stats["by_weekday"][str(cls["weekday"])]
    session_cell = stats["by_session"][cls["session"]]
    cell_key = f"{cls['session']}|{cls['day_type']}"
    cell = stats["by_session_day_type"][cell_key]
    vol_cell = cell if (cell["n"] or 0) >= MIN_CELL_N_FOR_VOL else session_cell
    vol_cell_name = cell_key if vol_cell is cell else cls["session"]

    overall_median = overall["median_abs_move_pct"]
    vol_ratio = (vol_cell["median_abs_move_pct"] / overall_median
                 if vol_cell["median_abs_move_pct"] and overall_median else 1.0)
    tempering = max(0.80, min(1.15, 1.0 / math.sqrt(vol_ratio)))

    nudge = direction_nudge(stats, cls["hour"], cls["weekday"], cls["session"])

    warnings = []
    if cls["is_weekend"]:
        warnings.append("Weekend: US-hours vol base rates are far below "
                        "weekday; session x day-type cell used for vol.")
    if vol_cell is session_cell and cell["n"]:
        warnings.append(f"Vol cell {cell_key} n={cell['n']} < "
                        f"{MIN_CELL_N_FOR_VOL}; pooled session vol used.")

    interpretation = (
        f"{cls['weekday_name']} {now:%H:%M} ET, {cls['session']} "
        f"({cls['day_type']}): hour up {hour_cell['up_rate']:.1%} "
        f"(n={hour_cell['n']}), session up {session_cell['up_rate']:.1%} "
        f"(n={session_cell['n']}), weekday up {weekday_cell['up_rate']:.1%} "
        f"(n={weekday_cell['n']}) vs {overall['up_rate']:.1%} overall; "
        f"typical |move| {vol_cell['median_abs_move_pct']:.3f}% "
        f"(p90 {vol_cell['p90_abs_move_pct']:.3f}%), "
        f"{vol_ratio:.2f}x overall vol; direction nudge "
        f"{nudge['points']:+.2f}pp (cap +-{NUDGE_CAP_POINTS})."
    )

    return {
        "now_et": now.isoformat(),
        "session": cls["session"],
        "day_type": cls["day_type"],
        "is_weekend": cls["is_weekend"],
        "weekday": cls["weekday"],
        "weekday_name": cls["weekday_name"],
        "hour": cls["hour"],
        "minute": now.minute,
        "overall_up_rate": overall["up_rate"],
        "hour_up_rate": hour_cell["up_rate"],
        "weekday_up_rate": weekday_cell["up_rate"],
        "session_up_rate": session_cell["up_rate"],
        "n_overall": overall["n"],
        "n_hour": hour_cell["n"],
        "n_weekday": weekday_cell["n"],
        "n_session": session_cell["n"],
        "n_session_day_type": cell["n"],
        "median_abs_move_pct": vol_cell["median_abs_move_pct"],
        "p90_abs_move_pct": vol_cell["p90_abs_move_pct"],
        "vol_cell": vol_cell_name,
        "session_median_abs_move_pct": session_cell["median_abs_move_pct"],
        "session_p90_abs_move_pct": session_cell["p90_abs_move_pct"],
        "hour_median_abs_move_pct": hour_cell["median_abs_move_pct"],
        "overall_median_abs_move_pct": overall_median,
        "overall_p90_abs_move_pct": overall["p90_abs_move_pct"],
        "expected_vol_ratio": round(vol_ratio, 4),
        "vol_tempering_factor": round(tempering, 4),
        "direction_nudge_points": nudge["points"],
        "direction_nudge_raw_points": nudge["raw_points"],
        "direction_nudge_cap_points": NUDGE_CAP_POINTS,
        "direction_nudge_components": nudge["components"],
        "direction_nudge_formula": (
            "clamp(sum_i w_i * 100*(rate_i-overall) * n_i/(n_i+1000) "
            "* z_i/(z_i+1), -1.5, +1.5) pp; w={hour:.45, session:.25, "
            "weekday:.15}; z_i=|rate_i-overall|/sqrt(overall*(1-overall)/n_i)"),
        "interpretation": interpretation,
        "warnings": warnings,
        "stats_source": stats.get("source", {}),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--at", help="ISO timestamp (naive = ET); default now ET")
    ap.add_argument("--csv", default=DEFAULT_CSV)
    ap.add_argument("--cache", default=DEFAULT_CACHE)
    ap.add_argument("--rebuild-stats", action="store_true",
                    help="recompute stats; live cache written only if "
                         "integrity-authorized, else .staging (F1)")
    args = ap.parse_args(argv)
    stats = load_session_stats(csv_path=args.csv, cache_path=args.cache,
                               use_cache=not args.rebuild_stats)
    now = datetime.fromisoformat(args.at) if args.at else None
    print(json.dumps(session_context(now, stats=stats), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
