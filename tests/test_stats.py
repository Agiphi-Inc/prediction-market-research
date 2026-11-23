import math
import unittest

from pmresearch.stats import (brier, chronological_thirds, summarize, taker_fee,
                              third_means, trade_pnl, verdict)


class FeeTests(unittest.TestCase):
    def test_fee_formula(self):
        self.assertAlmostEqual(taker_fee(0.5), 0.0175)
        self.assertAlmostEqual(taker_fee(0.72), 0.07 * 0.72 * 0.28)

    def test_fee_is_zero_at_the_edges(self):
        self.assertEqual(taker_fee(0.0), 0.0)
        self.assertEqual(taker_fee(1.0), 0.0)

    def test_pnl_held_to_settlement(self):
        self.assertAlmostEqual(trade_pnl(True, 0.70, 0.01), 0.29)
        self.assertAlmostEqual(trade_pnl(False, 0.70, 0.01), -0.71)


class SummaryTests(unittest.TestCase):
    def test_mean_and_interval(self):
        n, mean, hw = summarize([1.0, -1.0, 1.0, -1.0])
        self.assertEqual(n, 4)
        self.assertAlmostEqual(mean, 0.0)
        self.assertAlmostEqual(hw, 1.96 * math.sqrt(4 / 3) / 2)

    def test_empty_and_single(self):
        self.assertEqual(summarize([])[0], 0)
        self.assertTrue(math.isnan(summarize([0.3])[2]))

    def test_thirds_are_chronological_and_equal(self):
        rows = [(t, float(t)) for t in (9, 3, 1, 7, 5, 2, 8, 4, 6)]
        parts = chronological_thirds(rows)
        self.assertEqual([[r[0] for r in p] for p in parts], [[1, 2, 3], [4, 5, 6], [7, 8, 9]])
        self.assertEqual(third_means(rows), [2.0, 5.0, 8.0])


class VerdictTests(unittest.TestCase):
    def test_edge_needs_interval_and_all_thirds(self):
        self.assertEqual(verdict(0.02, 0.01, [0.01, 0.02, 0.03]), "EDGE")
        self.assertEqual(verdict(0.02, 0.01, [0.01, -0.01, 0.03]), "unstable")

    def test_interval_crossing_zero_is_no_edge(self):
        self.assertEqual(verdict(0.01, 0.02, [0.1, 0.1, 0.1]), "no edge")

    def test_interval_below_zero_loses(self):
        self.assertEqual(verdict(-0.0115, 0.0110, [-0.01, -0.01, -0.02]), "LOSES")


class BrierTests(unittest.TestCase):
    def test_brier(self):
        self.assertAlmostEqual(brier([(0.7, 1.0), (0.7, 0.0)]), (0.09 + 0.49) / 2)


if __name__ == "__main__":
    unittest.main()
