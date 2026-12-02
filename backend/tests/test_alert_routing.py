"""Paper-trading alerts can be muted (system errors never are); the retirement check-in covers every account."""
import sys
import types
import unittest
from contextlib import contextmanager
from datetime import date
from unittest.mock import MagicMock, patch

from tests._loader import load, sql_stub

SETTINGS: dict = {}


class FakeDB:
    def execute(self, sql, params=None):
        res = MagicMock()
        res.scalar.return_value = 1
        return res

    def close(self):
        pass


def _config():
    cfg = types.ModuleType("app.config")
    cfg.settings = types.SimpleNamespace(telegram_bot_token="tok", telegram_chat_id="123")
    return cfg


def _database(broken=False):
    db = types.ModuleType("app.database")

    def session():
        if broken:
            raise RuntimeError("database down")
        return FakeDB()
    db.SessionLocal = session
    db.get_user_setting = lambda dbs, key, default="", uid=None: SETTINGS.get(key, default)
    return db


_MISSING = object()


def load_isolated(name, stubs):
    """Load an app module with stubs, then put sys.modules and the app package back exactly as they were, so the
    stubs (httpx, config, sqlalchemy...) never leak into other test files. The module keeps its own references."""
    pkg = sys.modules.get("app")
    keys = list(stubs) + [f"app.{name}"]
    saved = {k: sys.modules.get(k, _MISSING) for k in keys}
    saved_attrs = {k.split(".", 1)[1]: getattr(pkg, k.split(".", 1)[1], _MISSING) for k in keys if k.startswith("app.")} if pkg else {}
    try:
        return load(name, stubs)
    finally:
        for k, v in saved.items():
            if v is _MISSING:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
        for a, v in saved_attrs.items():
            if v is _MISSING:
                if hasattr(sys.modules["app"], a):
                    delattr(sys.modules["app"], a)
            else:
                setattr(sys.modules["app"], a, v)


HTTPX = types.ModuleType("httpx")
tg = load_isolated("telegram_alerts", {"httpx": HTTPX, "app.config": _config(), **sql_stub()})


@contextmanager
def stubbed(broken=False):
    """Make the lazy imports inside telegram_alerts resolve to our stubs for one test, then put everything back."""
    database, sa = _database(broken), sql_stub()["sqlalchemy"]
    pkg = sys.modules["app"]
    with patch.dict(sys.modules, {"app.database": database, "sqlalchemy": sa}), \
            patch.object(pkg, "database", database, create=True):
        tg._paper_cache.update(t=0.0, v=True)
        yield


PAPER_TRADE = "*TRADE EXECUTED* [PAPER]\n\nAction: `BUY`"
PAPER_SUMMARY = "*30-min Check* [PAPER]\n\nPortfolio: `$1`"
LIVE_TRADE = "*TRADE EXECUTED* [LIVE]\n\nAction: `BUY`"
PAPER_ERROR = "*SYSTEM ERROR*\n\nContext: `Monitor crashed [paper]`"


class PaperMuteTests(unittest.TestCase):
    def setUp(self):
        SETTINGS.clear()

    def test_paper_alerts_are_dropped_by_default(self):
        with stubbed():
            self.assertIsNone(tg._build_request(PAPER_TRADE, "INFO"))
            self.assertIsNone(tg._build_request(PAPER_SUMMARY, "INFO"))

    def test_paper_alerts_flow_when_switched_on(self):
        SETTINGS["alerts_paper"] = "true"
        with stubbed():
            self.assertIsNotNone(tg._build_request(PAPER_TRADE, "INFO"))

    def test_system_errors_about_paper_mode_are_never_muted(self):
        with stubbed():
            self.assertIsNotNone(tg._build_request(PAPER_ERROR, "URGENT"))

    def test_live_alerts_are_never_muted(self):
        with stubbed():
            self.assertIsNotNone(tg._build_request(LIVE_TRADE, "INFO"))
            self.assertIsNotNone(tg._build_request("*PDT HALT* [LIVE]", "URGENT"))

    def test_an_unreadable_setting_never_silences_alerts(self):
        with stubbed(broken=True):
            self.assertIsNotNone(tg._build_request(PAPER_TRADE, "INFO"))

    def test_both_send_paths_honour_the_mute(self):
        with stubbed():
            self.assertFalse(tg.send_sync(PAPER_TRADE))                  # returns before any network call


digest = load_isolated("retirement_digest", {"app.database": _database(), **sql_stub()})
TODAY = date(2026, 12, 3)                                                # a Thursday


def acct(provider, name, value, owner="me"):
    return {"provider": provider, "name": name, "value": value, "owner": owner}


SUMMARY = {"total": 30000.0, "retirement_total": 30000.0, "by_owner": {"me": 20000.0, "spouse": 10000.0},
           "accounts": [acct("Alpaca", "Roth IRA (managed by this app)", 9000.0), acct("Schwab", "PCRA", 11000.0),
                        acct("E*TRADE", "Roth", 10000.0, owner="spouse")]}


