"""Turn a rule into trades: taker (buy at the ask) or resting bid (maker)."""
from .fills import fill_kind
from .rules import first_entry
from .stats import taker_fee, trade_pnl


def _won(market, side):
    return market["yes"] if side == 1 else not market["yes"]


def taker_trades(markets, rule, lo, hi, first_minute=2, last_minute=10):
    """[(open_ts, won, price, pnl)] buying the rule's side at the ask, held to settlement."""
    out = []
    for mk in markets:
        entry = first_entry(mk, rule, lo, hi, first_minute, last_minute)
        if entry is None:
            continue
        _, side, ask = entry
        won = _won(mk, side)
        out.append((mk["open_ts"], won, ask, trade_pnl(won, ask, taker_fee(ask))))
    return out


def _bid_lows(market, i, side, wait):
    lows = []
    for j in range(i + 1, min(len(market["mins"]), i + 1 + wait)):
        nxt = market["mins"][j]
        if nxt is not None:
            lows.append(nxt[side]["bid_low"])
    return lows


def resting_trades(markets, rule, lo, hi, wait=1, maker_fee_rate=0.0,
                   first_minute=2, last_minute=10):
    """Rest a bid at the side's current bid for `wait` minutes after the signal.

    Returns (pessimistic, optimistic) lists of (open_ts, pnl). Pessimistic counts
    only fills where the price traded through the bid; optimistic also counts touches.
    """
    pess, opt = [], []
    for mk in markets:
        entry = first_entry(mk, rule, lo, hi, first_minute, last_minute)
        if entry is None:
            continue
        i, side, _ = entry
        bid = mk["mins"][i][side]["bid"]
        if bid <= 0.0:
            continue
        kind = fill_kind(_bid_lows(mk, i, side, wait), bid)
        if kind is None:
            continue
        fee = maker_fee_rate * bid * (1.0 - bid)
        row = (mk["open_ts"], trade_pnl(_won(mk, side), bid, fee))
        opt.append(row)
        if kind == "through":
            pess.append(row)
    return pess, opt
