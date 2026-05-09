#!/usr/bin/env python3
"""
daily_plan.py — Daily Trading Plan Coordinator

Pulls structured data from two agents:
  - astro_booy.py  : moon phase, active/upcoming aspects, astrological bias
  - futures_agent.py : VWAP, FVGs, session ORBBs, volume (ES, NQ, CL, GC)

Synthesis rule: technical analysis leads (75% weight). Astrology is secondary
timing/context only. A trade MUST have technical confirmation — never astro alone.
"""

import argparse
import os
import sys
import random
import time as _time
import warnings
from datetime import datetime, timezone, timedelta
from typing import Optional

warnings.filterwarnings("ignore")

# ── Sibling agent imports ───────────────────────────────────────────────────────

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, "astro-futures"))
sys.path.insert(0, os.path.join(_ROOT, "futures-agent"))

try:
    import ephem
    from astro_booy import active_aspects_now, upcoming_aspects, upcoming_moon_phases
    ASTRO_OK = True
except ImportError as e:
    ASTRO_OK = False
    _ASTRO_ERR = str(e)

from futures_agent import analyze_ticker, FUTURES as CHART_FUTURES, generate_chart

import pytz
ET = pytz.timezone("America/New_York")

try:
    from rich.console import Console
    from rich.table import Table
    from rich.panel import Panel
    from rich.rule import Rule
    from rich.text import Text
    from rich import box
    HAS_RICH = True
    console = Console()
except ImportError:
    HAS_RICH = False

# ── Which instruments to plan ───────────────────────────────────────────────────

PLAN_INSTRUMENTS = {
    "ES": "ES=F",
    "NQ": "NQ=F",
    "GC": "GC=F",
}

# ── Astro bias scoring ──────────────────────────────────────────────────────────

# Bullish planets = expansion / harmony; bearish = contraction / aggression
PLANET_POLARITY = {
    "Sun":      0,    # directional but neutral
    "Mercury":  0,    # choppy when stressed, not inherently directional
    "Venus":   +1,    # harmony, appetite for risk
    "Mars":    -1,    # aggression, sharp reversals
    "Jupiter": +1,    # expansion, upside
    "Saturn":  -1,    # contraction, discipline, downside pressure
}

# Harmonious aspects amplify planet polarity; stress aspects invert/disrupt it
ASPECT_MULT = {
    "Trine":       +1,
    "Sextile":     +1,
    "Conjunction":  0,   # focal / intensifying — neutral for scoring
    "Square":      -1,
    "Opposition":  -1,
}

STRESS_ASPECTS = {"Square", "Opposition"}
HARM_ASPECTS   = {"Trine", "Sextile"}


def score_aspects(aspects: list[dict]) -> dict:
    """
    Reduce active aspects to a numeric bias score and volatility flag.
    Score > 0 → bullish tilt; < 0 → bearish tilt; ≈ 0 → neutral.
    """
    score        = 0.0
    stress_pairs: list[str] = []
    lines:        list[str] = []

    for a in aspects:
        p1, p2   = a["p1"], a["p2"]
        asp_name = a["asp"]
        orb      = a["orb"]
        weight   = 1.0 - orb / 1.5   # tighter orb = higher weight

        pol_avg    = (PLANET_POLARITY.get(p1, 0) + PLANET_POLARITY.get(p2, 0)) / 2
        multiplier = ASPECT_MULT.get(asp_name, 0)
        delta      = pol_avg * multiplier * weight
        score     += delta

        if asp_name in STRESS_ASPECTS:
            stress_pairs.append(f"{p1} {asp_name} {p2}")

        tag = "+" if delta > 0.05 else "−" if delta < -0.05 else "∼"
        lines.append(f"  {tag} {a['symbol']} {a['name']}  (orb {orb:.1f}°)")

    if score > 0.3:
        bias = "bullish"
    elif score < -0.3:
        bias = "bearish"
    else:
        bias = "neutral"

    return {
        "score":        score,
        "bias":         bias,
        "volatile":     len(stress_pairs) >= 2,
        "stress_pairs": stress_pairs,
        "lines":        lines,
    }


def get_moon_context() -> dict:
    """Current moon phase name, illumination %, and market bias."""
    moon = ephem.Moon()
    moon.compute()
    illum = moon.moon_phase * 100

    prev_new  = ephem.previous_new_moon(ephem.now())
    next_new  = ephem.next_new_moon(ephem.now())
    cycle_pct = float(ephem.now() - prev_new) / float(next_new - prev_new) * 100

    if cycle_pct < 2 or cycle_pct > 98:
        name, bias = "New Moon",            "new-cycle / neutral"
    elif cycle_pct < 25:
        name, bias = "Waxing Crescent",     "mild bullish momentum"
    elif cycle_pct < 27:
        name, bias = "First Quarter",       "inflection — watch for reversal"
    elif cycle_pct < 50:
        name, bias = "Waxing Gibbous",      "bullish continuation"
    elif cycle_pct < 52:
        name, bias = "Full Moon",           "reversal risk — tighten profits"
    elif cycle_pct < 75:
        name, bias = "Waning Gibbous",      "distribution / fading"
    elif cycle_pct < 77:
        name, bias = "Last Quarter",        "inflection — bearish lean"
    else:
        name, bias = "Waning Crescent",     "bearish momentum"

    return {"name": name, "illum": illum, "cycle_pct": cycle_pct, "bias": bias}


