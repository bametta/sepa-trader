"""settle_fill_prices: planned prices in trade_log become the broker's real fills, safely and only once."""
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from tests._loader import load, sql_stub

NOW = datetime.now(timezone.utc)
STATE = {}


def r(i, symbol, action, qty, price, days_ago, trigger, source=None, mode="live", minutes_ago=0):
    return {"id": i, "symbol": symbol, "action": action, "qty": qty, "price": price, "trigger": trigger,
            "price_source": source, "mode": mode, "created_at": NOW - timedelta(days=days_ago, minutes=minutes_ago)}


def order(oid, qty, px, days_ago, minutes_ago=0):
    return types.SimpleNamespace(id=oid, filled_qty=qty, filled_avg_price=px,
                                 filled_at=NOW - timedelta(days=days_ago, minutes=minutes_ago))


class FakeDB:
    """A tiny trade_log that answers the settlement queries with the same rules as the SQL."""
    def __init__(self, rows):
        self.rows = [dict(x) for x in rows]
        self.commits = 0

    def by_id(self, i):
        return next(x for x in self.rows if x["id"] == i)

    def execute(self, sql, params=None):
        res = MagicMock()
        if "SELECT id, symbol, action, qty, price, created_at, trigger" in sql:
            cutoff = NOW - timedelta(days=params["d"])
            res.fetchall.return_value = [(x["id"], x["symbol"], x["action"], x["qty"], x["price"], x["created_at"], x["trigger"])
                                         for x in sorted(self.rows, key=lambda x: (x["created_at"], x["id"]))
                                         if x["mode"] == params["mode"] and x["price_source"] is None and x["created_at"] >= cutoff]
        elif "SELECT qty, created_at FROM trade_log" in sql:
            fill_triggers = ("RECONCILE_BACKFILL", "STOP_HIT", "TARGET_HIT", "MANUAL")
            res.fetchall.return_value = [(x["qty"], x["created_at"]) for x in self.rows
                                         if x["mode"] == params["mode"] and x["symbol"] == params["sym"] and x["action"] == params["side"]
                                         and (x["price_source"] == "fill" or x["trigger"] in fill_triggers
                                              or x["trigger"].startswith("CORPORATE_ACTION"))]
        elif "SET price_source = 'fill' WHERE id = ANY" in sql:
            for i in params["ids"]:
                if self.by_id(i)["price_source"] is None:
                    self.by_id(i)["price_source"] = "fill"
        elif "SET price = :p" in sql:
            x = self.by_id(params["id"])
            if x["price_source"] is None:
                x.update(price=params["p"], qty=params["q"], price_source="fill")
        elif "SET price_source = 'plan' WHERE id = ANY" in sql:
            for i in params["ids"]:
                if self.by_id(i)["price_source"] is None:
                    self.by_id(i)["price_source"] = "plan"
        else:
            raise AssertionError("unexpected SQL: " + sql[:80])
        return res

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass


def make_modules():
    alp = types.ModuleType("app.alpaca_client")

    def find_recent_fills(mode, sym, side, days=90):
        if sym in STATE.get("broken", ()):
            raise RuntimeError("broker down")
        return STATE["fills"].get((sym, side), [])
    alp.find_recent_fills = find_recent_fills
    database = types.ModuleType("app.database")
    database.get_setting = database.set_setting = database.get_user_setting = lambda *a, **k: ""
    pytz = types.ModuleType("pytz")
    pytz.timezone = lambda name: None
    return alp, database, pytz


alp_mod, db_mod, pytz_mod = make_modules()
pm = load("position_manager", {"app.alpaca_client": alp_mod, "app.database": db_mod, "pytz": pytz_mod, **sql_stub()})
load("fill_settlement")


