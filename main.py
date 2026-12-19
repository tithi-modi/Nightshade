"""
Nightshade Seed Engine - main.py  v5
Multi-pair controller: EURUSD, GBPUSD, USDJPY, AUDUSD

Changes vs v4:
  - Removed MAX_DAILY_TRADES cap (unlimited trades allowed unless a stop rule hits)
  - Enforces balance/P&L stop rules (Reason L, Reason LL, Reason P, Reason PP)
    and logs the exact stop reason in terminal/log whenever trading is stopped
"""

"""
Nightshade Seed Engine - main.py  v6

Changes vs v5:
  - BIFROST EXIT STRATEGY: when an open position's floating P&L falls to
    BIFROST_TRIGGER (-75) or worse, it enters Bifrost. The broker stop loss is
    removed and a server-side take-profit is placed at breakeven, so the trade
    is held until it is back at 0 and is then closed with no loss. It is never
    closed at a loss and is not a stop loss at -75. Trades above -75 behave as before.
  - Regular-trade rules: only ONE regular trade (not in Bifrost) may be open at a
    time. A Bifrost trade frees that slot, so a new regular trade may open while
    one or more trades sit in Bifrost. A regular trade is never opened on a pair
    that already has any open position (including a Bifrost one).
  - DOOMSDAY kill switch: create the DOOMSDAY file (python3 doomsday.py). The bot
    closes ALL its positions at market (overriding Bifrost) and exits. The file
    stays in place so the bot refuses to restart until it is cleared.
  - Bifrost flags are saved in bifrost_flags.json so a restart remembers them.
"""

"""
Nightshade Seed Engine - main.py  v7

Changes vs v6:
  - Percentage-based Bifrost trigger (-0.75% of initial balance) and emergency
    floor (-3.5% of initial balance, closes Bifrost trade before firm loss limits).
  - Added BIFROST_ENABLED switch (default True) to toggle Bifrost without code edits.
  - Added spread filter (MAX_SPREAD_PIPS) to skip wide-spread entries.
  - Added late-candle retry and stale-signal filter after restarts.
  - Loud repeated warning when permanent Reason LL stop is active; supports
    `--clear-ll` CLI flag to reset it manually.
"""

"""
Nightshade Seed Engine - main.py  v8

Changes vs v7:
  - Defaulted BIFROST_ENABLED = False for prop-firm safety (avoids turning
    -1R stop-loss trades into -3.5R correlated losses; toggle True only for
    personal accounts if desired).
  - Broker emergency SL in _bifrost_sync_orders() now subtracts round-trip
    commission when BIFROST_NET_OF_FEES is True, so closed loss matches
    BIFROST_DISASTER_STOP_PCT more closely.
  - Fails closed if daily_state.json is corrupt when checking initial balance.
"""

import MetaTrader5 as mt5
import pandas as pd
import numpy as np
import time
import calendar
import logging
import datetime
import json
import os
import sys
from logging.handlers import RotatingFileHandler

from risk import (
    evaluate_risk,
    load_daily_state,
    reconcile_state_from_history,
    realized_pnl_for_position,
    record_trade_closed,
    get_stop_reason,
    get_equity_guard_reason,
    get_initial_balance,
    get_broker_now,
    clear_ll_stop,
    compute_thresholds,
    StateCorruptError,
    MAX_TOTAL_OPEN_RISK_PCT,
)
from execution import execute_order

# ---------------------------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------------------------

SYMBOLS              = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD"]
TIMEFRAME            = mt5.TIMEFRAME_M15
CANDLE_SECONDS       = 900      # 15 minutes
WAKEUP_BUFFER        = 2        # seconds after candle close before reading
CANDLE_RETRY_DELAY_S = 2.0      # retry delay if broker feed lags behind candle close
CANDLE_RETRY_MAX     = 3        # max retries for a late candle
MAX_SIGNAL_AGE_S     = 180      # skip signals older than this (e.g. mid-candle restart)
POSITION_CHECK_S     = 30       # position monitor interval between candles

RISK_PCT             = 1.0      # % of equity risked per trade
RR_RATIO             = 1.5      # reward-to-risk ratio for static TP
BB_PERIOD            = 20       # Bollinger Band / Z-score lookback periods
BB_STD_MULT          = 2.5      # Z-score entry threshold (±2.5 std dev)
ATR_PERIOD           = 14       # ATR lookback for SL sizing
ATR_BASELINE         = 50       # ATR baseline lookback for regime filter
ATR_REGIME_MULT      = 1.2      # ATR must be < baseline × this to allow trade
CANDLES_TO_FETCH     = 120      # must be > ATR_BASELINE + ATR_PERIOD
MAX_SPREAD_PIPS      = 3.0      # skip entry if current spread exceeds this (pips)

LOG_DIR              = "logs"
LOG_FILE             = os.path.join(LOG_DIR, "nightshade.log")
MAGIC_NUMBER         = 20260818 # identifies this bot's orders in MT5 history