def get_astro_context() -> dict:
    """Collect all astro data and return a single context dict."""
    active   = active_aspects_now()
    upcoming = upcoming_aspects(days=7)[:5]
    moon     = get_moon_context()
    scored   = score_aspects(active)

    return {
        "active":   active,
        "upcoming": upcoming,
        "moon":     moon,
        "bias":     scored["bias"],
        "volatile": scored["volatile"],
        "stress":   scored["stress_pairs"],
        "score":    scored["score"],
        "lines":    scored["lines"],
    }

# ── Technical consensus ─────────────────────────────────────────────────────────


def tech_consensus(results: list[Optional[dict]]) -> str:
    """Majority VWAP bias across all instruments."""
    bulls = sum(1 for r in results if r and r["vwap_bias"] == "bullish")
    bears = sum(1 for r in results if r and r["vwap_bias"] == "bearish")
    if bulls > bears:
        return "bullish"
    elif bears > bulls:
        return "bearish"
    return "neutral"

# ── Key levels ──────────────────────────────────────────────────────────────────


def key_levels(result: dict) -> dict:
    price = result["current_price"]
    vwap  = result["current_vwap"]
    orbb  = result["orbb"]
    fvgs  = result["fvgs"]

    supports:     list[float] = []
    resistances:  list[float] = []

    # VWAP
    (supports if price > vwap else resistances).append(round(vwap, 2))

    # Session ORBBs
    for sname, lvl in orbb.items():
        if not lvl:
            continue
        tag = sname[:3]
        if price > lvl["or_high"]:
            supports.append(("or_high", tag, round(lvl["or_high"], 2)))
            supports.append(("or_low",  tag, round(lvl["or_low"],  2)))
        elif price < lvl["or_low"]:
            resistances.append(("or_high", tag, round(lvl["or_high"], 2)))
            resistances.append(("or_low",  tag, round(lvl["or_low"],  2)))
        else:
            resistances.append(("or_high", tag, round(lvl["or_high"], 2)))
            supports.append(   ("or_low",  tag, round(lvl["or_low"],  2)))

    # FVGs
    for fvg in fvgs:
        if fvg["type"] == "bullish" and fvg["top"] < price:
            supports.append(("fvg", "bull", round(fvg["mid"], 2)))
        elif fvg["type"] == "bearish" and fvg["bottom"] > price:
            resistances.append(("fvg", "bear", round(fvg["mid"], 2)))

    def _sort_key(x):
        return x[2] if isinstance(x, tuple) else x

    return {
        "support":    sorted(supports,    key=_sort_key, reverse=True)[:5],
        "resistance": sorted(resistances, key=_sort_key)[:5],
    }


def _level_str(lvl) -> str:
    if isinstance(lvl, tuple):
        kind, tag, val = lvl
        label = f"{tag} OR {'High' if kind == 'or_high' else 'Low'}" if kind.startswith("or") else f"{tag.title()} FVG"
        return f"{val:.2f}  [{label}]"
    return f"{lvl:.2f}  [VWAP]"

# ── Setup generation ────────────────────────────────────────────────────────────


def _rr(entry: float, stop: float, target: float) -> float:
    risk   = abs(entry - stop)
    reward = abs(target - entry)
    return round(reward / risk, 1) if risk > 0 else 0.0


