"""
Nightshade Seed Engine - risk.py  v5  (Layer 3)
Position sizing, SL/TP calculation, and balance/P&L stop rules.

Stop rules:
  - Reason L:  day_balance < -400
  - Reason LL: overall_balance <= -500  (or general_balance < 9500)
  - Reason P:  day_balance >= 200
  - Reason PP: overall_balance >= 1000

Unlimited daily trades allowed unless one of the four stop reasons is hit.
Daily state resets automatically on a new UTC date; overall rules re-check
live account/history values so they resume if conditions recover.
"""

"""
Nightshade Seed Engine - risk.py  v6  (Layer 3)

Changes vs v5:
  - get_open_risk_amount() and evaluate_risk() accept ignore_tickets: positions
    in the Bifrost exit (no broker stop loss, managed by main.py) are left out of
    the total-open-risk cap, so a regular trade can open while they are held.
    Without this, a position with no SL made the cap fail closed and blocked
    every new trade.
"""

"""
Nightshade Seed Engine - risk.py  v7  (Layer 3)

Changes vs v6:
  - Percentage-based money thresholds: all dollar stop rules (daily loss/profit,
    overall loss/profit, minimum general balance) are now percentages of the
    account's starting balance, read once on first run and persisted in
    daily_state.json so the bot works on $2.5K, $5K, or $10K accounts.
  - Default daily loss stop set to -2.5% (safely inside 4%-5% firm daily limits).
  - Broker server time used for day boundaries instead of 00:00 UTC, preventing
    evening deals from leaking across days.
  - Optional equity guard switch (EQUITY_GUARD_ENABLED, default False) that
    blocks new regular trades when equity drops past EQUITY_GUARD_LOSS_PCT,
    without closing any open positions (including Bifrost).
  - Permanent overall-loss stop (Reason LL) persists until cleared manually via
    `python3 risk.py --clear-ll` (or `python main.py --clear-ll`) and logs a
    loud repeated warning while active.
"""

"""
Nightshade Seed Engine - risk.py  v8  (Layer 3)

Changes vs v7:
  - Raised minimum SL distance from 1.0 pip to MIN_SL_PIPS = 4.0 to prevent
    oversized lots, extreme margin usage at 1:30 prop-firm leverage, and heavy
    commission drag on tight stops.
  - Added MAX_MARGIN_USAGE_PCT = 50.0 safety cap using mt5.order_calc_margin()
    (when supported) so an order cannot exceed safe leverage margin limits.
  - Fail closed on corrupt/unreadable daily_state.json instead of silently
    resetting initial_balance and forgetting active Reason LL losses.
  - Matched default OVERALL_LOSS_STOP_PCT to -7.0% (MIN_GENERAL_BALANCE_PCT = 93.0%)
    for prop-firm SL-only challenges (e.g. FundedNext Lite 8% max DD; use -9.0%
    for The5ers 10% max DD, -11.0% for FundingPips 12% max DD).
"""

import MetaTrader5 as mt5
import calendar
import json
import os
import sys
import datetime
import logging

log = logging.getLogger("nightshade")

# ---------------------------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------------------------

SYMBOLS                  = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD"]
MAX_TOTAL_OPEN_RISK_PCT  = 1.0       # cap on total open risk (open + new trade) as % of equity
MAGIC_NUMBER             = 20260818  # must match main.py / execution.py

# Starting balance: None = auto-detect from MT5 on first run and persist in daily_state.json
INITIAL_BALANCE          = None

# Balance & P&L stop thresholds (% of initial balance, realized P&L only)
# Match OVERALL_LOSS_STOP_PCT to firm max DD minus 1% buffer:
#   FundedNext Lite (8% max): -7.0 / 93.0 | The5ers (10% max): -9.0 / 91.0 | FundingPips (12% max): -11.0 / 89.0
DAY_LOSS_STOP_PCT        = -2.5      # Reason L:  stop if day_balance < -2.5% of initial_balance
OVERALL_LOSS_STOP_PCT    = -7.0      # Reason LL: stop if overall_balance <= -7.0% of initial_balance
MIN_GENERAL_BALANCE_PCT  = 93.0      # Reason LL: stop if general_balance < 93.0% of initial_balance
DAY_PROFIT_STOP_PCT      = 2.0       # Reason P:  stop if day_balance >= +2.0% of initial_balance
OVERALL_PROFIT_STOP_PCT  = 10.0      # Reason PP: stop if overall_balance >= +10.0% of initial_balance

