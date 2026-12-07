"""Market overview: day / month / year-to-date moves, yield handling, live-price rules, partial failures, caching."""
import time
import unittest
from datetime import date, datetime, timedelta, timezone

from tests._loader import load

pf = load("price_feed")
mo = load("market_overview")
UTC = timezone.utc
OPEN = datetime(2026, 12, 7, 15, 30, tzinfo=UTC)        # Mon 10:30 ET, market open
CLOSED = datetime(2026, 12, 7, 23, 0, tzinfo=UTC)       # Mon 18:00 ET, after the close
WEEKEND = datetime(2026, 12, 5, 17, 0, tzinfo=UTC)      # Saturday


def bars(closes, end=date(2026, 12, 7)):
    """One bar per weekday ending on `end`."""
    out, d = [], end
    for c in reversed(closes):
        while d.weekday() >= 5:
            d -= timedelta(days=1)
        out.append((d, c))
        d -= timedelta(days=1)
    return list(reversed(out))


class SummarizeTests(unittest.TestCase):
    def test_day_change_is_last_close_against_the_one_before(self):
        r = mo.summarize(bars([100.0, 101.0, 102.0]), CLOSED)
        self.assertEqual(r["price"], 102.0)
        self.assertAlmostEqual(r["change"], 1.0)
        self.assertAlmostEqual(r["change_pct"], 0.99, places=2)
        self.assertEqual(r["source"], "yahoo")

    def test_a_weekend_shows_the_last_sessions_move(self):
        r = mo.summarize(bars([100.0, 98.0], end=date(2026, 12, 4)), WEEKEND)
        self.assertAlmostEqual(r["change_pct"], -2.0)

    def test_month_uses_21_bars_back_and_needs_enough_history(self):
        closes = [100.0] + [100.0] * 20 + [110.0]                 # 22 bars: the bar 21 back is 100
        self.assertAlmostEqual(mo.summarize(bars(closes), CLOSED)["month"], 10.0)
        self.assertIsNone(mo.summarize(bars([100.0, 110.0]), CLOSED)["month"])

    def test_ytd_uses_the_last_close_of_the_previous_year(self):
        rows = [(date(2025, 12, 30), 90.0), (date(2025, 12, 31), 100.0), (date(2026, 1, 2), 103.0),
                (date(2026, 12, 4), 119.0), (date(2026, 12, 7), 120.0)]
        r = mo.summarize(rows, CLOSED)
        self.assertAlmostEqual(r["ytd"], 20.0)

    def test_ytd_is_none_without_a_prior_year_bar(self):
        self.assertIsNone(mo.summarize(bars([100.0, 101.0]), CLOSED)["ytd"])

    def test_a_yield_reports_basis_points_not_percent(self):
        r = mo.summarize(bars([4.20, 4.25]), CLOSED, kind="yield")
        self.assertAlmostEqual(r["change_bps"], 5.0)
        self.assertIsNone(r["change_pct"])

    def test_too_little_or_bad_data_gives_nothing(self):
        self.assertIsNone(mo.summarize([], CLOSED))
        self.assertIsNone(mo.summarize(bars([100.0]), CLOSED))
        self.assertIsNone(mo.summarize(bars([100.0, 0.0]), CLOSED))

    def test_a_recent_live_trade_replaces_price_and_previous_close(self):
        live = (105.0, 100.0, OPEN - timedelta(minutes=2))
        r = mo.summarize(bars([90.0, 99.0, 101.0]), OPEN, live=live)
        self.assertEqual(r["price"], 105.0)
        self.assertAlmostEqual(r["change_pct"], 5.0)
        self.assertEqual(r["source"], "alpaca")

    def test_a_stale_live_trade_is_ignored(self):
        live = (105.0, 100.0, OPEN - timedelta(minutes=45))
        r = mo.summarize(bars([90.0, 99.0, 101.0]), OPEN, live=live)
        self.assertEqual(r["price"], 101.0)
        self.assertEqual(r["source"], "yahoo")

    def test_live_data_without_a_previous_close_is_ignored(self):
        r = mo.summarize(bars([99.0, 101.0]), OPEN, live=(105.0, 0.0, OPEN))
        self.assertEqual(r["source"], "yahoo")


class SectorSummaryTests(unittest.TestCase):
    def test_breadth_leader_and_laggard(self):
        items = [{"symbol": "XLK", "name": "Tech", "change_pct": 1.2}, {"symbol": "XLE", "name": "Energy", "change_pct": -0.8},
                 {"symbol": "XLU", "name": "Utilities", "change_pct": 0.1}, {"symbol": "XLB", "name": "Mat", "change_pct": None}]
        s = mo.sector_summary(items)
        self.assertEqual((s["up"], s["down"], s["count"]), (2, 1, 3))
        self.assertEqual(s["leader"]["symbol"], "XLK")
        self.assertEqual(s["laggard"]["symbol"], "XLE")

    def test_nothing_when_no_sector_has_data(self):
        self.assertIsNone(mo.sector_summary([{"symbol": "XLK", "name": "Tech", "change_pct": None}]))


def history_for(failing=()):
    def fn(symbol):
        if symbol in failing:
            raise RuntimeError("yahoo down")
        return bars([100.0, 101.0]) if symbol != "^TNX" else bars([4.20, 4.30])
    return fn