class SettleTests(unittest.TestCase):
    def setUp(self):
        STATE.clear()
        STATE["fills"] = {}

    def test_an_entry_logged_at_the_plan_price_gets_the_real_fill_price_and_quantity(self):
        db = FakeDB([r(1, "AAPL", "BUY", 100, 50.00, days_ago=2, trigger="FILL_RS_MOMENTUM")])
        STATE["fills"][("AAPL", "BUY")] = [order("o1", 96, 50.42, days_ago=2, minutes_ago=-4)]      # filled 4 min later
        out = pm.settle_fill_prices(db, "live")
        self.assertEqual((out["settled"], out["unmatched"]), (1, 0))
        x = db.by_id(1)
        self.assertEqual((x["price"], x["qty"], x["price_source"]), (50.42, 96, "fill"))
        self.assertEqual(out["changes"][0]["old_price"], 50.0)

    def test_it_is_idempotent_and_a_second_run_does_nothing(self):
        db = FakeDB([r(1, "AAPL", "BUY", 100, 50.00, 2, "MONDAY_OPEN")])
        STATE["fills"][("AAPL", "BUY")] = [order("o1", 100, 50.3, 2, -3)]
        pm.settle_fill_prices(db, "live")
        before = dict(db.by_id(1))
        out = pm.settle_fill_prices(db, "live")
        self.assertEqual((out["checked"], out["settled"]), (0, 0))
        self.assertEqual(db.by_id(1), before)

    def test_a_t1_partial_gets_its_own_fill_and_never_a_stops_fill(self):
        rows = [r(1, "AAPL", "SELL", 50, 47.0, 1, "STOP_HIT", minutes_ago=30),                 # already from its fill
                r(2, "AAPL", "SELL", 50, 55.0, 1, "T1_PARTIAL", minutes_ago=25)]               # logged at decision time
        db = FakeDB(rows)
        STATE["fills"][("AAPL", "SELL")] = [order("stop", 50, 47.0, 1, 30), order("t1", 50, 55.2, 1, 24)]
        pm.settle_fill_prices(db, "live")
        self.assertEqual((db.by_id(1)["price"], db.by_id(1)["price_source"]), (47.0, "fill"))   # labelled, not re-priced
        self.assertEqual((db.by_id(2)["price"], db.by_id(2)["price_source"]), (55.2, "fill"))

    def test_a_row_with_no_fill_yet_is_left_pending_without_error(self):
        db = FakeDB([r(1, "AAPL", "BUY", 100, 50.0, days_ago=1, trigger="SLOT_REFILL")])
        out = pm.settle_fill_prices(db, "live")
        self.assertEqual((out["unmatched"], out["marked_plan"], db.by_id(1)["price_source"]), (1, 0, None))

    def test_an_old_row_that_never_filled_keeps_its_plan_price_and_is_labelled(self):
        db = FakeDB([r(1, "AAPL", "BUY", 100, 50.0, days_ago=20, trigger="SLOT_REFILL")])
        out = pm.settle_fill_prices(db, "live", since_days=30)
        self.assertEqual((out["marked_plan"], db.by_id(1)["price_source"], db.by_id(1)["price"]), (1, "plan", 50.0))

    def test_a_broker_error_on_one_symbol_does_not_block_the_others(self):
        db = FakeDB([r(1, "AAPL", "BUY", 100, 50.0, 2, "MONDAY_OPEN"), r(2, "MSFT", "BUY", 10, 300.0, 2, "MONDAY_OPEN")])
        STATE["broken"] = {"AAPL"}
        STATE["fills"][("MSFT", "BUY")] = [order("m1", 10, 301.0, 2, -2)]
        out = pm.settle_fill_prices(db, "live")
        self.assertEqual((db.by_id(1)["price_source"], db.by_id(2)["price_source"]), (None, "fill"))
        self.assertEqual(len(out["errors"]), 1)

    def test_dry_run_reports_but_changes_nothing(self):
        db = FakeDB([r(1, "AAPL", "BUY", 100, 50.0, 2, "FILL_RS_MOMENTUM"), r(2, "AAPL", "SELL", 10, 9.0, 1, "STOP_HIT")])
        STATE["fills"][("AAPL", "BUY")] = [order("o1", 100, 50.7, 2, -3)]
        snapshot = [dict(x) for x in db.rows]
        out = pm.settle_fill_prices(db, "live", dry_run=True)
        self.assertEqual((out["settled"], out["changes"][0]["price"]), (1, 50.7))
        self.assertEqual(db.rows, snapshot)
        self.assertEqual(db.commits, 0)

    def test_two_entries_in_one_symbol_take_their_own_fills_in_order(self):
        db = FakeDB([r(1, "AAPL", "BUY", 100, 50.0, 6, "MONDAY_OPEN"), r(2, "AAPL", "BUY", 80, 55.0, 2, "SLOT_REFILL")])
        STATE["fills"][("AAPL", "BUY")] = [order("a", 100, 50.3, 6, -4), order("b", 80, 55.4, 2, -4)]
        pm.settle_fill_prices(db, "live")
        self.assertEqual((db.by_id(1)["price"], db.by_id(2)["price"]), (50.3, 55.4))

    def test_other_modes_are_not_touched(self):
        db = FakeDB([r(1, "AAPL", "BUY", 100, 50.0, 2, "MONDAY_OPEN", mode="paper")])
        STATE["fills"][("AAPL", "BUY")] = [order("o1", 100, 50.3, 2, -3)]
        out = pm.settle_fill_prices(db, "live")
        self.assertEqual((out["checked"], db.by_id(1)["price"], db.by_id(1)["price_source"]), (0, 50.0, None))


if __name__ == "__main__":
    unittest.main()
