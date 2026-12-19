# Nightshade Seed Engine — Version History

This document tracks every version of the Nightshade Seed Engine starting from **v2**, detailing which files were updated, what changed in each file, and which files remained unchanged.

---

## v2 (Early Multi-Pair Baseline)
- **Files:** `main.py`, `risk.py`, `execution.py`, `pull_mt5.py`, `statistics.py`
- **Summary:**
  - Multi-pair M15 mean-reversion engine (`EURUSD`, `GBPUSD`, `USDJPY`, `AUDUSD`) using Bollinger/Z-score (`BB_PERIOD = 20`, `BB_STD_MULT = 2.5`) and ATR regime filter (`ATR(14) < ATR_BASELINE(50) * 1.2`).
  - `execution.py` handled IOC order submission with FOK retry and fresh tick prices.
  - `risk.py` computed 1% equity position sizing and `1.5 * ATR` stop loss / `1.5x` R:R take profit.
  - `pull_mt5.py` and `statistics.py` served as standalone read-only MT5 diagnostic/snapshot tools.

---

## v3 (Daily Trade Counter & Multi-Pair Alignment)
- **Updated:** `execution.py`, `main.py`, `risk.py`, `pull_mt5.py`, `statistics.py`
- **Changes:**
  - `execution.py`:
    - Calls `record_trade_opened()` from `risk.py` after every confirmed fill so `daily_state.json` stays accurate across all four pairs.
    - Preserved symbol-aware logging, IOC-then-FOK retry logic, and fresh tick price at send time.
    - Removed `mt5.initialize()` / `mt5.shutdown()` calls from execution layer.
  - `main.py`:
    - Central M15 loop with 30-second SMA-cross dynamic TP monitor (`monitor_all_positions()`), per-symbol open-position gate, and `UTC` candle scheduling.
  - `risk.py`:
    - Enforced daily trade cap (3 trades/day) and 2-loss daily circuit breaker in `daily_state.json`.
  - `pull_mt5.py` & `statistics.py`:
    - Standalone diagnostics for MT5 connection, symbol spreads, indicator values, sizing simulation, and daily state inspection.

---

## v4 (Risk & Reconciliation Patch — Applied to v3 Lineage)
- **Updated:** `risk.py`, `main.py`
- **Unchanged:** `execution.py`, `pull_mt5.py`, `statistics.py`
- **Changes:**
  - `risk.py`:
    - Fixed min-lot check and enforced the 2-loss circuit breaker.
    - Added 1% total open-risk cap across concurrent positions (`get_open_risk_amount()`).
    - Added `reconcile_state_from_history()` to rebuild daily state from MT5 deal history at startup.
  - `main.py`:
    - Wired startup reconciliation and closed-position detection (`sync_closed_positions()`).

---

## v5 (Balance & P&L Stop Rules, Unlimited Daily Trades)
- **Updated:** `main.py`, `risk.py` (commit `9afc9b1`)
- **Unchanged:** `execution.py`, `pull_mt5.py`, `statistics.py`
- **Changes:**
  - `main.py`:
    - Removed `MAX_DAILY_TRADES` cap (unlimited daily trades allowed unless a stop rule hits).
    - Enforced balance/P&L stop checks on startup and every cycle, logging exact stop reasons.
  - `risk.py`:
    - Replaced daily trade/loss count caps with four realized-P&L/balance stop rules:
      - `Reason L`: `day_balance < -400`
      - `Reason LL`: `overall_balance <= -500` or `general_balance < 9500`
      - `Reason P`: `day_balance >= 200`
      - `Reason PP`: `overall_balance >= 1000`
    - Fixed UTC-midnight timestamp conversion in `_compute_balances_from_mt5()` using `calendar.timegm()`.
    - Kept `MAX_TOTAL_OPEN_RISK_PCT = 1.0` and startup history reconciliation.

---

## v6 (Bifrost Exit Strategy, One-Regular-Trade Rule, Doomsday Kill Switch)
- **Updated:** `main.py`, `risk.py`, `.gitignore` (commit `528f018`)
- **Added:** `doomsday.py`
- **Unchanged:** `execution.py`, `pull_mt5.py`, `statistics.py`
- **Changes:**
  - `main.py`:
    - Added **Bifrost Exit Strategy**: when floating P&L (`profit + swap`) reaches `-75.0` or worse, removes the broker stop loss, sets a server-side breakeven take-profit (net of round-trip commission by default), and holds until P&L returns to `0.0`. Persists Bifrost tickets in `bifrost_flags.json`.
    - Added **one-regular-trade rule** (`MAX_REGULAR_TRADES = 1`): Bifrost positions free the regular trade slot; regular trades cannot open on a pair that already has any open position.
    - Added **Doomsday kill switch** integration (`doomsday_requested()`, `run_doomsday()`): closes all bot positions (including Bifrost) at market and exits, refusing restart until `DOOMSDAY` is cleared.
  - `risk.py`:
    - Updated `get_open_risk_amount()` and `evaluate_risk()` to accept `ignore_tickets` so Bifrost positions (which have no SL) are excluded from the 1% open-risk cap.
  - `doomsday.py` (new):
    - CLI utility to trigger (`python3 doomsday.py`) or clear (`python3 doomsday.py --clear`) the Doomsday kill switch.
  - `.gitignore`:
    - Added `bifrost_flags.json` and `DOOMSDAY`.

