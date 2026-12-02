"""Staged sells: a big reshaping is spread over several runs; the gate's turnover cap is never loosened."""
import unittest

from tests._loader import load_manager

m = load_manager()
CAP = 30.0


def sell(sym, amt, full=False, drift=10.0):
    return {"symbol": sym, "side": "sell", "notional": amt, "full": full, "drift_pct": drift}


def buy(sym, amt):
    return {"symbol": sym, "side": "buy", "notional": amt, "drift_pct": -5.0}


def sells_pct(plan, equity):
    return 100.0 * sum(o["notional"] for o in plan if o["side"] == "sell") / equity


class StageSellsTests(unittest.TestCase):
    EQ = 10000.0

    def stage(self, plan, invested=None):
        return m.stage_sells(plan, self.EQ, self.EQ if invested is None else invested, CAP)

    def test_small_plans_pass_through_untouched(self):
        plan = [sell("A", 1500), sell("B", 1000), buy("C", 200)]
        out, info = self.stage(plan)
        self.assertEqual(out, plan)
        self.assertIsNone(info)

    def test_large_plan_is_trimmed_under_the_gate_cap(self):
        plan = [sell("A", 3000), sell("B", 2500), sell("X", 1800, full=True)]
        out, info = self.stage(plan)
        self.assertLessEqual(sells_pct(out, self.EQ), CAP)                 # the gate would not block it
        self.assertLessEqual(sells_pct(out, self.EQ), CAP * m.STAGE_MARGIN + 0.01)
        self.assertTrue(info["staged"])
        self.assertAlmostEqual(info["this_stage_sell"] + info["remaining_sell"], info["planned_sell"], places=1)

    def test_funds_outside_the_target_are_sold_first(self):
        plan = [sell("A", 3000, drift=30.0), sell("X", 1800, full=True, drift=18.0)]
        out, _ = self.stage(plan)
        by = {o["symbol"]: o for o in out}
        self.assertEqual(by["X"]["notional"], 1800)                         # exit goes first and in full
        self.assertTrue(by["X"]["full"])
        self.assertLess(by["A"]["notional"], 3000)                          # the overweight takes the trim
        self.assertFalse(by["A"]["full"])

    def test_a_trimmed_exit_is_no_longer_a_full_exit(self):
        out, _ = self.stage([sell("X", 5000, full=True)])
        self.assertEqual(len(out), 1)
        self.assertFalse(out[0]["full"])                                    # would otherwise liquidate everything
        self.assertLess(out[0]["notional"], 5000)

    def test_buys_are_left_alone(self):
        plan = [sell("A", 6000), buy("C", 120), buy("D", 80)]
        out, _ = self.stage(plan)
        self.assertEqual([o for o in out if o["side"] == "buy"], [buy("C", 120), buy("D", 80)])

    def test_first_time_deployment_is_exempt_like_the_gate(self):
        plan = [sell("A", 6000)]
        out, info = self.stage(plan, invested=100.0)
        self.assertEqual(out, plan)
        self.assertIsNone(info)

    def test_repeated_stages_finish_in_a_few_runs_and_never_exceed_the_cap(self):
        held = {"A": 5000.0, "X": 2000.0}                                   # goal: A down to 1,000 and X (off-target) to 0
        goal = {"A": 1000.0, "X": 0.0}
        stages = 0
        while True:
            plan = [sell(s, round(held[s] - goal[s], 2), full=(s == "X"))
                    for s in held if held[s] - goal[s] >= m.MIN_TRADE_USD]
            if not plan:
                break
            out, _ = self.stage(plan)
            self.assertLessEqual(sells_pct(out, self.EQ), CAP)
            for o in out:
                held[o["symbol"]] -= o["notional"]
            stages += 1
            self.assertLess(stages, 6)
        self.assertGreaterEqual(stages, 1)
        self.assertLessEqual(held["X"], 0.01)                               # the off-target fund ends fully sold

    def test_no_dust_orders(self):
        plan = [sell("A", 2849.0), sell("B", 4.0)]                          # B would be below the minimum trade
        out, _ = self.stage(plan + [sell("C", 3000.0)])
        self.assertTrue(all(o["notional"] >= m.MIN_TRADE_USD for o in out))


if __name__ == "__main__":
    unittest.main()
