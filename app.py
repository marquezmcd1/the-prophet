#!/usr/bin/env python3
"""
The Prophet — Live Streamlit Dashboard
Full view + Research tab (Polars-powered rolling accuracy & calibration).
Paper only. Reads public market data. Auto-refreshes.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import polars as pl
import streamlit as st

# ---------------------------------------------------------------------------
# Paths & constants
# ---------------------------------------------------------------------------
ROOT = Path(__file__).resolve().parent
BOT_DIR = ROOT / "bot"
BOT_SCRIPT = BOT_DIR / "kalshi_signal_bot.py"
DECISIVE_LOG = BOT_DIR / "decisive-call-log.md"
ET = ZoneInfo("America/New_York")

REFRESH_SECONDS = 12

st.set_page_config(
    page_title="The Prophet",
    page_icon="🔮",
    layout="wide",
    initial_sidebar_state="collapsed",
)

# ---------------------------------------------------------------------------
# Dark / crystal-ball theme
# ---------------------------------------------------------------------------
st.markdown(
    """
<style>
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');

    html, body, [class*="css"] {
        font-family: 'Inter', system-ui, sans-serif;
    }
    .stApp {
        background: linear-gradient(165deg, #0a0a0f 0%, #12101a 40%, #0d0b14 100%);
        color: #e8e6f0;
    }
    header[data-testid="stHeader"] { background: transparent; }
    .block-container { padding-top: 1.2rem; padding-bottom: 2rem; max-width: 1140px; }

    .prophet-card {
        background: rgba(28, 22, 42, 0.85);
        border: 1px solid rgba(140, 100, 220, 0.25);
        border-radius: 16px;
        padding: 1.25rem 1.4rem;
        margin-bottom: 1rem;
        box-shadow: 0 4px 24px rgba(0,0,0,0.35);
    }
    .hero-card {
        background: linear-gradient(145deg, rgba(45, 30, 70, 0.95), rgba(20, 15, 35, 0.95));
        border: 1px solid rgba(160, 110, 255, 0.35);
        border-radius: 20px;
        padding: 1.6rem 1.8rem;
        margin-bottom: 1.2rem;
        text-align: center;
    }
    .prob-big {
        font-size: 2.8rem;
        font-weight: 700;
        letter-spacing: -0.02em;
        line-height: 1.1;
    }
    .up-color { color: #4ade80; }
    .down-color { color: #f87171; }
    .muted { color: #9ca3af; font-size: 0.9rem; }
    .label {
        color: #a78bfa;
        font-size: 0.75rem;
        text-transform: uppercase;
        letter-spacing: 0.08em;
        font-weight: 600;
    }
    .grade-pill {
        display: inline-block;
        padding: 0.25rem 0.75rem;
        border-radius: 999px;
        font-weight: 600;
        font-size: 0.95rem;
    }
    .grade-A { background: #166534; color: #bbf7d0; }
    .grade-B { background: #1e3a5f; color: #93c5fd; }
    .grade-C { background: #713f12; color: #fde68a; }
    .grade-D { background: #3f3f46; color: #d4d4d8; }
    .rec-pill {
        display: inline-block;
        padding: 0.4rem 1.1rem;
        border-radius: 10px;
        font-weight: 700;
        font-size: 1.05rem;
        margin-top: 0.5rem;
    }
    .rec-buy { background: #14532d; color: #86efac; border: 1px solid #22c55e; }
    .rec-wait { background: #1e1b4b; color: #c4b5fd; border: 1px solid #8b5cf6; }
    .rec-notrade { background: #3f1d1d; color: #fca5a5; border: 1px solid #ef4444; }
    .metric-row {
        display: flex;
        justify-content: space-around;
        flex-wrap: wrap;
        gap: 0.8rem;
        margin-top: 1rem;
    }
    .metric { text-align: center; min-width: 90px; }
    .metric .val { font-size: 1.25rem; font-weight: 600; }
    .section-title {
        font-size: 0.85rem;
        text-transform: uppercase;
        letter-spacing: 0.07em;
        color: #a78bfa;
        margin-bottom: 0.6rem;
        font-weight: 600;
    }
</style>
""",
    unsafe_allow_html=True,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def fmt_pct(v) -> str:
    try:
        return f"{float(v):.1f}%"
    except Exception:
        return "—"


def fmt_usd(v) -> str:
    try:
        return f"${float(v):,.2f}"
    except Exception:
        return "—"


def fmt_cents(v) -> str:
    try:
        return f"{float(v):.1f}¢"
    except Exception:
        return "—"


def grade_class(g: str) -> str:
    g = (g or "D").upper()[:1]
    return f"grade-{g}" if g in "ABCD" else "grade-D"


def rec_class(rec: str) -> str:
    r = (rec or "").upper()
    if "BUY" in r or "SELL" in r:
        return "rec-buy"
    if "NO TRADE" in r or "NO_TRADE" in r:
        return "rec-notrade"
    return "rec-wait"


def seconds_to_mmss(s) -> str:
    try:
        s = max(0, int(float(s)))
        return f"{s // 60}:{s % 60:02d}"
    except Exception:
        return "—"


# ---------------------------------------------------------------------------
# Auto-updater hook (Option B)
# ---------------------------------------------------------------------------
UPDATER = ROOT / "auto_updater.py"

@st.cache_data(ttl=30, show_spinner=False)
def maybe_run_updater() -> dict:
    """Run the companion updater at most once per 30s (via cache)."""
    if not UPDATER.exists():
        return {"ok": False, "skipped": True}
    try:
        result = subprocess.run(
            [sys.executable, str(UPDATER)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=20,
        )
        if result.returncode == 0:
            try:
                return json.loads(result.stdout or "{}")
            except Exception:
                return {"ok": True, "raw": (result.stdout or "")[:200]}
        return {"ok": False, "error": (result.stderr or "")[:200]}
    except Exception as e:
        return {"ok": False, "error": str(e)}
@st.cache_data(ttl=8, show_spinner=False)
def fetch_snapshot() -> dict:
    if not BOT_SCRIPT.exists():
        return {"error": f"Bot script not found at {BOT_SCRIPT}"}
    try:
        env = os.environ.copy()
        env["PROPHET_NO_WRITE"] = "1"
        result = subprocess.run(
            [sys.executable, str(BOT_SCRIPT), "--once"],
            cwd=str(BOT_DIR),
            capture_output=True,
            text=True,
            timeout=45,
            env=env,
        )
        out = result.stdout or ""
        if result.returncode != 0 and not out.strip().startswith("{"):
            return {"error": f"Bot exited {result.returncode}: {(result.stderr or '')[:400]}"}
        start = out.find("{")
        if start < 0:
            return {"error": "No JSON in bot output"}
        obj, _ = json.JSONDecoder().raw_decode(out[start:])
        return obj
    except subprocess.TimeoutExpired:
        return {"error": "Bot timed out (>45s)"}
    except Exception as e:
        return {"error": str(e)}


# ---------------------------------------------------------------------------
# Polars decisive-call log
# ---------------------------------------------------------------------------
@st.cache_data(ttl=20, show_spinner=False)
def load_decisive_df() -> pl.DataFrame:
    """Parse the markdown table into a typed Polars DataFrame.
    Also extracts hour-of-day and best-effort grade from narrative lines.
    """
    if not DECISIVE_LOG.exists():
        return pl.DataFrame()

    text = DECISIVE_LOG.read_text(encoding="utf-8", errors="replace")
    rows: list[dict] = []

    # Pre-extract grade by ticker from narrative lines
    grade_by_ticker: dict[str, str] = {}
    for line in text.splitlines():
        if "Grade" in line and "KXBTC15M" in line:
            m = re.search(r"(KXBTC15M-[A-Z0-9-]+).*?Grade ([ABCD])", line)
            if m:
                grade_by_ticker[m.group(1)] = m.group(2)

    for line in text.splitlines():
        if not line.startswith("|"):
            continue
        if "Checked" in line or re.match(r"^\|\s*-+", line):
            continue
        parts = [p.strip() for p in line.strip().strip("|").split("|")]
        if len(parts) < 12:
            continue
        try:
            conf_raw = parts[6].replace("%", "").strip()
            flip_raw = parts[7].split()[0].replace("%", "") if parts[7] else ""
            ask_raw = re.sub(r"[^\d.]", "", parts[8]) or None
            max_raw = re.sub(r"[^\d.]", "", parts[9]) or None
            outcome = parts[11].strip().lower()
            if outcome not in ("right", "wrong", "pending"):
                if "right" in outcome:
                    outcome = "right"
                elif "wrong" in outcome:
                    outcome = "wrong"
                else:
                    outcome = "pending"

            ticker = parts[2]
            checked = parts[0]
            # extract hour from "YYYY-MM-DD HH:MM"
            hour = None
            try:
                hour = int(checked.split()[1].split(":")[0]) if " " in checked else None
            except Exception:
                hour = None

            rows.append(
                {
                    "checked": checked,
                    "window": parts[1],
                    "ticker": ticker,
                    "target": float(parts[3]) if parts[3] else None,
                    "spot": float(parts[4]) if parts[4] else None,
                    "call": parts[5].upper(),
                    "confidence": float(conf_raw) if conf_raw else None,
                    "flip_risk": float(flip_raw) if flip_raw else None,
                    "ask_cents": float(ask_raw) if ask_raw else None,
                    "max_price_cents": float(max_raw) if max_raw else None,
                    "result": parts[10].upper() if parts[10] else None,
                    "outcome": outcome,
                    "hour": hour,
                    "grade": grade_by_ticker.get(ticker),
                }
            )
        except Exception:
            continue

    if not rows:
        return pl.DataFrame()

    df = pl.DataFrame(rows)
    df = df.with_columns(
        pl.col("checked")
        .str.strptime(pl.Datetime, format="%Y-%m-%d %H:%M", strict=False)
        .alias("checked_dt")
    ).sort("checked_dt")
    return df


def research_stats(df: pl.DataFrame) -> dict:
    """Compute summary + rolling accuracy + hour/grade/Brier/$5 with Polars."""
    if df.is_empty():
        return {}

    graded = df.filter(pl.col("outcome").is_in(["right", "wrong"]))
    n = graded.height
    if n == 0:
        return {"n_graded": 0}

    correct = graded.filter(pl.col("outcome") == "right").height
    acc = correct / n
    avg_conf = graded["confidence"].mean()

    by_call = (
        graded.group_by("call")
        .agg(
            pl.len().alias("n"),
            (pl.col("outcome") == "right").mean().alias("accuracy"),
            pl.col("confidence").mean().alias("avg_confidence"),
        )
        .sort("call")
    )

    # confidence buckets (with calibration gap)
    buckets = (
        graded.with_columns(
            pl.when(pl.col("confidence") < 55)
            .then(pl.lit("50-55"))
            .when(pl.col("confidence") < 65)
            .then(pl.lit("55-65"))
            .when(pl.col("confidence") < 75)
            .then(pl.lit("65-75"))
            .when(pl.col("confidence") < 85)
            .then(pl.lit("75-85"))
            .otherwise(pl.lit("85+"))
            .alias("bucket")
        )
        .group_by("bucket")
        .agg(
            pl.len().alias("n"),
            (pl.col("outcome") == "right").mean().alias("accuracy"),
            pl.col("confidence").mean().alias("avg_conf"),
        )
        .with_columns(
            ((pl.col("avg_conf") / 100.0) - pl.col("accuracy")).alias("gap")
        )
        .sort("bucket")
    )

    # ECE from the confidence buckets
    total_n = buckets["n"].sum()
    ece = None
    if total_n and total_n > 0:
        ece = (
            buckets
            .with_columns(
                (pl.col("n") / total_n * pl.col("gap").abs()).alias("weighted_abs_gap")
            )
            .select(pl.col("weighted_abs_gap").sum())
            .item()
        )

    # confidence bucket × direction
    bucket_x_dir = (
        graded.with_columns(
            pl.when(pl.col("confidence") < 55)
            .then(pl.lit("50-55"))
            .when(pl.col("confidence") < 65)
            .then(pl.lit("55-65"))
            .when(pl.col("confidence") < 75)
            .then(pl.lit("65-75"))
            .when(pl.col("confidence") < 85)
            .then(pl.lit("75-85"))
            .otherwise(pl.lit("85+"))
            .alias("bucket")
        )
        .group_by(["bucket", "call"])
        .agg(
            pl.len().alias("n"),
            (pl.col("outcome") == "right").mean().alias("accuracy"),
            pl.col("confidence").mean().alias("avg_conf"),
        )
        .sort(["bucket", "call"])
    )

    # by hour of day
    by_hour = (
        graded.filter(pl.col("hour").is_not_null())
        .group_by("hour")
        .agg(
            pl.len().alias("n"),
            (pl.col("outcome") == "right").mean().alias("accuracy"),
            pl.col("confidence").mean().alias("avg_confidence"),
        )
        .sort("hour")
    )

    # by grade (best-effort from narrative) — only show grades with n≥30
    by_grade = (
        graded.filter(pl.col("grade").is_not_null())
        .group_by("grade")
        .agg(
            pl.len().alias("n"),
            (pl.col("outcome") == "right").mean().alias("accuracy"),
            pl.col("confidence").mean().alias("avg_confidence"),
        )
        .filter(pl.col("n") >= 30)
        .sort("grade")
    )

    # hour × direction (for heatmap-style table)
    hour_x_dir = (
        graded.filter(pl.col("hour").is_not_null())
        .group_by(["hour", "call"])
        .agg(
            pl.len().alias("n"),
            (pl.col("outcome") == "right").mean().alias("accuracy"),
        )
        .sort(["hour", "call"])
    )

    # Brier score: mean((p - y)^2) where p = confidence/100, y=1 if right
    brier = (
        graded.with_columns(
            (pl.col("confidence") / 100.0).alias("p"),
            (pl.col("outcome") == "right").cast(pl.Float64).alias("y"),
        )
        .with_columns(((pl.col("p") - pl.col("y")) ** 2).alias("brier_term"))
        .select(pl.col("brier_term").mean().alias("brier"))
        .item()
    )

    # fee-adjusted $5 book
    # Kalshi taker fee ≈ 0.07 * p * (1-p) per contract (from bot code)
    # contracts = floor(5 / ask); cost = contracts * ask + fee; payout = contracts if right else 0
    five_dollar = (
        graded.filter(pl.col("ask_cents").is_not_null() & (pl.col("ask_cents") > 0) & (pl.col("ask_cents") < 100))
        .with_columns(
            (pl.col("ask_cents") / 100.0).alias("ask"),
            (pl.col("outcome") == "right").cast(pl.Float64).alias("hit"),
        )
        .with_columns(
            ((5.0 / pl.col("ask")).floor().cast(pl.Int32)).alias("contracts"),
        )
        .with_columns(
            (0.07 * pl.col("ask") * (1.0 - pl.col("ask"))).alias("fee_per_contract"),
        )
        .with_columns(
            (pl.col("contracts") * pl.col("fee_per_contract")).alias("total_fee"),
            (pl.col("contracts") * pl.col("ask")).alias("premium"),
        )
        .with_columns(
            pl.when(pl.col("hit") == 1)
            .then(pl.col("contracts") * 1.0 - pl.col("premium") - pl.col("total_fee"))
            .otherwise(-pl.col("premium") - pl.col("total_fee"))
            .alias("pnl")
        )
        .select(
            pl.col("pnl").sum().alias("total_pnl"),
            pl.col("pnl").mean().alias("avg_pnl"),
            pl.len().alias("n_trades"),
            (pl.col("pnl") > 0).mean().alias("win_rate_pnl"),
            pl.col("total_fee").sum().alias("total_fees"),
        )
    )

    # rolling accuracy (last N)
    rolling = (
        graded.with_columns(
            (pl.col("outcome") == "right").cast(pl.Float64).alias("hit")
        )
        .with_columns(
            pl.col("hit").rolling_mean(window_size=20, min_samples=5).alias("roll_20"),
            pl.col("hit").rolling_mean(window_size=50, min_samples=10).alias("roll_50"),
        )
        .select(["checked", "call", "confidence", "outcome", "roll_20", "roll_50"])
        .tail(40)
    )

    return {
        "n_graded": n,
        "correct": correct,
        "accuracy": acc,
        "avg_confidence": avg_conf,
        "calibration_gap": (avg_conf / 100.0) - acc if avg_conf is not None else None,
        "brier": brier,
        "ece": ece,
        "by_call": by_call,
        "buckets": buckets,
        "bucket_x_dir": bucket_x_dir,
        "by_hour": by_hour,
        "by_grade": by_grade,
        "hour_x_dir": hour_x_dir,
        "five_dollar": five_dollar,
        "rolling": rolling,
        "pending": df.filter(pl.col("outcome") == "pending").height,
    }


# ---------------------------------------------------------------------------
# UI sections — Live
# ---------------------------------------------------------------------------
def render_header(snap: dict):
    sig = snap.get("signal") or {}
    version = sig.get("bot_version") or "—"
    tagline = sig.get("tagline") or "Earning the name, one graded call at a time"
    st.markdown(
        f"""
        <div style="display:flex; justify-content:space-between; align-items:baseline; margin-bottom:0.6rem;">
            <div>
                <span style="font-size:1.6rem; font-weight:700;">🔮 The Prophet</span>
                <span class="muted" style="margin-left:0.6rem;">v{version}</span>
            </div>
            <div class="muted">{tagline}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def render_hero(snap: dict):
    sig = snap.get("signal") or {}
    kalshi = snap.get("kalshi") or {}
    pred = sig.get("prediction") or {}
    strength = sig.get("signal_strength") or {}
    direction = (pred.get("direction") or "—").upper()
    up = pred.get("up_pct")
    down = pred.get("down_pct")
    grade = (strength.get("grade") or "D").upper()
    grade_label = strength.get("label") or ""
    final_rec = sig.get("final_recommendation") or sig.get("recommendation") or "—"
    flip = sig.get("flip_risk_pct")
    flip_label = sig.get("flip_risk_label") or ""
    minutes_left = sig.get("minutes_left")
    secs = kalshi.get("seconds_remaining")
    ticker = kalshi.get("market_ticker") or "—"
    target = kalshi.get("opening_target") or sig.get("target")
    spot = sig.get("spot") or (snap.get("bitcoin") or {}).get("price")
    dir_class = "up-color" if direction == "UP" else "down-color" if direction == "DOWN" else ""

    st.markdown(
        f"""
        <div class="hero-card">
            <div class="label">Current window · {ticker}</div>
            <div class="prob-big {dir_class}" style="margin:0.4rem 0 0.15rem;">
                {direction} {fmt_pct(up if direction == 'UP' else down)}
            </div>
            <div style="font-size:1.1rem; margin-bottom:0.4rem;">
                <span class="up-color">UP {fmt_pct(up)}</span>
                <span class="muted"> · </span>
                <span class="down-color">DOWN {fmt_pct(down)}</span>
            </div>
            <span class="grade-pill {grade_class(grade)}">Grade {grade} · {grade_label}</span>
            <div>
                <span class="rec-pill {rec_class(final_rec)}">{final_rec}</span>
            </div>
            <div class="metric-row">
                <div class="metric">
                    <div class="label">Flip risk</div>
                    <div class="val">{fmt_pct(flip)} <span class="muted">{flip_label}</span></div>
                </div>
                <div class="metric">
                    <div class="label">Time left</div>
                    <div class="val">{seconds_to_mmss(secs) if secs is not None else (f"{minutes_left:.1f}m" if minutes_left else "—")}</div>
                </div>
                <div class="metric">
                    <div class="label">Spot (BRTI approx)</div>
                    <div class="val">{fmt_usd(spot)}</div>
                </div>
                <div class="metric">
                    <div class="label">Target</div>
                    <div class="val">{fmt_usd(target)}</div>
                </div>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def render_value(snap: dict):
    sig = snap.get("signal") or {}
    pv = sig.get("price_value") or {}
    yes = pv.get("YES") or {}
    no = pv.get("NO") or {}
    verdict = pv.get("verdict") or "—"

    st.markdown('<div class="prophet-card">', unsafe_allow_html=True)
    st.markdown('<div class="section-title">Value & price discipline</div>', unsafe_allow_html=True)
    c1, c2, c3 = st.columns(3)
    with c1:
        st.markdown("**YES (UP)**")
        st.write(f"Ask {fmt_cents(yes.get('ask_cents'))} · Max {fmt_cents(yes.get('max_acceptable_cents'))}")
        st.write(f"Break-even {fmt_cents(yes.get('break_even_cents'))} · EV {fmt_cents(yes.get('ev_at_ask_cents'))}")
        st.caption("Sufficient value" if yes.get("sufficient_value") else "Insufficient value")
    with c2:
        st.markdown("**NO (DOWN)**")
        st.write(f"Ask {fmt_cents(no.get('ask_cents'))} · Max {fmt_cents(no.get('max_acceptable_cents'))}")
        st.write(f"Break-even {fmt_cents(no.get('break_even_cents'))} · EV {fmt_cents(no.get('ev_at_ask_cents'))}")
        st.caption("Sufficient value" if no.get("sufficient_value") else "Insufficient value")
    with c3:
        st.markdown("**Verdict**")
        st.write(verdict)
    st.markdown("</div>", unsafe_allow_html=True)


def render_context(snap: dict):
    sig = snap.get("signal") or {}
    kalshi = snap.get("kalshi") or {}
    regime = sig.get("regime") or {}
    mr = sig.get("market_regime_v2") or {}
    buyers = sig.get("buyers_sellers") or "—"
    dist = sig.get("distance_pct")

    st.markdown('<div class="prophet-card">', unsafe_allow_html=True)
    st.markdown('<div class="section-title">Market context</div>', unsafe_allow_html=True)
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Distance to target", f"{dist:.2f}%" if dist is not None else "—")
    c2.metric("Regime", (mr.get("label") or regime.get("label") or "—").title())
    c3.metric("Order flow", buyers.title() if isinstance(buyers, str) else "—")
    c4.metric(
        "Yes / No ask",
        f"{fmt_cents((kalshi.get('yes_ask') or 0) * 100)} / {fmt_cents((kalshi.get('no_ask') or 0) * 100)}",
    )
    if regime.get("note"):
        st.caption(regime["note"])
    st.markdown("</div>", unsafe_allow_html=True)


def render_evidence(snap: dict):
    sig = snap.get("signal") or {}
    strength = sig.get("signal_strength") or {}
    cal = sig.get("calibration") or {}

    st.markdown('<div class="prophet-card">', unsafe_allow_html=True)
    st.markdown('<div class="section-title">Evidence & grade</div>', unsafe_allow_html=True)
    st.write(strength.get("explanation") or "—")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Evidence score", f"{strength.get('score', '—')}/100")
    c2.metric("Live graded windows", strength.get("evidence_n") or 0)
    c3.metric(
        "Agreement",
        f"{strength.get('agreement_score', 0):.2f}" if strength.get("agreement_score") is not None else "—",
    )
    c4.metric("Calibration pin", "VERIFIED" if cal.get("param_hash_verified") else cal.get("pin_status") or "—")
    st.markdown("</div>", unsafe_allow_html=True)


def render_disagreement(snap: dict):
    sig = snap.get("signal") or {}
    indicators = (sig.get("disagreement") or {}).get("indicators") or []
    if not indicators:
        return
    st.markdown('<div class="prophet-card">', unsafe_allow_html=True)
    st.markdown('<div class="section-title">What the indicators say</div>', unsafe_allow_html=True)
    rows = [
        {
            "Indicator": i.get("name"),
            "Signal": i.get("signal"),
            "Relation": ("✓ " if i.get("relation") == "supporting" else "✗ " if i.get("relation") == "contradicting" else "· ")
            + (i.get("relation") or ""),
            "Detail": (i.get("value") or "")[:90],
        }
        for i in indicators
    ]
    st.dataframe(rows, use_container_width=True, hide_index=True)
    st.markdown("</div>", unsafe_allow_html=True)


def render_explanation(snap: dict):
    sig = snap.get("signal") or {}
    expl = sig.get("explanation") or {}
    if not expl:
        return
    st.markdown('<div class="prophet-card">', unsafe_allow_html=True)
    st.markdown('<div class="section-title">Why this call</div>', unsafe_allow_html=True)
    if expl.get("why_direction"):
        st.write(expl["why_direction"])
    cols = st.columns(2)
    with cols[0]:
        st.markdown("**Supporting**")
        for item in (expl.get("supporting_evidence") or [])[:5]:
            st.write(f"• {item}")
    with cols[1]:
        st.markdown("**What could prove it wrong**")
        for item in (expl.get("what_could_make_wrong") or [])[:5]:
            st.write(f"• {item}")
    st.markdown("</div>", unsafe_allow_html=True)


def platt_shadow(df: pl.DataFrame) -> dict | None:
    """Display-only Platt scaling fit. Does not affect live probabilities."""
    try:
        import numpy as np
        from scipy.optimize import minimize
    except ImportError:
        return None

    g = df.filter(
        pl.col("outcome").is_in(["right", "wrong"]) & pl.col("confidence").is_not_null()
    )
    if g.height < 50:
        return None

    p = (g["confidence"] / 100.0).to_numpy()
    y = (g["outcome"] == "right").cast(pl.Float64).to_numpy()
    logit = np.log(np.clip(p, 1e-6, 1 - 1e-6) / (1 - np.clip(p, 1e-6, 1 - 1e-6)))

    def nll(params):
        A, B = params
        pred = 1 / (1 + np.exp(-(A * logit + B)))
        pred = np.clip(pred, 1e-6, 1 - 1e-6)
        return -np.mean(y * np.log(pred) + (1 - y) * np.log(1 - pred))

    res = minimize(lambda x: nll(x), [1.0, 0.0], method="Nelder-Mead")
    A, B = res.x
    raw_nll = nll([1.0, 0.0])
    return {
        "A": float(A),
        "B": float(B),
        "nll": float(res.fun),
        "raw_nll": float(raw_nll),
        "n": int(g.height),
        "improvement": float(raw_nll - res.fun),
    }
    st.markdown('<div class="prophet-card">', unsafe_allow_html=True)
    st.markdown('<div class="section-title">Recent graded calls</div>', unsafe_allow_html=True)
    if df.is_empty():
        st.caption("No decisive-call log found.")
        st.markdown("</div>", unsafe_allow_html=True)
        return

    recent = (
        df.sort("checked_dt", descending=True)
        .head(limit)
        .select(
            [
                pl.col("checked").alias("When (ET)"),
                pl.col("call").alias("Call"),
                pl.col("confidence").round(1).alias("Conf %"),
                pl.col("ask_cents").round(1).alias("Ask ¢"),
                pl.col("result").alias("Result"),
                pl.col("outcome").alias("Outcome"),
            ]
        )
    )
    st.dataframe(recent.to_pandas(), use_container_width=True, hide_index=True)
    st.markdown("</div>", unsafe_allow_html=True)


def render_freshness(snap: dict):
    fr = snap.get("_freshness") or {}
    timing = snap.get("_timing_ms") or {}
    ts = snap.get("timestamp")
    st.markdown('<div class="prophet-card">', unsafe_allow_html=True)
    st.markdown('<div class="section-title">Freshness</div>', unsafe_allow_html=True)
    c1, c2, c3 = st.columns(3)
    c1.write(f"**Snapshot** {ts or '—'}")
    c2.write(f"**Spot / book / flow** {fr.get('spot_book_flow', '—')}")
    total_ms = timing.get("total")
    c3.write(f"**Fetch time** {total_ms} ms" if total_ms is not None else "**Fetch time** —")
    st.caption("Paper only · Public APIs · Direction ≠ trade when price discipline fails.")
    st.markdown("</div>", unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# Research tab (Polars)
# ---------------------------------------------------------------------------
def render_research(df: pl.DataFrame):
    st.markdown("### Research — refined cuts")
    st.caption("Polars. Graded only. Grade shown only where n≥30. $5 book is fee-adjusted (0.07·p·(1-p) taker fee).")

    stats = research_stats(df)
    if not stats or stats.get("n_graded", 0) == 0:
        st.info("Not enough graded calls yet.")
        return

    # Summary metrics
    c1, c2, c3, c4, c5, c6, c7 = st.columns(7)
    c1.metric("Graded calls", stats["n_graded"])
    c2.metric("Correct", stats["correct"])
    c3.metric("Accuracy", f"{stats['accuracy']*100:.1f}%")
    c4.metric("Avg confidence", f"{stats['avg_confidence']:.1f}%")
    gap = stats.get("calibration_gap")
    c5.metric(
        "Calibration gap",
        f"{gap*100:+.1f} pp" if gap is not None else "—",
        help="Avg confidence − actual accuracy. Positive = overconfident.",
    )
    c6.metric(
        "Brier score",
        f"{stats.get('brier', 0):.3f}" if stats.get("brier") is not None else "—",
        help="Lower is better. 0.25 = random.",
    )
    c7.metric(
        "ECE",
        f"{stats.get('ece', 0):.3f}" if stats.get("ece") is not None else "—",
        help="Expected Calibration Error. Weighted average absolute gap. Lower is better.",
    )

    st.markdown("---")
    left, mid, right = st.columns(3)

    with left:
        st.markdown("**By direction**")
        by_call = stats["by_call"]
        if by_call.height:
            display = by_call.with_columns(
                (pl.col("accuracy") * 100).round(1).alias("Accuracy %"),
                pl.col("avg_confidence").round(1).alias("Avg conf %"),
            ).select(["call", "n", "Accuracy %", "Avg conf %"])
            st.dataframe(display.to_pandas(), use_container_width=True, hide_index=True)

        st.markdown("**By confidence bucket (calibration)**")
        buckets = stats["buckets"]
        if buckets.height:
            display = buckets.with_columns(
                (pl.col("accuracy") * 100).round(1).alias("Actual %"),
                pl.col("avg_conf").round(1).alias("Stated %"),
                (pl.col("gap") * 100).round(1).alias("Gap pp"),
            ).select(["bucket", "n", "Stated %", "Actual %", "Gap pp"])
            st.dataframe(display.to_pandas(), use_container_width=True, hide_index=True)
            st.caption("Gap = stated confidence − actual accuracy. Positive = overconfident.")

            # Reliability diagram data
            rel = buckets.select(
                [
                    (pl.col("avg_conf") / 100.0).alias("stated"),
                    pl.col("accuracy").alias("actual"),
                    pl.col("n"),
                ]
            ).to_pandas()
            if not rel.empty:
                st.markdown("**Reliability diagram**")
                chart_df = rel.set_index("stated")[["actual"]]
                st.line_chart(chart_df, height=180)
                st.caption("Actual accuracy vs stated confidence. Perfect calibration = 45° line.")

    with mid:
        st.markdown("**By hour of day (ET)**")
        by_hour = stats["by_hour"]
        if by_hour.height:
            display = by_hour.with_columns(
                (pl.col("accuracy") * 100).round(1).alias("Accuracy %"),
                pl.col("avg_confidence").round(1).alias("Avg conf %"),
            ).select(["hour", "n", "Accuracy %", "Avg conf %"])
            st.dataframe(display.to_pandas(), use_container_width=True, hide_index=True)

        st.markdown("**By grade (n≥30 only)**")
        by_grade = stats["by_grade"]
        if by_grade.height:
            display = by_grade.with_columns(
                (pl.col("accuracy") * 100).round(1).alias("Accuracy %"),
                pl.col("avg_confidence").round(1).alias("Avg conf %"),
            ).select(["grade", "n", "Accuracy %", "Avg conf %"])
            st.dataframe(display.to_pandas(), use_container_width=True, hide_index=True)
        else:
            st.caption("No grade with n≥30 in this sample.")

    with right:
        st.markdown("**Rolling accuracy**")
        rolling = stats["rolling"]
        if rolling.height:
            chart_df = (
                rolling
                .with_columns(
                    (pl.col("roll_20") * 100).alias("Roll 20"),
                    (pl.col("roll_50") * 100).alias("Roll 50"),
                )
                .select(["checked", "Roll 20", "Roll 50"])
                .to_pandas()
                .set_index("checked")
            )
            st.line_chart(chart_df, height=200)
            st.caption("Rolling 20 / 50-call accuracy (%).")

        # fee-adjusted $5 book
        fd = stats.get("five_dollar")
        if fd is not None and fd.height:
            st.markdown("**$5 book (fee-adjusted)**")
            total = fd["total_pnl"][0]
            avg = fd["avg_pnl"][0]
            n_tr = fd["n_trades"][0]
            wr = fd["win_rate_pnl"][0]
            fees = fd["total_fees"][0]
            st.metric("Total P&L", f"${total:+.2f}")
            st.caption(f"Avg ${avg:+.2f}/trade · {n_tr} trades · {wr*100:.0f}% positive")
            st.caption(f"Taker fees paid ≈ ${fees:.2f} (0.07·p·(1-p) per contract)")

    st.markdown("---")
    st.markdown("**Hour × direction (accuracy %)**")
    hxd = stats.get("hour_x_dir")
    if hxd is not None and hxd.height:
        # pivot for readability
        pivot = (
            hxd.with_columns((pl.col("accuracy") * 100).round(1).alias("acc"))
            .pivot(values="acc", index="hour", on="call", aggregate_function="first")
            .sort("hour")
        )
        st.dataframe(pivot.to_pandas(), use_container_width=True, hide_index=True)
        st.caption("Accuracy % by hour of day (ET) and call direction. Sparse cells have small n.")

    st.markdown("---")
    st.markdown("**Confidence bucket × direction**")
    bxd = stats.get("bucket_x_dir")
    if bxd is not None and bxd.height:
        display = bxd.with_columns(
            (pl.col("accuracy") * 100).round(1).alias("Actual %"),
            pl.col("avg_conf").round(1).alias("Stated %"),
        ).select(["bucket", "call", "n", "Stated %", "Actual %"])
        st.dataframe(display.to_pandas(), use_container_width=True, hide_index=True)
        st.caption("Accuracy by confidence range and call direction. Higher buckets are sparse.")

    # Shadow Platt scaling (display only — does not change live probabilities)
    platt = platt_shadow(df)
    if platt:
        st.markdown("---")
        st.markdown("**Shadow Platt scaling** (display only)")
        pc1, pc2, pc3, pc4 = st.columns(4)
        pc1.metric("A", f"{platt['A']:.3f}")
        pc2.metric("B", f"{platt['B']:.3f}")
        pc3.metric("NLL improvement", f"{platt['improvement']:.4f}")
        pc4.metric("n", platt["n"])
        st.caption(
            f"Logistic map on logit(confidence). Raw NLL {platt['raw_nll']:.4f} → fitted {platt['nll']:.4f}. "
            "Small improvement on this sample; the frozen shrink remains the live calibration."
        )

    st.markdown("---")
    st.markdown("**Full graded sample (newest first)**")
    full = (
        df.filter(pl.col("outcome").is_in(["right", "wrong"]))
        .sort("checked_dt", descending=True)
        .select(
            [
                pl.col("checked").alias("When"),
                pl.col("call"),
                pl.col("confidence").round(1).alias("Conf %"),
                pl.col("grade").alias("Grade"),
                pl.col("ask_cents").round(1).alias("Ask ¢"),
                pl.col("result"),
                pl.col("outcome"),
            ]
        )
    )
    st.dataframe(full.to_pandas(), use_container_width=True, hide_index=True, height=320)

    if stats.get("pending"):
        st.caption(f"{stats['pending']} pending windows excluded.")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    tab_live, tab_research = st.tabs(["Live signal", "Research"])

    with tab_live:
        snap = fetch_snapshot()
        if snap.get("error"):
            st.error(snap["error"])
            st.info("Needs network access to Kalshi + exchange public APIs.")
        else:
            render_header(snap)
            render_hero(snap)
            col_l, col_r = st.columns([1.15, 1])
            with col_l:
                render_value(snap)
                render_context(snap)
                render_evidence(snap)
            with col_r:
                render_explanation(snap)
                render_disagreement(snap)

            df = load_decisive_df()
            render_recent_calls(df)
            render_freshness(snap)

        st.caption(f"Auto-refresh ~{REFRESH_SECONDS}s · Paper only")

    with tab_research:
        # Keep the log reasonably fresh
        upd = maybe_run_updater()
        if upd.get("ok"):
            extra = f" · updater: +{upd.get('added',0)} new, {upd.get('updated',0)} pending filled"
        else:
            extra = " · updater idle" if upd.get("skipped") else f" · updater: {upd.get('error','failed')}"
        st.caption("Research data" + extra)

        df = load_decisive_df()
        render_research(df)

    # Auto-refresh only the live view cadence
    time.sleep(REFRESH_SECONDS)
    st.rerun()


if __name__ == "__main__":
    main()
