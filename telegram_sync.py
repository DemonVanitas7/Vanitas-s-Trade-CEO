#!/usr/bin/env python3
"""
Repo 4 (Trade CEO) — Telegram Slash-Command Sync Engine (v3)
============================================================
Lets you manage Repo 4 entirely from Telegram — zero manual JSON editing required.
Uses short polling (timeout=0) via Telegram Bot API `getUpdates`, strictly gated
to your TELEGRAM_CHAT_ID, with persisted offset deduplication in state/tg_offset.json.

v3 Upgrades:
  - Automatic Europe/Prague (CET/CEST) Midnight Daily Equity Reset:
    Rolls `day_start_equity += closed_pnl_today_usd` and zeroes `closed_pnl_today_usd`
    automatically whenever the FTMO Prague calendar date rolls over (DST-safe).
  - Exact Blended Partial + Runner R-Multiple & USD P&L Math:
    `/partial` records partial leg lots, exit price, realized R, and realized USD P&L
    so `/close` computes true lot-weighted blended R and total USD P&L for the ledger.

Supported Commands:
  /open <SYM> <BUY|SELL> <FILL> <SL> <LOTS> [STRAT] [REF_PRICE]
  /sl <SYM|ID> <NEW_SL>
  /partial <SYM|ID> <LOTS_REM> [NEW_SL] [EXIT_PX] [PARTIAL_PNL_USD]
  /close <SYM|ID> <EXIT_PRICE> [LEG_PNL_USD] [REASON]
  /cancel <SYM|ID>
  /equity <DAY_START_EQ> [CLOSED_TODAY_USD] [INIT_CAP]
  /status
  /help
"""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests

STATE_DIR = Path("state")
TG_OFFSET_FILE = STATE_DIR / "tg_offset.json"
ACCOUNT_CONFIG_FILE = STATE_DIR / "account_config.json"

try:
    PRAGUE_TZ = ZoneInfo("Europe/Prague")
except Exception:
    PRAGUE_TZ = timezone(timedelta(hours=1))

DEFAULT_ACCOUNT_CONFIG = {
    "initial_capital": 10000.0,
    "day_start_equity": 10000.0,
    "closed_pnl_today_usd": 0.0,
    "prague_date": "",
    "updated_utc": "",
}

SYMBOL_ALIASES = {
    "XAUUSD": "XAU/USD", "XAU/USD": "XAU/USD", "GOLD": "XAU/USD", "XAU": "XAU/USD",
    "ETHUSD": "ETH/USD", "ETH/USD": "ETH/USD", "ETH": "ETH/USD",
    "EURUSD": "EUR/USD", "EUR/USD": "EUR/USD", "EU": "EUR/USD",
    "GBPUSD": "GBP/USD", "GBP/USD": "GBP/USD", "GU": "GBP/USD", "CABLE": "GBP/USD",
    "USDJPY": "USD/JPY", "USD/JPY": "USD/JPY", "UJ": "USD/JPY",
    "GBPJPY": "GBP/JPY", "GBP/JPY": "GBP/JPY", "GJ": "GBP/JPY",
}

STRATEGY_ALIASES = {
    "EMA55": "EMA55_RETEST", "EMA55_RETEST": "EMA55_RETEST", "S3": "EMA55_RETEST", "55": "EMA55_RETEST",
    "SMC": "SMC_OB_FVG", "SMC_OB_FVG": "SMC_OB_FVG", "S1": "SMC_OB_FVG", "OB": "SMC_OB_FVG",
    "FRVP": "FRVP_1H", "FRVP_1H": "FRVP_1H", "S2": "FRVP_1H",
}

ASSET_PIP_SPECS = {
    "EUR/USD": (0.0001, 10.0, 5),
    "GBP/USD": (0.0001, 10.0, 5),
    "USD/JPY": (0.01,   6.6,  3),
    "GBP/JPY": (0.01,   6.6,  3),
    "XAU/USD": (0.10,   10.0, 2),
    "ETH/USD": (1.00,   1.0,  2),
}


def _load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def get_prague_now(now_utc: Optional[datetime] = None) -> datetime:
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    return now_utc.astimezone(PRAGUE_TZ)


