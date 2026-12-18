"""
Savings tracker: one place for every account across providers (401k, IRA, self-directed IRA,
taxable...). Manual-first and credential-free: holdings are entered or pasted as CSV. A holding is
either a ticker with a quantity (priced live) or a manual value with an as-of date (core funds,
real estate, notes). Pure functions do the valuation and aggregation; a thin DB layer persists.

Planning aid only, not financial advice.
"""
import csv
import io
from datetime import date, timedelta

from sqlalchemy import text

from .ira_data import EQUITY_BUCKETS, REFERENCE

ACCOUNT_TYPES = {
    "401k": "pre_tax", "roth_401k": "roth", "ira": "pre_tax", "roth_ira": "roth",
    "sdira": "pre_tax", "roth_sdira": "roth", "hsa": "hsa", "taxable": "taxable", "other": "other",
}
CLASSES = ("us_large", "us_midsmall", "intl_dev", "intl_em", "reit", "bonds_agg", "bonds_tips", "gold", "cash",
           "company_stock", "crypto", "alt_real_estate", "alt_private", "alt_other", "other")
EQUITY_CLASSES = set(EQUITY_BUCKETS) | {"company_stock"}
ILLIQUID_DEFAULT = {"alt_real_estate", "alt_private", "alt_other"}

STALE_DAYS = {"liquid": 90, "illiquid": 180}
LIMITS = {"position_pct": 0.25, "company_stock_pct": 0.10, "illiquid_pct": 0.25, "tech_theme_pct": 0.30}
# Technology / semiconductor / AI funds: different tickers, but they hold many of the same companies, so they behave
# like one big bet. Broad funds (VTI, VOO...) hold tech too and are deliberately not counted here.
TECH_THEME = {"QQQ", "QQQM", "SMH", "SOXX", "SOXQ", "XLK", "VGT", "FTEC", "IYW", "IGV", "BOTZ", "ROBO", "AIQ",
              "ARKK", "ARKW", "ARKQ", "CIBR", "SKYY", "FDN", "WCLD", "XSD", "PSI"}
MAX_HOLDINGS = 500
MAX_CSV_CHARS = 200_000
CSV_COLUMNS = ("symbol", "name", "quantity", "value", "asset_class", "illiquid", "as_of")


# ── Parsing / validation ──────────────────────────────────────────────────────

def _num(raw, field: str, line: int) -> float | None:
    raw = (raw or "").strip().replace(",", "").replace("$", "")
    if raw == "":
        return None
    try:
        v = float(raw)
    except ValueError:
        raise ValueError(f"line {line}: {field} '{raw}' is not a number")
    if v < 0 or v > 1e10:
        raise ValueError(f"line {line}: {field} must be between 0 and 10,000,000,000")
    return v


def parse_holdings_csv(raw: str, today: date | None = None) -> list[dict]:
    """CSV with a header row using any of: symbol,name,quantity,value,asset_class,illiquid,as_of.
    All-or-nothing: raises ValueError listing every problem."""
    today = today or date.today()
    if len(raw) > MAX_CSV_CHARS:
        raise ValueError("CSV is too large")
    rows = [r for r in csv.reader(io.StringIO(raw.strip())) if any(c.strip() for c in r)]
    if not rows:
        return []
    header = [c.strip().lower() for c in rows[0]]
    unknown = [c for c in header if c not in CSV_COLUMNS]
    if unknown:
        raise ValueError(f"unknown column(s): {', '.join(unknown)}. Allowed: {', '.join(CSV_COLUMNS)}")
    if "symbol" not in header and "name" not in header:
        raise ValueError("the header must include 'symbol' or 'name'")
    if len(rows) - 1 > MAX_HOLDINGS:
        raise ValueError(f"too many holdings (max {MAX_HOLDINGS})")
    out, errors = [], []
    for i, row in enumerate(rows[1:], start=2):
        cell = {h: (row[j].strip() if j < len(row) else "") for j, h in enumerate(header)}
        try:
            symbol = cell.get("symbol", "").upper() or None
            name = cell.get("name", "") or symbol
            if not name:
                raise ValueError(f"line {i}: needs a symbol or a name")
            qty, val = _num(cell.get("quantity"), "quantity", i), _num(cell.get("value"), "value", i)
            if qty is None and val is None:
                raise ValueError(f"line {i}: needs a quantity or a value")
            if qty is not None and not symbol:
                raise ValueError(f"line {i}: a quantity needs a symbol to price it (or use value)")
            cls = (cell.get("asset_class") or "auto").lower()
            if cls != "auto" and cls not in CLASSES:
                raise ValueError(f"line {i}: asset_class '{cls}' must be 'auto' or one of {', '.join(CLASSES)}")
            ill_raw = (cell.get("illiquid") or "").lower()
            illiquid = ill_raw in ("1", "true", "yes", "y") or (not ill_raw and cls in ILLIQUID_DEFAULT)
            as_of = date.fromisoformat(cell["as_of"]) if cell.get("as_of") else today
            if as_of > today:
                raise ValueError(f"line {i}: as_of cannot be in the future")
            out.append({"symbol": symbol, "name": name[:120], "quantity": qty, "manual_value": val,
                        "asset_class": cls, "illiquid": illiquid, "as_of": as_of})
        except ValueError as exc:
            errors.append(str(exc) if str(exc).startswith("line") else f"line {i}: {exc}")
    if errors:
        raise ValueError("; ".join(errors[:12]) + (f" (+{len(errors) - 12} more)" if len(errors) > 12 else ""))
    return out


