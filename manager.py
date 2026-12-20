#!/usr/bin/env python3
"""
Repo 4 (Demon Vanitas Trade CEO) — Isolated Open-Trade Manager & Prime Analyser (v3)
====================================================================================
READ-ONLY consumer of Repo 3 theses + Telegram-synced state/open_positions.json.
ZERO write/override access to Repo 3.

Core Expectancy & Prop-Protection Engines:
  1. Zero-API-Burn Flat Exit: Polls Telegram slash commands & Prague midnight rollover first
     (0 Twelve Data calls); if state/open_positions.json is still [], exits cleanly in <2s.
  2. Live Unrealized R / USD P&L + Dynamic JPY Pip Value (1000 / USDJPY).
  3. MAE / MFE Peak Tracking & Adaptive Giveback Shield (40% default; tightens to 30% when
     live trail profile recommends TIGHT_PROFIT_LOCK past +2.5R).
  4. Hard +1.50R Anti-Choke Floor + Strictly +ve BE Buffer (+0.10R for swaps/rollover).
  5. Automatic 0.01-Lot Single-Trail Fallback (disables 50% partial split on indivisible lots).
  6. Weekly Fibonacci Pivot Headroom & Climax Blow-Off (>= 2.5*ATR) Partial Lock.
  7. Live-Adapted Exit Priors: Seeded from Repo 2's clean 293-trade ledger (zero EMA13),
     and seamlessly blended with memory/trail_profiles.json once a pair reaches >= 5 live trades.
  8. 4H CHoCH Invalidation Tripwire & Stall / Time-Decay Warning (>= 16h dead zone).
  9. Session-Aware Stop Tightening (never tightens SL during thin Asian drift 00:00-05:00 UTC).
 10. Prop-Firm Shield: True Europe/Prague DST-safe 00:00 CE(S)T auto-reset & pre-midnight
     rollover alert, 3% / 5% daily equity floor + personal 1.0% daily hard stop,
     USD/GBP correlated cluster <= 1.0%, max 2 simultaneous trades.
 11. Weekend ETH/USD Support: Skips closed FX/Gold feeds on Sat/Sun (0 wasted API credits)
     while still managing 24/7 ETH/USD positions and processing weekend Telegram commands.
 12. Friday Weekend-Gap Review (18:00-20:59 UTC) + 2-Loss 24H Cooldown Banner.
 13. State-Change Alert Deduplication (state/alert_cache.json) — zero hourly Telegram spam.
 14. Telegram Slash-Command Sync with Exact Blended Partial + Runner R-Multiple Math.
"""

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests

from structure_map import (
    add_indicators,
    compute_weekly_fib_pivots,
    detect_4h_choch_invalidation,
    detect_climax_blowoff,
    find_structural_trail_sl,
    next_opposing_pivot,
    resample_4h,
)
from momentum_gauge import (
    check_calendar_runway,
    evaluate_momentum_and_stall,
    fetch_red_folder_events,
    is_asian_drift_session,
    is_friday_gap_window,
    is_fx_weekend_closed,
    is_london_ny_active,
)
from rule_advisor import (
    append_closed_trade,
    check_two_loss_cooldown,
    run_rule_flaw_audit,
    update_soft_trail_weights,
)
from telegram_sync import (
    get_prague_now,
    load_account_config,
    sync_telegram_commands,
)

STATE_DIR = Path("state")
MEMORY_DIR = Path("memory")
OPEN_POSITIONS_FILE = STATE_DIR / "open_positions.json"
ALERT_CACHE_FILE = STATE_DIR / "alert_cache.json"
TRACKING_STATE_FILE = STATE_DIR / "position_telemetry.json"
SEED_PROFILES_FILE = MEMORY_DIR / "clean_seed_profiles.json"
LIVE_TRAIL_PROFILES_FILE = MEMORY_DIR / "trail_profiles.json"

