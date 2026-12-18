"""One-off dated reminders: cleaning, round trip through the setting, and what is due on a given day."""
import json
import types
import unittest
from datetime import date

from tests._loader import load

SETTINGS = {}
fake_db = types.ModuleType("app.database")
fake_db.get_user_setting = lambda db, k, d="", u=None: SETTINGS.get(k, d)
fake_db.set_user_setting = lambda db, k, v, u: SETTINGS.__setitem__(k, v)
dr = load("date_reminders", {"app.database": fake_db})
DB = types.SimpleNamespace(commit=lambda: None)


class CleanTests(unittest.TestCase):
    def test_keeps_valid_items_sorted_by_date_and_trims_text(self):
        out = dr.clean([{"date": "2027-06-18", "text": " later "}, {"date": "2027-01-07", "text": "first"}])
        self.assertEqual(out, [{"date": "2027-01-07", "text": "first"}, {"date": "2027-06-18", "text": "later"}])

    def test_drops_bad_dates_empty_text_and_non_dicts(self):
        out = dr.clean([{"date": "soon", "text": "x"}, {"date": "2027-01-07", "text": "  "}, "junk", None,
                        {"date": "2027-02-30", "text": "x"}, {"text": "no date"}, {"date": "2027-01-07", "text": "ok"}])
        self.assertEqual(out, [{"date": "2027-01-07", "text": "ok"}])

    def test_limits_length_and_count(self):
        self.assertEqual(len(dr.clean([{"date": "2027-01-07", "text": "x" * 900}])[0]["text"]), dr.MAX_TEXT)
        many = [{"date": "2027-01-07", "text": str(i)} for i in range(80)]
        self.assertEqual(len(dr.clean(many)), dr.MAX_ITEMS)

    def test_rejects_a_non_list(self):
        with self.assertRaises(ValueError):
            dr.clean({"date": "2027-01-07"})


class StorageTests(unittest.TestCase):
    def test_round_trip_and_garbage(self):
        SETTINGS.clear()
        self.assertEqual(dr.load(None, 1), [])
        dr.save(DB, 1, [{"date": "2027-01-07", "text": "a"}])
        self.assertEqual(dr.load(None, 1), [{"date": "2027-01-07", "text": "a"}])
        SETTINGS[dr.SETTING_KEY] = "not json"
        self.assertEqual(dr.load(None, 1), [])
        SETTINGS[dr.SETTING_KEY] = json.dumps({"a": 1})
        self.assertEqual(dr.load(None, 1), [])
        SETTINGS.clear()


class DueTests(unittest.TestCase):
    ITEMS = [{"date": "2027-01-07", "text": "a"}, {"date": "2027-01-07", "text": "b"}, {"date": "2027-01-15", "text": "c"}]

    def test_only_todays_items(self):
        self.assertEqual(dr.due_today(self.ITEMS, date(2027, 1, 7)), ["a", "b"])
        self.assertEqual(dr.due_today(self.ITEMS, date(2027, 1, 15)), ["c"])
        self.assertEqual(dr.due_today(self.ITEMS, date(2027, 1, 8)), [])
        self.assertEqual(dr.due_today([], date(2027, 1, 7)), [])


if __name__ == "__main__":
    unittest.main()