# Sizing & margin safety guards
MIN_SL_PIPS              = 4.0       # avoids oversized lots, margin spikes & heavy commission drag
MAX_MARGIN_USAGE_PCT     = 50.0      # reject order if required margin > this % of equity (None disables)

# Optional equity guard (blocks NEW regular trades only; never closes open/Bifrost trades)
EQUITY_GUARD_ENABLED     = False
EQUITY_GUARD_LOSS_PCT    = -2.5      # block new regular trades if equity <= initial_balance * (1 + pct/100)

STOP_REASON_KEY          = "stop_reason"
BASE_DIR                 = os.path.dirname(os.path.abspath(__file__))
STATE_FILE               = os.path.join(BASE_DIR, "daily_state.json")

# Maximum SL distance in price terms per symbol.
MAX_SL_DISTANCE = {
    "EURUSD": 0.010,   # 100 pips max
    "GBPUSD": 0.012,   # 120 pips max
    "USDJPY": 1.00,    # 100 pips max (JPY pip = 0.01)
    "AUDUSD": 0.010,   # 100 pips max
}
DEFAULT_MAX_SL_DISTANCE = 0.012

# ---------------------------------------------------------------------------
# BROKER SERVER TIME & DAILY STATE
# ---------------------------------------------------------------------------

def get_broker_now(symbols=None) -> datetime.datetime:
    """
    Returns naive datetime in broker server time using the latest tick timestamp
    from MT5. Falls back to UTC if no tick is available.
    MT5 encodes broker server wall-clock time as a Unix timestamp, so converting
    with UTC timezone preserves the exact broker server date/time.
    """
    latest_ts = 0
    for sym in (symbols or SYMBOLS):
        try:
            tick = mt5.symbol_info_tick(sym)
            if tick is not None and getattr(tick, "time", 0) > latest_ts:
                latest_ts = int(tick.time)
        except Exception:
            pass

    if latest_ts > 0:
        return datetime.datetime.fromtimestamp(latest_ts, tz=datetime.timezone.utc).replace(tzinfo=None)
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def _today_str() -> str:
    return get_broker_now().strftime("%Y-%m-%d")


def _default_state(today: str) -> dict:
    return {
        "date":                 today,
        "initial_balance":      INITIAL_BALANCE,
        "start_equity":         None,
        "trades_today":         0,
        "day_balance":          0.0,
        "overall_balance":      0.0,
        "general_balance":      0.0,
        "ll_active":            False,
        "ll_baseline_overall":  0.0,
        STOP_REASON_KEY:        None,
    }


class StateCorruptError(RuntimeError):
    """Raised when daily_state.json exists but cannot be parsed or read."""


def _read_raw_state() -> dict | None:
    """
    Returns parsed state dict if STATE_FILE exists and is valid JSON dict,
    None if STATE_FILE does not exist yet (fresh first run).
    Raises StateCorruptError if STATE_FILE exists but is unreadable or corrupt.
    """
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("root JSON value is not an object")
        return data
    except (json.JSONDecodeError, OSError, TypeError, ValueError) as e:
        log.critical(
            f"CORRUPT STATE FILE ({STATE_FILE}): {e}. "
            f"Failing closed to avoid resetting initial_balance or Reason LL!"
        )
        raise StateCorruptError(f"daily_state.json is corrupt or unreadable: {e}") from e


def load_daily_state() -> dict:
    """
    Loads daily state from disk. Resets daily counters on a new broker date,
    while preserving persistent fields (initial_balance, ll_active, ll_baseline_overall).
    Raises StateCorruptError if the existing state file is corrupt.
    """
    today = _today_str()
    existing = _read_raw_state()

    if existing and existing.get("date") == today:
        defaults = _default_state(today)
        for k, v in defaults.items():
            existing.setdefault(k, v)
        return existing

    state = _default_state(today)
    if existing:
        if existing.get("initial_balance") is not None:
            state["initial_balance"] = existing["initial_balance"]
        if existing.get("ll_active"):
            state["ll_active"] = True
        if existing.get("ll_baseline_overall") is not None:
            state["ll_baseline_overall"] = existing["ll_baseline_overall"]
        if state["ll_active"] and existing.get(STOP_REASON_KEY):
            state[STOP_REASON_KEY] = existing[STOP_REASON_KEY]

    _save_daily_state(state)
    return state


