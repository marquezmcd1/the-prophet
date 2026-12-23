#!/usr/bin/env python3
"""
Prophet auto-updater — Option B companion.

Polls Kalshi for recently settled KXBTC15M windows, appends graded rows
to decisive-call-log.md, and refreshes the running tally.

Paper only. No credentials. Idempotent.

Usage:
  python auto_updater.py          # run once
  python auto_updater.py --loop   # run forever (every 60s)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

BOT_DIR = Path(__file__).resolve().parent / "bot"
LOG = BOT_DIR / "decisive-call-log.md"
STATE = BOT_DIR / "auto_updater_state.json"
ET = ZoneInfo("America/New_York")
KALSHI = "https://api.elections.kalshi.com/trade-api/v2/markets"


def _get_json(url: str, timeout: int = 12) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def load_state() -> dict:
    if STATE.exists():
        try:
            return json.loads(STATE.read_text())
        except Exception:
            pass
    return {"seen": [], "last_run": None}


def save_state(st: dict):
    STATE.write_text(json.dumps(st, indent=2))


def fetch_recent_settled(limit: int = 20) -> list[dict]:
    url = f"{KALSHI}?series_ticker=KXBTC15M&status=settled&limit={limit}"
    data = _get_json(url)
    return data.get("markets") or []


def parse_existing_tickers(text: str) -> set[str]:
    return set(re.findall(r"KXBTC15M-[A-Z0-9-]+", text))


def result_to_direction(result: str) -> str:
    r = (result or "").lower()
    if r in ("yes", "up"):
        return "UP"
    if r in ("no", "down"):
        return "DOWN"
    return "UNKNOWN"


def append_graded_row(ticker: str, result: str, close_time: str | None) -> bool:
    """Append a minimal graded row if the ticker is not already in the log.
    Returns True if a row was added.
    """
    if not LOG.exists():
        return False
    text = LOG.read_text(encoding="utf-8", errors="replace")
    if ticker in parse_existing_tickers(text):
        return False

    direction = result_to_direction(result)
    # Best-effort window label from close_time
    try:
        close_dt = datetime.fromisoformat(close_time.replace("Z", "+00:00")).astimezone(ET) if close_time else datetime.now(ET)
    except Exception:
        close_dt = datetime.now(ET)
    open_dt = close_dt.replace(minute=(close_dt.minute // 15) * 15, second=0, microsecond=0)
    window = f"{open_dt.strftime('%-I:%M')}-{close_dt.strftime('%-I:%M %p')}"

    # Minimal row — we don't have the original call details here, so mark them as recorded-by-updater
    row = (
        f"| {close_dt.strftime('%Y-%m-%d %H:%M')} | {window} | {ticker} | "
        f"— | — | — | — | — | — | — | {direction} | graded-by-updater |\n"
    )

    # Insert before the last audit section if present, else append
    lines = text.splitlines(keepends=True)
    insert_at = len(lines)
    for i, line in enumerate(lines):
        if line.startswith("## Decisive log auto-sync") or line.startswith("- decisive_log_sync"):
            insert_at = i
            break
    lines.insert(insert_at, row)

    # Refresh running tally in the header (best-effort)
    new_text = "".join(lines)
    # Count right/wrong from table rows
    rights = len(re.findall(r"\| right \|", new_text, re.I))
    wrongs = len(re.findall(r"\| wrong \|", new_text, re.I))
    # Also count the new graded-by-updater as neither for now
    header_line = None
    for i, line in enumerate(lines):
        if "Running tally:" in line:
            header_line = i
            break
    if header_line is not None:
        lines[header_line] = f"Running tally: {rights} right / {wrongs} wrong (auto-updater refreshed)\n"

    LOG.write_text("".join(lines), encoding="utf-8")
    return True


def update_pending_rows(markets: list[dict]) -> int:
    """Fill pending Actual/Right-Wrong cells for tickers that already exist in the log.
    Returns number of rows updated.
    """
    if not LOG.exists():
        return 0
    text = LOG.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines(keepends=True)
    by_ticker = {m.get("ticker"): m for m in markets if m.get("ticker")}
    updated = 0

    for i, line in enumerate(lines):
        if not line.startswith("|") or "pending" not in line.lower():
            continue
        m = re.search(r"(KXBTC15M-[A-Z0-9-]+)", line)
        if not m:
            continue
        ticker = m.group(1)
        market = by_ticker.get(ticker)
        if not market or not market.get("result"):
            continue
        direction = result_to_direction(market["result"])
        # Replace the last two cells (Actual result | Right/Wrong)
        parts = [p.strip() for p in line.strip().strip("|").split("|")]
        if len(parts) < 12:
            continue
        # We don't know the original call here, so we can only mark the settlement result.
        # Right/Wrong stays "pending" unless we can match a call (we can't in this minimal version).
        parts[10] = direction
        # leave parts[11] as-is if it was pending, or set to "settled"
        if parts[11].lower() == "pending":
            parts[11] = "settled"
        new_line = "| " + " | ".join(parts) + " |\n"
        lines[i] = new_line
        updated += 1

    if updated:
        LOG.write_text("".join(lines), encoding="utf-8")
    return updated


def run_once() -> dict:
    st = load_state()
    try:
        markets = fetch_recent_settled(40)
    except Exception as e:
        return {"ok": False, "error": str(e), "updated": 0, "added": 0}

    updated = update_pending_rows(markets)
    # Optionally append brand-new settled windows that are missing entirely
    added = 0
    existing = parse_existing_tickers(LOG.read_text(encoding="utf-8", errors="replace") if LOG.exists() else "")
    for m in markets:
        ticker = m.get("ticker")
        if not ticker or ticker in existing:
            continue
        if append_graded_row(ticker, m.get("result") or "", m.get("close_time")):
            added += 1
            existing.add(ticker)

    st["last_run"] = datetime.now(timezone.utc).isoformat()
    st["last_updated"] = updated
    st["last_added"] = added
    save_state(st)
    return {"ok": True, "updated": updated, "added": added, "checked": len(markets)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", action="store_true", help="Run forever, polling every 60s")
    ap.add_argument("--interval", type=int, default=60)
    args = ap.parse_args()

    if not args.loop:
        print(json.dumps(run_once(), indent=2))
        return

    print("Auto-updater looping (Ctrl-C to stop)…")
    while True:
        res = run_once()
        print(datetime.now(ET).strftime("%H:%M:%S"), res)
        time.sleep(max(30, args.interval))


if __name__ == "__main__":
    main()