def holdings_to_csv(holdings: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(CSV_COLUMNS)
    for h in holdings:
        w.writerow([h.get("symbol") or "", h["name"], "" if h.get("quantity") is None else h["quantity"],
                    "" if h.get("manual_value") is None else h["manual_value"], h.get("asset_class", "auto"),
                    "true" if h.get("illiquid") else "", h["as_of"].isoformat() if h.get("as_of") else ""])
    return buf.getvalue()


CONTRIBUTION_SOURCES = ("employee", "employer")
OWNERS = ("me", "spouse")            # whose account it is; contribution limits are per person


def validate_account(provider: str, name: str, account_type: str, annual_contribution,
                     contribution_source="employee", max_deferral=False, owner="me") -> dict:
    provider, name = (provider or "").strip(), (name or "").strip()
    if owner not in OWNERS:
        raise ValueError(f"owner must be one of: {', '.join(OWNERS)}")
    if not (1 <= len(provider) <= 60) or not (1 <= len(name) <= 100):
        raise ValueError("provider (1-60 chars) and name (1-100 chars) are required")
    if account_type not in ACCOUNT_TYPES:
        raise ValueError(f"account_type must be one of: {', '.join(ACCOUNT_TYPES)}")
    if contribution_source not in CONTRIBUTION_SOURCES:
        raise ValueError(f"contribution_source must be one of: {', '.join(CONTRIBUTION_SOURCES)}")
    try:
        contrib = float(annual_contribution or 0)
    except (TypeError, ValueError):
        raise ValueError("annual_contribution must be a number")
    if not (0 <= contrib <= 10_000_000):
        raise ValueError("annual_contribution must be between 0 and 10,000,000")
    if max_deferral and not (account_type in K401_TYPES and contribution_source == "employee"):
        raise ValueError("only your own 401(k) or Roth 401(k) account can follow the IRS deferral limit")
    return {"provider": provider, "name": name, "account_type": account_type, "annual_contribution": contrib,
            "contribution_source": contribution_source, "max_deferral": bool(max_deferral), "owner": owner}


def retirement_need(spend: float, va: float, ss: float, other: float, claim_age: int, retire_age: int,
                    safe_rate: float) -> dict:
    """What the portfolio must supply once guaranteed income is counted (today's dollars, pre-tax view).

    `va` and `other` are assumed to be paid from retirement; Social Security starts at `claim_age`. Years between
    retirement and claiming need the portfolio to cover the missing Social Security as well (the 'bridge'), which is
    added undiscounted so the estimate stays conservative. Taxes on pre-tax withdrawals are not modelled."""
    if safe_rate <= 0:
        raise ValueError("safe_rate must be positive")
    spend, va, ss, other = (max(0.0, float(x or 0.0)) for x in (spend, va, ss, other))
    base = spend - va - other
    early = max(0.0, base - (ss if claim_age <= retire_age else 0.0))
    later = max(0.0, base - ss)
    bridge = max(0, claim_age - retire_age)
    required = later / safe_rate + (early - later) * bridge
    return {"spend": round(spend), "need_early": round(early), "need_later": round(later), "bridge_years": bridge,
            "guaranteed_early": round(va + other + (ss if claim_age <= retire_age else 0.0)),
            "guaranteed_later": round(va + other + ss), "required_portfolio": round(required),
            "covered": required <= 0}


# 401(k) employee elective-deferral limits (from memory; verify at irs.gov each year):
# year -> (base, catch-up at 50+, catch-up at 60-63 which replaces the 50+ amount)
# year -> (employee deferral, age-50 catch-up, ages 60-63 catch-up). 2027 per IRS release IR-2026-136 (Nov 12, 2026).
DEFERRAL_LIMITS = {2025: (23500.0, 7500.0, 11250.0), 2026: (24500.0, 8000.0, 11250.0),
                   2027: (25500.0, 8500.0, 11750.0)}
K401_TYPES = ("401k", "roth_401k")


def deferral_limit(year: int, birth_year: int | None) -> dict:
    base, catch, super_catch = DEFERRAL_LIMITS.get(year) or DEFERRAL_LIMITS[max(DEFERRAL_LIMITS)]
    age = (year - birth_year) if birth_year else None
    if age is not None and 60 <= age <= 63:
        add, label = super_catch, "catch-up for ages 60-63"
    elif age is not None and age >= 50:
        add, label = catch, "catch-up for age 50+"
    else:
        add, label = 0.0, None
    return {"year": year, "limit": base + add, "catch_up": add, "catch_up_label": label,
            "estimated": year not in DEFERRAL_LIMITS}


def plan_deferrals(accounts: list[dict], year: int, birth_year: int | None,
                   spouse_birth_year: int | None = None) -> list[dict]:
    """Per person and provider (= per plan): the person's own contributions across the plan's 401(k)/Roth 401(k)
    accounts against the employee deferral limit, which pre-tax and Roth deferrals share. Employer-funded accounts
    (the match) don't count toward that limit. The limit is per person, and the age-based catch-up uses that
    person's own birth year."""
    plans: dict[tuple, dict] = {}
    for a in accounts:
        if a["account_type"] not in K401_TYPES or a["annual_contribution"] <= 0:
            continue
        p = plans.setdefault((a.get("owner", "me"), a["provider"]), {"employee": 0.0, "employer": 0.0})
        p["employer" if a.get("contribution_source") == "employer" else "employee"] += a["annual_contribution"]
    out = []
    for (owner, provider), p in plans.items():
        lim = deferral_limit(year, spouse_birth_year if owner == "spouse" else birth_year)
        out.append({"provider": provider, "owner": owner, **lim, "employee_planned": round(p["employee"], 2),
                    "employer_planned": round(p["employer"], 2),
                    "over_by": round(max(0.0, p["employee"] - lim["limit"]), 2),
                    "room_left": round(max(0.0, lim["limit"] - p["employee"]), 2)})
    return out


# ── Valuation / aggregation (pure) ────────────────────────────────────────────

def value_holding(h: dict, price: float | None) -> tuple[float, str]:
    if h.get("quantity") is not None and price:
        return float(h["quantity"]) * float(price), "live"
    if h.get("manual_value") is not None:
        return float(h["manual_value"]), "manual"
    return 0.0, "missing"


def exposure(h: dict) -> dict:
    cls = h.get("asset_class") or "auto"
    if cls != "auto":
        return {cls: 1.0}
    ref = REFERENCE.get((h.get("symbol") or "").upper())
    return dict(ref["exposure"]) if ref else {"unclassified": 1.0}


def is_single_name(h: dict) -> bool:
    """True for holdings where concentration is a real risk (a single company, coin or unknown ticker),
    not for diversified funds. Heuristic: known ETFs and 5-letter mutual-fund tickers ending in X are funds;
    manual core funds with an explicit class are funds; employer stock and crypto are single names."""
    cls = h.get("asset_class") or "auto"
    if cls in ("company_stock", "crypto"):
        return True
    sym = (h.get("symbol") or "").upper()
    if sym in TECH_THEME:                 # a sector bet, even though it is a fund
        return True
    if cls != "auto" or not sym:
        return False
    if sym in REFERENCE or (len(sym) == 5 and sym.endswith("X")):
        return False
    return True


def tax_bucket(account_type: str) -> str:
    return ACCOUNT_TYPES.get(account_type, "other")


def _add(d: dict, k, v):
    d[k] = d.get(k, 0.0) + v


def build_summary(accounts: list[dict], prices: dict, today: date | None = None,
                  birth_year: int | None = None, spouse_birth_year: int | None = None) -> dict:
    """`accounts`: [{id, provider, name, account_type, retirement, annual_contribution, contribution_source,
    read_only, holdings: [...]}]. `prices`: {SYMBOL: price}. Returns totals, breakdowns and warnings."""
    today = today or date.today()
    total = retirement_total = illiquid_total = 0.0
    by_provider, by_tax, by_class, positions = {}, {}, {}, {}
    by_owner = {"me": 0.0, "spouse": 0.0}
    out_accounts, warnings = [], []
    stale, missing, unclassified = [], [], 0.0
    tech_total, tech_syms, tech_by_sym = 0.0, set(), {}

    for a in accounts:
        acct_value = 0.0
        rows = []
        for h in a["holdings"]:
            sym = (h.get("symbol") or "").upper() or None
            val, source = value_holding(h, prices.get(sym) if sym else None)
            exp = exposure(h)
            acct_value += val
            for cls, frac in exp.items():
                _add(by_class, cls, val * frac)
            if "unclassified" in exp:
                unclassified += val
            illiquid = bool(h.get("illiquid"))
            if illiquid:
                illiquid_total += val
            key = sym or h["name"]
            p = positions.setdefault(key, {"symbol": sym, "name": h["name"], "value": 0.0, "single": False})
            p["value"] += val
            p["single"] = p["single"] or is_single_name(h)
            if sym in TECH_THEME:
                tech_total += val
                tech_syms.add(sym)
                tech_by_sym[sym] = tech_by_sym.get(sym, 0.0) + val
            as_of = h.get("as_of")
            age = (today - as_of).days if as_of else None
            is_stale = (source == "manual" and age is not None
                        and age > STALE_DAYS["illiquid" if illiquid else "liquid"])
            if is_stale:
                stale.append(f"{a['provider']} / {h['name']} (valued {as_of.isoformat()})")
            if source == "missing":
                missing.append(f"{a['provider']} / {h['name']}")
            rows.append({**{k: h.get(k) for k in ("id", "symbol", "name", "quantity", "manual_value", "asset_class",
                                                  "illiquid")},
                         "as_of": as_of.isoformat() if as_of else None, "value": round(val, 2), "source": source,
                         "price": prices.get(sym) if sym else None, "stale": is_stale})
        total += acct_value
        if a.get("retirement", True):
            retirement_total += acct_value
        _add(by_provider, a["provider"], acct_value)
        by_owner[a.get("owner", "me")] = by_owner.get(a.get("owner", "me"), 0.0) + acct_value
        _add(by_tax, tax_bucket(a["account_type"]), acct_value)
        for r in rows:
            r["pct_of_account"] = round(r["value"] / acct_value, 4) if acct_value else 0.0
        contrib = float(a.get("annual_contribution") or 0)
        source = a.get("contribution_source") or "employee"
        max_def = bool(a.get("max_deferral"))
        if max_def:                                   # follows the IRS limit (with catch-up) instead of a typed amount
            owner_birth = spouse_birth_year if a.get("owner") == "spouse" else birth_year
            contrib = deferral_limit(today.year, owner_birth)["limit"]
        out_accounts.append({
            "id": a["id"], "provider": a["provider"], "name": a["name"], "account_type": a["account_type"],
            "tax": tax_bucket(a["account_type"]), "retirement": a.get("retirement", True),
            "annual_contribution": contrib, "contribution_source": source, "max_deferral": max_def,
            "read_only": bool(a.get("read_only")), "owner": a.get("owner", "me"),
            "value": round(acct_value, 2), "holdings": sorted(rows, key=lambda r: -r["value"]),
        })

    deferrals = plan_deferrals(out_accounts, today.year, birth_year, spouse_birth_year)
    for d in deferrals:
        if d["over_by"] > 0:
            who = "her" if d.get("owner") == "spouse" else "your"
            warnings.append({"code": "DEFERRAL_OVER_LIMIT", "severity": "warn", "detail": (
                f"{d['provider']}: {who} planned contributions of ${d['employee_planned']:,.0f} are over the "
                f"{d['year']} employee deferral limit of ${d['limit']:,.0f} by ${d['over_by']:,.0f}. Excess "
                "deferrals are taxed twice unless corrected, so confirm with your plan. "
                "(Limits are from memory; verify them.)")})

    pct = lambda v: round(v / total, 4) if total else 0.0
    equity = sum(v for c, v in by_class.items() if c in EQUITY_CLASSES)
    top = sorted(positions.values(), key=lambda p: -p["value"])[:10]
    top = [{**p, "value": round(p["value"], 2), "pct": pct(p["value"])} for p in top]

    if not accounts:
        warnings.append({"code": "NO_ACCOUNTS", "severity": "info", "detail": "Add an account to start tracking."})
    if stale:
        warnings.append({"code": "STALE_VALUATION", "severity": "warn",
                         "detail": "Manual values are out of date: " + "; ".join(stale[:6])})
    if missing:
        warnings.append({"code": "MISSING_VALUE", "severity": "warn",
                         "detail": "No price or value for: " + "; ".join(missing[:6])})
    if unclassified > 0.005 * (total or 1):
        warnings.append({"code": "UNCLASSIFIED", "severity": "warn",
                         "detail": f"${unclassified:,.0f} is in holdings without an asset class, so allocation is understated."})
    tech_over = pct(tech_total) > LIMITS["tech_theme_pct"]
    for p in top[:3]:
        if (p["symbol"] or "").upper() in TECH_THEME and tech_over:
            continue                                   # already covered by the (broader) TECH_THEME warning below
        if p["pct"] > LIMITS["position_pct"] and p["single"]:
            warnings.append({"code": "CONCENTRATION", "severity": "warn",
                             "detail": f"{p['name']} is {p['pct']:.0%} of everything you track."})
    if tech_over:
        biggest = max(((s, v) for s, v in tech_by_sym.items()), key=lambda kv: kv[1])
        warnings.append({"code": "TECH_THEME", "severity": "warn",
                         "detail": f"Tech / semiconductor / AI funds ({', '.join(sorted(tech_syms))}) are "
                                   f"{pct(tech_total):.0%} of everything you track; {biggest[0]} alone is "
                                   f"{pct(biggest[1]):.0%}. They hold many of the same companies, so they move "
                                   f"together."})
    if pct(by_class.get("company_stock", 0.0)) > LIMITS["company_stock_pct"]:
        warnings.append({"code": "COMPANY_STOCK", "severity": "warn",
                         "detail": f"Employer stock is {pct(by_class['company_stock']):.0%} of your total."})
    if retirement_total and illiquid_total / retirement_total > LIMITS["illiquid_pct"]:
        warnings.append({"code": "ILLIQUID_HIGH", "severity": "warn",
                         "detail": f"Illiquid assets are {illiquid_total / retirement_total:.0%} of retirement savings."})

    return {
        "as_of": today.isoformat(), "total": round(total, 2), "retirement_total": round(retirement_total, 2),
        "accounts": out_accounts,
        "by_provider": {k: round(v, 2) for k, v in sorted(by_provider.items(), key=lambda kv: -kv[1])},
        "by_owner": {k: round(v, 2) for k, v in by_owner.items()},
        "by_tax": {k: round(v, 2) for k, v in sorted(by_tax.items(), key=lambda kv: -kv[1])},
        "by_class": {k: round(v, 2) for k, v in sorted(by_class.items(), key=lambda kv: -kv[1])},
        "equity_share": pct(equity), "illiquid_share": pct(illiquid_total),
        "by_theme": {"tech": round(tech_total, 2), "tech_pct": pct(tech_total)},
        "positions": top, "warnings": warnings, "deferrals": deferrals,
    }


def update_reminder(accounts: list[dict], today: date | None = None, max_age: int = 45) -> str | None:
    """Quarterly nudge to refresh hand-tracked accounts. None when there is nothing to track.
    Read-only (Alpaca) accounts update themselves and are skipped."""
    today = today or date.today()
    lines = []
    for a in accounts:
        if a.get("read_only"):
            continue
        dates = [h["as_of"] for h in a.get("holdings", []) if h.get("as_of")]
        label = f"{a['provider']} / {a['name']}"
        if not dates:
            lines.append(f"- {label}: no holdings recorded yet")
            continue
        age = (today - max(dates)).days
        if age > max_age:
            lines.append(f"- {label}: last updated {max(dates).isoformat()} ({age} days ago)")
        else:
            lines.append(f"- {label}: updated {age} days ago (fine)")
    if not lines:
        return None
    return ("Quarterly savings check-in: re-import or update your accounts so the totals, trade helper and "
            "concentration checks stay accurate.\n" + "\n".join(lines))


def is_last_business_day(d: date) -> bool:
    """Last Mon-Fri of the month. Market holidays are not modelled, so a holiday-shortened month may be a day off."""
    if d.weekday() >= 5:
        return False
    nxt = d + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt.month != d.month


def month_end_reminder(accounts: list[dict], today: date | None = None, min_cash: float = 25.0) -> str | None:
    """Month-end buy day: how much cash is waiting in each hand-traded account. None when there is nothing to buy."""
    today = today or date.today()
    lines, total = [], 0.0
    for a in accounts:
        if a.get("read_only"):
            continue
        cash = sum(float(h.get("manual_value") or 0.0) for h in a.get("holdings", [])
                   if h.get("asset_class") == "cash")
        if cash >= min_cash:
            who = " (hers)" if a.get("owner") == "spouse" else ""
            lines.append(f"- {a['provider']} / {a['name']}{who}: ${cash:,.0f}")
            total += cash
    if not lines:
        return None
    return (f"Month-end buy day. ${total:,.0f} is waiting in your accounts:\n" + "\n".join(lines) +
            "\nUpdate the balances (re-import the files), then run the trade helper in cash-only mode.")


def dip_alert_text(dips: dict, tech_pct: float, cash: float, today: date, last_alerted: dict | None = None,
                   hard: float = 0.40, threshold: float = 0.10, cooldown_days: int = 7,
                   cash_hers: float = 0.0) -> tuple[str | None, list[str]]:
    """Mid-month nudge: a tech fund is in a dip AND the trade helper would allow buying it (tech share under the hard
    ceiling). Each fund is mentioned at most once per `cooldown_days`. Returns (message, funds mentioned)."""
    if tech_pct >= hard or cash <= 0:
        return None, []
    last_alerted = last_alerted or {}
    fresh = sorted(s for s, off in dips.items()
                   if off is not None and off <= -threshold
                   and (last_alerted.get(s) is None or (today - last_alerted[s]).days >= cooldown_days))
    if not fresh:
        return None, []
    funds = ", ".join(f"{s} ({-dips[s]:.0%} below its 52-week high)" for s in fresh)
    return (f"Dip watch: {funds}. Tech funds are {tech_pct:.0%} of everything you track (the helper allows dip buys "
            f"up to {hard:.0%}, using at most 25% of the run's cash) and ${cash:,.0f} is sitting in your accounts"
            + (f" (${cash_hers:,.0f} of it in her accounts)" if cash_hers > 0 else "") + ". "
            "A dip can keep falling. Run the trade helper if you want to act."), fresh


# ── Database ──────────────────────────────────────────────────────────────────

def _holding_row(r) -> dict:
    return {"id": r[0], "account_id": r[1], "symbol": r[2], "name": r[3], "asset_class": r[4],
            "quantity": float(r[5]) if r[5] is not None else None,
            "manual_value": float(r[6]) if r[6] is not None else None, "as_of": r[7], "illiquid": r[8]}


def load_accounts(db, uid: int) -> list[dict]:
    accts = db.execute(
        text("""SELECT id, provider, name, account_type, annual_contribution, retirement, notes, contribution_source,
                       max_deferral, owner
                FROM savings_accounts WHERE user_id = :u AND is_active ORDER BY provider, name"""),
        {"u": uid}).fetchall()
    ids = [a[0] for a in accts]
    holds: dict[int, list] = {i: [] for i in ids}
    if ids:
        for r in db.execute(
            text("""SELECT id, account_id, symbol, name, asset_class, quantity, manual_value, as_of, illiquid
                    FROM savings_holdings WHERE account_id = ANY(:ids) ORDER BY id"""), {"ids": ids}).fetchall():
            holds[r[1]].append(_holding_row(r))
    return [{"id": a[0], "provider": a[1], "name": a[2], "account_type": a[3],
             "annual_contribution": float(a[4] or 0), "retirement": bool(a[5]), "notes": a[6] or "",
             "contribution_source": a[7] or "employee", "max_deferral": bool(a[8]), "owner": a[9] or "me",
             "holdings": holds[a[0]]} for a in accts]


def create_account(db, uid: int, provider, name, account_type, annual_contribution=0, retirement=True, notes="",
                   contribution_source="employee", max_deferral=False, owner="me") -> int:
    v = validate_account(provider, name, account_type, annual_contribution, contribution_source, max_deferral, owner)
    new_id = db.execute(
        text("""INSERT INTO savings_accounts
                (user_id, provider, name, account_type, annual_contribution, contribution_source, max_deferral,
                 retirement, notes, owner)
                VALUES (:u, :p, :n, :t, :c, :s, :md, :r, :no, :ow) RETURNING id"""),
        {"u": uid, "p": v["provider"], "n": v["name"], "t": v["account_type"], "c": v["annual_contribution"],
         "s": v["contribution_source"], "md": v["max_deferral"], "r": bool(retirement),
         "no": (notes or "")[:500], "ow": v["owner"]}).scalar()
    db.commit()
    return new_id


def update_account(db, uid: int, account_id: int, **fields) -> bool:
    cur = db.execute(text("""SELECT provider, name, account_type, annual_contribution, retirement, notes,
                                    contribution_source, max_deferral, owner
                             FROM savings_accounts WHERE id = :id AND user_id = :u AND is_active"""),
                     {"id": account_id, "u": uid}).fetchone()
    if not cur:
        return False
    merged = {"provider": cur[0], "name": cur[1], "account_type": cur[2], "annual_contribution": cur[3],
              "retirement": cur[4], "notes": cur[5] or "", "contribution_source": cur[6] or "employee",
              "max_deferral": bool(cur[7]), "owner": cur[8] or "me"}
    merged.update({k: v for k, v in fields.items() if v is not None})
    v = validate_account(merged["provider"], merged["name"], merged["account_type"], merged["annual_contribution"],
                         merged["contribution_source"], merged["max_deferral"], merged["owner"])
    db.execute(text("""UPDATE savings_accounts SET provider=:p, name=:n, account_type=:t, annual_contribution=:c,
                       contribution_source=:s, max_deferral=:md, retirement=:r, notes=:no, owner=:ow
                       WHERE id = :id AND user_id = :u"""),
               {"p": v["provider"], "n": v["name"], "t": v["account_type"], "c": v["annual_contribution"],
                "s": v["contribution_source"], "md": v["max_deferral"], "r": bool(merged["retirement"]),
                "no": str(merged["notes"])[:500], "ow": v["owner"], "id": account_id, "u": uid})
    db.commit()
    return True


def delete_account(db, uid: int, account_id: int) -> bool:
    n = db.execute(text("DELETE FROM savings_accounts WHERE id = :id AND user_id = :u"),
                   {"id": account_id, "u": uid}).rowcount
    db.commit()
    return bool(n)


def owns_account(db, uid: int, account_id: int) -> bool:
    return db.execute(text("SELECT 1 FROM savings_accounts WHERE id = :id AND user_id = :u AND is_active"),
                      {"id": account_id, "u": uid}).fetchone() is not None


def validate_value_updates(updates: list[dict], today: date | None = None) -> list[dict]:
    """Clean a batch of manual-value updates: [{holding_id, value, as_of?}]. All-or-nothing: raises on any problem."""
    today = today or date.today()
    if not updates:
        raise ValueError("no updates to save")
    if len(updates) > MAX_HOLDINGS:
        raise ValueError(f"too many updates (max {MAX_HOLDINGS})")
    clean, seen = [], set()
    for i, u in enumerate(updates, start=1):
        try:
            hid = int(u["holding_id"])
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"update {i}: holding_id is required")
        if hid in seen:
            raise ValueError(f"update {i}: holding {hid} appears twice")
        seen.add(hid)
        try:
            value = float(u["value"])
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"update {i}: value must be a number")
        if not (0 <= value <= 1e10) or value != value:
            raise ValueError(f"update {i}: value must be between 0 and 10,000,000,000")
        raw = u.get("as_of")
        try:
            as_of = date.fromisoformat(raw) if isinstance(raw, str) and raw else (raw if isinstance(raw, date) else today)
        except ValueError:
            raise ValueError(f"update {i}: as_of must look like 2026-11-27")
        if as_of > today:
            raise ValueError(f"update {i}: as_of cannot be in the future")
        clean.append({"holding_id": hid, "value": round(value, 2), "as_of": as_of})
    return clean


