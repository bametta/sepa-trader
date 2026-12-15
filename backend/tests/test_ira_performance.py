"""IRA performance tracker: deposit-adjusted time-weighted return, benchmarks, live point, statistics, caching."""
import time
import unittest
from datetime import date, datetime, timedelta, timezone

from tests._loader import load

pf = load("price_feed")
perf = load("ira_performance")
ET = pf.ET
UTC = timezone.utc

MON, TUE, WED, THU, FRI = (date(2026, 12, d) for d in (7, 8, 9, 10, 11))
CLOSED_AFTER = datetime(2026, 12, 11, 22, 0, tzinfo=UTC)       # Fri 17:00 ET, after the close (history lags)
OPEN_NOW = datetime(2026, 12, 14, 15, 30, tzinfo=UTC)          # Mon 10:30 ET, open
PREMARKET = datetime(2026, 12, 14, 13, 0, tzinfo=UTC)          # Mon 08:00 ET
SATURDAY = datetime(2026, 12, 12, 17, 0, tzinfo=UTC)


def eod(d):                                                     # Alpaca stamps a daily point at 20:00 ET
    return int(datetime(d.year, d.month, d.day, 20, 0, tzinfo=ET).timestamp())


class SessionPointsTests(unittest.TestCase):
    def test_zero_days_before_funding_are_dropped_and_dates_are_eastern(self):
        h = {"timestamp": [eod(date(2026, 11, 30)), eod(MON), eod(TUE)], "equity": [0.0, 1000.0, 1010.0]}
        self.assertEqual(perf.session_points(h), [(MON, 1000.0), (TUE, 1010.0)])

    def test_a_midnight_utc_stamp_belongs_to_the_previous_eastern_day(self):
        ts = int(datetime(2026, 12, 8, 0, 0, tzinfo=UTC).timestamp())      # 19:00 ET on Dec 7
        self.assertEqual(perf.session_points({"timestamp": [ts], "equity": [500.0]}), [(MON, 500.0)])

    def test_empty_history(self):
        self.assertEqual(perf.session_points({}), [])


class CashFlowTests(unittest.TestCase):
    def test_sums_per_day_and_skips_canceled_and_junk(self):
        rows = [{"date": "2026-12-09", "net_amount": "500", "status": "executed"},
                {"date": "2026-12-09", "net_amount": "100"},
                {"date": "2026-12-10", "net_amount": "-200", "status": "executed"},
                {"date": "2026-12-10", "net_amount": "999", "status": "canceled"},
                {"date": "bad", "net_amount": "5"}, {"date": "2026-12-11", "net_amount": "x"},
                {"date": "2026-12-11", "net_amount": "0"}]
        self.assertEqual(perf.cash_flows(rows), {WED: 600.0, THU: -200.0})


class TwrTests(unittest.TestCase):
    def test_without_transfers_it_is_the_plain_equity_ratio(self):
        rows = perf.twr([(MON, 1000.0), (TUE, 1100.0), (WED, 990.0)], {})
        self.assertAlmostEqual(rows[1]["index"], 110.0)
        self.assertAlmostEqual(rows[2]["index"], 99.0)

    def test_a_deposit_is_not_a_gain(self):
        # equity jumps 1000 -> 1600 but 500 of it is a deposit: the real move is +10%
        rows = perf.twr([(MON, 1000.0), (TUE, 1600.0)], {TUE: 500.0})
        self.assertAlmostEqual(rows[1]["ret"], 0.10)
        self.assertEqual(rows[1]["flow"], 500.0)

    def test_a_withdrawal_is_not_a_loss(self):
        rows = perf.twr([(MON, 1000.0), (TUE, 700.0)], {TUE: -300.0})
        self.assertAlmostEqual(rows[1]["ret"], 0.0)

    def test_transfers_on_or_before_the_first_day_are_part_of_the_starting_value(self):
        rows = perf.twr([(MON, 1000.0), (TUE, 1010.0)], {MON: 4.35, date(2026, 12, 1): 50.0})
        self.assertAlmostEqual(rows[1]["ret"], 0.01)

    def test_a_weekend_deposit_lands_on_the_next_session(self):
        sat = date(2026, 12, 12)
        rows = perf.twr([(FRI, 1000.0), (date(2026, 12, 14), 1300.0)], {sat: 300.0})
        self.assertAlmostEqual(rows[1]["ret"], 0.0)

    def test_chaining_compounds(self):
        rows = perf.twr([(MON, 100.0), (TUE, 110.0), (WED, 121.0)], {})
        self.assertAlmostEqual(rows[2]["index"], 121.0)

    def test_empty_and_single_point(self):
        self.assertEqual(perf.twr([], {}), [])
        self.assertEqual(len(perf.twr([(MON, 5.0)], {})), 1)


