#!/usr/bin/env python3
"""
futures_agent.py — Futures trading analysis agent.

Detects VWAP position, Fair Value Gaps (FVG), volume context, and session
Opening Range Breakout/Breakdown (ORBB) for Asia, London, and New York.
"""

import argparse
import os
import sys
import time as _time
import warnings
from datetime import date, datetime, time, timedelta
from typing import Dict, List, Optional, Tuple

warnings.filterwarnings("ignore")

import numpy as np
import pandas as pd
import pytz
import yfinance as yf

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.patches as mpatches
from matplotlib.gridspec import GridSpec

try:
    from rich.console import Console
    from rich.table import Table
    from rich.panel import Panel
    from rich import box
    HAS_RICH = True
    console = Console()
except ImportError:
    HAS_RICH = False

# ── Configuration ───────────────────────────────────────────────────────────────

FUTURES: Dict[str, str] = {
    "ES": "ES=F",   # E-mini S&P 500
    "NQ": "NQ=F",   # E-mini Nasdaq 100
    "CL": "CL=F",   # Crude Oil
    "GC": "GC=F",   # Gold
}

# Session windows in ET — Asia crosses midnight so it needs special handling
SESSIONS: Dict[str, dict] = {
    "Asia":     {"start": time(18, 0), "end": time(3, 0),  "crosses_midnight": True,  "color": "#4A90D9"},
    "London":   {"start": time(3, 0),  "end": time(8, 0),  "crosses_midnight": False, "color": "#B57BFF"},
    "New York": {"start": time(9, 30), "end": time(16, 0), "crosses_midnight": False, "color": "#50C878"},
}

OPENING_RANGE_MINUTES = 30   # First N minutes define the opening range
FVG_LOOKBACK          = 100  # Bars to scan for unmitigated FVGs
INTERVAL              = "5m"
LOOKBACK_PERIOD       = "5d"
CHARTS_DIR            = os.path.join(os.path.dirname(__file__), "charts")
ET                    = pytz.timezone("America/New_York")

# ── Data fetching ───────────────────────────────────────────────────────────────

_price_cache: Dict[str, pd.DataFrame] = {}


def fetch_data(ticker: str) -> pd.DataFrame:
    if ticker in _price_cache:
        return _price_cache[ticker]

    df = yf.download(ticker, period=LOOKBACK_PERIOD, interval=INTERVAL,
                     progress=False, auto_adjust=True)
    if df.empty:
        return df

    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.droplevel(1)

    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    df.index = df.index.tz_convert(ET)
    df = df.dropna()

    _price_cache[ticker] = df
    return df

# ── VWAP ────────────────────────────────────────────────────────────────────────


def calculate_vwap(df: pd.DataFrame) -> pd.Series:
    """Daily VWAP, resets each calendar day."""
    d = df.copy()
    d["_tp"]     = (d["High"] + d["Low"] + d["Close"]) / 3
    d["_tpv"]    = d["_tp"] * d["Volume"]
    d["_date"]   = d.index.date
    d["_cum_tpv"] = d.groupby("_date")["_tpv"].cumsum()
    d["_cum_vol"] = d.groupby("_date")["Volume"].cumsum()
    return d["_cum_tpv"] / d["_cum_vol"]

# ── Fair Value Gaps ─────────────────────────────────────────────────────────────


