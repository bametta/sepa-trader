"""Payday-by-payday contribution schedule for one tax year.

Spreads three things across the paychecks of the plan year:
  * the 401(k) employee deferral (a percentage of pay, checked against the IRS limit),
  * a catch-up of the previous year's open Roth IRA room, finished before that year's April 15 deadline, and
  * the plan year's own Roth IRA contributions, started once the catch-up is done.

Amounts for IRAs come from what is still unfilled in the contribution ledger, so recording a deposit changes the
remaining per-payday amounts. Nothing here moves money: it is arithmetic for the person who does.
The pure functions take plain data so they can be tested without a database; the config lives in one user setting.
"""
import json
import math
from datetime import date, timedelta

from . import ira_contributions as ic
from . import savings
from .database import get_user_setting, set_user_setting

SETTING_KEY = "contribution_plan"
BUFFER_DAYS = 14                      # the last catch-up payday is at least this long before the deadline (ACH takes days)
OWNERS = ("me", "spouse")


# ── Config ───────────────────────────────────────────────────────────────────

def default_year(today: date) -> int:
    return today.year + 1 if today.month >= 11 else today.year


def validate_config(raw: dict) -> dict:
    """Clean, range-checked config or ValueError. `anchor_payday` is any one real payday; the others follow."""
    try:
        anchor = date.fromisoformat(str(raw.get("anchor_payday")))
    except ValueError:
        raise ValueError("anchor_payday must be a date like 2026-12-31")
    period = int(raw.get("period_days") or 14)
    if period not in (7, 14):
        raise ValueError("period_days must be 7 or 14")
    pay = float(raw.get("gross_annual_pay") or 0)
    if not (0 < pay <= 10_000_000):
        raise ValueError("gross_annual_pay must be between 1 and 10,000,000")
    pct = float(raw.get("k401_pct") if raw.get("k401_pct") is not None else 0)
    if not (0 <= pct <= 100):
        raise ValueError("k401_pct must be between 0 and 100")
    out = {"anchor_payday": anchor.isoformat(), "period_days": period, "gross_annual_pay": round(pay, 2),
           "k401_pct": round(pct, 3)}
    if raw.get("year"):
        year = int(raw["year"])
        if not (2026 <= year <= 2100):
            raise ValueError("year must be between 2026 and 2100")
        out["year"] = year
    if raw.get("catchup_last_payday"):
        try:
            out["catchup_last_payday"] = date.fromisoformat(str(raw["catchup_last_payday"])).isoformat()
        except ValueError:
            raise ValueError("catchup_last_payday must be a date like 2027-03-25")
    return out


def load_config(db, uid: int) -> dict | None:
    raw = get_user_setting(db, SETTING_KEY, "", uid)
    if not raw:
        return None
    try:
        return validate_config(json.loads(raw))
    except (ValueError, TypeError):
        return None


def save_config(db, uid: int, raw: dict) -> dict:
    cfg = validate_config(raw)
    set_user_setting(db, SETTING_KEY, json.dumps(cfg), uid)
    db.commit()
    return cfg


# ── Pure schedule maths ──────────────────────────────────────────────────────

def paydays_between(anchor: date, period: int, start: date, end: date) -> list[date]:
    """Every payday on the anchor's cadence with start <= day <= end."""
    if end < start:
        return []
    k = math.ceil((start - anchor).days / period)
    d = anchor + timedelta(days=k * period)
    out = []
    while d <= end:
        out.append(d)
        d += timedelta(days=period)
    return out


def split_evenly(total: float, n: int) -> list[float]:
    """n amounts in cents that add up to exactly `total` (the first ones carry the extra cents)."""
    if n <= 0:
        return []
    cents = round(total * 100)
    base, extra = divmod(cents, n)
    return [(base + (1 if i < extra else 0)) / 100.0 for i in range(n)]


