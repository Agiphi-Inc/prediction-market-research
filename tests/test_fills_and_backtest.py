import unittest

from pmresearch.backtest import resting_trades, taker_trades
from pmresearch.fills import fill_kind, minute_fill
from pmresearch.rules import favourite, favourite_with_momentum


class FillModelTests(unittest.TestCase):
    def test_minute_fill(self):
        self.assertEqual(minute_fill(0.69, 0.70), "through")
        self.assertEqual(minute_fill(0.70, 0.70), "touch")
        self.assertIsNone(minute_fill(0.71, 0.70))
        self.assertIsNone(minute_fill(None, 0.70))

    def test_through_beats_touch(self):
        self.assertEqual(fill_kind([0.70, 0.68], 0.70), "through")
        self.assertEqual(fill_kind([0.71, 0.70], 0.70), "touch")
        self.assertIsNone(fill_kind([0.72, 0.71], 0.70))


def minute(m, yes_ask, yes_bid, spot, yes_bid_low=None, yes_ask_high=None):
    no_low = None if yes_ask_high is None else round(1 - yes_ask_high, 4)
    return {"m": m, "ts": 1000 + 60 * m, "t_left": 900 - 60 * m, "spot": spot,
            1: {"ask": yes_ask, "bid": yes_bid, "bid_low": yes_bid_low},
            -1: {"ask": round(1 - yes_bid, 4), "bid": round(1 - yes_ask, 4), "bid_low": no_low}}


def market(open_ts, yes, mins):
    return {"ticker": f"T{open_ts}", "open_ts": open_ts, "strike": 100.0, "yes": yes, "mins": mins}


class BacktestTests(unittest.TestCase):
    def setUp(self):
        mins = [None,
                minute(2, 0.60, 0.58, 100.0),
                minute(3, 0.72, 0.71, 101.0),                       # YES favourite enters the band, spot up
                minute(4, 0.73, 0.71, 101.5, yes_bid_low=0.70)]     # bid of 0.71 traded through
        self.won = market(0, True, mins + [None] * 10)
        self.lost = market(900, False, mins + [None] * 10)

    def test_taker_pays_ask_plus_fee(self):
        trades = taker_trades([self.won, self.lost], favourite, 0.70, 0.75)
        self.assertEqual(len(trades), 2)
        _, won, price, pnl = trades[0]
        self.assertTrue(won)
        self.assertAlmostEqual(price, 0.72)
        self.assertAlmostEqual(pnl, 1 - 0.72 - 0.07 * 0.72 * 0.28)

    def test_momentum_rule_agrees_with_spot(self):
        trades = taker_trades([self.won], favourite_with_momentum, 0.70, 0.75)
        self.assertEqual(len(trades), 1)

    def test_resting_bid_fill_models(self):
        pess, opt = resting_trades([self.won, self.lost], favourite, 0.70, 0.75, wait=1)
        self.assertEqual(len(pess), 2)
        self.assertEqual(len(opt), 2)
        self.assertAlmostEqual(pess[0][1], 1 - 0.71)     # zero maker fee by default
        self.assertAlmostEqual(pess[1][1], -0.71)

    def test_touch_only_counts_as_optimistic(self):
        self.won["mins"][3] = minute(4, 0.73, 0.72, 101.5, yes_bid_low=0.71)
        pess, opt = resting_trades([self.won], favourite, 0.70, 0.75, wait=1)
        self.assertEqual((len(pess), len(opt)), (0, 1))


if __name__ == "__main__":
    unittest.main()
