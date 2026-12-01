"""Unit tests for the momentum rotation strategy."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.backtest import (  # noqa: E402
    _predict_next_first_trading_day,
    _signal_locked_for_next_entry,
    calculate_portfolio_return,
    compute_leaderboard,
    compute_next_position,
    compute_open_position,
)
from src import download_data  # noqa: E402
from src.config import BacktestConfig  # noqa: E402
from src.nyse_calendar import NYSEHolidayCalendar, month_end_session  # noqa: E402
from src.signals import (  # noqa: E402
    calculate_momentum_scores,
    calculate_monthly_returns,
    find_stale_tickers,
    get_first_trading_days,
    select_top_n,
)


def _make_daily_prices(start: str, end: str, tickers: list[str], seed: int = 1) -> pd.DataFrame:
    """Build a deterministic daily price panel for tests."""
    dates = pd.bdate_range(start, end)
    rng = np.random.default_rng(seed)
    data = {}
    for ticker in tickers:
        # Random walk in log space, starting at 100.
        steps = rng.normal(0, 0.01, size=len(dates))
        prices = 100 * np.exp(np.cumsum(steps))
        data[ticker] = prices
    return pd.DataFrame(data, index=dates)


class TestSignals(unittest.TestCase):
    def test_monthly_returns_shape(self):
        prices = _make_daily_prices("2020-01-01", "2020-12-31", ["AAA", "BBB"])
        returns = calculate_monthly_returns(prices)
        self.assertEqual(returns.shape[1], 2)
        # 12 month-ends in 2020; first is NaN because pct_change.
        self.assertEqual(len(returns), 12)
        self.assertTrue(returns.iloc[0].isna().all())

    def test_monthly_returns_value(self):
        # Construct a price series where month-end prices are exactly 1, 2, 3.
        idx = pd.DatetimeIndex(["2020-01-31", "2020-02-28", "2020-03-31"])
        prices = pd.DataFrame({"AAA": [1.0, 2.0, 3.0]}, index=idx)
        returns = calculate_monthly_returns(prices)
        self.assertAlmostEqual(returns.iloc[1, 0], 1.0)
        self.assertAlmostEqual(returns.iloc[2, 0], 0.5)

    def test_get_first_trading_days(self):
        prices = _make_daily_prices("2020-01-01", "2020-04-30", ["AAA"])
        first_days = get_first_trading_days(prices)
        self.assertEqual(len(first_days), 4)
        for d in first_days:
            self.assertEqual(d.month, d.month)  # sanity

    def test_select_top_n(self):
        scores = pd.Series({"A": 0.1, "B": 0.3, "C": 0.2, "D": 0.05})
        top = select_top_n(scores, n=2)
        self.assertEqual(top, ["B", "C"])

    def test_momentum_score_no_lookahead(self):
        """Ensure the rebalance date's own month is NOT used in the score."""
        # Build a deterministic monthly-return frame.
        idx = pd.date_range("2020-01-31", periods=10, freq="ME")
        monthly = pd.DataFrame(
            {"AAA": [0.01] * 6 + [0.10, 0.10, 0.10, 0.10]},
            index=idx,
        )
        # Rebalance on 2020-07-01: completed months are Jan-Jun (all 0.01).
        score = calculate_momentum_scores(
            monthly, pd.Timestamp("2020-07-01"), lookback_months=6
        )
        self.assertAlmostEqual(score["AAA"], 0.01, places=6)

    def test_momentum_score_insufficient_history(self):
        idx = pd.date_range("2020-01-31", periods=3, freq="ME")
        monthly = pd.DataFrame({"AAA": [0.01, 0.02, 0.03]}, index=idx)
        score = calculate_momentum_scores(
            monthly, pd.Timestamp("2020-04-01"), lookback_months=6
        )
        self.assertTrue(score.empty)

    def test_momentum_score_compound_method(self):
        idx = pd.date_range("2020-01-31", periods=6, freq="ME")
        monthly = pd.DataFrame({"AAA": [0.10] * 6}, index=idx)
        score = calculate_momentum_scores(
            monthly,
            pd.Timestamp("2020-07-01"),
            lookback_months=6,
            score_method="compound_6m_return",
        )
        self.assertAlmostEqual(score["AAA"], (1.10**6) - 1, places=6)


