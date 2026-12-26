"""Synchronized cross-venue Level-2 order-book & settlement recorder.

Records matched short-dated binary event contracts across Kalshi (CFTC DCM) and
Polymarket (public CLOB) into SQLite using Python's standard library only.

    # Local 3-tick smoke test (dry verification before pre-registration):
    python -m pmresearch.recorder data/smoke.db --interval 5 --max-ticks 3

    # Pre-registered 30-day forward window (AsPredicted #334,051, Dec 26, 2026):
    python -m pmresearch.recorder data/wp02_l2.db \
        --interval 5 \
        --start-utc 2027-01-01T00:00:00Z \
        --end-utc 2027-01-31T00:00:00Z

    # Generate SHA-256 checksum & data-audit manifest for Zenodo archival:
    python -m pmresearch.recorder data/wp02_l2.db --manifest

Public, unauthenticated, read-only endpoints only:
- Kalshi REST: https://api.elections.kalshi.com/trade-api/v2
- Polymarket Gamma + CLOB: https://gamma-api.polymarket.com, https://clob.polymarket.com
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import signal
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"
POLY_GAMMA_BASE = "https://gamma-api.polymarket.com"
POLY_CLOB_BASE = "https://clob.polymarket.com"
HEADERS = {"User-Agent": "agiphi-pmresearch-recorder/0.2"}

DEFAULT_PAIRS = (
    ("BTC15M", "KXBTC15M", "btc-up-or-down-15m"),
    ("ETH15M", "KXETH15M", "eth-up-or-down-15m"),
)

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_ts REAL NOT NULL,
    interval_s REAL NOT NULL,
    start_utc TEXT,
    end_utc TEXT,
    pairs_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS contracts (
    venue TEXT NOT NULL,
    ticker TEXT NOT NULL,
    pair_key TEXT NOT NULL,
    series TEXT NOT NULL,
    title TEXT,
    open_ts INTEGER,
    close_ts INTEGER,
    strike REAL,
    expiration_value REAL,
    result TEXT,
    settled_ts REAL,
    first_seen_ts REAL NOT NULL,
    PRIMARY KEY (venue, ticker)
);

CREATE TABLE IF NOT EXISTS l2_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tick_ts REAL NOT NULL,
    pair_key TEXT NOT NULL,
    venue TEXT NOT NULL,
    ticker TEXT,
    close_ts INTEGER,
    fetched_ts REAL NOT NULL,
    clock_skew_s REAL,
    trading_active INTEGER,
    http_status INTEGER,
    error TEXT,
    yes_bid REAL,
    yes_ask REAL,
    yes_bid_size REAL,
    yes_ask_size REAL,
    mid REAL,
    spread REAL,
    depth_2c_bid REAL,
    depth_2c_ask REAL,
    bids_top5_json TEXT,
    asks_top5_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_l2_tick_pair ON l2_snapshots (tick_ts, pair_key, venue);
CREATE INDEX IF NOT EXISTS idx_l2_ticker ON l2_snapshots (venue, ticker);
CREATE INDEX IF NOT EXISTS idx_contracts_unsettled ON contracts (result, close_ts);
"""


def parse_iso_ts(value) -> int | None:
    if not value:
        return None
    try:
        return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
    except (TypeError, ValueError):
        return None


def parse_json_list(value) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else []
        except (TypeError, ValueError):
            return []
    return []


def _num(x) -> float | None:
    try:
        return None if x in (None, "") else float(x)
    except (TypeError, ValueError):
        return None


def http_get_json(url: str, timeout: float = 8.0) -> tuple[int, object]:
    """Perform a single unauthenticated GET and return (status_code, parsed_json)."""
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, {"error": str(exc)}
    except Exception as exc:
        return 0, {"error": str(exc)}


