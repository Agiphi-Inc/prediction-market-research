"""Fill models for a resting (maker) bid, using 1-minute candle lows.

A bid at price B fills for sure only if the price later traded *through* it
(the low went below B): the pessimistic model. If the low only *touched* B, the
order may or may not have been filled, depending on queue position: the
optimistic model counts it. The truth lies between the two.
"""

EPS = 1e-9


def minute_fill(bid_low, bid):
    """'through', 'touch' or None for one minute."""
    if bid_low is None:
        return None
    if bid_low < bid - EPS:
        return "through"
    if bid_low <= bid + EPS:
        return "touch"
    return None


def fill_kind(bid_lows, bid):
    """Best fill seen over the minutes the bid rests ('through' beats 'touch')."""
    kinds = {minute_fill(low, bid) for low in bid_lows}
    if "through" in kinds:
        return "through"
    if "touch" in kinds:
        return "touch"
    return None
