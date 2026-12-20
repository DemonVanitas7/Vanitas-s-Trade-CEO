#!/usr/bin/env python3
"""
Repo 4 (Trade CEO) — Structure, Weekly Fibonacci Pivots & 4H Invalidation Mapper
================================================================================
Pure technical post-entry structure helper (zero write access to Repo 3):
  - Computes 1H/4H ATR(14), EMA(13), EMA(55), Volume MA(20)
  - Calculates prior-week Weekly Fibonacci Pivots (P, R1-R3, S1-S3) from 1H OHLC
  - Measures exact R-distance to the next opposing Weekly Pivot wall
  - Detects confirmed 1H swing lows/highs (for anti-choke structural trailing)
  - Detects 4H CHoCH thesis invalidation on closed 4H candles
  - Detects 1H climax blow-off candles (>= 2.5 * ATR in favor) for partial profit lock
"""

from typing import Dict, List, Optional, Tuple
import numpy as np
import pandas as pd


def add_indicators(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    prev_c = df["close"].shift(1)
    tr = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_c).abs(),
            (df["low"] - prev_c).abs(),
        ],
        axis=1,
    ).max(axis=1)
    df["atr"] = tr.ewm(alpha=1.0 / 14.0, adjust=False).mean()
    df["ema13"] = df["close"].ewm(span=13, adjust=False).mean()
    df["ema55"] = df["close"].ewm(span=55, adjust=False).mean()
    if "volume" not in df.columns:
        df["volume"] = 0.0
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
    df["vol_ma20"] = df["volume"].rolling(20, min_periods=5).mean()
    return df


def resample_4h(df_1h: pd.DataFrame) -> pd.DataFrame:
    tmp = df_1h.set_index("datetime")
    df_4h = (
        tmp.resample("4h", label="left", closed="left")
        .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
        .dropna(subset=["open", "high", "low", "close"])
        .reset_index()
    )
    if len(df_4h) < 15:
        return pd.DataFrame()
    return add_indicators(df_4h)


def compute_weekly_fib_pivots(df_1h: pd.DataFrame) -> Optional[Dict[str, float]]:
    if df_1h.empty or len(df_1h) < 40:
        return None
    tmp = df_1h.copy()
    iso = tmp["datetime"].dt.isocalendar()
    tmp["yw"] = iso["year"].astype(str) + "-" + iso["week"].astype(str).str.zfill(2)
    weeks = list(dict.fromkeys(tmp["yw"].tolist()))
    if len(weeks) < 2:
        return None

    prev_week = weeks[-2]
    wdf = tmp[tmp["yw"] == prev_week]
    if wdf.empty:
        return None

    h = float(wdf["high"].max())
    l = float(wdf["low"].min())
    c = float(wdf["close"].iloc[-1])
    rng = h - l
    if not np.isfinite(rng) or rng <= 0:
        return None

    p = (h + l + c) / 3.0
    return {
        "prev_week": prev_week,
        "P": p,
        "R1": p + 0.382 * rng,
        "R2": p + 0.618 * rng,
        "R3": p + 1.000 * rng,
        "S1": p - 0.382 * rng,
        "S2": p - 0.618 * rng,
        "S3": p - 1.000 * rng,
    }


def next_opposing_pivot(
    price: float,
    direction: str,
    risk_pts: float,
    pivots: Optional[Dict[str, float]],
) -> Tuple[Optional[str], Optional[float], Optional[float]]:
    if not pivots or risk_pts <= 0:
        return None, None, None

    levels = [(k, pivots[k]) for k in ("S3", "S2", "S1", "P", "R1", "R2", "R3")]
    if direction == "BUY":
        ahead = [(k, v) for k, v in levels if v > price]
        if not ahead:
            return "OPEN_SKY", None, None
        lbl, lvl = min(ahead, key=lambda x: x[1] - price)
        return lbl, lvl, (lvl - price) / risk_pts
    else:
        ahead = [(k, v) for k, v in levels if v < price]
        if not ahead:
            return "OPEN_SKY", None, None
        lbl, lvl = min(ahead, key=lambda x: price - x[1])
        return lbl, lvl, (price - lvl) / risk_pts


