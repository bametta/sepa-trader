"""IRA automatic mode: "buy_only" may invest new settled cash but must NEVER send, or even be able to send, a sell."""
import json
import types
import unittest
from unittest.mock import MagicMock

from tests._loader import load, sql_stub

SETTINGS = {}
STATE = {}


def make_stubs():
    alp = types.ModuleType("app.alpaca_client")
    alp.configure_from_db_settings = lambda *a, **k: None
    alp.get_client = lambda mode: (_ for _ in ()).throw(AssertionError("the broker must not be touched here"))
    database = types.ModuleType("app.database")
    database.get_user_setting = lambda db, k, d="", u=None: SETTINGS.get(k, d)
    database.get_all_user_settings = lambda db, u: {"alpaca_ira_key": "k", "alpaca_ira_secret": "s"}
    database.set_user_setting = lambda *a, **k: None
    gate = types.ModuleType("app.ira_gate")

    def review(db, uid, snap, tgt, plan, planner=None):
        STATE["gate_saw"] = [dict(o) for o in plan]
        if not plan:
            return {"verdict": "NO_TRADES", "reason": "No trades proposed.", "checks": [], "metrics": {}}
        return {"verdict": STATE.get("verdict", "APPROVE"), "reason": "test", "checks": [], "metrics": {}}
    gate.review = review
    gate.format_analysis = lambda g: ""
    planner = types.ModuleType("app.ira_planner")
    planner.build_plan = lambda *a, **k: None
    planner.equity_share_of = lambda x: 0.0
    data = types.ModuleType("app.ira_data")
    data.bucket_exposure = lambda t: {}
    analyst = types.ModuleType("app.claude_analyst")
    analyst.log_pre_trade = lambda *a, **k: None
    return {"app.alpaca_client": alp, "app.database": database, "app.ira_gate": gate, "app.ira_planner": planner,
            "app.ira_data": data, "app.claude_analyst": analyst, **sql_stub()}


import sys

load("utils")
STUBS = make_stubs()
im = load("ira_manager", STUBS)
ORIG_EXECUTE_AND_VERIFY = im._execute_and_verify
ORIG_EXECUTE_PLAN = im.execute_plan
_MISSING = object()


def install_stubs():
    """run_rebalance imports the gate and planner lazily, so when the whole suite runs, another test module's real
    ira_gate could be found instead of ours. Install our stubs for the duration of each test and put theirs back."""
    pkg, saved = sys.modules["app"], {}
    for name, stub in STUBS.items():
        if not name.startswith("app."):
            continue
        short = name.split(".", 1)[1]
        saved[name] = (sys.modules.get(name, _MISSING), getattr(pkg, short, _MISSING))
        sys.modules[name] = stub
        setattr(pkg, short, stub)
    return saved


def restore_stubs(saved):
    pkg = sys.modules["app"]
    for name, (mod, attr) in saved.items():
        short = name.split(".", 1)[1]
        if mod is _MISSING:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = mod
        if attr is _MISSING:
            if hasattr(pkg, short):
                delattr(pkg, short)
        else:
            setattr(pkg, short, attr)


class FakeDB:
    def __init__(self):
        self.inserted = []

    def execute(self, sql, params=None):
        res = MagicMock()
        if "INSERT INTO strategy_signals" in sql:
            self.inserted.append(params)
            res.scalar.return_value = 77
        return res

    def commit(self):
        pass


def snapshot(spendable=4000.0):
    """10,000 account: 6,000 in VTI (far over its 30% target) and cash to spend. The plan will SELL VTI and BUY the rest."""
    return {"equity": 10000.0, "cash": 4000.0, "spendable": spendable, "status": "ACTIVE",
            "holdings": [{"symbol": "VTI", "qty": 20.0, "market_value": 6000.0, "weight": 0.6, "avg_entry": 250.0,
                          "current_price": 300.0, "unrealized_pl": 0.0, "unrealized_plpc": 0.0}]}


class BaseCase(unittest.TestCase):
    def setUp(self):
        self._saved_stubs = install_stubs()
        SETTINGS.clear()
        STATE.clear()
        self.alerts, self.executed = [], []
        im.get_snapshot = lambda db, uid: snapshot(STATE.get("spendable", 4000.0))
        im.build_target = lambda db, uid, holdings=None, refresh=False: {
            "regime": "neutral", "baseline": {}, "target": {"VTI": 0.30, "BND": 0.30, "VXUS": 0.40}, "rationale": "r"}
        im._market_open = lambda client: STATE.get("open", True)
        im._alert = lambda msg, level="INFO": self.alerts.append((level, msg))

        def fake_exec(db, uid, plan, regime, buy_only=False):
            self.executed.append((list(plan), buy_only))
            return [{**o, "status": "submitted", "order_id": "x"} for o in plan], True
        im._execute_and_verify = fake_exec
        im.alp.get_client = lambda mode: object()          # only _market_open uses it here, and that is faked

    def tearDown(self):
        im._execute_and_verify = ORIG_EXECUTE_AND_VERIFY
        im.execute_plan = ORIG_EXECUTE_PLAN
        restore_stubs(self._saved_stubs)

    def run_auto(self, setting):
        SETTINGS["ira_enabled"] = setting
        db = FakeDB()
        out = im.run_rebalance(db, 1, execute=True)
        return out, db