def _save_daily_state(state: dict) -> None:
    """Atomic write using temp-file-then-rename."""
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_FILE)


def get_initial_balance() -> float | None:
    """
    Returns the persisted starting balance, initializing it from MT5 on first run
    if not yet set.
    """
    state = load_daily_state()
    if state.get("initial_balance") is not None:
        return float(state["initial_balance"])

    if INITIAL_BALANCE is not None:
        state["initial_balance"] = float(INITIAL_BALANCE)
        _save_daily_state(state)
        return float(INITIAL_BALANCE)

    account = mt5.account_info()
    if account is None:
        return None
    bal = round(float(account.balance), 2)
    state["initial_balance"] = bal
    _save_daily_state(state)
    log.info(f"Initial starting balance recorded: {bal:.2f} {account.currency}")
    return bal


def clear_ll_stop(reset_baseline: bool = True) -> bool:
    """
    Manually clears the permanent Reason LL overall-loss stop in daily_state.json.
    When reset_baseline is True, records the current overall_balance and sets
    initial_balance to current general_balance so the bot does not immediately
    re-trigger Reason LL on old history.
    """
    try:
        state = _read_raw_state()
    except StateCorruptError as e:
        print(f"ERROR: {e}. Inspect or repair {STATE_FILE} manually.")
        return False
    if state is None:
        print("No daily_state.json found. Nothing to clear.")
        return False

    was_active = bool(state.get("ll_active")) or (
        isinstance(state.get(STOP_REASON_KEY), str) and "Reason LL" in state.get(STOP_REASON_KEY, "")
    )
    state["ll_active"] = False
    if reset_baseline:
        state["ll_baseline_overall"] = float(state.get("overall_balance", 0.0))
        if state.get("general_balance", 0.0) > 0:
            state["initial_balance"] = float(state["general_balance"])
    if isinstance(state.get(STOP_REASON_KEY), str) and "Reason LL" in state.get(STOP_REASON_KEY, ""):
        state[STOP_REASON_KEY] = None

    _save_daily_state(state)
    if was_active:
        print(
            f"Reason LL cleared. New baseline initial_balance={state.get('initial_balance')} | "
            f"ll_baseline_overall={state.get('ll_baseline_overall', 0.0):.2f}"
        )
    else:
        print("Reason LL was not active; baseline refreshed.")
    return True


def record_trade_opened() -> None:
    """
    Call this immediately after a trade is confirmed opened.
    Increments trades_today (unlimited trades allowed unless stopped).
    """
    state = load_daily_state()
    state["trades_today"] = int(state.get("trades_today", 0)) + 1
    log.info(f"Trade opened. Trades today: {state['trades_today']} (unlimited cap).")
    _save_daily_state(state)


def record_trade_closed(realized_profit: float) -> dict | None:
    """
    Updates balances and evaluates stop rules after a trade closes.
    """
    return refresh_stop_status(log_changes=True)

# ---------------------------------------------------------------------------
# MT5 HISTORY HELPERS, BALANCES, STOP EVALUATION & STARTUP RECONCILIATION
# ---------------------------------------------------------------------------

def realized_pnl_for_position(position_id: int, magic: int):
    """
    Returns the complete realized net P&L of one CLOSED position from MT5 deal
    history (profit + commission + swap + fee, entry and exit deals).
    Returns None if MT5 fails or the exit deal is not in history yet.
    """
    deals = mt5.history_deals_get(position=position_id)
    if deals is None:
        code, msg = mt5.last_error()
        log.error(f"Position {position_id}: history_deals_get failed (MT5 {code}: {msg}).")
        return None

    ours = [d for d in deals if d.magic == magic]
    has_exit = any(d.entry in (mt5.DEAL_ENTRY_OUT, mt5.DEAL_ENTRY_OUT_BY) for d in ours)
    if not ours or not has_exit:
        return None

    return sum(
        float(getattr(d, "profit", 0.0))
        + float(getattr(d, "commission", 0.0))
        + float(getattr(d, "swap", 0.0))
        + float(getattr(d, "fee", 0.0))
        for d in ours
    )


def _deal_net_pnl(deal) -> float:
    return (
        float(getattr(deal, "profit", 0.0))
        + float(getattr(deal, "commission", 0.0))
        + float(getattr(deal, "swap", 0.0))
        + float(getattr(deal, "fee", 0.0))
    )