class LivePointTests(unittest.TestCase):
    def test_added_while_open_and_after_the_close(self):
        self.assertTrue(perf.live_point_due(OPEN_NOW, FRI))
        self.assertTrue(perf.live_point_due(CLOSED_AFTER, THU))

    def test_not_before_the_open_on_weekends_or_when_history_has_the_day(self):
        self.assertFalse(perf.live_point_due(PREMARKET, FRI))
        self.assertFalse(perf.live_point_due(SATURDAY, FRI))
        self.assertFalse(perf.live_point_due(CLOSED_AFTER, FRI))


class BenchmarkTests(unittest.TestCase):
    def test_buy_and_hold_index(self):
        idx = perf.benchmark_index([MON, TUE, WED], {MON: 100.0, TUE: 102.0, WED: 99.0})
        self.assertEqual(idx, [100.0, 102.0, 99.0])

    def test_missing_close_gives_none(self):
        self.assertEqual(perf.benchmark_index([MON, TUE], {MON: 100.0}), [100.0, None])
        self.assertEqual(perf.benchmark_index([MON, TUE], {}), [None, None])

    def test_mix_is_rebalanced_daily(self):
        a, b = {MON: 100.0, TUE: 110.0, WED: 110.0}, {MON: 100.0, TUE: 100.0, WED: 105.0}
        idx = perf.mix_index([MON, TUE, WED], a, b)
        self.assertAlmostEqual(idx[1], 105.0)                     # 0.5 * 10% + 0.5 * 0%
        self.assertAlmostEqual(idx[2], 105.0 * 1.025)             # 0.5 * 0% + 0.5 * 5%

    def test_a_gap_blanks_the_rest_of_the_mix(self):
        idx = perf.mix_index([MON, TUE, WED], {MON: 100.0, WED: 100.0}, {MON: 100.0, TUE: 100.0, WED: 100.0})
        self.assertEqual(idx[1:], [None, None])


class StatsTests(unittest.TestCase):
    def test_window_returns(self):
        self.assertAlmostEqual(perf.window_return([100, 110, 121], 1), 0.1)
        self.assertAlmostEqual(perf.window_return([100, 110, 121], 2), 0.21)
        self.assertIsNone(perf.window_return([100, 110], 5))
        self.assertIsNone(perf.window_return([100, None], 1))

    def test_max_drawdown(self):
        self.assertAlmostEqual(perf.max_drawdown([100, 120, 90, 110]), -0.25)
        self.assertEqual(perf.max_drawdown([100, 101, 102]), 0.0)


def closes(vti, bnd, dates):
    return {"VTI": dict(zip(dates, vti)), "BND": dict(zip(dates, bnd))}