def find_structural_trail_sl(
    df_1h: pd.DataFrame,
    direction: str,
    fill_price: float,
    risk_pts: float,
    current_sl: float,
    atr: float,
    min_be_buffer_r: float = 0.10,
) -> Tuple[Optional[float], str]:
    if len(df_1h) < 12 or risk_pts <= 0 or not np.isfinite(atr):
        return None, "insufficient_bars"

    tail = df_1h.iloc[-36:].reset_index(drop=True)
    highs = tail["high"].values
    lows = tail["low"].values
    last_close = float(tail["close"].iloc[-1])

    be_plus = (
        fill_price + min_be_buffer_r * risk_pts
        if direction == "BUY"
        else fill_price - min_be_buffer_r * risk_pts
    )
    atr_buf = 0.20 * atr

    if direction == "BUY":
        swings = [
            float(lows[k])
            for k in range(2, len(tail) - 2)
            if lows[k] <= lows[k - 1]
            and lows[k] <= lows[k - 2]
            and lows[k] <= lows[k + 1]
            and lows[k] <= lows[k + 2]
        ]
        leg_hi = float(np.max(highs[-16:]))
        retrace_618 = leg_hi - 0.618 * max(leg_hi - fill_price, risk_pts)
        valid = [s - atr_buf for s in swings if s - atr_buf >= be_plus and s - atr_buf <= retrace_618 and s - atr_buf < last_close]
        candidate = max(valid) if valid else be_plus
        if candidate > current_sl and candidate < last_close:
            return candidate, "1H_BoS_structural" if valid else "strict_positive_BE"
        return None, "keep_current_sl"
    else:
        swings = [
            float(highs[k])
            for k in range(2, len(tail) - 2)
            if highs[k] >= highs[k - 1]
            and highs[k] >= highs[k - 2]
            and highs[k] >= highs[k + 1]
            and highs[k] >= highs[k + 2]
        ]
        leg_lo = float(np.min(lows[-16:]))
        retrace_618 = leg_lo + 0.618 * max(fill_price - leg_lo, risk_pts)
        valid = [s + atr_buf for s in swings if s + atr_buf <= be_plus and s + atr_buf >= retrace_618 and s + atr_buf > last_close]
        candidate = min(valid) if valid else be_plus
        if candidate < current_sl and candidate > last_close:
            return candidate, "1H_BoS_structural" if valid else "strict_positive_BE"
        return None, "keep_current_sl"


def detect_4h_choch_invalidation(df_4h: pd.DataFrame, direction: str) -> Tuple[bool, str]:
    if df_4h.empty or len(df_4h) < 12:
        return False, "insufficient_4h"

    last = df_4h.iloc[-1]
    c = float(last["close"])
    e55 = float(last["ema55"])
    atr4 = float(last["atr"])
    prev_swings = df_4h.iloc[-9:-1]
    prev_lo = float(prev_swings["low"].min())
    prev_hi = float(prev_swings["high"].max())

    if direction == "BUY":
        if c < prev_lo and c < e55 - 0.15 * atr4:
            return True, f"4H bearish CHoCH close {c:.5f} < swing low {prev_lo:.5f} & below 4H EMA55"
    else:
        if c > prev_hi and c > e55 + 0.15 * atr4:
            return True, f"4H bullish CHoCH close {c:.5f} > swing high {prev_hi:.5f} & above 4H EMA55"
    return False, "4h_intact"


def detect_climax_blowoff(df_1h: pd.DataFrame, direction: str) -> Tuple[bool, float]:
    if df_1h.empty or len(df_1h) < 5:
        return False, 0.0
    last = df_1h.iloc[-1]
    atr = float(last["atr"])
    if not np.isfinite(atr) or atr <= 0:
        return False, 0.0
    o, h, l, c = float(last["open"]), float(last["high"]), float(last["low"]), float(last["close"])
    rng_atr = (h - l) / atr
    in_favor = (c > o) if direction == "BUY" else (c < o)
    return (in_favor and rng_atr >= 2.5), round(rng_atr, 2)
