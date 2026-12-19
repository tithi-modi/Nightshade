"""
Nightshade Seed Engine - backtest.py  v8
Standalone real-data M15 backtester to verify whether the strategy has a real
net edge after spread and commission BEFORE paying a prop-firm challenge fee.

Usage (MT5 exported CSV — works on Linux or Windows with pandas/numpy):
    python3 backtest.py --csv EURUSD_M15.csv --symbol EURUSD --balance 5000

Usage (pull live history directly from MT5 under Wine/Windows):
    wine $PY backtest.py --mt5 --symbol EURUSD --bars 20000 --balance 5000
    wine $PY backtest.py --mt5 --all --bars 20000 --balance 5000

Expected CSV columns (standard MT5 export or generic OHLC):
    Either tab-separated MT5 format (<DATE>,<TIME>,<OPEN>,<HIGH>,<LOW>,<CLOSE>,...)
    or comma-separated (time,open,high,low,close).
"""

import argparse
import csv
import math
import sys

# Strategy parameters — keep in sync with main.py / risk.py
SYMBOLS         = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD"]
BB_PERIOD       = 20
BB_STD_MULT     = 2.5
ATR_PERIOD      = 14
ATR_BASELINE    = 50
ATR_REGIME_MULT = 1.2
RISK_PCT        = 1.0
RR_RATIO        = 1.5
MIN_SL_PIPS     = 4.0
MAX_SL_PIPS     = 100.0
DEFAULT_SPREAD  = {"EURUSD": 0.9, "GBPUSD": 1.2, "USDJPY": 1.1, "AUDUSD": 1.0}
DEFAULT_PIP     = {"EURUSD": 0.0001, "GBPUSD": 0.0001, "USDJPY": 0.01, "AUDUSD": 0.0001}
PIP_VAL_PER_LOT = {"EURUSD": 10.0, "GBPUSD": 10.0, "USDJPY": 6.67, "AUDUSD": 10.0}
COMM_PER_LOT_RT = 7.0  # USD round-trip per standard lot


def load_csv_bars(path: str) -> list[dict]:
    bars = []
    with open(path, "r", encoding="utf-8-sig") as f:
        sample = f.read(2048)
        f.seek(0)
        delim = "\t" if "\t" in sample else ","
        reader = csv.DictReader(f, delimiter=delim)
        for row in reader:
            norm = {k.strip("<> ").lower(): v.strip() for k, v in row.items() if k}
            try:
                o = float(norm["open"])
                h = float(norm["high"])
                l = float(norm["low"])
                c = float(norm["close"])
            except (KeyError, ValueError):
                continue
            t = norm.get("time") or (norm.get("date", "") + " " + norm.get("time", "")).strip()
            bars.append({"time": t, "open": o, "high": h, "low": l, "close": c})
    return bars


def load_mt5_bars(symbol: str, count: int) -> list[dict]:
    import MetaTrader5 as mt5
    if not mt5.initialize():
        raise RuntimeError(f"MT5 initialize failed: {mt5.last_error()}")
    try:
        rates = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M15, 0, count)
        if rates is None or len(rates) == 0:
            raise RuntimeError(f"No M15 rates returned for {symbol}: {mt5.last_error()}")
        return [
            {
                "time": str(int(r["time"])),
                "open": float(r["open"]),
                "high": float(r["high"]),
                "low": float(r["low"]),
                "close": float(r["close"]),
            }
            for r in rates
        ]
    finally:
        mt5.shutdown()


