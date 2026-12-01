"""reconcile_db_vs_alpaca: a held position must never be backfilled again every cycle, however old it is and even
after a partial exit (a later SELL that leaves part of the position open)."""
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from tests._loader import load, sql_stub

NOW = datetime.now(timezone.utc)
STATE = {}


def row(symbol, action, qty, days_ago, trigger="X", mode="live"):
    return {"symbol": symbol, "action": action, "qty": qty, "at": NOW - timedelta(days=days_ago),
            "trigger": trigger, "mode": mode}


class FakeDB:
    """A tiny trade_log: holds real rows, answers the three 'what does the DB think is open' queries with the
    same rules as the SQL, and records inserts so a second cycle sees the first cycle's backfill."""
    def __init__(self, rows=()):
        self.rows = [dict(r) for r in rows]
        self.inserts = []

    def _later_sell(self, r):
        return any(s["symbol"] == r["symbol"] and s["mode"] == r["mode"] and s["action"] == "SELL"
                   and s["at"] > r["at"] for s in self.rows)

    def execute(self, sql, params=None):
        if "INSERT INTO trade_log" in sql:
            self.inserts.append(params["s"])
            self.rows.append({"symbol": params["s"], "action": "BUY", "qty": params["q"],
                              "at": params["ts"] or NOW, "trigger": "RECONCILE_BACKFILL", "mode": params["m"]})
            return MagicMock()
        mode = params["mode"]
        buys = [r for r in self.rows if r["mode"] == mode and r["action"] == "BUY"]
        r = MagicMock()
        if "price_source" in sql:                                     # fill-price settlement: nothing pending here
            r.fetchall.return_value = []
            return r
        if "HAVING" in sql:                                           # net quantity still held
            net = {}
            for t in self.rows:
                if t["mode"] == mode:
                    net[t["symbol"]] = net.get(t["symbol"], 0.0) + (t["qty"] if t["action"] == "BUY" else -t["qty"])
            out = sorted(s for s, q in net.items() if q > 0.0001)
        elif "INTERVAL '30 days'" in sql:                             # recent BUYs with no later SELL
            out = sorted({b["symbol"] for b in buys if b["at"] >= NOW - timedelta(days=30) and not self._later_sell(b)})
        else:                                                          # any-age BUYs with no later SELL
            out = sorted({b["symbol"] for b in buys if not self._later_sell(b)})
        r.fetchall.return_value = [(s,) for s in out]
        return r

    def commit(self):
        pass

    def rollback(self):
        pass


def make_modules():
    alp = types.ModuleType("app.alpaca_client")
    pos = lambda s: types.SimpleNamespace(symbol=s, qty=10, avg_entry_price=50.0)
    alp.get_positions_for_user = lambda db, uid, mode: [pos(s) for s in STATE["alpaca"]]
    alp.find_recent_fills = lambda mode, sym, side, days=7: STATE.get("fills", [])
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


def old_fill(days_ago=120, qty=10, px=50.0):
    """The broker's BUY fill, dated long ago: a backfilled row carries this date, not today's."""
    return types.SimpleNamespace(filled_qty=qty, filled_avg_price=px, filled_at=NOW - timedelta(days=days_ago))


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        STATE.clear()
        STATE.update(alpaca={"AAPL"}, fills=[old_fill()])

    def cycles(self, db, n=3):
        for _ in range(n):
            pm.reconcile_db_vs_alpaca(db, "live", 1)
        return db.inserts

    def test_untracked_position_is_backfilled_once_not_every_cycle(self):
        self.assertEqual(self.cycles(FakeDB()), ["AAPL"])                       # old fill date, three cycles

    def test_position_that_has_an_old_open_buy_is_not_backfilled_at_all(self):
        db = FakeDB([row("AAPL", "BUY", 10, 120)])
        self.assertEqual(self.cycles(db), [])

    def test_partly_sold_position_is_not_backfilled_again_and_again(self):
        """The VSXY bug: BUY 186, then a T1 partial SELL of 93 leaves 93 held. Every BUY has a later SELL, so a
        'no later sell' rule calls the position untracked and adds another BUY every cycle."""
        db = FakeDB([row("AAPL", "BUY", 186, 40), row("AAPL", "SELL", 93, 1, "T1_PARTIAL")])
        self.assertEqual(self.cycles(db), [])

    def test_partly_sold_position_with_old_duplicate_backfills_stays_quiet(self):
        db = FakeDB([row("AAPL", "BUY", 186, 40), row("AAPL", "BUY", 186, 40, "RECONCILE_BACKFILL"),
                     row("AAPL", "SELL", 93, 1, "T1_PARTIAL")])
        self.assertEqual(self.cycles(db), [])

    def test_fully_sold_but_still_held_at_the_broker_is_backfilled_once(self):
        db = FakeDB([row("AAPL", "BUY", 100, 60), row("AAPL", "SELL", 100, 30)])      # net zero, broker still holds
        self.assertEqual(self.cycles(db), ["AAPL"])

    def test_a_truly_untracked_position_is_still_caught(self):
        STATE["alpaca"] = {"AAPL", "MSFT"}
        db = FakeDB([row("AAPL", "BUY", 10, 120)])
        self.assertEqual(self.cycles(db), ["MSFT"])

    def test_recent_buy_missing_at_broker_is_still_reported(self):
        STATE["alpaca"] = set()
        STATE["fills"] = [object()]                                             # a real fill: not a rejected order
        result = pm.reconcile_db_vs_alpaca(FakeDB([row("NVDA", "BUY", 10, 3)]), "live", 1)
        self.assertEqual(result["missing_in_alpaca"], ["NVDA"])

    def test_other_modes_do_not_count(self):
        db = FakeDB([row("AAPL", "BUY", 10, 120, mode="paper")])
        self.assertEqual(self.cycles(db), ["AAPL"])                             # a paper BUY does not cover a live position


if __name__ == "__main__":
    unittest.main()