def summarize_l2(bids: list[tuple[float, float]], asks: list[tuple[float, float]]) -> dict:
    """Summarize normalized YES-side bids (desc) and asks (asc) into L2 metrics."""
    clean_bids = sorted(
        [(round(p, 4), round(s, 4)) for p, s in bids if 0.0 < p < 1.0 and s > 0],
        key=lambda x: x[0],
        reverse=True,
    )
    clean_asks = sorted(
        [(round(p, 4), round(s, 4)) for p, s in asks if 0.0 < p < 1.0 and s > 0],
        key=lambda x: x[0],
    )
    yes_bid, yes_bid_size = clean_bids[0] if clean_bids else (None, None)
    yes_ask, yes_ask_size = clean_asks[0] if clean_asks else (None, None)
    if yes_bid is not None and yes_ask is not None and yes_ask >= yes_bid:
        mid = round((yes_bid + yes_ask) / 2.0, 5)
        spread = round(yes_ask - yes_bid, 5)
        depth_2c_bid = round(sum(s for p, s in clean_bids if p >= mid - 0.020001), 4)
        depth_2c_ask = round(sum(s for p, s in clean_asks if p <= mid + 0.020001), 4)
    else:
        mid = None
        spread = None
        depth_2c_bid = None
        depth_2c_ask = None
    return {
        "yes_bid": yes_bid,
        "yes_ask": yes_ask,
        "yes_bid_size": yes_bid_size,
        "yes_ask_size": yes_ask_size,
        "mid": mid,
        "spread": spread,
        "depth_2c_bid": depth_2c_bid,
        "depth_2c_ask": depth_2c_ask,
        "bids_top5": clean_bids[:5],
        "asks_top5": clean_asks[:5],
    }


def parse_kalshi_book(payload: dict) -> dict:
    """Convert Kalshi `orderbook_fp` (yes_dollars bids + no_dollars bids) to YES-side L2."""
    ob = payload.get("orderbook_fp") if isinstance(payload, dict) else None
    if ob is None and isinstance(payload, dict):
        ob = payload
    if not isinstance(ob, dict):
        return summarize_l2([], [])
    bids: list[tuple[float, float]] = []
    for lvl in ob.get("yes_dollars") or []:
        try:
            bids.append((float(lvl[0]), float(lvl[1])))
        except (TypeError, ValueError, IndexError):
            continue
    # Complementarity: a NO bid at q is a YES ask at (1 - q) for the same contract size.
    asks: list[tuple[float, float]] = []
    for lvl in ob.get("no_dollars") or []:
        try:
            asks.append((round(1.0 - float(lvl[0]), 4), float(lvl[1])))
        except (TypeError, ValueError, IndexError):
            continue
    return summarize_l2(bids, asks)


def parse_polymarket_book(payload: dict) -> dict:
    """Convert Polymarket CLOB `/book` payload to YES-side L2 summary."""
    if not isinstance(payload, dict):
        return summarize_l2([], [])

    def _levels(raw_levels):
        out = []
        for lvl in raw_levels or []:
            try:
                if isinstance(lvl, dict):
                    out.append((float(lvl.get("price")), float(lvl.get("size"))))
                else:
                    out.append((float(lvl[0]), float(lvl[1])))
            except (TypeError, ValueError, IndexError):
                continue
        return out

    return summarize_l2(_levels(payload.get("bids")), _levels(payload.get("asks")))


def polymarket_binary_tokens(raw_market: dict) -> tuple[str, str] | None:
    tokens = parse_json_list(raw_market.get("clobTokenIds"))
    if len(tokens) != 2:
        return None
    outcomes = [str(o).strip().lower() for o in parse_json_list(raw_market.get("outcomes"))]
    t0, t1 = str(tokens[0]).strip(), str(tokens[1]).strip()
    if not t0 or not t1:
        return None
    if len(outcomes) == 2 and outcomes[0] == "no" and outcomes[1] == "yes":
        return (t1, t0)
    return (t0, t1)


def polymarket_settlement_result(raw_market: dict) -> str | None:
    if not isinstance(raw_market, dict) or not raw_market.get("closed"):
        return None
    prices = parse_json_list(raw_market.get("outcomePrices"))
    if len(prices) != 2:
        return None
    try:
        p0, p1 = float(prices[0]), float(prices[1])
    except (TypeError, ValueError):
        return None
    outcomes = [str(o).strip().lower() for o in parse_json_list(raw_market.get("outcomes"))]
    if len(outcomes) == 2 and outcomes[0] == "no" and outcomes[1] == "yes":
        p0, p1 = p1, p0
    if p0 >= 0.99 and p1 <= 0.01:
        return "yes"
    if p1 >= 0.99 and p0 <= 0.01:
        return "no"
    return None


