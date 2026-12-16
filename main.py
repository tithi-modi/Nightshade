"""
Nightshade Seed Engine - main.py  v5
Multi-pair controller: EURUSD, GBPUSD, USDJPY, AUDUSD

Changes vs v4:
  - Removed MAX_DAILY_TRADES cap (unlimited trades allowed unless a stop rule hits)
  - Enforces balance/P&L stop rules (Reason L, Reason LL, Reason P, Reason PP)
    and logs the exact stop reason in terminal/log whenever trading is stopped
"""

import MetaTrader5 as mt5
import pandas as pd
import numpy as np
import time
import logging
import datetime
import os
from logging.handlers import RotatingFileHandler

from risk import (
    evaluate_risk,
    load_daily_state,
    reconcile_state_from_history,
    realized_pnl_for_position,
    record_trade_closed,
    get_stop_reason,
    MAX_TOTAL_OPEN_RISK_PCT,
)
from execution import execute_order

# ---------------------------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------------------------

SYMBOLS          = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD"]
TIMEFRAME        = mt5.TIMEFRAME_M15
CANDLE_SECONDS   = 900          # 15 minutes
WAKEUP_BUFFER    = 2            # seconds after candle close before reading
POSITION_CHECK_S = 30           # position monitor interval between candles

RISK_PCT         = 1.0          # % of equity risked per trade
RR_RATIO         = 1.5          # reward-to-risk ratio for static TP
BB_PERIOD        = 20           # Bollinger Band / Z-score lookback periods
BB_STD_MULT      = 2.5          # Z-score entry threshold (±2.5 std dev)
ATR_PERIOD       = 14           # ATR lookback for SL sizing
ATR_BASELINE     = 50           # ATR baseline lookback for regime filter
ATR_REGIME_MULT  = 1.2          # ATR must be < baseline × this to allow trade
CANDLES_TO_FETCH = 120          # must be > ATR_BASELINE + ATR_PERIOD

LOG_DIR          = "logs"
LOG_FILE         = os.path.join(LOG_DIR, "nightshade.log")
MAGIC_NUMBER     = 20260818     # identifies this bot's orders in MT5 history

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

    rates = mt5.copy_rates_from_pos(symbol, TIMEFRAME, 0, CANDLES_TO_FETCH)
    sym_info = mt5.symbol_info(symbol)

    if rates is None or len(rates) == 0 or sym_info is None:
        log.error(f"{symbol}: Failed to fetch candle data or symbol info.")
        return 0.0

    df        = compute_indicators(rates, symbol)
    completed = df.iloc[-2]
    current_sma = float(completed["sma"]) if not pd.isna(completed["sma"]) else 0.0

    candle_time = completed["time"]
    if last_evaluated[symbol] == candle_time:
        return current_sma

    last_evaluated[symbol] = candle_time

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

    if has_open_position(symbol):
        log.info(f"{symbol}: Signal {signal_str} skipped — position already open.")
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

    tick = mt5.symbol_info_tick(symbol)
    if tick is None:
        log.error(f"{symbol}: Cannot read current tick. Skipping.")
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
    )

    if not trade_proposal.get("is_approved"):
        reason = trade_proposal.get("reject_reason", "Unknown")
        log.info(f"{symbol}: Trade REJECTED. Reason: {reason}")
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

    sync_closed_positions()
    stop_reason = get_stop_reason()
    if stop_reason:
        state = load_daily_state()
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
    log.info("=" * 60)
    log.info("NIGHTSHADE SEED ENGINE STARTING — MULTI-PAIR v5")
    log.info(f"Pairs:  {', '.join(SYMBOLS)}")
    log.info(f"Risk:   {RISK_PCT}% per trade | RR: {RR_RATIO} | "
             f"Daily trades: UNLIMITED | Max total open risk: {MAX_TOTAL_OPEN_RISK_PCT}%")
    log.info("=" * 60)

    if not startup_mt5():
        log.critical("Cannot start. Fix MT5 connection and restart.")
        raise SystemExit(1)

    state = reconcile_state_from_history(MAGIC_NUMBER)
    if state is None:
        log.critical("Cannot reconcile state from MT5 history. Refusing to trade with uncertain limits.")
        mt5.shutdown()
        raise SystemExit(1)

    if state.get("stop_reason"):
        log.warning(f"TRADING STOPPED AT STARTUP | {state['stop_reason']}")

    _startup_open = _our_open_positions()
    if _startup_open is None:
        log.critical("Cannot read open positions at startup. Refusing to trade.")
        mt5.shutdown()
        raise SystemExit(1)
    known_positions.update(p.ticket for p in _startup_open)

    sma_values: dict[str, float] = {sym: 0.0 for sym in SYMBOLS}

    try:
        while True:
            sma_values = run_all_symbols()

            sleep_total = seconds_until_next_candle()
            log.info(f"Next candle read in {sleep_total:.1f}s.")

            elapsed = 0.0
            while elapsed < sleep_total:
                chunk = min(POSITION_CHECK_S, sleep_total - elapsed)
                time.sleep(chunk)
                elapsed += chunk

                if check_connection():
                    monitor_all_positions(sma_values)
                    sync_closed_positions()

    except KeyboardInterrupt:
        log.info("Keyboard interrupt. Shutting down cleanly.")
    finally:
        mt5.shutdown()
        log.info("MT5 connection closed. Engine stopped.")
