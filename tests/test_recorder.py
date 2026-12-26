"""Unit tests for the synchronized cross-venue L2 order-book recorder."""
import json
import os
import sqlite3
import tempfile
import unittest

from pmresearch import recorder


class FakeGetter:
    """Deterministic stub HTTP responder for Kalshi + Polymarket public endpoints."""

    def __init__(self, settled=False):
        self.settled = settled

    def __call__(self, url: str, timeout: float = 8.0):
        if "/exchange/status" in url:
            return 200, {"trading_active": True}
        if url.endswith("/ok"):
            return 200, "OK"
        if "/markets?series_ticker=KXBTC15M" in url:
            return 200, {
                "markets": [{
                    "ticker": "KXBTC15M-27JAN010015-15",
                    "title": "BTC 15m up?",
                    "open_time": "2027-01-01T00:00:00Z",
                    "close_time": "2027-01-01T00:15:00Z",
                    "floor_strike": 95000.0,
                }]
            }
        if "/markets/KXBTC15M-27JAN010015-15/orderbook" in url:
            return 200, {
                "orderbook_fp": {
                    "yes_dollars": [["0.48", "120"], ["0.47", "250"], ["0.40", "500"]],
                    "no_dollars": [["0.50", "150"], ["0.49", "300"], ["0.40", "400"]],
                }
            }
        if "/markets/KXBTC15M-27JAN010015-15" in url:
            return 200, {
                "market": {
                    "ticker": "KXBTC15M-27JAN010015-15",
                    "floor_strike": 95000.0,
                    "expiration_value": 95120.5,
                    "result": "yes" if self.settled else "",
                }
            }
        if "/series?slug=btc-up-or-down-15m" in url:
            return 200, [{"id": "s1", "events": []}]
        if "/events?series_id=s1" in url:
            return 200, [{
                "markets": [{
                    "slug": "btc-updown-15m-1798761600",
                    "question": "Bitcoin Up or Down 15m",
                    "startDate": "2027-01-01T00:00:00Z",
                    "endDate": "2027-01-01T00:15:00Z",
                    "closed": False,
                    "enableOrderBook": True,
                    "outcomes": '["Yes", "No"]',
                    "clobTokenIds": '["tok_yes_1", "tok_no_1"]',
                }]
            }]
        if "/book?token_id=tok_yes_1" in url:
            return 200, {
                "bids": [{"price": "0.49", "size": "200"}, {"price": "0.48", "size": "400"}],
                "asks": [{"price": "0.51", "size": "180"}, {"price": "0.52", "size": "350"}],
            }
        if "/markets/slug/btc-updown-15m-1798761600" in url:
            return 200, {
                "slug": "btc-updown-15m-1798761600",
                "closed": self.settled,
                "outcomes": '["Yes", "No"]',
                "outcomePrices": '["1", "0"]' if self.settled else '["0.5", "0.5"]',
            }
        return 404, {"error": f"unhandled {url}"}


class RecorderTests(unittest.TestCase):
    def test_kalshi_book_complementarity_and_depth(self):
        summary = recorder.parse_kalshi_book({
            "orderbook_fp": {
                "yes_dollars": [["0.48", "120"], ["0.47", "250"], ["0.40", "500"]],
                "no_dollars": [["0.50", "150"], ["0.49", "300"], ["0.40", "400"]],
            }
        })
        self.assertEqual(summary["yes_bid"], 0.48)
        self.assertEqual(summary["yes_ask"], 0.50)
        self.assertEqual(summary["mid"], 0.49)
        self.assertEqual(summary["spread"], 0.02)
        # Mid is 0.49 -> +-0.02 band is [0.47, 0.51]: bids 0.48 (120) + 0.47 (250) = 370; asks 0.50 (150) + 0.51 (300) = 450
        self.assertEqual(summary["depth_2c_bid"], 370.0)
        self.assertEqual(summary["depth_2c_ask"], 450.0)

    def test_polymarket_unsorted_book(self):
        summary = recorder.parse_polymarket_book({
            "bids": [{"price": "0.45", "size": "50"}, {"price": "0.49", "size": "200"}],
            "asks": [{"price": "0.55", "size": "90"}, {"price": "0.51", "size": "180"}],
        })
        self.assertEqual(summary["yes_bid"], 0.49)
        self.assertEqual(summary["yes_ask"], 0.51)
        self.assertEqual(summary["mid"], 0.5)
        self.assertEqual(summary["spread"], 0.02)

    def test_record_tick_settlement_and_manifest(self):
        fake = FakeGetter(settled=False)
        clients = recorder.VenueClients(getter=fake)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "test_l2.db")
            rec = recorder.CrossVenueRecorder(
                db_path,
                pairs=[("BTC15M", "KXBTC15M", "btc-up-or-down-15m")],
                clients=clients,
            )
            t_mid = recorder.parse_iso_ts("2027-01-01T00:05:00Z")
            n = rec.record_tick(now=float(t_mid))
            self.assertEqual(n, 2)

            # Contracts should be discovered and unsettled before close
            updated_early = rec.poll_settlements(now=float(t_mid))
            self.assertEqual(updated_early, 0)

            # After close + settlement, both venues resolve to 'yes'
            fake.settled = True
            t_after = recorder.parse_iso_ts("2027-01-01T00:16:30Z")
            updated = rec.poll_settlements(now=float(t_after))
            self.assertEqual(updated, 2)
            rec.close()

            manifest = recorder.build_manifest(db_path)
            self.assertEqual(manifest["snapshots_total"], 2)
            self.assertEqual(manifest["snapshots_two_sided_ok"], 2)
            self.assertEqual(len(manifest["sha256"]), 64)
            settled_counts = {r["venue"]: r["settled"] for r in manifest["contracts_by_venue"]}
            self.assertEqual(settled_counts, {"kalshi": 1, "polymarket": 1})

            conn = sqlite3.connect(db_path)
            rows = conn.execute("SELECT venue, yes_bid, yes_ask, bids_top5_json FROM l2_snapshots ORDER BY venue").fetchall()
            conn.close()
            self.assertEqual(rows[0][0], "kalshi")
            self.assertEqual(rows[0][1], 0.48)
            self.assertEqual(rows[0][2], 0.50)
            self.assertEqual(json.loads(rows[0][3])[0], [0.48, 120.0])
            self.assertEqual(rows[1][0], "polymarket")
            self.assertEqual(rows[1][1], 0.49)
            self.assertEqual(rows[1][2], 0.51)


if __name__ == "__main__":
    unittest.main()