class TestPortfolio(unittest.TestCase):
    def test_calculate_portfolio_return_equal_weight(self):
        idx = pd.DatetimeIndex(["2020-01-02", "2020-02-03"])
        prices = pd.DataFrame(
            {
                "AAA": [100.0, 110.0],
                "BBB": [100.0, 120.0],
                "CCC": [100.0, 90.0],
            },
            index=idx,
        )
        ret, entries, exits, per_stock = calculate_portfolio_return(
            ["AAA", "BBB", "CCC"],
            prices,
            idx[0],
            idx[1],
        )
        # Equal-weight mean of +10%, +20%, -10% = +6.6667%.
        self.assertAlmostEqual(ret, (0.10 + 0.20 - 0.10) / 3, places=6)
        self.assertEqual(set(entries), {"AAA", "BBB", "CCC"})
        self.assertEqual(set(per_stock), {"AAA", "BBB", "CCC"})


class TestPredictNextFirstTradingDay(unittest.TestCase):
    """Edge cases for the next-entry predictor used by the dashboard's
    "Next Picks" preview."""

    def test_normal_weekday_first_of_month(self):
        # 2026-07-01 is a Wednesday, regular trading day.
        result = _predict_next_first_trading_day(pd.Timestamp("2026-06-01"), 1)
        self.assertEqual(result, pd.Timestamp("2026-07-01"))

    def test_first_of_month_on_saturday(self):
        # 2026-08-01 is a Saturday → first trading day = Mon 2026-08-03.
        result = _predict_next_first_trading_day(pd.Timestamp("2026-07-01"), 1)
        self.assertEqual(result, pd.Timestamp("2026-08-03"))

    def test_new_years_day_weekday_holiday(self):
        # 2026-01-01 is a Thursday — NYSE closed. First trading day = Fri Jan 2.
        result = _predict_next_first_trading_day(pd.Timestamp("2025-12-01"), 1)
        self.assertEqual(result, pd.Timestamp("2026-01-02"))

    def test_new_years_observed_when_jan1_is_sunday(self):
        # 2023-01-01 is a Sunday → NYSE observes the holiday on Mon Jan 2.
        # First trading day = Tue Jan 3.
        result = _predict_next_first_trading_day(pd.Timestamp("2022-12-01"), 1)
        self.assertEqual(result, pd.Timestamp("2023-01-03"))

    def test_labor_day_when_sep1_is_monday(self):
        # 2025-09-01 is the first Monday of September → Labor Day.
        # First trading day = Tue Sep 2.
        result = _predict_next_first_trading_day(pd.Timestamp("2025-08-01"), 1)
        self.assertEqual(result, pd.Timestamp("2025-09-02"))

    def test_period_two_months(self):
        # P=2: skips a month.
        result = _predict_next_first_trading_day(pd.Timestamp("2026-05-01"), 2)
        self.assertEqual(result, pd.Timestamp("2026-07-01"))

    def test_good_friday_at_month_end(self):
        # Good Friday 2018 was Fri Mar 30, so Thu Mar 29 was March's last
        # session and its close locks the Mon Apr 2 entry.
        self.assertEqual(
            _predict_next_first_trading_day(pd.Timestamp("2018-03-01"), 1),
            pd.Timestamp("2018-04-02"),
        )
        prices = _make_daily_prices("2017-01-01", "2018-03-29", ["AAA"])
        self.assertTrue(_signal_locked_for_next_entry(prices, pd.Timestamp("2018-04-02")))

    def test_calendar_holidays(self):
        holidays = NYSEHolidayCalendar().holidays("2026-01-01", "2027-12-31")
        for day in ["2026-01-01", "2026-04-03", "2026-06-19", "2026-07-03",
                    "2026-11-26", "2026-12-25", "2027-03-26", "2027-12-24"]:
            self.assertIn(pd.Timestamp(day), holidays, day)
        # New Year's Day on a Saturday is not observed on the prior Friday.
        self.assertNotIn(pd.Timestamp("2021-12-31"),
                         NYSEHolidayCalendar().holidays("2021-12-01", "2022-01-31"))