def generate_setups(result: dict, astro: dict) -> list[dict]:
    price      = result["current_price"]
    vwap       = result["current_vwap"]
    vbias      = result["vwap_bias"]
    orbb       = result["orbb"]
    fvgs       = result["fvgs"]
    vol        = result["volume"]
    volatile   = astro["volatile"]
    ny         = orbb.get("New York")
    lon        = orbb.get("London")

    setups: list[dict] = []

    def _conf(base: str) -> str:
        return "MODERATE" if (volatile or base == "LOWER") else base

    # ── Setup 1: VWAP pullback / rejection ─────────────────────────────────────
    if vbias == "bullish":
        entry = round(vwap + abs(price - vwap) * 0.05, 2)   # just above VWAP
        stop  = round(vwap - abs(price - vwap) * 0.40, 2)
        tp1   = round(entry + (entry - stop) * 1.2, 2)
        tp2   = round(entry + (entry - stop) * 2.5, 2)
        setups.append({
            "name":  "VWAP Pullback Long",
            "conf":  _conf("HIGH"),
            "bias":  "bullish",
            "thesis": f"Price trading above VWAP ({vwap:.2f}). A pullback to VWAP "
                      "is the highest-probability long entry — institutional cost basis support.",
            "entry":        f"{entry:.2f}  (VWAP touch + bullish rejection candle)",
            "stop":         f"{stop:.2f}  (below VWAP — bias flip confirmed)",
            "tp1":          f"{tp1:.2f}",
            "tp2":          f"{tp2:.2f}",
            "rr1":          _rr(entry, stop, tp1),
            "rr2":          _rr(entry, stop, tp2),
            "conditions": [
                "Price tests VWAP from above — do not enter if approaching from below",
                "Require a rejection candle (pin bar, bullish engulf, or morning star)",
                f"Volume ≥ 0.8× average on entry bar  (current {vol['vol_ratio']:.1f}×)",
                "Entry only valid in first 2 hours of NY session or at London close",
            ],
            "invalidation": f"15-min close below VWAP ({vwap:.2f})",
        })
    else:
        entry = round(vwap - abs(price - vwap) * 0.05, 2)
        stop  = round(vwap + abs(price - vwap) * 0.40, 2)
        tp1   = round(entry - (stop - entry) * 1.2, 2)
        tp2   = round(entry - (stop - entry) * 2.5, 2)
        setups.append({
            "name":  "VWAP Rejection Short",
            "conf":  _conf("HIGH"),
            "bias":  "bearish",
            "thesis": f"Price trading below VWAP ({vwap:.2f}). Rallies to VWAP "
                      "are distribution opportunities — institutional overhead supply.",
            "entry":        f"{entry:.2f}  (VWAP test from below + bearish rejection candle)",
            "stop":         f"{stop:.2f}  (above VWAP — bias flip)",
            "tp1":          f"{tp1:.2f}",
            "tp2":          f"{tp2:.2f}",
            "rr1":          _rr(entry, stop, tp1),
            "rr2":          _rr(entry, stop, tp2),
            "conditions": [
                "Price rallies to VWAP and shows rejection",
                "Bearish engulf, shooting star, or evening star required",
                f"Volume ≥ 0.8× average  (current {vol['vol_ratio']:.1f}×)",
            ],
            "invalidation": f"15-min close above VWAP ({vwap:.2f})",
        })

    # ── Setup 2: Opening Range Breakout continuation ────────────────────────────
    if ny:
        if ny.get("breakout_time") and vbias == "bullish":
            bo_time = ny["breakout_time"].strftime("%H:%M")
            entry   = round(ny["or_high"], 2)
            stop    = round(ny["or_mid"],  2)
            tp1     = round(entry + (entry - stop) * 1.5, 2)
            tp2     = round(entry + (entry - stop) * 3.0, 2)
            setups.append({
                "name":  "NY OR Breakout Continuation",
                "conf":  _conf("HIGH"),
                "bias":  "bullish",
                "thesis": f"NY session broke above the opening range at {bo_time}. "
                          "OR High flips to support on any pullback.",
                "entry":        f"{entry:.2f}  (OR High retest as support)",
                "stop":         f"{stop:.2f}  (OR midpoint — breakout negated)",
                "tp1":          f"{tp1:.2f}",
                "tp2":          f"{tp2:.2f}",
                "rr1":          _rr(entry, stop, tp1),
                "rr2":          _rr(entry, stop, tp2),
                "conditions": [
                    f"Pullback to OR High ({ny['or_high']:.2f}) after confirmed breakout",
                    "Rejection or base-build at OR High, not a through-break",
                    "Volume should contract on pullback, expand on new high",
                ],
                "invalidation": f"Close back inside OR range (below {ny['or_high']:.2f})",
            })
        elif ny.get("breakdown_time") and vbias == "bearish":
            bd_time = ny["breakdown_time"].strftime("%H:%M")
            entry   = round(ny["or_low"], 2)
            stop    = round(ny["or_mid"], 2)
            tp1     = round(entry - (stop - entry) * 1.5, 2)
            tp2     = round(entry - (stop - entry) * 3.0, 2)
            setups.append({
                "name":  "NY OR Breakdown Continuation",
                "conf":  _conf("HIGH"),
                "bias":  "bearish",
                "thesis": f"NY session broke below the opening range at {bd_time}. "
                          "OR Low acts as resistance on any bounce.",
                "entry":        f"{entry:.2f}  (OR Low retest as resistance)",
                "stop":         f"{stop:.2f}  (OR midpoint)",
                "tp1":          f"{tp1:.2f}",
                "tp2":          f"{tp2:.2f}",
                "rr1":          _rr(entry, stop, tp1),
                "rr2":          _rr(entry, stop, tp2),
                "conditions": [
                    f"Rally back to OR Low ({ny['or_low']:.2f}) then rejection",
                    "Failed retest candle — close back below OR Low",
                    "Volume expansion on resumption of breakdown",
                ],
                "invalidation": f"Close back inside OR range (above {ny['or_low']:.2f})",
            })

    # ── Setup 3: Nearby FVG fill ────────────────────────────────────────────────
    for fvg in result.get("nearby_fvgs", [])[:2]:
        if fvg["type"] == "bullish" and vbias == "bullish":
            entry = round(fvg["mid"], 2)
            stop  = round(fvg["bottom"] - (fvg["top"] - fvg["bottom"]) * 0.4, 2)
            tp1   = round(entry + (entry - stop) * 1.5, 2)
            tp2   = round(entry + (entry - stop) * 2.5, 2)
            setups.append({
                "name":  f"Bullish FVG Support  ({fvg['bottom']:.2f}–{fvg['top']:.2f})",
                "conf":  _conf("MODERATE"),
                "bias":  "bullish",
                "thesis": "Unmitigated bullish imbalance below current price. "
                          "Price commonly revisits the gap before the next impulsive leg.",
                "entry":        f"{entry:.2f}  (FVG midpoint — wait for absorption)",
                "stop":         f"{stop:.2f}  (below FVG bottom)",
                "tp1":          f"{tp1:.2f}",
                "tp2":          f"{tp2:.2f}",
                "rr1":          _rr(entry, stop, tp1),
                "rr2":          _rr(entry, stop, tp2),
                "conditions": [
                    "Price must enter the FVG zone — do not anticipate",
                    "Wait for absorption / indecision candle inside the gap",
                    "VWAP must remain above entry price at time of entry",
                ],
                "invalidation": f"Full candle close below FVG bottom ({fvg['bottom']:.2f})",
            })
        elif fvg["type"] == "bearish" and vbias == "bearish":
            entry = round(fvg["mid"], 2)
            stop  = round(fvg["top"] + (fvg["top"] - fvg["bottom"]) * 0.4, 2)
            tp1   = round(entry - (stop - entry) * 1.5, 2)
            tp2   = round(entry - (stop - entry) * 2.5, 2)
            setups.append({
                "name":  f"Bearish FVG Resistance  ({fvg['bottom']:.2f}–{fvg['top']:.2f})",
                "conf":  _conf("MODERATE"),
                "bias":  "bearish",
                "thesis": "Unmitigated bearish imbalance overhead. "
                          "Rallies into this zone are distribution opportunities.",
                "entry":        f"{entry:.2f}  (FVG midpoint — wait for rejection candle)",
                "stop":         f"{stop:.2f}  (above FVG top)",
                "tp1":          f"{tp1:.2f}",
                "tp2":          f"{tp2:.2f}",
                "rr1":          _rr(entry, stop, tp1),
                "rr2":          _rr(entry, stop, tp2),
                "conditions": [
                    "Price must reach the FVG — do not short below it",
                    "Bearish rejection candle inside the gap required",
                    "VWAP must remain below entry at time of entry",
                ],
                "invalidation": f"Full candle close above FVG top ({fvg['top']:.2f})",
            })

    return setups