def load_account_config() -> Dict:
    cfg = dict(DEFAULT_ACCOUNT_CONFIG)
    cfg.update(_load_json(ACCOUNT_CONFIG_FILE, {}))
    return cfg


def save_account_config(acct_cfg: Dict) -> None:
    _save_json(ACCOUNT_CONFIG_FILE, acct_cfg)


def rollover_prague_daily_equity(
    acct_cfg: Dict,
    positions: List[Dict],
    now_utc: Optional[datetime] = None,
) -> bool:
    """
    FTMO Maximum Daily Loss resets at 00:00 Europe/Prague (CET/CEST).
    Automatically rolls yesterday's realized closed P&L into `day_start_equity`,
    resets `closed_pnl_today_usd` to 0.0, and syncs open positions on date rollover.
    Returns True if a rollover or date initialization occurred.
    """
    prague_now = get_prague_now(now_utc)
    today_prg = prague_now.strftime("%Y-%m-%d")
    stored_prg = str(acct_cfg.get("prague_date", "")).strip()

    if not stored_prg:
        acct_cfg["prague_date"] = today_prg
        acct_cfg["updated_utc"] = (now_utc or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M UTC")
        return True

    if stored_prg != today_prg:
        prev_eq = float(acct_cfg.get("day_start_equity", 10000.0))
        prev_closed = float(acct_cfg.get("closed_pnl_today_usd", 0.0))
        new_day_eq = round(prev_eq + prev_closed, 2)
        acct_cfg["day_start_equity"] = new_day_eq
        acct_cfg["closed_pnl_today_usd"] = 0.0
        acct_cfg["prague_date"] = today_prg
        acct_cfg["updated_utc"] = (now_utc or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M UTC")

        for p in positions:
            if str(p.get("status", "OPEN")).upper() == "OPEN":
                p["day_start_equity"] = new_day_eq
                p["closed_pnl_today_usd"] = 0.0
                p["initial_capital"] = float(acct_cfg.get("initial_capital", 10000.0))
        print(
            f"[PRAGUE RESET] {stored_prg} -> {today_prg} | "
            f"Day-Start Equity rolled ${prev_eq:,.2f} -> ${new_day_eq:,.2f} (Closed Today reset $0.00)"
        )
        return True

    return False


def normalize_symbol(raw: str) -> Optional[str]:
    key = raw.strip().upper().replace("-", "/")
    return SYMBOL_ALIASES.get(key)


def normalize_strategy(raw: str) -> str:
    key = raw.strip().upper()
    return STRATEGY_ALIASES.get(key, key)


def _estimate_risk_usd(symbol: str, risk_pts: float, lots: float) -> float:
    pip_size, pip_val, _ = ASSET_PIP_SPECS.get(symbol, (0.0001, 10.0, 5))
    return round((risk_pts / pip_size) * pip_val * lots, 2)


def _find_open_position(positions: List[Dict], selector: str) -> Tuple[Optional[int], str]:
    sel_clean = selector.strip()
    sym_norm = normalize_symbol(sel_clean)
    matches = []
    for idx, pos in enumerate(positions):
        if str(pos.get("status", "OPEN")).upper() != "OPEN":
            continue
        if str(pos.get("trade_id", "")).lower() == sel_clean.lower():
            return idx, ""
        if sym_norm and pos.get("symbol") == sym_norm:
            matches.append(idx)
    if len(matches) == 1:
        return matches[0], ""
    if len(matches) > 1:
        ids = ", ".join(positions[i].get("trade_id", "?") for i in matches)
        return None, f"Multiple open {sym_norm} trades found ({ids}). Specify trade_id."
    return None, f"No open position matching '{selector}'."


def help_text() -> str:
    return (
        "[REPO 4 · TELEGRAM COMMANDS (v3)]\n"
        "• /open SYM DIR FILL SL LOTS [STRAT] [REF]\n"
        "  Ex: /open XAUUSD SELL 3668.50 3696.00 0.02 EMA55\n"
        "• /sl SYM NEW_SL\n"
        "  Ex: /sl XAUUSD 3665.60\n"
        "• /partial SYM LOTS_REM [NEW_SL] [EXIT_PX] [PNL_USD]\n"
        "  Ex: /partial XAUUSD 0.01 3665.60 3613.50 55\n"
        "• /close SYM EXIT [CLOSING_LEG_PNL_USD] [REASON]\n"
        "  Ex: /close XAUUSD 3580.00 88 TP_TRAIL\n"
        "• /cancel SYM  (delete mistyped entry, no ledger log)\n"
        "• /equity DAY_START [CLOSED_TODAY] [INIT_CAP]\n"
        "  Ex: /equity 10080 0 10000\n"
        "• /status  (show open positions & Prague equity baseline)"
    )


def apply_command(
    text: str,
    positions: List[Dict],
    acct_cfg: Dict,
    now_utc: Optional[datetime] = None,
) -> Tuple[bool, str]:
    """
    Parses and applies a single Telegram slash command in-place on `positions` and `acct_cfg`.
    Returns (state_mutated, reply_message).
    """
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    raw = text.strip()
    if not raw.startswith("/"):
        return False, ""

    parts = raw.split()
    cmd = parts[0].split("@")[0].lower()
    args = parts[1:]

    if cmd in ("/help", "/start"):
        return False, help_text()

    if cmd == "/status":
        open_pos = [p for p in positions if str(p.get("status", "OPEN")).upper() == "OPEN"]
        prg_str = acct_cfg.get("prague_date") or get_prague_now(now_utc).strftime("%Y-%m-%d")
        lines = [
            f"[REPO 4 · STATUS] Prague Day: {prg_str} | Eq Baseline: ${acct_cfg['day_start_equity']:,.2f} "
            f"(Init ${acct_cfg['initial_capital']:,.0f} | Closed Today ${acct_cfg['closed_pnl_today_usd']:+,.2f})"
        ]
        if not open_pos:
            lines.append("Open Positions: NONE (Flat — 0 Twelve Data calls/hr).")
        else:
            for p in open_pos:
                _, _, d = ASSET_PIP_SPECS.get(p["symbol"], (0.0001, 10.0, 5))
                p_pnl = float(p.get("partial_realized_pnl_usd", 0.0))
                p_tag = f"Partial: +${p_pnl:,.2f}" if p.get("partial_banked") else "Partial: No"
                lines.append(
                    f"• {p['trade_id']}: {p['direction']} {p['symbol']} [{p['strategy']}] "
                    f"Fill {float(p['fill_price']):.{d}f} | SL {float(p['current_sl']):.{d}f} | "
                    f"{p['lots_remaining']}/{p.get('lots_initial', p['lots_remaining'])} lots ({p_tag})"
                )
        return False, "\n".join(lines)

    if cmd == "/equity":
        if len(args) < 1:
            return False, "Usage: /equity <DAY_START_EQ> [CLOSED_TODAY_USD] [INIT_CAP]"
        try:
            acct_cfg["day_start_equity"] = float(args[0])
            if len(args) >= 2:
                acct_cfg["closed_pnl_today_usd"] = float(args[1])
            if len(args) >= 3:
                acct_cfg["initial_capital"] = float(args[2])
            acct_cfg["prague_date"] = get_prague_now(now_utc).strftime("%Y-%m-%d")
            acct_cfg["updated_utc"] = now_utc.strftime("%Y-%m-%d %H:%M UTC")
        except ValueError:
            return False, "Invalid number in /equity. Example: /equity 10050 0 10000"

        for p in positions:
            if str(p.get("status", "OPEN")).upper() == "OPEN":
                p["day_start_equity"] = acct_cfg["day_start_equity"]
                p["closed_pnl_today_usd"] = acct_cfg["closed_pnl_today_usd"]
                p["initial_capital"] = acct_cfg["initial_capital"]
        return True, (
            f"[OK · EQUITY UPDATED] Prague Day: {acct_cfg['prague_date']} | "
            f"Day Start: ${acct_cfg['day_start_equity']:,.2f} | "
            f"Closed Today: ${acct_cfg['closed_pnl_today_usd']:+,.2f} | Cap: ${acct_cfg['initial_capital']:,.0f}"
        )

    if cmd == "/open":
        if len(args) < 5:
            return False, "Usage: /open <SYM> <BUY|SELL> <FILL> <SL> <LOTS> [STRAT] [REF_PRICE]"
        sym = normalize_symbol(args[0])
        if not sym:
            return False, f"Unknown symbol '{args[0]}'. Allowed: XAUUSD, ETHUSD, EURUSD, GBPUSD, USDJPY, GBPJPY."
        direction = args[1].upper()
        if direction not in ("BUY", "SELL"):
            return False, "Direction must be BUY or SELL."
        try:
            fill = float(args[2])
            sl = float(args[3])
            lots = float(args[4])
        except ValueError:
            return False, "FILL, SL, and LOTS must be valid numbers."
        if lots <= 0:
            return False, "LOTS must be > 0."
        if direction == "BUY" and sl >= fill:
            return False, f"Invalid BUY stop-loss: SL ({sl}) must be below FILL ({fill})."
        if direction == "SELL" and sl <= fill:
            return False, f"Invalid SELL stop-loss: SL ({sl}) must be above FILL ({fill})."

        strat = normalize_strategy(args[5]) if len(args) >= 6 else "EMA55_RETEST"
        ref_px = fill
        if len(args) >= 7:
            try:
                ref_px = float(args[6])
            except ValueError:
                pass

        risk_pts = abs(fill - sl)
        est_risk_usd = _estimate_risk_usd(sym, risk_pts, lots)
        init_cap = max(float(acct_cfg.get("initial_capital", 10000.0)), 1.0)
        risk_pct = round((est_risk_usd / init_cap) * 100.0, 2)

        existing_count = sum(1 for p in positions if str(p.get("trade_id", "")).startswith(now_utc.strftime("%Y-%m-%d")))
        tid = f"{now_utc:%Y-%m-%d}_{sym.replace('/', '')}_{direction}_{existing_count + 1:02d}"

        new_pos = {
            "trade_id": tid,
            "status": "OPEN",
            "symbol": sym,
            "direction": direction,
            "strategy": strat,
            "opened_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "fill_price": fill,
            "ref_signal_price": ref_px,
            "initial_sl": sl,
            "current_sl": sl,
            "lots_initial": lots,
            "lots_remaining": lots,
            "risk_pct": risk_pct,
            "partial_banked": False,
            "partials": [],
            "partial_realized_pnl_usd": 0.0,
            "initial_capital": acct_cfg["initial_capital"],
            "day_start_equity": acct_cfg["day_start_equity"],
            "closed_pnl_today_usd": acct_cfg["closed_pnl_today_usd"],
        }
        positions.append(new_pos)

        _, _, d = ASSET_PIP_SPECS.get(sym, (0.0001, 10.0, 5))
        unlock_15 = fill + 1.5 * risk_pts if direction == "BUY" else fill - 1.5 * risk_pts
        tp_20 = fill + 2.0 * risk_pts if direction == "BUY" else fill - 2.0 * risk_pts

        notes = []
        active_cnt = sum(1 for p in positions if str(p.get("status", "OPEN")).upper() == "OPEN")
        if active_cnt > 2:
            notes.append(f"WARN: {active_cnt} open trades (>2 hard cap).")
        if sym == "GBP/USD" and "EMA55" in strat:
            notes.append("WARN: GBP/USD EMA55 is quarantined (-18.82R in Repo 2).")
        if risk_pct > 0.53:
            notes.append(f"WARN: Est risk {risk_pct:.2f}% > 0.53% cap.")
        elif risk_pct < 0.42:
            notes.append(f"NOTE: Est risk {risk_pct:.2f}% < 0.42% (undersized).")

        reply = (
            f"[OK · LOGGED OPEN] {tid}\n"
            f"{direction} {sym} [{strat}] | {lots} lots | Fill {fill:.{d}f} | SL {sl:.{d}f}\n"
            f"Est Risk: ~${est_risk_usd:.2f} ({risk_pct:.2f}%) | +1.5R Unlock: {unlock_15:.{d}f} | 1:2R TP: {tp_20:.{d}f}"
        )
        if notes:
            reply += "\n" + " | ".join(notes)
        return True, reply

    if cmd == "/sl":
        if len(args) < 2:
            return False, "Usage: /sl <SYM|TRADE_ID> <NEW_SL>"
        idx, err = _find_open_position(positions, args[0])
        if idx is None:
            return False, err
        try:
            new_sl = float(args[1])
        except ValueError:
            return False, "NEW_SL must be a valid number."
        pos = positions[idx]
        old_sl = float(pos.get("current_sl", pos["initial_sl"]))
        pos["current_sl"] = new_sl
        fill = float(pos["fill_price"])
        direction = str(pos["direction"]).upper()
        locked_pos = (new_sl > fill) if direction == "BUY" else (new_sl < fill)
        _, _, d = ASSET_PIP_SPECS.get(pos["symbol"], (0.0001, 10.0, 5))
        tag = "STRICTLY +VE (0% active risk)" if locked_pos else "ACTIVE RISK"
        return True, f"[OK · SL UPDATED] {pos['trade_id']}: {old_sl:.{d}f} -> {new_sl:.{d}f} ({tag})"

    if cmd == "/partial":
        if len(args) < 2:
            return False, "Usage: /partial <SYM|TRADE_ID> <LOTS_REMAINING> [NEW_SL] [EXIT_PX] [PARTIAL_PNL_USD]"
        idx, err = _find_open_position(positions, args[0])
        if idx is None:
            return False, err
        try:
            lots_rem = float(args[1])
        except ValueError:
            return False, "LOTS_REMAINING must be a valid number."
        pos = positions[idx]
        prev_rem = float(pos.get("lots_remaining", 0.01))
        if lots_rem <= 0:
            return False, "LOTS_REMAINING must be > 0 (use /close for full exit)."
        if lots_rem >= prev_rem:
            return False, f"LOTS_REMAINING ({lots_rem}) must be smaller than current open lots ({prev_rem})."

        closed_lots = round(prev_rem - lots_rem, 4)
        fill = float(pos["fill_price"])
        init_sl = float(pos["initial_sl"])
        risk_pts = max(abs(fill - init_sl), 1e-9)
        direction = str(pos["direction"]).upper()
        _, _, d = ASSET_PIP_SPECS.get(pos["symbol"], (0.0001, 10.0, 5))

        sl_note = ""
        if len(args) >= 3:
            try:
                pos["current_sl"] = float(args[2])
                sl_note = f" | SL -> {pos['current_sl']:.{d}f}"
            except ValueError:
                pass

        # Optional partial exit price (defaults to 1:2R bank level if omitted)
        if len(args) >= 4:
            try:
                p_exit_px = float(args[3])
                p_r = ((p_exit_px - fill) / risk_pts) if direction == "BUY" else ((fill - p_exit_px) / risk_pts)
            except ValueError:
                p_r = 2.0
                p_exit_px = fill + 2.0 * risk_pts if direction == "BUY" else fill - 2.0 * risk_pts
        else:
            p_r = 2.0
            p_exit_px = fill + 2.0 * risk_pts if direction == "BUY" else fill - 2.0 * risk_pts

        # Optional partial USD P&L (auto-estimated from closed_lots * p_r if omitted)
        if len(args) >= 5:
            try:
                p_pnl = float(args[4])
            except ValueError:
                p_pnl = round(p_r * _estimate_risk_usd(pos["symbol"], risk_pts, closed_lots), 2)
        else:
            p_pnl = round(p_r * _estimate_risk_usd(pos["symbol"], risk_pts, closed_lots), 2)

        partials = pos.setdefault("partials", [])
        partials.append({
            "closed_utc": now_utc.strftime("%Y-%m-%d %H:%M UTC"),
            "lots_closed": closed_lots,
            "exit_price": round(p_exit_px, d),
            "realized_r": round(p_r, 3),
            "realized_pnl_usd": round(p_pnl, 2),
        })
        pos["lots_remaining"] = lots_rem
        pos["partial_banked"] = True
        pos["partial_realized_pnl_usd"] = round(sum(float(x.get("realized_pnl_usd", 0.0)) for x in partials), 2)

        # Immediately credit realized partial P&L to today's closed P&L for accurate daily equity shield
        acct_cfg["closed_pnl_today_usd"] = round(float(acct_cfg.get("closed_pnl_today_usd", 0.0)) + p_pnl, 2)
        for p in positions:
            if str(p.get("status", "OPEN")).upper() == "OPEN":
                p["closed_pnl_today_usd"] = acct_cfg["closed_pnl_today_usd"]

        return True, (
            f"[OK · PARTIAL LOGGED] {pos['trade_id']}: Banked {closed_lots} lots @ {p_exit_px:.{d}f} "
            f"({p_r:+.2f}R / ${p_pnl:+,.2f}) | {lots_rem} lots remaining{sl_note}"
        )

    if cmd == "/close":
        if len(args) < 2:
            return False, "Usage: /close <SYM|TRADE_ID> <EXIT_PRICE> [CLOSING_LEG_PNL_USD] [REASON]"
        idx, err = _find_open_position(positions, args[0])
        if idx is None:
            return False, err
        try:
            exit_px = float(args[1])
        except ValueError:
            return False, "EXIT_PRICE must be a valid number."
        pos = positions[idx]
        fill = float(pos["fill_price"])
        init_sl = float(pos["initial_sl"])
        risk_pts = max(abs(fill - init_sl), 1e-9)
        direction = str(pos["direction"]).upper()
        lots_rem = float(pos.get("lots_remaining", 0.01))
        lots_init = max(float(pos.get("lots_initial", lots_rem)), lots_rem, 1e-9)

        runner_r = ((exit_px - fill) / risk_pts) if direction == "BUY" else ((fill - exit_px) / risk_pts)

        if len(args) >= 3:
            try:
                runner_pnl_usd = float(args[2])
            except ValueError:
                runner_pnl_usd = round(runner_r * _estimate_risk_usd(pos["symbol"], risk_pts, lots_rem), 2)
        else:
            runner_pnl_usd = round(runner_r * _estimate_risk_usd(pos["symbol"], risk_pts, lots_rem), 2)

        # Exact lot-weighted blended R & total USD P&L across partials + final runner leg
        partials = pos.get("partials") or []
        if partials:
            partial_lots_sum = sum(float(x.get("lots_closed", 0.0)) for x in partials)
            weighted_r_num = sum(float(x.get("lots_closed", 0.0)) * float(x.get("realized_r", 0.0)) for x in partials)
            denom = max(partial_lots_sum + lots_rem, lots_init, 1e-9)
            blended_r = (weighted_r_num + lots_rem * runner_r) / denom
            partial_pnl_sum = sum(float(x.get("realized_pnl_usd", 0.0)) for x in partials)
            total_pnl_usd = round(partial_pnl_sum + runner_pnl_usd, 2)
        else:
            blended_r = runner_r
            partial_pnl_sum = 0.0
            total_pnl_usd = round(runner_pnl_usd, 2)

        reason = " ".join(args[3:]).strip() if len(args) >= 4 else "TG_CLOSED"
        try:
            opened_dt = datetime.fromisoformat(str(pos["opened_utc"]).replace("Z", "+00:00")).astimezone(timezone.utc)
            hold_hrs = round(max(0.0, (now_utc - opened_dt).total_seconds() / 3600.0), 1)
        except Exception:
            hold_hrs = 0.0

        pos["status"] = "CLOSED"
        pos["exit_price"] = exit_px
        pos["runner_r"] = round(runner_r, 3)
        pos["realized_r"] = round(blended_r, 3)
        pos["realized_pnl_usd"] = total_pnl_usd
        pos["exit_reason"] = reason
        pos["hold_hrs"] = hold_hrs
        pos["closed_utc"] = now_utc.strftime("%Y-%m-%d %H:%M UTC")
        if partials:
            pos["notes"] = (
                f"Blended across {len(partials)} partial(s) (${partial_pnl_sum:+,.2f}) "
                f"+ runner {lots_rem}L @ {runner_r:+.2f}R (${runner_pnl_usd:+,.2f})"
            )

        # Only add closing-leg P&L to closed_pnl_today_usd (partials were already credited on /partial)
        acct_cfg["closed_pnl_today_usd"] = round(float(acct_cfg.get("closed_pnl_today_usd", 0.0)) + runner_pnl_usd, 2)
        for p in positions:
            if str(p.get("status", "OPEN")).upper() == "OPEN":
                p["closed_pnl_today_usd"] = acct_cfg["closed_pnl_today_usd"]

        _, _, d = ASSET_PIP_SPECS.get(pos["symbol"], (0.0001, 10.0, 5))
        blend_line = (
            f"Blended Total: {blended_r:+.2f}R (${total_pnl_usd:+,.2f}) [Runner {runner_r:+.2f}R + Partials ${partial_pnl_sum:+,.2f}]"
            if partials
            else f"Total: {blended_r:+.2f}R (${total_pnl_usd:+,.2f})"
        )
        return True, (
            f"[OK · CLOSED & LOGGED] {pos['trade_id']}\n"
            f"Exit {exit_px:.{d}f} | {blend_line} | Hold {hold_hrs:.1f}h | Reason: {reason}\n"
            f"Appending to memory/lifecycle_ledger.csv & updating live trail profiles."
        )

    if cmd == "/cancel":
        if len(args) < 1:
            return False, "Usage: /cancel <SYM|TRADE_ID>"
        idx, err = _find_open_position(positions, args[0])
        if idx is None:
            return False, err
        removed = positions.pop(idx)
        return True, f"[OK · CANCELLED] Removed {removed.get('trade_id')} without logging to ledger."

    return False, f"Unknown command '{cmd}'. Send /help for valid Repo 4 commands."


def sync_telegram_commands(
    positions: List[Dict],
    send_reply_fn: Callable[[str], None],
    now_utc: Optional[datetime] = None,
) -> Tuple[List[Dict], Dict, bool]:
    """
    1. Checks for Europe/Prague midnight rollover and auto-resets daily equity baseline.
    2. Polls Telegram getUpdates (short poll timeout=0), applies authorized slash commands
       from TELEGRAM_CHAT_ID, advances state/tg_offset.json, and confirms offset.
    Returns (updated_positions, updated_account_cfg, state_mutated).
    """
    acct_cfg = load_account_config()
    rolled = rollover_prague_daily_equity(acct_cfg, positions, now_utc=now_utc)
    if rolled:
        save_account_config(acct_cfg)

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    allowed_chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not allowed_chat:
        print("[TG SYNC] Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID — skipping command sync.")
        return positions, acct_cfg, rolled

    offset_state = _load_json(TG_OFFSET_FILE, {"offset": 0})
    offset = int(offset_state.get("offset", 0))

    url = f"https://api.telegram.org/bot{token}/getUpdates"
    try:
        r = requests.get(
            url,
            params={
                "offset": offset,
                "timeout": 0,
                "allowed_updates": json.dumps(["message"]),
            },
            timeout=15,
        )
        if r.status_code == 409:
            print("[TG SYNC WARN] HTTP 409 Conflict — another poller or webhook is active on this bot token.")
            return positions, acct_cfg, rolled
        payload = r.json()
    except Exception as e:
        print(f"[TG SYNC WARN] getUpdates failed: {e}")
        return positions, acct_cfg, rolled

    if not payload.get("ok"):
        print(f"[TG SYNC WARN] Telegram API error: {payload.get('description', 'unknown')}")
        return positions, acct_cfg, rolled

    updates = payload.get("result", [])
    if not updates:
        return positions, acct_cfg, rolled

    max_uid = offset - 1
    mutated = rolled
    replies = []

    for upd in updates:
        uid = int(upd.get("update_id", 0))
        if uid > max_uid:
            max_uid = uid
        msg = upd.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id", ""))
        text = str(msg.get("text", "")).strip()
        if not text.startswith("/"):
            continue
        if chat_id != allowed_chat:
            print(f"[TG SYNC IGNORE] Unauthorized chat_id={chat_id}")
            continue
        changed, reply = apply_command(text, positions, acct_cfg, now_utc=now_utc)
        if changed:
            mutated = True
        if reply:
            replies.append(reply)

    next_offset = max_uid + 1
    _save_json(TG_OFFSET_FILE, {"offset": next_offset})
    if mutated:
        save_account_config(acct_cfg)

    try:
        requests.get(url, params={"offset": next_offset, "limit": 1, "timeout": 0}, timeout=10)
    except Exception:
        pass

    if replies:
        send_reply_fn("\n\n".join(replies))

    return positions, acct_cfg, mutated