def _compute_balances_from_mt5(magic: int):
    """
    Computes:
      - general_balance: current account.balance
      - day_balance:     today's total realized P&L (broker server date) for magic deals
      - overall_balance: cumulative realized P&L across history for magic deals
      - entries_today:   number of entry deals today for magic
    Returns None if MT5 account or history cannot be read.
    """
    account = mt5.account_info()
    if account is None:
        log.error("mt5.account_info() returned None during balance check.")
        return None

    general_balance = float(account.balance)
    broker_now = get_broker_now()
    today_start = datetime.datetime.combine(broker_now.date(), datetime.time.min)

    # Fetch overall history from 2000-01-01 to +2 days buffer (handles server TZ offsets)
    hist_start = datetime.datetime(2000, 1, 1, 0, 0, 0)
    hist_end = broker_now + datetime.timedelta(days=2)

    all_deals = mt5.history_deals_get(hist_start, hist_end)
    if all_deals is None:
        code, msg = mt5.last_error()
        if code == 1:
            all_deals = ()
        else:
            log.error(f"history_deals_get() failed (MT5 {code}: {msg}).")
            return None

    ours_all = [d for d in all_deals if d.magic == magic]
    overall_balance = sum(_deal_net_pnl(d) for d in ours_all)

    # today_start is in broker server time; convert with timegm to match deal.time
    today_ts = calendar.timegm(today_start.timetuple())
    ours_today = [d for d in ours_all if float(getattr(d, "time", 0.0)) >= today_ts]
    day_balance = sum(_deal_net_pnl(d) for d in ours_today)
    entries_today = sum(1 for d in ours_today if d.entry == mt5.DEAL_ENTRY_IN)

    return {
        "general_balance": round(general_balance, 2),
        "day_balance":     round(day_balance, 2),
        "overall_balance": round(overall_balance, 2),
        "entries_today":   entries_today,
    }


def compute_thresholds(initial_balance: float) -> dict:
    """Computes dollar stop thresholds from percentage configuration."""
    return {
        "day_loss_stop":       round(initial_balance * (DAY_LOSS_STOP_PCT / 100.0), 2),
        "overall_loss_stop":   round(initial_balance * (OVERALL_LOSS_STOP_PCT / 100.0), 2),
        "min_general_balance": round(initial_balance * (MIN_GENERAL_BALANCE_PCT / 100.0), 2),
        "day_profit_stop":     round(initial_balance * (DAY_PROFIT_STOP_PCT / 100.0), 2),
        "overall_profit_stop": round(initial_balance * (OVERALL_PROFIT_STOP_PCT / 100.0), 2),
        "equity_guard_floor":  round(initial_balance * (1.0 + EQUITY_GUARD_LOSS_PCT / 100.0), 2),
    }


def evaluate_stop_reason(
    general_balance: float,
    day_balance: float,
    overall_balance: float,
    initial_balance: float,
    ll_active: bool = False,
    ll_baseline_overall: float = 0.0,
) -> str | None:
    """
    Evaluates the four stop rules in priority order and returns the matching
    reason string, or None if trading should continue.
    Reason LL is sticky once triggered until manually cleared.
    """
    t = compute_thresholds(initial_balance)
    effective_overall = overall_balance - ll_baseline_overall

    if ll_active:
        return (
            f"Reason LL (PERMANENT STOP - clear with 'python3 risk.py --clear-ll'): "
            f"overall_delta ({effective_overall:.2f}) <= {t['overall_loss_stop']:.2f} "
            f"or general_balance ({general_balance:.2f}) < {t['min_general_balance']:.2f}"
        )

    if effective_overall <= t["overall_loss_stop"] or general_balance < t["min_general_balance"]:
        return (
            f"Reason LL (PERMANENT STOP - clear with 'python3 risk.py --clear-ll'): "
            f"overall_delta ({effective_overall:.2f}) <= {t['overall_loss_stop']:.2f} ({OVERALL_LOSS_STOP_PCT}%) "
            f"or general_balance ({general_balance:.2f}) < {t['min_general_balance']:.2f} ({MIN_GENERAL_BALANCE_PCT}%)"
        )

    if day_balance < t["day_loss_stop"]:
        return (
            f"Reason L: day_balance ({day_balance:.2f}) < "
            f"{t['day_loss_stop']:.2f} ({DAY_LOSS_STOP_PCT}%)"
        )

    if day_balance >= t["day_profit_stop"]:
        return (
            f"Reason P: day_balance ({day_balance:.2f}) >= "
            f"{t['day_profit_stop']:.2f} (+{DAY_PROFIT_STOP_PCT}%)"
        )

    if effective_overall >= t["overall_profit_stop"]:
        return (
            f"Reason PP: overall_delta ({effective_overall:.2f}) >= "
            f"{t['overall_profit_stop']:.2f} (+{OVERALL_PROFIT_STOP_PCT}%)"
        )

    return None