def update_manual_values(db, uid: int, account_id: int, updates: list[dict], today: date | None = None) -> int:
    """Set the value and as-of date of hand-valued holdings (no quantity) in one account, atomically.
    Holdings priced by quantity are refused: change those by importing or editing the holdings."""
    clean = validate_value_updates(updates, today)
    if not owns_account(db, uid, account_id):
        raise ValueError("account_not_found")
    try:
        for u in clean:
            n = db.execute(
                text("""UPDATE savings_holdings SET manual_value = :v, as_of = :d, updated_at = NOW()
                        WHERE id = :h AND account_id = :a AND quantity IS NULL"""),
                {"v": u["value"], "d": u["as_of"], "h": u["holding_id"], "a": account_id}).rowcount
            if n != 1:
                raise ValueError(f"holding {u['holding_id']} was not found in this account or is priced by quantity")
        db.commit()
    except Exception:
        db.rollback()
        raise
    return len(clean)


def replace_holdings(db, uid: int, account_id: int, holdings: list[dict]) -> int:
    """Atomically replace an account's holdings (all-or-nothing)."""
    if not owns_account(db, uid, account_id):
        raise ValueError("account_not_found")
    if len(holdings) > MAX_HOLDINGS:
        raise ValueError(f"too many holdings (max {MAX_HOLDINGS})")
    try:
        db.execute(text("DELETE FROM savings_holdings WHERE account_id = :a"), {"a": account_id})
        for h in holdings:
            db.execute(
                text("""INSERT INTO savings_holdings
                        (account_id, symbol, name, asset_class, quantity, manual_value, as_of, illiquid)
                        VALUES (:a, :s, :n, :c, :q, :v, :d, :i)"""),
                {"a": account_id, "s": h.get("symbol"), "n": h["name"], "c": h.get("asset_class", "auto"),
                 "q": h.get("quantity"), "v": h.get("manual_value"), "d": h.get("as_of") or date.today(),
                 "i": bool(h.get("illiquid"))})
        db.commit()
    except Exception:
        db.rollback()
        raise
    return len(holdings)