def run_backtest(
    bars: list[dict],
    symbol: str,
    start_balance: float = 5000.0,
    spread_pips: float | None = None,
    comm_rt: float = COMM_PER_LOT_RT,
    risk_pct: float = RISK_PCT,
    min_sl_pips: float = MIN_SL_PIPS,
    session_hours: tuple[int, int] | None = None,
) -> dict:
    """
    Runs a bar-by-bar simulation using the exact Nightshade M15 strategy
    (SL-only mode, matching v8 BIFROST_ENABLED=False).
    """
    n = len(bars)
    pip_size = DEFAULT_PIP.get(symbol, 0.0001)
    pip_val = PIP_VAL_PER_LOT.get(symbol, 10.0)
    sp = DEFAULT_SPREAD.get(symbol, 1.0) if spread_pips is None else spread_pips
    sp_price = sp * pip_size

    closes = [b["close"] for b in bars]
    highs = [b["high"] for b in bars]
    lows = [b["low"] for b in bars]

    trs = []
    for i in range(n):
        if i == 0:
            trs.append(highs[i] - lows[i])
        else:
            trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))

    atrs = [float("nan")] * n
    for i in range(ATR_PERIOD - 1, n):
        atrs[i] = sum(trs[i - ATR_PERIOD + 1 : i + 1]) / ATR_PERIOD

    bal = start_balance
    peak_bal = start_balance
    max_dd_pct = 0.0
    pos = None
    trades = []
    cur_streak = 0
    worst_streak = 0

    start_idx = BB_PERIOD + ATR_PERIOD + ATR_BASELINE + 2
    for i in range(start_idx, n):
        bar = bars[i]

        # 1) Manage open position on current bar
        if pos is not None:
            closed_price = None
            reason = None
            if pos["dir"] == 1:
                if bar["low"] <= pos["sl"]:
                    closed_price = pos["sl"]
                    reason = "SL"
                elif bar["high"] >= pos["tp"]:
                    closed_price = pos["tp"]
                    reason = "TP"
                elif bar["high"] >= pos["sma"]:
                    closed_price = pos["sma"]
                    reason = "SMA"
            else:
                if bar["high"] + sp_price >= pos["sl"]:
                    closed_price = pos["sl"]
                    reason = "SL"
                elif bar["low"] + sp_price <= pos["tp"]:
                    closed_price = pos["tp"]
                    reason = "TP"
                elif bar["low"] + sp_price <= pos["sma"]:
                    closed_price = pos["sma"]
                    reason = "SMA"

            if closed_price is not None:
                pips = (closed_price - pos["entry"]) / pip_size * pos["dir"]
                gross = pips * pip_val * pos["lot"]
                comm = comm_rt * pos["lot"]
                net = gross - comm
                r_mult = net / pos["risk_amt"] if pos["risk_amt"] > 0 else 0.0
                bal += net
                peak_bal = max(peak_bal, bal)
                dd_pct = (peak_bal - bal) / peak_bal * 100.0
                max_dd_pct = max(max_dd_pct, dd_pct)
                if net < 0:
                    cur_streak += 1
                    worst_streak = max(worst_streak, cur_streak)
                else:
                    cur_streak = 0
                trades.append({"net": net, "gross": gross, "comm": comm, "r": r_mult, "reason": reason})
                pos = None

        if pos is not None:
            continue

        # 2) Compute indicators on completed candle (i - 1) to avoid repainting
        j = i - 1
        win = closes[j - BB_PERIOD + 1 : j + 1]
        sma = sum(win) / BB_PERIOD
        var = sum((x - sma) ** 2 for x in win) / (BB_PERIOD - 1)
        std = math.sqrt(var)
        if std <= 0:
            continue
        z = (closes[j] - sma) / std
        atr = atrs[j]
        atr_slice = atrs[j - ATR_BASELINE + 1 : j + 1]
        if any(math.isnan(x) for x in atr_slice):
            continue
        atr_base = sum(atr_slice) / ATR_BASELINE
        regime_ok = atr < atr_base * ATR_REGIME_MULT
        if not regime_ok:
            continue

        sig = 1 if z < -BB_STD_MULT else (-1 if z > BB_STD_MULT else 0)
        if sig == 0:
            continue

        sl_dist = atr * 1.5
        sl_pips = sl_dist / pip_size
        if sl_pips < min_sl_pips or sl_pips > MAX_SL_PIPS:
            continue

        risk_amt = bal * (risk_pct / 100.0)
        lot = math.floor((risk_amt / (sl_pips * pip_val)) * 100) / 100.0
        lot = max(0.01, min(100.0, lot))
        actual_risk = lot * sl_pips * pip_val

        entry = (bar["open"] + sp_price) if sig == 1 else bar["open"]
        sl = entry - sig * sl_dist
        tp = entry + sig * sl_dist * RR_RATIO
        pos = {
            "dir": sig,
            "entry": entry,
            "sl": sl,
            "tp": tp,
            "sma": sma,
            "lot": lot,
            "risk_amt": actual_risk,
        }

    total = len(trades)
    wins = sum(1 for t in trades if t["net"] > 0)
    gross_win = sum(t["gross"] for t in trades if t["gross"] > 0)
    net_win = sum(t["net"] for t in trades if t["net"] > 0)
    net_loss = sum(t["net"] for t in trades if t["net"] < 0)
    total_comm = sum(t["comm"] for t in trades)
    pf = (net_win / abs(net_loss)) if net_loss < 0 else float("inf")
    avg_r = (sum(t["r"] for t in trades) / total) if total else 0.0
    return {
        "symbol": symbol,
        "bars": n,
        "trades": total,
        "win_rate_pct": round((wins / total * 100.0) if total else 0.0, 1),
        "profit_factor": round(pf, 3),
        "avg_r": round(avg_r, 3),
        "net_pnl": round(bal - start_balance, 2),
        "return_pct": round((bal - start_balance) / start_balance * 100.0, 2),
        "total_comm": round(total_comm, 2),
        "comm_pct_of_gross_win": round((total_comm / gross_win * 100.0) if gross_win > 0 else 0.0, 1),
        "max_dd_pct": round(max_dd_pct, 2),
        "worst_losing_streak": worst_streak,
    }