def refresh_stop_status(log_changes: bool = True) -> dict | None:
    """
    Refreshes general_balance, day_balance, and overall_balance from MT5,
    updates stop_reason in daily_state.json, and logs when a stop triggers
    or clears. Fails closed (returns None) if daily_state.json is corrupt.
    """
    metrics = _compute_balances_from_mt5(MAGIC_NUMBER)
    if metrics is None:
        return None

    try:
        state = load_daily_state()
    except StateCorruptError:
        return None
    if state.get("initial_balance") is None:
        state["initial_balance"] = (
            float(INITIAL_BALANCE) if INITIAL_BALANCE is not None else metrics["general_balance"]
        )
        log.info(f"Initial starting balance recorded: {state['initial_balance']:.2f}")

    prev_reason = state.get(STOP_REASON_KEY)

    state["general_balance"] = metrics["general_balance"]
    state["day_balance"]     = metrics["day_balance"]
    state["overall_balance"] = metrics["overall_balance"]
    state["trades_today"]    = metrics["entries_today"]

    reason = evaluate_stop_reason(
        general_balance     = state["general_balance"],
        day_balance         = state["day_balance"],
        overall_balance     = state["overall_balance"],
        initial_balance     = float(state["initial_balance"]),
        ll_active           = bool(state.get("ll_active", False)),
        ll_baseline_overall = float(state.get("ll_baseline_overall", 0.0)),
    )
    if reason and "Reason LL" in reason:
        state["ll_active"] = True

    state[STOP_REASON_KEY] = reason
    _save_daily_state(state)

    if log_changes and reason and reason != prev_reason:
        log.warning(
            f"TRADING STOPPED | {reason} | "
            f"General: {state['general_balance']:.2f} | "
            f"Day: {state['day_balance']:.2f} | "
            f"Overall: {state['overall_balance']:.2f}"
        )
    elif log_changes and not reason and prev_reason:
        log.info(
            f"STOP CONDITION CLEARED (previous: {prev_reason}) | Trading resumed | "
            f"General: {state['general_balance']:.2f} | "
            f"Day: {state['day_balance']:.2f} | "
            f"Overall: {state['overall_balance']:.2f}"
        )

    return state


def get_stop_reason() -> str | None:
    """
    Returns the active stop reason string if trading must stop, or None if allowed.
    Fails closed if daily_state.json is corrupt or MT5 history cannot be read.
    """
    try:
        state = refresh_stop_status(log_changes=True)
    except StateCorruptError as e:
        return f"Stop guard check failed: {e} (failing closed)"
    if state is None:
        if os.path.exists(STATE_FILE):
            try:
                _read_raw_state()
            except StateCorruptError as e:
                return f"Stop guard check failed: {e} (failing closed)"
        return "Stop guard check failed: unable to read MT5 account/history (failing closed)"
    return state.get(STOP_REASON_KEY)


def get_equity_guard_reason() -> str | None:
    """
    Optional switch (EQUITY_GUARD_ENABLED): blocks new regular trades if floating
    equity drops past EQUITY_GUARD_LOSS_PCT of initial_balance. Never closes trades.
    """
    if not EQUITY_GUARD_ENABLED:
        return None
    try:
        initial = get_initial_balance()
    except StateCorruptError as e:
        return f"Equity guard check failed: {e} (failing closed)"
    account = mt5.account_info()
    if initial is None or account is None:
        return "Equity guard check failed: unable to read account info"
    floor = initial * (1.0 + EQUITY_GUARD_LOSS_PCT / 100.0)
    if account.equity <= floor:
        return (
            f"Equity guard: equity ({account.equity:.2f}) <= {floor:.2f} "
            f"({EQUITY_GUARD_LOSS_PCT}% of {initial:.2f}) — new regular trades blocked"
        )
    return None