class VenueClients:
    """Minimal stateless public REST fetchers for Kalshi and Polymarket."""

    def __init__(self, getter=http_get_json):
        self._get = getter
        self._poly_series_ids: dict[str, str] = {}
        self._poly_tokens: dict[str, str] = {}

    def kalshi_status(self) -> bool | None:
        status, data = self._get(f"{KALSHI_BASE}/exchange/status")
        if status != 200 or not isinstance(data, dict):
            return None
        return bool(data.get("trading_active"))

    def polymarket_status(self) -> bool | None:
        status, data = self._get(f"{POLY_CLOB_BASE}/ok")
        if status != 200:
            return None
        return data == "OK" or (isinstance(data, dict) and str(data.get("status", "")).upper() in ("OK", "TRUE"))

    def kalshi_current_market(self, series: str, now: float) -> dict | None:
        q = urllib.parse.urlencode({"series_ticker": series, "status": "open", "limit": 20})
        status, data = self._get(f"{KALSHI_BASE}/markets?{q}")
        if status != 200 or not isinstance(data, dict):
            return None
        candidates = []
        for m in data.get("markets") or []:
            close_ts = parse_iso_ts(m.get("close_time"))
            open_ts = parse_iso_ts(m.get("open_time"))
            if close_ts and close_ts > now and (open_ts is None or open_ts <= now):
                candidates.append({
                    "ticker": m["ticker"],
                    "title": m.get("title") or "",
                    "open_ts": open_ts,
                    "close_ts": close_ts,
                    "strike": _num(m.get("floor_strike")),
                })
        return min(candidates, key=lambda x: x["close_ts"]) if candidates else None

    def polymarket_current_market(self, series_slug: str, now: float) -> dict | None:
        series_id = self._poly_series_ids.get(series_slug)
        events = []
        if not series_id:
            q = urllib.parse.urlencode({"slug": series_slug})
            status, data = self._get(f"{POLY_GAMMA_BASE}/series?{q}")
            rows = [data] if isinstance(data, dict) else (data if isinstance(data, list) else [])
            if status == 200 and rows:
                series_id = str(rows[0].get("id") or "")
                if series_id:
                    self._poly_series_ids[series_slug] = series_id
                events = rows[0].get("events") or []
        if series_id and not any(isinstance(e, dict) and e.get("markets") for e in events):
            q = urllib.parse.urlencode({
                "series_id": series_id,
                "active": "true",
                "closed": "false",
                "limit": 20,
            })
            status, data = self._get(f"{POLY_GAMMA_BASE}/events?{q}")
            if status == 200 and isinstance(data, list):
                events = data
        candidates = []
        for ev in events or []:
            if not isinstance(ev, dict):
                continue
            for m in ev.get("markets") or []:
                if not isinstance(m, dict) or m.get("closed") or m.get("enableOrderBook") is False:
                    continue
                slug = str(m.get("slug") or "").strip().lower()
                tokens = polymarket_binary_tokens(m)
                close_ts = parse_iso_ts(m.get("endDate") or m.get("end_date_iso"))
                open_ts = parse_iso_ts(m.get("startDate") or m.get("start_date_iso") or m.get("createdAt"))
                if not slug or not tokens or not close_ts or close_ts <= now:
                    continue
                if open_ts is not None and open_ts > now:
                    continue
                self._poly_tokens[slug] = tokens[0]
                candidates.append({
                    "ticker": slug,
                    "title": m.get("question") or m.get("title") or slug,
                    "open_ts": open_ts,
                    "close_ts": close_ts,
                    "strike": None,
                    "yes_token_id": tokens[0],
                })
        return min(candidates, key=lambda x: x["close_ts"]) if candidates else None

    def fetch_kalshi_book(self, ticker: str) -> tuple[int, dict, float]:
        t0 = time.time()
        status, data = self._get(f"{KALSHI_BASE}/markets/{ticker}/orderbook")
        return status, (data if isinstance(data, dict) else {}), t0

    def fetch_polymarket_book(self, slug: str, yes_token_id: str | None = None) -> tuple[int, dict, float]:
        token = yes_token_id or self._poly_tokens.get(slug)
        t0 = time.time()
        if not token:
            return 0, {"error": "missing_yes_token"}, t0
        q = urllib.parse.urlencode({"token_id": token})
        status, data = self._get(f"{POLY_CLOB_BASE}/book?{q}")
        return status, (data if isinstance(data, dict) else {}), t0

    def fetch_settlement(self, venue: str, ticker: str) -> dict | None:
        if venue == "kalshi":
            status, data = self._get(f"{KALSHI_BASE}/markets/{ticker}")
            if status != 200 or not isinstance(data, dict):
                return None
            m = data.get("market") or {}
            res = m.get("result")
            if res in ("yes", "no"):
                return {
                    "result": res,
                    "strike": _num(m.get("floor_strike")),
                    "expiration_value": _num(m.get("expiration_value")),
                }
            return None
        if venue == "polymarket":
            status, data = self._get(f"{POLY_GAMMA_BASE}/markets/slug/{ticker}")
            if status != 200 or not isinstance(data, dict):
                return None
            res = polymarket_settlement_result(data)
            if res in ("yes", "no"):
                return {"result": res, "strike": None, "expiration_value": None}
            return None
        return None


