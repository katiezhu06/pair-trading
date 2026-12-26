from __future__ import annotations

import unittest
import numpy as np
from pathlib import Path
import tempfile

from pairs_scanner.backtest import walk_forward_backtest
from pairs_scanner.config import ScannerConfig
from pairs_scanner.demo import make_demo_data
from pairs_scanner.scanner import scan_pairs
from pairs_scanner.report import write_reports
from pairs_scanner.statistics import adf_statistic, benjamini_hochberg, cointegration_test, half_life


class StatisticsTests(unittest.TestCase):
    def test_adf_separates_stationary_from_random_walk(self):
        rng = np.random.default_rng(9)
        stationary = np.zeros(1200)
        for i in range(1, len(stationary)):
            stationary[i] = 0.8 * stationary[i - 1] + rng.normal()
        random_walk = np.cumsum(rng.normal(size=1200))
        self.assertLess(adf_statistic(stationary), -3.34)
        self.assertGreater(adf_statistic(random_walk), -3.34)
        self.assertTrue(2 < half_life(stationary) < 10)

    def test_bh_is_monotone_in_pvalue_order(self):
        p = np.array([0.04, 0.001, 0.02, 0.20])
        q = benjamini_hochberg(p)
        ordered = q[np.argsort(p)]
        self.assertTrue(np.all(np.diff(ordered) >= -1e-12))
        self.assertTrue(np.all(q >= p))

    def test_exact_mackinnon_cointegration(self):
        rng = np.random.default_rng(33)
        x = np.cumsum(rng.normal(size=1000))
        y = 1.2 * x + rng.normal(scale=0.5, size=1000)
        stat, pvalue, critical = cointegration_test(y, x, require_exact=True)
        self.assertLess(stat, critical)
        self.assertLess(pvalue, 0.01)


class ScannerTests(unittest.TestCase):
    def test_report_and_backtest_score_the_same_close(self):
        cfg = ScannerConfig(min_history_days=253, formation_days=200, validation_days=1)
        prices, universe = make_demo_data(days=274)
        symbols = ["ALFA", "BETA"]
        prices = prices[prices.symbol.isin(symbols)].copy()
        closes = prices.pivot(index="date", columns="symbol", values="close")[symbols]

        # Set the close just past the entry threshold using an independent
        # prior-window fit. Including this close in the fit changes the signal.
        t = len(closes) - 2
        y, x = np.log(closes.to_numpy()).T
        prior = slice(t - cfg.regression_lookback, t)
        design = np.column_stack((np.ones(cfg.regression_lookback), x[prior]))
        intercept, hedge = np.linalg.lstsq(design, y[prior], rcond=None)[0]
        residuals = (y[prior] - design @ [intercept, hedge])[-cfg.zscore_lookback :]
        expected_z = cfg.entry_z + 0.01
        y[t] = intercept + hedge * x[t] + residuals.mean() + expected_z * residuals.std(ddof=1)
        prices.loc[(prices.symbol == "ALFA") & (prices.date == closes.index[t]), "close"] = np.exp(y[t])

        ranked, _ = scan_pairs(prices[prices.date <= closes.index[t]], universe.loc[symbols], cfg)
        backtest = walk_forward_backtest(y[: t + 1], x[: t + 1], cfg)
        self.assertAlmostEqual(backtest.zscores[-1], expected_z)
        self.assertAlmostEqual(ranked.iloc[0].current_zscore, backtest.zscores[-1])
        self.assertEqual(ranked.iloc[0].setup, "SHORT_FIRST_LONG_SECOND")
        self.assertEqual(backtest.entry_directions[-1], -1)
        self.assertAlmostEqual(ranked.iloc[0].oos_total_return, -cfg.one_way_cost_bps / 10_000)

    def test_first_signal_does_not_earn_the_move_into_its_close(self):
        cfg = ScannerConfig()
        t = cfg.regression_lookback
        rng = np.random.default_rng(42)
        x = 4.5 + rng.normal(0, 0.01, t + 2).cumsum()
        y = 0.2 + x + rng.normal(0, 0.01, t + 2)
        y[t] = x[t] + 0.23
        y[t + 1] = x[t + 1] + 0.2

        backtest = walk_forward_backtest(y, x, cfg)
        self.assertTrue(np.isnan(backtest.zscores[t - 1]))
        self.assertEqual(backtest.positions[t], -1)
        self.assertAlmostEqual(backtest.daily_returns[t], -cfg.one_way_cost_bps / 10_000)
        self.assertGreater(backtest.daily_returns[t + 1], 0)

    def test_demo_finds_known_cointegrated_pair(self):
        prices, universe = make_demo_data()
        cfg = ScannerConfig(min_avg_dollar_volume=1_000_000, top_n=20)
        ranked, diagnostics = scan_pairs(prices, universe, cfg)
        pairs = {frozenset((r.first_symbol, r.second_symbol)) for r in ranked.itertuples()}
        self.assertIn(frozenset(("ALFA", "BETA")), pairs)
        self.assertEqual(set(diagnostics.index), set(universe.index))
        target = ranked[
            ranked.apply(lambda r: {r.first_symbol, r.second_symbol} == {"ALFA", "BETA"}, axis=1)
        ].iloc[0]
        self.assertLess(target.adf_stat, -3.34)
        self.assertTrue(np.isfinite(target.score))
        self.assertIn("qualified_setup", ranked.columns)

        with tempfile.TemporaryDirectory() as directory:
            paths = write_reports(ranked, diagnostics, directory, cfg, "synthetic")
            self.assertTrue(all(Path(path).is_file() for path in paths.values()))
            self.assertIn("Daily pairs scanner", Path(paths["html"]).read_text())


if __name__ == "__main__":
    unittest.main()