def get_open_risk_amount(magic: int, ignore_tickets=None):
    """
    Sum of the account-currency loss at SL for every open position carrying
    this bot's magic number. Returns None if MT5 cannot report open positions
    or a position has no SL / computable risk.
    Positions whose ticket is in ignore_tickets (Bifrost positions) are skipped.
    """
    ignore_tickets = ignore_tickets or ()
    positions = mt5.positions_get()
    if positions is None:
        code, msg = mt5.last_error()
        if code == 1:
            return 0.0
        log.error(f"positions_get() failed (MT5 {code}: {msg}). Cannot compute open risk.")
        return None

    total = 0.0
    for p in positions:
        if p.magic != magic:
            continue
        if p.ticket in ignore_tickets:
            continue
        if not p.sl:
            log.error(f"[{p.symbol}] Open position #{p.ticket} has no SL. Cannot compute open risk.")
            return None
        loss = mt5.order_calc_profit(p.type, p.symbol, p.volume, p.price_open, p.sl)
        if loss is None:
            log.error(f"[{p.symbol}] order_calc_profit() failed for #{p.ticket}. Cannot compute open risk.")
            return None
        total += max(0.0, -loss)
    return total


def reconcile_state_from_history(magic: int):
    """
    Reconciles balances, today's trade count, and active stop reason from MT5
    at startup. Returns updated state dict, or None on MT5 failure.
    """
    state = refresh_stop_status(log_changes=True)
    if state is None:
        log.error("reconcile_state_from_history: failed to refresh balances/history.")
        return None

    log.info(
        f"State reconciled | Initial: {state.get('initial_balance')} | "
        f"General: {state['general_balance']:.2f} | "
        f"Day P&L: {state['day_balance']:.2f} | Overall P&L: {state['overall_balance']:.2f} | "
        f"Trades today: {state['trades_today']} | Stop: {state[STOP_REASON_KEY] or 'NONE'}"
    )
    return state

# ---------------------------------------------------------------------------
# PIP VALUE CALCULATOR
# ---------------------------------------------------------------------------

def _get_pip_value_per_lot(symbol: str, account_currency: str) -> float:
    sym = mt5.symbol_info(symbol)
    if sym is None:
        log.warning(f"Cannot read symbol info for {symbol}. Defaulting pip value to 10.0.")
        return 10.0

    tick_value = sym.trade_tick_value
    tick_size  = sym.trade_tick_size

    if tick_size == 0:
        log.warning(f"tick_size is 0 for {symbol}. Defaulting pip value to 10.0.")
        return 10.0

    point     = sym.point
    pip_size  = point * 10
    pip_value = tick_value * (pip_size / tick_size)

    log.info(f"Pip value | {symbol}: {pip_value:.4f} {account_currency}/lot.")
    return pip_value

# ---------------------------------------------------------------------------
# MAIN RISK EVALUATION
# ---------------------------------------------------------------------------

