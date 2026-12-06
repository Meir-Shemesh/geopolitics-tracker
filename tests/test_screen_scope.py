"""Screening scope in daily_autorun.main(): in OCR mode the health check never reports SUSPECT, so the wrapper must still
screen by file (only today's good files) and never fall back to a blanket `screen` pass (2026-12-04: a blanket pass
first-screened 34 old held image-only files and moved their report_date)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import daily_autorun as da  # noqa: E402


def run_main(config: dict, health_summary: dict, carry: list[dict] | None = None) -> list[list[str]]:
    """Runs main() with every side effect mocked; the day is made to fail at `analyze` so nothing after screening runs.
    Returns the argument lists of the `screen` steps that were started."""
    screen_calls: list[list[str]] = []

    def fake_run_step(log, name, args, timeout_key=None, kill_tree=False):
        if name == "screen":
            screen_calls.append(list(args))
        stdout = json.dumps(health_summary) if name == "pdf_health_check" else ""
        return da.StepResult(name, name != "analyze", 0 if name != "analyze" else 1, stdout, "")

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "config.json").write_text(json.dumps(config), encoding="utf-8")
        with mock.patch.object(da, "load_env"), \
             mock.patch.object(da, "log_open", return_value=(lambda *a, **k: None, mock.MagicMock(), tmp / "x.log")), \
             mock.patch.object(da, "STATE_DIR", tmp), mock.patch.object(da, "STATE_FILE", tmp / "state.json"), \
             mock.patch.object(da, "CONFIG_FILE", tmp / "config.json"), \
             mock.patch.object(da, "KILLSWITCH_FLAG", tmp / "killswitch.flag"), \
             mock.patch.object(da, "PAUSE_FLAG", tmp / "pause"), \
             mock.patch.object(da, "run_unittest_gate", return_value=da.StepResult("unittest", True, 0, "", "")), \
             mock.patch.object(da, "run_step", side_effect=fake_run_step), \
             mock.patch.object(da, "record_screening_holds"), \
             mock.patch("src.common.db.get_connection", return_value=mock.MagicMock()), \
             mock.patch.object(da, "carryover_text_files", return_value=carry or []), \
             mock.patch.object(da, "report_date_shift_notes", return_value=[]), \
             mock.patch.object(da, "missing_biweekly_period_warning", return_value="n/a"), \
             mock.patch.object(da, "send_email_safely"), \
             mock.patch.object(da, "disable_scheduled_task"):
            da.main()
    return screen_calls


class ScreenScopeTest(unittest.TestCase):
    def test_ocr_mode_screens_by_file_even_with_no_suspects(self):
        calls = run_main({"ocr_stage": True},
                         {"suspects": [], "ok": [{"id": 1, "file_name": "A.pdf"}, {"id": 2, "file_name": "B.pdf"}], "needs_ocr": []})
        self.assertEqual(calls, [["src.analysis.screen", "--file", "A.pdf"], ["src.analysis.screen", "--file", "B.pdf"]])

    def test_ocr_mode_with_no_good_files_screens_nothing_at_all(self):
        calls = run_main({"ocr_stage": True}, {"suspects": [], "ok": [], "needs_ocr": []})
        self.assertEqual(calls, [])          # in particular: no blanket `screen` pass

    def test_ocr_mode_never_runs_a_blanket_pass(self):
        calls = run_main({"ocr_stage": True}, {"suspects": [], "ok": [{"id": 1, "file_name": "A.pdf"}], "needs_ocr": []})
        self.assertTrue(all("--file" in c for c in calls))

    def test_ocr_mode_also_screens_carry_over_files_by_file(self):
        calls = run_main({"ocr_stage": True}, {"suspects": [], "ok": [{"id": 1, "file_name": "A.pdf"}], "needs_ocr": []},
                         carry=[{"id": 7, "file_name": "late.pdf"}])
        self.assertEqual(calls, [["src.analysis.screen", "--file", "A.pdf"], ["src.analysis.screen", "--file", "late.pdf"]])

    def test_classic_mode_without_suspects_keeps_the_blanket_pass(self):
        calls = run_main({"ocr_stage": False}, {"suspects": [], "ok": [{"id": 1, "file_name": "A.pdf"}]})
        self.assertEqual(calls, [["src.analysis.screen"]])

    def test_classic_mode_with_suspects_still_screens_by_file(self):
        calls = run_main({"ocr_stage": False},
                         {"suspects": [{"id": 9, "file_name": "bad.pdf", "reason": "x"}], "ok": [{"id": 1, "file_name": "A.pdf"}]})
        self.assertEqual(calls, [["src.analysis.screen", "--file", "A.pdf"]])


class CarryOverTest(unittest.TestCase):
    """A file from an earlier day with unscreened TEXT pages (e.g. extract timeout, finished next day) must still be screened in
    OCR mode; held / image-only files must not be (that was the 2026-12-04 blanket-pass damage)."""

    def setUp(self):
        import sqlite3
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript("""
            CREATE TABLE downloaded_files (id INTEGER PRIMARY KEY, file_name TEXT, screening_hold_reason TEXT);
            CREATE TABLE extracted_pages (id INTEGER PRIMARY KEY, file_id INT, page_number INT, raw_text TEXT);
            CREATE TABLE page_screening (file_id INT, page_number INT);
        """)
        text = "x" * 300
        self.conn.executemany("INSERT INTO downloaded_files VALUES (?,?,?)",
                              [(1, "late_text.pdf", None), (2, "held_image.pdf", "pdf_health_check SUSPECT"),
                               (3, "image_no_text.pdf", None), (4, "fully_screened.pdf", None), (5, "todays.pdf", None)])
        self.conn.executemany("INSERT INTO extracted_pages (file_id, page_number, raw_text) VALUES (?,?,?)",
                              [(1, 1, text), (2, 1, text), (3, 1, ""), (3, 2, "no extractable text"), (4, 1, text), (5, 1, text)])
        self.conn.execute("INSERT INTO page_screening VALUES (4, 1)")

    def test_late_text_file_is_picked_up_held_and_image_only_files_are_not(self):
        got = da.carryover_text_files(self.conn, skip_ids={5})
        self.assertEqual([f["file_name"] for f in got], ["late_text.pdf"])

    def test_files_already_in_todays_list_are_not_repeated(self):
        self.assertEqual(da.carryover_text_files(self.conn, skip_ids={1, 5}), [])

    def test_a_broken_query_returns_nothing_instead_of_raising(self):
        self.conn.execute("DROP TABLE page_screening")
        self.assertEqual(da.carryover_text_files(self.conn, set()), [])


if __name__ == "__main__":
    unittest.main()
