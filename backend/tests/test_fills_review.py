"""Broker fills -> post-mortem rows: the broker decides WHAT happened, the bot's log only says WHY."""
import unittest
from datetime import datetime, timedelta, timezone

from tests._loader import load

tr = load("trade_review")
fr = load("fills_review")
T0 = datetime(2026, 5, 4, 14, 0, tzinfo=timezone.utc)


def fill(symbol, side, qty, price, minutes=0, days=0, otype=None):
    return {"symbol": symbol, "side": side, "qty": qty, "price": price,
            "filled_at": T0 + timedelta(days=days, minutes=minutes), "order_type": otype}


def log(symbol, action, trigger, minutes=0, days=0):
    return {"symbol": symbol, "action": action, "trigger": trigger, "created_at": T0 + timedelta(days=days, minutes=minutes)}


class SetupTests(unittest.TestCase):
    def test_an_entry_takes_its_setup_from_the_log_row_that_placed_it(self):
        rows = fr.rows_from_fills([fill("AAA", "buy", 10, 5.0, minutes=3)], [log("AAA", "BUY", "FILL_RS_MOMENTUM")])
        self.assertEqual(rows[0]["trigger"], "FILL_RS_MOMENTUM")

    def test_a_stop_limit_that_filled_days_later_still_finds_its_row(self):
        rows = fr.rows_from_fills([fill("AAA", "buy", 10, 5.0, days=4)], [log("AAA", "BUY", "MONDAY_OPEN")])
        self.assertEqual(rows[0]["trigger"], "MONDAY_OPEN")

    def test_the_latest_earlier_row_wins_and_later_rows_are_ignored(self):
        logs = [log("AAA", "BUY", "FILL_OLD", days=-5), log("AAA", "BUY", "FILL_NEW", days=-1), log("AAA", "BUY", "FILL_LATER", days=3)]
        self.assertEqual(fr.rows_from_fills([fill("AAA", "buy", 10, 5.0)], logs)[0]["trigger"], "FILL_NEW")

    def test_nothing_in_the_log_means_unlogged_never_dropped(self):
        rows = fr.rows_from_fills([fill("ZZZ", "buy", 10, 5.0)], [log("AAA", "BUY", "FILL_RS_MOMENTUM")])
        self.assertEqual((len(rows), rows[0]["trigger"]), (1, fr.UNLOGGED))

    def test_bookkeeping_rows_say_nothing_about_the_setup(self):
        logs = [log("AAA", "BUY", "RECONCILE_BACKFILL", minutes=-1), log("AAA", "BUY", "STOP_HIT", minutes=-1)]
        self.assertEqual(fr.rows_from_fills([fill("AAA", "buy", 10, 5.0)], logs)[0]["trigger"], fr.UNLOGGED)

    def test_another_symbols_row_is_never_used(self):
        self.assertEqual(fr.rows_from_fills([fill("AAA", "buy", 1, 5.0)], [log("BBB", "BUY", "FILL_X")])[0]["trigger"], fr.UNLOGGED)


class ExitTests(unittest.TestCase):
    def exit_of(self, otype, logs=(), minutes=0):
        return fr.rows_from_fills([fill("AAA", "sell", 5, 6.0, minutes=minutes, otype=otype)], list(logs))[0]["trigger"]

    def test_order_type_tells_a_stop_from_a_target(self):
        self.assertEqual((self.exit_of("stop"), self.exit_of("stop_limit"), self.exit_of("trailing_stop")), ("STOP_HIT",) * 3)
        self.assertEqual(self.exit_of("limit"), "TARGET_HIT")

    def test_a_market_exit_takes_the_rule_that_asked_for_it_from_the_log(self):
        self.assertEqual(self.exit_of("market", [log("AAA", "SELL", "T1_PARTIAL", minutes=-2)]), "T1_PARTIAL")
        self.assertEqual(self.exit_of("market", [log("AAA", "SELL", "TIME_STOP", minutes=-2)]), "TIME_STOP")

    def test_a_market_exit_with_no_log_row_is_a_plain_market_exit(self):
        self.assertEqual(self.exit_of("market"), "MARKET_EXIT")
        self.assertEqual(self.exit_of("market", [log("AAA", "SELL", "T1_PARTIAL", days=3)]), "MARKET_EXIT")     # too far away

    def test_an_unknown_order_type_is_labelled_unknown(self):
        self.assertEqual(self.exit_of(None), "UNKNOWN_EXIT")

    def test_rows_come_back_in_time_order_marked_as_fills(self):
        rows = fr.rows_from_fills([fill("AAA", "sell", 5, 6.0, minutes=30, otype="limit"), fill("AAA", "buy", 5, 5.0)], [])
        self.assertEqual([r["action"] for r in rows], ["BUY", "SELL"])
        self.assertTrue(all(r["price_source"] == "fill" for r in rows))