class BuildOverviewTests(unittest.TestCase):
    def test_every_group_is_listed_in_order_with_all_symbols(self):
        data = mo.build_overview(CLOSED, history_for(), lambda syms: {})
        self.assertEqual([g["key"] for g in data["groups"]], ["indexes", "macro", "sectors"])
        self.assertEqual([len(g["items"]) for g in data["groups"]], [4, 6, 11])
        self.assertEqual(data["missing"], [])
        self.assertFalse(data["market_open"])

    def test_one_failing_symbol_is_listed_as_missing_but_nothing_else_breaks(self):
        data = mo.build_overview(CLOSED, history_for(failing=("^DJI",)), lambda syms: {})
        self.assertEqual(data["missing"], ["^DJI"])
        dow = next(i for g in data["groups"] for i in g["items"] if i["symbol"] == "^DJI")
        self.assertIsNone(dow["price"])
        spx = next(i for g in data["groups"] for i in g["items"] if i["symbol"] == "^GSPC")
        self.assertAlmostEqual(spx["change_pct"], 1.0)

    def test_live_prices_are_asked_for_only_while_open_and_only_for_sector_etfs(self):
        asked = []

        def live(syms):
            asked.append(list(syms))
            return {"XLK": (110.0, 100.0, OPEN - timedelta(minutes=1))}
        mo.build_overview(CLOSED, history_for(), live)
        self.assertEqual(asked, [])
        data = mo.build_overview(OPEN, history_for(), live)
        self.assertEqual(len(asked), 1)
        self.assertTrue(all(s.startswith("XL") for s in asked[0]))
        xlk = next(i for i in data["groups"][2]["items"] if i["symbol"] == "XLK")
        self.assertEqual(xlk["source"], "alpaca")
        self.assertAlmostEqual(xlk["change_pct"], 10.0)

    def test_a_failing_live_source_falls_back_to_yahoo(self):
        def broken(syms):
            raise RuntimeError("alpaca down")
        data = mo.build_overview(OPEN, history_for(), broken)
        xlk = next(i for i in data["groups"][2]["items"] if i["symbol"] == "XLK")
        self.assertEqual(xlk["source"], "yahoo")

    def test_a_tile_without_todays_bar_is_flagged_while_the_market_is_open(self):
        def hist(symbol):
            return bars([100.0, 101.0], end=date(2026, 12, 4)) if symbol == "^RUT" else bars([100.0, 101.0])
        data = mo.build_overview(OPEN, hist, lambda s: {})
        items = {i["symbol"]: i for g in data["groups"] for i in g["items"]}
        self.assertTrue(items["^RUT"]["stale"])
        self.assertNotIn("stale", items["^GSPC"])

    def test_nothing_is_flagged_when_the_market_is_closed(self):
        data = mo.build_overview(CLOSED, lambda s: bars([100.0, 101.0], end=date(2026, 12, 4)), lambda s: {})
        self.assertFalse(any(i.get("stale") for g in data["groups"] for i in g["items"]))

    def test_a_live_alpaca_price_is_never_flagged(self):
        live = lambda syms: {"XLK": (110.0, 100.0, OPEN - timedelta(minutes=1))}
        data = mo.build_overview(OPEN, lambda s: bars([100.0, 101.0], end=date(2026, 12, 4)), live)
        xlk = next(i for i in data["groups"][2]["items"] if i["symbol"] == "XLK")
        self.assertNotIn("stale", xlk)

    def test_the_yield_item_carries_basis_points(self):
        data = mo.build_overview(CLOSED, history_for(), lambda s: {})
        tnx = next(i for i in data["groups"][1]["items"] if i["symbol"] == "^TNX")
        self.assertEqual(tnx["kind"], "yield")
        self.assertAlmostEqual(tnx["change_bps"], 10.0)


class CacheTests(unittest.TestCase):
    def fresh_cache(self):
        return {"at": 0.0, "open": None, "data": None}

    def test_second_call_inside_the_window_reuses_the_answer(self):
        calls, cache = [], self.fresh_cache()

        def hist(s):
            calls.append(s)
            return bars([100.0, 101.0])
        a = mo.get_overview(OPEN, hist, lambda s: {}, cache)
        n = len(calls)
        b = mo.get_overview(OPEN, hist, lambda s: {}, cache)
        self.assertIs(a, b)
        self.assertEqual(len(calls), n)

    def test_a_closed_market_answer_is_dropped_when_the_market_opens(self):
        calls, cache = [], self.fresh_cache()

        def hist(s):
            calls.append(s)
            return bars([100.0, 101.0])
        mo.get_overview(CLOSED, hist, lambda s: {}, cache)
        n = len(calls)
        mo.get_overview(OPEN, hist, lambda s: {}, cache)
        self.assertGreater(len(calls), n)

    def test_total_failure_is_not_cached(self):
        cache = self.fresh_cache()

        def down(s):
            raise RuntimeError("down")
        data = mo.get_overview(OPEN, down, lambda s: {}, cache)
        self.assertEqual(len(data["missing"]), 21)
        self.assertIsNone(cache["data"])

    def test_an_expired_answer_is_refreshed(self):
        calls, cache = [], self.fresh_cache()

        def hist(s):
            calls.append(s)
            return bars([100.0, 101.0])
        mo.get_overview(OPEN, hist, lambda s: {}, cache)
        cache["at"] = time.time() - 120                           # older than the 60 s window
        n = len(calls)
        mo.get_overview(OPEN, hist, lambda s: {}, cache)
        self.assertGreater(len(calls), n)


if __name__ == "__main__":
    unittest.main()
