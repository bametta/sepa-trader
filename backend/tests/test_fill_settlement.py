"""Matching logged trades to the broker's fills: right fill, no double use, and never a wild guess."""
import unittest
from datetime import datetime, timedelta, timezone

from tests._loader import load

fs = load("fill_settlement")
T0 = datetime(2026, 5, 4, 14, 0, tzinfo=timezone.utc)


def row(i, qty, price, minutes=0, days=0):
    return {"id": i, "qty": qty, "price": price, "created_at": T0 + timedelta(minutes=minutes, days=days)}


def fill(i, qty, price, minutes=0, days=0):
    return {"id": i, "qty": qty, "price": price, "filled_at": T0 + timedelta(minutes=minutes, days=days)}


class MatchTests(unittest.TestCase):
    def test_a_fill_after_the_order_replaces_the_planned_price_and_quantity(self):
        out = fs.plan_settlements([row(1, 100, 50.00)], [fill("a", 100, 50.35, minutes=3)])
        self.assertEqual(out["unmatched"], [])
        c = out["changes"][0]
        self.assertEqual((c["id"], c["old_price"], c["price"], c["qty"]), (1, 50.0, 50.35, 100))

    def test_a_partial_fill_corrects_the_quantity(self):
        c = fs.plan_settlements([row(1, 100, 50.0)], [fill("a", 62, 50.1, minutes=2)])["changes"][0]
        self.assertEqual((c["old_qty"], c["qty"]), (100, 62))

    def test_a_stop_limit_that_triggers_days_later_still_matches(self):
        out = fs.plan_settlements([row(1, 40, 20.0)], [fill("a", 40, 20.2, days=4)])
        self.assertEqual(len(out["changes"]), 1)

    def test_nothing_matches_when_the_fill_is_too_late_too_early_or_too_big(self):
        for f in (fill("late", 100, 50.0, days=11), fill("early", 100, 50.0, minutes=-30), fill("big", 150, 50.0, minutes=1)):
            with self.subTest(f["id"]):
                out = fs.plan_settlements([row(1, 100, 50.0)], [f])
                self.assertEqual((out["changes"], out["unmatched"]), ([], [1]))

    def test_a_wildly_different_price_is_a_different_order(self):
        out = fs.plan_settlements([row(1, 100, 50.0)], [fill("a", 100, 80.0, minutes=1)])        # +60%
        self.assertEqual(out["unmatched"], [1])

    def test_each_fill_is_used_once_and_rows_take_them_in_order(self):
        rows = [row(1, 100, 50.0), row(2, 100, 52.0, days=2)]
        fills = [fill("a", 100, 50.4, minutes=5), fill("b", 100, 52.3, days=2, minutes=5)]
        got = {c["id"]: c["fill_id"] for c in fs.plan_settlements(rows, fills)["changes"]}
        self.assertEqual(got, {1: "a", 2: "b"})

    def test_two_identical_rows_do_not_share_one_fill(self):
        out = fs.plan_settlements([row(1, 100, 50.0), row(2, 100, 50.0, minutes=1)], [fill("a", 100, 50.2, minutes=3)])
        self.assertEqual(([c["id"] for c in out["changes"]], out["unmatched"]), ([1], [2]))

    def test_a_row_with_no_fill_is_left_alone(self):
        out = fs.plan_settlements([row(1, 100, 50.0)], [])
        self.assertEqual((out["changes"], out["unmatched"]), ([], [1]))

    def test_a_fill_that_already_has_its_own_row_is_not_given_away(self):
        """A stop-out is logged from its fill; a T1 partial logged at decision time must not claim that fill."""
        stop_fill = fill("stop", 50, 47.0, minutes=30)
        settled = [{"id": 9, "qty": 50, "created_at": stop_fill["filled_at"]}]
        t1_fill = fill("t1", 50, 55.1, minutes=40)
        out = fs.plan_settlements([row(1, 50, 55.0, minutes=35)], [stop_fill, t1_fill], settled)
        self.assertEqual([c["fill_id"] for c in out["changes"]], ["t1"])
        # the stop fill is only 5 minutes before the T1 row, inside the slack, so without the guard it would be taken.
        # And a row that could only match the already-claimed fill stays unmatched:
        out = fs.plan_settlements([row(1, 50, 47.1, minutes=0)], [stop_fill], settled)
        self.assertEqual(out["unmatched"], [1])

    def test_fill_priced_triggers(self):
        for t in ("STOP_HIT", "TARGET_HIT", "MANUAL", "RECONCILE_BACKFILL", "CORPORATE_ACTION:MA"):
            self.assertTrue(fs.is_fill_priced_trigger(t), t)
        for t in ("FILL_RS_MOMENTUM", "MONDAY_OPEN", "SLOT_REFILL", "T1_PARTIAL", "TIME_STOP", "STAGE2_LOST", None):
            self.assertFalse(fs.is_fill_priced_trigger(t), t)


if __name__ == "__main__":
    unittest.main()
