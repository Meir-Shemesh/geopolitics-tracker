"""Thin-day banner (thin_day/PLAN.md v2). Temporary in-memory DB only, never tracker.db."""
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.common import thin_day as td  # noqa: E402
from src.reporting.render import build_report_html  # noqa: E402

# The real readable counts of the Wednesdays 2026-10-07 .. 2026-11-25 are not needed: a synthetic series is enough.
WED = date(2026, 9, 30)


def weekly(values, start=WED):
    return {(start + timedelta(weeks=i)).isoformat(): v for i, v in enumerate(values)}


class ClassifyTest(unittest.TestCase):
    def test_no_flag_without_three_baseline_dates(self):
        st = td.classify(weekly([9, 9, 1]))
        self.assertIsNone(st["2026-10-14"]["thin"])
        self.assertIsNone(st["2026-10-14"]["expected"])

    def test_thin_below_half_of_the_same_weekday_median(self):
        st = td.classify(weekly([9, 10, 8, 9, 4]))
        last = st["2026-10-28"]
        self.assertTrue(last["thin"])
        self.assertEqual(last["expected"], 9.0)
        self.assertFalse(td.classify(weekly([9, 10, 8, 9, 5]))["2026-10-28"]["thin"])  # 5/9 >= 0.5

    def test_a_thin_date_never_enters_the_baseline(self):
        st = td.classify(weekly([9, 9, 9, 1, 1, 1, 1, 1, 1]))
        self.assertTrue(all(st[d]["thin"] for d in list(st)[3:]))
        self.assertEqual(st[list(st)[-1]]["expected"], 9.0)

    def test_only_the_same_weekday_counts(self):
        series = weekly([2, 2, 2, 2])                        # Wednesdays with 2
        series.update(weekly([12, 12, 12], WED + timedelta(days=1)))  # Thursdays with 12
        self.assertFalse(td.classify(series)["2026-10-21"]["thin"])

    def test_at_most_eight_baseline_dates(self):
        st = td.classify(weekly([1] * 3 + [10] * 8 + [4]))
        self.assertEqual(st[list(st)[-1]]["expected"], 10.0)

    def test_manual_reset_ignores_earlier_baseline_dates(self):
        series = weekly([12, 12, 12, 5, 5, 5, 5])
        self.assertTrue(td.classify(series)["2026-11-11"]["thin"])
        st = td.classify(series, reset_date="2026-10-21")
        self.assertFalse(st["2026-11-11"]["thin"])
        self.assertEqual(st["2026-11-11"]["expected"], 5.0)

    def test_reset_file_missing_or_malformed_means_no_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "thin_baseline_reset.txt"
            self.assertIsNone(td.read_reset_date(p))
            p.write_text("not a date", encoding="utf-8")
            self.assertIsNone(td.read_reset_date(p))
            p.write_text("2026-12-01\n", encoding="utf-8")
            self.assertEqual(td.read_reset_date(p), "2026-12-01")


class TextTest(unittest.TestCase):
    def test_rounding_is_half_up(self):
        self.assertEqual(td.round_expected(8.5), 9)
        self.assertEqual(td.round_expected(11.5), 12)
        self.assertEqual(td.round_expected(9.0), 9)

    def test_three_languages_numbers_only(self):
        self.assertEqual(td.banner_text("2026-11-25", 1, 9.0, "he"), "הדוח ל-25.11.2026 מבוסס על עיתון אחד בלבד, לעומת כ-9 בדרך כלל.")
        self.assertEqual(td.banner_text("2026-11-27", 4, 11.5, "he"), "הדוח ל-27.11.2026 מבוסס על 4 עיתונים בלבד, לעומת כ-12 בדרך כלל.")
        self.assertEqual(td.banner_text("2026-11-26", 2, 10.0, "en"),
                         "The report for 26 November 2026 is based on only 2 newspapers, compared with about 10 usually.")
        self.assertEqual(td.banner_text("2026-11-29", 1, 5.0, "de"),
                         "Der Bericht für den 29.11.2026 basiert nur auf 1 Zeitung, gegenüber üblicherweise etwa 5.")


class DbAndRenderTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("CREATE TABLE reports (report_date TEXT, sources_included TEXT)")
        for d, n in weekly([9, 10, 8, 2]).items():
            self.conn.execute("INSERT INTO reports VALUES (?, ?)", (d, json.dumps([f"P{i}" for i in range(n)])))

    def test_status_from_the_stored_sources(self):
        st = td.thin_day_status(self.conn, "2026-10-21", reset_date="")
        self.assertEqual((st["readable"], st["expected"]), (2, 9.0))
        self.assertIsNone(td.thin_day_status(self.conn, "2026-10-14", reset_date=""))
        self.assertIsNone(td.thin_day_status(self.conn, "2026-10-21", reset_date="", mode="off"))

    def test_banner_in_the_page_only_on_a_thin_day(self):
        args = ("2026-10-21", ["P0", "P1"], [], "he", [])
        html = build_report_html(*args, thin_day={"readable": 2, "expected": 9.0})
        self.assertIn('class="thin-day-note" role="note"', html)
        self.assertIn("מבוסס על 2 עיתונים בלבד, לעומת כ-9 בדרך כלל.", html)
        self.assertNotIn('class="thin-day-note"', build_report_html(*args))


if __name__ == "__main__":
    unittest.main()