def record_snapshot(db, uid: int, summary: dict) -> None:
    import json
    db.execute(
        text("""INSERT INTO savings_history (user_id, as_of, total, breakdown)
                VALUES (:u, :d, :t, CAST(:b AS jsonb))
                ON CONFLICT (user_id, as_of) DO UPDATE SET total = :t, breakdown = CAST(:b AS jsonb)"""),
        {"u": uid, "d": date.fromisoformat(summary["as_of"]), "t": summary["total"],
         "b": json.dumps({"by_provider": summary["by_provider"], "by_tax": summary["by_tax"],
                          "retirement_total": summary["retirement_total"]})})
    db.commit()


# ── Change tracking: dated per-account snapshots, diffed to show what you did ──

def _snapshot_holdings(account: dict) -> list[dict]:
    return [{"key": h.get("symbol") or h["name"], "symbol": h.get("symbol"), "name": h["name"],
             "quantity": h.get("quantity"), "value": h["value"]} for h in account["holdings"]]


def diff_snapshots(prev: list[dict], cur: list[dict], prev_value: float, cur_value: float) -> dict:
    """Compare two holdings snapshots of one account. Holdings priced by quantity show buys/sells;
    manual-value holdings show value updates. `market_and_other` is whatever trading doesn't explain."""
    pk, ck = {h["key"]: h for h in prev}, {h["key"]: h for h in cur}
    events, traded_net = [], 0.0
    for key, h in ck.items():
        p = pk.get(key)
        if p is None:
            kind = "bought" if h.get("quantity") is not None else "added"
            events.append({"type": "added", "key": key, "name": h["name"], "quantity": h.get("quantity"),
                           "value": round(h["value"], 2)})
            if kind == "bought":
                traded_net += h["value"]
            continue
        if h.get("quantity") is not None and p.get("quantity") is not None:
            dq = h["quantity"] - p["quantity"]
            if abs(dq) > 1e-6 * max(1.0, abs(p["quantity"])):
                price = (h["value"] / h["quantity"]) if h["quantity"] else (p["value"] / p["quantity"])
                value = abs(dq) * price
                events.append({"type": "bought" if dq > 0 else "sold", "key": key, "name": h["name"],
                               "quantity_change": round(dq, 6), "value": round(value, 2)})
                traded_net += value if dq > 0 else -value
        elif abs(h["value"] - p["value"]) >= 0.01 and (h.get("quantity") is None or p.get("quantity") is None):
            events.append({"type": "value_update", "key": key, "name": h["name"],
                           "from": round(p["value"], 2), "to": round(h["value"], 2),
                           "change": round(h["value"] - p["value"], 2)})
    for key, p in pk.items():
        if key not in ck:
            events.append({"type": "removed", "key": key, "name": p["name"], "value": round(p["value"], 2)})
            if p.get("quantity") is not None:
                traded_net -= p["value"]
    total_change = cur_value - prev_value
    return {"events": events, "total_change": round(total_change, 2), "traded_net": round(traded_net, 2),
            "market_and_other": round(total_change - traded_net, 2)}


