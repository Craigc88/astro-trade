#!/usr/bin/env python3
"""
astro_worker.py — Astrological pattern tracker for futures markets.

Tracks moon phases and planetary aspects, then correlates them with
historical price movements in equity index and commodity futures.

Setup:
    pip install -r requirements.txt

Usage:
    python astro_worker.py           # one-time report
    python astro_worker.py --watch   # refresh every 60 minutes
"""

import argparse
import math
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

for _pkg in ["ephem", "yfinance", "numpy", "pandas"]:
    try:
        __import__(_pkg)
    except ImportError:
        sys.exit(f"Missing dependency: pip install {_pkg}")

import ephem
import numpy as np
import pandas as pd
import yfinance as yf

try:
    from rich.console import Console
    from rich.table import Table
    from rich.panel import Panel
    from rich import box as rbox
    _con = Console()
    RICH = True
except ImportError:
    _con = None
    RICH = False

# ── Configuration ──────────────────────────────────────────────────────────────

FUTURES = {
    "ES=F": "S&P 500",
    "NQ=F": "Nasdaq",
    "GC=F": "Gold",
    "CL=F": "Crude Oil",
    "SI=F": "Silver",
}

# Planets used for aspect detection (fast movers like Moon tracked separately)
PLANETS = ["Sun", "Mercury", "Venus", "Mars", "Jupiter", "Saturn"]

ASPECTS = {
    "Conjunction": 0,
    "Sextile":    60,
    "Square":     90,
    "Trine":     120,
    "Opposition": 180,
}

SYMBOLS = {
    "Conjunction":         "☌",
    "Sextile":             "⚹",
    "Square":              "□",
    "Trine":               "△",
    "Opposition":          "☍",
    "New Moon":            "🌑",
    "Full Moon":           "🌕",
    "First Quarter Moon":  "🌓",
    "Last Quarter Moon":   "🌗",
}

ACTIVE_ORB    = 1.5   # degrees — list aspect as currently active
EXACT_ORB     = 0.8   # degrees — flag as upcoming exact aspect
WINDOW_DAYS   = 5     # calendar days forward to measure price impact
LOOKBACK_YRS  = 3
UPCOMING_DAYS = 45

# ── Ephemeris ──────────────────────────────────────────────────────────────────

def _ecl_lon(planet: str, edate: ephem.Date) -> float:
    """Geocentric tropical ecliptic longitude in degrees [0, 360)."""
    body = getattr(ephem, planet)()
    body.compute(edate)
    ecl = ephem.Ecliptic(body, epoch=edate)
    return math.degrees(float(ecl.lon)) % 360


def _sep(a: float, b: float) -> float:
    """Shortest angular separation between two longitudes (0–180°)."""
    d = abs(a - b) % 360
    return min(d, 360 - d)


def _ed(dt: datetime) -> ephem.Date:
    return ephem.Date(dt.strftime("%Y/%m/%d %H:%M:%S"))

# ── Aspect detection ───────────────────────────────────────────────────────────

def active_aspects_now() -> list[dict]:
    """All planet-pair aspects within ACTIVE_ORB right now."""
    ed = _ed(datetime.now(timezone.utc))
    lons = {p: _ecl_lon(p, ed) for p in PLANETS}
    out = []
    for i, p1 in enumerate(PLANETS):
        for p2 in PLANETS[i + 1:]:
            sep = _sep(lons[p1], lons[p2])
            for asp, angle in ASPECTS.items():
                orb = abs(sep - angle)
                if orb <= ACTIVE_ORB:
                    out.append({
                        "name": f"{p1} {asp} {p2}",
                        "asp": asp, "p1": p1, "p2": p2,
                        "orb": orb, "symbol": SYMBOLS[asp],
                    })
    return sorted(out, key=lambda x: x["orb"])


def upcoming_aspects(days: int = UPCOMING_DAYS) -> list[dict]:
    """One entry per planet-pair-aspect combination: the day of minimum orb."""
    now = datetime.now(timezone.utc)
    bests: dict[tuple, dict] = {}
    for offset in range(days):
        day = now + timedelta(days=offset)
        ed = _ed(day)
        lons = {p: _ecl_lon(p, ed) for p in PLANETS}
        for i, p1 in enumerate(PLANETS):
            for p2 in PLANETS[i + 1:]:
                sep = _sep(lons[p1], lons[p2])
                for asp, angle in ASPECTS.items():
                    orb = abs(sep - angle)
                    key = (p1, asp, p2)
                    if key not in bests or orb < bests[key]["orb"]:
                        bests[key] = {
                            "date": day, "name": f"{p1} {asp} {p2}",
                            "asp": asp, "p1": p1, "p2": p2,
                            "orb": orb, "symbol": SYMBOLS[asp], "type": "aspect",
                        }
    return sorted(
        [e for e in bests.values() if e["orb"] < EXACT_ORB],
        key=lambda x: x["date"],
    )

