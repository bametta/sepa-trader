"""One-off dated Telegram reminders, kept in one user setting so nothing personal lives in the code.

The setting `date_reminders` is a JSON list like [{"date": "2027-01-07", "text": "..."}]. A daily job sends each
reminder on its date. Entries are never deleted, and the job runs once a day, so each fires once.
"""
import json
from datetime import date

from .database import get_user_setting, set_user_setting

SETTING_KEY = "date_reminders"
MAX_ITEMS = 50
MAX_TEXT = 500


def clean(raw) -> list[dict]:
    """Valid items only: a real ISO date and non-empty text (trimmed to MAX_TEXT). Raises ValueError for non-lists."""
    if not isinstance(raw, list):
        raise ValueError("reminders must be a list")
    out = []
    for it in raw[:MAX_ITEMS]:
        try:
            d = date.fromisoformat(str(it.get("date")))
        except (ValueError, AttributeError):
            continue
        text = str(it.get("text") or "").strip()[:MAX_TEXT]
        if text:
            out.append({"date": d.isoformat(), "text": text})
    return sorted(out, key=lambda x: x["date"])


def load(db, uid: int) -> list[dict]:
    raw = get_user_setting(db, SETTING_KEY, "", uid)
    if not raw:
        return []
    try:
        return clean(json.loads(raw))
    except (ValueError, TypeError):
        return []


def save(db, uid: int, items: list) -> list[dict]:
    cleaned = clean(items)
    set_user_setting(db, SETTING_KEY, json.dumps(cleaned), uid)
    db.commit()
    return cleaned


def due_today(items: list[dict], today: date) -> list[str]:
    return [i["text"] for i in items if i["date"] == today.isoformat()]