def find_fvgs(df: pd.DataFrame, lookback: int = FVG_LOOKBACK) -> List[dict]:
    """
    Bullish FVG: candle[i-1].high < candle[i+1].low  (upward imbalance)
    Bearish FVG: candle[i-1].low  > candle[i+1].high (downward imbalance)
    Only returns gaps not yet fully mitigated by subsequent price action.
    """
    subset = df.tail(lookback + 2).reset_index()
    fvgs: List[dict] = []

    for i in range(1, len(subset) - 1):
        prev_high = float(subset.at[i - 1, "High"])
        prev_low  = float(subset.at[i - 1, "Low"])
        next_high = float(subset.at[i + 1, "High"])
        next_low  = float(subset.at[i + 1, "Low"])
        ts        = subset.at[i, "index"] if "index" in subset.columns else subset.at[i, subset.columns[0]]

        if prev_high < next_low:
            top, bottom = next_low, prev_high
            # Mitigated if any later candle's Low dips into the gap
            later = df.loc[df.index > ts, "Low"]
            if not later.empty and float(later.min()) <= bottom:
                continue
            fvgs.append({"time": ts, "type": "bullish", "top": top, "bottom": bottom,
                         "mid": (top + bottom) / 2})

        elif prev_low > next_high:
            top, bottom = prev_low, next_high
            later = df.loc[df.index > ts, "High"]
            if not later.empty and float(later.max()) >= top:
                continue
            fvgs.append({"time": ts, "type": "bearish", "top": top, "bottom": bottom,
                         "mid": (top + bottom) / 2})

    return fvgs

# ── Session slicing ─────────────────────────────────────────────────────────────


def get_session_df(df: pd.DataFrame, session_name: str,
                   trade_date: Optional[date] = None) -> pd.DataFrame:
    """Return bars that fall within the named session on trade_date (ET)."""
    cfg = SESSIONS[session_name]
    if trade_date is None:
        trade_date = df.index[-1].date()

    if cfg["crosses_midnight"]:
        start_dt = ET.localize(datetime.combine(trade_date - timedelta(days=1), cfg["start"]))
        end_dt   = ET.localize(datetime.combine(trade_date, cfg["end"]))
    else:
        start_dt = ET.localize(datetime.combine(trade_date, cfg["start"]))
        end_dt   = ET.localize(datetime.combine(trade_date, cfg["end"]))

    return df[(df.index >= start_dt) & (df.index < end_dt)]


def calculate_orbb(session_df: pd.DataFrame,
                   or_minutes: int = OPENING_RANGE_MINUTES) -> Optional[dict]:
    """Compute Opening Range Breakout/Breakdown stats for a session slice."""
    if len(session_df) < 2:
        return None

    or_end  = session_df.index[0] + pd.Timedelta(minutes=or_minutes)
    or_bars = session_df[session_df.index < or_end]
    rest    = session_df[session_df.index >= or_end]

    if len(or_bars) == 0:
        return None

    or_high = float(or_bars["High"].max())
    or_low  = float(or_bars["Low"].min())

    breakout_time  = None
    breakdown_time = None
    for ts, row in rest.iterrows():
        if breakout_time is None and float(row["High"]) > or_high:
            breakout_time = ts
        if breakdown_time is None and float(row["Low"]) < or_low:
            breakdown_time = ts

    current_price = float(session_df["Close"].iloc[-1])
    if current_price > or_high:
        bias = "bullish"
    elif current_price < or_low:
        bias = "bearish"
    else:
        bias = "neutral"

    return {
        "or_high":        or_high,
        "or_low":         or_low,
        "or_mid":         (or_high + or_low) / 2,
        "breakout_time":  breakout_time,
        "breakdown_time": breakdown_time,
        "bias":           bias,
        "current_price":  current_price,
    }

# ── Volume analysis ─────────────────────────────────────────────────────────────


def analyze_volume(df: pd.DataFrame) -> dict:
    recent   = df.tail(20)
    avg_vol  = float(recent["Volume"].mean())
    last_vol = float(df["Volume"].iloc[-1])
    ratio    = last_vol / avg_vol if avg_vol > 0 else 1.0

    signal = "high" if ratio > 1.5 else "low" if ratio < 0.5 else "normal"
    high_vol_levels = [float(r["Close"]) for _, r in recent[recent["Volume"] > avg_vol * 1.5].iterrows()]

    return {
        "avg_volume":       avg_vol,
        "last_volume":      last_vol,
        "vol_ratio":        ratio,
        "signal":           signal,
        "high_vol_levels":  high_vol_levels,
    }