# ── Moon phases ────────────────────────────────────────────────────────────────

def upcoming_moon_phases(days: int = UPCOMING_DAYS) -> list[dict]:
    now = datetime.now(timezone.utc)
    end = now + timedelta(days=days)
    out = []
    for func, name in [
        (ephem.next_new_moon,           "New Moon"),
        (ephem.next_full_moon,          "Full Moon"),
        (ephem.next_first_quarter_moon, "First Quarter Moon"),
        (ephem.next_last_quarter_moon,  "Last Quarter Moon"),
    ]:
        d = _ed(now)
        while True:
            phase = func(d)
            dt = ephem.Date(phase).datetime().replace(tzinfo=timezone.utc)
            if dt > end:
                break
            if dt > now:
                out.append({
                    "date": dt, "name": name, "symbol": SYMBOLS[name],
                    "type": "moon", "orb": 0.0,
                })
            d = phase + 1
    return out


def hist_moon_dates(phase: str) -> list[datetime]:
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=365 * LOOKBACK_YRS)
    func = {
        "New Moon":           ephem.next_new_moon,
        "Full Moon":          ephem.next_full_moon,
        "First Quarter Moon": ephem.next_first_quarter_moon,
        "Last Quarter Moon":  ephem.next_last_quarter_moon,
    }[phase]
    dates, d = [], _ed(start)
    while True:
        phase_ephem = func(d)
        dt = ephem.Date(phase_ephem).datetime().replace(tzinfo=timezone.utc)
        if dt >= now - timedelta(days=WINDOW_DAYS):
            break
        dates.append(dt)
        d = phase_ephem + 1
    return dates


def hist_aspect_dates(p1: str, asp: str, p2: str) -> list[datetime]:
    """Historical dates when this aspect was exact (< EXACT_ORB), one per month."""
    angle = ASPECTS[asp]
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=365 * LOOKBACK_YRS)
    dates, seen_months = [], set()
    day = start
    while day < now - timedelta(days=WINDOW_DAYS):
        ed = _ed(day)
        orb = abs(_sep(_ecl_lon(p1, ed), _ecl_lon(p2, ed)) - angle)
        if orb < EXACT_ORB:
            key = day.strftime("%Y-%m")
            if key not in seen_months:
                seen_months.add(key)
                dates.append(day)
        day += timedelta(days=1)
    return dates

# ── Market data ────────────────────────────────────────────────────────────────

_price_cache: dict[str, pd.DataFrame] = {}


def _scalar(val) -> float:
    if hasattr(val, "iloc"):
        return float(val.iloc[0])
    return float(val)


def get_prices(ticker: str) -> pd.DataFrame:
    if ticker not in _price_cache:
        start = (datetime.now() - timedelta(days=365 * LOOKBACK_YRS + 90)).strftime("%Y-%m-%d")
        df = yf.download(ticker, start=start, progress=False, auto_adjust=True)
        if not df.empty:
            # yfinance >= 0.2 may return MultiIndex columns for single tickers
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.droplevel(1)
            if df.index.tz is None:
                df.index = df.index.tz_localize("UTC")
        _price_cache[ticker] = df
    return _price_cache[ticker]


def event_return(ticker: str, event_dt: datetime) -> Optional[float]:
    """% return from the trading day on/after event_dt to WINDOW_DAYS later."""
    df = get_prices(ticker)
    if df.empty:
        return None
    idx = df.index
    ed = event_dt.replace(tzinfo=timezone.utc)
    after = idx[idx >= ed]
    if len(after) == 0:
        return None
    t0 = after[0]
    fwd = idx[idx >= t0 + timedelta(days=WINDOW_DAYS)]
    if len(fwd) == 0:
        return None
    t1 = fwd[0]
    if t0 == t1:
        return None
    try:
        c0 = _scalar(df.loc[t0, "Close"])
        c1 = _scalar(df.loc[t1, "Close"])
    except (KeyError, TypeError, ValueError):
        return None
    return (c1 / c0 - 1) * 100


def correlate(ticker: str, dates: list[datetime]) -> dict:
    rets = [r for d in dates if (r := event_return(ticker, d)) is not None]
    if not rets:
        return {"n": 0, "avg": 0.0, "pct_pos": 0.0}
    arr = np.array(rets)
    return {"n": len(arr), "avg": float(arr.mean()), "pct_pos": float((arr > 0).mean() * 100)}

