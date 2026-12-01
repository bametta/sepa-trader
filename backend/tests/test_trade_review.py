"""Trade post-mortem: FIFO reconstruction, log-quality handling, statistics and the graduation scorecard."""
import unittest
from datetime import datetime, timedelta

from tests._loader import load

tr = load("trade_review")
T0 = datetime(2026, 6, 1, 14, 0)
_id = [0]


def row(sym, action, qty, px, trigger, days=0, sec=0):
    _id[0] += 1
    return {"id": _id[0], "symbol": sym, "action": action, "qty": qty, "price": px, "trigger": trigger,
            "created_at": T0 + timedelta(days=days, seconds=sec)}


class ReconstructTests(unittest.TestCase):
    def test_simple_winner_and_loser(self):
        rows = [row("AAA", "BUY", 100, 10, "FILL_RS_MOMENTUM", 0), row("AAA", "SELL", 100, 12, "TARGET_HIT", 5),
                row("BBB", "BUY", 50, 20, "FILL_PULLBACK_EMA20", 1), row("BBB", "SELL", 50, 18, "STOP_HIT", 3)]
        t = {x["symbol"]: x for x in tr.reconstruct(rows)["trades"]}
        self.assertEqual((t["AAA"]["pnl"], t["AAA"]["setup"], t["AAA"]["exit_reason"]), (200.0, "RS_MOMENTUM", "TARGET_HIT"))
        self.assertEqual((t["BBB"]["pnl"], t["BBB"]["hold_days"]), (-100.0, 2))
        self.assertAlmostEqual(t["BBB"]["pnl_pct"], -0.10)

    def test_partial_exit_then_final_exit_is_one_trade(self):
        rows = [row("AAA", "BUY", 100, 10, "FILL_RS_MOMENTUM"), row("AAA", "SELL", 40, 13, "T1_PARTIAL", 4),
                row("AAA", "SELL", 60, 9, "STOP_HIT", 9)]
        rec = tr.reconstruct(rows)
        self.assertEqual(len(rec["trades"]), 1)
        t = rec["trades"][0]
        self.assertEqual(t["pnl"], 40 * 3 - 60 * 1)
        self.assertTrue(t["took_partial"])
        self.assertEqual(t["exit_reason"], "STOP_HIT")
        self.assertEqual(len(rec["pieces"]), 2)

    def test_partly_sold_position_is_reported_separately_not_as_a_closed_trade(self):
        rows = [row("AAA", "BUY", 100, 10, "FILL_RS_MOMENTUM"), row("AAA", "SELL", 40, 13, "T1_PARTIAL", 4)]
        rec = tr.reconstruct(rows)
        self.assertEqual(rec["trades"], [])
        self.assertEqual(rec["open_partial"][0]["pnl"], 120.0)

    def test_fifo_matches_the_oldest_lot_first(self):
        rows = [row("AAA", "BUY", 10, 10, "FILL_RS_MOMENTUM", 0), row("AAA", "BUY", 10, 20, "SLOT_REFILL", 1),
                row("AAA", "SELL", 10, 15, "STOP_HIT", 2)]
        rec = tr.reconstruct(rows)
        self.assertEqual([t["entry_price"] for t in rec["trades"]], [10])
        self.assertEqual(rec["trades"][0]["pnl"], 50.0)

    def test_duplicate_backfill_rows_are_ignored_and_counted(self):
        burst = [row("VSX", "BUY", 100, 50, "RECONCILE_BACKFILL", 0, 0) for _ in range(50)]
        rows = burst + [row("VSX", "SELL", 100, 60, "TARGET_HIT", 5)]
        rec = tr.reconstruct(rows)
        self.assertEqual(len(rec["trades"]), 1)
        self.assertEqual(rec["trades"][0]["pnl"], 1000.0)           # not 50 x that
        self.assertEqual((rec["quality"]["backfill_rows"], rec["quality"]["backfill_ignored"]), (50, 49))
        self.assertEqual(rec["quality"]["unmatched_sells"], 0)

    def test_backfill_for_a_symbol_already_tracked_is_ignored(self):
        rows = [row("AAA", "BUY", 100, 10, "FILL_RS_MOMENTUM", 0), row("AAA", "BUY", 100, 11, "RECONCILE_BACKFILL", 2),
                row("AAA", "SELL", 100, 12, "TARGET_HIT", 5)]
        rec = tr.reconstruct(rows)
        self.assertEqual((len(rec["trades"]), rec["trades"][0]["pnl"]), (1, 200.0))

    def test_sell_without_a_known_buy_is_counted_not_invented(self):
        rec = tr.reconstruct([row("OLD", "SELL", 30, 12, "STOP_HIT")])
        self.assertEqual(rec["trades"], [])
        self.assertEqual((rec["quality"]["unmatched_sells"], rec["quality"]["unmatched_sell_qty"]), (1, 30.0))

    def test_rows_still_priced_from_the_plan_are_counted(self):
        """Entries are logged at the planned price until matched to the fill; stops/targets/backfills come from fills."""
        planned = row("AAA", "BUY", 100, 10, "FILL_RS_MOMENTUM", 0)
        matched = {**row("BBB", "BUY", 50, 20, "MONDAY_OPEN", 0), "price_source": "fill"}
        stop = row("AAA", "SELL", 100, 9, "STOP_HIT", 3)                  # written from the broker's fill
        backfill = row("CCC", "BUY", 10, 5, "RECONCILE_BACKFILL", 0)
        t1 = row("BBB", "SELL", 20, 22, "T1_PARTIAL", 2)                  # logged at decision time, not yet matched
        self.assertEqual(tr.reconstruct([planned, matched, stop, backfill, t1])["quality"]["plan_priced"], 2)
        self.assertEqual(tr.reconstruct([matched, stop, backfill])["quality"]["plan_priced"], 0)

    def test_zero_or_missing_prices_and_quantities_are_skipped(self):
        rows = [row("AAA", "BUY", 0, 10, "FILL_RS_MOMENTUM"), row("AAA", "BUY", 10, None, "FILL_RS_MOMENTUM")]
        self.assertEqual(tr.reconstruct(rows)["trades"], [])

    def test_input_order_does_not_matter(self):
        rows = [row("AAA", "BUY", 10, 10, "FILL_RS_MOMENTUM", 0), row("AAA", "SELL", 10, 12, "TARGET_HIT", 3)]
        self.assertEqual(tr.reconstruct(list(reversed(rows)))["trades"][0]["pnl"], 20.0)