---

## v7 (Prop-Firm Percentage Thresholds, Idempotent Retries, & Execution Hardening)
- **Updated:** `risk.py`, `execution.py`, `main.py`, `pull_mt5.py`, `VERSION_HISTORY.md`
- **Renamed:** `statistics.py` → `market_snapshot.py`
- **Unchanged:** `doomsday.py`, `.gitignore`
- **Changes:**
  - `risk.py`:
    - Converted all money thresholds (`DAY_LOSS_STOP_PCT = -2.5%`, `OVERALL_LOSS_STOP_PCT = -5.0%`, `MIN_GENERAL_BALANCE_PCT = 95.0%`, `DAY_PROFIT_STOP_PCT = +2.0%`, `OVERALL_PROFIT_STOP_PCT = +10.0%`) to percentages of `initial_balance`, auto-detected once on first run and persisted in `daily_state.json`.
    - Switched day boundaries from `00:00 UTC` to broker server time (`get_broker_now()`).
    - Added optional `EQUITY_GUARD_ENABLED` switch (default `False`) to block new regular trades when floating equity drops past `EQUITY_GUARD_LOSS_PCT` without closing open positions.
    - Made `Reason LL` sticky across restarts/days with loud critical warnings and manual reset via `python3 risk.py --clear-ll` (or `python3 main.py --clear-ll`).
  - `execution.py`:
    - Removed `TRADE_RETCODE_TIMEOUT` from `RETRYABLE_RETCODES` and added a pre-retry `positions_get()` check so delayed fills cannot cause double entries.
  - `main.py`:
    - Converted `BIFROST_TRIGGER` to `BIFROST_TRIGGER_PCT = -0.75%` and added percentage emergency floor `BIFROST_DISASTER_STOP_PCT = -3.5%` plus `BIFROST_ENABLED = True` toggle.
    - Added spread filter (`MAX_SPREAD_PIPS = 3.0`), late-candle retry (`CANDLE_RETRY_MAX`, `CANDLE_RETRY_DELAY_S`), and stale-signal filter (`MAX_SIGNAL_AGE_S = 180`).
    - Added `--clear-ll` CLI support and loud `Reason LL` warning throttling.
  - `market_snapshot.py` (renamed from `statistics.py`):
    - Eliminates shadowing of Python's standard library `statistics` module.
  - `pull_mt5.py`:
    - Displays active percentage-based limits in account currency, checks for account-balance mismatch against saved `initial_balance`, and reflects v7 `daily_state.json` fields.

---

## v8 (Edge-Case Hardening, Prop-Firm Safe Defaults, & Real-Data Backtester)
- **Updated:** `risk.py`, `execution.py`, `main.py`, `pull_mt5.py`, `VERSION_HISTORY.md`
- **Added:** `backtest.py`
- **Unchanged:** `doomsday.py`, `market_snapshot.py`, `.gitignore`
- **Changes:**
  - `main.py`:
    - Defaulted `BIFROST_ENABLED = False` for prop-firm safety (avoids turning `-1R` SL losses into `-3.5R` correlated losses; still toggleable to `True`).
    - Broker emergency SL in `_bifrost_sync_orders()` now subtracts round-trip commission (`2.0 * comm`) when `BIFROST_NET_OF_FEES` is `True`.
    - Safely handles `StateCorruptError` inside Bifrost threshold helpers.
  - `risk.py`:
    - Raised `MIN_SL_PIPS` from `1.0` to `4.0` to prevent oversized lots, extreme margin usage at 1:30 leverage, and heavy commission drag.
    - Added `MAX_MARGIN_USAGE_PCT = 50.0` safety cap using `mt5.order_calc_margin()` (with a conservative fallback estimate).
    - Fails closed (`StateCorruptError`) if `daily_state.json` exists but is corrupt/unreadable instead of silently resetting `initial_balance` and clearing `Reason LL`.
    - Updated default `OVERALL_LOSS_STOP_PCT = -7.0` (`MIN_GENERAL_BALANCE_PCT = 93.0`) to avoid premature `-5%` halts on SL-only prop challenges (documented values for FundedNext Lite, The5ers, and FundingPips).
  - `execution.py`:
    - Explicitly handles `TRADE_RETCODE_DONE_PARTIAL` on initial send and retry (logs filled volume, calls `record_trade_opened()`, returns `True`).
  - `pull_mt5.py`:
    - Checks `daily_state.json` staleness against broker server date (`get_broker_now()`) instead of UTC, and displays `MIN_SL_PIPS` / `MAX_MARGIN_USAGE_PCT`.
  - `backtest.py` (new):
    - Standalone real-data M15 backtester supporting MT5 CSV exports (`--csv`) or direct MT5 history pulls (`--mt5`), reporting win rate, net Profit Factor, expectancy in `R`, commission drag %, max drawdown %, and worst losing streak.
