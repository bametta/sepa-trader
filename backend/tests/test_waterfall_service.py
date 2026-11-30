"""Waterfall service: the small inputs, and gathering room from the ledgers and the 401(k) plan (with fakes)."""
import types
import unittest
from datetime import date
from unittest.mock import MagicMock

from tests._loader import load

STORE = {}
CALLS = {}
TODAY = date(2026, 12, 1)


def year_entry(allowed=7500.0, contributed=0.0):
    return {"year": 2026, "allowed": allowed, "contributed": contributed, "deadline": "2027-04-15", "excess": 0.0,
            "monthly_to_fill_by_deadline": 1000.0, "phase_out_note": None, "estimated": False}


LEDGERS = {"me": {"years": [year_entry(contributed=935.0)], "ledger": [{"amount": 935.0}]},
           "spouse": {"years": [year_entry(contributed=0.0)], "ledger": []}}


def fake_modules():
    db = types.ModuleType("app.database")
    db.get_user_setting = lambda d, k, default="", u=None: STORE.get(k, default)
    db.set_user_setting = lambda d, k, v, u: STORE.__setitem__(k, v)
    ic = types.ModuleType("app.ira_contributions")
    ic.summary = lambda d, uid, today=None, owner="me": LEDGERS[owner]
    sv = types.ModuleType("app.savings")
    sv.ACCOUNTS = []
    sv.load_accounts = lambda d, uid: sv.ACCOUNTS

    def build_summary(accounts, prices, today, birth_year=None, spouse_birth_year=None):
        CALLS["accounts_passed"] = [a["id"] for a in accounts]
        CALLS["births"] = (birth_year, spouse_birth_year)
        defs = []
        for owner in ("me", "spouse"):                      # the limit is per person, like the real plan_deferrals
            planned = sum(a["annual_contribution"] for a in accounts
                          if a["account_type"] == "roth_401k" and a["owner"] == owner)
            if planned:
                defs.append({"provider": "Principal", "owner": owner, "limit": 24500.0, "employee_planned": planned,
                             "over_by": 0.0, "room_left": 24500.0 - planned, "catch_up_label": None})
        return {"deferrals": defs}
    sv.build_summary = build_summary
    return db, ic, sv


db_mod, ic_mod, sv_mod = fake_modules()
load("waterfall")
svc = load("waterfall_service", {"app.database": db_mod, "app.ira_contributions": ic_mod, "app.savings": sv_mod})


def acct(i, owner, atype, contribution=0.0):
    return {"id": i, "owner": owner, "account_type": atype, "annual_contribution": contribution, "provider": "P", "name": f"acct{i}"}


class InputTests(unittest.TestCase):
    def setUp(self):
        STORE.clear()

    def test_defaults_and_roundtrip(self):
        self.assertEqual(svc.get_inputs(MagicMock(), 1, TODAY),
                         {"has_spouse": False, "spouse_birth_year": None, "hsa_coverage": None, "hsa_ytd": 0.0})
        out = svc.set_inputs(MagicMock(), 1, has_spouse=True, spouse_birth_year=1990, hsa_coverage="family",
                             hsa_ytd=1500.0, today=TODAY)
        self.assertEqual((out["has_spouse"], out["spouse_birth_year"], out["hsa_coverage"], out["hsa_ytd"]),
                         (True, 1990, "family", 1500.0))

    def test_invalid_values_are_rejected_and_write_nothing(self):
        for kw in ({"spouse_birth_year": 1800}, {"spouse_birth_year": 2020}, {"hsa_coverage": "gold"},
                   {"hsa_ytd": -1}, {"hsa_ytd": 99999}):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                svc.set_inputs(MagicMock(), 1, today=TODAY, **kw)
        self.assertEqual(STORE, {})

    def test_hsa_year_to_date_resets_in_a_new_year(self):
        svc.set_inputs(MagicMock(), 1, hsa_ytd=1500.0, today=TODAY)
        self.assertEqual(svc.get_inputs(MagicMock(), 1, TODAY)["hsa_ytd"], 1500.0)
        self.assertEqual(svc.get_inputs(MagicMock(), 1, date(2027, 1, 5))["hsa_ytd"], 0.0)