# ── Per-ticker analysis ─────────────────────────────────────────────────────────


def analyze_ticker(name: str, ticker: str) -> Optional[dict]:
    df = fetch_data(ticker)
    if df.empty:
        _log(f"No data returned for {ticker}", err=True)
        return None

    vwap   = calculate_vwap(df)
    fvgs   = find_fvgs(df)
    volume = analyze_volume(df)

    current_price = float(df["Close"].iloc[-1])
    current_vwap  = float(vwap.iloc[-1])
    vwap_bias     = "bullish" if current_price > current_vwap else "bearish"

    today = df.index[-1].date()
    orbb: Dict[str, Optional[dict]] = {}
    for sname in SESSIONS:
        sdf = get_session_df(df, sname, today)
        orbb[sname] = calculate_orbb(sdf) if not sdf.empty else None

    nearby_fvgs = [f for f in fvgs
                   if abs(f["mid"] - current_price) / current_price < 0.01]

    return {
        "name":          name,
        "ticker":        ticker,
        "df":            df,
        "vwap":          vwap,
        "fvgs":          fvgs,
        "nearby_fvgs":   nearby_fvgs,
        "volume":        volume,
        "current_price": current_price,
        "current_vwap":  current_vwap,
        "vwap_bias":     vwap_bias,
        "orbb":          orbb,
    }

# ── Chart generation ────────────────────────────────────────────────────────────

_DARK_BG  = "#131722"
_PANEL_BG = "#1E222D"
_GRID     = "#2A2E39"
_TEXT     = "#E0E3EB"
_DIM      = "#9B9EA3"
_GREEN    = "#26A69A"
_RED      = "#EF5350"
_YELLOW   = "#F4D44D"


def _candle_color(o: float, c: float) -> str:
    return _GREEN if c >= o else _RED