class PartialFillTests(unittest.TestCase):
    """One order filled in pieces is one decision, not several trades."""
    def test_pieces_of_one_order_become_one_fill_with_a_weighted_price(self):
        pieces = [{**fill("AAA", "buy", 60, 10.0, minutes=0), "order_id": "o1"},
                  {**fill("AAA", "buy", 40, 10.5, minutes=2), "order_id": "o1"}]
        merged = fr.merge_partial_fills(pieces)
        self.assertEqual(len(merged), 1)
        self.assertEqual((merged[0]["qty"], round(merged[0]["price"], 4)), (100, 10.2))
        self.assertEqual(merged[0]["filled_at"], T0)                                  # an entry keeps its first time

    def test_an_exit_keeps_its_last_time(self):
        pieces = [{**fill("AAA", "sell", 30, 12.0, minutes=5, otype="stop"), "order_id": "s1"},
                  {**fill("AAA", "sell", 70, 11.0, minutes=9, otype="stop"), "order_id": "s1"}]
        self.assertEqual(fr.merge_partial_fills(pieces)[0]["filled_at"], T0 + timedelta(minutes=9))

    def test_different_orders_and_fills_without_an_order_id_stay_separate(self):
        fills = [{**fill("AAA", "buy", 10, 5.0, minutes=0), "order_id": "o1"}, {**fill("AAA", "buy", 10, 5.0, minutes=1), "order_id": "o2"},
                 fill("AAA", "buy", 10, 5.0, minutes=2), fill("AAA", "buy", 10, 5.0, minutes=3)]
        self.assertEqual(len(fr.merge_partial_fills(fills)), 4)

    def test_a_partly_filled_entry_is_one_trade_in_the_review(self):
        fills = [{**fill("AAA", "buy", 60, 10.0, minutes=0), "order_id": "o1"}, {**fill("AAA", "buy", 40, 10.0, minutes=2), "order_id": "o1"},
                 {**fill("AAA", "sell", 100, 12.0, days=2, otype="limit"), "order_id": "o2"}]
        trades = tr.reconstruct(fr.rows_from_fills(fills, []))["trades"]
        self.assertEqual((len(trades), trades[0]["qty"], trades[0]["pnl"]), (1, 100, 200.0))

    def test_merging_never_changes_total_quantity_or_money(self):
        fills = [{**fill("AAA", "buy", 33, 10.0, minutes=0), "order_id": "o1"}, {**fill("AAA", "buy", 67, 10.9, minutes=1), "order_id": "o1"},
                 {**fill("AAA", "sell", 100, 11.5, days=1, otype="limit"), "order_id": "o2"}]
        merged = fr.merge_partial_fills(fills)
        self.assertAlmostEqual(sum(f["qty"] * f["price"] for f in merged if f["side"] == "buy"), 33 * 10.0 + 67 * 10.9)
        self.assertEqual(sum(f["qty"] for f in merged if f["side"] == "buy"), 100)


class EndToEndTests(unittest.TestCase):
    """The shape of the real problem: the log knew the winners and missed fast losers the broker traded."""
    def scenario(self):
        fills, logs = [], []
        for i, sym in enumerate(("W1", "W2", "W3")):                      # logged winners
            d = i * 2
            logs.append(log(sym, "BUY", "FILL_PULLBACK_EMA20", days=d))
            fills += [fill(sym, "buy", 100, 10.0, days=d, minutes=2), fill(sym, "sell", 100, 13.0, days=d + 3, otype="limit")]
        logs.append(log("L1", "BUY", "FILL_RS_MOMENTUM", days=1))             # a logged loser
        fills += [fill("L1", "buy", 100, 10.0, days=1, minutes=2), fill("L1", "sell", 100, 9.0, days=2, otype="stop")]
        for sym in ("X1", "X2", "X3"):                                    # losers the bot never logged
            fills += [fill(sym, "buy", 100, 10.0, days=8), fill(sym, "sell", 100, 9.0, days=9, otype="stop")]
        return fills, logs

    def test_the_broker_view_includes_the_trades_the_log_missed(self):
        fills, logs = self.scenario()
        rows = fr.rows_from_fills(fills, logs)
        trades = tr.reconstruct(rows)["trades"]
        self.assertEqual(len(trades), 7)
        broker = tr.summarize(trades)
        self.assertEqual((broker["n"], broker["total_pnl"], broker["wins"]), (7, 3 * 300 - 100 - 3 * 100, 3))
        log_only = tr.summarize([t for t in trades if t["symbol"] in {r["symbol"] for r in logs}])
        self.assertGreater(log_only["total_pnl"], broker["total_pnl"])           # the log alone flatters the strategy
        self.assertGreater(log_only["profit_factor"], broker["profit_factor"])

    def test_coverage_counts_what_the_log_never_saw(self):
        fills, logs = self.scenario()
        trades = tr.reconstruct(fr.rows_from_fills(fills, logs))["trades"]
        c = fr.coverage(trades, fills, logs)
        self.assertEqual((c["trades"], c["trades_not_in_log"], c["wins_not_in_log"], c["pnl_not_in_log"]), (7, 3, 0, -300.0))
        self.assertEqual((c["symbols"], c["symbols_not_in_log"], c["fills"]), (7, 3, 14))

    def test_setups_are_attributed_for_logged_trades_and_flagged_for_the_rest(self):
        fills, logs = self.scenario()
        trades = {t["symbol"]: t for t in tr.reconstruct(fr.rows_from_fills(fills, logs))["trades"]}
        self.assertEqual(trades["W1"]["setup"], "PULLBACK_EMA20")
        self.assertEqual(trades["X1"]["setup"], "not in the bot's log")
        self.assertEqual(trades["W1"]["exit_reason"], "TARGET_HIT")
        self.assertEqual(trades["X1"]["exit_reason"], "STOP_HIT")

    def test_data_quality_does_not_call_broker_prices_planned(self):
        fills, logs = self.scenario()
        self.assertEqual(tr.reconstruct(fr.rows_from_fills(fills, logs))["quality"]["plan_priced"], 0)


if __name__ == "__main__":
    unittest.main()