class StatsTests(unittest.TestCase):
    def trades(self, pnls, pct=0.05):
        return [{"pnl": p, "pnl_pct": (pct if p > 0 else -pct), "hold_days": 5} for p in pnls]

    def test_headline_numbers(self):
        s = tr.summarize(self.trades([300, -100, -100, -100]))
        self.assertEqual((s["n"], s["wins"], s["losses"]), (4, 1, 3))
        self.assertAlmostEqual(s["win_rate"], 0.25)
        self.assertEqual((s["avg_win"], s["avg_loss"], s["payoff_ratio"]), (300.0, -100.0, 3.0))
        self.assertEqual((s["expectancy"], s["profit_factor"], s["total_pnl"]), (0.0, 1.0, 0.0))

    def test_no_losses_and_no_trades_do_not_divide_by_zero(self):
        s = tr.summarize(self.trades([100, 50]))
        self.assertIsNone(s["profit_factor"])
        self.assertEqual(tr.summarize([]), {"n": 0})

    def test_regime_and_hold_buckets(self):
        self.assertEqual(tr.classify_regime(110, 105, 100), "uptrend")
        self.assertEqual(tr.classify_regime(95, 105, 100), "downtrend")
        self.assertEqual(tr.classify_regime(103, 105, 100), "choppy")
        self.assertEqual(tr.classify_regime(None, 1, 1), "unknown")
        self.assertEqual([tr.hold_bucket(d) for d in (1, 5, 6, 15, 16, 30, 31)],
                         ["1-5 days", "1-5 days", "6-15 days", "6-15 days", "16-30 days", "16-30 days", "over 30 days"])


