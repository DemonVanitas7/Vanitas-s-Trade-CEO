#!/usr/bin/env python3
"""
Repo 4 (Trade CEO) — Append-Only Lifecycle Memory & Proposal-Only Rule Auditor
==============================================================================
Implements "Auto-Learn, Human-Approve":
  - Appends every closed trade (MAE, MFE, giveback_r, entry_slippage_r,
    manual_override_delta_r, blended realized_r, exit_reason) to memory/lifecycle_ledger.csv
  - Updates soft trail preference weights in memory/trail_profiles.json (recency-weighted),
    actively consumed by manager.py once a pair reaches >= 5 live closed trades
  - Audits base-rule flaws ONLY when sample size >= 20 closed live trades
  - Writes plain-English upgrade proposals to memory/rule_change_proposals.md
  - NEVER auto-edits Repo 3's locked guardrails
"""

import csv
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

MEMORY_DIR = Path("memory")
LEDGER_CSV = MEMORY_DIR / "lifecycle_ledger.csv"
TRAIL_PROFILES_JSON = MEMORY_DIR / "trail_profiles.json"
PROPOSALS_MD = MEMORY_DIR / "rule_change_proposals.md"
MIN_PROPOSAL_SAMPLE = 20

LEDGER_FIELDS = [
    "trade_id",
    "closed_utc",
    "symbol",
    "strategy",
    "direction",
    "lots",
    "fill_price",
    "ref_signal_price",
    "entry_slippage_r",
    "initial_sl",
    "exit_price",
    "hold_hrs",
    "mae_r",
    "mfe_r",
    "giveback_r",
    "realized_r",
    "realized_pnl_usd",
    "manual_override_delta_r",
    "exit_reason",
    "trail_mode_used",
    "notes",
]


def ensure_memory_files() -> None:
    MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    if not LEDGER_CSV.exists():
        with open(LEDGER_CSV, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=LEDGER_FIELDS)
            writer.writeheader()


