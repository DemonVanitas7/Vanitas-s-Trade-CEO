# Repo 4 — Demon Vanitas Trade CEO (v3 — Live-Adaptive + Telegram Sync)

Isolated post-entry trade manager and learning engine seeded from **Repo 2's clean 293-trade ledger** (zero EMA13 pollution) with **zero write/override access to Repo 3**.

## What's New in v3
1. **Closed Live Auto-Learning Loop:** Once a pair logs `>= 5` closed live trades in `memory/lifecycle_ledger.csv`, `manager.py` automatically blends `memory/trail_profiles.json` (`OPEN_SKY_RUNNER` / `TIGHT_PROFIT_LOCK`) into live trailing and giveback decisions (30% vs 40% giveback cap past `+2.5R`).
2. **Automatic Prague Midnight (`Europe/Prague`) Daily Equity Reset:** Tracks FTMO's exact DST-safe Prague date, rolling `day_start_equity += closed_pnl_today_usd` and resetting `closed_pnl_today_usd = 0.0` at midnight CET/CEST so yesterday's closed losses never trigger false `1.0%` daily-stop warnings.
3. **Blended Partial + Runner R-Multiple Math:** `/partial` stores exact closed lots, exit price, realized R, and partial USD P&L so `/close` logs true lot-weighted blended `R` and combined total USD P&L into `memory/lifecycle_ledger.csv`.
4. **Workflow Safety + Weekend `ETH/USD` Guard:** `timeout-minutes: 5`, branch-safe `${{ github.ref_name }}` push/rebase, and a lightweight 6-hour weekend schedule (`7 */6 * * 0,6`) that keeps Telegram commands and 24/7 `ETH/USD` trailing alive while burning `0` Twelve Data credits on closed FX/Gold pairs.

## Exact GitHub Repository Folder Structure

```text
Demon-Vanitas-Repo4-Trade-CEO/
├── .github/
│   └── workflows/
│       └── trail_guide.yml          <- Hourly :07 weekday + 6h weekend cron, 5m timeout
├── memory/
│   └── clean_seed_profiles.json     <- Clean 293-trade Repo 2 seed (zero EMA13)
├── state/
│   └── open_positions.json          <- Keep [] when flat (0 Twelve Data calls)
├── manager.py                       <- Trade CEO engine (blends live trail_profiles.json)
├── telegram_sync.py                 <- Slash commands + Prague midnight rollover + blended partials
├── structure_map.py                 <- Weekly Fib Pivots, 1H BoS trail, 4H CHoCH, climax blow-off
├── momentum_gauge.py                <- Stall detector, session/weekend guards, 48h red-folder runway
├── rule_advisor.py                  <- Append-only lifecycle ledger + N>=20 rule-flaw auditor
├── requirements.txt
└── README.md
```

*(Tip: `repo4_trade_ceo_v3_complete.zip` already contains this exact folder structure ready to extract directly into your repo root.)*

## Required GitHub Repository Secrets
Add these 3 secrets under **Settings → Secrets and variables → Actions**:
1. `TWELVEDATA_API_KEY` (shared safely: Repo 3 runs at `:02`, Repo 4 runs at `:07`; `0` calls when flat)
2. `TELEGRAM_BOT_TOKEN` (safe to reuse Repo 3's bot token since Repo 3 never polls `getUpdates`)
3. `TELEGRAM_CHAT_ID` (strict authorization lock — commands from any other chat are ignored)

## Telegram Slash Commands (Zero JSON Editing)

| Command | Format | Example |
| :--- | :--- | :--- |
| **Log Open Trade** | `/open SYM DIR FILL SL LOTS [STRAT] [REF]` | `/open XAUUSD SELL 3668.50 3696.00 0.02 EMA55` |
| **Update SL** | `/sl SYM NEW_SL` | `/sl XAUUSD 3665.60` |
| **Bank 50% Partial** | `/partial SYM LOTS_REM [NEW_SL] [EXIT_PX] [PNL_USD]` | `/partial XAUUSD 0.01 3665.60 3613.50 55` |
| **Close & Learn** | `/close SYM EXIT [CLOSING_LEG_PNL_USD] [REASON]` | `/close XAUUSD 3580.00 88 TP_TRAIL` |
| **Cancel Mistake** | `/cancel SYM` | `/cancel XAUUSD` |
| **Set Daily Equity** | `/equity DAY_START [CLOSED_TODAY] [CAP]` | `/equity 10050 0 10000` |
| **Check Open Trades** | `/status` | `/status` |
| **Command Cheat-Sheet** | `/help` | `/help` |

*Note on `/close` after `/partial`:* Enter the **closing runner leg's** USD P&L (or omit it to auto-estimate). Repo 4 automatically combines it with your banked partial(s) for exact blended `R` and total trade USD P&L in `memory/lifecycle_ledger.csv`.
