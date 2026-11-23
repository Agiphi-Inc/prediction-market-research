"""Load a history database written by pmresearch.download into plain dicts.

Each market has 14 minute slots (minute m ends at open + 60*m). A slot is None
when its candle or spot price is missing. Prices are 1-minute candle closes;
the NO ask is 1 - YES bid and the NO bid is 1 - YES ask.
"""
import sqlite3
from collections import defaultdict

MARKET_SECONDS = 900


def _read(db_path):
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    spot = dict(conn.execute("SELECT ts, close FROM spot"))
    markets = conn.execute(
        "SELECT ticker, open_ts, close_ts, strike, result FROM markets "
        "WHERE candles_done = 1 ORDER BY close_ts").fetchall()
    candles = defaultdict(dict)
    rows = conn.execute("SELECT ticker, end_ts, yes_bid_close, yes_ask_close, "
                        "yes_bid_low, yes_ask_high FROM candles")
    for ticker, end_ts, yb, ya, yb_low, ya_high in rows:
        candles[ticker][end_ts] = (yb, ya, yb_low, ya_high)
    conn.close()
    return spot, markets, candles


def _valid(yes_bid, yes_ask):
    if yes_bid is None or yes_ask is None:
        return False
    return 0.0 < yes_ask <= 1.0 and 0.0 <= yes_bid < 1.0 and yes_ask >= yes_bid


def _side(ask, bid, bid_low):
    return {"ask": ask, "bid": bid, "bid_low": bid_low}


def _minute(m, ts, candle, spot_price):
    yb, ya, yb_low, ya_high = candle
    no_low = None if ya_high is None else round(1.0 - ya_high, 4)
    return {"m": m, "ts": ts, "t_left": MARKET_SECONDS - 60 * m, "spot": spot_price,
            1: _side(ya, yb, yb_low),
            -1: _side(round(1.0 - yb, 4), round(1.0 - ya, 4), no_low)}


def _minutes(open_ts, by_ts, spot):
    out = []
    for m in range(1, 15):
        ts = open_ts + 60 * m
        candle = by_ts.get(ts)
        spot_price = spot.get(ts - 60)       # the spot candle starting at ts-60 closes at ts
        if candle is None or spot_price is None or not _valid(candle[0], candle[1]):
            out.append(None)
        else:
            out.append(_minute(m, ts, candle, spot_price))
    return out


def load(db_path, min_minutes=10):
    """Return (markets, spot). Markets with fewer than min_minutes usable minutes are dropped."""
    spot, rows, candles = _read(db_path)
    markets = []
    for ticker, open_ts, close_ts, strike, result in rows:
        if close_ts - open_ts != MARKET_SECONDS or not strike:
            continue
        mins = _minutes(open_ts, candles[ticker], spot)
        if sum(x is not None for x in mins) >= min_minutes:
            markets.append({"ticker": ticker, "open_ts": open_ts, "strike": strike,
                            "yes": result == "yes", "mins": mins})
    return markets, spot
