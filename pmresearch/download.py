"""Download public history for one prediction-market series into SQLite.

    python -m pmresearch.download data/kxbtc15m.db --days 60
    python -m pmresearch.download data/kxeth15m.db --days 60 --series KXETH15M --product ETH-USD

Public, unauthenticated, read-only endpoints only:
- Kalshi market data: every settled market in the series (strike, result) and its
  1-minute candlesticks (YES bid/ask open, high, low, close; last price; volume).
- Coinbase Exchange: 1-minute candles of the underlying for the same period.

Resumable: markets whose candles are already stored are skipped. Use one database per series.
"""
import argparse
import json
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

KALSHI = "https://external-api.kalshi.com/trade-api/v2"
COINBASE = "https://api.exchange.coinbase.com/products/{product}/candles"
HEADERS = {"User-Agent": "prediction-market-research"}
RETRY_CODES = (429, 500, 502, 503, 504)
CANDLE_CAP = 9000          # markets x window minutes per request stays under the API's limit

SCHEMA = """
CREATE TABLE IF NOT EXISTS markets (
    ticker TEXT PRIMARY KEY, open_ts INTEGER, close_ts INTEGER, strike REAL,
    expiration_value REAL, result TEXT, volume REAL, candles_done INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS candles (
    ticker TEXT, end_ts INTEGER,
    yes_bid_open REAL, yes_bid_high REAL, yes_bid_low REAL, yes_bid_close REAL,
    yes_ask_open REAL, yes_ask_high REAL, yes_ask_low REAL, yes_ask_close REAL,
    price_close REAL, volume REAL,
    PRIMARY KEY (ticker, end_ts)
);
CREATE TABLE IF NOT EXISTS spot (
    ts INTEGER PRIMARY KEY, open REAL, high REAL, low REAL, close REAL, volume REAL
);
"""


def get_json(url, tries=6):
    """GET with simple backoff on rate limits and server errors."""
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code not in RETRY_CODES or attempt == tries - 1:
                raise
        except urllib.error.URLError:
            if attempt == tries - 1:
                raise
        time.sleep(1.5 * (attempt + 1))
    return None


def to_ts(iso):
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


def num(x):
    try:
        return None if x in (None, "") else float(x)
    except (TypeError, ValueError):
        return None


def day(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M")


def market_row(m):
    if m.get("result") not in ("yes", "no") or m.get("floor_strike") is None:
        return None
    return (m["ticker"], to_ts(m["open_time"]), to_ts(m["close_time"]), num(m["floor_strike"]),
            num(m.get("expiration_value")), m["result"], num(m.get("volume_fp") or m.get("volume")))


def fetch_markets(conn, series, since_ts):
    cursor, added = None, 0
    while True:
        url = f"{KALSHI}/markets?series_ticker={series}&status=settled&limit=1000"
        data = get_json(url + (f"&cursor={cursor}" if cursor else ""))
        markets = data.get("markets", [])
        if not markets:
            break
        rows = [r for r in map(market_row, markets) if r]
        conn.executemany("INSERT OR IGNORE INTO markets (ticker, open_ts, close_ts, strike, "
                         "expiration_value, result, volume) VALUES (?,?,?,?,?,?,?)", rows)
        conn.commit()
        added += len(rows)
        oldest = min(to_ts(m["close_time"]) for m in markets)
        print(f"  markets: {added} listed, oldest {day(oldest)}", flush=True)
        cursor = data.get("cursor")
        if not cursor or oldest < since_ts:
            break


def candle_rows(ticker, candlesticks):
    rows = []
    for c in candlesticks or []:
        b, a, p = c.get("yes_bid") or {}, c.get("yes_ask") or {}, c.get("price") or {}
        rows.append((ticker, c["end_period_ts"],
                     num(b.get("open_dollars")), num(b.get("high_dollars")),
                     num(b.get("low_dollars")), num(b.get("close_dollars")),
                     num(a.get("open_dollars")), num(a.get("high_dollars")),
                     num(a.get("low_dollars")), num(a.get("close_dollars")),
                     num(p.get("close_dollars")), num(c.get("volume_fp"))))
    return rows


def chunk_markets(todo, batch=24):
    """Group consecutive markets so each request stays under the candle cap."""
    chunks, cur = [], []
    for row in todo:
        trial = cur + [row]
        minutes = (max(r[2] for r in trial) - min(r[1] for r in trial)) / 60.0
        if cur and (len(trial) > batch or len(trial) * minutes > CANDLE_CAP):
            chunks.append(cur)
            trial = [row]
        cur = trial
    return chunks + ([cur] if cur else [])


def store_chunk(conn, chunk, data):
    got = {m.get("market_ticker") or m.get("ticker"): m.get("candlesticks") for m in data.get("markets", [])}
    done = 0
    for ticker, _, _ in chunk:
        if ticker in got:
            conn.executemany("INSERT OR REPLACE INTO candles VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                             candle_rows(ticker, got[ticker]))
            conn.execute("UPDATE markets SET candles_done = 1 WHERE ticker = ?", (ticker,))
            done += 1
    conn.commit()
    return done


def fetch_candles(conn, since_ts):
    todo = conn.execute("SELECT ticker, open_ts, close_ts FROM markets WHERE candles_done = 0 "
                        "AND close_ts >= ? ORDER BY close_ts", (since_ts,)).fetchall()
    print(f"  candles: {len(todo)} markets to fetch", flush=True)
    done = 0
    for chunk in chunk_markets(todo):
        url = (f"{KALSHI}/markets/candlesticks?market_tickers={','.join(t for t, _, _ in chunk)}"
               f"&start_ts={min(o for _, o, _ in chunk)}&end_ts={max(c for _, _, c in chunk)}&period_interval=1")
        try:
            done += store_chunk(conn, chunk, get_json(url))
        except (urllib.error.URLError, ValueError) as e:
            print(f"  candles: batch failed ({e}); re-run to retry", flush=True)
        time.sleep(0.25)
    print(f"  candles: {done}/{len(todo)} fetched (re-run to retry any missing)", flush=True)


def fetch_spot(conn, product, since_ts, until_ts):
    """Coinbase 1-minute candles, 300 per request: [time, low, high, open, close, volume]."""
    base, start, n = COINBASE.format(product=product), since_ts - since_ts % 60, 0
    while start < until_ts:
        end = min(until_ts, start + 300 * 60)
        s, e = (datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") for t in (start, end))
        rows = get_json(f"{base}?granularity=60&start={s}&end={e}") or []
        conn.executemany("INSERT OR REPLACE INTO spot VALUES (?,?,?,?,?,?)",
                         [(int(r[0]), r[3], r[2], r[1], r[4], r[5]) for r in rows])
        conn.commit()
        n += len(rows)
        start = end
        time.sleep(0.15)
    print(f"  spot: {n} minutes fetched", flush=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("db")
    ap.add_argument("--days", type=float, default=60)
    ap.add_argument("--series", default="KXBTC15M", help="Kalshi series ticker, e.g. KXETH15M")
    ap.add_argument("--product", default="BTC-USD", help="Coinbase product for the underlying, e.g. ETH-USD")
    args = ap.parse_args(argv)
    conn = sqlite3.connect(args.db)
    conn.executescript(SCHEMA)
    now = int(time.time())
    since = now - int(args.days * 86400)
    fetch_markets(conn, args.series, since)
    fetch_spot(conn, args.product, since - 3600, now)
    fetch_candles(conn, since)
    n = conn.execute("SELECT COUNT(*) FROM markets WHERE candles_done = 1").fetchone()[0]
    print(f"Done: {n} markets with candles in {args.db}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
