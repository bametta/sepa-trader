"""
"Where does the next dollar go": gathers the room left in each bucket (IRA ledgers for you and a spouse, your 401(k)
deferral, HSA) and hands it to waterfall.py. The small inputs that cannot be read from elsewhere (spouse, HSA
coverage and year-to-date) are stored as user settings. No network calls: nothing here needs live prices.
"""
from datetime import date

from . import ira_contributions, savings, waterfall
from .database import get_user_setting, set_user_setting


def _num(v):
    try:
        x = float(v)
        return x if x > 0 else None
    except (TypeError, ValueError):
        return None


def get_inputs(db, uid: int, today: date | None = None) -> dict:
    today = today or date.today()
    g = lambda k: get_user_setting(db, k, "", uid)
    ytd_year = _num(g("wf_hsa_ytd_year"))
    return {
        "has_spouse": (g("wf_has_spouse") or "").lower() == "true",
        "spouse_birth_year": int(_num(g("spouse_birth_year"))) if _num(g("spouse_birth_year")) else None,
        "hsa_coverage": g("wf_hsa_coverage") or None,
        # year-to-date only counts for the year it was entered; a new year starts at zero
        "hsa_ytd": (_num(g("wf_hsa_ytd")) or 0.0) if ytd_year and int(ytd_year) == today.year else 0.0,
    }


def set_inputs(db, uid: int, has_spouse=None, spouse_birth_year=None, hsa_coverage=None, hsa_ytd=None,
               today: date | None = None) -> dict:
    today = today or date.today()
    if spouse_birth_year is not None and not (1920 <= spouse_birth_year <= today.year - 18):
        raise ValueError("spouse_birth_year is not plausible")
    if hsa_coverage is not None and hsa_coverage not in ("self", "family", "none", ""):
        raise ValueError("hsa_coverage must be self, family or none")
    if hsa_ytd is not None and not (0 <= hsa_ytd <= 20000):
        raise ValueError("hsa_ytd must be between 0 and 20,000")
    if has_spouse is not None:
        set_user_setting(db, "wf_has_spouse", "true" if has_spouse else "false", uid)
    if spouse_birth_year is not None:
        set_user_setting(db, "spouse_birth_year", str(spouse_birth_year), uid)
    if hsa_coverage is not None:
        set_user_setting(db, "wf_hsa_coverage", hsa_coverage, uid)
    if hsa_ytd is not None:
        set_user_setting(db, "wf_hsa_ytd", f"{hsa_ytd:.2f}", uid)
        set_user_setting(db, "wf_hsa_ytd_year", str(today.year), uid)
    db.commit()
    return get_inputs(db, uid, today)


def _year_entry(summary: dict, year: int):
    return next((y for y in summary["years"] if y["year"] == year), None)


def build(db, uid: int, today: date | None = None) -> dict:
    today = today or date.today()
    year = today.year
    inputs = get_inputs(db, uid, today)
    accounts = savings.load_accounts(db, uid)
    spouse_accounts = [a for a in accounts if a.get("owner") == "spouse"]
    has_spouse = inputs["has_spouse"] or bool(spouse_accounts)

    birth = _num(get_user_setting(db, "ira_birth_year", "", uid))
    birth = int(birth) if birth else None
    me = ira_contributions.summary(db, uid, today, owner="me")
    spouse = ira_contributions.summary(db, uid, today, owner="spouse") if has_spouse else None

    deferrals = savings.build_summary(accounts, {}, today, birth_year=birth,           # no prices needed
                                      spouse_birth_year=inputs["spouse_birth_year"])["deferrals"]

    def plan_for(owner):
        mine = [d for d in deferrals if d.get("owner", "me") == owner]
        return max(mine, key=lambda d: d["employee_planned"]) if mine else None

    hsa = {"coverage": inputs["hsa_coverage"], "ytd": inputs["hsa_ytd"], "age": (year - birth) if birth else None}

    out = waterfall.build_waterfall(year, today, _year_entry(me, year), _year_entry(spouse, year) if spouse else None,
                                    has_spouse, plan_for("me"), hsa, k401_spouse=plan_for("spouse"))
    out["inputs"] = {**inputs, "has_spouse": has_spouse}
    out["spouse_accounts"] = [{"id": a["id"], "provider": a["provider"], "name": a["name"]} for a in spouse_accounts]
    out["ledger"] = {"me": me["ledger"][:8], "spouse": spouse["ledger"][:8] if spouse else []}
    return out