def build_plan(cfg: dict, today: date, year: int, rooms: dict, birth_year: int | None,
               include_today: bool = False) -> dict:
    """`rooms[owner]` = {"prior": room left in year-1 or 0, "current": room left in `year`}. Returns the schedule.
    Catch-up deposits go on the paydays up to `catchup_last_payday` (default: the last payday at least two weeks before
    the April 15 deadline); the plan year's IRA deposits take the paydays after that, through December."""
    anchor = date.fromisoformat(cfg["anchor_payday"])
    period = cfg["period_days"]
    deadline = ic.contribution_deadline(year - 1)
    upcoming = paydays_between(anchor, period, today if include_today else today + timedelta(days=1),
                               date(year, 12, 31))
    year_paydays = [d for d in upcoming if d.year == year]

    # 401(k): percentage of pay per payday, capped by the limit, with the percentage that would just reach the cap
    per_year = round(365.25 / period)
    gross_per = cfg["gross_annual_pay"] / per_year
    lim = savings.deferral_limit(year, birth_year)
    cap = lim["limit"]
    k_each = round(gross_per * cfg["k401_pct"] / 100.0, 2)
    all_year = paydays_between(anchor, period, date(year, 1, 1), date(year, 12, 31))   # incl. paydays already passed
    run = min(cap, k_each * (len(all_year) - len(year_paydays)))      # assume past paychecks deferred at this rate
    base, k_amounts = run, []
    for _ in year_paydays:
        a = round(min(k_each, max(0.0, cap - run)), 2)
        k_amounts.append(a)
        run += a
    k_total = round(sum(k_amounts), 2)
    pct_to_max = round(cap / (gross_per * len(all_year)) * 100, 3) if all_year else None
    k401 = {"limit": cap, "limit_estimated": lim["estimated"], "pct": cfg["k401_pct"], "per_payday": k_each,
            "year_total": round(k_each * len(all_year), 2), "scheduled_total": k_total,
            "paydays_in_year": len(all_year), "pct_to_max": pct_to_max,
            "reaches_cap_on": next((d.isoformat() for d, c in zip(year_paydays, _running(k_amounts, base))
                                    if c >= cap - 0.005), None)}
    if k401["year_total"] > cap + 1.0:            # a dollar of slack: the percentage rounds to cents per paycheck
        k401["warning"] = (f"12-month total ${k401['year_total']:,.2f} is over the ${cap:,.0f} limit: deferrals would stop "
                           f"early. {pct_to_max}% spreads the limit over all {len(all_year)} paychecks.")
    elif k401["year_total"] < cap - 1.0:
        k401["note"] = f"${cap - k401['year_total']:,.2f} of the limit goes unused at this percentage ({pct_to_max}% fills it)."

    # catch-up window
    last = date.fromisoformat(cfg["catchup_last_payday"]) if cfg.get("catchup_last_payday") else deadline - timedelta(days=BUFFER_DAYS)
    last = min(last, deadline)
    catch_days = [d for d in upcoming if d <= last] if today <= deadline else []
    ira_days = [d for d in year_paydays if d > last]
    out_rows = {d: {"date": d.isoformat(), "k401": 0.0, "catchup": {o: 0.0 for o in OWNERS},
                    "ira": {o: 0.0 for o in OWNERS}} for d in upcoming}
    for d, a in zip(year_paydays, k_amounts):
        out_rows[d]["k401"] = a
    totals = {"catchup": {}, "ira": {}}
    for o in OWNERS:
        prior, cur = rooms.get(o, {}).get("prior", 0.0), rooms.get(o, {}).get("current", 0.0)
        for d, a in zip(catch_days, split_evenly(prior, len(catch_days))):
            out_rows[d]["catchup"][o] = a
        for d, a in zip(ira_days, split_evenly(cur, len(ira_days))):
            out_rows[d]["ira"][o] = a
        totals["catchup"][o] = round(prior if catch_days else 0.0, 2)
        totals["ira"][o] = round(cur if ira_days else 0.0, 2)
    rows = []
    for d in upcoming:
        r = out_rows[d]
        r["total"] = round(r["k401"] + sum(r["catchup"].values()) + sum(r["ira"].values()), 2)
        rows.append(r)

    warnings = []
    for o in OWNERS:
        prior = rooms.get(o, {}).get("prior", 0.0)
        if prior > 0 and not catch_days:
            warnings.append(f"No paydays left before the {deadline.isoformat()} deadline for the {year - 1} catch-up "
                            f"({'yours' if o == 'me' else 'hers'}: ${prior:,.2f} open).")
    first_ira = ira_days[0].isoformat() if ira_days else None
    return {"year": year, "prior_year": year - 1, "deadline": deadline.isoformat(), "k401": k401, "rows": rows,
            "catchup": {"paydays": len(catch_days), "last_payday": catch_days[-1].isoformat() if catch_days else None,
                        "totals": totals["catchup"],
                        "per_payday": {o: (out_rows[catch_days[0]]["catchup"][o] if catch_days else 0.0) for o in OWNERS}},
            "ira": {"paydays": len(ira_days), "first_payday": first_ira, "totals": totals["ira"],
                    "per_payday": {o: (out_rows[ira_days[0]]["ira"][o] if ira_days else 0.0) for o in OWNERS}},
            "warnings": warnings}


