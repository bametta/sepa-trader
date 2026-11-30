"""'Where does the next dollar go': priority order, room left, statuses, and what is not eligible or not set."""
import unittest
from datetime import date

from tests._loader import load

wf = load("waterfall")
TODAY = date(2026, 12, 1)


def ira(allowed=7500.0, contributed=1000.0, **kw):
    y = {"allowed": allowed, "contributed": contributed, "deadline": "2027-04-15", "excess": 0.0,
         "monthly_to_fill_by_deadline": 1300.0, "phase_out_note": None, "estimated": False}
    y.update(kw)
    return y


K401 = {"limit": 24500.0, "employee_planned": 24500.0, "room_left": 0.0, "over_by": 0.0, "catch_up_label": None}
HSA_NONE = {"coverage": None, "ytd": 0.0, "age": 38}


def build(**kw):
    args = dict(year=2026, today=TODAY, ira_me=ira(), ira_spouse=None, has_spouse=False, k401=K401, hsa=HSA_NONE)
    args.update(kw)
    return wf.build_waterfall(**args)


def by_key(r):
    return {b["key"]: b for b in r["buckets"]}


class OrderTests(unittest.TestCase):
    def test_buckets_come_in_the_standard_priority_order(self):
        keys = [b["key"] for b in build()["buckets"]]
        self.assertEqual(keys, ["hsa", "ira_me", "ira_spouse", "k401", "k401_after_tax", "taxable"])

    def test_next_dollar_is_the_first_open_tax_advantaged_bucket(self):
        r = build()
        self.assertEqual(r["next"]["key"], "ira_me")
        self.assertEqual(r["next"]["amount"], 6500.0)
        self.assertIn("$6,500", r["next"]["message"])

    def test_hsa_comes_before_the_roth_ira_when_eligible_with_room(self):
        r = build(hsa={"coverage": "family", "ytd": 1000.0, "age": 38})
        self.assertEqual(r["next"]["key"], "hsa")
        self.assertEqual(by_key(r)["hsa"]["room"], 8750.0 - 1000.0)

    def test_falls_through_to_taxable_when_everything_is_full(self):
        r = build(ira_me=ira(contributed=7500.0), ira_spouse=ira(contributed=7500.0), has_spouse=True)
        self.assertEqual(r["next"]["key"], "taxable")
        self.assertEqual(r["total_room"], 0.0)


class SpouseTests(unittest.TestCase):
    def test_spouse_ira_is_not_set_until_turned_on(self):
        self.assertEqual(by_key(build())["ira_spouse"]["status"], "not_set")

    def test_spouse_ira_uses_her_own_ledger_and_limit(self):
        r = build(has_spouse=True, ira_me=ira(contributed=7500.0), ira_spouse=ira(contributed=0.0))
        self.assertEqual(r["next"]["key"], "ira_spouse")
        self.assertEqual(by_key(r)["ira_spouse"]["room"], 7500.0)
        self.assertEqual(by_key(r)["ira_me"]["status"], "full")


class StatusTests(unittest.TestCase):
    def test_full_over_and_blocked(self):
        self.assertEqual(by_key(build(ira_me=ira(contributed=7500.0)))["ira_me"]["status"], "full")
        self.assertEqual(by_key(build(ira_me=ira(contributed=8000.0, excess=500.0)))["ira_me"]["status"], "over")
        blocked = by_key(build(ira_me=ira(allowed=0.0, phase_out_note="MAGI is above the limit.")))["ira_me"]
        self.assertEqual((blocked["status"], blocked["room"]), ("blocked", 0.0))
        self.assertIn("above", blocked["note"])

    def test_blocked_or_unknown_buckets_are_never_the_next_dollar(self):
        r = build(ira_me=ira(allowed=0.0), hsa={"coverage": "none", "ytd": 0, "age": 38})
        self.assertNotEqual(r["next"]["key"], "ira_me")
        self.assertNotEqual(r["next"]["key"], "hsa")

    def test_401k_room_is_the_limit_minus_the_planned_deferral(self):
        k = {**K401, "employee_planned": 20000.0, "room_left": 4500.0}
        b = by_key(build(k401=k, ira_me=ira(contributed=7500.0)))["k401"]
        self.assertEqual((b["status"], b["room"]), ("open", 4500.0))
        self.assertIn("payroll", b["note"])
        over = by_key(build(k401={**K401, "employee_planned": 26000.0, "over_by": 1500.0}))["k401"]
        self.assertEqual((over["status"], over["room"]), ("over", 0.0))

    def test_no_401k_account_is_reported_not_invented(self):
        self.assertEqual(by_key(build(k401=None))["k401"]["status"], "not_set")

    def test_missing_ledger_data_is_unknown_not_zero(self):
        self.assertEqual(by_key(build(ira_me=None))["ira_me"]["status"], "unknown")

    def test_total_room_adds_up_only_the_open_buckets(self):
        r = build(has_spouse=True, ira_spouse=ira(contributed=2500.0), hsa={"coverage": "self", "ytd": 4400.0, "age": 38})
        self.assertEqual(r["total_room"], 6500.0 + 5000.0)


class HsaTests(unittest.TestCase):
    def test_limits_and_catch_up(self):
        self.assertEqual(wf.hsa_limit(2026, "self", 40), 4400.0)
        self.assertEqual(wf.hsa_limit(2026, "family", 40), 8750.0)
        self.assertEqual(wf.hsa_limit(2026, "family", 55), 9750.0)
        self.assertIsNone(wf.hsa_limit(2026, None, 40))
        self.assertIsNone(wf.hsa_limit(2026, "none", 40))

    def test_unknown_coverage_asks_instead_of_guessing(self):
        b = by_key(build())["hsa"]
        self.assertEqual(b["status"], "unknown")
        self.assertIn("VA", b["note"])


if __name__ == "__main__":
    unittest.main()