API_SLEEP_SEC = 8.5
HARD_UNLOCK_R = 1.50
PARTIAL_BANK_R = 2.00
GIVEBACK_TRIGGER_MFE = 2.50
GIVEBACK_PCT_LIMIT = 0.40
TIGHT_GIVEBACK_PCT_LIMIT = 0.30
LIVE_LEAN_MIN_TRADES = 5
PERSONAL_DAILY_STOP_PCT = 1.00
FTMO_DAILY_LOSS_PCT = float(os.getenv("FTMO_DAILY_LOSS_PCT", "3.0"))

ASSET_SPECS = {
    "EUR/USD": {"pip_size": 0.0001, "pip_val_lot": 10.0, "digits": 5, "ccy": ("EUR", "USD"), "clusters": ("USD",),   "is_24_7": False},
    "GBP/USD": {"pip_size": 0.0001, "pip_val_lot": 10.0, "digits": 5, "ccy": ("GBP", "USD"), "clusters": ("USD", "GBP"), "is_24_7": False},
    "USD/JPY": {"pip_size": 0.01,   "pip_val_lot": 6.6,  "digits": 3, "ccy": ("USD", "JPY"), "clusters": ("USD",),   "is_24_7": False},
    "GBP/JPY": {"pip_size": 0.01,   "pip_val_lot": 6.6,  "digits": 3, "ccy": ("GBP", "JPY"), "clusters": ("GBP",),   "is_24_7": False},
    "XAU/USD": {"pip_size": 0.10,   "pip_val_lot": 10.0, "digits": 2, "ccy": ("USD",),       "clusters": ("USD",),   "is_24_7": False},
    "ETH/USD": {"pip_size": 1.00,   "pip_val_lot": 1.0,  "digits": 2, "ccy": ("USD",),       "clusters": ("CRYPTO",),"is_24_7": True},
}

_last_td_ts = 0.0


def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def send_telegram(text: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("[TG SKIP] Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID.")
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True},
            timeout=20,
        )
        print(f"[TG] Status {r.status_code}")
    except Exception as e:
        print(f"[TG WARN] {e}")


def fetch_td_1h(symbol: str, api_key: str, outputsize: int = 360) -> pd.DataFrame:
    global _last_td_ts
    url = "https://api.twelvedata.com/time_series"
    params = {
        "symbol": symbol,
        "interval": "1h",
        "outputsize": outputsize,
        "timezone": "UTC",
        "order": "ASC",
        "apikey": api_key,
    }
    for _ in range(3):
        elapsed = time.time() - _last_td_ts
        if _last_td_ts > 0 and elapsed < API_SLEEP_SEC:
            time.sleep(API_SLEEP_SEC - elapsed)
        _last_td_ts = time.time()
        try:
            r = requests.get(url, params=params, timeout=25)
            data = r.json()
        except Exception as e:
            print(f"[TD ERR] {symbol}: {e}")
            time.sleep(5)
            continue
        if r.status_code == 429 or data.get("code") == 429:
            print(f"[TD 429] {symbol} sleeping 62s...")
            time.sleep(62)
            continue
        if data.get("status") != "ok" or "values" not in data:
            print(f"[TD SKIP] {symbol}: {data.get('message', 'no data')}")
            return pd.DataFrame()
        df = pd.DataFrame(data["values"])
        if df.empty:
            return pd.DataFrame()
        df["datetime"] = pd.to_datetime(df["datetime"], utc=True)
        for c in ("open", "high", "low", "close"):
            df[c] = pd.to_numeric(df[c], errors="coerce")
        df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0) if "volume" in df.columns else 0.0
        df = df.dropna(subset=["open", "high", "low", "close"]).sort_values("datetime").drop_duplicates("datetime").reset_index(drop=True)
        return df
    return pd.DataFrame()