def _running(vals, start: float = 0.0):
    s = start
    for v in vals:
        s += v
        yield round(s, 2)


# ── Database glue ────────────────────────────────────────────────────────────

def get_plan(db, uid: int, today: date | None = None, include_today: bool = False) -> dict:
    today = today or date.today()
    cfg = load_config(db, uid)
    if not cfg:
        return {"configured": False, "year": default_year(today)}
    year = cfg.get("year") or default_year(today)
    rooms, birth = {}, None
    for o in OWNERS:
        s = ic.summary(db, uid, today, owner=o, extra_years=(year - 1, year))
        by = {y["year"]: y for y in s["years"]}
        rooms[o] = {"prior": by[year - 1]["remaining"] if today <= ic.contribution_deadline(year - 1) else 0.0,
                    "current": by[year]["remaining"]}
        if o == "me":
            birth = s["inputs"]["birth_year"]
    return {"configured": True, "config": cfg, **build_plan(cfg, today, year, rooms, birth, include_today)}


# ── Payday reminder ──────────────────────────────────────────────────────────

def payday_reminder(plan: dict, today: date) -> str | None:
    """Telegram text for a payday that carries a Roth IRA deposit (last year's catch-up, or this year's); None on other
    days. `plan` must have been built with include_today so that today's row is present."""
    if not plan.get("configured"):
        return None
    row = next((r for r in plan["rows"] if r["date"] == today.isoformat()), None)
    if not row:
        return None
    kind = "catchup" if any(row["catchup"].values()) else "ira" if any(row["ira"].values()) else None
    if kind is None:
        return None
    deadline = date.fromisoformat(plan["deadline"])
    year = plan["prior_year"] if kind == "catchup" else plan["year"]
    parts = [f"{'you' if o == 'me' else 'her'} ${row[kind][o]:,.2f}" for o in OWNERS if row[kind][o]]
    label = "catch-up " if kind == "catchup" else ""
    later = [r for r in plan["rows"] if r["date"] > row["date"] and any(r[kind].values())]
    if later:
        tail = f"{len(later)} more {label}payday{'s' if len(later) != 1 else ''} after this, the last on {later[-1]['date']}."
    else:
        tail = f"This is the last scheduled {label}payday."
    designate = f"Designate {year} as the tax year when you deposit (it cannot be changed afterward)."
    if kind == "catchup" and today.year == year:
        stamp = f"A deposit that posts by Dec 31 counts as {year} by default; after that, designate {year} yourself."
    elif kind == "ira" and today > deadline:
        stamp = f"It counts as {year} by default."          # after Apr 15 the prior year is closed
    else:
        stamp = designate                                    # Jan 1 - Apr 15: the year must be chosen
    end = f" Deadline {deadline.isoformat()}." if kind == "catchup" else ""
    return (f"Payday: {year} Roth IRA {label}deposit due — {' and '.join(parts)}. "
            f"ACH takes several business days, so start it today. {stamp} Record it in the IRA ledger with tax year "
            f"{year} once it posts. {tail}{end}")
