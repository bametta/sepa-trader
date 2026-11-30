"""
"Where does the next dollar go": a priority list of places to put new savings, with the room left in each one.

Pure logic (no database, network or clock). The order is the common textbook one for someone who already
captures the employer match: HSA (if eligible), Roth IRA for you, Roth IRA for a spouse, then your 401(k)
deferral up to the limit, then a taxable brokerage account, which has no limit. It is a planning aid, not advice:
the best order depends on taxes, health coverage and goals, and limits are from memory and should be verified.
"""
from datetime import date

# tax year -> coverage -> limit; plus the catch-up for age 55+ (verify at irs.gov)
HSA_LIMITS = {2026: {"self": 4400.0, "family": 8750.0}}
HSA_CATCH_UP_55 = 1000.0
FULL = 0.5          # dollars of room below which a bucket counts as full


def hsa_limit(year: int, coverage: str | None, age: int | None) -> float | None:
    if coverage not in ("self", "family"):
        return None
    table = HSA_LIMITS.get(year) or HSA_LIMITS[max(HSA_LIMITS)]
    return table[coverage] + (HSA_CATCH_UP_55 if age is not None and age >= 55 else 0.0)


def _bucket(key, name, owner, priority, **kw) -> dict:
    return {"key": key, "name": name, "owner": owner, "priority": priority, "limit": None, "contributed": None,
            "room": None, "status": "unknown", "note": "", "deadline": None, "monthly": None, **kw}


def _ira_bucket(key, name, owner, priority, y: dict | None) -> dict:
    if y is None:
        return _bucket(key, name, owner, priority, note="No data for this year yet.")
    allowed, contributed = y["allowed"], y["contributed"]
    room = max(0.0, allowed - contributed)
    if allowed <= 0:
        return _bucket(key, name, owner, priority, limit=0.0, contributed=contributed, room=0.0, status="blocked",
                       note=y.get("phase_out_note") or "Income is above the Roth IRA limit.")
    status = "full" if room <= FULL else "open"
    if y.get("excess", 0) > 0:
        status = "over"
    note = "Deadline " + y["deadline"] + (f"; about ${y['monthly_to_fill_by_deadline']:,.0f}/month fills it."
                                         if status == "open" and y.get("monthly_to_fill_by_deadline") else ".")
    if y.get("phase_out_note"):
        note += " " + y["phase_out_note"]
    if y.get("estimated"):
        note += " Limit is an estimate for this year."
    return _bucket(key, name, owner, priority, limit=allowed, contributed=contributed, room=round(room, 2),
                   status=status, note=note, deadline=y["deadline"], monthly=y.get("monthly_to_fill_by_deadline"))


def _k401_bucket(key, name, owner, priority, k: dict | None, missing_note: str) -> dict:
    if k is None:
        return _bucket(key, name, owner, priority, status="not_set", note=missing_note)
    room = max(0.0, k["limit"] - k["employee_planned"])
    over = k.get("over_by", 0) > 0
    note = "Planned amount, not year-to-date. It is set through payroll: change the percentage with HR."
    if k.get("catch_up_label"):
        note += " Includes the " + k["catch_up_label"] + "."
    return _bucket(key, name, owner, priority, limit=k["limit"], contributed=k["employee_planned"],
                   room=round(room, 2), status="over" if over else ("full" if room <= FULL else "open"), note=note)


def build_waterfall(year: int, today: date, ira_me: dict | None, ira_spouse: dict | None, has_spouse: bool,
                    k401: dict | None, hsa: dict, k401_spouse: dict | None = None) -> dict:
    """ira_*: one tax-year entry from the IRA ledger summary. k401 / k401_spouse: that person's plan deferral
    entry (limit, planned, room_left, over_by) or None. hsa: {coverage: self|family|none|None, ytd, age}.
    With family health coverage the HSA limit is shared by the two of you, not per person."""
    buckets = []

    cov = hsa.get("coverage")
    limit = hsa_limit(year, cov, hsa.get("age"))
    if cov == "none":
        buckets.append(_bucket("hsa", "HSA", "me", 1, status="not_eligible",
                               note="Needs a high-deductible health plan. Not eligible, so skip it."))
    elif limit is None:
        buckets.append(_bucket("hsa", "HSA", "me", 1, status="unknown",
                               note="Tax-deductible in, tax-free growth, tax-free for medical costs. Needs a "
                                    "high-deductible health plan; VA benefits can affect eligibility, so check. "
                                    "Tell the app your coverage below."))
    else:
        ytd = float(hsa.get("ytd") or 0.0)
        room = max(0.0, limit - ytd)
        buckets.append(_bucket("hsa", "HSA", "me", 1, limit=limit, contributed=ytd, room=round(room, 2),
                               status="full" if room <= FULL else "open",
                               note=f"{cov.capitalize()} coverage. Deadline: April 15 of next year."
                                    + (" With family coverage one limit is shared by both of you." if cov == "family" else "")))

    buckets.append(_ira_bucket("ira_me", "Roth IRA (you)", "me", 2, ira_me))

    if has_spouse:
        buckets.append(_ira_bucket("ira_spouse", "Roth IRA (spouse)", "spouse", 3, ira_spouse))
    else:
        buckets.append(_bucket("ira_spouse", "Roth IRA (spouse)", "spouse", 3, status="not_set",
                               note="If you file jointly, a spouse with little or no income can still have an IRA "
                                    "funded from your earnings. Turn this on below."))

    buckets.append(_k401_bucket("k401", "401(k) deferral (you)", "me", 4, k401,
                                "No 401(k) account set to a yearly amount in Savings."))
    if has_spouse:                       # her 401(k): appears when she has one; until then it says how to add it
        buckets.append(_k401_bucket("k401_spouse", "401(k) deferral (spouse)", "spouse", 5, k401_spouse,
                                    "She has no 401(k) tracked yet. If she starts a job with one, add it in "
                                    "Savings with 'Whose account: spouse' and it will show here."))

    buckets.append(_bucket("k401_after_tax", "401(k) after-tax (mega backdoor Roth)", "me", 6, status="info",
                           note="Some plans allow extra after-tax contributions converted to Roth, far above the "
                                "normal limit. Ask your plan if yours does."))
    buckets.append(_bucket("taxable", "Taxable brokerage", "me", 7, status="open",
                           note="No limit and no tax advantage. Use low-cost, tax-efficient index funds and hold "
                                "over a year. The overflow once the buckets above are full."))

    order = sorted(buckets, key=lambda b: b["priority"])
    nxt = next((b for b in order if b["status"] == "open" and b["key"] != "taxable"), None)
    total_room = round(sum(b["room"] or 0.0 for b in order if b["status"] == "open" and b["key"] != "taxable"), 2)
    if nxt:
        nxt_summary = {"key": nxt["key"], "name": nxt["name"], "amount": nxt["room"],
                       "message": f"Next dollar: {nxt['name']}, ${nxt['room']:,.0f} of room left this year."}
    else:
        tx = next(b for b in order if b["key"] == "taxable")
        nxt_summary = {"key": "taxable", "name": tx["name"], "amount": None,
                       "message": "Every tax-advantaged bucket the app can see is full. Next: taxable brokerage."}
    return {"year": year, "buckets": order, "next": nxt_summary, "total_room": total_room,
            "preface": "First: keep 3-6 months of expenses in cash and clear high-interest debt. "
                       "Limits are from memory; verify at irs.gov. Planning aid, not financial advice."}
