"""
Nightshade Seed Engine - execution.py  v3  (Layer 4)
Sends validated trade proposals to MT5 as live market orders.

Changes vs v2:
  - Calls record_trade_opened() from risk.py after every confirmed fill
    so the daily trade counter stays accurate across all four pairs
  - Symbol-aware logging (already present, preserved)
  - IOC then FOK retry logic preserved
  - Fresh tick price at send time preserved
  - No mt5.initialize() / mt5.shutdown()
"""

"""
Nightshade Seed Engine - execution.py  v7  (Layer 4)

Changes vs v3:
  - Idempotent retries: removed TRADE_RETCODE_TIMEOUT from RETRYABLE_RETCODES
    and added a pre-retry positions_get() check so a delayed fill cannot cause
    a double entry.
"""

"""
Nightshade Seed Engine - execution.py  v8  (Layer 4)

Changes vs v7:
  - Explicitly handle TRADE_RETCODE_DONE_PARTIAL on initial send and retry:
    log filled volume, call record_trade_opened(), and return True so live
    partial fills are tracked properly instead of treated as failures.
"""

import MetaTrader5 as mt5
import time
import logging

from risk import record_trade_opened

# ---------------------------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------------------------

MAGIC_NUMBER      = 20260818
MAX_DEVIATION     = 20       # max slippage in points
RETRY_WAIT_S      = 5        # seconds before retry on transient failure

RETRYABLE_RETCODES = {
    mt5.TRADE_RETCODE_REQUOTE,
    mt5.TRADE_RETCODE_CONNECTION,
    mt5.TRADE_RETCODE_PRICE_CHANGED,
    mt5.TRADE_RETCODE_PRICE_OFF,
    mt5.TRADE_RETCODE_REJECT,
    mt5.TRADE_RETCODE_ERROR,
}


def _our_symbol_tickets(symbol: str) -> set[int] | None:
    """Returns set of open position tickets for symbol & MAGIC_NUMBER, or None on MT5 error."""
    positions = mt5.positions_get(symbol=symbol)
    if positions is None:
        code, _ = mt5.last_error()
        if code == 1:
            return set()
        return None
    return {p.ticket for p in positions if p.magic == MAGIC_NUMBER}


def _build_request(trade_proposal: dict, filling_mode: int) -> dict | None:
    """
    Builds the MT5 order request with a freshly fetched execution price.
    Returns None if the tick cannot be read.
    """
    symbol     = trade_proposal["symbol"]
    signal     = trade_proposal["signal"]
    order_type = mt5.ORDER_TYPE_BUY if signal == "BUY" else mt5.ORDER_TYPE_SELL

    tick = mt5.symbol_info_tick(symbol)
    if tick is None:
        return None

    execution_price = tick.ask if signal == "BUY" else tick.bid

    return {
        "action":       mt5.TRADE_ACTION_DEAL,
        "symbol":       symbol,
        "volume":       trade_proposal["lot_size"],
        "type":         order_type,
        "price":        execution_price,
        "sl":           trade_proposal["sl_price"],
        "tp":           trade_proposal["tp_price"],
        "deviation":    MAX_DEVIATION,
        "magic":        MAGIC_NUMBER,
        "comment":      "NSD_SEED_v8",
        "type_time":    mt5.ORDER_TIME_GTC,
        "type_filling": filling_mode,
    }


