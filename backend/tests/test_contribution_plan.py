"""Payday-by-payday contribution schedule: payday dates, even splits, 401(k) cap, catch-up window, IRA split."""
import json
import types
import unittest
from datetime import date
from unittest.mock import patch

from tests._loader import load, sql_stub

SETTINGS = {}
fake_db = types.ModuleType("app.database")
fake_db.get_user_setting = lambda db, k, d="", u=None: SETTINGS.get(k, d)
fake_db.set_user_setting = lambda db, k, v, u: SETTINGS.__setitem__(k, v)
fake_data = types.ModuleType("app.ira_data")
fake_data.EQUITY_BUCKETS, fake_data.REFERENCE = set(), {}
stubs = {**sql_stub(), "app.database": fake_db, "app.ira_data": fake_data}
load("savings", stubs)
ic = load("ira_contributions", stubs)
cp = load("contribution_plan", stubs)

TODAY = date(2026, 12, 18)
CFG = {"anchor_payday": "2026-12-31", "period_days": 14, "gross_annual_pay": 130000.0, "k401_pct": 19.0}   # 5,000 a paycheck
ROOMS = {"me": {"prior": 6000.0, "current": 7500.0}, "spouse": {"prior": 7000.0, "current": 7500.0}}


def plan(cfg=None, today=TODAY, rooms=None, year=2027):
    return cp.build_plan({**CFG, **(cfg or {})}, today, year, rooms or ROOMS, 1988)


def in_year(p):
    return [r for r in p["rows"] if r["date"].startswith(str(p["year"]))]


class PaydayTests(unittest.TestCase):
    def test_biweekly_dates_from_an_anchor(self):
        got = cp.paydays_between(date(2026, 12, 31), 14, date(2027, 1, 1), date(2027, 2, 28))
        self.assertEqual([d.isoformat() for d in got],
                         ["2027-01-14", "2027-01-28", "2027-02-11", "2027-02-25"])

    def test_works_backwards_from_the_anchor_and_includes_endpoints(self):
        got = cp.paydays_between(date(2026, 12, 31), 14, date(2026, 12, 3), date(2026, 12, 31))
        self.assertEqual([d.isoformat() for d in got], ["2026-12-03", "2026-12-17", "2026-12-31"])

    def test_empty_range(self):
        self.assertEqual(cp.paydays_between(date(2026, 12, 31), 14, date(2027, 2, 1), date(2027, 1, 1)), [])

    def test_a_year_has_26_or_27_biweekly_paydays(self):
        n = len(cp.paydays_between(date(2026, 12, 31), 14, date(2027, 1, 1), date(2027, 12, 31)))
        self.assertEqual(n, 26)
        self.assertEqual(len(cp.paydays_between(date(2026, 12, 18), 14, date(2027, 1, 1), date(2027, 12, 31))), 27)


class SplitTests(unittest.TestCase):
    def test_sums_to_the_cent(self):
        for total, n in ((14065.0, 8), (100.0, 3), (7500.0, 19), (0.05, 3)):
            parts = cp.split_evenly(total, n)
            self.assertEqual(len(parts), n)
            self.assertAlmostEqual(sum(parts), total, places=2)
            self.assertLessEqual(max(parts) - min(parts), 0.011)

    def test_no_paydays_or_no_amount(self):
        self.assertEqual(cp.split_evenly(100.0, 0), [])
        self.assertEqual(cp.split_evenly(0.0, 3), [0.0, 0.0, 0.0])