class TestSignalLockedCheck(unittest.TestCase):
    """The condition that decides whether to show the 'Next Picks' panel."""

    def _prices_ending(self, end: str) -> pd.DataFrame:
        return _make_daily_prices("2020-01-01", end, ["AAA"])

    def test_locked_when_data_ends_on_last_trading_day(self):
        prices = self._prices_ending("2026-05-29")  # Fri, last trading day of May
        self.assertTrue(
            _signal_locked_for_next_entry(prices, pd.Timestamp("2026-06-01"))
        )

    def test_not_locked_mid_month(self):
        prices = self._prices_ending("2026-05-15")  # mid-May
        self.assertFalse(
            _signal_locked_for_next_entry(prices, pd.Timestamp("2026-06-01"))
        )

    def test_not_locked_when_data_in_wrong_month(self):
        # Strategy B (P=2m): next_entry = 2026-07-01, prev month = June.
        # Data through May 29 → not in June → not locked.
        prices = self._prices_ending("2026-05-29")
        self.assertFalse(
            _signal_locked_for_next_entry(prices, pd.Timestamp("2026-07-01"))
        )

    def test_locked_when_data_through_june_for_strategy_b(self):
        prices = self._prices_ending("2026-06-30")  # Tue, last trading day of June 2026
        self.assertTrue(
            _signal_locked_for_next_entry(prices, pd.Timestamp("2026-07-01"))
        )

    def test_locked_when_month_starts_on_weekend(self):
        # 2026-08-01 is a Saturday, so the first trading day of August is
        # Mon 2026-08-03. Data through Fri 2026-07-31 (last trading day of
        # July) must lock the August signal.
        prices = self._prices_ending("2026-07-31")
        self.assertTrue(
            _signal_locked_for_next_entry(prices, pd.Timestamp("2026-08-03"))
        )

    def test_memorial_day_landing_on_31st(self):
        # 2027-05-31 is a Monday = Memorial Day, so Fri 2027-05-28 is the
        # last trading day of May and its close locks the June signal.
        prices = self._prices_ending("2027-05-28")
        self.assertTrue(
            _signal_locked_for_next_entry(prices, pd.Timestamp("2027-06-01"))
        )


    def test_not_locked_before_the_last_trading_day(self):
        # October 2026 ends on Fri Oct 30: data through Wed Oct 28 or
        # Thu Oct 29 is still missing the month's final close.
        for end in ["2026-10-28", "2026-10-29"]:
            self.assertFalse(
                _signal_locked_for_next_entry(self._prices_ending(end), pd.Timestamp("2026-11-02")),
                end,
            )
        self.assertTrue(
            _signal_locked_for_next_entry(self._prices_ending("2026-10-30"), pd.Timestamp("2026-11-02"))
        )

    def test_not_locked_once_entry_day_has_data(self):
        prices = self._prices_ending("2026-11-02")
        self.assertFalse(_signal_locked_for_next_entry(prices, pd.Timestamp("2026-11-02")))