class BuildTests(unittest.TestCase):
    def setUp(self):
        STORE.clear()
        sv_mod.ACCOUNTS = [acct(1, "me", "roth_401k", 24500.0), acct(2, "me", "roth_ira"),
                           acct(3, "spouse", "roth_ira")]

    def test_spouse_account_turns_the_spouse_bucket_on_by_itself(self):
        r = svc.build(MagicMock(), 1, TODAY)
        self.assertTrue(r["inputs"]["has_spouse"])
        b = {x["key"]: x for x in r["buckets"]}
        self.assertEqual(b["ira_spouse"]["status"], "open")
        self.assertEqual(b["ira_spouse"]["room"], 7500.0)                  # her ledger (nothing yet), not yours (935)
        self.assertEqual(b["ira_me"]["room"], 6565.0)
        self.assertEqual([a["id"] for a in r["spouse_accounts"]], [3])

    def test_her_401k_is_a_separate_bucket_with_her_own_room(self):
        STORE.update(spouse_birth_year="1970", wf_has_spouse="true")
        sv_mod.ACCOUNTS.append(acct(4, "spouse", "roth_401k", 10000.0))
        r = svc.build(MagicMock(), 1, TODAY)
        b = {x["key"]: x for x in r["buckets"]}
        self.assertEqual((b["k401"]["contributed"], b["k401"]["status"]), (24500.0, "full"))      # yours is untouched
        self.assertEqual((b["k401_spouse"]["contributed"], b["k401_spouse"]["room"]), (10000.0, 14500.0))
        self.assertEqual(CALLS["births"][1], 1970)                                                 # her catch-up age

    def test_without_a_401k_for_her_the_bucket_says_how_to_add_one(self):
        STORE.update(wf_has_spouse="true")
        b = {x["key"]: x for x in svc.build(MagicMock(), 1, TODAY)["buckets"]}
        self.assertEqual(b["k401_spouse"]["status"], "not_set")
        self.assertIn("Whose account", b["k401_spouse"]["note"])

    def test_her_401k_bucket_is_hidden_when_there_is_no_spouse(self):
        sv_mod.ACCOUNTS = [acct(1, "me", "roth_401k", 24500.0)]
        keys = [x["key"] for x in svc.build(MagicMock(), 1, TODAY)["buckets"]]
        self.assertNotIn("k401_spouse", keys)

    def test_401k_maxed_through_payroll_is_full_and_next_dollar_is_the_ira(self):
        r = svc.build(MagicMock(), 1, TODAY)
        b = {x["key"]: x for x in r["buckets"]}
        self.assertEqual(b["k401"]["status"], "full")
        self.assertEqual(r["next"]["key"], "ira_me")                       # 7,500 limit, 935 contributed
        self.assertEqual(b["ira_me"]["room"], 6565.0)

    def test_no_spouse_account_and_not_switched_on(self):
        sv_mod.ACCOUNTS = [acct(1, "me", "roth_401k", 24500.0)]
        r = svc.build(MagicMock(), 1, TODAY)
        self.assertFalse(r["inputs"]["has_spouse"])
        self.assertEqual({x["key"]: x for x in r["buckets"]}["ira_spouse"]["status"], "not_set")

    def test_hsa_coverage_makes_the_hsa_the_first_bucket_with_room(self):
        STORE.update(wf_hsa_coverage="self", wf_hsa_ytd="0", wf_hsa_ytd_year="2026", ira_birth_year="1988")
        r = svc.build(MagicMock(), 1, TODAY)
        self.assertEqual(r["next"]["key"], "hsa")
        self.assertEqual({x["key"]: x for x in r["buckets"]}["hsa"]["room"], 4400.0)


if __name__ == "__main__":
    unittest.main()