def append_closed_trade(record: Dict) -> None:
    ensure_memory_files()
    existing_ids = set()
    try:
        df = pd.read_csv(LEDGER_CSV)
        if "trade_id" in df.columns:
            existing_ids = set(df["trade_id"].astype(str).tolist())
    except Exception:
        pass

    tid = str(record.get("trade_id", ""))
    if tid and tid in existing_ids:
        return

    row = {k: record.get(k, "") for k in LEDGER_FIELDS}
    if not row["closed_utc"]:
        row["closed_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    with open(LEDGER_CSV, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=LEDGER_FIELDS)
        writer.writerow(row)


def check_two_loss_cooldown(now_utc: Optional[datetime] = None) -> Tuple[bool, str]:
    ensure_memory_files()
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    try:
        df = pd.read_csv(LEDGER_CSV)
    except Exception:
        return False, ""
    if len(df) < 2:
        return False, ""

    df["closed_dt"] = pd.to_datetime(df["closed_utc"], utc=True, errors="coerce")
    recent = df[df["closed_dt"] >= (now_utc - timedelta(hours=24))].sort_values("closed_dt")
    if len(recent) < 2:
        return False, ""

    last2 = pd.to_numeric(recent["realized_r"].tail(2), errors="coerce").dropna().values
    if len(last2) == 2 and last2[0] <= -0.80 and last2[1] <= -0.80:
        return True, f"COOLDOWN_ACTIVE (24H): Last 2 trades lost ({last2[0]:+.2f}R, {last2[1]:+.2f}R). Pause new entries."
    return False, ""


def update_soft_trail_weights() -> Dict:
    ensure_memory_files()
    try:
        df = pd.read_csv(LEDGER_CSV)
    except Exception:
        return {}
    if df.empty:
        return {}

    df["realized_r"] = pd.to_numeric(df["realized_r"], errors="coerce")
    df["mfe_r"] = pd.to_numeric(df["mfe_r"], errors="coerce")
    df["giveback_r"] = pd.to_numeric(df["giveback_r"], errors="coerce")
    df = df.dropna(subset=["realized_r"])
    if df.empty:
        return {}

    profiles = {
        "updated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "live_trades_logged": int(len(df)),
        "pairs": {},
    }

    for sym, grp in df.groupby("symbol"):
        n = len(grp)
        weights = np.linspace(0.5, 1.5, n)
        w_exp = float(np.average(grp["realized_r"].values, weights=weights))
        avg_mfe = float(grp["mfe_r"].mean()) if grp["mfe_r"].notna().any() else 0.0
        avg_gb = float(grp["giveback_r"].mean()) if grp["giveback_r"].notna().any() else 0.0

        if n >= 5 and avg_mfe >= 2.8 and avg_gb <= 0.9:
            lean = "OPEN_SKY_RUNNER"
        elif n >= 5 and avg_gb >= 1.2:
            lean = "TIGHT_PROFIT_LOCK"
        else:
            lean = "METHOD_A_DEFAULT"

        profiles["pairs"][sym] = {
            "live_trades": int(n),
            "recency_weighted_exp_r": round(w_exp, 3),
            "avg_mfe_r": round(avg_mfe, 2),
            "avg_giveback_r": round(avg_gb, 2),
            "soft_trail_lean": lean,
        }

    TRAIL_PROFILES_JSON.write_text(json.dumps(profiles, indent=2), encoding="utf-8")
    return profiles


def run_rule_flaw_audit() -> List[str]:
    ensure_memory_files()
    try:
        df = pd.read_csv(LEDGER_CSV)
    except Exception:
        return []

    n_total = len(df)
    if n_total < MIN_PROPOSAL_SAMPLE:
        return []

    df["realized_r"] = pd.to_numeric(df["realized_r"], errors="coerce")
    df["mfe_r"] = pd.to_numeric(df["mfe_r"], errors="coerce")
    df["giveback_r"] = pd.to_numeric(df["giveback_r"], errors="coerce")
    df["entry_slippage_r"] = pd.to_numeric(df["entry_slippage_r"], errors="coerce")

    proposals = []
    big = df[df["mfe_r"] >= 2.5]
    if len(big) >= 5 and float(big["giveback_r"].mean()) >= 1.1:
        proposals.append(
            f"[PROPOSAL · PROFIT_PROTECT] Across {len(big)} trades reaching >= +2.5R MFE, average giveback was "
            f"{big['giveback_r'].mean():.2f}R. Suggest tightening giveback shield from 40% to 30% past +2.5R."
        )

    slips = df["entry_slippage_r"].dropna()
    if len(slips) >= 10 and float(slips.mean()) > 0.15:
        proposals.append(
            f"[PROPOSAL · ENTRY_EXECUTION] Mean entry slippage is {slips.mean():.2f}R across {len(slips)} fills. "
            f"Suggest using limit pullback orders rather than market fills on Repo 3 alerts."
        )

    for sym, grp in df.groupby("symbol"):
        if len(grp) >= 8 and float(grp["realized_r"].mean()) <= -0.25:
            proposals.append(
                f"[PROPOSAL · PAIR_PRUNE] {sym} averaged {grp['realized_r'].mean():+.2f}R across {len(grp)} live trades "
                f"(Net {grp['realized_r'].sum():+.2f}R). Suggest benching {sym} in Repo 3."
            )

    if proposals:
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        header = f"\n## Audit Snapshot — {now_str} (N={n_total} Live Trades)\n"
        body = "\n".join(f"- {p}" for p in proposals) + "\n"
        with open(PROPOSALS_MD, "a", encoding="utf-8") as f:
            f.write(header + body)

    return proposals


if __name__ == "__main__":
    p = update_soft_trail_weights()
    props = run_rule_flaw_audit()
    print(f"[RULE ADVISOR] Live trades={p.get('live_trades_logged', 0)} | New proposals={len(props)}")