def execute_order(
    trade_proposal: dict,
    log: logging.Logger = None,
) -> bool:
    """
    Sends a validated trade proposal to MT5 as a market order.
    On success, increments the daily trade counter in daily_state.json.

    Attempts IOC filling first, FOK on retry after verifying no position
    already opened.
    Returns True if order filled, False otherwise.
    Does NOT call mt5.initialize() / mt5.shutdown().
    """
    if log is None:
        log = logging.getLogger("nightshade")

    if not trade_proposal or not trade_proposal.get("is_approved", False):
        log.error("Execution called with unapproved or missing trade proposal.")
        return False

    symbol = trade_proposal["symbol"]

    sym = mt5.symbol_info(symbol)
    if sym is None:
        log.error(f"[{symbol}] symbol_info() returned None. Aborting.")
        return False
    if not sym.visible:
        log.error(f"[{symbol}] Not visible in Market Watch. Aborting.")
        return False

    pre_tickets = _our_symbol_tickets(symbol)
    if pre_tickets is None:
        log.error(f"[{symbol}] Cannot read existing positions before order_send. Aborting.")
        return False

    # --- First attempt: IOC ---
    request = _build_request(trade_proposal, mt5.ORDER_FILLING_IOC)
    if request is None:
        log.error(f"[{symbol}] Cannot read tick for execution. Aborting.")
        return False

    log.info(
        f"[{symbol}] Sending order: {trade_proposal['signal']} "
        f"{trade_proposal['lot_size']} lots @ {request['price']:.5f} | "
        f"SL: {request['sl']:.5f} | TP: {request['tp']:.5f} | "
        f"Risk: {trade_proposal['risk_amount']:.2f}"
    )

    result = mt5.order_send(request)

    if result is None:
        code, msg = mt5.last_error()
        log.error(
            f"[{symbol}] order_send() returned None. "
            f"MT5 error {code}: {msg}. Aborting."
        )
        return False

    done_partial = getattr(mt5, "TRADE_RETCODE_DONE_PARTIAL", None)

    if result.retcode == mt5.TRADE_RETCODE_DONE:
        log.info(
            f"[{symbol}] ORDER FILLED | Ticket: #{result.order} | "
            f"{trade_proposal['signal']} {trade_proposal['lot_size']} lots | "
            f"Fill: {result.price:.5f}"
        )
        record_trade_opened()
        return True

    if done_partial is not None and result.retcode == done_partial:
        filled_vol = getattr(result, "volume", trade_proposal["lot_size"])
        log.warning(
            f"[{symbol}] ORDER PARTIALLY FILLED | Ticket: #{result.order} | "
            f"{trade_proposal['signal']} {filled_vol}/{trade_proposal['lot_size']} lots | "
            f"Fill: {result.price:.5f}"
        )
        record_trade_opened()
        return True

    # --- Retryable error handling (idempotent) ---
    if result.retcode in RETRYABLE_RETCODES:
        log.warning(
            f"[{symbol}] Retcode {result.retcode} ({result.comment}) is retryable. "
            f"Waiting {RETRY_WAIT_S}s and checking positions before FOK retry..."
        )
        time.sleep(RETRY_WAIT_S)

        post_tickets = _our_symbol_tickets(symbol)
        if post_tickets is None:
            log.error(f"[{symbol}] Cannot verify open positions before retry. Aborting to prevent double fill.")
            return False

        new_tickets = post_tickets - pre_tickets
        if new_tickets:
            log.warning(
                f"[{symbol}] Position(s) {sorted(new_tickets)} appeared after retcode {result.retcode}; "
                f"treating first order as filled and skipping retry."
            )
            record_trade_opened()
            return True

        retry_req = _build_request(trade_proposal, mt5.ORDER_FILLING_FOK)
        if retry_req is None:
            log.error(f"[{symbol}] Retry: Cannot read tick. Aborting.")
            return False

        retry_result = mt5.order_send(retry_req)

        if retry_result is None:
            code, msg = mt5.last_error()
            log.error(
                f"[{symbol}] Retry order_send() returned None. "
                f"MT5 error {code}: {msg}."
            )
            return False

        if retry_result.retcode == mt5.TRADE_RETCODE_DONE:
            log.info(
                f"[{symbol}] ORDER FILLED (retry) | Ticket: #{retry_result.order} | "
                f"{trade_proposal['signal']} {trade_proposal['lot_size']} lots | "
                f"Fill: {retry_result.price:.5f}"
            )
            record_trade_opened()
            return True

        if done_partial is not None and retry_result.retcode == done_partial:
            filled_vol = getattr(retry_result, "volume", trade_proposal["lot_size"])
            log.warning(
                f"[{symbol}] ORDER PARTIALLY FILLED (retry) | Ticket: #{retry_result.order} | "
                f"{trade_proposal['signal']} {filled_vol}/{trade_proposal['lot_size']} lots | "
                f"Fill: {retry_result.price:.5f}"
            )
            record_trade_opened()
            return True

        log.error(
            f"[{symbol}] Retry also failed. "
            f"Retcode: {retry_result.retcode}. Comment: {retry_result.comment}. "
            f"Signal skipped."
        )
        return False

    # --- Non-retryable failure ---
    log.error(
        f"[{symbol}] Order FAILED (non-retryable). "
        f"Retcode: {result.retcode}. Comment: {result.comment}."
    )
    return False
