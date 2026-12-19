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

import MetaTrader5 as mt5
import calendar
import json
import os
import datetime
import logging

log = logging.getLogger("nightshade")

# ---------------------------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------------------------

MAX_TOTAL_OPEN_RISK_PCT  = 1.0       # cap on total open risk (open + new trade) as % of equity
MAGIC_NUMBER             = 20260818  # must match main.py / execution.py

# Balance & P&L stop thresholds
DAY_LOSS_STOP_LT         = -400.0    # Reason L:  stop if day_balance < -400
OVERALL_LOSS_STOP_LE     = -500.0    # Reason LL: stop if overall_balance <= -500
MIN_GENERAL_BALANCE      = 9500.0    # Reason LL: stop if general_balance < 9500 (5% loss on 10k)
DAY_PROFIT_STOP_GE       = 200.0     # Reason P:  stop if day_balance >= 200
OVERALL_PROFIT_STOP_GE   = 1000.0    # Reason PP: stop if overall_balance >= 1000

STOP_REASON_KEY          = "stop_reason"
STATE_FILE               = "daily_state.json"

# Maximum SL distance in price terms per symbol.
MAX_SL_DISTANCE = {
    "EURUSD": 0.010,   # 100 pips max
    "GBPUSD": 0.012,   # 120 pips max
    "USDJPY": 1.00,    # 100 pips max (JPY pip = 0.01)
    "AUDUSD": 0.010,   # 100 pips max
}
DEFAULT_MAX_SL_DISTANCE = 0.012

# ---------------------------------------------------------------------------
# DAILY STATE
# ---------------------------------------------------------------------------

def _today_str() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


def _default_state(today: str) -> dict:
    return {
        "date":           today,
        "start_equity":   None,
        "trades_today":   0,
        "day_balance":    0.0,
        "overall_balance": 0.0,
        "general_balance": 0.0,
        STOP_REASON_KEY:  None,
    }


def load_daily_state() -> dict:
    """
    Loads daily state from disk. Resets automatically on a new UTC date.
    """
    today = _today_str()

    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as f:
                state = json.load(f)
            if state.get("date") == today:
                defaults = _default_state(today)
                for k, v in defaults.items():
                    state.setdefault(k, v)
                return state
        except (json.JSONDecodeError, KeyError, TypeError):
            pass

    state = _default_state(today)
    _save_daily_state(state)
    return state


def _save_daily_state(state: dict) -> None:
    """Atomic write using temp-file-then-rename."""
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_FILE)


def record_trade_opened() -> None:
    """
    Call this immediately after a trade is confirmed opened.
    Increments trades_today (unlimited trades allowed unless stopped).
    """
    state = load_daily_state()
    state["trades_today"] = int(state.get("trades_today", 0)) + 1
    log.info(f"Trade opened. Trades today: {state['trades_today']} (unlimited cap).")
    _save_daily_state(state)


def record_trade_closed(realized_profit: float) -> dict:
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
      - day_balance:     today's total realized P&L (UTC) for magic deals
      - overall_balance: cumulative realized P&L across history for magic deals
      - entries_today:   number of entry deals today for magic
    Returns None if MT5 account or history cannot be read.
    """
    account = mt5.account_info()
    if account is None:
        log.error("mt5.account_info() returned None during balance check.")
        return None

    general_balance = float(account.balance)
    now_utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    today_start = datetime.datetime.combine(now_utc.date(), datetime.time.min)

    # Fetch overall history from epoch/2000-01-01 to +1 day buffer
    hist_start = datetime.datetime(2000, 1, 1, 0, 0, 0)
    hist_end = now_utc + datetime.timedelta(days=1)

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

    # today_start is a naive UTC datetime: convert with timegm (UTC). .timestamp()
    # would wrongly treat it as the computer's local time.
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


def evaluate_stop_reason(general_balance: float, day_balance: float, overall_balance: float) -> str | None:
    """
    Evaluates the four stop rules in priority order and returns the matching
    reason string, or None if trading should continue.
    """
    if day_balance < DAY_LOSS_STOP_LT:
        return f"Reason L: day_balance ({day_balance:.2f}) < {DAY_LOSS_STOP_LT:.2f}"

    if overall_balance <= OVERALL_LOSS_STOP_LE or general_balance < MIN_GENERAL_BALANCE:
        return (
            f"Reason LL: overall_balance ({overall_balance:.2f}) <= {OVERALL_LOSS_STOP_LE:.2f} "
            f"or general_balance ({general_balance:.2f}) < {MIN_GENERAL_BALANCE:.2f}"
        )

    if day_balance >= DAY_PROFIT_STOP_GE:
        return f"Reason P: day_balance ({day_balance:.2f}) >= {DAY_PROFIT_STOP_GE:.2f}"

    if overall_balance >= OVERALL_PROFIT_STOP_GE:
        return f"Reason PP: overall_balance ({overall_balance:.2f}) >= {OVERALL_PROFIT_STOP_GE:.2f}"

    return None


def refresh_stop_status(log_changes: bool = True) -> dict | None:
    """
    Refreshes general_balance, day_balance, and overall_balance from MT5,
    updates stop_reason in daily_state.json, and logs when a stop triggers
    or clears.
    """
    metrics = _compute_balances_from_mt5(MAGIC_NUMBER)
    if metrics is None:
        return None

    state = load_daily_state()
    prev_reason = state.get(STOP_REASON_KEY)

    state["general_balance"] = metrics["general_balance"]
    state["day_balance"]     = metrics["day_balance"]
    state["overall_balance"] = metrics["overall_balance"]
    state["trades_today"]    = metrics["entries_today"]

    reason = evaluate_stop_reason(
        general_balance = state["general_balance"],
        day_balance     = state["day_balance"],
        overall_balance = state["overall_balance"],
    )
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
    """
    state = refresh_stop_status(log_changes=True)
    if state is None:
        return "Stop guard check failed: unable to read MT5 account/history (failing closed)"
    return state.get(STOP_REASON_KEY)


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
        f"State reconciled | General: {state['general_balance']:.2f} | "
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

    if sl_pips < 1.0:
        return reject(
            f"SL distance {sl_pips:.2f} pips too small. "
            f"Spread would consume the stop."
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