def estimate_pnl_usd(
    symbol: str,
    direction: str,
    fill_price: float,
    current_price: float,
    lots_remaining: float,
    live_usdjpy: Optional[float] = None,
) -> float:
    spec = ASSET_SPECS.get(symbol, ASSET_SPECS["EUR/USD"])
    diff = (current_price - fill_price) if direction == "BUY" else (fill_price - current_price)
    pips = diff / float(spec["pip_size"])
    pip_val = float(spec["pip_val_lot"])
    if "JPY" in spec["ccy"] and live_usdjpy and live_usdjpy > 50.0:
        pip_val = 1000.0 / float(live_usdjpy)
    return round(pips * pip_val * lots_remaining, 2)


def r_milestone_bucket(u_r: float) -> str:
    if u_r <= -0.75:
        return "RISK_ZONE_-0.75R"
    if u_r >= 3.00:
        return "EXT_+3.0R"
    if u_r >= 2.00:
        return "TARGET_+2.0R"
    if u_r >= 1.50:
        return "UNLOCK_+1.5R"
    if u_r >= 1.00:
        return "GREEN_+1.0R"
    return "NEUTRAL"


def resolve_effective_exit_prior(
    symbol: str,
    seed_profiles: Dict,
    live_profiles: Optional[Dict],
) -> Tuple[str, float, str]:
    """
    Blends Repo 2's clean seed prior with live performance from memory/trail_profiles.json
    once a pair accumulates >= 5 live closed trades.
    Returns (effective_prior, effective_giveback_limit, lean_source_label).
    """
    pair_seed = seed_profiles.get("pairs", {}).get(symbol, {})
    seed_prior = pair_seed.get("recommended_exit_prior", "X2_DEFAULT")
    giveback_limit = GIVEBACK_PCT_LIMIT
    source_label = f"Seed:{seed_prior}"

    if not live_profiles:
        return seed_prior, giveback_limit, source_label

    live_pair = live_profiles.get("pairs", {}).get(symbol)
    if not live_pair:
        return seed_prior, giveback_limit, source_label

    live_n = int(live_pair.get("live_trades", 0))
    live_lean = str(live_pair.get("soft_trail_lean", "METHOD_A_DEFAULT"))
    if live_n < LIVE_LEAN_MIN_TRADES:
        return seed_prior, giveback_limit, source_label

    if live_lean == "OPEN_SKY_RUNNER":
        return "X4_ADAPTIVE", GIVEBACK_PCT_LIMIT, f"Live(N={live_n}):OPEN_SKY_RUNNER"
    if live_lean == "TIGHT_PROFIT_LOCK":
        return "X2_DEFAULT", TIGHT_GIVEBACK_PCT_LIMIT, f"Live(N={live_n}):TIGHT_PROFIT_LOCK(30%)"
    return "X2_DEFAULT", GIVEBACK_PCT_LIMIT, f"Live(N={live_n}):METHOD_A_DEFAULT"


def evaluate_portfolio_guards(positions: List[Dict]) -> List[str]:
    warnings = []
    active = [p for p in positions if str(p.get("status", "OPEN")).upper() == "OPEN"]
    if len(active) > 2:
        warnings.append(f"MAX-TRADE BREACH: {len(active)} simultaneous open trades (Hard cap = 2).")

    cluster_risk: Dict[str, float] = {}
    for p in active:
        sym = p["symbol"]
        risk_pct = float(p.get("risk_pct", 0.50))
        sl = float(p.get("current_sl", p["initial_sl"]))
        fill = float(p["fill_price"])
        direction = str(p["direction"]).upper()
        is_risk_free = (sl >= fill) if direction == "BUY" else (sl <= fill)
        eff_risk = 0.0 if is_risk_free else risk_pct
        for cl in ASSET_SPECS.get(sym, {}).get("clusters", ()):
            cluster_risk[cl] = cluster_risk.get(cl, 0.0) + eff_risk

        if risk_pct > 0.53:
            warnings.append(f"OVERSIZED {sym}: {risk_pct:.2f}% risk (> 0.53% lock cap).")
        elif risk_pct < 0.42:
            warnings.append(f"UNDERSIZED {sym}: {risk_pct:.2f}% risk (< 0.42% — verify lot math next entry).")

    for cl, total_r in cluster_risk.items():
        if total_r > 1.00 + 1e-6:
            warnings.append(f"CLUSTER CAP BREACH ({cl}): {total_r:.2f}% combined active risk (> 1.00% max).")
    return warnings