def record_account_snapshots(db, uid: int, summary: dict) -> None:
    import json
    day = date.fromisoformat(summary["as_of"])
    for a in summary["accounts"]:
        db.execute(
            text("""INSERT INTO savings_snapshots (user_id, account_key, as_of, value, holdings)
                    VALUES (:u, :k, :d, :v, CAST(:h AS jsonb))
                    ON CONFLICT (user_id, account_key, as_of) DO UPDATE SET value = :v, holdings = CAST(:h AS jsonb)"""),
            {"u": uid, "k": str(a["id"]), "d": day, "v": a["value"], "h": json.dumps(_snapshot_holdings(a))})
    db.commit()


def load_changes(db, uid: int, days: int = 180, limit: int = 100) -> list[dict]:
    """Per-account differences between consecutive snapshots that show real activity, newest first."""
    import json
    since = date.today() - timedelta(days=days)
    rows = db.execute(
        text("""SELECT account_key, as_of, value, holdings FROM savings_snapshots
                WHERE user_id = :u AND as_of >= :s ORDER BY account_key, as_of"""),
        {"u": uid, "s": since}).fetchall()
    out, prev_by_key = [], {}
    for key, as_of, value, holdings in rows:
        hold = holdings if isinstance(holdings, list) else json.loads(holdings)
        prev = prev_by_key.get(key)
        if prev:
            d = diff_snapshots(prev["holdings"], hold, prev["value"], float(value))
            if d["events"]:
                out.append({"account_key": key, "from": prev["as_of"].isoformat(), "to": as_of.isoformat(), **d})
        prev_by_key[key] = {"as_of": as_of, "value": float(value), "holdings": hold}
    return sorted(out, key=lambda c: c["to"], reverse=True)[:limit]


def load_history(db, uid: int, limit: int = 400) -> list[dict]:
    rows = db.execute(text("""SELECT as_of, total FROM savings_history WHERE user_id = :u
                              ORDER BY as_of DESC LIMIT :l"""), {"u": uid, "l": limit}).fetchall()
    return [{"as_of": r[0].isoformat(), "total": float(r[1])} for r in reversed(rows)]