# ── No-trade conditions ─────────────────────────────────────────────────────────


def no_trade_conditions(result: dict, astro: dict) -> list[str]:
    ny    = result["orbb"].get("New York")
    lon   = result["orbb"].get("London")
    vwap  = result["current_vwap"]
    vol   = result["volume"]
    vbias = result["vwap_bias"]
    moon  = astro["moon"]

    items = []

    # Price structure breaks
    if vbias == "bullish" and ny:
        items.append(f"15-min close below NY OR Low ({ny['or_low']:.2f}) — short-term bias flip")
    elif vbias == "bearish" and ny:
        items.append(f"15-min close above NY OR High ({ny['or_high']:.2f}) — short-term bias flip")

    # Volume
    items.append(f"Signal bar volume below 0.5× average  (current {vol['vol_ratio']:.1f}×)")

    # Conflicting structure
    nearby_bull = sum(1 for f in result["nearby_fvgs"] if f["type"] == "bullish")
    nearby_bear = sum(1 for f in result["nearby_fvgs"] if f["type"] == "bearish")
    if nearby_bull >= 1 and nearby_bear >= 1:
        items.append("Conflicting FVGs on both sides of price — wait for resolution")

    # News
    items.append("Within 15 minutes of a scheduled FOMC, NFP, CPI, or PPI release")

    # Astro stress
    if astro["volatile"]:
        items.append(f"Stress aspects active ({', '.join(astro['stress'])}) — size down or wait for structure")

    # Moon reversal
    if "reversal" in moon["bias"] or "inflection" in moon["bias"]:
        items.append(f"Moon phase: {moon['name']} — {moon['bias']}. Avoid holding through session close.")

    return items