def evaluate_position(
    pos: Dict,
    df_1h: pd.DataFrame,
    seed_profiles: Dict,
    news_events: List[Dict],
    now_utc: datetime,
    telemetry: Dict,
    live_usdjpy: Optional[float] = None,
    live_profiles: Optional[Dict] = None,
) -> Dict:
    sym = pos["symbol"]
    spec = ASSET_SPECS.get(sym, ASSET_SPECS["EUR/USD"])
    digits = int(spec["digits"])
    tid = str(pos.get("trade_id", f"{sym}_{pos.get('opened_utc', '')}"))
    direction = str(pos["direction"]).upper()
    strategy = str(pos.get("strategy", "EMA55_RETEST")).upper()
    fill = float(pos["fill_price"])
    init_sl = float(pos["initial_sl"])
    cur_sl = float(pos.get("current_sl", init_sl))
    lots_rem = float(pos.get("lots_remaining", 0.01))
    partial_done = bool(pos.get("partial_banked", False))
    risk_pts = abs(fill - init_sl)
    if risk_pts <= 0:
        raise ValueError(f"Invalid risk_pts for {tid}")

    df_1h = add_indicators(df_1h)
    df_4h = resample_4h(df_1h)
    last_bar = df_1h.iloc[-1]
    live_price = float(last_bar["close"])
    atr = float(last_bar["atr"])
    e13 = float(last_bar["ema13"])

    u_r = ((live_price - fill) / risk_pts) if direction == "BUY" else ((fill - live_price) / risk_pts)
    u_pnl = estimate_pnl_usd(sym, direction, fill, live_price, lots_rem, live_usdjpy)

    try:
        opened_dt = datetime.fromisoformat(str(pos["opened_utc"]).replace("Z", "+00:00")).astimezone(timezone.utc)
        hours_open = max(0.0, (now_utc - opened_dt).total_seconds() / 3600.0)
    except Exception:
        hours_open = 0.0

    t_rec = telemetry.get(tid, {"mae_r": min(0.0, u_r), "mfe_r": max(0.0, u_r)})
    t_rec["mae_r"] = round(min(float(t_rec["mae_r"]), u_r), 3)
    t_rec["mfe_r"] = round(max(float(t_rec["mfe_r"]), u_r), 3)
    telemetry[tid] = t_rec
    mfe_r = t_rec["mfe_r"]
    mae_r = t_rec["mae_r"]
    giveback_r = max(0.0, mfe_r - u_r)
    giveback_pct = (giveback_r / mfe_r) if mfe_r > 0 else 0.0

    pivots = compute_weekly_fib_pivots(df_1h)
    piv_lbl, piv_lvl, piv_dist_r = next_opposing_pivot(live_price, direction, risk_pts, pivots)
    choch_hit, choch_msg = detect_4h_choch_invalidation(df_4h, direction)
    climax_hit, climax_atr = detect_climax_blowoff(df_1h, direction)
    mom = evaluate_momentum_and_stall(df_1h, direction, u_r, hours_open)
    news_12h, news_48h, clear_48h = check_calendar_runway(spec["ccy"], news_events, now_utc)
    asian_drift = is_asian_drift_session(now_utc)
    london_ny = is_london_ny_active(now_utc)
    fri_gap = is_friday_gap_window(now_utc)

    prior_exit, eff_giveback_limit, lean_src = resolve_effective_exit_prior(sym, seed_profiles, live_profiles)
    is_splittable = lots_rem >= 0.02

    open_sky_eligible = (
        "EMA55" in strategy
        and prior_exit == "X4_ADAPTIVE"
        and clear_48h
        and (piv_dist_r is None or piv_dist_r >= 1.5)
        and mom["momentum_score"] >= 65
    )
    if "FRVP" in strategy:
        active_mode = "FIXED_TP_2R (Strategy 2)"
        dynamic_rrr = "1:2.0R (Fixed)"
    elif not is_splittable:
        active_mode = "SINGLE_DEFENSIVE_TRAIL (0.01 lot)"
        dynamic_rrr = "1:2.5R–3.0R" if clear_48h else "1:2.0R"
    elif open_sky_eligible:
        active_mode = "METHOD_B_OPEN_SKY (All-In Trail)"
        dynamic_rrr = "1:3.5R–5.0R"
    else:
        active_mode = "METHOD_A_DEFAULT (50%@2R + Trail)"
        dynamic_rrr = "1:2.0R + Runner" if (piv_dist_r is None or piv_dist_r >= 1.0) else f"1:2.0R (Cap near {piv_lbl})"

    action = "HOLD_UNTOUCHED"
    suggested_sl = cur_sl
    reason_lines = []

    if choch_hit and u_r < 0.25 and london_ny:
        action = "THESIS_INVALIDATED_CUT_REVIEW"
        reason_lines.append(choch_msg)
    elif u_r < HARD_UNLOCK_R:
        action = "HOLD_UNTOUCHED"
        reason_lines.append(f"Anti-Choke Floor Active (< +1.50R). Keep SL untouched at {cur_sl:.{digits}f}.")
        if mom["stalled"]:
            action = "STALL_WARNING"
            reason_lines.append(mom["reason"])
    else:
        if climax_hit and u_r >= 2.00 and is_splittable and not partial_done:
            action = "CLIMAX_PARTIAL_LOCK"
            reason_lines.append(f"Exhaustion blow-off ({climax_atr}x ATR) at {u_r:+.2f}R — skim 50% into strength.")
        elif mfe_r >= GIVEBACK_TRIGGER_MFE and giveback_pct >= eff_giveback_limit:
            action = "PROFIT_PROTECT_TIGHTEN"
            reason_lines.append(
                f"Peak MFE {mfe_r:+.2f}R gave back {giveback_pct*100:.0f}% "
                f"(cap {eff_giveback_limit*100:.0f}%, now {u_r:+.2f}R)."
            )
        elif u_r >= PARTIAL_BANK_R and is_splittable and not partial_done and not open_sky_eligible:
            action = "TAKE_50_PARTIAL_AND_TRAIL"
            reason_lines.append(f"Reached {u_r:+.2f}R — bank 50% (+1.0R locked) and move runner SL strictly +ve.")
        elif u_r >= 3.00 and mom["ema13_broken"] and not asian_drift:
            action = "TRAIL_13EMA_EXIT_TRIGGER"
            reason_lines.append(f"Closed 1H candle crossed 13 EMA ({e13:.{digits}f}) past +3.0R.")
        else:
            action = "TRAIL_ACTIVE"

        if not asian_drift:
            new_sl, sl_reason = find_structural_trail_sl(df_1h, direction, fill, risk_pts, cur_sl, atr)
            if new_sl is not None:
                suggested_sl = round(new_sl, digits)
                reason_lines.append(f"Move SL -> {suggested_sl:.{digits}f} ({sl_reason}, strictly +ve).")
            else:
                reason_lines.append(f"Keep SL at {cur_sl:.{digits}f} (respecting 50-61.8% retrace pocket).")
        else:
            reason_lines.append("Asian drift (00-05 UTC): holding SL steady to avoid thin-session sweep.")

    if news_12h:
        reason_lines.append(f"Red-Folder <12h: {'; '.join(news_12h)} — defend profits / avoid open-sky.")
    if piv_lbl and piv_lbl != "OPEN_SKY" and piv_dist_r is not None and piv_dist_r <= 0.75:
        reason_lines.append(f"Near opposing Weekly Pivot {piv_lbl} ({piv_lvl:.{digits}f}, {piv_dist_r:.2f}R away).")
    if fri_gap and -0.50 <= u_r <= 0.80 and not spec.get("is_24_7", False):
        reason_lines.append("WEEKEND_GAP_REVIEW: Thin P&L heading into Friday close — review gap exposure.")

    return {
        "trade_id": tid,
        "symbol": sym,
        "direction": direction,
        "strategy": strategy,
        "lots_remaining": lots_rem,
        "live_price": round(live_price, digits),
        "unrealized_r": round(u_r, 2),
        "unrealized_pnl_usd": u_pnl,
        "mfe_r": round(mfe_r, 2),
        "mae_r": round(mae_r, 2),
        "hours_open": round(hours_open, 1),
        "current_sl": round(cur_sl, digits),
        "suggested_sl": round(suggested_sl, digits),
        "action": action,
        "milestone": r_milestone_bucket(u_r),
        "active_mode": active_mode,
        "lean_source": lean_src,
        "dynamic_rrr": dynamic_rrr,
        "next_pivot": f"{piv_lbl} ({piv_lvl:.{digits}f}, +{piv_dist_r:.2f}R)" if (piv_lvl and piv_dist_r is not None) else "OPEN_SKY",
        "momentum": mom["reason"],
        "reasons": reason_lines,
        "digits": digits,
    }


