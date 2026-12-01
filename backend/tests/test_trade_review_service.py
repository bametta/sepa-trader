"""Review service: broker fills are the default source, the log is the fallback, and the return is deposit-adjusted."""
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from tests._loader import load, sql_stub

T0 = datetime(2026, 5, 4, 14, 0, tzinfo=timezone.utc)
STATE = {}

load("account_pnl")
load("fills_review")
load("trade_review")
fake_db = types.ModuleType("app.database")
fake_db.get_all_user_settings = lambda db, uid: {}
svc = load("trade_review_service", {**sql_stub(), "app.database": fake_db})


class FakeDB:
    def execute(self, sql, params=None):
        res = MagicMock()
        if "FROM broker_fills" in sql:
            res.fetchall.return_value = STATE.get("fills", [])
        elif "FROM trade_log" in sql:
            res.fetchall.return_value = STATE.get("log", [])
        else:
            raise AssertionError("unexpected SQL: " + sql[:60])
        return res


def fill_row(symbol, side, qty, price, minutes, otype=None, order=None):
    return (symbol, side, qty, price, T0 + timedelta(minutes=minutes), otype, T0 + timedelta(hours=1), order)


def log_row(i, symbol, action, qty, price, trigger, minutes):
    return (i, symbol, action, qty, price, trigger, T0 + timedelta(minutes=minutes), None)


class ReviewSourceTests(unittest.TestCase):
    def setUp(self):
        STATE.clear()
        svc._index_context = lambda first: ((lambda d: "uptrend"), 3.0, "choppy")
        svc._account = lambda db, uid, mode, is_admin: {}
        # one logged winner; the broker also traded a loser the log never saw
        STATE["log"] = [log_row(1, "WIN", "BUY", 100, 10.0, "FILL_RS_MOMENTUM", 0),
                        log_row(2, "WIN", "SELL", 100, 12.0, "TARGET_HIT", 60)]
        STATE["fills"] = [fill_row("WIN", "buy", 100, 10.0, 2), fill_row("WIN", "sell", 100, 12.0, 60, "limit"),
                          fill_row("LOSE", "buy", 100, 10.0, 120), fill_row("LOSE", "sell", 100, 8.0, 180, "stop")]

    def test_auto_prefers_the_broker_and_reports_what_the_log_missed(self):
        out = svc.review(FakeDB(), 1, "live")
        self.assertEqual((out["source"], out["stats"]["n"], out["stats"]["total_pnl"]), ("broker_fills", 2, 0.0))
        self.assertEqual((out["coverage"]["trades_not_in_log"], out["coverage"]["pnl_not_in_log"]), (1, -200.0))
        self.assertIsNotNone(out["fills_synced_at"])

    def test_the_log_view_is_still_available_and_says_so(self):
        out = svc.review(FakeDB(), 1, "live", source="log")
        self.assertEqual((out["source"], out["stats"]["n"], out["stats"]["total_pnl"]), ("trade_log", 1, 200.0))
        self.assertTrue(out["fills_available"])
        self.assertNotIn("coverage", out)

    def test_without_stored_fills_it_falls_back_to_the_log(self):
        STATE["fills"] = []
        out = svc.review(FakeDB(), 1, "live")
        self.assertEqual((out["source"], out["stats"]["n"]), ("trade_log", 1))
        self.assertFalse(out["fills_available"] is True)

    def test_nothing_anywhere_is_an_empty_review(self):
        STATE["fills"], STATE["log"] = [], []
        self.assertEqual(svc.review(FakeDB(), 1, "live"), {"mode": "live", "empty": True})

    def test_broker_source_with_no_fills_also_falls_back_rather_than_showing_nothing(self):
        STATE["fills"] = []
        self.assertEqual(svc.review(FakeDB(), 1, "paper", source="broker")["source"], "trade_log")


class ReturnTests(unittest.TestCase):
    def setUp(self):
        STATE.clear()
        svc._index_context = lambda first: ((lambda d: "uptrend"), 3.0, "choppy")
        STATE["log"] = [log_row(1, "WIN", "BUY", 100, 10.0, "FILL_RS_MOMENTUM", 0),
                        log_row(2, "WIN", "SELL", 100, 12.0, "TARGET_HIT", 60)]
        STATE["fills"] = [fill_row("WIN", "buy", 100, 10.0, 2), fill_row("WIN", "sell", 100, 12.0, 60, "limit")]

    def test_the_return_is_the_deposit_adjusted_one_when_the_broker_has_transfer_records(self):
        svc._account = lambda db, uid, mode, is_admin: {"equity": 0.0, "deposited": 99999.0, "open_count": 0,
                                                         "pnl": {"return_pct": 3.33, "total_pnl": 400.0}}
        out = svc.review(FakeDB(), 1, "live")
        self.assertEqual((out["account_return_pct"], out["account_return_basis"]), (3.33, "broker_cashflows"))

    def test_without_transfer_records_the_old_basis_is_used(self):
        svc._account = lambda db, uid, mode, is_admin: {"equity": 9000.0, "deposited": 10000.0, "open_count": 1, "pnl": None}
        out = svc.review(FakeDB(), 1, "live")
        self.assertEqual(out["account_return_basis"], "equity")
        self.assertAlmostEqual(out["account_return_pct"], -10.0)


if __name__ == "__main__":
    unittest.main()