# ── Formatting helpers ─────────────────────────────────────────────────────────

def _sgn(v: float) -> str:
    return "+" if v >= 0 else ""


def _bar(v: float) -> str:
    n = min(int(abs(v) / 1.0), 12)
    return ("█" * n) if n else "·"


def _color(v: float) -> str:
    return "green" if v >= 0 else "red"

# ── Report ─────────────────────────────────────────────────────────────────────

def print_report() -> None:
    now = datetime.now(timezone.utc)

    # Header
    if RICH:
        _con.print()
        _con.print(Panel(
            f"[bold cyan]✦ ASTRO-FUTURES WORKER[/bold cyan]  "
            f"[dim]{now.strftime('%Y-%m-%d %H:%M UTC')}[/dim]",
            box=rbox.DOUBLE_EDGE, expand=False,
        ))
    else:
        print(f"\n{'='*64}")
        print(f"  ✦ ASTRO-FUTURES WORKER  |  {now.strftime('%Y-%m-%d %H:%M UTC')}")
        print(f"{'='*64}")

    # ── 1. Current prices ───────────────────────────────────────
    _section("CURRENT FUTURES PRICES")
    if RICH:
        t = Table(box=rbox.SIMPLE_HEAD, show_header=True)
        t.add_column("Contract"); t.add_column("Price", justify="right")
        t.add_column("1-day chg", justify="right")
    else:
        print(f"  {'Contract':<22}  {'Price':>10}  {'1-day':>8}")
        print(f"  {'-'*22}  {'-'*10}  {'-'*8}")

    for ticker, name in FUTURES.items():
        df = get_prices(ticker)
        if df.empty or len(df) < 2:
            if RICH:
                t.add_row(f"{name} ({ticker})", "N/A", "N/A")
            else:
                print(f"  {name+' ('+ticker+')':22}  {'N/A':>10}")
            continue
        last = _scalar(df["Close"].iloc[-1])
        prev = _scalar(df["Close"].iloc[-2])
        chg = (last / prev - 1) * 100
        if RICH:
            t.add_row(
                f"{name} ({ticker})",
                f"{last:,.2f}",
                f"[{_color(chg)}]{_sgn(chg)}{chg:.2f}%[/{_color(chg)}]",
            )
        else:
            print(f"  {name+' ('+ticker+')':22}  {last:>10,.2f}  {_sgn(chg)}{chg:.2f}%")

    if RICH:
        _con.print(t)

    # ── 2. Active aspects ───────────────────────────────────────
    _section("ACTIVE ASPECTS  (within 1.5° orb)")
    active = active_aspects_now()
    if RICH:
        if active:
            t = Table(box=rbox.SIMPLE_HEAD)
            t.add_column("Aspect"); t.add_column("Orb", justify="right")
            for a in active:
                t.add_row(f"{a['symbol']} {a['name']}", f"{a['orb']:.2f}°")
            _con.print(t)
        else:
            _con.print("  [dim]None within orb.[/dim]")
    else:
        if active:
            for a in active:
                print(f"  {a['symbol']} {a['name']:<38}  orb {a['orb']:.2f}°")
        else:
            print("  None within orb.")

    # ── 3. Upcoming events ──────────────────────────────────────
    _section(f"UPCOMING EVENTS  (next {UPCOMING_DAYS} days)")
    moon_up = upcoming_moon_phases()
    asp_up  = upcoming_aspects()
    all_up  = sorted(moon_up + asp_up, key=lambda e: e["date"])[:22]

    if RICH:
        t = Table(box=rbox.SIMPLE_HEAD)
        t.add_column("Date"); t.add_column("Event"); t.add_column("Orb", justify="right")
        for e in all_up:
            orb = f"{e['orb']:.2f}°" if e["type"] == "aspect" else ""
            t.add_row(e["date"].strftime("%b %d"), f"{e['symbol']} {e['name']}", orb)
        _con.print(t)
    else:
        for e in all_up:
            orb = f"orb {e['orb']:.2f}°" if e["type"] == "aspect" else ""
            print(f"  {e['date'].strftime('%b %d')}  {e['symbol']} {e['name']:<38}  {orb}")

    # ── 4. Moon phase correlations ──────────────────────────────
    _section(f"MOON PHASE CORRELATIONS  (avg {WINDOW_DAYS}-day return, {LOOKBACK_YRS}y history)")

    phases = ["New Moon", "Full Moon", "First Quarter Moon", "Last Quarter Moon"]
    phase_data = {p: (hist_moon_dates(p), {}) for p in phases}
    for phase, (dates, corr_map) in phase_data.items():
        for ticker in FUTURES:
            corr_map[ticker] = correlate(ticker, dates)

    # Transposed: markets as rows, phases as columns — fits in 80-col terminals
    short = {"New Moon": "🌑 New", "Full Moon": "🌕 Full",
             "First Quarter Moon": "🌓 1st Qtr", "Last Quarter Moon": "🌗 Last Qtr"}
    if RICH:
        t = Table(box=rbox.SIMPLE_HEAD)
        t.add_column("Market", min_width=14)
        for ph in phases:
            t.add_column(short[ph], justify="right")
        for ticker, name in FUTURES.items():
            row = [name]
            for ph in phases:
                _, corr_map = phase_data[ph]
                c = corr_map[ticker]
                row.append(
                    f"[{_color(c['avg'])}]{_sgn(c['avg'])}{c['avg']:.1f}%[/{_color(c['avg'])}]"
                    f"\n[dim]{c['pct_pos']:.0f}%↑[/dim]"
                )
            t.add_row(*row)
        n_sample = len(phase_data["New Moon"][0])
        _con.print(t)
        _con.print(f"  [dim]n≈{n_sample} events per phase · % positive shown below avg return[/dim]")
    else:
        hdrs = f"  {'Market':<15}" + "".join(f"  {short[ph]:>11}" for ph in phases)
        print(hdrs)
        print("  " + "-" * (len(hdrs) - 2))
        for ticker, name in FUTURES.items():
            parts = [f"  {name:<15}"]
            for ph in phases:
                _, corr_map = phase_data[ph]
                c = corr_map[ticker]
                parts.append(f"  {_sgn(c['avg'])}{c['avg']:4.1f}%/{c['pct_pos']:2.0f}%↑")
            print("".join(parts))

    # ── 5. Active aspect correlations ──────────────────────────
    if active:
        _section(f"ACTIVE ASPECT CORRELATIONS  (avg {WINDOW_DAYS}-day return, {LOOKBACK_YRS}y history)")
        for a in active[:5]:
            dates = hist_aspect_dates(a["p1"], a["asp"], a["p2"])
            if not dates:
                if RICH:
                    _con.print(f"  [dim]{a['symbol']} {a['name']} — no historical occurrences found[/dim]")
                else:
                    print(f"  {a['symbol']} {a['name']} — no historical data")
                continue

            if RICH:
                _con.print(f"\n  [cyan bold]{a['symbol']} {a['name']}[/cyan bold]  "
                           f"[dim]({len(dates)} occurrences)[/dim]")
                t = Table(box=rbox.SIMPLE, show_header=True, show_edge=False)
                t.add_column("Market", min_width=14)
                t.add_column("Avg return", justify="right")
                t.add_column("% positive", justify="right")
                t.add_column("", min_width=14)
                for ticker, name in FUTURES.items():
                    c = correlate(ticker, dates)
                    t.add_row(
                        name,
                        f"[{_color(c['avg'])}]{_sgn(c['avg'])}{c['avg']:.2f}%[/{_color(c['avg'])}]",
                        f"{c['pct_pos']:.0f}%↑",
                        _bar(c["avg"]),
                    )
                _con.print(t)
            else:
                print(f"\n  {a['symbol']} {a['name']}  ({len(dates)} occurrences):")
                for ticker, name in FUTURES.items():
                    c = correlate(ticker, dates)
                    print(f"    {name:<15}  avg {_sgn(c['avg'])}{c['avg']:.2f}%  "
                          f"{c['pct_pos']:.0f}%↑  {_bar(c['avg'])}")

    if RICH:
        _con.print()
    else:
        print()


def _section(title: str) -> None:
    if RICH:
        _con.print(f"\n[bold yellow]{title}[/bold yellow]")
        _con.print("─" * 56)
    else:
        print(f"\n── {title} {'─' * max(0, 56 - len(title))}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Astrological pattern tracker for futures markets")
    parser.add_argument("--watch", action="store_true",
                        help="Refresh every 60 minutes (Ctrl+C to stop)")
    args = parser.parse_args()

    if args.watch:
        while True:
            try:
                print_report()
                if RICH:
                    _con.print("[dim]  ↻ Next refresh in 60 min — Ctrl+C to exit[/dim]")
                else:
                    print("  Next refresh in 60 min — Ctrl+C to exit")
                time.sleep(3600)
            except KeyboardInterrupt:
                print("\nStopped.")
                break
    else:
        print_report()


if __name__ == "__main__":
    main()
