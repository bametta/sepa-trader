"""Retirement check-in message: one short Telegram note covering every retirement account the app tracks.

Replaces the paper-trading chatter. Read-only: it never trades and never touches the broker beyond reading balances.
Pure formatting lives in `digest_text`; `run_digest` gathers the numbers.
"""
import logging
import re
from datetime import date

from sqlalchemy import text

from .database import get_user_setting

logger = logging.getLogger(__name__)

MIN_DEPLOY_USD = 25.0        # settled IRA cash below this isn't worth mentioning
MODES = ("off", "daily", "weekly")


def _clean(s: str) -> str:
    """Telegram Markdown breaks on stray * _ ` [ characters in names."""
    return re.sub(r"[*_`\[\]]", "", str(s or "")).strip()


def usd(v: float) -> str:
    return f"${v:,.0f}"


def digest_text(summary: dict, prev: dict | None, ira: dict | None, today: date) -> str | None:
    """`summary` is savings_service.get_state (total, retirement_total, accounts, by_owner).
    `prev` is the last stored snapshot {as_of: date, total: float} or None.
    `ira` is {spendable, cash, mode: 'off'|'buy_only'|'true', halted: bool} or None when not connected."""
    total = float(summary.get("total") or 0.0)
    if total <= 0:
        return None
    lines = [f"*Retirement check-in* · {today.strftime('%a %b %d')}"]
    head = f"Tracked total: *{usd(total)}*"
    if prev and prev.get("total"):
        diff = total - float(prev["total"])
        head += f" ({'+' if diff >= 0 else '-'}{usd(abs(diff))} since {prev['as_of'].strftime('%b %d')}, includes deposits and transfers)"
    lines.append(head)

    owners = summary.get("by_owner") or {}
    if len(owners) > 1:
        names = {"me": "Yours", "spouse": "Hers"}
        lines.append(" · ".join(f"{names.get(k, _clean(k))} {usd(v)}" for k, v in owners.items() if v))

    accts = [a for a in summary.get("accounts", []) if a.get("value")]
    for a in sorted(accts, key=lambda a: -a["value"])[:8]:
        who = " (hers)" if a.get("owner") == "spouse" else ""
        lines.append(f"• {_clean(a['provider'])} {_clean(a['name'])}{who}: {usd(a['value'])}")

    if ira:
        mode = {"false": "manual", "buy_only": "buys only", "true": "full auto"}.get(str(ira.get("mode")), "manual")
        if ira.get("halted"):
            lines.append("⛔ IRA trading is HALTED (kill switch).")
        spendable = float(ira.get("spendable") or 0.0)
        if spendable >= MIN_DEPLOY_USD:
            lines.append(f"💵 IRA cash ready to invest: *{usd(spendable)}* settled. Open the IRA tab and press "
                         f"Preview (auto-rebalance: {mode}).")
        else:
            lines.append(f"IRA auto-rebalance: {mode}. No settled cash waiting.")
    return "\n".join(lines)


def should_send(mode: str, today: date) -> bool:
    if mode == "off":
        return False
    if mode == "weekly":
        return today.weekday() == 4          # Friday
    return today.weekday() < 5               # daily = every weekday


def _previous_snapshot(db, uid: int, today: date) -> dict | None:
    row = db.execute(
        text("SELECT as_of, total FROM savings_history WHERE user_id = :u AND as_of < :d ORDER BY as_of DESC LIMIT 1"),
        {"u": uid, "d": today}).fetchone()
    return {"as_of": row[0], "total": float(row[1])} if row else None


def run_digest(db, notify, today: date) -> int:
    """Send the check-in to every user who has it on. Returns how many were sent."""
    from . import ira_manager, savings_service
    sent = 0
    for (uid,) in db.execute(text("SELECT id FROM users ORDER BY id")).fetchall():
        try:
            mode = (get_user_setting(db, "retirement_digest", "daily", uid) or "daily").strip().lower()
            if mode not in MODES or not should_send(mode, today):
                continue
            prev = _previous_snapshot(db, uid, today)
            summary = savings_service.get_state(db, uid, record=True)
            ira = None
            if ira_manager.has_credentials(db, uid):
                try:
                    snap = ira_manager.get_snapshot(db, uid)
                    cfg = ira_manager.get_config(db, uid)
                    ira = {"spendable": snap["spendable"], "cash": snap["cash"], "halted": cfg["halted"],
                           "mode": ("true" if cfg["auto_sells"] else "buy_only" if cfg["enabled"] else "false")}
                except Exception as exc:
                    logger.warning("retirement digest: IRA unavailable uid=%s: %s", uid, exc)
            msg = digest_text(summary, prev, ira, today)
            if msg:
                notify(msg, "INFO")
                sent += 1
        except Exception as exc:
            logger.error("retirement digest uid=%s failed: %s", uid, exc)
            db.rollback()
    return sent
