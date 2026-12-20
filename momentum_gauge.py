#!/usr/bin/env python3
"""
Repo 4 (Trade CEO) — Momentum Health, Stall Detector, Session & Calendar Runway
===============================================================================
  - Stall / Time-Decay Detector (>= 16h trapped between -0.4R and +0.5R with flat EMAs)
  - Session-Aware Tightening Guard (blocks stop tightening during thin Asian drift 00-05 UTC)
  - FX/Metals Weekend Closure Guard (Fri 22:00 UTC -> Sun 22:00 UTC) so 24/7 crypto still trails
  - ForexFactory Red-Folder 48h Heavyweight Macro Calendar Runway
  - Friday Weekend-Gap Review Trigger (18:00-20:00 UTC)
"""

from datetime import datetime, timezone
from typing import Dict, List, Tuple
import numpy as np
import pandas as pd
import requests

FF_CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"


def fetch_red_folder_events() -> List[Dict]:
    try:
        r = requests.get(
            FF_CALENDAR_URL,
            timeout=12,
            headers={"User-Agent": "DemonVanitasRepo4/1.0"},
        )
        if r.status_code != 200:
            return []
        raw = r.json()
        if not isinstance(raw, list):
            return []
    except Exception:
        return []

    events = []
    for ev in raw:
        if str(ev.get("impact", "")).lower() != "high":
            continue
        dt_str = ev.get("date")
        if not dt_str:
            continue
        try:
            dt_ev = datetime.fromisoformat(dt_str).astimezone(timezone.utc)
            events.append({
                "country": str(ev.get("country", "")).upper(),
                "title": str(ev.get("title", "Red-Folder Event")),
                "dt_utc": dt_ev,
            })
        except Exception:
            continue
    return events


def check_calendar_runway(
    currencies: Tuple[str, ...],
    events: List[Dict],
    now_utc: datetime,
) -> Tuple[List[str], List[str], bool]:
    within_12h, within_48h = [], []
    for ev in events:
        if ev["country"] not in currencies:
            continue
        hrs = (ev["dt_utc"] - now_utc).total_seconds() / 3600.0
        if -1.0 <= hrs <= 12.0:
            within_12h.append(f"{ev['country']} {ev['title']} ({hrs:+.1f}h)")
        if 0.0 <= hrs <= 48.0:
            within_48h.append(f"{ev['country']} {ev['title']} ({hrs:.0f}h)")
    return within_12h, within_48h, (len(within_48h) == 0)


def is_asian_drift_session(now_utc: datetime) -> bool:
    return 0 <= now_utc.hour < 5


def is_london_ny_active(now_utc: datetime) -> bool:
    return 7 <= now_utc.hour < 20


def is_friday_gap_window(now_utc: datetime) -> bool:
    return now_utc.weekday() == 4 and 18 <= now_utc.hour <= 20


def is_fx_weekend_closed(now_utc: datetime) -> bool:
    """
    Standard FX / Gold weekend closure:
    Friday >= 22:00 UTC, all Saturday, Sunday < 22:00 UTC.
    24/7 crypto (ETH/USD) remains tradable during this window.
    """
    wd = now_utc.weekday()
    if wd == 5:
        return True
    if wd == 4 and now_utc.hour >= 22:
        return True
    if wd == 6 and now_utc.hour < 22:
        return True
    return False


def evaluate_momentum_and_stall(
    df_1h: pd.DataFrame,
    direction: str,
    unrealized_r: float,
    hours_open: float,
) -> Dict:
    if df_1h.empty or len(df_1h) < 10:
        return {"momentum_score": 50, "ema13_broken": False, "stalled": False, "reason": "insufficient_bars"}

    last = df_1h.iloc[-1]
    prev3 = df_1h.iloc[-4]
    c = float(last["close"])
    e13 = float(last["ema13"])
    e55 = float(last["ema55"])
    atr = float(last["atr"])
    vol = float(last["volume"])
    vol_ma = float(last["vol_ma20"]) if np.isfinite(last["vol_ma20"]) else 0.0

    e13_slope = (e13 - float(prev3["ema13"])) / max(atr, 1e-9)
    sep_atr = abs(e13 - e55) / max(atr, 1e-9)

    if direction == "BUY":
        ema13_broken = c < e13
        slope_aligned = e13_slope > 0.08
        aligned_stack = e13 > e55
    else:
        ema13_broken = c > e13
        slope_aligned = e13_slope < -0.08
        aligned_stack = e13 < e55

    score = 50
    score += 18 if aligned_stack else -15
    score += 15 if slope_aligned else -10
    score += 10 if not ema13_broken else -15
    if vol > 0 and vol_ma > 0:
        score += 7 if vol >= vol_ma else -5
    score = int(max(0, min(100, score)))

    stalled = (
        hours_open >= 16.0
        and -0.40 <= unrealized_r <= 0.50
        and sep_atr < 0.35
        and not slope_aligned
    )

    reason = (
        f"Stalled {hours_open:.1f}h in dead zone ({unrealized_r:+.2f}R, EMA fan {sep_atr:.2f} ATR)"
        if stalled
        else f"Mom {score}/100 | EMA13 {'BROKEN' if ema13_broken else 'HOLDING'} | Fan {sep_atr:.2f} ATR"
    )
    return {
        "momentum_score": score,
        "ema13_broken": ema13_broken,
        "stalled": stalled,
        "sep_atr": round(sep_atr, 2),
        "reason": reason,
    }