class TestComputeNextPosition(unittest.TestCase):
    """End-to-end check that the Next Picks DataFrame populates correctly."""

    def _make_panel(self, end: str) -> pd.DataFrame:
        # Three tickers + benchmarks; deterministic random walks differ
        # enough across tickers that there's an unambiguous top-3 order.
        return _make_daily_prices(
            "2020-01-01", end, ["AAA", "BBB", "CCC", "DDD", "QQQ", "TQQQ"]
        )

    def _config(self, **overrides) -> BacktestConfig:
        defaults = dict(
            start_date="2020-01-01",
            end_date="2026-05-29",
            lookback_months=6,
            top_n=3,
            rebalance_period_months=1,
            tickers=["AAA", "BBB", "CCC", "DDD"],
        )
        defaults.update(overrides)
        return BacktestConfig(**defaults)

    def test_returns_empty_when_signal_not_locked(self):
        prices = self._make_panel("2026-05-15")  # mid-month
        monthly_returns = calculate_monthly_returns(prices)
        result = compute_next_position(
            prices, monthly_returns, self._config(), pd.Timestamp("2026-05-01")
        )
        self.assertTrue(result.empty)

    def test_returns_picks_when_signal_locked(self):
        prices = self._make_panel("2026-05-29")  # Fri, last trading day of May
        monthly_returns = calculate_monthly_returns(prices)
        result = compute_next_position(
            prices, monthly_returns, self._config(), pd.Timestamp("2026-05-01")
        )
        self.assertFalse(result.empty)
        self.assertEqual(len(result), 3)  # top_n
        # Shape check — all the columns downstream consumers expect.
        for col in (
            "rebalance_date", "ticker", "rank", "momentum_score",
            "weight", "entry_price", "exit_date", "exit_price",
            "stock_return", "is_next",
        ):
            self.assertIn(col, result.columns)
        # Next entry is June 1, 2026 (Mon, regular trading day).
        self.assertEqual(
            pd.Timestamp(result["rebalance_date"].iloc[0]),
            pd.Timestamp("2026-06-01"),
        )
        # We haven't entered yet → stock_return is 0 across all rows.
        self.assertTrue((result["stock_return"] == 0.0).all())
        # Benchmark tickers must never be picked.
        self.assertFalse(set(result["ticker"]) & {"QQQ", "TQQQ"})

    def test_period_two_locks_only_at_end_of_second_month(self):
        # Strategy B: P=2m. Current entry = May 1, next entry = July 1.
        # On May 29 (end of May), the signal for July 1 isn't locked
        # yet — we still need June's monthly return.
        config = self._config(lookback_months=3, rebalance_period_months=2)

        prices_may = self._make_panel("2026-05-29")
        monthly_may = calculate_monthly_returns(prices_may)
        result_may = compute_next_position(
            prices_may, monthly_may, config, pd.Timestamp("2026-05-01")
        )
        self.assertTrue(result_may.empty, "B should not lock after May close")

        # Once June completes, the picks for the July 1 entry appear.
        prices_june = self._make_panel("2026-06-30")
        monthly_june = calculate_monthly_returns(prices_june)
        result_june = compute_next_position(
            prices_june, monthly_june, config, pd.Timestamp("2026-05-01")
        )
        self.assertFalse(result_june.empty, "B should lock after June close")
        self.assertEqual(
            pd.Timestamp(result_june["rebalance_date"].iloc[0]),
            pd.Timestamp("2026-07-01"),
        )


