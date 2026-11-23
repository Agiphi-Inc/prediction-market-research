"""Fees, summary statistics, chronological thirds and the edge verdict."""
import math
from statistics import fmean, stdev

TAKER_FEE_RATE = 0.07


def taker_fee(price):
    """Taker fee per contract in dollars: 0.07 * P * (1 - P)."""
    return TAKER_FEE_RATE * price * (1.0 - price)


def trade_pnl(won, price, fee=0.0):
    """Dollars per contract for a position held to settlement."""
    return (1.0 if won else 0.0) - price - fee


def summarize(pnls):
    """(n, mean, 95% half-width) of a list of per-contract results."""
    n = len(pnls)
    if n == 0:
        return 0, float("nan"), float("nan")
    if n == 1:
        return 1, pnls[0], float("nan")
    return n, fmean(pnls), 1.96 * stdev(pnls) / math.sqrt(n)


def chronological_thirds(rows):
    """Split (timestamp, value) rows into three equal-count parts in time order."""
    rows = sorted(rows, key=lambda r: r[0])
    n = len(rows)
    return [rows[: n // 3], rows[n // 3: 2 * n // 3], rows[2 * n // 3:]]


def third_means(rows):
    """Mean result of each chronological third (nan when a third is empty)."""
    out = []
    for part in chronological_thirds(rows):
        out.append(fmean([v for _, v in part]) if part else float("nan"))
    return out


def verdict(mean, half_width, thirds):
    """EDGE needs the whole 95% interval above zero and every third positive."""
    if math.isnan(half_width):
        return "too few"
    if mean + half_width < 0:
        return "LOSES"
    if mean - half_width <= 0:
        return "no edge"
    if all(t > 0 for t in thirds):
        return "EDGE"
    return "unstable"


def brier(pairs):
    """Mean squared error of (probability, outcome 0/1) pairs."""
    return fmean([(p - y) ** 2 for p, y in pairs]) if pairs else float("nan")