class BuildPerformanceTests(unittest.TestCase):
    pts = [(MON, 1000.0), (TUE, 1020.0), (WED, 1000.0), (THU, 1010.0), (FRI, 1030.0)]
    bench = closes([100, 101, 99, 100, 102], [100, 100, 100, 101, 101], [MON, TUE, WED, THU, FRI])

    def test_end_to_end_shape_and_values(self):
        d = perf.build_performance(self.pts, [], self.bench, None, CLOSED_AFTER)
        self.assertEqual((d["start"], d["sessions"], d["equity"], d["live"]), ("2026-12-07", 4 + 0, 1030.0, False))
        since = next(p for p in d["periods"] if p["key"] == "since")
        self.assertAlmostEqual(since["ira"], 3.0)
        self.assertAlmostEqual(since["stocks"], 2.0)
        self.assertEqual(len(d["series"]), 5)
        self.assertEqual(d["series"][0]["ira"], 100.0)
        self.assertEqual(d["stats"]["worst_day"], {"date": "2026-12-09", "pct": -1.96})
        self.assertAlmostEqual(d["stats"]["max_drawdown"], -1.96)

    def test_a_deposit_shows_in_flows_not_in_returns(self):
        rows = [{"date": "2026-12-10", "net_amount": "500", "status": "executed"}]
        pts = [(MON, 1000.0), (TUE, 1000.0), (WED, 1000.0), (THU, 1500.0), (FRI, 1500.0)]
        d = perf.build_performance(pts, rows, self.bench, None, CLOSED_AFTER)
        since = next(p for p in d["periods"] if p["key"] == "since")
        self.assertAlmostEqual(since["ira"], 0.0)
        self.assertEqual(d["net_flows"], 500.0)
        self.assertEqual(d["flows"], [{"date": "2026-12-10", "amount": 500.0}])

    def test_the_live_equity_becomes_todays_point(self):
        pts = [(THU, 1000.0), (FRI, 1010.0)]
        bench = closes([100, 101, 103], [100, 100, 100], [THU, FRI, date(2026, 12, 14)])
        d = perf.build_performance(pts, [], bench, 1030.0, OPEN_NOW)
        self.assertTrue(d["live"])
        self.assertEqual(d["series"][-1]["date"], "2026-12-14")
        today = next(p for p in d["periods"] if p["key"] == "today")
        self.assertAlmostEqual(today["ira"], 1.98, places=2)
        self.assertAlmostEqual(today["stocks"], 1.98, places=2)

    def test_missing_benchmark_data_only_blanks_the_comparison(self):
        d = perf.build_performance(self.pts, [], {"VTI": {}, "BND": {}}, None, CLOSED_AFTER)
        since = next(p for p in d["periods"] if p["key"] == "since")
        self.assertAlmostEqual(since["ira"], 3.0)
        self.assertIsNone(since["stocks"])
        self.assertIsNone(since["mix"])

    def test_short_history_is_called_out(self):
        d = perf.build_performance(self.pts, [], self.bench, None, CLOSED_AFTER)
        self.assertTrue(any("trading days of history" in n for n in d["notes"]))

    def test_nothing_before_funding(self):
        self.assertIsNone(perf.build_performance([], [], {}, 500.0, OPEN_NOW))

    def test_a_single_funded_day_is_flat_not_an_error(self):
        d = perf.build_performance([(FRI, 1000.0)], [], {}, None, CLOSED_AFTER)
        self.assertEqual(d["sessions"], 0)
        self.assertEqual(d["periods"][-1]["ira"], 0.0)
        self.assertIsNone(d["stats"]["best_day"])


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.calls = []

    def broker(self, db, uid):
        self.calls.append(uid)
        return {"timestamp": [eod(THU), eod(FRI)], "equity": [1000.0, 1010.0]}, [], None

    def bench(self, sym, start):
        return {THU: 100.0, FRI: 101.0}

    def test_reuses_the_answer_inside_the_window(self):
        cache = {}
        a = perf.get_performance(None, 1, OPEN_NOW, self.broker, self.bench, cache)
        b = perf.get_performance(None, 1, OPEN_NOW, self.broker, self.bench, cache)
        self.assertIs(a, b)
        self.assertEqual(len(self.calls), 1)

    def test_users_do_not_share_answers(self):
        cache = {}
        perf.get_performance(None, 1, OPEN_NOW, self.broker, self.bench, cache)
        perf.get_performance(None, 2, OPEN_NOW, self.broker, self.bench, cache)
        self.assertEqual(self.calls, [1, 2])

    def test_a_closed_answer_is_dropped_when_the_market_opens_and_expiry_refreshes(self):
        cache = {}
        perf.get_performance(None, 1, SATURDAY, self.broker, self.bench, cache)
        perf.get_performance(None, 1, OPEN_NOW, self.broker, self.bench, cache)
        self.assertEqual(len(self.calls), 2)
        cache[1]["at"] = time.time() - 300
        perf.get_performance(None, 1, OPEN_NOW, self.broker, self.bench, cache)
        self.assertEqual(len(self.calls), 3)

    def test_a_broker_failure_propagates_and_is_not_cached(self):
        cache = {}

        def down(db, uid):
            raise RuntimeError("alpaca down")
        with self.assertRaises(RuntimeError):
            perf.get_performance(None, 1, OPEN_NOW, down, self.bench, cache)
        self.assertNotIn(1, cache)

    def test_a_benchmark_outage_still_returns_the_ira_line(self):
        def bad(sym, start):
            raise RuntimeError("yahoo down")
        d = perf.get_performance(None, 1, OPEN_NOW, self.broker, bad, {})
        self.assertIsNone(d["periods"][-1]["stocks"])
        self.assertIsNotNone(d["periods"][-1]["ira"])


if __name__ == "__main__":
    unittest.main()