def evaluate_risk(
    signal_type:   str,
    current_price: float,
    atr_val:       float,
    risk_pct:      float = 1.0,
    rr_ratio:      float = 1.5,
    symbol:        str   = "EURUSD",
    ignore_tickets = None,
) -> dict:
    """
    Evaluates whether a trade should be taken and computes exact parameters.
    """

    def reject(reason: str) -> dict:
        log.info(f"Risk REJECT [{symbol}]: {reason}")
        return {"is_approved": False, "reject_reason": reason}

    if signal_type not in ["BUY", "SELL"]:
        return reject(f"Invalid signal type: {signal_type}")

    if atr_val <= 0 or atr_val != atr_val:
        return reject(f"Invalid ATR value: {atr_val}")

    stop_reason = get_stop_reason()
    if stop_reason:
        return reject(stop_reason)

    eq_guard = get_equity_guard_reason()
    if eq_guard:
        return reject(eq_guard)

    state = load_daily_state()

    account = mt5.account_info()
    sym     = mt5.symbol_info(symbol)

    if account is None:
        return reject("mt5.account_info() returned None.")
    if sym is None:
        return reject(f"mt5.symbol_info({symbol}) returned None.")

    equity           = account.equity
    account_currency = account.currency
    point            = sym.point
    digits           = sym.digits

    if state["start_equity"] is None:
        state["start_equity"] = equity
        _save_daily_state(state)
        log.info(f"Start-of-day equity: {equity:.2f} {account_currency}.")

    sl_distance = atr_val * 1.5
    max_sl      = MAX_SL_DISTANCE.get(symbol, DEFAULT_MAX_SL_DISTANCE)

    if sl_distance > max_sl:
        return reject(
            f"SL distance {sl_distance:.5f} > max {max_sl:.5f}. "
            f"Market too volatile (news spike?)."
        )

    sl_pips = sl_distance / (point * 10)

    if sl_pips < MIN_SL_PIPS:
        return reject(
            f"SL distance {sl_pips:.2f} pips < minimum {MIN_SL_PIPS:.1f} pips. "
            f"Tight stops inflate lot size, margin, and commission drag."
        )

    risk_amount       = equity * (risk_pct / 100.0)
    pip_value_per_lot = _get_pip_value_per_lot(symbol, account_currency)

    if pip_value_per_lot <= 0:
        return reject("Cannot compute pip value.")

    raw_lot  = risk_amount / (sl_pips * pip_value_per_lot)
    step     = sym.volume_step
    lot_size = (raw_lot // step) * step
    lot_size = max(sym.volume_min, min(sym.volume_max, lot_size))
    lot_size = round(lot_size, 2)

    if lot_size < sym.volume_min:
        return reject(
            f"Computed lot {lot_size} < broker minimum {sym.volume_min}. "
            f"Account equity {equity:.2f} too low."
        )

    if MAX_MARGIN_USAGE_PCT is not None and equity > 0:
        order_type = mt5.ORDER_TYPE_BUY if signal_type == "BUY" else mt5.ORDER_TYPE_SELL
        req_margin = None
        if hasattr(mt5, "order_calc_margin"):
            req_margin = mt5.order_calc_margin(order_type, symbol, lot_size, current_price)
        if req_margin is None and getattr(account, "leverage", 0) > 0:
            # Conservative fallback estimate when broker does not return margin
            contract_size = float(getattr(sym, "trade_contract_size", 100000.0) or 100000.0)
            req_margin = (lot_size * contract_size) / float(account.leverage)
        if req_margin is not None:
            max_margin = equity * (MAX_MARGIN_USAGE_PCT / 100.0)
            if req_margin > max_margin:
                return reject(
                    f"Required margin {req_margin:.2f} > max {max_margin:.2f} "
                    f"({MAX_MARGIN_USAGE_PCT}% of equity at 1:{account.leverage})."
                )

    open_risk = get_open_risk_amount(MAGIC_NUMBER, ignore_tickets)
    if open_risk is None:
        return reject("Cannot compute open risk from MT5 positions (failing closed).")

    new_risk   = lot_size * sl_pips * pip_value_per_lot
    cap_amount = equity * (MAX_TOTAL_OPEN_RISK_PCT / 100.0)
    if open_risk + new_risk > cap_amount * 1.001:
        return reject(
            f"Total open risk cap: open {open_risk:.2f} + new {new_risk:.2f} "
            f"> cap {cap_amount:.2f} ({MAX_TOTAL_OPEN_RISK_PCT}% of equity)."
        )

    if signal_type == "BUY":
        sl_price = current_price - sl_distance
        tp_price = current_price + (sl_distance * rr_ratio)
    else:
        sl_price = current_price + sl_distance
        tp_price = current_price - (sl_distance * rr_ratio)

    sl_price = round(sl_price, digits)
    tp_price = round(tp_price, digits)

    log.info(
        f"Risk APPROVED [{symbol}] | {signal_type} {lot_size} lots | "
        f"Entry: {current_price:.{digits}f} | "
        f"SL: {sl_price:.{digits}f} | TP: {tp_price:.{digits}f} | "
        f"Risk: {risk_amount:.2f} {account_currency} ({risk_pct}%) | "
        f"SL: {sl_pips:.1f} pips | "
        f"Trades today after this: {state.get('trades_today', 0) + 1} (unlimited)"
    )

    return {
        "is_approved":   True,
        "symbol":        symbol,
        "signal":        signal_type,
        "equity":        equity,
        "lot_size":      lot_size,
        "entry_price":   current_price,
        "sl_price":      sl_price,
        "tp_price":      tp_price,
        "risk_amount":   round(risk_amount, 2),
        "sl_pips":       round(sl_pips, 1),
        "reject_reason": None,
    }


if __name__ == "__main__":
    if "--clear-ll" in sys.argv:
        raise SystemExit(0 if clear_ll_stop() else 1)
    print("Usage: python3 risk.py --clear-ll   (clears permanent Reason LL stop)")