class ScorecardTests(unittest.TestCase):
    good = {"n": 60, "expectancy": 120.0, "profit_factor": 1.5}

    def test_all_criteria_must_pass(self):
        sc = tr.scorecard(self.good, 400, 12.0, 8.0)
        self.assertTrue(sc["ready"])
        for change in ({"n": 49}, {"expectancy": -1.0}, {"profit_factor": 1.29}, {"profit_factor": None}):
            with self.subTest(change=change):
                self.assertFalse(tr.scorecard({**self.good, **change}, 400, 12.0, 8.0)["ready"])
        self.assertFalse(tr.scorecard(self.good, 300, 12.0, 8.0)["ready"])            # under 12 months
        self.assertFalse(tr.scorecard(self.good, 400, 5.0, 8.0)["ready"])             # lags the index
        self.assertFalse(tr.scorecard(self.good, 400, None, 8.0)["ready"])            # unknown return is not a pass

    def test_a_losing_young_strategy_is_not_ready(self):
        sc = tr.scorecard({"n": 14, "expectancy": -570.0, "profit_factor": 0.2}, 200, -17.3, 3.0)
        self.assertFalse(sc["ready"])
        self.assertEqual(sum(1 for c in sc["criteria"] if c["ok"]), 0)


class AccountReturnTests(unittest.TestCase):
    def test_funded_account_uses_equity_against_deposits(self):
        pct, basis = tr.account_return({"equity": 8200.0, "deposited": 10000.0, "open_count": 3}, 500.0)
        self.assertEqual((round(pct, 1), basis), (-18.0, "equity"))

    def test_empty_account_is_compared_on_realized_results_and_labelled(self):
        # equity 0, nothing open: the money was taken out, so equity vs deposits would wrongly say -100%
        pct, basis = tr.account_return({"equity": 0.0, "deposited": 20000.0, "open_count": 0}, 1400.0)
        self.assertEqual((round(pct, 1), basis), (7.0, "realized_only"))

    def test_open_positions_make_it_an_equity_return_even_if_cash_is_tiny(self):
        self.assertEqual(tr.account_return({"equity": 0.5, "deposited": 100.0, "open_count": 1}, 0.0)[1], "equity")

    def test_no_deposit_figure_is_unknown_not_zero(self):
        self.assertEqual(tr.account_return({"equity": 100.0, "deposited": 0.0, "open_count": 0}, 5.0), (None, "unknown"))
        self.assertEqual(tr.account_return(None, 5.0), (None, "unknown"))

    def test_review_reports_the_basis(self):
        rows = [row("AAA", "BUY", 100, 10, "FILL_RS_MOMENTUM", 0), row("AAA", "SELL", 100, 12, "TARGET_HIT", 4)]
        rv = tr.build_review(rows, account={"equity": 0.0, "deposited": 1000.0, "open_count": 0}, benchmark_pct=3.0)
        self.assertEqual((round(rv["account_return_pct"], 1), rv["account_return_basis"]), (20.0, "realized_only"))
        old = tr.build_review(rows, account_return_pct=-2.0, benchmark_pct=3.0)           # older call style still works
        self.assertEqual((old["account_return_pct"], old["account_return_basis"]), (-2.0, "equity"))


class BuildReviewTests(unittest.TestCase):
    def test_end_to_end_with_a_regime_function(self):
        rows = [row("AAA", "BUY", 100, 10, "FILL_RS_MOMENTUM", 0), row("AAA", "SELL", 100, 8, "STOP_HIT", 4),
                row("BBB", "BUY", 100, 10, "FILL_PULLBACK_EMA20", 1), row("BBB", "SELL", 100, 13, "TARGET_HIT", 9)]
        rv = tr.build_review(rows, regime_fn=lambda d: "uptrend" if d.day < 3 else "choppy",
                             account_return_pct=-2.0, benchmark_pct=3.0)
        self.assertEqual(rv["stats"]["n"], 2)
        self.assertEqual(set(rv["by_setup"]), {"RS_MOMENTUM", "PULLBACK_EMA20"})
        self.assertIn("uptrend", rv["by_regime"])
        self.assertEqual(rv["exits"]["STOP_HIT"]["count"], 1)
        self.assertEqual(rv["worst"][0]["symbol"], "AAA")
        self.assertFalse(rv["scorecard"]["ready"])
        self.assertEqual(rv["span_days"], 9)


if __name__ == "__main__":
    unittest.main()