class ConfigTests(unittest.TestCase):
    def setUp(self):
        SETTINGS.clear()

    def test_the_three_modes(self):
        for value, enabled, sells in (("false", False, False), ("buy_only", True, False), ("true", True, True)):
            with self.subTest(value=value):
                SETTINGS["ira_enabled"] = value
                c = im.get_config(MagicMock(), 1)
                self.assertEqual((c["enabled"], c["auto_sells"]), (enabled, sells))

    def test_case_and_spacing_do_not_matter(self):
        SETTINGS["ira_enabled"] = " BUY_ONLY "
        c = im.get_config(MagicMock(), 1)
        self.assertEqual((c["enabled"], c["auto_sells"]), (True, False))

    def test_missing_or_unrecognised_means_off_never_sells(self):
        for value in (None, "", "yes", "1", "full", "buy-only", "on"):
            with self.subTest(value=value):
                SETTINGS.clear()
                if value is not None:
                    SETTINGS["ira_enabled"] = value
                c = im.get_config(MagicMock(), 1)
                self.assertEqual((c["enabled"], c["auto_sells"]), (False, False))


class BuyOnlyRunTests(BaseCase):
    def test_only_the_buys_are_executed_and_the_sell_is_held_back_and_reported(self):
        out, db = self.run_auto("buy_only")
        plan, buy_only = self.executed[0]
        self.assertTrue(buy_only)
        self.assertTrue(plan and all(o["side"] == "buy" for o in plan))
        self.assertEqual([o["symbol"] for o in out["pending_sells"]], ["VTI"])
        self.assertTrue(out["executed"])
        self.assertEqual(db.inserted[0]["verdict"], "EXECUTED")
        msgs = " ".join(m for _, m in self.alerts)
        self.assertIn("NOT executed (automatic mode only buys)", msgs)
        self.assertIn("SELL VTI", msgs)
        self.assertIn("Nothing was sold", msgs)

    def test_the_saved_record_contains_no_sell_in_its_plan(self):
        out, db = self.run_auto("buy_only")
        data = json.loads(db.inserted[0]["data"])
        self.assertTrue(all(o["side"] == "buy" for o in data["plan"]))
        self.assertEqual([o["symbol"] for o in data["pending_sells"]], ["VTI"])
        self.assertTrue(data["buy_only"])

    def test_the_gate_reviews_exactly_what_would_run_so_sells_cannot_block_the_buys(self):
        self.run_auto("buy_only")
        self.assertTrue(STATE["gate_saw"] and all(o["side"] == "buy" for o in STATE["gate_saw"]))

    def test_only_sells_proposed_means_nothing_is_executed_and_it_is_not_confirmable(self):
        STATE["spendable"] = 0.0                                      # no settled cash: the plan is sells only
        out, db = self.run_auto("buy_only")
        self.assertEqual(self.executed, [])
        self.assertFalse(out["executed"])
        self.assertEqual(db.inserted[0]["verdict"], "SELLS_PENDING")   # execute_proposal only runs "PROPOSED" rows
        self.assertIsNone(out["proposal_id"])
        self.assertIn("held back", out["note"])

    def test_buys_still_obey_the_halt_the_gate_and_the_market_clock(self):
        for name, setup in (("halted", lambda: SETTINGS.update(ira_halt="true")),
                            ("gate blocks", lambda: STATE.update(verdict="BLOCK")),
                            ("market closed", lambda: STATE.update(open=False))):
            with self.subTest(name):
                self.executed.clear(); self.alerts.clear(); SETTINGS.clear(); STATE.clear()
                setup()
                out, db = self.run_auto("buy_only")
                self.assertEqual(self.executed, [])
                self.assertFalse(out["executed"])
                self.assertTrue(any("NOT executed" in m for _, m in self.alerts))

    def test_nothing_to_do_is_a_quiet_hold(self):
        im.build_target = lambda db, uid, holdings=None, refresh=False: {
            "regime": "neutral", "baseline": {}, "target": {"VTI": 0.60, "BND": 0.0, "VXUS": 0.0}, "rationale": "r"}
        STATE["spendable"] = 0.0
        out, db = self.run_auto("buy_only")
        self.assertEqual((self.executed, out["pending_sells"]), ([], []))
        self.assertEqual(db.inserted[0]["verdict"], "HOLD")