class DigestTextTests(unittest.TestCase):
    def test_covers_every_account_with_totals_and_owner_split(self):
        msg = digest.digest_text(SUMMARY, None, None, TODAY)
        for needle in ("$30,000", "Alpaca", "Schwab", "ETRADE", "(hers)", "Yours $20,000", "Hers $10,000"):
            self.assertIn(needle, msg)

    def test_change_since_last_snapshot(self):
        msg = digest.digest_text(SUMMARY, {"as_of": date(2026, 12, 2), "total": 29000.0}, None, TODAY)
        self.assertIn("+$1,000 since Dec 02, includes deposits and transfers", msg)
        msg = digest.digest_text(SUMMARY, {"as_of": date(2026, 12, 2), "total": 31000.0}, None, TODAY)
        self.assertIn("-$1,000 since Dec 02", msg)

    def test_settled_cash_prompts_a_preview(self):
        msg = digest.digest_text(SUMMARY, None, {"spendable": 2400.0, "cash": 2400.0, "mode": "buy_only",
                                                 "halted": False}, TODAY)
        self.assertIn("$2,400", msg)
        self.assertIn("Preview", msg)
        self.assertIn("buys only", msg)

    def test_dust_cash_is_not_a_prompt(self):
        msg = digest.digest_text(SUMMARY, None, {"spendable": 4.0, "cash": 2400.0, "mode": "false", "halted": False},
                                 TODAY)
        self.assertNotIn("ready to invest", msg)
        self.assertIn("No settled cash", msg)

    def test_halt_is_called_out(self):
        msg = digest.digest_text(SUMMARY, None, {"spendable": 0.0, "cash": 0.0, "mode": "true", "halted": True}, TODAY)
        self.assertIn("HALTED", msg)

    def test_nothing_to_report_without_money(self):
        self.assertIsNone(digest.digest_text({"total": 0.0, "accounts": []}, None, None, TODAY))

    def test_markdown_breaking_characters_are_removed_from_names(self):
        s = {"total": 100.0, "by_owner": {"me": 100.0}, "accounts": [acct("A_B", "*x* [y] `z`", 100.0)]}
        msg = digest.digest_text(s, None, None, TODAY)
        self.assertNotRegex(msg.split("\n")[2], r"[*_`\[\]]")

    def test_schedule_modes(self):
        thu, fri, sat = date(2026, 12, 3), date(2026, 12, 4), date(2026, 12, 5)
        self.assertTrue(digest.should_send("daily", thu))
        self.assertFalse(digest.should_send("daily", sat))
        self.assertFalse(digest.should_send("weekly", thu))
        self.assertTrue(digest.should_send("weekly", fri))
        self.assertFalse(digest.should_send("off", fri))


class RunDigestTests(unittest.TestCase):
    """run_digest imports the IRA manager and savings service lazily; give it fakes for the duration of the test."""

    def run_with(self, mode="daily", ira_ok=True):
        SETTINGS.clear()
        SETTINGS["retirement_digest"] = mode
        sent = []
        ira = types.ModuleType("app.ira_manager")
        ira.has_credentials = lambda db, uid: True
        if ira_ok:
            ira.get_snapshot = lambda db, uid: {"spendable": 500.0, "cash": 800.0}
        else:
            ira.get_snapshot = lambda db, uid: (_ for _ in ()).throw(RuntimeError("alpaca down"))
        ira.get_config = lambda db, uid: {"halted": False, "auto_sells": False, "enabled": True}
        svc = types.ModuleType("app.savings_service")
        svc.get_state = lambda db, uid, record=True: SUMMARY
        pkg = sys.modules["app"]

        class DB:
            def execute(self, sql, params=None):
                res = MagicMock()
                res.fetchall.return_value = [(1,)] if "FROM users" in sql else []
                res.fetchone.return_value = None
                return res

            def rollback(self):
                pass

        with patch.dict(sys.modules, {"app.ira_manager": ira, "app.savings_service": svc}), \
                patch.object(pkg, "ira_manager", ira, create=True), patch.object(pkg, "savings_service", svc, create=True):
            n = digest.run_digest(DB(), lambda m, lvl: sent.append((lvl, m)), TODAY)
        return n, sent

    def test_sends_one_info_message(self):
        n, sent = self.run_with("daily")
        self.assertEqual(n, 1)
        self.assertEqual(sent[0][0], "INFO")
        self.assertIn("$500", sent[0][1])

    def test_off_and_weekly_on_a_thursday_send_nothing(self):
        self.assertEqual(self.run_with("off")[0], 0)
        self.assertEqual(self.run_with("weekly")[0], 0)

    def test_an_unreachable_broker_still_sends_the_other_accounts(self):
        n, sent = self.run_with("daily", ira_ok=False)
        self.assertEqual(n, 1)
        self.assertIn("Schwab", sent[0][1])
        self.assertNotIn("ready to invest", sent[0][1])


if __name__ == "__main__":
    unittest.main()