# --- Bifrost exit strategy ---------------------------------------------------
BIFROST_ENABLED           = False  # False recommended for prop firms (plain 1% SL); True enables Bifrost
BIFROST_TRIGGER_PCT       = -0.75  # % of initial balance (-0.75% = -$75 on 10K, -$37.50 on 5K)
BIFROST_EXIT_PNL          = 0.0    # a Bifrost position is closed as soon as its P&L is back at/above this
BIFROST_NET_OF_FEES       = True   # True: the exit P&L includes round-trip commission (true breakeven)
BIFROST_DISASTER_STOP_PCT = -3.5   # emergency floor (% of initial balance); None = no floor
BIFROST_CHECK_S           = 2      # how often Bifrost positions are checked
BIFROST_TP_REFRESH_S      = 300    # how often the server-side breakeven TP is refreshed (swap drift)
MAX_REGULAR_TRADES        = 1      # regular (non-Bifrost) trades allowed open at once

BASE_DIR           = os.path.dirname(os.path.abspath(__file__))
BIFROST_FLAGS_FILE = os.path.join(BASE_DIR, "bifrost_flags.json")
DOOMSDAY_FILE      = os.path.join(BASE_DIR, "DOOMSDAY")   # create it to pull the lever

# ---------------------------------------------------------------------------
# LOGGING SETUP
# ---------------------------------------------------------------------------

os.makedirs(LOG_DIR, exist_ok=True)
logging.Formatter.converter = time.gmtime  # all timestamps in UTC

