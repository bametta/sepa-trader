"""
Deposit-adjusted profit and loss for a broker account, from the broker's own record of money moved in and out.

Why: the portfolio-history "profit_loss" figure counts a withdrawal as a loss (take $3,000 out and it shows -$3,000),
and "net vs deposits" compared the balance with a hand-typed deposit figure, so a withdrawn account read -100%.
The honest number is   profit = equity - (deposits - withdrawals)   using the transfers the broker recorded.

Only cash transfers are counted (ACH deposits and withdrawals, cash journals, ACAT cash). Securities moved in kind
carry no cash amount, so an account that received holdings that way is flagged rather than trusted. An account
with no recorded transfers reports None and callers fall back to the portfolio history. (Alpaca records a paper
account's starting balance as a deposit, so paper accounts get a figure too.)
"""
import logging
import time

logger = logging.getLogger(__name__)

CASH_TRANSFER_TYPES = "CSD,CSW,ACATC,JNLC"        # deposits, withdrawals, ACAT cash, cash journals
IN_KIND_TYPES = "ACATS,JNLS"                       # securities moved in kind: no cash amount to count
PAGE = 100
MAX_PAGES = 20
CACHE_SECONDS = 600
FAIL_CACHE_SECONDS = 60

_cache: dict = {}


def _amount(row: dict) -> float:
    try:
        return float(row.get("net_amount") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def summarize_flows(rows: list[dict]) -> dict:
    """Totals from transfer activity rows (amounts are signed: deposits positive, withdrawals negative)."""
    deposits = sum(a for a in map(_amount, rows) if a > 0)
    withdrawals = -sum(a for a in map(_amount, rows) if a < 0)
    return {"deposits": round(deposits, 2), "withdrawals": round(withdrawals, 2),
            "net": round(deposits - withdrawals, 2), "count": len(rows)}


def pnl_from_flows(equity: float, flows: dict, in_kind: int = 0) -> dict | None:
    """Profit since inception after removing money put in or taken out. None when the broker recorded no transfers."""
    if not flows or flows.get("count", 0) == 0:
        return None
    pnl = equity - flows["net"]
    deposits = flows["deposits"]
    return {"total_pnl": round(pnl, 2),
            "return_pct": round(pnl / deposits * 100, 2) if deposits > 0 else None,
            "deposits_total": deposits, "withdrawals_total": flows["withdrawals"], "net_deposits": flows["net"],
            "pnl_basis": "broker_cashflows", "in_kind_transfers": in_kind}


def _fetch(client, types: str) -> list[dict]:
    """All activity rows of these types, oldest first, following the broker's paging."""
    out, token = [], None
    for _ in range(MAX_PAGES):
        params = {"activity_types": types, "page_size": PAGE, "direction": "asc"}
        if token:
            params["page_token"] = token
        page = client.get("/account/activities", params)
        rows = page if isinstance(page, list) else []
        out += rows
        if len(rows) < PAGE:
            break
        token = rows[-1].get("id")
        if not token:
            break
    return out


def account_pnl(client, account_key: str, equity: float, now: float | None = None) -> dict | None:
    """Deposit-adjusted P&L for one account, cached for a few minutes. Never raises: any broker problem gives None."""
    now = time.time() if now is None else now
    hit = _cache.get(account_key)
    if hit and now < hit["until"]:
        flows, in_kind = hit["flows"], hit["in_kind"]
    else:
        try:
            flows = summarize_flows(_fetch(client, CASH_TRANSFER_TYPES))
            in_kind = len(_fetch(client, IN_KIND_TYPES))
            _cache[account_key] = {"flows": flows, "in_kind": in_kind, "until": now + CACHE_SECONDS}
        except Exception as exc:
            logger.warning("account_pnl: broker cash flows unavailable for %s: %s", account_key, exc)
            _cache[account_key] = {"flows": None, "in_kind": 0, "until": now + FAIL_CACHE_SECONDS}
            return None
    return pnl_from_flows(equity, flows, in_kind) if flows else None