class ConfigTests(unittest.TestCase):
    def test_accepts_and_cleans(self):
        out = cp.validate_config({"anchor_payday": "2026-12-31", "gross_annual_pay": "130000", "k401_pct": "12.5"})
        self.assertEqual(out, {"anchor_payday": "2026-12-31", "period_days": 14, "gross_annual_pay": 130000.0,
                               "k401_pct": 12.5})

    def test_rejects_bad_values(self):
        base = {"anchor_payday": "2026-12-31", "gross_annual_pay": 100000, "k401_pct": 10}
        for bad in ({"anchor_payday": "soon"}, {"period_days": 10}, {"gross_annual_pay": 0}, {"gross_annual_pay": -5},
                    {"k401_pct": 101}, {"k401_pct": -1}, {"year": 1999}, {"catchup_last_payday": "x"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                cp.validate_config({**base, **bad})

    def test_round_trip_through_the_setting(self):
        SETTINGS.clear()
        cp.save_config(types.SimpleNamespace(commit=lambda: None), 1, CFG)
        self.assertEqual(cp.load_config(None, 1)["gross_annual_pay"], 130000.0)
        SETTINGS[cp.SETTING_KEY] = "not json"
        self.assertIsNone(cp.load_config(None, 1))
        SETTINGS.clear()
        self.assertIsNone(cp.load_config(None, 1))


class K401Tests(unittest.TestCase):
    def test_a_percentage_under_the_limit_is_flat_per_payday(self):
        p = plan()
        k = p["k401"]
        self.assertEqual((k["limit"], k["per_payday"], k["paydays_in_year"]), (25500.0, 950.0, 26))
        self.assertEqual(k["year_total"], 24700.0)
        self.assertNotIn("warning", k)
        self.assertIn("note", k)                                   # $800 of the limit unused
        self.assertEqual({r["k401"] for r in in_year(p)}, {950.0})
        self.assertIsNone(k["reaches_cap_on"])

    def test_a_percentage_over_the_limit_stops_at_the_cap_and_warns(self):
        p = plan({"k401_pct": 20.0})
        rows = in_year(p)
        amounts = [r["k401"] for r in rows]
        self.assertEqual(len(amounts), 26)
        self.assertEqual(sum(amounts), 25500.0)
        self.assertEqual(amounts[24:], [1000.0, 500.0])
        self.assertIn("warning", p["k401"])
        self.assertEqual(p["k401"]["reaches_cap_on"], rows[25]["date"])

    def test_the_exact_percentage_fits_without_a_warning(self):
        p = plan({"k401_pct": 19.6154})                           # 25,500 over 26 paychecks, give or take a cent
        self.assertNotIn("warning", p["k401"])
        self.assertAlmostEqual(sum(r["k401"] for r in in_year(p)), 25500.0, delta=1.0)
        self.assertAlmostEqual(p["k401"]["pct_to_max"], 19.615, places=2)

    def test_a_27_paycheck_year_lowers_the_percentage_that_fits(self):
        p = plan({"anchor_payday": "2026-12-18"}, today=date(2026, 12, 10))
        self.assertEqual(p["k401"]["paydays_in_year"], 27)
        self.assertAlmostEqual(p["k401"]["pct_to_max"], 25500 / (5000 * 27) * 100, places=2)

    def test_mid_year_remaining_paychecks_respect_what_is_already_deferred(self):
        p = plan({"k401_pct": 20.0}, today=date(2027, 6, 30), rooms={})
        # 12 paydays have passed (Jan 14 - Jun 17) at $1,000 each, so only $13,500 of the limit is left for 14 more
        amounts = [r["k401"] for r in p["rows"]]
        self.assertEqual(len(amounts), 14)
        self.assertEqual(sum(amounts), 13500.0)
        self.assertEqual(amounts[-2:], [1000.0, 500.0])

    def test_age_50_adds_the_catch_up(self):
        p = cp.build_plan(CFG, TODAY, 2027, ROOMS, 1970)
        self.assertEqual(p["k401"]["limit"], 25500.0 + 8500.0)


class CatchUpTests(unittest.TestCase):
    def test_default_window_ends_two_weeks_before_the_deadline(self):
        c = plan()["catchup"]
        self.assertEqual((c["paydays"], c["last_payday"]), (7, "2027-03-25"))     # Dec 31 ... Mar 25; Apr 8 is too close

    def test_a_later_window_can_use_the_payday_just_before_the_deadline(self):
        c = plan({"catchup_last_payday": "2027-04-08"})["catchup"]
        self.assertEqual((c["paydays"], c["last_payday"]), (8, "2027-04-08"))
        self.assertAlmostEqual(c["per_payday"]["me"] + c["per_payday"]["spouse"], 13000.0 / 8, delta=0.02)

    def test_amounts_sum_to_the_room_and_stop_at_the_window(self):
        p = plan()
        rows = p["rows"]
        me = [r["catchup"]["me"] for r in rows]
        sp = [r["catchup"]["spouse"] for r in rows]
        self.assertAlmostEqual(sum(me), 6000.0, places=2)
        self.assertAlmostEqual(sum(sp), 7000.0, places=2)
        self.assertEqual(sum(1 for a in me if a), p["catchup"]["paydays"])
        last = p["catchup"]["last_payday"]
        self.assertTrue(all(not r["catchup"]["me"] for r in rows if r["date"] > last))

    def test_explicit_last_payday_is_honoured_but_never_past_the_deadline(self):
        p = plan({"catchup_last_payday": "2027-02-25"})
        self.assertEqual(p["catchup"]["last_payday"], "2027-02-25")
        self.assertEqual(p["catchup"]["paydays"], 5)
        p = plan({"catchup_last_payday": "2027-09-01"})
        self.assertLessEqual(p["catchup"]["last_payday"], "2027-04-15")

    def test_includes_a_payday_before_year_end_for_the_prior_year(self):
        p = plan()
        self.assertEqual(p["rows"][0]["date"], "2026-12-31")
        self.assertGreater(p["rows"][0]["catchup"]["me"], 0)
        self.assertEqual(p["rows"][0]["k401"], 0.0)                # 2026's paychecks are not 2027 deferrals

    def test_after_the_deadline_there_is_no_catch_up_and_no_warning_about_it(self):
        p = plan(today=date(2027, 5, 1), rooms={"me": {"prior": 0.0, "current": 7500.0}, "spouse": {"prior": 0.0, "current": 7500.0}})
        self.assertEqual(p["catchup"]["paydays"], 0)
        self.assertEqual(p["warnings"], [])

    def test_room_left_with_no_paydays_before_the_deadline_is_flagged(self):
        p = plan(today=date(2027, 4, 10))
        self.assertEqual(p["catchup"]["paydays"], 0)
        self.assertEqual(len(p["warnings"]), 2)


class SkipHerCatchUpTests(unittest.TestCase):
    """Her prior-year room is left unfilled by choice: his catch-up runs as before, her year IRA starts at once."""

    def p(self):
        return plan({"spouse_catchup": False})

    def test_her_catch_up_is_dropped_and_reported_as_skipped(self):
        p = self.p()
        self.assertEqual(p["catchup"]["totals"]["spouse"], 0.0)
        self.assertEqual(p["catchup"]["skipped"], {"spouse": 7000.0})
        self.assertTrue(all(r["catchup"]["spouse"] == 0.0 for r in p["rows"]))
        self.assertEqual(p["warnings"], [])

    def test_his_catch_up_is_unchanged(self):
        p, base = self.p(), plan()
        self.assertEqual(p["catchup"]["totals"]["me"], 6000.0)
        self.assertEqual([r["catchup"]["me"] for r in p["rows"]], [r["catchup"]["me"] for r in base["rows"]])
        self.assertEqual(p["catchup"]["last_payday"], base["catchup"]["last_payday"])

    def test_her_year_ira_starts_on_the_first_2027_payday_and_fills_the_year(self):
        p = self.p()
        mine = [r for r in p["rows"] if r["ira"]["spouse"]]
        self.assertEqual(mine[0]["date"], "2027-01-14")
        self.assertEqual(len(mine), 26)
        self.assertAlmostEqual(sum(r["ira"]["spouse"] for r in p["rows"]), 7500.0, places=2)
        self.assertEqual(p["ira"]["by_owner"]["spouse"]["ira_first_payday"], "2027-01-14")
        self.assertEqual(p["ira"]["by_owner"]["spouse"]["ira_paydays"], 26)

    def test_his_year_ira_still_waits_for_the_end_of_the_catch_up(self):
        p = self.p()
        self.assertEqual(p["ira"]["by_owner"]["me"]["ira_first_payday"], "2027-04-08")
        self.assertAlmostEqual(sum(r["ira"]["me"] for r in p["rows"]), 7500.0, places=2)

    def test_the_same_person_never_has_catch_up_and_year_ira_on_one_payday(self):
        for r in self.p()["rows"]:
            for o in ("me", "spouse"):
                self.assertFalse(r["catchup"][o] and r["ira"][o], (r["date"], o))

    def test_default_still_catches_both_up(self):
        p = plan()
        self.assertEqual(p["catchup"]["totals"]["spouse"], 7000.0)
        self.assertEqual(p["catchup"]["skipped"], {})

    def test_config_flag_round_trips_and_is_optional(self):
        base = {"anchor_payday": "2026-12-31", "gross_annual_pay": 100000, "k401_pct": 10}
        self.assertNotIn("spouse_catchup", cp.validate_config(base))
        self.assertIs(cp.validate_config({**base, "spouse_catchup": False})["spouse_catchup"], False)
        self.assertIs(cp.validate_config({**base, "spouse_catchup": True})["spouse_catchup"], True)


class IraTests(unittest.TestCase):
    def test_ira_deposits_start_after_the_catch_up_and_fill_the_year(self):
        p = plan()
        rows = p["rows"]
        first = p["ira"]["first_payday"]
        self.assertGreater(first, p["catchup"]["last_payday"])
        for o, room in (("me", 7500.0), ("spouse", 7500.0)):
            self.assertAlmostEqual(sum(r["ira"][o] for r in rows), room, places=2)
        self.assertTrue(all(not r["ira"]["me"] for r in rows if r["date"] < first))
        self.assertTrue(all(r["ira"]["me"] for r in rows if r["date"] >= first))

    def test_catch_up_and_ira_never_share_a_payday(self):
        for r in plan()["rows"]:
            self.assertFalse(any(r["catchup"].values()) and any(r["ira"].values()), r["date"])

    def test_row_totals(self):
        for r in plan()["rows"]:
            self.assertAlmostEqual(r["total"], r["k401"] + sum(r["catchup"].values()) + sum(r["ira"].values()), places=2)

    def test_recording_a_deposit_lowers_the_remaining_per_payday(self):
        full = plan()["catchup"]["per_payday"]["me"]
        part = plan(rooms={**ROOMS, "me": {"prior": 3000.0, "current": 7500.0}})["catchup"]["per_payday"]["me"]
        self.assertAlmostEqual(part, full / 2, delta=0.02)

    def test_no_room_means_nothing_scheduled(self):
        p = plan(rooms={"me": {"prior": 0.0, "current": 0.0}, "spouse": {"prior": 0.0, "current": 0.0}})
        self.assertEqual(p["catchup"]["totals"], {"me": 0.0, "spouse": 0.0})
        self.assertTrue(all(not any(r["ira"].values()) and not any(r["catchup"].values()) for r in p["rows"]))


def todays_plan(today):
    p = cp.build_plan(CFG, today, 2027, ROOMS, 1988, include_today=True)
    return {"configured": True, **p}


class PaydayReminderTests(unittest.TestCase):
    def test_include_today_puts_todays_payday_in_the_schedule(self):
        self.assertEqual(plan(today=date(2026, 12, 31))["rows"][0]["date"], "2027-01-14")
        p = cp.build_plan(CFG, date(2026, 12, 31), 2027, ROOMS, 1988, include_today=True)
        self.assertEqual(p["rows"][0]["date"], "2026-12-31")

    def test_catch_up_payday_message_has_amounts_year_and_what_is_left(self):
        today = date(2027, 1, 14)
        msg = cp.payday_reminder(todays_plan(today), today)
        self.assertIn("you $", msg)
        self.assertIn("and her $", msg)
        self.assertIn("2026", msg)
        self.assertIn("Designate 2026", msg)                      # after Jan 1 the year must be chosen
        self.assertIn("5 more catch-up paydays", msg)             # Jan 28, Feb 11, Feb 25, Mar 11, Mar 25
        self.assertIn("2027-03-25", msg)
        self.assertIn("2027-04-15", msg)

    def test_the_last_payday_says_so(self):
        today = date(2027, 3, 25)
        msg = cp.payday_reminder(todays_plan(today), today)
        self.assertIn("last scheduled catch-up payday", msg)

    def test_a_december_payday_explains_the_default_year(self):
        today = date(2026, 12, 31)
        msg = cp.payday_reminder(todays_plan(today), today)
        self.assertIn("counts as 2026 by default", msg)

    def test_amounts_match_the_schedule_row(self):
        today = date(2027, 1, 14)
        p = todays_plan(today)
        row = next(r for r in p["rows"] if r["date"] == today.isoformat())
        msg = cp.payday_reminder(p, today)
        self.assertIn(f"you ${row['catchup']['me']:,.2f}", msg)
        self.assertIn(f"her ${row['catchup']['spouse']:,.2f}", msg)

    def test_no_message_on_non_paydays_or_when_nothing_is_open(self):
        self.assertIsNone(cp.payday_reminder(todays_plan(date(2027, 1, 15)), date(2027, 1, 15)))       # not a payday
        none_open = {"me": {"prior": 0.0, "current": 0.0}, "spouse": {"prior": 0.0, "current": 0.0}}
        for today in (date(2027, 1, 14), date(2027, 4, 22)):
            p = {"configured": True, **cp.build_plan(CFG, today, 2027, none_open, 1988, include_today=True)}
            self.assertIsNone(cp.payday_reminder(p, today))

    def test_with_no_catch_up_open_the_year_ira_deposits_start_at_the_first_payday(self):
        rooms = {"me": {"prior": 0.0, "current": 7500.0}, "spouse": {"prior": 0.0, "current": 7500.0}}
        p = {"configured": True, **cp.build_plan(CFG, date(2027, 1, 14), 2027, rooms, 1988, include_today=True)}
        msg = cp.payday_reminder(p, date(2027, 1, 14))
        self.assertIn("2027 Roth IRA deposit due", msg)
        self.assertNotIn("catch-up", msg)
        self.assertIn("you $288.47 and her $288.47", msg)             # 7,500 over 26 paydays; first one carries a cent

    def test_ira_payday_message(self):
        today = date(2027, 4, 22)
        msg = cp.payday_reminder(todays_plan(today), today)
        self.assertIn("Payday: 2027 Roth IRA deposit due", msg)
        self.assertNotIn("catch-up", msg)
        self.assertIn("you $394.74 and her $394.74", msg)
        self.assertIn("counts as 2027 by default", msg)
        self.assertIn("18 more paydays", msg)
        self.assertIn("2027-12-30", msg)
        self.assertNotIn("Deadline", msg)

    def test_the_final_ira_payday_says_so(self):
        today = date(2027, 12, 30)
        msg = cp.payday_reminder(todays_plan(today), today)
        self.assertIn("last scheduled payday", msg)

    def test_an_ira_payday_inside_the_april_window_asks_to_designate_the_year(self):
        cfg = {**CFG, "catchup_last_payday": "2027-01-14"}                          # IRAs start Jan 28
        p = {"configured": True, **cp.build_plan(cfg, date(2027, 1, 28), 2027, ROOMS, 1988, include_today=True)}
        msg = cp.payday_reminder(p, date(2027, 1, 28))
        self.assertIn("Roth IRA deposit due", msg)
        self.assertIn("Designate 2027", msg)

    def test_catch_up_for_one_and_a_year_ira_for_the_other_share_one_combined_message(self):
        rooms = {"me": {"prior": 3000.0, "current": 7500.0}, "spouse": {"prior": 0.0, "current": 7500.0}}
        p = {"configured": True, **cp.build_plan(CFG, date(2027, 1, 14), 2027, rooms, 1988, include_today=True)}
        msg = cp.payday_reminder(p, date(2027, 1, 14))
        self.assertIn("2026 catch-up: you $500.00", msg)
        self.assertIn("2027 Roth IRA: her $288.47", msg)
        self.assertIn("Designate 2026", msg)
        self.assertIn("Deadline 2027-04-15", msg)

    def test_combined_message_when_her_catch_up_is_skipped(self):
        cfg = {**CFG, "spouse_catchup": False}
        today = date(2026, 12, 31)
        p = {"configured": True, **cp.build_plan(cfg, today, 2027, ROOMS, 1988, include_today=True)}
        msg = cp.payday_reminder(p, today)
        self.assertIn("2026 Roth IRA catch-up deposit due — you $857.15.", msg)     # only him; nothing for her yet
        self.assertNotIn("her", msg)
        jan = date(2027, 1, 14)
        p = {"configured": True, **cp.build_plan(cfg, jan, 2027, ROOMS, 1988, include_today=True)}
        msg = cp.payday_reminder(p, jan)
        self.assertIn("2026 catch-up: you $", msg)
        self.assertIn("2027 Roth IRA: her $288.47", msg)

    def test_unconfigured_is_silent(self):
        self.assertIsNone(cp.payday_reminder({"configured": False, "year": 2027}, date(2027, 1, 14)))


class GetPlanTests(unittest.TestCase):
    def test_unconfigured(self):
        SETTINGS.clear()
        self.assertEqual(cp.get_plan(None, 1, TODAY), {"configured": False, "year": 2027})

    def test_default_year_rolls_over_in_november(self):
        self.assertEqual(cp.default_year(date(2026, 10, 31)), 2026)
        self.assertEqual(cp.default_year(date(2026, 11, 1)), 2027)
        self.assertEqual(cp.default_year(date(2027, 3, 1)), 2027)

    def test_reads_the_remaining_room_from_the_ledger(self):
        SETTINGS[cp.SETTING_KEY] = json.dumps(CFG)

        def fake_summary(db, uid, today, owner="me", extra_years=()):
            left = {"me": {2026: 6565.0, 2027: 7500.0}, "spouse": {2026: 7500.0, 2027: 7500.0}}[owner]
            return {"years": [{"year": y, "remaining": left[y]} for y in extra_years],
                    "inputs": {"birth_year": 1988}}
        with patch.object(cp.ic, "summary", fake_summary):
            out = cp.get_plan(None, 1, TODAY)
        SETTINGS.clear()
        self.assertTrue(out["configured"])
        self.assertEqual(out["catchup"]["totals"], {"me": 6565.0, "spouse": 7500.0})
        self.assertEqual(out["ira"]["totals"], {"me": 7500.0, "spouse": 7500.0})


if __name__ == "__main__":
    unittest.main()