class OtherModesUnchangedTests(BaseCase):
    def test_full_auto_still_executes_the_whole_plan_including_sells(self):
        out, db = self.run_auto("true")
        plan, buy_only = self.executed[0]
        self.assertFalse(buy_only)
        self.assertEqual(sorted({o["side"] for o in plan}), ["buy", "sell"])
        self.assertEqual(out["pending_sells"], [])
        self.assertFalse(any("NOT executed (automatic mode only buys)" in m for _, m in self.alerts))

    def test_a_manual_preview_shows_the_full_plan_and_executes_nothing_in_every_mode(self):
        for setting in ("false", "buy_only", "true"):
            with self.subTest(setting):
                self.executed.clear(); SETTINGS["ira_enabled"] = setting
                out = im.run_rebalance(FakeDB(), 1, execute=False)
                self.assertEqual(self.executed, [])
                self.assertEqual(sorted({o["side"] for o in out["plan"]}), ["buy", "sell"])      # you still see the sells
                self.assertFalse(out["executed"])


class SellGuardTests(unittest.TestCase):
    """The last lines of defence, tested without any fake of the code under test."""
    MIXED = [{"symbol": "BND", "side": "buy", "notional": 100.0}, {"symbol": "VTI", "side": "sell", "notional": 50.0, "full": False}]

    def setUp(self):
        im.alp.get_client = lambda mode: (_ for _ in ()).throw(AssertionError("the broker must not be touched"))

    def test_execute_plan_refuses_any_sell_before_touching_the_broker(self):
        for side_plan in (self.MIXED, [{"symbol": "VTI", "side": "sell", "notional": 50.0, "full": True}]):
            with self.assertRaises(ValueError):
                im.execute_plan(MagicMock(), 1, side_plan, allow_sells=False)

    def test_a_buy_only_plan_passes_the_guard(self):
        # it passes the guard and only then needs the broker library, which a dev machine may lack: either is fine here
        try:
            im.execute_plan(MagicMock(), 1, [{"symbol": "BND", "side": "buy", "notional": 100.0}], allow_sells=False)
        except ValueError as exc:
            self.fail(f"a buy-only plan must pass the guard: {exc}")
        except Exception:
            pass

    def test_execute_and_verify_strips_sells_before_anything_is_sent(self):
        sent = {}
        im.execute_plan = lambda db, uid, plan, allow_sells=True: sent.update(plan=list(plan), allow=allow_sells) or [
            {**o, "status": "submitted", "order_id": "x"} for o in plan]
        im.verify_orders = lambda client, results: results
        im.alp.get_client = lambda mode: object()
        im._alert = lambda *a, **k: None
        try:
            results, executed = ORIG_EXECUTE_AND_VERIFY(MagicMock(), 1, self.MIXED, "neutral", buy_only=True)
        finally:
            im.execute_plan = ORIG_EXECUTE_PLAN
        self.assertEqual([o["side"] for o in sent["plan"]], ["buy"])
        self.assertFalse(sent["allow"])
        self.assertTrue(executed)

    def test_execute_and_verify_with_only_sells_sends_nothing(self):
        im.execute_plan = lambda *a, **k: self.fail("nothing may be sent")
        try:
            out = ORIG_EXECUTE_AND_VERIFY(MagicMock(), 1, [self.MIXED[1]], "neutral", buy_only=True)
        finally:
            im.execute_plan = ORIG_EXECUTE_PLAN
        self.assertEqual(out, ([], False))


class StagedSellsRunTests(BaseCase):
    """snapshot(): 10,000 account, VTI is 6,000 against a 30% target, so the unstaged plan sells about 3,000."""

    @staticmethod
    def sold(plan):
        return sum(o["notional"] for o in plan if o["side"] == "sell")

    def test_preview_is_staged_and_explains_itself(self):
        out = im.run_rebalance(FakeDB(), 1, execute=False)
        self.assertTrue(out["staging"]["staged"])
        self.assertLessEqual(self.sold(out["plan"]), 10000 * 0.30 * 0.95 + 0.01)
        self.assertIn("Staged", out["note"])
        self.assertLessEqual(self.sold(STATE["gate_saw"]), 3000.0)       # what the gate reviews is under its 30% cap

    def test_the_cap_setting_is_respected(self):
        SETTINGS["ira_max_turnover_pct"] = "50"
        out = im.run_rebalance(FakeDB(), 1, execute=False)
        self.assertIsNone(out["staging"])                                 # fits under a 50% cap: not staged
        self.assertGreater(self.sold(out["plan"]), 2850)

    def test_full_auto_sends_only_the_staged_amount(self):
        out, _ = self.run_auto("true")
        self.assertTrue(out["executed"])
        self.assertLessEqual(self.sold(self.executed[0][0]), 3000.0)


if __name__ == "__main__":
    unittest.main()