def generate_chart(result: dict, out_dir: str = CHARTS_DIR) -> str:
    os.makedirs(out_dir, exist_ok=True)

    df    = result["df"].tail(200)
    vwap  = result["vwap"].reindex(df.index)
    fvgs  = result["fvgs"]
    orbb  = result["orbb"]
    name  = result["name"]

    fig = plt.figure(figsize=(16, 10), facecolor=_DARK_BG)
    gs  = GridSpec(3, 1, figure=fig, hspace=0.06, height_ratios=[4, 1, 1])

    ax_price = fig.add_subplot(gs[0])
    ax_vol   = fig.add_subplot(gs[1], sharex=ax_price)
    ax_dev   = fig.add_subplot(gs[2], sharex=ax_price)

    for ax in (ax_price, ax_vol, ax_dev):
        ax.set_facecolor(_DARK_BG)
        ax.tick_params(colors=_DIM, labelsize=7)
        for spine in ax.spines.values():
            spine.set_color(_GRID)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.grid(color=_PANEL_BG, linewidth=0.5)

    # Index → x position
    xmap = {ts: i for i, ts in enumerate(df.index)}
    xs   = list(range(len(df)))

    # ── Candlesticks ──
    for i, (ts, row) in enumerate(df.iterrows()):
        o, h, l, c = float(row["Open"]), float(row["High"]), float(row["Low"]), float(row["Close"])
        col = _candle_color(o, c)
        ax_price.plot([i, i], [l, h], color=col, linewidth=0.6, zorder=2)
        ax_price.bar(i, abs(c - o), bottom=min(o, c),
                     color=col, width=0.6, linewidth=0, zorder=2)

    # ── VWAP ──
    vwap_vals = vwap.reindex(df.index).values
    ax_price.plot(xs, vwap_vals, color=_YELLOW, linewidth=1.4, label="VWAP", zorder=4)

    # ── Fair Value Gaps ──
    for fvg in fvgs:
        if fvg["time"] not in xmap:
            continue
        xi    = xmap[fvg["time"]]
        color = _GREEN if fvg["type"] == "bullish" else _RED
        rect  = mpatches.Rectangle(
            (xi, fvg["bottom"]), len(df) - xi, fvg["top"] - fvg["bottom"],
            linewidth=0, alpha=0.18, facecolor=color, zorder=1
        )
        ax_price.add_patch(rect)
        # Mid-line
        ax_price.plot([xi, len(df) - 1], [fvg["mid"], fvg["mid"]],
                      color=color, linewidth=0.5, linestyle=":", alpha=0.6, zorder=3)

    # ── Session ORBB levels ──
    for sname, levels in orbb.items():
        if not levels:
            continue
        col = SESSIONS[sname]["color"]
        for lvl, label in ((levels["or_high"], "H"), (levels["or_low"], "L")):
            ax_price.axhline(y=lvl, color=col, linestyle="--", linewidth=0.9, alpha=0.85, zorder=3)
            ax_price.text(len(df) - 1, lvl,
                          f"  {sname[:3]} OR {label}",
                          color=col, fontsize=6, va="bottom" if label == "H" else "top",
                          zorder=5)
        ax_price.axhspan(levels["or_low"], levels["or_high"],
                         alpha=0.04, color=col, zorder=0)

    # Title
    pct = (result["current_price"] - result["current_vwap"]) / result["current_vwap"] * 100
    sign = "+" if pct >= 0 else ""
    ax_price.set_title(
        f"{name} ({result['ticker']})  ·  {result['current_price']:.2f}  "
        f"{'▲' if result['vwap_bias'] == 'bullish' else '▼'} VWAP {sign}{pct:.2f}%  "
        f"·  Vol {result['volume']['vol_ratio']:.1f}x  ·  FVGs: {len(fvgs)}",
        color=_TEXT, fontsize=9, pad=8, loc="left"
    )
    ax_price.legend(loc="upper left", fontsize=7,
                    facecolor=_PANEL_BG, labelcolor=_TEXT, framealpha=0.9)
    ax_price.tick_params(labelbottom=False)

    # ── Volume bars ──
    for i, (ts, row) in enumerate(df.iterrows()):
        o, c, v = float(row["Open"]), float(row["Close"]), float(row["Volume"])
        ax_vol.bar(i, v, color=_candle_color(o, c), width=0.6, alpha=0.7, linewidth=0)
    ax_vol.axhline(y=df["Volume"].mean(), color=_YELLOW, linewidth=0.7, linestyle="--", alpha=0.6)
    ax_vol.set_ylabel("Volume", color=_DIM, fontsize=7)
    ax_vol.tick_params(labelbottom=False)

    # ── VWAP deviation ──
    close_vals = df["Close"].values.astype(float)
    dev = np.where(vwap_vals > 0, (close_vals - vwap_vals) / vwap_vals * 100, 0.0)
    ax_dev.fill_between(xs, dev, 0, where=(dev >= 0), color=_GREEN, alpha=0.45)
    ax_dev.fill_between(xs, dev, 0, where=(dev < 0),  color=_RED,   alpha=0.45)
    ax_dev.axhline(0, color=_YELLOW, linewidth=0.6)
    ax_dev.set_ylabel("VWAP\nDev %", color=_DIM, fontsize=6)

    # X-axis labels
    n = max(1, len(df) // 12)
    xtick_pos    = list(range(0, len(df), n))
    xtick_labels = [df.index[i].strftime("%m/%d %H:%M") for i in xtick_pos]
    ax_dev.set_xticks(xtick_pos)
    ax_dev.set_xticklabels(xtick_labels, rotation=30, ha="right", fontsize=6, color=_DIM)

    path = os.path.join(out_dir, f"{name}_analysis.png")
    fig.savefig(path, dpi=150, bbox_inches="tight", facecolor=_DARK_BG)
    plt.close(fig)
    return path

# ── Terminal report ─────────────────────────────────────────────────────────────


def _bias_label(bias: str) -> str:
    if HAS_RICH:
        if bias == "bullish": return "[bold green]▲ BULLISH[/bold green]"
        if bias == "bearish": return "[bold red]▼ BEARISH[/bold red]"
        return "[yellow]─ NEUTRAL[/yellow]"
    return f"▲ BULLISH" if bias == "bullish" else "▼ BEARISH" if bias == "bearish" else "─ NEUTRAL"


def print_report(results: List[Optional[dict]]) -> None:
    if HAS_RICH:
        _rich_report(results)
    else:
        _plain_report(results)


def _rich_report(results: List[Optional[dict]]) -> None:
    console.print()
    console.rule("[bold cyan]Futures Analysis[/bold cyan]")
    console.print(f"  [dim]{datetime.now(ET).strftime('%Y-%m-%d  %H:%M:%S ET')}[/dim]\n")

    for r in results:
        if r is None:
            continue

        # ── Summary line ──
        pct  = (r["current_price"] - r["current_vwap"]) / r["current_vwap"] * 100
        sign = "+" if pct >= 0 else ""
        vol  = r["volume"]

        lines = [
            f"Price [bold]{r['current_price']:.2f}[/bold]   "
            f"VWAP [bold]{r['current_vwap']:.2f}[/bold]  ({sign}{pct:.2f}%)   "
            f"Bias: {_bias_label(r['vwap_bias'])}",
            f"Volume: [{'green' if vol['signal']=='high' else 'red' if vol['signal']=='low' else 'white'}]"
            f"{vol['vol_ratio']:.1f}×  avg  ({vol['signal'].upper()})[/{'green' if vol['signal']=='high' else 'red' if vol['signal']=='low' else 'white'}]",
        ]

        # ── FVGs ──
        if r["nearby_fvgs"]:
            lines.append("")
            lines.append("[bold yellow]Nearby Fair Value Gaps  (<1% from price)[/bold yellow]")
            for fvg in r["nearby_fvgs"][-4:]:
                tag = "[green]▲ Bullish[/green]" if fvg["type"] == "bullish" else "[red]▼ Bearish[/red]"
                lines.append(f"  {tag}  {fvg['bottom']:.2f} – {fvg['top']:.2f}  (mid {fvg['mid']:.2f})")
        else:
            lines.append(f"[dim]No FVGs within 1% of price  (total unmitigated: {len(r['fvgs'])})[/dim]")

        content = "\n".join(lines)
        title   = (f"[bold white]{r['name']}[/bold white]  [dim]({r['ticker']})[/dim]  "
                   f"{_bias_label(r['vwap_bias'])}")
        console.print(Panel(content, title=title, border_style="cyan", padding=(0, 1)))

        # ── ORBB table ──
        tbl = Table(title=f"Session ORBB  (first {OPENING_RANGE_MINUTES} min opening range)",
                    title_style="bold yellow", box=box.SIMPLE_HEAD,
                    header_style="bold dim", style="dim",
                    show_header=True, pad_edge=False)
        tbl.add_column("Session",   min_width=10)
        tbl.add_column("OR High",   justify="right")
        tbl.add_column("OR Low",    justify="right")
        tbl.add_column("Breakout",  justify="center", min_width=8)
        tbl.add_column("Breakdown", justify="center", min_width=9)
        tbl.add_column("Bias",      justify="center")

        for sname, levels in r["orbb"].items():
            if not levels:
                tbl.add_row(sname, "—", "—", "—", "—", "—")
                continue
            bo = levels["breakout_time"].strftime("%H:%M") if levels["breakout_time"] else "—"
            bd = levels["breakdown_time"].strftime("%H:%M") if levels["breakdown_time"] else "—"
            tbl.add_row(
                sname,
                f"{levels['or_high']:.2f}",
                f"{levels['or_low']:.2f}",
                f"[green]{bo}[/green]" if bo != "—" else "[dim]—[/dim]",
                f"[red]{bd}[/red]"     if bd != "—" else "[dim]—[/dim]",
                _bias_label(levels["bias"]),
            )

        console.print(tbl)
        console.print()


def _plain_report(results: List[Optional[dict]]) -> None:
    w = 60
    print(f"\n{'─'*w}")
    print(f"  FUTURES ANALYSIS  {datetime.now(ET).strftime('%Y-%m-%d %H:%M:%S ET')}")
    print(f"{'─'*w}")

    for r in results:
        if r is None:
            continue
        pct = (r["current_price"] - r["current_vwap"]) / r["current_vwap"] * 100
        print(f"\n  {r['name']} ({r['ticker']})  {r['current_price']:.2f}  [{r['vwap_bias'].upper()}]")
        print(f"  VWAP: {r['current_vwap']:.2f}  ({'+' if pct >= 0 else ''}{pct:.2f}%)")
        print(f"  Volume: {r['volume']['vol_ratio']:.1f}x avg ({r['volume']['signal'].upper()})")

        if r["nearby_fvgs"]:
            print(f"  FVGs nearby:")
            for fvg in r["nearby_fvgs"][-4:]:
                print(f"    [{fvg['type'].upper()}]  {fvg['bottom']:.2f} – {fvg['top']:.2f}  mid {fvg['mid']:.2f}")
        else:
            print(f"  FVGs: none within 1%  (total: {len(r['fvgs'])})")

        print(f"  {'─'*40}")
        print(f"  {'Session':<12} {'OR High':>9} {'OR Low':>9} {'Breakout':>9} {'Breakdown':>10} {'Bias':>9}")
        for sname, levels in r["orbb"].items():
            if not levels:
                print(f"  {sname:<12} {'—':>9} {'—':>9} {'—':>9} {'—':>10} {'—':>9}")
                continue
            bo = levels["breakout_time"].strftime("%H:%M") if levels["breakout_time"] else "—"
            bd = levels["breakdown_time"].strftime("%H:%M") if levels["breakdown_time"] else "—"
            print(f"  {sname:<12} {levels['or_high']:>9.2f} {levels['or_low']:>9.2f} "
                  f"{bo:>9} {bd:>10} {levels['bias'].upper():>9}")

# ── Helpers ─────────────────────────────────────────────────────────────────────


def _log(msg: str, err: bool = False) -> None:
    if HAS_RICH:
        style = "red" if err else "dim"
        console.print(f"  [{style}]{msg}[/{style}]")
    else:
        print(f"{'ERROR' if err else '...'} {msg}", file=sys.stderr if err else sys.stdout)

# ── Entry point ─────────────────────────────────────────────────────────────────


def _run_once() -> None:
    results:     List[Optional[dict]] = []
    chart_paths: List[tuple]          = []

    _price_cache.clear()

    for name, ticker in FUTURES.items():
        _log(f"Fetching {name} ({ticker})…")
        result = analyze_ticker(name, ticker)
        results.append(result)
        if result is not None:
            _log(f"Generating chart for {name}…")
            path = generate_chart(result)
            chart_paths.append((name, path))

    print_report(results)

    if chart_paths:
        if HAS_RICH:
            console.print("[bold green]Charts saved:[/bold green]")
            for name, p in chart_paths:
                console.print(f"  [cyan]{p}[/cyan]")
        else:
            print("\nCharts saved:")
            for name, p in chart_paths:
                print(f"  {p}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Futures chart analysis agent")
    parser.add_argument("--watch", action="store_true",
                        help="Refresh every 30 minutes (Ctrl+C to stop)")
    args = parser.parse_args()

    if args.watch:
        while True:
            try:
                _run_once()
                if HAS_RICH:
                    console.print("[dim]  ↻ Next refresh in 30 min — Ctrl+C to exit[/dim]")
                else:
                    print("  Next refresh in 30 min — Ctrl+C to exit")
                _time.sleep(1800)
            except KeyboardInterrupt:
                print("\nStopped.")
                break
    else:
        _run_once()


if __name__ == "__main__":
    main()