def invalidations(result: dict) -> list[str]:
    ny   = result["orbb"].get("New York")
    lon  = result["orbb"].get("London")
    vwap = result["current_vwap"]
    vbias = result["vwap_bias"]

    items = []
    if vbias == "bullish":
        items.append(f"15-min close below VWAP ({vwap:.2f}) — primary bias invalidated")
        if ny:
            items.append(f"Close back inside NY OR range (below {ny['or_high']:.2f})")
        if lon:
            items.append(f"Loss of London OR Low ({lon['or_low']:.2f}) exposes lower targets")
    else:
        items.append(f"15-min close above VWAP ({vwap:.2f}) — primary bias invalidated")
        if ny:
            items.append(f"Close back inside NY OR range (above {ny['or_low']:.2f})")
        if lon:
            items.append(f"Reclaim of London OR High ({lon['or_high']:.2f}) expands upside")

    return items

# ── Discipline rules ────────────────────────────────────────────────────────────

_RULES: dict[tuple, list[str]] = {
    ("bullish", "bullish"): [
        "Stars and price are aligned. Don't over-trade the confirmation — one clean setup is enough.",
        "Trend is your best friend today. Let the first winner run before sizing into a second.",
    ],
    ("bullish", "neutral"): [
        "Clean technical trend, quiet skies. Execute the plan. No overthinking.",
        "Price has spoken. Your job is to wait at your level — not to predict or chase.",
    ],
    ("bullish", "bearish"): [
        "Chart says long, astrology says caution. Technical rules. Take only A+ setups and use tighter risk.",
        "Conflicting signals. This is a 'chart-only' day. Size normal, exit early, ignore the narrative.",
    ],
    ("bearish", "bearish"): [
        "Structure and timing align to the downside. Sell the rip, hold for targets, don't flip early.",
        "Bearish conviction. Your edge today is patience — wait for the bounce, then execute.",
    ],
    ("bearish", "neutral"): [
        "Bearish structure, no cosmic interference. Path of least resistance is down.",
        "Sell the rallies. Do not try to pick the low. The market tells you when it's done.",
    ],
    ("bearish", "bullish"): [
        "Price bearish, astrology supportive — chop risk is elevated. Smaller size, tighter targets.",
        "Don't fight either signal. Wait for technical confirmation, ignore the astro tailwind until the chart agrees.",
    ],
    ("neutral", "bullish"): [
        "No technical edge today despite astro support. Sit on your hands — astrology alone is never a trade.",
        "Mixed technical picture. Reduce size, wait for a clean break, and let the market define direction.",
    ],
    ("neutral", "bearish"): [
        "Mixed technicals in a bearish astro environment. Stay small and reactive, not predictive.",
        "No trade is a trade. If the levels aren't clean, protect capital and reassess at the next session open.",
    ],
    ("neutral", "neutral"): [
        "Everything is quiet. No technical edge, no cosmic context. This is a paper-trading day.",
        "Chop environment. Any entry here is a low-probability gamble. Sit out and study the tape.",
    ],
}


def discipline_rule(tech_bias: str, astro_bias: str) -> str:
    return random.choice(_RULES.get((tech_bias, astro_bias), [
        "Trust your preparation. One setup, one entry, one opportunity at a time.",
        "The market does not owe you a trade. If it isn't there, protect the account.",
    ]))

# ── Overall bias synthesis ──────────────────────────────────────────────────────


def synthesize_bias(tech: str, astro_bias: str, volatile: bool) -> tuple[str, str]:
    """Returns (overall_bias, confidence_label). Technical always leads."""
    if volatile:
        # Stress aspects = reduce confidence, keep tech direction
        return tech, "REDUCED — volatile aspects active, size down"
    aligned = tech == astro_bias
    if tech == "neutral":
        return "neutral", "LOW — no clear technical edge"
    if aligned:
        return tech, "HIGH — technical and astro aligned"
    if astro_bias == "neutral":
        return tech, "MODERATE — technical clear, astro quiet"
    # Conflict: technical wins but flag it
    return tech, f"LOWER — astro conflict ({astro_bias}), technicals rule"

# ── Terminal report ─────────────────────────────────────────────────────────────


def _tag(bias: str) -> str:
    if not HAS_RICH:
        return {"bullish": "▲ BULLISH", "bearish": "▼ BEARISH"}.get(bias, "─ NEUTRAL")
    return {
        "bullish": "[bold green]▲ BULLISH[/bold green]",
        "bearish": "[bold red]▼ BEARISH[/bold red]",
    }.get(bias, "[yellow]─ NEUTRAL[/yellow]")


def _conf_style(conf: str) -> str:
    if not HAS_RICH:
        return conf
    if "HIGH" in conf:
        return f"[bold green]{conf}[/bold green]"
    if "LOWER" in conf or "REDUCED" in conf:
        return f"[yellow]{conf}[/yellow]"
    return f"[cyan]{conf}[/cyan]"


