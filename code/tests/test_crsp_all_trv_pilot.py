import unittest

import pandas as pd

from crsp_all_trv_pilot import SYMBOLS, matched_prices


class CrspPilotTests(unittest.TestCase):
    def setUp(self):
        self.dates = pd.bdate_range("2024-01-02", periods=4)
        # A two-for-one split has zero total return; the next day has an
        # unchanged raw close but a dividend-inclusive return of 2%.
        self.remote = pd.DataFrame(
            [
                (date, symbol, close, ret, "TR", 10_000)
                for symbol in SYMBOLS
                for date, close, ret in zip(
                    self.dates, [100.0, 50.0, 50.0, 55.0], [None, 0.0, 0.02, 0.10]
                )
            ],
            columns=["date", "symbol", "actual_close", "total_return", "close_flag", "volume"],
        )
        self.local = self.remote.rename(columns={"actual_close": "close"})[
            ["date", "symbol", "close", "volume"]
        ]
        self.local = self.local[
            ~((self.local.symbol == "ALL") & self.local.date.eq(self.dates[2]))
        ]

    def match(self, remote):
        return matched_prices(self.local, remote, self.dates[0], self.dates[-1], 3)

    def test_compounds_before_date_matching_and_preserves_actual_close(self):
        local, crsp, checks = self.match(self.remote)
        self.assertTrue(local[["date", "symbol"]].reset_index(drop=True).equals(
            crsp[["date", "symbol"]].reset_index(drop=True)
        ))
        self.assertEqual(checks["missing_on_union_of_observed_sessions"]["local"]["ALL"], 1)
        self.assertEqual(checks["common_sessions"], 3)
        allstate = crsp[crsp.symbol == "ALL"]
        self.assertEqual(allstate.actual_close.tolist(), [100.0, 50.0, 55.0])
        self.assertAlmostEqual(allstate.close.iloc[0], 50.0 / 1.02)
        self.assertAlmostEqual(allstate.close.iloc[0], allstate.close.iloc[1])
        self.assertAlmostEqual(allstate.close.iloc[-1], 55.0)

    def test_rejects_duplicates_and_known_crsp_gaps(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.match(pd.concat([self.remote, self.remote.iloc[[0]]]))
        with self.assertRaisesRegex(ValueError, "missing observations"):
            self.match(self.remote.drop(index=1))
        missing_return = self.remote.copy()
        missing_return.loc[1, "total_return"] = None
        with self.assertRaisesRegex(ValueError, "invalid total returns"):
            self.match(missing_return)


if __name__ == "__main__":
    unittest.main()
