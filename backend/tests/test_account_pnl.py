"""Deposit-adjusted account P&L: withdrawals are not losses, deposits are not profits."""
import unittest

from tests._loader import load

ap = load("account_pnl")

# An invented account with the same shape as the case that prompted this: two deposits, then withdrawals that
# add up to slightly MORE than was put in, ending with an empty account. 12,000 in, 12,400 out.
ROWS = [{"id": "1", "net_amount": "7000"}, {"id": "2", "net_amount": "5000"},
        {"id": "3", "net_amount": "-1500"}, {"id": "4", "net_amount": "-900"}, {"id": "5", "net_amount": "-3000"},
        {"id": "6", "net_amount": "-7000"}]


class FakeClient:
    def __init__(self, rows=None, in_kind=None, fail=False):
        self.rows, self.in_kind, self.fail, self.calls = rows or [], in_kind or [], fail, []

    def get(self, path, params):
        self.calls.append(dict(params))
        if self.fail:
            raise RuntimeError("broker down")
        src = self.rows if params["activity_types"] == ap.CASH_TRANSFER_TYPES else self.in_kind
        start = 0
        if params.get("page_token"):
            start = next(i for i, r in enumerate(src) if r["id"] == params["page_token"]) + 1
        return src[start:start + params["page_size"]]


class SummaryTests(unittest.TestCase):
    def test_deposits_and_withdrawals_are_separated_by_sign(self):
        f = ap.summarize_flows(ROWS)
        self.assertEqual((f["deposits"], f["withdrawals"], f["net"], f["count"]), (12000.0, 12400.0, -400.0, 6))

    def test_emptied_account_that_returned_more_than_was_put_in_is_a_profit(self):
        """The reported case, with invented amounts: equity 0, put in 12,000, took out 12,400. Not a loss equal to the
        last withdrawal, not -100%: a profit of 400."""
        p = ap.pnl_from_flows(0.0, ap.summarize_flows(ROWS))
        self.assertEqual(p["total_pnl"], 400.0)
        self.assertEqual(p["return_pct"], 3.33)
        self.assertEqual((p["deposits_total"], p["withdrawals_total"], p["net_deposits"]), (12000.0, 12400.0, -400.0))
        self.assertEqual(p["pnl_basis"], "broker_cashflows")

    def test_a_deposit_is_not_counted_as_profit(self):
        p = ap.pnl_from_flows(15000.0, ap.summarize_flows([{"net_amount": "10000"}, {"net_amount": "5000"}]))
        self.assertEqual(p["total_pnl"], 0.0)

    def test_unrealized_gains_count_through_equity(self):
        p = ap.pnl_from_flows(10800.0, ap.summarize_flows([{"net_amount": "10000"}]))
        self.assertEqual((p["total_pnl"], p["return_pct"]), (800.0, 8.0))

    def test_a_partial_withdrawal_is_not_a_loss(self):
        p = ap.pnl_from_flows(7000.0, ap.summarize_flows([{"net_amount": "10000"}, {"net_amount": "-3000"}]))
        self.assertEqual(p["total_pnl"], 0.0)

    def test_no_transfers_means_no_answer_so_callers_fall_back(self):
        self.assertIsNone(ap.pnl_from_flows(100000.0, ap.summarize_flows([])))

    def test_bad_amounts_are_ignored_not_fatal(self):
        f = ap.summarize_flows([{"net_amount": "x"}, {"net_amount": None}, {"net_amount": "100"}, {}])
        self.assertEqual((f["deposits"], f["withdrawals"]), (100.0, 0.0))


class FetchTests(unittest.TestCase):
    def setUp(self):
        ap._cache.clear()

    def test_uses_the_broker_records_and_reports_in_kind_transfers(self):
        c = FakeClient(ROWS, in_kind=[{"id": "9", "net_amount": "0"}])
        p = ap.account_pnl(c, "acct-1", 0.0, now=1000.0)
        self.assertEqual((p["total_pnl"], p["in_kind_transfers"]), (400.0, 1))

    def test_follows_paging(self):
        many = [{"id": str(i), "net_amount": "1"} for i in range(250)]
        p = ap.account_pnl(FakeClient(many), "acct-2", 250.0, now=1000.0)
        self.assertEqual((p["deposits_total"], p["total_pnl"]), (250.0, 0.0))

    def test_is_cached_for_a_few_minutes(self):
        c = FakeClient(ROWS)
        ap.account_pnl(c, "acct-3", 0.0, now=1000.0)
        n = len(c.calls)
        ap.account_pnl(c, "acct-3", 5.0, now=1000.0 + 60)                       # same minute: no new broker calls
        self.assertEqual(len(c.calls), n)
        ap.account_pnl(c, "acct-3", 5.0, now=1000.0 + ap.CACHE_SECONDS + 1)     # expired: asks again
        self.assertGreater(len(c.calls), n)

    def test_a_broker_error_gives_none_instead_of_crashing_the_page(self):
        self.assertIsNone(ap.account_pnl(FakeClient(fail=True), "acct-4", 100.0, now=1000.0))
        self.assertIsNone(ap.account_pnl(FakeClient(fail=True), "acct-4", 100.0, now=1000.0 + 5))   # failure is cached briefly

    def test_an_account_without_transfers_gives_none(self):
        self.assertIsNone(ap.account_pnl(FakeClient([]), "paper-1", 100000.0, now=1000.0))


if __name__ == "__main__":
    unittest.main()
