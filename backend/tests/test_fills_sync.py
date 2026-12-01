"""Broker fills ledger: normalising, incremental paging, idempotent storage, order types, and failing safe."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from tests._loader import load, sql_stub

fs = load("fills_sync", sql_stub())
T0 = datetime(2026, 5, 4, 14, 0, tzinfo=timezone.utc)


def act(i, symbol="AAA", side="buy", qty="10", price="5.00", minutes=0, order="o1"):
    return {"id": str(i), "activity_type": "FILL", "symbol": symbol, "side": side, "qty": qty, "price": price,
            "transaction_time": (T0 + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.123Z"),
            "order_id": order}


class NormalizeTests(unittest.TestCase):
    def test_a_good_fill_becomes_a_row(self):
        n = fs.normalize_activity(act(1, symbol="aaa", qty="12.5", price="4.25"))
        self.assertEqual((n["activity_id"], n["symbol"], n["side"], n["qty"], n["price"], n["order_id"]),
                         ("1", "AAA", "buy", 12.5, 4.25, "o1"))
        self.assertEqual(n["filled_at"].tzinfo is not None, True)

    def test_unusable_activities_are_dropped_not_fatal(self):
        bad = [act(1, side="short"), act(2, qty="0"), act(3, price="-1"), act(4, qty="x"), {"id": "5"},
               {**act(6), "transaction_time": "garbage"}, {**act(7), "id": ""}, {**act(8), "symbol": ""}]
        for a in bad:
            with self.subTest(a=a.get("id")):
                self.assertIsNone(fs.normalize_activity(a))

    def test_an_order_id_is_optional(self):
        self.assertIsNone(fs.normalize_activity({**act(1), "order_id": None})["order_id"])


class FakeClient:
    def __init__(self, activities=(), orders=None, fail_on=()):
        self.activities, self.orders, self.fail_on, self.calls = list(activities), orders or {}, set(fail_on), []

    def get(self, path, params=None):
        self.calls.append((path, dict(params or {})))
        if path == "/account/activities":
            if "activities" in self.fail_on:
                raise RuntimeError("broker down")
            rows = self.activities
            if params.get("page_token"):
                rows = rows[next(i for i, r in enumerate(rows) if r["id"] == params["page_token"]) + 1:]
            return rows[:params["page_size"]]
        oid = path.rsplit("/", 1)[1]
        if oid in self.fail_on:
            raise RuntimeError("lookup failed")
        return self.orders.get(oid, {})


class FetchTests(unittest.TestCase):
    def test_first_run_has_no_time_filter_and_follows_paging(self):
        many = [act(i, minutes=i) for i in range(250)]
        c = FakeClient(many)
        out = fs.fetch_fills(c, None)
        self.assertEqual(len(out), 250)
        self.assertTrue(all("after" not in p for _, p in c.calls))
        self.assertEqual(len(c.calls), 3)                                   # 100 + 100 + 50
        self.assertEqual(c.calls[1][1]["page_token"], "99")

    def test_later_runs_ask_only_for_new_fills_with_an_overlap(self):
        c = FakeClient([act(1)])
        fs.fetch_fills(c, T0)
        self.assertEqual(c.calls[0][1]["after"], "2026-05-02T14:00:00Z")      # last fill minus the 2-day overlap

    def test_non_fills_are_filtered_out(self):
        out = fs.fetch_fills(FakeClient([act(1), {"id": "2", "activity_type": "FEE", "net_amount": "-1"}, act(3)]), None)
        self.assertEqual([r["activity_id"] for r in out], ["1", "3"])


class FakeDB:
    """A tiny broker_fills table."""
    def __init__(self):
        self.rows, self.commits, self.rollbacks = {}, 0, 0

    def execute(self, sql, params=None):
        res = MagicMock()
        if "SELECT MAX(filled_at)" in sql:
            ts = [r["filled_at"] for r in self.rows.values() if (r["user_id"], r["mode"]) == (params["u"], params["m"])]
            res.scalar.return_value = max(ts) if ts else None
        elif "INSERT INTO broker_fills" in sql:
            key = (params["u"], params["m"], params["aid"])
            if key in self.rows:
                res.rowcount = 0
            else:
                self.rows[key] = {"user_id": params["u"], "mode": params["m"], "order_id": params["oid"], "order_type": None,
                                  "order_class": None, "filled_at": params["at"], "symbol": params["sym"], "side": params["side"]}
                res.rowcount = 1
        elif "SELECT DISTINCT order_id" in sql:
            ids = sorted({r["order_id"] for r in self.rows.values() if r["order_type"] is None and r["order_id"]})
            res.fetchall.return_value = [(i,) for i in ids[:params["n"]]]
        elif "UPDATE broker_fills SET order_type" in sql:
            for r in self.rows.values():
                if r["order_id"] == params["o"]:
                    r["order_type"], r["order_class"] = params["t"], params["c"]
        else:
            raise AssertionError("unexpected SQL: " + sql[:70])
        return res

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class StoreTests(unittest.TestCase):
    def test_storing_twice_adds_nothing(self):
        db, fills = FakeDB(), [fs.normalize_activity(act(1)), fs.normalize_activity(act(2, minutes=1))]
        self.assertEqual(fs.store_fills(db, 1, "live", fills), 2)
        self.assertEqual(fs.store_fills(db, 1, "live", fills), 0)
        self.assertEqual(len(db.rows), 2)

    def test_accounts_and_modes_do_not_collide(self):
        db, f = FakeDB(), [fs.normalize_activity(act(1))]
        fs.store_fills(db, 1, "live", f)
        fs.store_fills(db, 1, "paper", f)
        fs.store_fills(db, 2, "live", f)
        self.assertEqual(len(db.rows), 3)


class OrderTypeTests(unittest.TestCase):
    def test_one_lookup_per_order_sets_type_and_class_on_all_its_fills(self):
        db = FakeDB()
        fs.store_fills(db, 1, "live", [fs.normalize_activity(act(1, order="oA")), fs.normalize_activity(act(2, order="oA", minutes=1)),
                                       fs.normalize_activity(act(3, order="oB", minutes=2))])
        c = FakeClient(orders={"oA": {"order_type": "stop", "order_class": "bracket"}, "oB": {"type": "market"}})
        self.assertEqual(fs.resolve_order_types(db, c, 1, "live"), 2)
        self.assertEqual(sorted((r["order_id"], r["order_type"]) for r in db.rows.values()),
                         [("oA", "stop"), ("oA", "stop"), ("oB", "market")])
        self.assertEqual(fs.resolve_order_types(db, c, 1, "live"), 0)                # nothing left to look up

    def test_a_failed_lookup_is_skipped_and_retried_next_time(self):
        db = FakeDB()
        fs.store_fills(db, 1, "live", [fs.normalize_activity(act(1, order="bad")), fs.normalize_activity(act(2, order="ok", minutes=1))])
        c = FakeClient(orders={"ok": {"order_type": "limit"}}, fail_on=["bad"])
        self.assertEqual(fs.resolve_order_types(db, c, 1, "live"), 1)
        left = [r for r in db.rows.values() if r["order_type"] is None]
        self.assertEqual([r["order_id"] for r in left], ["bad"])


class SyncTests(unittest.TestCase):
    def test_a_full_sync_then_an_incremental_one(self):
        db = FakeDB()
        c = FakeClient([act(1, order="o1"), act(2, side="sell", price="6", minutes=30, order="o2")],
                       orders={"o1": {"order_type": "stop_limit"}, "o2": {"order_type": "limit"}})
        out = fs.sync_account(db, c, 1, "live")
        self.assertEqual((out["fetched"], out["inserted"], out["typed"], out["error"]), (2, 2, 2, None))
        c.activities.append(act(3, minutes=60, order="o3"))
        out = fs.sync_account(db, c, 1, "live")
        self.assertEqual(out["inserted"], 1)                                   # the overlap re-read the first two: ignored
        self.assertEqual(len(db.rows), 3)

    def test_a_broker_error_is_reported_and_rolled_back_not_raised(self):
        db = FakeDB()
        out = fs.sync_account(db, FakeClient([act(1)], fail_on=["activities"]), 1, "live")
        self.assertIn("broker down", out["error"])
        self.assertEqual((out["inserted"], db.rollbacks, len(db.rows)), (0, 1, 0))


if __name__ == "__main__":
    unittest.main()
