"""Log-gap watch: one alert per missing entry, never repeated, urgent only for the live account."""
import json
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from tests._loader import load, sql_stub

NOW = datetime(2026, 6, 10, 20, 0, tzinfo=timezone.utc)
SETTINGS = {}

load("fills_review")
fake_db = types.ModuleType("app.database")
fake_db.get_user_setting = lambda db, k, d="", u=None: SETTINGS.get((u, k), d)
fake_db.set_user_setting = lambda db, k, v, u: SETTINGS.__setitem__((u, k), v)
cw = load("coverage_watch", {**sql_stub(), "app.database": fake_db})


def fill(symbol, hours_ago, qty=100, price=10.0, side="buy", order=None):
    return {"symbol": symbol, "side": side, "qty": qty, "price": price, "filled_at": NOW - timedelta(hours=hours_ago),
            "order_id": order or f"o-{symbol}-{hours_ago}"}


def log(symbol, hours_ago, trigger="FILL_RS_MOMENTUM", action="BUY"):
    return {"symbol": symbol, "action": action, "trigger": trigger, "created_at": NOW - timedelta(hours=hours_ago)}


class MissingTests(unittest.TestCase):
    def test_a_logged_entry_is_not_a_gap(self):
        self.assertEqual(cw.missing_entries([fill("AAA", 5)], [log("AAA", 5.1)], NOW), [])

    def test_an_entry_with_no_log_row_is_a_gap(self):
        out = cw.missing_entries([fill("AAA", 5)], [log("BBB", 5)], NOW)
        self.assertEqual([(g["symbol"], g["backfilled"]) for g in out], [("AAA", False)])

    def test_a_later_reconcile_backfill_is_still_a_gap_but_says_so(self):
        out = cw.missing_entries([fill("AAA", 5)], [log("AAA", 1, "RECONCILE_BACKFILL")], NOW)
        self.assertEqual([(g["symbol"], g["backfilled"]) for g in out], [("AAA", True)])

    def test_brand_new_fills_get_a_grace_period_and_old_ones_are_ignored(self):
        fills = [fill("NEW", 0.2), fill("OLD", 24 * 6), fill("OK", 3)]
        self.assertEqual([g["symbol"] for g in cw.missing_entries(fills, [], NOW)], ["OK"])

    def test_sells_are_never_gaps(self):
        self.assertEqual(cw.missing_entries([fill("AAA", 5, side="sell")], [], NOW), [])

    def test_the_pieces_of_one_order_are_one_gap(self):
        fills = [fill("AAA", 5, 60, order="o1"), fill("AAA", 4.9, 40, order="o1")]
        out = cw.missing_entries(fills, [], NOW)
        self.assertEqual((len(out), out[0]["qty"]), (1, 100))

    def test_the_message_names_each_entry_and_how_it_was_found(self):
        gaps = cw.missing_entries([fill("AAA", 5), fill("BBB", 6)], [log("BBB", 1, "RECONCILE_BACKFILL")], NOW)
        msg = cw.alert_text("live", gaps)
        self.assertIn("LOG GAP [LIVE]", msg)
        self.assertIn("2 entries", msg)
        self.assertIn("AAA: 100 @ $10.00", msg)
        self.assertIn("no trace in the log", msg)
        self.assertIn("noticed it later via reconcile", msg)
        self.assertIn("1 entry", cw.alert_text("paper", gaps[:1]))


class FakeDB:
    def __init__(self, accounts, fills, log_rows):
        self.accounts, self.fills, self.log_rows, self.commits = accounts, fills, log_rows, 0

    def execute(self, sql, params=None):
        res = MagicMock()
        if "SELECT DISTINCT user_id, mode FROM broker_fills" in sql:
            res.fetchall.return_value = self.accounts
        elif "FROM broker_fills" in sql:
            res.fetchall.return_value = [(f["symbol"], f["side"], f["qty"], f["price"], f["filled_at"], f["order_id"])
                                         for f in self.fills if params["m"] == self.mode_of(params)]
        elif "FROM trade_log" in sql:
            res.fetchall.return_value = [(r["symbol"], r["action"], r["trigger"], r["created_at"]) for r in self.log_rows]
        else:
            raise AssertionError("unexpected SQL: " + sql[:60])
        return res

    def mode_of(self, params):
        return params["m"]

    def commit(self):
        self.commits += 1


class RunTests(unittest.TestCase):
    def setUp(self):
        SETTINGS.clear()
        self.sent = []
        self.notify = lambda msg, level: self.sent.append((level, msg))

    def test_a_gap_alerts_once_and_is_not_repeated_on_the_next_run(self):
        db = FakeDB([(1, "live")], [fill("AAA", 5)], [])
        self.assertEqual(cw.run_watch(db, self.notify, NOW), [{"uid": 1, "mode": "live", "gaps": 1}])
        self.assertEqual(cw.run_watch(db, self.notify, NOW + timedelta(days=1)), [])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], "URGENT")

    def test_a_new_gap_later_alerts_again_without_repeating_the_old_one(self):
        db = FakeDB([(1, "live")], [fill("AAA", 5)], [])
        cw.run_watch(db, self.notify, NOW)
        db.fills.append(fill("BBB", 30))
        cw.run_watch(db, self.notify, NOW + timedelta(hours=30))
        self.assertEqual(len(self.sent), 2)
        self.assertIn("BBB", self.sent[1][1])
        self.assertNotIn("AAA", self.sent[1][1])

    def test_paper_gaps_are_informational_not_urgent(self):
        cw.run_watch(FakeDB([(1, "paper")], [fill("AAA", 5)], []), self.notify, NOW)
        self.assertEqual(self.sent[0][0], "INFO")

    def test_nothing_missing_sends_nothing(self):
        db = FakeDB([(1, "live")], [fill("AAA", 5)], [log("AAA", 5.1)])
        self.assertEqual(cw.run_watch(db, self.notify, NOW), [])
        self.assertEqual(self.sent, [])

    def test_a_corrupt_remembered_list_does_not_break_the_watch(self):
        SETTINGS[(1, "coverage_alerted_live")] = "not json"
        cw.run_watch(FakeDB([(1, "live")], [fill("AAA", 5)], []), self.notify, NOW)
        self.assertEqual(len(self.sent), 1)

    def test_the_remembered_list_is_capped(self):
        SETTINGS[(1, "coverage_alerted_live")] = json.dumps([f"old{i}" for i in range(400)])
        cw.run_watch(FakeDB([(1, "live")], [fill("AAA", 5)], []), self.notify, NOW)
        self.assertEqual(len(json.loads(SETTINGS[(1, "coverage_alerted_live")])), cw.REMEMBER)


if __name__ == "__main__":
    unittest.main()