def main():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    MEMORY_DIR.mkdir(parents=True, exist_ok=True)

    now_utc = datetime.now(timezone.utc)
    positions = load_json(OPEN_POSITIONS_FILE, [])
    if not isinstance(positions, list):
        positions = []

    # 1. Prague Midnight Equity Reset + Telegram Slash Commands (0 Twelve Data calls)
    positions, acct_cfg, tg_mutated = sync_telegram_commands(positions, send_telegram, now_utc=now_utc)
    if tg_mutated:
        save_json(OPEN_POSITIONS_FILE, positions)

    # 2. Process any positions marked CLOSED (via /close or manual JSON)
    still_open = []
    newly_closed = 0
    telemetry = load_json(TRACKING_STATE_FILE, {})
    for pos in positions:
        if str(pos.get("status", "OPEN")).upper() == "CLOSED":
            tid = str(pos.get("trade_id", ""))
            t_rec = telemetry.pop(tid, {"mae_r": 0.0, "mfe_r": 0.0})
            fill = float(pos["fill_price"])
            init_sl = float(pos["initial_sl"])
            exit_px = float(pos.get("exit_price", fill))
            risk_pts = max(abs(fill - init_sl), 1e-9)
            direction = str(pos["direction"]).upper()

            # Prefer pre-computed blended realized_r if partials were banked
            if "realized_r" in pos and pos["realized_r"] is not None:
                realized_r = float(pos["realized_r"])
            else:
                realized_r = ((exit_px - fill) / risk_pts) if direction == "BUY" else ((fill - exit_px) / risk_pts)

            ref_px = float(pos.get("ref_signal_price", fill))
            slip_r = ((fill - ref_px) / risk_pts) if direction == "BUY" else ((ref_px - fill) / risk_pts)
            append_closed_trade({
                "trade_id": tid,
                "closed_utc": pos.get("closed_utc", now_utc.strftime("%Y-%m-%d %H:%M UTC")),
                "symbol": pos["symbol"],
                "strategy": pos.get("strategy", ""),
                "direction": direction,
                "lots": pos.get("lots_initial", pos.get("lots_remaining", 0.01)),
                "fill_price": fill,
                "ref_signal_price": ref_px,
                "entry_slippage_r": round(slip_r, 3),
                "initial_sl": init_sl,
                "exit_price": exit_px,
                "hold_hrs": pos.get("hold_hrs", 0.0),
                "mae_r": round(float(t_rec.get("mae_r", 0.0)), 3),
                "mfe_r": round(float(t_rec.get("mfe_r", 0.0)), 3),
                "giveback_r": round(max(0.0, float(t_rec.get("mfe_r", 0.0)) - realized_r), 3),
                "realized_r": round(realized_r, 3),
                "realized_pnl_usd": pos.get("realized_pnl_usd", 0.0),
                "manual_override_delta_r": pos.get("manual_override_delta_r", 0.0),
                "exit_reason": pos.get("exit_reason", "CLOSED"),
                "trail_mode_used": pos.get("trail_mode_used", "METHOD_A"),
                "notes": pos.get("notes", ""),
            })
            newly_closed += 1
        else:
            still_open.append(pos)

    if newly_closed > 0:
        save_json(OPEN_POSITIONS_FILE, still_open)
        save_json(TRACKING_STATE_FILE, telemetry)
        update_soft_trail_weights()
        new_proposals = run_rule_flaw_audit()
        if new_proposals:
            send_telegram("[REPO 4 · RULE UPGRADE PROPOSAL]\n" + "\n".join(new_proposals))

    # 3. ZERO-API-BURN FLAT EXIT
    if not still_open:
        print("[REPO 4] No open positions in state/open_positions.json -> 0 Twelve Data calls. Exiting cleanly.")
        return

    # 4. Weekend Market Filter: Skip closed FX/Gold feeds on weekends, keep 24/7 crypto active
    fx_closed = is_fx_weekend_closed(now_utc)
    if fx_closed:
        evaluable_positions = [p for p in still_open if ASSET_SPECS.get(p["symbol"], {}).get("is_24_7", False)]
        if not evaluable_positions:
            print("[REPO 4] FX/Gold weekend closure & no open 24/7 crypto positions -> 0 Twelve Data calls. Exiting cleanly.")
            return
    else:
        evaluable_positions = still_open
        if now_utc.hour in (21, 22):
            print("[REPO 4] NY Rollover blackout (21:00-23:00 UTC). Skipping evaluation.")
            return

    api_key = os.getenv("TWELVEDATA_API_KEY", "").strip()
    if not api_key:
        print("[ERROR] TWELVEDATA_API_KEY secret missing.")
        sys.exit(1)

    seed_profiles = load_json(SEED_PROFILES_FILE, {})
    live_profiles = load_json(LIVE_TRAIL_PROFILES_FILE, {})
    news_events = fetch_red_folder_events()
    alert_cache = load_json(ALERT_CACHE_FILE, {})
    portfolio_warnings = evaluate_portfolio_guards(still_open)
    cooldown_on, cooldown_msg = check_two_loss_cooldown(now_utc)

    live_usdjpy = None
    needed_syms = sorted({p["symbol"] for p in evaluable_positions})
    data_map: Dict[str, pd.DataFrame] = {}
    if any("JPY" in s for s in needed_syms) and "USD/JPY" not in needed_syms:
        df_jpy = fetch_td_1h("USD/JPY", api_key, outputsize=30)
        if not df_jpy.empty:
            live_usdjpy = float(df_jpy["close"].iloc[-1])

    for sym in needed_syms:
        df = fetch_td_1h(sym, api_key, outputsize=360)
        if not df.empty:
            data_map[sym] = df
            if sym == "USD/JPY":
                live_usdjpy = float(df["close"].iloc[-1])

    results = []
    total_unrealized_usd = 0.0
    any_state_change = False
    is_morning_pulse = (now_utc.weekday() < 5 and now_utc.hour == 2)

    for pos in evaluable_positions:
        sym = pos["symbol"]
        if sym not in data_map:
            print(f"[REPO 4 WARN] Missing market data for {sym}")
            continue
        res = evaluate_position(
            pos,
            data_map[sym],
            seed_profiles,
            news_events,
            now_utc,
            telemetry,
            live_usdjpy,
            live_profiles=live_profiles,
        )
        results.append(res)
        total_unrealized_usd += res["unrealized_pnl_usd"]

        cache_sig = f"{res['action']}|{res['milestone']}|{res['suggested_sl']}"
        if alert_cache.get(res["trade_id"]) != cache_sig:
            any_state_change = True
            alert_cache[res["trade_id"]] = cache_sig

    save_json(TRACKING_STATE_FILE, telemetry)
    save_json(ALERT_CACHE_FILE, alert_cache)

    if not results:
        return

    day_start_eq = float(acct_cfg.get("day_start_equity", still_open[0].get("day_start_equity", 10000.0)))
    init_cap = float(acct_cfg.get("initial_capital", still_open[0].get("initial_capital", 10000.0)))
    closed_today = float(acct_cfg.get("closed_pnl_today_usd", still_open[0].get("closed_pnl_today_usd", 0.0)))
    live_equity = day_start_eq + closed_today + total_unrealized_usd
    daily_dd_usd = day_start_eq - live_equity
    personal_stop_usd = init_cap * (PERSONAL_DAILY_STOP_PCT / 100.0)
    ftmo_limit_usd = init_cap * (FTMO_DAILY_LOSS_PCT / 100.0)

    if daily_dd_usd >= personal_stop_usd:
        portfolio_warnings.append(f"PERSONAL 1.0% DAILY STOP HIT: -${daily_dd_usd:.2f} (No new entries today).")
        any_state_change = True
    if daily_dd_usd >= ftmo_limit_usd * 0.70:
        portfolio_warnings.append(f"FTMO DAILY LOSS DANGER ({FTMO_DAILY_LOSS_PCT:.0f}% limit = -${ftmo_limit_usd:.0f}): Current DD -${daily_dd_usd:.2f}.")
        any_state_change = True

    # DST-safe FTMO Midnight Rollover Warning (22:00-23:59 Europe/Prague, i.e., 1-2h before 00:00 CE(S)T)
    prague_now = get_prague_now(now_utc)
    if prague_now.hour == 22 and total_unrealized_usd >= init_cap * 0.015:
        portfolio_warnings.append(
            f"FTMO MIDNIGHT ROLLOVER HEADS-UP ({prague_now:%H:%M %Z}): "
            f"+${total_unrealized_usd:.2f} floating profit heading into 00:00 Prague reset."
        )
        any_state_change = True

    if not any_state_change and not is_morning_pulse and not portfolio_warnings:
        print("[REPO 4] All open positions unchanged — suppressing duplicate Telegram alert.")
        return

    ist = now_utc + timedelta(hours=5, minutes=30)
    lines = [
        f"[REPO 4 · TRADE CEO DIGEST] {ist:%d-%b %H:%M} IST",
        f"Open Trades: {len(results)} | Float P&L: ${total_unrealized_usd:+,.2f} | Live Eq: ${live_equity:,.2f}",
    ]
    if cooldown_on:
        lines.append(f"!! {cooldown_msg}")
    if portfolio_warnings:
        lines.append("\nGUARDRAIL ALERTS:")
        for w in portfolio_warnings:
            lines.append(f"• {w}")

    for r in results:
        d = r["digits"]
        lines.append(
            f"\n• {r['direction']} {r['symbol']} [{r['strategy']}] ({r['lots_remaining']} lots)\n"
            f"  Live: {r['live_price']:.{d}f} | uR: {r['unrealized_r']:+.2f}R (${r['unrealized_pnl_usd']:+,.2f}) | MFE: {r['mfe_r']:+.2f}R / MAE: {r['mae_r']:+.2f}R\n"
            f"  Action: {r['action']} | SL: {r['current_sl']:.{d}f} -> {r['suggested_sl']:.{d}f}\n"
            f"  Mode: {r['active_mode']} [{r['lean_source']}] | Dyn RRR: {r['dynamic_rrr']}\n"
            f"  Pivot Ahead: {r['next_pivot']} | {r['momentum']}\n"
            f"  Notes: {' | '.join(r['reasons'])}"
        )

    msg = "\n".join(lines)
    print("\n" + msg + "\n")
    send_telegram(msg)


if __name__ == "__main__":
    main()