class TestOpenFills(unittest.TestCase):
    """Trades fill at the first trading day's open; signals use closes."""

    def setUp(self):
        tickers = ["AAA", "BBB", "CCC", "QQQ"]
        self.prices = _make_daily_prices("2025-01-01", "2026-10-09", tickers, seed=3)
        self.opens = self.prices * 0.98  # opens 2% below the closes
        self.monthly = calculate_monthly_returns(self.prices)
        self.config = BacktestConfig(
            tickers=tickers[:-1], benchmark="QQQ", secondary_benchmark="", top_n=2,
        )
        self.entry = pd.Timestamp("2026-10-01")

    def test_open_position_enters_at_open_and_marks_at_latest_close(self):
        pos = compute_open_position(
            self.prices, self.monthly, self.config, self.entry, opens=self.opens
        ).set_index("ticker")
        for t, row in pos.iterrows():
            self.assertAlmostEqual(row["entry_price"], self.opens.loc[self.entry, t])
            self.assertAlmostEqual(row["exit_price"], self.prices[t].iloc[-1])

    def test_leaderboard_since_entry_uses_open(self):
        board = compute_leaderboard(
            self.prices, self.monthly, self.config, self.entry, opens=self.opens
        ).set_index("ticker")
        for t, row in board.iterrows():
            self.assertAlmostEqual(row["entry_price"], self.opens.loc[self.entry, t])

    def test_upcoming_leaderboard_has_no_entry_fill(self):
        board = compute_leaderboard(
            self.prices, self.monthly, self.config, pd.Timestamp("2026-11-02"),
            opens=self.opens,
        )
        self.assertTrue(board["entry_price"].isna().all())
        self.assertTrue(board["since_entry"].isna().all())

    def test_bad_opens_fall_back_to_prior_close(self):
        dates = pd.bdate_range("2026-10-01", "2026-10-07")
        closes = pd.DataFrame({"XYZ": [11.0, 12.0, 13.0, 14.0, 15.0]}, index=dates)
        opens = pd.DataFrame({"XYZ": [np.nan, 12.5, 0.0, np.nan, 14.5]}, index=dates)
        filled = download_data._fill_prices(opens, closes)
        # First bar has no prior close, so it uses its own close.
        self.assertEqual(filled["XYZ"].tolist(), [11.0, 12.5, 12.0, 13.0, 14.5])

    def test_panels_share_one_frame_per_ticker(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        dates = pd.bdate_range("2026-10-01", "2026-10-07")
        df = pd.DataFrame({"Open": [10.0, 0.0, 12.0, 13.0, 14.0],
                           "High": 20.0, "Low": 5.0,
                           "Close": [11.0, 12.0, 13.0, 14.0, 15.0],
                           "Volume": 100}, index=dates)
        with mock.patch.object(download_data, "RAW_PRICES_DIR", tmp), \
                mock.patch.dict(download_data._PANEL_CACHE, clear=True):
            df.to_csv(download_data._cache_path("XYZ"), index_label="Date")
            closes, opens = download_data.download_price_panels(
                ["XYZ"], "2026-10-01", "2026-10-07"
            )
        self.assertEqual(closes["XYZ"].tolist(), df["Close"].tolist())
        self.assertEqual(opens["XYZ"].tolist(), [10.0, 11.0, 12.0, 13.0, 14.0])


class TestStalePrices(unittest.TestCase):
    """A stalled ticker must not score on old prices."""

    def setUp(self):
        self.prices = _make_daily_prices("2025-01-01", "2026-10-30", ["AAA", "BBB"], seed=5)
        self.prices.loc["2026-08-11":, "BBB"] = np.nan

    def test_month_without_prices_is_nan_not_zero(self):
        monthly = calculate_monthly_returns(self.prices)
        self.assertTrue(np.isnan(monthly.loc["2026-09-30", "BBB"]))
        self.assertFalse(np.isnan(monthly.loc["2026-09-30", "AAA"]))

    def test_stale_tickers_seen_from_the_decision_date(self):
        self.assertEqual(find_stale_tickers(self.prices, "2026-11-02"), ["BBB"])
        # Before the stall it was tradable: no hindsight.
        self.assertEqual(find_stale_tickers(self.prices, "2026-08-03"), [])

    def test_partial_stall_within_the_month_is_stale(self):
        prices = self.prices.copy()
        prices["AAA"] = prices["AAA"].where(prices.index < "2026-10-12")
        self.assertIn("AAA", find_stale_tickers(prices, "2026-11-02"))


class TestCacheFiles(unittest.TestCase):
    def test_cache_covers_requires_latest_settled_session(self):
        ny = lambda s: pd.Timestamp(s, tz="America/New_York")  # noqa: E731
        df = pd.DataFrame({"Close": [1.0]}, index=pd.to_datetime(["2026-10-29"]))
        end = pd.Timestamp("2026-10-30")
        start = pd.Timestamp("2026-01-01")
        self.assertTrue(download_data._cache_covers(df, start, end, now=ny("2026-10-30 11:00")))
        self.assertFalse(download_data._cache_covers(df, start, end, now=ny("2026-10-30 18:00")))
        # Saturday: Friday's close is still the latest session.
        self.assertFalse(download_data._cache_covers(df, start, end, now=ny("2026-10-31 12:00")))

    def test_write_cache_leaves_no_temp_file(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        with mock.patch.object(download_data, "RAW_PRICES_DIR", tmp):
            df = pd.DataFrame({"Close": [1.0]}, index=pd.to_datetime(["2026-10-29"]))
            download_data._write_cache(df, "XYZ")
        self.assertEqual(os.listdir(tmp), ["XYZ.csv"])


class TestLeaderboard(unittest.TestCase):
    def setUp(self):
        tickers = ["AAA", "BBB", "CCC", "DDD", "EEE", "QQQ"]
        self.prices = _make_daily_prices("2025-01-01", "2026-10-09", tickers, seed=7)
        self.monthly = calculate_monthly_returns(self.prices)
        self.config = BacktestConfig(
            tickers=tickers[:-1], benchmark="QQQ", secondary_benchmark="", top_n=2,
        )
        self.entry = pd.Timestamp("2026-10-01")

    def test_ranking_matches_scores_and_flags_held(self):
        board = compute_leaderboard(self.prices, self.monthly, self.config, self.entry, n=4)
        scores = calculate_momentum_scores(self.monthly[self.config.tickers], self.entry)
        self.assertEqual(list(board["ticker"]), list(scores.index[:4]))
        self.assertEqual(list(board["held"]), [True, True, False, False])
        self.assertNotIn("QQQ", set(board["ticker"]))

    def test_short_history_does_not_crash(self):
        short = self.prices.tail(10)
        board = compute_leaderboard(short, self.monthly, self.config, self.entry, n=2)
        self.assertEqual(len(board), 2)

    def test_trend_columns(self):
        board = compute_leaderboard(self.prices, self.monthly, self.config, self.entry)
        row = board.iloc[0]
        series = self.prices[row["ticker"]]
        self.assertAlmostEqual(row["since_entry"], series.iloc[-1] / series.loc[self.entry] - 1)
        self.assertAlmostEqual(row["ret_1m"], series.iloc[-1] / series.iloc[-22] - 1)
        self.assertLessEqual(row["off_6m_high"], 0.0)

    def test_change_vs_previous_rebalance(self):
        prev_entry = pd.Timestamp("2026-09-01")
        board = compute_leaderboard(self.prices, self.monthly, self.config, self.entry,
                                    prev_entry_date=prev_entry).set_index("ticker")
        before = calculate_momentum_scores(self.monthly[self.config.tickers], prev_entry)
        now = calculate_momentum_scores(self.monthly[self.config.tickers], self.entry)
        for ticker in board.index:
            was = list(before.index).index(ticker) + 1
            self.assertEqual(board.loc[ticker, "prev_rank"], was)
            self.assertEqual(board.loc[ticker, "rank_change"], was - board.loc[ticker, "rank"])
            self.assertAlmostEqual(board.loc[ticker, "momentum_change"], now[ticker] - before[ticker])
        no_prev = compute_leaderboard(self.prices, self.monthly, self.config, self.entry)
        self.assertTrue(no_prev["prev_rank"].isna().all())

    def test_trend_tag_rule(self):
        from webapp.server import _trend_tag
        self.assertEqual(_trend_tag(-0.05, 0.02), "Buy")
        self.assertEqual(_trend_tag(-0.05, -0.02), "Hold")
        self.assertEqual(_trend_tag(-0.15, 0.10), "Hold")
        self.assertEqual(_trend_tag(-0.25, -0.05), "Watch")
        self.assertEqual(_trend_tag(-0.25, -0.12), "Caution")
        self.assertEqual(_trend_tag(-0.40, 0.20), "Caution")


class TestPicksEmail(unittest.TestCase):
    """Month-end trade email: when to send and what the trades are."""

    def setUp(self):
        import send_picks_email
        self.mod = send_picks_email
        self.a = {
            "strategy": {"universe": "Nasdaq-100", "label": "6-month momentum", "benchmark": "QQQ"},
            "open": [{"ticker": "MU", "rank": 1, "stock_return": 0.05, "entry_price": 100.0, "latest_price": 105.0},
                     {"ticker": "INTC", "rank": 2, "stock_return": None, "entry_price": None, "latest_price": None},
                     {"ticker": "SNDK", "rank": 3, "stock_return": -0.1, "entry_price": 10.0, "latest_price": 9.0}],
            "open_meta": {"entry_date": "2026-10-01", "mtd_portfolio_return": None},
            "next": [{"ticker": "MU", "rank": 1, "momentum_score": 0.2, "entry_price_estimate": 105.0},
                     {"ticker": "AMD", "rank": 2, "momentum_score": None, "entry_price_estimate": None},
                     {"ticker": "CRWD", "rank": 3, "momentum_score": 0.18, "entry_price_estimate": 300.0}],
            "next_meta": {"planned_entry_date": "2026-11-02", "signal_locked_as_of": "2026-10-30"},
            "stats": {"strategy": {"cagr": 0.5, "sharpe": None, "max_drawdown": -0.3}, "benchmark": {}},
        }
        self.bundle = {"strategies": [self.a]}

    def test_sends_only_on_the_lock_day(self):
        self.assertTrue(self.mod.should_send(self.bundle, "2026-10-30"))
        self.assertFalse(self.mod.should_send(self.bundle, "2026-10-31"))  # weekend rerun
        self.assertFalse(self.mod.should_send({"strategies": [dict(self.a, next=[])]}, "2026-10-30"))
        self.assertTrue(self.mod.should_send({"strategies": [dict(self.a, next=[])]}, "2026-10-27", force=True))

    def test_trade_list(self):
        self.assertEqual(self.mod.trades(self.a),
                         {"sell": ["INTC", "SNDK"], "buy": ["AMD", "CRWD"], "keep": ["MU"]})

    def test_email_builds_with_missing_values(self):
        email = self.mod.build_email(self.bundle)
        self.assertIn("2026-11-02", email["subject"])
        self.assertIn("sell INTC, SNDK; buy AMD, CRWD; keep MU", email["subject"])
        self.assertIn("market-on-open", email["html"])
        self.assertIn("—", email["html"])

    def test_titan_section_appended(self):
        titan = {"line": "buy DELL", "card": "<div>TITAN CARD</div>", "text": "Titan-12 trades"}
        email = self.mod.add_titan(self.mod.build_email(self.bundle), titan)
        self.assertTrue(email["subject"].endswith("| Titan-12: buy DELL"))
        self.assertIn("<div>TITAN CARD</div></body>", email["html"])
        self.assertTrue(email["text"].endswith("Titan-12 trades"))


    def test_stale_tickers_noted(self):
        email = self.mod.build_email(self.bundle)
        bundle = {"strategies": [{"stale_tickers": ["EA", "WBD"]}]}
        noted = self.mod.add_stale_note(email, bundle)
        self.assertIn("left out of the ranking: EA, WBD", noted["text"])
        self.assertIn("EA, WBD", noted["html"])
        self.assertEqual(self.mod.add_stale_note(email, {"strategies": [{}]}), email)


class TestIncrementalCacheAdjustment(unittest.TestCase):
    """A split between cache refreshes must not splice two price bases."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        patcher = mock.patch.object(download_data, "RAW_PRICES_DIR", self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)
        download_data._FAILED_REFRESH.clear()
        self.addCleanup(download_data._FAILED_REFRESH.clear)
        dates = pd.bdate_range("2026-05-01", "2026-07-31")
        # Closes around 700 until a 4:1 split on 2026-06-26; afterwards the
        # provider serves the whole history split-adjusted (divided by 4).
        raw = pd.Series(700.0 + np.arange(len(dates)), index=dates)
        self.provider = raw / 4.0
        # Cache written before the split, on the old adjustment basis.
        self._write_cache(raw.loc[:"2026-06-24"])

    def _write_cache(self, close: pd.Series) -> None:
        df = pd.DataFrame({c: close for c in ["Open", "High", "Low", "Close"]})
        df["Volume"] = 1_000
        df.to_csv(download_data._cache_path("XYZ"), index_label="Date")

    def _fake_download(self, ticker, start, end, retries=3):
        close = self.provider.loc[start:end]
        df = pd.DataFrame({c: close for c in ["Open", "High", "Low", "Close"]})
        df["Volume"] = 1_000
        return df.rename_axis("Date")

    def test_split_triggers_full_redownload(self):
        with mock.patch.object(download_data, "_download_one", side_effect=self._fake_download) as dl:
            close = download_data._fetch_ticker_prices(
                "XYZ", pd.Timestamp("2026-05-01"), pd.Timestamp("2026-07-31"),
                force_refresh=True, full_refresh=False,
            )["Close"]
        self.assertEqual(dl.call_count, 2)
        self.assertGreater(close.pct_change().min(), -0.05)
        pd.testing.assert_series_equal(close, self.provider.rename("XYZ"), check_names=False,
                                       check_freq=False)

    def test_stub_full_download_keeps_cache(self):
        # Delisted names can return only a handful of recent bars.
        self.provider = self.provider.loc["2026-06-19":]
        with mock.patch.object(download_data, "_download_one", side_effect=self._fake_download):
            download_data._fetch_ticker_prices(
                "XYZ", pd.Timestamp("2026-05-01"), pd.Timestamp("2026-07-31"),
                force_refresh=True, full_refresh=False,
            )
        cached = download_data._load_cached("XYZ")
        self.assertEqual(cached.index.min(), pd.Timestamp("2026-05-01"))

    def test_unsettled_bar_is_dropped_until_after_the_close(self):
        df = pd.DataFrame({"Close": [1.0, 2.0]},
                          index=pd.to_datetime(["2026-10-29", "2026-10-30"]))
        ny = lambda s: pd.Timestamp(s, tz="America/New_York")  # noqa: E731
        intraday = download_data._drop_unsettled_bar(df, now=ny("2026-10-30 11:00"))
        self.assertEqual(list(intraday.index), [pd.Timestamp("2026-10-29")])
        evening = download_data._drop_unsettled_bar(df, now=ny("2026-10-30 18:00"))
        self.assertEqual(len(evening), 2)
        next_morning = download_data._drop_unsettled_bar(df, now=ny("2026-10-31 09:00"))
        self.assertEqual(len(next_morning), 2)

    def test_failed_refresh_is_not_retried_immediately(self):
        with mock.patch.object(download_data, "_download_one", return_value=None) as dl:
            for _ in range(3):
                close = download_data._fetch_ticker_prices(
                    "XYZ", pd.Timestamp("2026-05-01"), pd.Timestamp("2026-07-31"),
                    force_refresh=False, full_refresh=False,
                )["Close"]
        self.assertEqual(dl.call_count, 1)
        self.assertEqual(close.index.max(), pd.Timestamp("2026-06-24"))

    def test_unchanged_basis_merges_tail_only(self):
        self.provider = pd.Series(700.0 + np.arange(len(self.provider)), index=self.provider.index)
        with mock.patch.object(download_data, "_download_one", side_effect=self._fake_download) as dl:
            download_data._fetch_ticker_prices(
                "XYZ", pd.Timestamp("2026-05-01"), pd.Timestamp("2026-07-31"),
                force_refresh=True, full_refresh=False,
            )
        self.assertEqual(dl.call_count, 1)


class TestMonthEndSession(unittest.TestCase):
    """The month-end gate tolerates late GitHub cron starts without double runs."""

    def check(self, now: str, expected) -> None:
        """Assert the session a run at New York time ``now`` belongs to."""
        got = month_end_session(pd.Timestamp(now))
        self.assertEqual(got, None if expected is None else pd.Timestamp(expected), now)

    def test_on_time_run(self) -> None:
        self.check("2026-11-30 18:30", "2026-11-30")

    def test_late_run_before_next_open(self) -> None:
        # The real Nov 2026 case: GitHub started the run at 06:07 ET Dec 1.
        self.check("2026-12-01 06:07", "2026-11-30")

    def test_run_after_next_open_skips(self) -> None:
        self.check("2026-12-01 10:00", None)

    def test_before_close_skips(self) -> None:
        self.check("2026-11-30 15:00", None)

    def test_not_month_end_skips(self) -> None:
        self.check("2026-11-27 18:30", None)
        self.check("2026-11-29 18:30", None)

    def test_friday_month_end_runs_once(self) -> None:
        self.check("2026-07-31 18:30", "2026-07-31")
        self.check("2026-08-01 10:00", "2026-07-31")
        # Saturday's own cron fires more than 24 hours after the close.
        self.check("2026-08-01 18:30", None)

    def test_year_end_holiday(self) -> None:
        self.check("2026-12-31 18:30", "2026-12-31")
        self.check("2027-01-01 18:30", None)


if __name__ == "__main__":
    unittest.main()