formatter = logging.Formatter(
    fmt="%(asctime)s UTC | %(levelname)-8s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
file_handler = RotatingFileHandler(
    LOG_FILE, maxBytes=10 * 1024 * 1024, backupCount=30, encoding="utf-8"
)
file_handler.setFormatter(formatter)
console_handler = logging.StreamHandler()
console_handler.setFormatter(formatter)

log = logging.getLogger("nightshade")
log.setLevel(logging.INFO)
log.addHandler(file_handler)
log.addHandler(console_handler)

# ---------------------------------------------------------------------------
# STATE
# ---------------------------------------------------------------------------

last_evaluated: dict[str, object] = {sym: None for sym in SYMBOLS}
known_positions: set[int] = set()

bifrost_tickets: set[int] = set()            # positions currently in the Bifrost exit
bifrost_tp_updated: dict[int, float] = {}    # ticket -> time the breakeven TP was last set
bifrost_commission: dict[int, float] = {}    # ticket -> entry commission (cached)
_throttle_last: dict[str, float] = {}


def _throttle(key: str, seconds: float) -> bool:
    """True at most once per `seconds` for a given key (keeps logs and retries calm)."""
    now = time.time()
    if now - _throttle_last.get(key, 0.0) >= seconds:
        _throttle_last[key] = now
        return True
    return False

# ---------------------------------------------------------------------------
# MT5 CONNECTION MANAGEMENT
# ---------------------------------------------------------------------------

def startup_mt5() -> bool:
    """
    Initializes MT5 once at program startup and verifies all four symbols.
    """
    if not mt5.initialize():
        code, msg = mt5.last_error()
        log.critical(
            f"MT5 initialization failed. Code: {code}. Message: {msg}. "
            f"Is MT5 terminal open and logged in?"
        )
        return False

    terminal = mt5.terminal_info()
    account  = mt5.account_info()

    if terminal is None or account is None:
        log.critical("MT5 connected but terminal/account info unavailable.")
        mt5.shutdown()
        return False

    if not terminal.trade_allowed:
        log.critical(
            "MT5 terminal has trading disabled. "
            "Enable Expert Advisors: MT5 toolbar AutoTrading button + "
            "Tools > Options > Expert Advisors > Allow algorithmic trading."
        )
        mt5.shutdown()
        return False

    log.info(
        f"MT5 connected. Build: {terminal.build}. "
        f"Account: {account.login} | {account.company} | "
        f"Balance: {account.balance:.2f} {account.currency} | "
        f"Equity: {account.equity:.2f} | Leverage: 1:{account.leverage}"
    )

    for sym in SYMBOLS:
        info = mt5.symbol_info(sym)
        if info is None:
            log.critical(
                f"{sym} not found on this broker. "
                f"Check the exact symbol name — some brokers use suffixes."
            )
            mt5.shutdown()
            return False
        if not info.visible:
            if not mt5.symbol_select(sym, True):
                log.critical(f"Cannot add {sym} to Market Watch.")
                mt5.shutdown()
                return False
            log.info(f"{sym} added to Market Watch.")
        log.info(
            f"{sym} ready. Spread: {info.spread} pts. "
            f"Min lot: {info.volume_min}. Step: {info.volume_step}."
        )

    return True


def check_connection() -> bool:
    """
    Lightweight connection check before every cycle.
    """
    info = mt5.terminal_info()
    if info is None:
        log.warning("MT5 terminal_info() returned None. Attempting reconnect...")
        mt5.shutdown()
        time.sleep(5)
        return startup_mt5()
    if not info.connected:
        log.warning("MT5 not connected to broker. Waiting...")
        return False
    if not info.trade_allowed:
        log.warning("Trading disabled in MT5 terminal.")
        return False
    return True

# ---------------------------------------------------------------------------
# CANDLE SLEEP TIMER
# ---------------------------------------------------------------------------

def seconds_until_next_candle() -> float:
    """
    Returns seconds until the next 15-minute candle closes + WAKEUP_BUFFER.
    """
    now = datetime.datetime.now(datetime.timezone.utc)
    secs_past_hour = now.minute * 60 + now.second
    for boundary in [0, 900, 1800, 2700, 3600]:
        target = boundary + WAKEUP_BUFFER
        if target > secs_past_hour:
            return float(target - secs_past_hour)
    return float(3600 - secs_past_hour + WAKEUP_BUFFER)

# ---------------------------------------------------------------------------
# POSITION MONITOR — dynamic take-profit for all four symbols
# ---------------------------------------------------------------------------

def monitor_all_positions(sma_values: dict[str, float]) -> None:
    """
    Checks every open position across all four symbols and closes if price
    returns to the 20-period SMA.
    """
    positions = mt5.positions_get()
    if not positions:
        return

    for pos in positions:
        sym = pos.symbol
        if sym not in SYMBOLS:
            continue
        if pos.magic != MAGIC_NUMBER:
            continue
        if pos.ticket in bifrost_tickets:
            continue   # Bifrost positions are only closed by the Bifrost exit

        sma = sma_values.get(sym, 0.0)
        if sma <= 0:
            continue

        tick = mt5.symbol_info_tick(sym)
        if tick is None:
            continue

        close_condition = False
        reason = ""

        if pos.type == mt5.ORDER_TYPE_BUY and tick.bid >= sma:
            close_condition = True
            reason = f"BUY returned to SMA {sma:.5f}. Bid: {tick.bid:.5f}"

        elif pos.type == mt5.ORDER_TYPE_SELL and tick.ask <= sma:
            close_condition = True
            reason = f"SELL returned to SMA {sma:.5f}. Ask: {tick.ask:.5f}"

        if close_condition:
            close_req = {
                "action":       mt5.TRADE_ACTION_DEAL,
                "symbol":       sym,
                "volume":       pos.volume,
                "type":         mt5.ORDER_TYPE_SELL if pos.type == mt5.ORDER_TYPE_BUY
                                else mt5.ORDER_TYPE_BUY,
                "position":     pos.ticket,
                "price":        tick.bid if pos.type == mt5.ORDER_TYPE_BUY else tick.ask,
                "deviation":    20,
                "magic":        MAGIC_NUMBER,
                "comment":      "NSD_DYN_TP",
                "type_time":    mt5.ORDER_TIME_GTC,
                "type_filling": mt5.ORDER_FILLING_IOC,
            }
            result = mt5.order_send(close_req)
            if result and result.retcode == mt5.TRADE_RETCODE_DONE:
                log.info(
                    f"DYNAMIC TP | {sym} Ticket #{pos.ticket} closed. "
                    f"{reason}. P&L: {pos.profit:.2f}."
                )
            else:
                rc = result.retcode if result else "None"
                log.error(
                    f"Dynamic TP FAILED | {sym} Ticket #{pos.ticket}. "
                    f"Retcode: {rc}."
                )

# ---------------------------------------------------------------------------
# CLOSED-POSITION DETECTION
# ---------------------------------------------------------------------------

def _our_open_positions():
    positions = mt5.positions_get()
    if positions is None:
        code, msg = mt5.last_error()
        if code == 1:
            return []
        if _throttle("positions-error", 30):
            log.error(f"positions_get() failed (MT5 {code}: {msg}).")
        return None
    return [p for p in positions if p.magic == MAGIC_NUMBER]


def sync_closed_positions() -> None:
    """
    Detects closed positions and updates balances/stop status.
    """
    open_positions = _our_open_positions()
    if open_positions is None:
        log.error("sync_closed_positions: cannot confirm open positions this pass.")
        return

    current = {p.ticket for p in open_positions}

    for ticket in [t for t in known_positions if t not in current]:
        realized = realized_pnl_for_position(ticket, MAGIC_NUMBER)
        if realized is None:
            log.warning(f"Ticket #{ticket} closed but MT5 history not ready yet; will retry.")
            continue
        record_trade_closed(realized)
        log.info(
            f"Ticket #{ticket} closed. Realized P&L: {realized:.2f} -> "
            f"{'WIN' if realized > 0 else 'LOSS' if realized < 0 else 'BREAKEVEN'}."
        )
        known_positions.discard(ticket)

    known_positions.update(current)


def wait_for_position(symbol: str, timeout_s: float = 3.0) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        positions = mt5.positions_get(symbol=symbol)
        if positions and any(p.magic == MAGIC_NUMBER for p in positions):
            return
        time.sleep(0.25)
    log.warning(f"{symbol}: filled position not visible in MT5 after {timeout_s:.0f}s.")

# ---------------------------------------------------------------------------
# MARKET CLOSE HELPER (used by Bifrost and Doomsday)
# ---------------------------------------------------------------------------

def _filling_modes(sym_info) -> list:
    modes = []
    fm = sym_info.filling_mode            # bitmask: 1 = FOK, 2 = IOC
    if fm & 2:
        modes.append(mt5.ORDER_FILLING_IOC)
    if fm & 1:
        modes.append(mt5.ORDER_FILLING_FOK)
    modes.append(mt5.ORDER_FILLING_RETURN)
    return modes


def close_position_market(pos, comment: str) -> bool:
    """Closes one position at market, trying every filling mode the symbol supports."""
    sym_info = mt5.symbol_info(pos.symbol)
    if sym_info is None:
        log.error(f"{pos.symbol} #{pos.ticket}: cannot read symbol info to close.")
        return False
    is_buy = pos.type == mt5.POSITION_TYPE_BUY
    for mode in _filling_modes(sym_info):
        tick = mt5.symbol_info_tick(pos.symbol)
        if tick is None:
            log.error(f"{pos.symbol} #{pos.ticket}: cannot read tick to close.")
            return False
        request = {
            "action":       mt5.TRADE_ACTION_DEAL,
            "symbol":       pos.symbol,
            "volume":       pos.volume,
            "type":         mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY,
            "position":     pos.ticket,
            "price":        tick.bid if is_buy else tick.ask,
            "deviation":    50,
            "magic":        MAGIC_NUMBER,
            "comment":      comment,
            "type_time":    mt5.ORDER_TIME_GTC,
            "type_filling": mode,
        }
        result = mt5.order_send(request)
        if result is not None and result.retcode == mt5.TRADE_RETCODE_DONE:
            return True
        rc = result.retcode if result is not None else "None"
        log.warning(f"{pos.symbol} #{pos.ticket}: close attempt failed (filling {mode}, retcode {rc}).")
    return False

# ---------------------------------------------------------------------------
# BIFROST EXIT STRATEGY
# A position at -75 or worse is held (never closed at a loss) until it is back at
# 0, then closed. The broker stop loss is removed and a breakeven TP is placed on
# the server, so the exit still happens if this program dies.
# ---------------------------------------------------------------------------

def _load_bifrost_flags() -> set:
    try:
        with open(BIFROST_FLAGS_FILE, "r") as f:
            return {int(t) for t in json.load(f).get("tickets", [])}
    except FileNotFoundError:
        return set()
    except (json.JSONDecodeError, OSError, ValueError, TypeError, AttributeError) as e:
        log.error(f"Bifrost flags file unreadable ({e}); positions without a stop loss will be re-adopted.")
        return set()


def _save_bifrost_flags() -> None:
    tmp = BIFROST_FLAGS_FILE + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump({"tickets": sorted(bifrost_tickets)}, f)
        os.replace(tmp, BIFROST_FLAGS_FILE)
    except OSError as e:
        log.error(f"Could not save Bifrost flags: {e}")


def _entry_commission(ticket: int):
    """Commission + fee charged when the position was opened (a negative number),
    or None if MT5 cannot report it. Cached, since it never changes."""
    if ticket in bifrost_commission:
        return bifrost_commission[ticket]
    deals = mt5.history_deals_get(position=ticket)
    if deals is None:
        return None
    entry = [d for d in deals if d.magic == MAGIC_NUMBER and d.entry == mt5.DEAL_ENTRY_IN]
    if not entry:
        return None
    comm = sum(float(getattr(d, "commission", 0.0)) + float(getattr(d, "fee", 0.0)) for d in entry)
    bifrost_commission[ticket] = comm
    return comm


def _price_for_profit(pos, sym_info, profit_needed: float):
    """Price at which this position's profit (before swap and commission) equals profit_needed."""
    d = sym_info.point * 100
    probe = mt5.order_calc_profit(pos.type, pos.symbol, pos.volume, pos.price_open, pos.price_open + d)
    if probe is None or probe == 0:
        return None
    slope = probe / d    # account-currency P&L per 1.0 price move, signed for the direction
    return round(pos.price_open + profit_needed / slope, sym_info.digits)


def _bifrost_exit_pnl(pos, comm):
    """The P&L figure compared with BIFROST_EXIT_PNL, or None if it cannot be worked out."""
    floating = pos.profit + pos.swap
    if not BIFROST_NET_OF_FEES:
        return floating
    if comm is None:
        return None
    return floating + 2.0 * comm      # exit commission is assumed equal to the entry commission


def _bifrost_trigger_amount() -> float | None:
    try:
        bal = get_initial_balance()
    except StateCorruptError:
        return None
    if bal is None:
        return None
    return round(bal * (BIFROST_TRIGGER_PCT / 100.0), 2)


def _bifrost_floor_amount() -> float | None:
    if BIFROST_DISASTER_STOP_PCT is None:
        return None
    try:
        bal = get_initial_balance()
    except StateCorruptError:
        return None
    if bal is None:
        return None
    return round(bal * (BIFROST_DISASTER_STOP_PCT / 100.0), 2)


def _bifrost_sync_orders(pos, sym_info, comm) -> None:
    """Keeps the broker side correct: no stop loss (or the optional disaster floor)
    and a take-profit at the breakeven price."""
    tick = mt5.symbol_info_tick(pos.symbol)
    if tick is None:
        return
    now      = time.time()
    tol      = sym_info.point * 5
    is_buy   = pos.type == mt5.POSITION_TYPE_BUY
    min_dist = sym_info.trade_stops_level * sym_info.point
    floor_amt = _bifrost_floor_amount()

    # --- stop loss: none, unless the emergency floor is enabled ---
    new_sl = 0.0
    if floor_amt is not None:
        comm_offset = (2.0 * comm) if (BIFROST_NET_OF_FEES and comm is not None) else 0.0
        sl_price = _price_for_profit(pos, sym_info, floor_amt - pos.swap - comm_offset)
        valid = sl_price is not None and (
            sl_price < tick.bid - min_dist if is_buy else sl_price > tick.ask + min_dist)
        new_sl = sl_price if valid else pos.sl

    # --- take profit: the price where the net P&L is BIFROST_EXIT_PNL ---
    new_tp = pos.tp
    last   = bifrost_tp_updated.get(pos.ticket)
    refresh_due = last is None or (now - last) >= BIFROST_TP_REFRESH_S
    fees = None
    if not BIFROST_NET_OF_FEES:
        fees = 0.0
    elif comm is not None:
        fees = 2.0 * comm
    if fees is not None and refresh_due:
        tp_price = _price_for_profit(pos, sym_info, BIFROST_EXIT_PNL - pos.swap - fees)
        valid = tp_price is not None and (
            tp_price > tick.bid + min_dist if is_buy else tp_price < tick.ask - min_dist)
        if valid:
            new_tp = tp_price

    sl_changed = abs(pos.sl - new_sl) > tol
    tp_changed = abs(pos.tp - new_tp) > tol
    if not sl_changed and not tp_changed:
        if fees is not None and refresh_due:
            bifrost_tp_updated[pos.ticket] = now
        return
    if not _throttle(f"modify-{pos.ticket}", 10):
        return

    result = mt5.order_send({
        "action":   mt5.TRADE_ACTION_SLTP,
        "position": pos.ticket,
        "symbol":   pos.symbol,
        "sl":       new_sl,
        "tp":       new_tp,
    })
    if result is not None and result.retcode == mt5.TRADE_RETCODE_DONE:
        if fees is not None and refresh_due:
            bifrost_tp_updated[pos.ticket] = now
        log.info(
            f"BIFROST | {pos.symbol} #{pos.ticket} broker orders set: "
            f"SL {'none' if not new_sl else new_sl} | breakeven TP {new_tp}."
        )
    else:
        rc = result.retcode if result is not None else "None"
        log.error(f"BIFROST | {pos.symbol} #{pos.ticket} could not update SL/TP (retcode {rc}). Will retry.")


def bifrost_check() -> None:
    """Arms Bifrost on positions at/below BIFROST_TRIGGER_PCT, adopts positions
    with no stop loss (when BIFROST_ENABLED), closes Bifrost positions back at
    breakeven, and enforces the emergency floor."""
    positions = _our_open_positions()
    if positions is None:
        return

    open_tickets = {p.ticket for p in positions}
    gone = [t for t in bifrost_tickets if t not in open_tickets]
    for t in gone:
        bifrost_tickets.discard(t)
        bifrost_tp_updated.pop(t, None)
        bifrost_commission.pop(t, None)
    if gone:
        _save_bifrost_flags()

    trigger_amt = _bifrost_trigger_amount()
    floor_amt = _bifrost_floor_amount()

    for pos in positions:
        floating = pos.profit + pos.swap

        if pos.ticket not in bifrost_tickets:
            if not BIFROST_ENABLED:
                continue
            if trigger_amt is not None and floating <= trigger_amt:
                why = f"floating P&L {floating:.2f} <= {trigger_amt:.2f} ({BIFROST_TRIGGER_PCT}%)"
            elif not pos.sl:
                why = "adopted: open position with no stop loss"
            else:
                continue
            bifrost_tickets.add(pos.ticket)
            _save_bifrost_flags()
            log.warning(
                f"BIFROST ARMED | {pos.symbol} #{pos.ticket} | {why}. "
                f"Held until P&L is back at {BIFROST_EXIT_PNL:.2f}."
            )

        sym_info = mt5.symbol_info(pos.symbol)
        if sym_info is None:
            continue
        comm = _entry_commission(pos.ticket)
        exit_pnl = _bifrost_exit_pnl(pos, comm)

        if exit_pnl is None:
            if _throttle(f"comm-{pos.ticket}", 60):
                log.warning(f"BIFROST | {pos.symbol} #{pos.ticket}: entry commission unreadable; exit check skipped this pass.")
        elif exit_pnl >= BIFROST_EXIT_PNL:
            if _throttle(f"close-{pos.ticket}", 5):
                if close_position_market(pos, "NSD_BIFROST_EXIT"):
                    log.info(
                        f"BIFROST EXIT | {pos.symbol} #{pos.ticket} closed at breakeven. "
                        f"P&L before fees {floating:.2f}, net of fees {exit_pnl:.2f}."
                    )
            continue

        if floor_amt is not None and floating <= floor_amt:
            if _throttle(f"close-{pos.ticket}", 5):
                if close_position_market(pos, "NSD_BIFROST_FLOOR"):
                    log.critical(
                        f"BIFROST EMERGENCY FLOOR | {pos.symbol} #{pos.ticket} closed at {floating:.2f} "
                        f"(floor {floor_amt:.2f} / {BIFROST_DISASTER_STOP_PCT}%)."
                    )
            continue

        _bifrost_sync_orders(pos, sym_info, comm)


def can_open_regular(symbol: str):
    """Entry gate. Returns (allowed, reason).
    One regular trade at a time; Bifrost trades do not count toward that limit;
    never on a pair that already has any open position (including a Bifrost one)."""
    positions = _our_open_positions()
    if positions is None:
        return False, "cannot confirm open positions (failing closed)"
    on_pair = [p for p in positions if p.symbol == symbol]
    if on_pair:
        kind = "Bifrost" if on_pair[0].ticket in bifrost_tickets else "regular"
        return False, f"a {kind} position is already open on this pair"
    regular = [p for p in positions if p.ticket not in bifrost_tickets]
    if len(regular) >= MAX_REGULAR_TRADES:
        return False, (
            f"{len(regular)} regular trade(s) already open (max {MAX_REGULAR_TRADES}); "
            f"{len(positions) - len(regular)} in Bifrost"
        )
    return True, ""

# ---------------------------------------------------------------------------
# DOOMSDAY KILL SWITCH
# Create the DOOMSDAY file (python3 doomsday.py) and the bot closes ALL its
# positions at market (even Bifrost ones, even at a loss) and exits.
# ---------------------------------------------------------------------------

def doomsday_requested() -> bool:
    return os.path.exists(DOOMSDAY_FILE)


def run_doomsday() -> None:
    log.critical("=" * 60)
    log.critical("DOOMSDAY ACTIVATED — closing ALL positions at market and exiting.")
    log.critical("=" * 60)

    for attempt in range(1, 6):
        positions = _our_open_positions()
        if positions is None:
            log.error(f"DOOMSDAY attempt {attempt}: cannot read positions. Retrying.")
            time.sleep(1.0)
            continue
        if not positions:
            break
        for pos in positions:
            floating = pos.profit + pos.swap
            ok = close_position_market(pos, "NSD_DOOMSDAY")
            log.critical(
                f"DOOMSDAY | {pos.symbol} #{pos.ticket} "
                f"{'CLOSED' if ok else 'CLOSE FAILED'} | P&L {floating:.2f}"
            )
        time.sleep(1.5)

    final = _our_open_positions()
    done = final == []
    if done:
        log.critical("DOOMSDAY COMPLETE: all positions closed. Engine exiting.")
    else:
        left = "unknown" if final is None else ", ".join(f"{p.symbol} #{p.ticket}" for p in final)
        log.critical(f"DOOMSDAY INCOMPLETE — still open: {left}. CLOSE THEM MANUALLY IN MT5.")
    try:
        sync_closed_positions()
    except Exception as e:
        log.error(f"DOOMSDAY: could not record closed positions: {e}")
    log.critical(f"The DOOMSDAY file stays in place; the bot will not restart until it is cleared "
                 f"(python3 doomsday.py --clear).")
    raise SystemExit(0 if done else 1)

# ---------------------------------------------------------------------------
# OPEN POSITION GATE — per symbol
# ---------------------------------------------------------------------------

def has_open_position(symbol: str) -> bool:
    positions = mt5.positions_get(symbol=symbol)
    if not positions:
        return False
    return any(p.magic == MAGIC_NUMBER for p in positions)

# ---------------------------------------------------------------------------
# STRATEGY CALCULATIONS
# ---------------------------------------------------------------------------

def compute_indicators(rates, symbol: str) -> pd.DataFrame:
    df = pd.DataFrame(rates)
    df["time"] = pd.to_datetime(df["time"], unit="s")

    df["sma"]     = df["close"].rolling(BB_PERIOD).mean()
    df["std"]     = df["close"].rolling(BB_PERIOD).std()
    df["z_score"] = (df["close"] - df["sma"]) / df["std"]

    hl  = df["high"] - df["low"]
    hc  = (df["high"] - df["close"].shift()).abs()
    lc  = (df["low"]  - df["close"].shift()).abs()
    df["tr"]           = np.maximum(hl, np.maximum(hc, lc))
    df["atr"]          = df["tr"].rolling(ATR_PERIOD).mean()
    df["atr_baseline"] = df["atr"].rolling(ATR_BASELINE).mean()

    df["regime_ok"] = df["atr"] < (df["atr_baseline"] * ATR_REGIME_MULT)

    df["signal"] = 0
    df.loc[df["regime_ok"] & (df["z_score"] < -BB_STD_MULT), "signal"] =  1
    df.loc[df["regime_ok"] & (df["z_score"] >  BB_STD_MULT), "signal"] = -1

    return df

# ---------------------------------------------------------------------------
# SINGLE SYMBOL CYCLE
# ---------------------------------------------------------------------------

def evaluate_symbol(symbol: str) -> float:
    """
    Runs one full evaluation cycle for a single symbol.
    """
    global last_evaluated

    broker_now = get_broker_now(SYMBOLS)
    broker_ts = int(broker_now.replace(tzinfo=datetime.timezone.utc).timestamp())
    expected_completed_ts = (broker_ts // CANDLE_SECONDS) * CANDLE_SECONDS - CANDLE_SECONDS

    rates = None
    sym_info = None
    for attempt in range(CANDLE_RETRY_MAX + 1):
        rates = mt5.copy_rates_from_pos(symbol, TIMEFRAME, 0, CANDLES_TO_FETCH)
        sym_info = mt5.symbol_info(symbol)
        if rates is None or len(rates) < 2 or sym_info is None:
            if attempt < CANDLE_RETRY_MAX:
                time.sleep(CANDLE_RETRY_DELAY_S)
                continue
            log.error(f"{symbol}: Failed to fetch candle data or symbol info.")
            return 0.0
        latest_completed_ts = int(rates[-2]["time"])
        if latest_completed_ts >= expected_completed_ts or attempt == CANDLE_RETRY_MAX:
            break
        time.sleep(CANDLE_RETRY_DELAY_S)

    df        = compute_indicators(rates, symbol)
    completed = df.iloc[-2]
    current_sma = float(completed["sma"]) if not pd.isna(completed["sma"]) else 0.0

    candle_time = completed["time"]
    if last_evaluated[symbol] == candle_time:
        return current_sma

    last_evaluated[symbol] = candle_time

    candle_close_ts = calendar.timegm(candle_time.timetuple()) + CANDLE_SECONDS
    signal_age_s = broker_ts - candle_close_ts
    if signal_age_s > MAX_SIGNAL_AGE_S:
        log.info(
            f"{symbol}: Candle {candle_time} is {signal_age_s}s old (> {MAX_SIGNAL_AGE_S}s); "
            f"skipping stale signal."
        )
        return current_sma

    sig        = completed["signal"]
    signal_str = "BUY" if sig == 1 else ("SELL" if sig == -1 else "HOLD")
    z          = completed["z_score"]
    atr        = completed["atr"]
    regime     = completed["regime_ok"]

    log.info(
        f"{symbol} | Candle {candle_time} | "
        f"Close: {completed['close']:.5f} | Z: {z:.2f} | "
        f"ATR: {atr:.5f} | Regime OK: {regime} | Signal: {signal_str}"
    )

    if signal_str == "HOLD":
        return current_sma

    allowed, why = can_open_regular(symbol)
    if not allowed:
        log.info(f"{symbol}: Signal {signal_str} skipped — {why}.")
        return current_sma

    stop_reason = get_stop_reason()
    if stop_reason:
        state = load_daily_state()
        log.warning(
            f"TRADING STOPPED | {stop_reason} | {symbol} {signal_str} skipped | "
            f"General: {state.get('general_balance', 0.0):.2f} | "
            f"Day: {state.get('day_balance', 0.0):.2f} | "
            f"Overall: {state.get('overall_balance', 0.0):.2f}"
        )
        return current_sma

    eq_guard = get_equity_guard_reason()
    if eq_guard:
        log.warning(f"{symbol}: {signal_str} skipped — {eq_guard}")
        return current_sma

    tick = mt5.symbol_info_tick(symbol)
    if tick is None:
        log.error(f"{symbol}: Cannot read current tick. Skipping.")
        return current_sma

    spread_pips = (tick.ask - tick.bid) / (sym_info.point * 10)
    if spread_pips > MAX_SPREAD_PIPS:
        log.info(
            f"{symbol}: Signal {signal_str} skipped — spread {spread_pips:.2f} pips "
            f"> max {MAX_SPREAD_PIPS:.2f} pips."
        )
        return current_sma

    current_price = tick.ask if signal_str == "BUY" else tick.bid

    log.info(f"{symbol}: Passing to Risk Engine...")
    trade_proposal = evaluate_risk(
        signal_type   = signal_str,
        current_price = current_price,
        atr_val       = float(atr),
        risk_pct      = RISK_PCT,
        rr_ratio      = RR_RATIO,
        symbol        = symbol,
        ignore_tickets = set(bifrost_tickets),
    )

    if not trade_proposal.get("is_approved"):
        reason = trade_proposal.get("reject_reason", "Unknown")
        log.info(f"{symbol}: Trade REJECTED. Reason: {reason}")
        return current_sma

    if doomsday_requested():
        log.warning(f"{symbol}: DOOMSDAY requested — order not sent.")
        return current_sma

    log.info(f"{symbol}: Trade APPROVED. Sending to Execution Engine...")
    if execute_order(trade_proposal, log):
        wait_for_position(symbol)
        sync_closed_positions()

    return current_sma

# ---------------------------------------------------------------------------
# MAIN LOOP
# ---------------------------------------------------------------------------

def run_all_symbols() -> dict[str, float]:
    sma_values: dict[str, float] = {}

    if not check_connection():
        return sma_values

    if doomsday_requested():
        run_doomsday()

    sync_closed_positions()
    bifrost_check()          # flags must be current before the regular-trade gate runs
    stop_reason = get_stop_reason()
    if stop_reason:
        state = load_daily_state()
        if "Reason LL" in stop_reason and _throttle("ll-loud-warning", 60):
            log.critical(
                f"PERMANENT STOP (Reason LL) ACTIVE — new trades blocked (open positions still managed). "
                f"Run 'python3 risk.py --clear-ll' to clear manually. | {stop_reason}"
            )
        else:
            log.warning(
                f"TRADING STOPPED | {stop_reason} | "
                f"General: {state.get('general_balance', 0.0):.2f} | "
                f"Day: {state.get('day_balance', 0.0):.2f} | "
                f"Overall: {state.get('overall_balance', 0.0):.2f}"
            )

    for symbol in SYMBOLS:
        try:
            sma_values[symbol] = evaluate_symbol(symbol)
        except Exception as e:
            log.error(f"{symbol}: Unhandled exception in evaluate_symbol: {e}")
            sma_values[symbol] = 0.0

    return sma_values


if __name__ == "__main__":
    if "--clear-ll" in sys.argv:
        raise SystemExit(0 if clear_ll_stop() else 1)

    log.info("=" * 60)
    log.info("NIGHTSHADE SEED ENGINE STARTING — MULTI-PAIR v8")
    log.info(f"Pairs:  {', '.join(SYMBOLS)}")
    log.info(f"Risk:   {RISK_PCT}% per trade | RR: {RR_RATIO} | Max spread: {MAX_SPREAD_PIPS} pips | "
             f"Max total open risk: {MAX_TOTAL_OPEN_RISK_PCT}%")
    log.info(f"Bifrost: enabled={BIFROST_ENABLED} | trigger {BIFROST_TRIGGER_PCT}% -> hold until {BIFROST_EXIT_PNL:.0f} "
             f"| emergency floor: {BIFROST_DISASTER_STOP_PCT}% (net of fees: {BIFROST_NET_OF_FEES}) | "
             f"Max regular trades: {MAX_REGULAR_TRADES} | Doomsday file: {DOOMSDAY_FILE}")
    log.info("=" * 60)

    if doomsday_requested():
        log.critical("DOOMSDAY file is present. Refusing to start. "
                     "Clear it with:  python3 doomsday.py --clear")
        raise SystemExit(1)

    if not startup_mt5():
        log.critical("Cannot start. Fix MT5 connection and restart.")
        raise SystemExit(1)

    state = reconcile_state_from_history(MAGIC_NUMBER)
    if state is None:
        log.critical("Cannot reconcile state from MT5 history. Refusing to trade with uncertain limits.")
        mt5.shutdown()
        raise SystemExit(1)

    init_bal = state.get("initial_balance")
    if init_bal:
        t = compute_thresholds(float(init_bal))
        log.info(
            f"Thresholds ({init_bal:.2f}) | Day L/P: {t['day_loss_stop']:.2f} / +{t['day_profit_stop']:.2f} | "
            f"Overall LL/PP: {t['overall_loss_stop']:.2f} / +{t['overall_profit_stop']:.2f} | "
            f"Min balance: {t['min_general_balance']:.2f}"
        )

    if state.get("stop_reason"):
        log.warning(f"TRADING STOPPED AT STARTUP | {state['stop_reason']}")

    _startup_open = _our_open_positions()
    if _startup_open is None:
        log.critical("Cannot read open positions at startup. Refusing to trade.")
        mt5.shutdown()
        raise SystemExit(1)
    known_positions.update(p.ticket for p in _startup_open)

    bifrost_tickets.update(_load_bifrost_flags())
    bifrost_check()      # drop stale flags, adopt positions with no SL, apply Bifrost rules now

    sma_values: dict[str, float] = {sym: 0.0 for sym in SYMBOLS}

    try:
        while True:
            sma_values = run_all_symbols()

            sleep_total = seconds_until_next_candle()
            log.info(f"Next candle read in {sleep_total:.1f}s.")

            elapsed = 0.0
            since_monitor = 0.0
            since_bifrost = 0.0
            while elapsed < sleep_total:
                chunk = min(1.0, sleep_total - elapsed)
                time.sleep(chunk)
                elapsed += chunk
                since_monitor += chunk
                since_bifrost += chunk

                if doomsday_requested():
                    run_doomsday()

                if since_bifrost >= BIFROST_CHECK_S:
                    since_bifrost = 0.0
                    if mt5.terminal_info() is not None:
                        bifrost_check()

                if since_monitor >= POSITION_CHECK_S:
                    since_monitor = 0.0
                    if check_connection():
                        monitor_all_positions(sma_values)
                        sync_closed_positions()

    except KeyboardInterrupt:
        log.info("Keyboard interrupt. Shutting down cleanly.")
    finally:
        mt5.shutdown()
        log.info("MT5 connection closed. Engine stopped.")