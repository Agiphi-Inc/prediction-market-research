"""Entry rules. A rule returns the side to buy (1 = YES, -1 = NO) or None."""


def favourite(market, i):
    cur = market["mins"][i]
    return 1 if cur[1]["ask"] >= cur[-1]["ask"] else -1


def underdog(market, i):
    return -favourite(market, i)


def spot_move(market, i):
    """Change in the underlying spot price over the last minute, or None."""
    if i < 1 or market["mins"][i - 1] is None:
        return None
    return market["mins"][i]["spot"] - market["mins"][i - 1]["spot"]


def _momentum_side(market, i):
    move = spot_move(market, i)
    if not move:
        return None
    return 1 if move > 0 else -1


def favourite_with_momentum(market, i):
    side = _momentum_side(market, i)
    return side if side is not None and side == favourite(market, i) else None


def favourite_against_momentum(market, i):
    side = _momentum_side(market, i)
    if side is None:
        return None
    fav = favourite(market, i)
    return fav if side != fav else None


RULES = {
    "favourite": favourite,
    "underdog": underdog,
    "with-momentum": favourite_with_momentum,
    "against-momentum": favourite_against_momentum,
}


def first_entry(market, rule, lo, hi, first_minute=2, last_minute=10):
    """First minute in [first_minute, last_minute] where the rule's side has its ask in [lo, hi].

    Returns (index, side, ask) or None. One trade per market.
    """
    for i in range(first_minute - 1, last_minute):
        cur = market["mins"][i]
        if cur is None:
            continue
        side = rule(market, i)
        if side is not None and lo - 1e-9 <= cur[side]["ask"] <= hi + 1e-9:
            return i, side, cur[side]["ask"]
    return None
