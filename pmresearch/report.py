"""Edge report on a history database.

    python -m pmresearch.report data/kxbtc15m.db
    python -m pmresearch.report data/kxbtc15m.db --rule with-momentum --band 0.70 0.75 --minutes 2 10

Results are cents per contract held to settlement; +/- is the 95% interval.
"EDGE" needs the whole interval above zero AND all three chronological thirds positive.
"""
import argparse
import sys
from datetime import datetime, timezone

from .backtest import resting_trades, taker_trades
from .data import load
from .rules import RULES, favourite
from .stats import brier, summarize, third_means, verdict
from .volmodel import prob_above, realised_vol

HEAD = f"{'rule':<42}{'n':>6} {'win%':>7} {'price':>7} {'cents/contract':>16}  {'verdict':<9} thirds"


def _fmt(label, rows, win_rate=None, price=None):
    """rows: [(timestamp, pnl)]."""
    n, mean, hw = summarize([v for _, v in rows])
    if n == 0:
        return f"{label:<42}{'(no trades)':>6}"
    thirds = third_means(rows) if n >= 30 else [float("nan")] * 3
    v = verdict(mean, hw, thirds) if n >= 30 else "too few"
    win = f"{100 * win_rate:6.1f}%" if win_rate is not None else f"{'':>7}"
    px = f"{100 * price:6.1f}%" if price is not None else f"{'':>7}"
    third_txt = " ".join(f"{100 * t:+6.2f}" for t in thirds)
    return f"{label:<42}{n:>6} {win} {px} {100 * mean:+8.2f}c ±{100 * hw:5.2f}  {v:<9} {third_txt}"


def taker_line(label, trades):
    if not trades:
        return _fmt(label, [])
    win = sum(t[1] for t in trades) / len(trades)
    price = sum(t[2] for t in trades) / len(trades)
    return _fmt(label, [(t[0], t[3]) for t in trades], win, price)


def calibration(markets, top, window):
    print("1. CALIBRATION: buy the favourite at the ask the first time it is in each 5-cent bucket")
    print(HEAD)
    lo = 0.50
    while lo + 0.05 <= top + 1e-9:
        trades = taker_trades(markets, favourite, lo, lo + 0.05, *window)
        print(taker_line(f"favourite ask {lo:.2f}-{lo + 0.05:.2f}", trades))
        lo = round(lo + 0.05, 2)
    print()


def rule_section(markets, args, window):
    lo, hi = args.band
    rule = RULES[args.rule]
    print(f"2. RULE: {args.rule}, ask {lo:.2f}-{hi:.2f}, minutes {window[0]}-{window[1]}")
    print(HEAD)
    print(taker_line("taker (buy at the ask, pays the fee)", taker_trades(markets, rule, lo, hi, *window)))
    pess, opt = resting_trades(markets, rule, lo, hi, args.wait, args.maker_fee_rate, *window)
    print(_fmt(f"resting bid {args.wait} min, through (pessimistic)", pess))
    print(_fmt(f"resting bid {args.wait} min, touch (optimistic)", opt))
    print()


def _brier_pairs(markets, sigma):
    market_pairs, model_pairs = [], []
    for mk in markets:
        y = 1.0 if mk["yes"] else 0.0
        for cur in mk["mins"][2:12]:
            if cur is None:
                continue
            p = prob_above(cur["spot"], mk["strike"], sigma.get(cur["ts"]), cur["t_left"])
            if p is None:
                continue
            market_pairs.append(((cur[1]["ask"] + cur[1]["bid"]) / 2.0, y))
            model_pairs.append((p, y))
    return market_pairs, model_pairs


def brier_section(markets, spot, window_minutes):
    sigma = realised_vol(spot, window_minutes)
    market_pairs, model_pairs = _brier_pairs(markets, sigma)
    print(f"3. BRIER SCORE of P(YES), minutes 3-12 (lower is better), n = {len(market_pairs)} market-minutes")
    print(f"   market mid price           : {brier(market_pairs):.4f}")
    print(f"   volatility model, {window_minutes:>3} min : {brier(model_pairs):.4f}")


def parse(argv):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("db")
    ap.add_argument("--rule", choices=sorted(RULES), default="with-momentum")
    ap.add_argument("--band", nargs=2, type=float, default=(0.70, 0.75), metavar=("LO", "HI"))
    ap.add_argument("--minutes", nargs=2, type=int, default=(2, 10), metavar=("FIRST", "LAST"))
    ap.add_argument("--wait", type=int, default=1, help="minutes a resting bid stays up")
    ap.add_argument("--maker-fee-rate", type=float, default=0.0,
                    help="maker fee coefficient (fee = rate * P * (1 - P)); check the venue's schedule")
    ap.add_argument("--calibration-top", type=float, default=0.90, help="upper edge of the last calibration bucket")
    ap.add_argument("--vol-window", type=int, default=30, help="minutes of 1-minute returns in the volatility model")
    return ap.parse_args(argv)


def main(argv=None):
    args = parse(argv)
    markets, spot = load(args.db)
    if not markets:
        print("No usable markets in the database.")
        return 1
    day = lambda ts: datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")
    print(f"{len(markets)} settled markets, {day(markets[0]['open_ts'])} .. {day(markets[-1]['open_ts'])}\n")
    window = tuple(args.minutes)
    calibration(markets, args.calibration_top, window)
    rule_section(markets, args, window)
    brier_section(markets, spot, args.vol_window)
    return 0


if __name__ == "__main__":
    sys.exit(main())
