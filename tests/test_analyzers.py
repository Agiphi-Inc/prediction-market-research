"""Unit tests for pmresearch.lip_did (#329,247) and pmresearch.cross_venue_analysis (#334,051)."""
import json
import os
import random
import sqlite3
import tempfile
import unittest

from pmresearch import cross_venue_analysis as cva
from pmresearch import lip_did
from pmresearch import recorder


class LipDidTests(unittest.TestCase):
    def test_synthetic_did_recovers_spread_widening(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "lip.db")
            panel_path = os.path.join(tmp, "panel.json")
            with open(panel_path, "w", encoding="utf-8") as f:
                json.dump({
                    "treated": [{"series": "T1"}, {"series": "T2"}],
                    "controls": [
                        {"series": "C1", "matched_to": "T1"},
                        {"series": "C2", "matched_to": "T2"},
                    ],
                }, f)

            conn = sqlite3.connect(db_path)
            conn.executescript("""
                CREATE TABLE markets (ticker TEXT PRIMARY KEY, series_ticker TEXT);
                CREATE TABLE snapshots (ticker TEXT, ts REAL, ts_end REAL, n_polls INTEGER, yes TEXT, no TEXT);
                CREATE TABLE trades (trade_id TEXT PRIMARY KEY, ticker TEXT, ts REAL, count REAL);
            """)
            for s in ("T1", "T2", "C1", "C2"):
                conn.execute("INSERT INTO markets VALUES (?, ?)", (f"{s}-M1", s))

            # Pre-period (Dec 29-31, 2026): all series have 2c spread (yes=0.49, no=0.49 -> ask=0.51)
            # Post-period (Jan 1-3, 2027): treated widens to 6c (yes=0.47, no=0.47 -> ask=0.53); control stays 2c
            base_pre = lip_did.EVENT_TS - 3 * 86400
            for day in range(6):
                ts = base_pre + day * 86400 + 3600
                is_post = ts >= lip_did.EVENT_TS
                for s in ("T1", "T2", "C1", "C2"):
                    if is_post and s.startswith("T"):
                        yes_j, no_j = '[[0.47, 500]]', '[[0.47, 500]]'
                    else:
                        yes_j, no_j = '[[0.49, 1000]]', '[[0.49, 1000]]'
                    conn.execute("INSERT INTO snapshots VALUES (?,?,?,?,?,?)",
                                 (f"{s}-M1", ts, ts + 60, 10, yes_j, no_j))
            conn.commit()
            conn.close()

            res = lip_did.analyze(db_path, panel_path)
            self.assertEqual(res["pre_days"], 3)
            self.assertEqual(res["post_days"], 3)
            self.assertAlmostEqual(res["did_matched_pairs"]["spread_c"]["mean"], 4.0, places=3)
            self.assertAlmostEqual(res["did_matched_pairs"]["depth_2c"]["mean"], -1000.0, places=1)


class CrossVenueAnalysisTests(unittest.TestCase):
    def test_murphy_brier_identity(self):
        # Brier = Reliability - Resolution + Uncertainty
        preds = [(0.15, 0), (0.15, 0), (0.15, 1), (0.85, 1), (0.85, 1), (0.85, 0)]
        m = cva.murphy_brier(preds)
        self.assertAlmostEqual(m["brier"], m["reliability"] - m["resolution"] + m["uncertainty"], places=5)

    def test_vecm_identifies_dominant_leader(self):
        # Polymarket follows random walk; Kalshi adjusts slowly toward Polymarket -> Polymarket leads
        rng = random.Random(42)
        paths = []
        for _ in range(10):
            mp, mk = 0.50, 0.50
            path = [(mk, mp)]
            for _ in range(80):
                mp_prev = mp
                mp = min(0.95, max(0.05, mp + rng.gauss(0.0, 0.01)))
                mk = mk - 0.6 * (mk - mp_prev) + rng.gauss(0.0, 0.001)
                path.append((mk, mp))
            paths.append(path)
        res = cva.vecm_price_discovery(paths)
        self.assertIsNotNone(res["hasbrouck_is_polymarket"])
        self.assertGreater(res["hasbrouck_is_polymarket"]["mid"], 0.70)
        self.assertGreater(res["gg_share_polymarket"], 0.70)

    def test_replay_touch_vs_through_and_exclusions(self):
        # Resting bid at 0.50: ask touches 0.50 (optimistic fills & wins +50c), never trades below 0.50 (pessimistic no fill)
        snaps = [
            (0.0, 0.51, 0.52, 0.515),
            (5.0, 0.49, 0.50, 0.495),
            (20.0, 0.55, 0.56, 0.555),
            (65.0, 0.60, 0.61, 0.605),
        ]
        recs = {r["p0"]: r for r in cva.replay_pessimistic_vs_optimistic(snaps, outcome_yes=1, grid=(0.50,))}
        self.assertTrue(recs[0.50]["opt_filled"])
        self.assertFalse(recs[0.50]["pess_filled"])
        self.assertEqual(recs[0.50]["opt_pnl_c"], 50.0)
        self.assertEqual(recs[0.50]["pess_pnl_c"], 0.0)
        self.assertAlmostEqual(recs[0.50]["opt_markout_15s_c"], 5.5, places=3)

        # End-to-end DB exclusion rules test
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "cv.db")
            conn = sqlite3.connect(db_path)
            conn.executescript(recorder.SCHEMA)
            conn.execute("INSERT INTO contracts VALUES ('kalshi','K1','BTC15M','KXBTC15M','t',0,900,95000,95100,'yes',950,0)")
            conn.execute("INSERT INTO contracts VALUES ('polymarket','P1','BTC15M','btc-up-or-down-15m','t',0,900,NULL,NULL,'yes',950,0)")
            # Valid synchronized pair
            conn.execute("INSERT INTO l2_snapshots (tick_ts,pair_key,venue,ticker,close_ts,fetched_ts,clock_skew_s,trading_active,http_status,yes_bid,yes_ask,mid,spread,depth_2c_bid,depth_2c_ask) VALUES (100,'BTC15M','kalshi','K1',900,100,0.01,1,200,0.48,0.50,0.49,0.02,100,100)")
            conn.execute("INSERT INTO l2_snapshots (tick_ts,pair_key,venue,ticker,close_ts,fetched_ts,clock_skew_s,trading_active,http_status,yes_bid,yes_ask,mid,spread,depth_2c_bid,depth_2c_ask) VALUES (100,'BTC15M','polymarket','P1',900,100,0.01,1,200,0.50,0.52,0.51,0.02,100,100)")
            # Excluded: clock_skew > 2.0s
            conn.execute("INSERT INTO l2_snapshots (tick_ts,pair_key,venue,ticker,close_ts,fetched_ts,clock_skew_s,trading_active,http_status,yes_bid,yes_ask,mid,spread,depth_2c_bid,depth_2c_ask) VALUES (105,'BTC15M','kalshi','K1',900,105,3.5,1,200,0.48,0.50,0.49,0.02,100,100)")
            conn.commit()
            conn.close()

            res = cva.analyze(db_path, pair_key="BTC15M")
            self.assertEqual(res["matched_pair_snapshots"], 1)
            self.assertEqual(res["exclusions"]["clock_skew_gt_2s"], 1)
            self.assertAlmostEqual(res["h1_basis_and_liquidity"]["mean_abs_basis_c"], 2.0, places=3)


if __name__ == "__main__":
    unittest.main()