def print_plan(results: list[Optional[dict]], astro: dict) -> None:
    now       = datetime.now(ET)
    tc        = tech_consensus(results)
    ab        = astro["bias"]
    volatile  = astro["volatile"]
    overall, conf_label = synthesize_bias(tc, ab, volatile)
    rule = discipline_rule(tc, ab)

    if HAS_RICH:
        console.print()
        console.print(Rule(f"[bold cyan]DAILY TRADING PLAN[/bold cyan]  "
                           f"[dim]{now.strftime('%A  %B %d, %Y  ·  %H:%M ET')}[/dim]",
                           style="cyan"))
        console.print()

        # ── Macro bias panel ───────────────────────────────────────────────────
        moon  = astro["moon"]
        lines = [
            f"Overall Bias  {_tag(overall)}   Confidence: {_conf_style(conf_label)}",
            "",
            f"  Technical  {_tag(tc)}   "
            f"({sum(1 for r in results if r and r['vwap_bias']=='bullish')} of "
            f"{sum(1 for r in results if r)} instruments above VWAP)",
            f"  Astro      {_tag(ab)}   score {astro['score']:+.2f}",
            "",
            f"  Moon:  [bold]{moon['name']}[/bold]  ({moon['illum']:.0f}% illuminated)  —  {moon['bias']}",
        ]
        if astro["lines"]:
            lines.append("")
            lines.append("  [bold yellow]Active Aspects:[/bold yellow]")
            for ln in astro["lines"]:
                lines.append(f"  {ln}")
        if astro["upcoming"]:
            lines.append("")
            lines.append("  [bold yellow]Upcoming (7 days):[/bold yellow]")
            for ev in astro["upcoming"]:
                lines.append(f"    {ev['symbol']} {ev['name']}  —  {ev['date'].strftime('%b %d')}")

        if volatile:
            lines.append("")
            lines.append(f"  [bold red]⚠ Stress aspects:[/bold red] "
                         f"{', '.join(astro['stress'])}  →  reduce size, wait for confirmation")

        console.print(Panel("\n".join(lines), title="MARKET CONTEXT", border_style="cyan", padding=(0, 1)))
        console.print()

        # ── Per-instrument plans ───────────────────────────────────────────────
        for result in results:
            if result is None:
                continue

            name   = result["name"]
            price  = result["current_price"]
            vwap   = result["current_vwap"]
            vbias  = result["vwap_bias"]
            vol    = result["volume"]
            levels = key_levels(result)
            setups = generate_setups(result, astro)
            ntc    = no_trade_conditions(result, astro)
            inv    = invalidations(result)

            pct = (price - vwap) / vwap * 100
            sign = "+" if pct >= 0 else ""

            # Header
            console.print(Rule(f"[bold white]{name}[/bold white]  [dim]{result['ticker']}[/dim]  "
                               f"{price:.2f}  {_tag(vbias)}  [dim]VWAP {sign}{pct:.2f}%[/dim]",
                               style="blue"))

            # Key levels table
            tbl = Table(box=box.SIMPLE_HEAD, show_header=True, header_style="bold cyan",
                        pad_edge=False, style="dim")
            tbl.add_column("Side",       min_width=12)
            tbl.add_column("Level",      min_width=35)

            for lvl in levels["resistance"][:4]:
                tbl.add_row("[red]Resistance[/red]", _level_str(lvl))
            tbl.add_row("[dim]─ price ─[/dim]", f"[bold]{price:.2f}[/bold]")
            for lvl in levels["support"][:4]:
                tbl.add_row("[green]Support[/green]", _level_str(lvl))

            console.print(tbl)
            console.print()

            # Setups
            if setups:
                console.print(f"  [bold yellow]TRADE SETUPS ({len(setups)})[/bold yellow]")
                console.print()

            for i, s in enumerate(setups, 1):
                setup_lines = [
                    f"[dim]{s['thesis']}[/dim]",
                    "",
                    f"  Entry:        [bold]{s['entry']}[/bold]",
                    f"  Stop:         {s['stop']}",
                    f"  TP1:          {s['tp1']}  (R:R {s['rr1']}:1)",
                    f"  TP2:          {s['tp2']}  (R:R {s['rr2']}:1)",
                    "",
                    "  [yellow]Entry conditions:[/yellow]",
                ]
                for c in s["conditions"]:
                    setup_lines.append(f"    • {c}")
                setup_lines.append("")
                setup_lines.append(f"  [red]Invalidation:[/red]  {s['invalidation']}")

                title = (f"Setup {i}  ·  {s['name']}  ·  "
                         f"{_tag(s['bias'])}  ·  {_conf_style(s['conf'])}")
                console.print(Panel("\n".join(setup_lines), title=title,
                                    border_style="green" if s["bias"] == "bullish" else "red",
                                    padding=(0, 1)))

            # No-trade conditions
            nt_text = "\n".join(f"  ✗ {c}" for c in ntc)
            console.print(Panel(nt_text, title="[bold red]NO-TRADE CONDITIONS[/bold red]",
                                border_style="red", padding=(0, 1)))

            # Invalidations
            inv_text = "\n".join(f"  ⚡ {iv}" for iv in inv)
            console.print(Panel(inv_text, title="[bold yellow]INVALIDATIONS[/bold yellow]",
                                border_style="yellow", padding=(0, 1)))
            console.print()

        # ── Discipline rule ────────────────────────────────────────────────────
        console.print(Panel(
            f'[bold italic]"{rule}"[/bold italic]',
            title="[bold magenta]EMOTIONAL DISCIPLINE RULE FOR TODAY[/bold magenta]",
            border_style="magenta", padding=(0, 2)
        ))
        console.print()

    else:
        # Plain-text fallback
        w = 68
        print(f"\n{'═'*w}")
        print(f"  DAILY TRADING PLAN  ·  {now.strftime('%A %B %d, %Y  %H:%M ET')}")
        print(f"{'═'*w}")
        moon = astro["moon"]
        print(f"\n  MARKET BIAS:  {overall.upper()}  ({conf_label})")
        print(f"  Technical:    {tc.upper()}")
        print(f"  Astro:        {ab.upper()}  (score {astro['score']:+.2f})")
        print(f"  Moon:         {moon['name']}  {moon['illum']:.0f}%  — {moon['bias']}")

        for result in results:
            if result is None:
                continue
            print(f"\n  {'─'*60}")
            print(f"  {result['name']} ({result['ticker']})  {result['current_price']:.2f}  [{result['vwap_bias'].upper()}]")
            levels = key_levels(result)
            print(f"  Key Resistance: {', '.join(_level_str(l) for l in levels['resistance'][:3])}")
            print(f"  Key Support:    {', '.join(_level_str(l) for l in levels['support'][:3])}")
            for i, s in enumerate(generate_setups(result, astro), 1):
                print(f"\n  Setup {i}: {s['name']}  [{s['conf']}]")
                print(f"    Entry: {s['entry']}")
                print(f"    Stop:  {s['stop']}")
                print(f"    TP1:   {s['tp1']}  R:R {s['rr1']}:1")
                print(f"    TP2:   {s['tp2']}  R:R {s['rr2']}:1")
                print(f"    Invalid: {s['invalidation']}")
            print(f"\n  No-trade conditions:")
            for c in no_trade_conditions(result, astro):
                print(f"    ✗ {c}")

        print(f"\n  {'─'*60}")
        print(f'  DISCIPLINE: "{rule}"')
        print(f"  {'─'*60}\n")