def _print_report(res: dict) -> None:
    print(f"\n{'=' * 60}")
    print(f"  BACKTEST: {res['symbol']} ({res['bars']} M15 bars)")
    print(f"{'=' * 60}")
    print(f"  Trades:               {res['trades']}")
    print(f"  Win rate:             {res['win_rate_pct']}%")
    print(f"  Profit factor (net):  {res['profit_factor']}")
    print(f"  Expectancy / trade:   {res['avg_r']:+.3f}R")
    print(f"  Net P&L:              {res['net_pnl']:+.2f} ({res['return_pct']:+.2f}%)")
    print(f"  Total commission:     {res['total_comm']:.2f} ({res['comm_pct_of_gross_win']}% of gross wins)")
    print(f"  Max drawdown:         {res['max_dd_pct']:.2f}%")
    print(f"  Worst losing streak:  {res['worst_losing_streak']}")
    verdict = "POSITIVE EDGE" if res["profit_factor"] >= 1.2 and res["trades"] >= 100 else (
        "FRAGILE / UNPROVEN" if res["profit_factor"] >= 1.0 else "NEGATIVE EDGE AFTER COSTS"
    )
    print(f"  Verdict:              {verdict}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Nightshade v8 M15 real-data backtester")
    ap.add_argument("--csv", help="Path to MT5 exported M15 CSV file")
    ap.add_argument("--mt5", action="store_true", help="Pull M15 history directly from MT5")
    ap.add_argument("--all", action="store_true", help="With --mt5, test all 4 symbols")
    ap.add_argument("--symbol", default="EURUSD", help="Symbol (default: EURUSD)")
    ap.add_argument("--bars", type=int, default=20000, help="Number of M15 bars for --mt5")
    ap.add_argument("--balance", type=float, default=5000.0, help="Starting balance")
    ap.add_argument("--spread", type=float, default=None, help="Override spread in pips")
    ap.add_argument("--comm", type=float, default=COMM_PER_LOT_RT, help="Round-trip commission per lot")
    args = ap.parse_args()

    if args.csv:
        bars = load_csv_bars(args.csv)
        _print_report(run_backtest(bars, args.symbol, args.balance, args.spread, args.comm))
        return 0

    if args.mt5:
        syms = SYMBOLS if args.all else [args.symbol]
        for s in syms:
            bars = load_mt5_bars(s, args.bars)
            _print_report(run_backtest(bars, s, args.balance, args.spread, args.comm))
        return 0

    ap.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
