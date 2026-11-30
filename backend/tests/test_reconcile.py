"""reconcile_db_vs_alpaca: a position older than the 30-day window must not be backfilled again every cycle."""
import types
import unittest
from unittest.mock import MagicMock

from tests._loader import load, sql_stub

STATE = {}


class FakeDB:
    """Answers the two 'open BUY' queries from STATE and records inserts into trade_log."""
    def __init__(self):
        self.inserts = []

    def execute(self, sql, params=None):
        if "INSERT INTO trade_log" in sql:
            self.inserts.append(params["s"])
            STATE["old_open"].add(params["s"])          # the backfilled row now exists, and it is old
            return MagicMock()
        r = MagicMock()
        if "INTERVAL '30 days'" in sql:
            r.fetchall.return_value = [(s,) for s in sorted(STATE["recent_open"])]
        else:
            r.fetchall.return_value = [(s,) for s in sorted(STATE["recent_open"] | STATE["old_open"])]
        return r

    def commit(self):
        pass

    def rollback(self):
        pass


def make_modules():
    alp = types.ModuleType("app.alpaca_client")
    pos = lambda s: types.SimpleNamespace(symbol=s, qty=10, avg_entry_price=50.0)
    alp.get_positions_for_user = lambda db, uid, mode: [pos(s) for s in STATE["alpaca"]]
    alp.find_recent_fills = lambda mode, sym, side, days=7: []
    alp.get_open_orders_by_symbol = lambda mode: {}
    database = types.ModuleType("app.database")
    database.get_setting = database.set_setting = database.get_user_setting = lambda *a, **k: ""
    tg = types.ModuleType("app.telegram_alerts")
    tg.send_sync = lambda *a, **k: None
    pytz = types.ModuleType("pytz")
    pytz.timezone = lambda name: None
    return alp, database, tg, pytz


alp_mod, db_mod, tg_mod, pytz_mod = make_modules()
stubs = {"app.alpaca_client": alp_mod, "app.database": db_mod, "app.telegram_alerts": tg_mod, "pytz": pytz_mod,
         **sql_stub()}
pm = load("position_manager", stubs)
pm.backfill_missing_sells = lambda db, mode: None
pm._resolve_admin_uid = lambda db: 1


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        STATE.update(alpaca={"AAPL"}, recent_open=set(), old_open=set())

    def test_untracked_position_is_backfilled_once_not_every_cycle(self):
        db = FakeDB()
        pm.reconcile_db_vs_alpaca(db, "live", 1)
        pm.reconcile_db_vs_alpaca(db, "live", 1)       # next cycle: the backfilled row is older than 30 days
        pm.reconcile_db_vs_alpaca(db, "live", 1)
        self.assertEqual(db.inserts, ["AAPL"])

    def test_position_that_has_an_old_open_buy_is_not_backfilled_at_all(self):
        STATE["old_open"] = {"AAPL"}
        db = FakeDB()
        result = pm.reconcile_db_vs_alpaca(db, "live", 1)
        self.assertEqual(db.inserts, [])
        self.assertFalse(result["drift"])

    def test_a_truly_untracked_position_is_still_caught(self):
        STATE["alpaca"] = {"AAPL", "MSFT"}
        STATE["old_open"] = {"AAPL"}
        db = FakeDB()
        pm.reconcile_db_vs_alpaca(db, "live", 1)
        self.assertEqual(db.inserts, ["MSFT"])

    def test_recent_buy_missing_at_broker_is_still_reported(self):
        STATE["alpaca"] = set()
        STATE["recent_open"] = {"NVDA"}
        alp_mod.find_recent_fills = lambda mode, sym, side, days=7: [object()]     # a real fill: not a rejected order
        try:
            result = pm.reconcile_db_vs_alpaca(FakeDB(), "live", 1)
        finally:
            alp_mod.find_recent_fills = lambda mode, sym, side, days=7: []
        self.assertEqual(result["missing_in_alpaca"], ["NVDA"])


if __name__ == "__main__":
    unittest.main()