# ── Markdown file output ────────────────────────────────────────────────────────


def write_plan_markdown(results: list[Optional[dict]], astro: dict) -> None:
    """Write the trading plan as Markdown to trading-plan.md in this directory."""
    now = datetime.now(ET)
    tc = tech_consensus(results)
    ab = astro["bias"]
    volatile = astro["volatile"]
    overall, conf_label = synthesize_bias(tc, ab, volatile)
    rule = discipline_rule(tc, ab)
    moon = astro["moon"]

    lines: list[str] = []
    lines.append("# Daily Trading Plan")
    lines.append(f"**{now.strftime('%A, %B %d, %Y  ·  %H:%M ET')}**")
    lines.append("")
    lines.append("## Market Context")
    lines.append("")
    lines.append("| | |")
    lines.append("|---|---|")
    lines.append(f"| Overall Bias | **{overall.upper()}** — {conf_label} |")
    lines.append(f"| Technical | {tc.upper()} |")
    lines.append(f"| Astro | {ab.upper()} (score {astro['score']:+.2f}) |")
    lines.append(f"| Moon | {moon['name']} ({moon['illum']:.0f}% illuminated) — {moon['bias']} |")
    lines.append("")

    if astro["lines"]:
        lines.append("**Active Aspects:** " + " | ".join(astro["lines"]))
        lines.append("")

    if astro["upcoming"]:
        lines.append("**Upcoming (7 days):**")
        for ev in astro["upcoming"]:
            lines.append(f"- {ev['symbol']} {ev['name']} — {ev['date'].strftime('%b %d')}")
        lines.append("")

    if volatile:
        lines.append(f"> ⚠ **Stress aspects:** {', '.join(astro['stress'])} — reduce size, wait for confirmation")
        lines.append("")

    for result in results:
        if result is None:
            continue
        name = result["name"]
        price = result["current_price"]
        vwap = result["current_vwap"]
        vbias = result["vwap_bias"]
        levels = key_levels(result)
        setups = generate_setups(result, astro)
        ntc = no_trade_conditions(result, astro)
        inv = invalidations(result)
        pct = (price - vwap) / vwap * 100
        sign = "+" if pct >= 0 else ""

        lines.append("---")
        lines.append("")
        lines.append(f"## {name} ({result['ticker']}) — {price:.2f} [{vbias.upper()}]")
        lines.append(f"VWAP: {vwap:.2f} ({sign}{pct:.2f}%)")
        lines.append("")
        lines.append("### Key Levels")
        lines.append("")
        lines.append("| Side | Level |")
        lines.append("|---|---|")
        for lvl in levels["resistance"][:4]:
            lines.append(f"| Resistance | {_level_str(lvl)} |")
        lines.append(f"| **— price —** | **{price:.2f}** |")
        for lvl in levels["support"][:4]:
            lines.append(f"| Support | {_level_str(lvl)} |")
        lines.append("")

        if setups:
            lines.append(f"### Trade Setups ({len(setups)})")
            lines.append("")
            for i, s in enumerate(setups, 1):
                arrow = "▲" if s["bias"] == "bullish" else ("▼" if s["bias"] == "bearish" else "─")
                lines.append(f"#### Setup {i}: {s['name']} [{s['conf']}] {arrow}")
                lines.append("")
                lines.append(s["thesis"])
                lines.append("")
                lines.append("| | |")
                lines.append("|---|---|")
                lines.append(f"| Entry | {s['entry']} |")
                lines.append(f"| Stop | {s['stop']} |")
                lines.append(f"| TP1 | {s['tp1']} (R:R {s['rr1']}:1) |")
                lines.append(f"| TP2 | {s['tp2']} (R:R {s['rr2']}:1) |")
                lines.append(f"| Invalidation | {s['invalidation']} |")
                lines.append("")
                if s.get("conditions"):
                    lines.append("**Entry conditions:**")
                    for c in s["conditions"]:
                        lines.append(f"- {c}")
                lines.append("")

        lines.append("### No-Trade Conditions")
        lines.append("")
        for c in ntc:
            lines.append(f"- ✗ {c}")
        lines.append("")
        lines.append("### Invalidations")
        lines.append("")
        for iv in inv:
            lines.append(f"- ⚡ {iv}")
        lines.append("")

    lines.append("---")
    lines.append("")
    lines.append(f"> **Discipline Rule:** *{rule}*")
    lines.append("")
    lines.append(f"*Generated {now.strftime('%Y-%m-%d %H:%M:%S ET')}*")

    plan_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "trading-plan.md")
    with open(plan_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    _log(f"Plan written → {plan_path}")


# ── Entry point ─────────────────────────────────────────────────────────────────


def _log(msg: str) -> None:
    if HAS_RICH:
        console.print(f"  [dim]{msg}[/dim]")
    else:
        print(f"  {msg}")


def _run_once() -> None:
    # ── Astro context ──────────────────────────────────────────────────────────
    if not ASTRO_OK:
        if HAS_RICH:
            console.print(f"  [red]Astro agent unavailable:[/red] {_ASTRO_ERR}")
            console.print("  [dim]Run: pip install ephem  in this venv[/dim]")
        else:
            print(f"  Astro unavailable: {_ASTRO_ERR}")
        astro = {
            "active": [], "upcoming": [], "moon": {"name": "Unknown", "illum": 0,
            "cycle_pct": 0, "bias": "unknown"}, "bias": "neutral",
            "volatile": False, "stress": [], "score": 0.0, "lines": [],
        }
    else:
        _log("Reading astrological context…")
        astro = get_astro_context()

    # ── Chart analysis (clear cache so data is fresh) ──────────────────────────
    from futures_agent import _price_cache
    _price_cache.clear()

    results: list[Optional[dict]] = []
    for name, ticker in PLAN_INSTRUMENTS.items():
        _log(f"Analyzing {name} ({ticker})…")
        r = analyze_ticker(name, ticker)
        results.append(r)
        if r is not None:
            generate_chart(r)

    # ── Synthesize and print plan ──────────────────────────────────────────────
    print_plan(results, astro)
    write_plan_markdown(results, astro)


def main() -> None:
    parser = argparse.ArgumentParser(description="Daily Trading Plan coordinator")
    parser.add_argument("--watch", action="store_true",
                        help="Refresh every 15 minutes (Ctrl+C to stop)")
    args = parser.parse_args()

    if args.watch:
        while True:
            try:
                _run_once()
                if HAS_RICH:
                    console.print("[dim]  ↻ Next refresh in 15 min — Ctrl+C to exit[/dim]")
                else:
                    print("  Next refresh in 15 min — Ctrl+C to exit")
                _time.sleep(900)
            except KeyboardInterrupt:
                print("\nStopped.")
                break
    else:
        _run_once()


if __name__ == "__main__":
    main()