class CrossVenueRecorder:
    """Records synchronized Kalshi + Polymarket L2 books and resolves settlements."""

    def __init__(self, db_path: str, pairs=DEFAULT_PAIRS, clients: VenueClients | None = None,
                 discovery_ttl: float = 20.0, status_ttl: float = 30.0):
        self.db_path = db_path
        self.pairs = list(pairs)
        self.clients = clients or VenueClients()
        self.discovery_ttl = discovery_ttl
        self.status_ttl = status_ttl
        self.conn = sqlite3.connect(db_path)
        self.conn.executescript(SCHEMA)
        self._active_cache: dict[tuple[str, str], tuple[float, dict | None]] = {}
        self._status_cache: dict[str, tuple[float, bool | None]] = {}
        self._last_settle_poll = 0.0

    def close(self):
        self.conn.close()

    def _venue_active(self, venue: str, now: float) -> bool | None:
        cached = self._status_cache.get(venue)
        if cached and now - cached[0] < self.status_ttl:
            return cached[1]
        active = self.clients.kalshi_status() if venue == "kalshi" else self.clients.polymarket_status()
        self._status_cache[venue] = (now, active)
        return active

    def _current_contract(self, pair_key: str, venue: str, series: str, now: float) -> dict | None:
        key = (venue, series)
        cached = self._active_cache.get(key)
        if cached and now - cached[0] < self.discovery_ttl and cached[1] and cached[1]["close_ts"] > now:
            return cached[1]
        market = (
            self.clients.kalshi_current_market(series, now)
            if venue == "kalshi"
            else self.clients.polymarket_current_market(series, now)
        )
        self._active_cache[key] = (now, market)
        if market:
            self.conn.execute(
                "INSERT OR IGNORE INTO contracts "
                "(venue, ticker, pair_key, series, title, open_ts, close_ts, strike, first_seen_ts) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (venue, market["ticker"], pair_key, series, market.get("title"),
                 market.get("open_ts"), market.get("close_ts"), market.get("strike"), now),
            )
        return market

    def record_tick(self, now: float | None = None) -> int:
        """Capture one synchronized cross-venue L2 tick across all configured pairs."""
        tick_ts = time.time() if now is None else now
        k_active = self._venue_active("kalshi", tick_ts)
        p_active = self._venue_active("polymarket", tick_ts)

        rows = []
        with ThreadPoolExecutor(max_workers=max(2, len(self.pairs) * 2)) as pool:
            futures = []
            for pair_key, k_series, p_series in self.pairs:
                k_mkt = self._current_contract(pair_key, "kalshi", k_series, tick_ts)
                p_mkt = self._current_contract(pair_key, "polymarket", p_series, tick_ts)
                k_fut = pool.submit(self.clients.fetch_kalshi_book, k_mkt["ticker"]) if k_mkt else None
                p_fut = (
                    pool.submit(self.clients.fetch_polymarket_book, p_mkt["ticker"], p_mkt.get("yes_token_id"))
                    if p_mkt
                    else None
                )
                futures.append((pair_key, k_mkt, p_mkt, k_fut, p_fut))

            for pair_key, k_mkt, p_mkt, k_fut, p_fut in futures:
                k_res = k_fut.result() if k_fut else (0, {"error": "no_open_market"}, tick_ts)
                p_res = p_fut.result() if p_fut else (0, {"error": "no_open_market"}, tick_ts)
                skew = round(abs(k_res[2] - p_res[2]), 4) if (k_fut and p_fut) else None

                for venue, mkt, res, active, parser in (
                    ("kalshi", k_mkt, k_res, k_active, parse_kalshi_book),
                    ("polymarket", p_mkt, p_res, p_active, parse_polymarket_book),
                ):
                    status, payload, fetched_ts = res
                    err = None if status == 200 else str(payload.get("error") or f"http_{status}")
                    summary = parser(payload) if status == 200 else summarize_l2([], [])
                    rows.append((
                        tick_ts, pair_key, venue,
                        mkt["ticker"] if mkt else None,
                        mkt["close_ts"] if mkt else None,
                        fetched_ts, skew,
                        None if active is None else int(bool(active)),
                        status, err,
                        summary["yes_bid"], summary["yes_ask"],
                        summary["yes_bid_size"], summary["yes_ask_size"],
                        summary["mid"], summary["spread"],
                        summary["depth_2c_bid"], summary["depth_2c_ask"],
                        json.dumps(summary["bids_top5"], separators=(",", ":")),
                        json.dumps(summary["asks_top5"], separators=(",", ":")),
                    ))

        self.conn.executemany(
            "INSERT INTO l2_snapshots ("
            "tick_ts, pair_key, venue, ticker, close_ts, fetched_ts, clock_skew_s, "
            "trading_active, http_status, error, yes_bid, yes_ask, yes_bid_size, yes_ask_size, "
            "mid, spread, depth_2c_bid, depth_2c_ask, bids_top5_json, asks_top5_json"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        self.conn.commit()
        return len(rows)

    def poll_settlements(self, now: float | None = None, min_age_s: float = 45.0, limit: int = 20) -> int:
        """Resolve closed contracts that do not yet have an official venue settlement."""
        ts = time.time() if now is None else now
        pending = self.conn.execute(
            "SELECT venue, ticker FROM contracts "
            "WHERE result IS NULL AND close_ts IS NOT NULL AND close_ts <= ? "
            "ORDER BY close_ts DESC LIMIT ?",
            (ts - min_age_s, limit),
        ).fetchall()
        updated = 0
        for venue, ticker in pending:
            info = self.clients.fetch_settlement(venue, ticker)
            if not info:
                continue
            self.conn.execute(
                "UPDATE contracts SET result = ?, "
                "strike = COALESCE(?, strike), expiration_value = COALESCE(?, expiration_value), "
                "settled_ts = ? WHERE venue = ? AND ticker = ?",
                (info["result"], info["strike"], info["expiration_value"], ts, venue, ticker),
            )
            updated += 1
        if updated:
            self.conn.commit()
        self._last_settle_poll = ts
        return updated


def build_manifest(db_path: str) -> dict:
    """Produce a reproducible SHA-256 checksum & data-audit manifest for Zenodo archival."""
    sha = hashlib.sha256()
    with open(db_path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            sha.update(chunk)
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    snap_count, min_ts, max_ts, ok_count = conn.execute(
        "SELECT COUNT(*), MIN(tick_ts), MAX(tick_ts), "
        "SUM(CASE WHEN http_status = 200 AND mid IS NOT NULL THEN 1 ELSE 0 END) "
        "FROM l2_snapshots"
    ).fetchone()
    by_venue = conn.execute(
        "SELECT venue, pair_key, COUNT(*), "
        "SUM(CASE WHEN http_status = 200 AND mid IS NOT NULL THEN 1 ELSE 0 END), "
        "AVG(clock_skew_s) FROM l2_snapshots GROUP BY venue, pair_key ORDER BY pair_key, venue"
    ).fetchall()
    contracts = conn.execute(
        "SELECT venue, pair_key, COUNT(*), SUM(CASE WHEN result IN ('yes','no') THEN 1 ELSE 0 END) "
        "FROM contracts GROUP BY venue, pair_key ORDER BY pair_key, venue"
    ).fetchall()
    conn.close()
    return {
        "db_path": db_path,
        "sha256": sha.hexdigest(),
        "snapshots_total": snap_count or 0,
        "snapshots_two_sided_ok": ok_count or 0,
        "first_tick_utc": datetime.fromtimestamp(min_ts, timezone.utc).isoformat() if min_ts else None,
        "last_tick_utc": datetime.fromtimestamp(max_ts, timezone.utc).isoformat() if max_ts else None,
        "snapshots_by_venue": [
            {"venue": v, "pair_key": p, "total": n, "two_sided_ok": ok, "avg_clock_skew_s": round(sk, 4) if sk is not None else None}
            for v, p, n, ok, sk in by_venue
        ],
        "contracts_by_venue": [
            {"venue": v, "pair_key": p, "total": n, "settled": s}
            for v, p, n, s in contracts
        ],
    }


def _parse_pairs(raw: str | None) -> list[tuple[str, str, str]]:
    if not raw:
        return list(DEFAULT_PAIRS)
    out = []
    for item in raw.split(","):
        parts = [p.strip() for p in item.split(":")]
        if len(parts) != 3 or not all(parts):
            raise ValueError(f"Invalid pair '{item}': expected PAIR_KEY:KALSHI_SERIES:POLY_SLUG")
        out.append((parts[0], parts[1], parts[2]))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("db", help="SQLite database path")
    ap.add_argument("--interval", type=float, default=5.0, help="Sampling cadence in seconds (default: 5.0)")
    ap.add_argument("--pairs", default=None, help="Comma-separated KEY:KALSHI_SERIES:POLY_SLUG pairs")
    ap.add_argument("--start-utc", default=None, help="Wait until ISO-8601 UTC start boundary before recording")
    ap.add_argument("--end-utc", default=None, help="Mechanical stopping boundary in ISO-8601 UTC")
    ap.add_argument("--max-ticks", type=int, default=None, help="Stop after N ticks (useful for smoke tests)")
    ap.add_argument("--manifest", action="store_true", help="Print JSON SHA-256 and data-audit manifest and exit")
    args = ap.parse_args(argv)

    if args.manifest:
        print(json.dumps(build_manifest(args.db), indent=2))
        return 0

    pairs = _parse_pairs(args.pairs)
    start_ts = parse_iso_ts(args.start_utc) if args.start_utc else None
    end_ts = parse_iso_ts(args.end_utc) if args.end_utc else None
    if args.start_utc and start_ts is None:
        ap.error(f"Invalid --start-utc timestamp: {args.start_utc}")
    if args.end_utc and end_ts is None:
        ap.error(f"Invalid --end-utc timestamp: {args.end_utc}")

    stop = {"flag": False}

    def _handle_signal(_sig, _frame):
        stop["flag"] = True

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    rec = CrossVenueRecorder(args.db, pairs=pairs)
    rec.conn.execute(
        "INSERT INTO runs (started_ts, interval_s, start_utc, end_utc, pairs_json) VALUES (?,?,?,?,?)",
        (time.time(), args.interval, args.start_utc, args.end_utc, json.dumps(pairs)),
    )
    rec.conn.commit()

    if start_ts is not None:
        while not stop["flag"] and time.time() < start_ts:
            wait = min(5.0, start_ts - time.time())
            if wait > 0:
                time.sleep(wait)

    ticks = 0
    try:
        while not stop["flag"]:
            now = time.time()
            if end_ts is not None and now >= end_ts:
                print(f"Reached pre-registered stopping boundary {args.end_utc}; flushing settlements...", flush=True)
                rec.poll_settlements(now=now, min_age_s=0.0, limit=100)
                break
            rec.record_tick(now=now)
            ticks += 1
            if ticks == 1 or ticks % 12 == 0:
                rec.poll_settlements(now=now)
            if ticks % 60 == 0 or (args.max_ticks and ticks >= args.max_ticks):
                print(f"recorded ticks={ticks} db={args.db}", flush=True)
            if args.max_ticks is not None and ticks >= args.max_ticks:
                break
            sleep_for = max(0.05, args.interval - (time.time() - now))
            time.sleep(sleep_for)
    finally:
        rec.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
