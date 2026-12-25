"""The OCR stage (src/extraction/ocr.py, ocr_engine.py), its health-check mode and the wrapper's use of it.

No OCR engine, no API, no tracker.db: a fake runner stands in for the helper task, the DB is a temporary file, rendering is mocked."""
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from src.common import db  # noqa: E402
from src.extraction import ocr, ocr_engine as eng  # noqa: E402
import pdf_health_check as health  # noqa: E402
import daily_autorun as da  # noqa: E402

REAL = "x" * 900
TRADING = "\n".join(["Visit tradingref.com for more"] * 30)       # long, but advertisement only


class PureRulesTest(unittest.TestCase):
    def test_sample_pages_are_spread_and_skip_a_lone_cover(self):
        self.assertEqual(eng.sample_page_indexes(0), [])
        self.assertEqual(eng.sample_page_indexes(2), [0, 1])
        self.assertEqual(eng.sample_page_indexes(3), [0, 1, 2])
        self.assertEqual(eng.sample_page_indexes(36), [6, 18, 30])
        self.assertEqual(eng.sample_page_indexes(100), [16, 50, 83])
        self.assertNotIn(0, eng.sample_page_indexes(10))
        for n in (4, 7, 44, 81):
            idx = eng.sample_page_indexes(n)
            self.assertEqual(len(idx), 3)
            self.assertTrue(all(0 <= i < n for i in idx))

    def test_health_check_and_engine_use_the_same_sample(self):
        for n in range(0, 120):
            self.assertEqual(health.sample_page_indexes(n), eng.sample_page_indexes(n))

    def test_tradingref_lines_are_not_counted(self):
        self.assertEqual(eng.real_chars(TRADING), 0)
        self.assertEqual(eng.real_chars("a\nb tradingref.com c\nd"), 3)
        self.assertEqual(health.real_text_len("a\nb TradingRef.com c\nd"), 3)

    def test_real_edition_needs_one_page_of_800_chars(self):
        self.assertTrue(eng.is_real_edition([None, "y" * 10, REAL]))
        self.assertFalse(eng.is_real_edition([None, "y" * 799]))
        self.assertTrue(eng.is_real_edition(["y" * 800]))
        self.assertFalse(eng.is_real_edition([TRADING, TRADING + "z" * 700]))
        self.assertFalse(eng.is_real_edition([]))


class HealthClassifyTest(unittest.TestCase):
    def test_old_rule_unchanged_pdflib_still_blocks(self):
        self.assertEqual(health.classify({"pdflib_signature": True}), "suspect")
        self.assertEqual(health.classify({"text_image_signature": True}), "warn")
        self.assertEqual(health.classify({}), "ok")

    def test_ocr_aware_never_blocks_and_pdflib_is_information_only(self):
        self.assertEqual(health.classify_ocr_aware({"pdflib_signature": True, "real_text": False}), "needs_ocr")
        self.assertEqual(health.classify_ocr_aware({"text_image_signature": True, "real_text": False}), "needs_ocr")
        self.assertEqual(health.classify_ocr_aware({"pdflib_signature": True, "real_text": True}), "ok")
        self.assertEqual(health.classify_ocr_aware({"real_text": False}), "ok")
        self.assertNotEqual(health.classify_ocr_aware({"pdflib_signature": True}), "suspect")

    def test_check_pdf_reads_sample_pages_in_ocr_aware_mode(self):
        class Page:
            images = [1]
            def __init__(self, text): self.t = text
            def extract_text(self): return self.t
        class Pdf:
            metadata = {"Producer": "pdf-lib (https://github.com/Hopding/pdf-lib)"}
            def __init__(self, pages): self.pages = pages
            def __enter__(self): return self
            def __exit__(self, *a): return False
        for pages, expect_verdict, expect_real in (
            ([Page("")] * 9, "needs_ocr", False),
            ([Page("")] * 4 + [Page(REAL)] + [Page("")] * 4, "ok", True),
            ([Page(TRADING)] * 9, "needs_ocr", False),
        ):
            with mock.patch.object(health.pdfplumber, "open", return_value=Pdf(pages)), mock.patch.object(Path, "exists", return_value=True):
                r = health.check_pdf(Path("x.pdf"), ocr_aware=True)
            self.assertEqual((r["verdict"], r["real_text"]), (expect_verdict, expect_real))
            self.assertFalse(r["suspect"])
        with mock.patch.object(health.pdfplumber, "open", return_value=Pdf([Page("")] * 9)), mock.patch.object(Path, "exists", return_value=True):
            self.assertTrue(health.check_pdf(Path("x.pdf"))["suspect"])      # default mode: pdf-lib blocks, as before


class HelperHandOffTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for name, value in (("JOBS_DIR", Path(self.tmp.name) / "jobs"), ("POINTER_FILE", Path(self.tmp.name) / "ptr" / "ocr_current.txt")):
            p = mock.patch.object(eng, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.png = Path(self.tmp.name) / "a.png"
        self.png.write_bytes(b"png")

    def fake_helper(self, texts=None, fatal=None, never_start=False, never_done=False):
        def starter(job, mode):
            if never_start:
                return
            def work():
                (job / "STARTED").write_text("s")
                for name, t in (texts or {}).items():
                    (job / "out").mkdir(exist_ok=True)
                    (job / "out" / f"{name}.txt").write_text(t, encoding="utf-8")
                if fatal:
                    (job / "FATAL").write_text(fatal)
                if not never_done:
                    (job / "DONE").write_text("d")
            threading.Thread(target=work).start()
        return starter

    def test_texts_come_back_by_key(self):
        out = eng.ocr_pngs({"k1": self.png, "k2": self.png}, 10, job_name="t", poll=0.01,
                           starter=self.fake_helper({"00000": "first", "00001": "second"}))
        self.assertEqual(out, {"k1": "first", "k2": "second"})

    def test_a_page_without_output_is_missing(self):
        out = eng.ocr_pngs({"k1": self.png, "k2": self.png}, 10, job_name="t", poll=0.01, starter=self.fake_helper({"00001": "only"}))
        self.assertEqual(out, {"k2": "only"})

    def test_helper_that_never_starts_is_unavailable(self):
        with self.assertRaises(eng.OcrUnavailable):
            eng.ocr_pngs({"k": self.png}, 10, job_name="t", poll=0.01, start_wait=0.1, starter=self.fake_helper(never_start=True))

    def test_a_dropped_first_start_is_retried_once(self):
        calls = []
        inner = self.fake_helper({"00000": "ok"})
        def starter(job, mode):
            calls.append(1)
            if len(calls) == 2:
                inner(job, mode)
        out = eng.ocr_pngs({"k": self.png}, 10, job_name="t", poll=0.01, start_wait=0.1, starter=starter)
        self.assertEqual((out, len(calls)), ({"k": "ok"}, 2))

    def test_gives_up_after_the_second_attempt(self):
        calls = []
        with self.assertRaises(eng.OcrUnavailable):
            eng.ocr_pngs({"k": self.png}, 10, job_name="t", poll=0.01, start_wait=0.1, starter=lambda j, m: calls.append(1))
        self.assertEqual(len(calls), 2)

    def test_fatal_marker_is_unavailable(self):
        with self.assertRaises(eng.OcrUnavailable) as cm:
            eng.ocr_pngs({"k": self.png}, 10, job_name="t", poll=0.01, starter=self.fake_helper(fatal="no engine"))
        self.assertIn("no engine", str(cm.exception))

    def test_timeout_returns_what_was_finished(self):
        with self.assertRaises(TimeoutError) as cm:
            eng.ocr_pngs({"k1": self.png, "k2": self.png}, 0.3, job_name="t", poll=0.01,
                         starter=self.fake_helper({"00000": "done one"}, never_done=True), ender=lambda mode: None)
        self.assertEqual(cm.exception.partial, {"k1": "done one"})

    def test_a_timeout_ends_the_helper_before_the_partial_pages_are_collected(self):
        events = []
        def ender(mode):
            events.append(("end", mode))
        with self.assertRaises(TimeoutError):
            eng.ocr_pngs({"k": self.png}, 0.2, job_name="t", poll=0.01, mode="task",
                         starter=self.fake_helper({}, never_done=True), ender=ender)
        self.assertEqual(events, [("end", "task")])

    def test_a_job_that_finishes_never_ends_the_helper(self):
        events = []
        eng.ocr_pngs({"k": self.png}, 10, job_name="t", poll=0.01, starter=self.fake_helper({"00000": "x"}), ender=lambda m: events.append(m))
        self.assertEqual(events, [])

    def test_end_helper_runs_schtasks_end_then_waits_for_idle(self):
        calls = []
        def fake_run(cmd, **kw):
            calls.append(cmd)
            return mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(eng.subprocess, "run", side_effect=fake_run), mock.patch.object(eng, "_wait_task_idle") as idle:
            eng._end_helper("task")
        self.assertEqual(calls, [["schtasks", "/End", "/TN", "GeoOcrHelper"]])
        idle.assert_called_once()

    def test_end_helper_does_nothing_in_direct_mode_and_never_raises(self):
        with mock.patch.object(eng.subprocess, "run", side_effect=AssertionError("must not run")):
            eng._end_helper("direct")
        with mock.patch.object(eng.subprocess, "run", side_effect=OSError("no schtasks")):
            eng._end_helper("task")

    def test_starter_failure_propagates_as_unavailable(self):
        def starter(job, mode):
            raise eng.OcrUnavailable("schtasks failed")
        with self.assertRaises(eng.OcrUnavailable):
            eng.ocr_pngs({"k": self.png}, 10, job_name="t", starter=starter)


class StageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.conn = db.get_connection(self.dir / "t.db")
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.next_msg = 1
        p = mock.patch.object(ocr.eng, "render_pages", side_effect=self.fake_render)
        p.start()
        self.addCleanup(p.stop)

    def fake_render(self, pdf_path, idx, out_dir, prefix, width=2000):
        out_dir.mkdir(parents=True, exist_ok=True)
        res = {}
        for i in idx:
            f = out_dir / f"{prefix}_p{i + 1:03d}.png"
            f.write_bytes(b"x")
            res[i] = f
        return res

    def add_file(self, newspaper, pages, text="", content=None, report_date="2026-12-02"):
        path = self.dir / f"{self.next_msg}.pdf"
        path.write_bytes(content if content is not None else f"pdf{self.next_msg}".encode())
        db.mark_downloaded(self.conn, "c", self.next_msg, f"{newspaper} {self.next_msg}.pdf", newspaper, "2026-12-02T05:00:00+00:00",
                           "2026-12-02T13:00:00+00:00", str(path))
        fid = self.conn.execute("SELECT id FROM downloaded_files WHERE message_id=?", (self.next_msg,)).fetchone()[0]
        self.conn.execute("UPDATE downloaded_files SET report_date=?, extraction_status='completed' WHERE id=?", (report_date, fid))
        for n in range(1, pages + 1):
            db.insert_extracted_page(self.conn, fid, n, text, "2026-12-02T13:00:00+00:00")
        self.conn.commit()
        self.next_msg += 1
        return fid

    def runner_returning(self, sample_text=REAL, page_text="ocr text"):
        calls = []
        def runner(pngs, timeout_seconds, mode, job_name):
            calls.append(job_name)
            return {k: (sample_text if job_name == "sample" else page_text) for k in pngs}
        runner.calls = calls
        return runner

    def run_stage(self, **kw):
        kw.setdefault("runner", self.runner_returning())
        kw.setdefault("work_dir", self.dir / "work")
        return ocr.run("2026-12-02", conn=self.conn, **kw)

    def texts(self, fid):
        return [r[0] for r in self.conn.execute("SELECT raw_text FROM extracted_pages WHERE file_id=? ORDER BY page_number", (fid,))]

    def sources(self, fid):
        return {r[0] for r in self.conn.execute("SELECT text_source FROM extracted_pages WHERE file_id=?", (fid,))}

    def hold(self, fid):
        return self.conn.execute("SELECT screening_hold_reason FROM downloaded_files WHERE id=?", (fid,)).fetchone()[0]

    def test_a_real_image_edition_gets_text_and_a_source_mark(self):
        fid = self.add_file("USA Today", 12)
        s = self.run_stage()
        self.assertEqual([r["id"] for r in s["recovered"]], [fid])
        self.assertEqual(self.texts(fid), ["ocr text"] * 12)
        self.assertEqual(self.sources(fid), {"ocr"})
        self.assertEqual(s["pages"], 12)
        self.assertIsNone(self.hold(fid))
        self.assertFalse(s["recovered"][0]["partial"])

    def test_text_files_are_not_candidates(self):
        fid = self.add_file("Guardian", 5, text="t" * 3000)
        s = self.run_stage()
        self.assertEqual((s["recovered"], s["failed"]), ([], []))
        self.assertEqual(self.sources(fid), {None})

    def test_a_file_not_a_real_edition_is_held_and_untouched(self):
        fid = self.add_file("Wall Street Journal", 10)
        s = self.run_stage(runner=self.runner_returning(sample_text=TRADING + "\n" + "z" * 700))
        self.assertEqual([r["id"] for r in s["failed"]], [fid])
        self.assertIn("not a real edition", self.hold(fid))
        self.assertEqual(self.texts(fid), [""] * 10)

    def test_german_papers_are_marked_unavailable_and_never_sent(self):
        fid = self.add_file("Süddeutsche Zeitung", 8)
        runner = self.runner_returning()
        s = self.run_stage(runner=runner)
        self.assertEqual([r["id"] for r in s["unavailable"]], [fid])
        self.assertIn("German", self.hold(fid))
        self.assertEqual(runner.calls, [])

    def test_helper_unavailable_changes_nothing_and_reports_every_file(self):
        a, b = self.add_file("USA Today", 4), self.add_file("Globe and Mail", 4)
        def runner(*a, **k):
            raise eng.OcrUnavailable("no interactive session")
        s = self.run_stage(runner=runner)
        self.assertEqual(sorted(r["id"] for r in s["failed"]), [a, b])
        self.assertIn("OCR unavailable", s["note"])
        self.assertEqual(self.texts(a), [""] * 4)

    def test_byte_identical_twin_with_text_is_skipped(self):
        first = self.add_file("Guardian", 6, text="t" * 3000, content=b"same bytes")
        twin = self.add_file("Guardian", 6, content=b"same bytes")
        s = self.run_stage(ids=[twin])
        self.assertEqual([r["id"] for r in s["skipped"]], [twin])
        self.assertEqual(self.texts(twin), [""] * 6)
        self.assertLess(first, twin)

    def test_byte_identical_twin_with_ocr_text_is_skipped(self):
        first = self.add_file("Guardian", 6, content=b"same bytes")
        self.conn.execute("UPDATE extracted_pages SET raw_text = ?, text_source = 'ocr' WHERE file_id = ?", ("o" * 50, first))
        self.conn.commit()
        twin = self.add_file("Guardian", 6, content=b"same bytes")
        s = self.run_stage(ids=[twin])
        self.assertEqual([r["id"] for r in s["skipped"]], [twin])

    def test_byte_identical_twin_without_text_does_not_excuse_the_file(self):
        first = self.add_file("Guardian", 6, content=b"same bytes")          # image-only, never OCR'd
        twin = self.add_file("Guardian", 6, content=b"same bytes")
        s = self.run_stage(ids=[twin])
        self.assertEqual(s["skipped"], [])
        self.assertEqual([r["id"] for r in s["recovered"]], [twin])
        self.assertEqual(self.texts(twin), ["ocr text"] * 6)
        self.assertLess(first, twin)

    def test_page_images_of_a_file_are_deleted_once_its_text_is_stored(self):
        fid = self.add_file("USA Today", 4)
        s = self.run_stage()
        self.assertEqual([r["id"] for r in s["recovered"]], [fid])
        self.assertFalse((self.dir / "work" / f"file_{fid}").exists())
        self.assertTrue((self.dir / "work" / "sample").exists())               # the sample pages stay for a day

    def test_images_of_a_failed_file_are_kept_for_debugging(self):
        fid = self.add_file("USA Today", 4)
        def runner(pngs, timeout_seconds, mode, job_name):
            if job_name == "sample":
                return {k: REAL for k in pngs}
            return {}
        s = self.run_stage(runner=runner)
        self.assertEqual([r["id"] for r in s["failed"]], [fid])
        self.assertTrue((self.dir / "work" / f"file_{fid}").exists())

    def test_daily_page_cap(self):
        a, b = self.add_file("USA Today", 20), self.add_file("Globe and Mail", 20)
        s = self.run_stage(max_pages=30)
        self.assertEqual([r["id"] for r in s["recovered"]], [a])
        self.assertEqual([r["id"] for r in s["failed"]], [b])
        self.assertIn("daily page cap", s["failed"][0]["reason"])

    def test_stage_budget(self):
        a, b = self.add_file("USA Today", 4), self.add_file("Globe and Mail", 4)
        ticks = iter(range(0, 100000, 1000))
        s = self.run_stage(clock=lambda: next(ticks), stage_budget=2500)
        self.assertEqual([r["id"] for r in s["recovered"]], [a])
        self.assertIn("time budget", s["failed"][0]["reason"])

    def test_timeout_keeps_finished_pages_and_marks_partial(self):
        fid = self.add_file("USA Today", 6)
        def runner(pngs, timeout_seconds, mode, job_name):
            if job_name == "sample":
                return {k: REAL for k in pngs}
            err = TimeoutError("slow")
            err.partial = {"0": "p1", "1": "p2"}
            raise err
        s = self.run_stage(runner=runner)
        self.assertTrue(s["recovered"][0]["partial"])
        self.assertEqual(self.texts(fid)[:3], ["p1", "p2", ""])

    def test_a_file_over_its_15_minute_budget_keeps_its_pages_and_goes_to_screening_as_partial(self):
        # the largest file the 250-page cap now admits: the helper runs out of time after 100 pages
        fid = self.add_file("Daily Telegraph", 250)
        seen = {}

        def runner(pngs, timeout_seconds, mode, job_name):
            if job_name == "sample":
                return {k: REAL for k in pngs}
            seen["timeout"] = timeout_seconds
            err = TimeoutError("slow")
            err.partial = {str(i): f"page {i}" for i in range(100)}
            raise err

        s = self.run_stage(runner=runner)
        self.assertEqual(seen["timeout"], ocr.FILE_BUDGET_SECONDS)
        self.assertEqual(ocr.FILE_BUDGET_SECONDS, 15 * 60)
        self.assertEqual([(r["id"], r["partial"]) for r in s["recovered"]], [(fid, True)])
        self.assertEqual(s["failed"], [])
        texts = self.texts(fid)
        self.assertEqual(texts[:100], [f"page {i}" for i in range(100)])  # what was read is kept
        self.assertEqual(texts[100:], [""] * 150)
        needs = [{"id": fid, "file_name": f"Daily Telegraph {fid}.pdf"}]
        to_screen, excluded, holds = da.ocr_screening_plan([], [], needs, s)
        self.assertEqual([n["id"] for n in to_screen], [fid])  # screening reads the partial file
        self.assertEqual((excluded, holds), ([], []))

    def test_an_unexpected_error_never_escapes(self):
        a = self.add_file("USA Today", 4)
        with mock.patch.object(ocr.eng, "render_pages", side_effect=RuntimeError("boom")):
            s = self.run_stage()
        self.assertEqual([r["id"] for r in s["failed"]], [a])
        self.assertIn("boom", s["failed"][0]["reason"])

    def test_candidates_by_date_skip_files_with_ocr_and_other_dates(self):
        a = self.add_file("USA Today", 3)
        done = self.add_file("Globe and Mail", 3)
        self.conn.execute("UPDATE extracted_pages SET text_source='ocr' WHERE file_id=?", (done,))
        other = self.add_file("Guardian", 3, report_date="2026-12-01")
        self.conn.commit()
        ids = [c["id"] for c in ocr.find_candidates(self.conn, "2026-12-02")]
        self.assertEqual(ids, [a])
        self.assertNotIn(other, ids)

    def test_the_daily_page_cap_can_be_lowered_in_config_but_never_raised(self):
        self.assertEqual(ocr.resolve_max_pages({}), 600)
        self.assertEqual(ocr.resolve_max_pages({"ocr_max_pages": 300}), 300)
        self.assertEqual(ocr.resolve_max_pages({"ocr_max_pages": 9000}), 600)
        for bad in (0, -5, "300", None, True, 1.5):
            self.assertEqual(ocr.resolve_max_pages({"ocr_max_pages": bad}), 600, bad)

    def test_a_file_over_the_per_file_page_cap_is_held_with_a_reason_and_never_sent(self):
        big, small = self.add_file("USA Today", 251), self.add_file("Globe and Mail", 10)
        runner = self.runner_returning()
        s = self.run_stage(runner=runner)
        self.assertEqual([r["id"] for r in s["recovered"]], [small])
        self.assertEqual([r["id"] for r in s["failed"]], [big])
        self.assertEqual(s["over_file_cap"], [{"id": big, "file_name": f"USA Today {1}.pdf", "pages": 251, "cap": 250}])
        self.assertIn("מעל תקרת עמודים לקובץ, כנראה מהדורת סוף שבוע", self.hold(big))
        self.assertEqual(self.texts(big), [""] * 251)
        self.assertNotIn(f"file_{big}", runner.calls)

    def test_two_image_files_on_a_weekend_fit_the_daily_cap(self):
        big, other = self.add_file("Daily Telegraph", 198), self.add_file("Guardian", 250)
        s = self.run_stage()
        self.assertEqual(sorted(r["id"] for r in s["recovered"]), [big, other])
        self.assertEqual(s["failed"], [])

    def test_exactly_the_cap_is_allowed_and_the_cap_can_be_lowered(self):
        fid = self.add_file("USA Today", 250)
        self.assertEqual([r["id"] for r in self.run_stage()["recovered"]], [fid])
        other = self.add_file("Globe and Mail", 40)
        s = self.run_stage(max_file_pages=30)
        self.assertEqual([r["id"] for r in s["failed"]], [other])

    def test_the_per_file_cap_can_be_lowered_in_config_but_never_raised(self):
        self.assertEqual(ocr.resolve_max_file_pages({}), 250)
        self.assertEqual(ocr.resolve_max_file_pages({"ocr_max_file_pages": 60}), 60)
        self.assertEqual(ocr.resolve_max_file_pages({"ocr_max_file_pages": 500}), 250)
        for bad in (0, -5, "60", None, True, 1.5):
            self.assertEqual(ocr.resolve_max_file_pages({"ocr_max_file_pages": bad}), 250, bad)

    def test_the_caps_fit_the_time_budgets_at_the_measured_speed(self):
        # measured 2.4-2.5 s/page on 3.12 and 4.12 (168 pages in 426 s, 295 in 745 s); 3 s/page leaves headroom
        self.assertEqual((ocr.OCR_MAX_FILE_PAGES, ocr.MAX_PAGES_PER_DAY), (250, 600))
        self.assertLess(ocr.OCR_MAX_FILE_PAGES * 3, ocr.FILE_BUDGET_SECONDS)
        self.assertLess(ocr.MAX_PAGES_PER_DAY * 3, ocr.STAGE_BUDGET_SECONDS)

    def test_a_198_page_weekend_edition_is_now_read(self):
        tele = self.add_file("Daily Telegraph", 198)
        s = self.run_stage()
        self.assertEqual([r["id"] for r in s["recovered"]], [tele])
        self.assertEqual(s["over_file_cap"], [])

    def test_flag_default_is_off(self):
        self.assertFalse(ocr.ocr_enabled({}))
        self.assertFalse(ocr.ocr_enabled({"ocr_stage": False}))
        self.assertTrue(ocr.ocr_enabled({"ocr_stage": True}))

    def test_text_source_column_is_in_the_schema(self):
        cols = [r[1] for r in self.conn.execute("PRAGMA table_info(extracted_pages)")]
        self.assertIn("text_source", cols)


class WorkFolderTest(unittest.TestCase):
    def test_default_work_folder_is_outside_the_repository(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict("os.environ", {"LOCALAPPDATA": tmp}):
            d = eng.jobs_dir_from_config(Path(tmp) / "no_such_config.json")
            self.assertEqual(d, Path(tmp) / "geopolitics" / "ocr_jobs")
            self.assertNotIn(str(PROJECT_ROOT), str(d))
            self.assertNotIn("OneDrive", str(d))

    def test_work_folder_can_be_set_in_config_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            cfg.write_text(json.dumps({"ocr_jobs_dir": str(Path(tmp) / "elsewhere")}), encoding="utf-8")
            self.assertEqual(eng.jobs_dir_from_config(cfg), Path(tmp) / "elsewhere")

    def test_the_pointer_the_helper_reads_is_at_a_fixed_place_not_inside_the_job_folder(self):
        self.assertEqual(eng.POINTER_FILE.name, "ocr_current.txt")
        ps1 = (PROJECT_ROOT / "scripts" / "ocr_helper.ps1").read_text(encoding="utf-8")
        self.assertIn(r"geopolitics\ocr_current.txt", ps1)

    def test_ocr_work_folders_are_git_ignored_wherever_they_are(self):
        import subprocess
        for path in ("automation_state/ocr_jobs/job_1/png/00000.png", "ocr_jobs/job_1/png/a.png", "scripts/ocr_jobs/x/DONE", "some/dir/ocr_jobs/sample/p.png"):
            r = subprocess.run(["git", "check-ignore", "-q", path], cwd=str(PROJECT_ROOT), capture_output=True)
            self.assertEqual(r.returncode, 0, f"{path} is not ignored by .gitignore")
        text = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("ocr_jobs/", text)

    def test_pypdfium2_is_a_listed_dependency(self):
        self.assertIn("pypdfium2", (PROJECT_ROOT / "requirements.txt").read_text(encoding="utf-8").lower())


class WrapperPlanTest(unittest.TestCase):
    good = [{"id": 1, "file_name": "Welt.pdf"}]
    needs = [{"id": 2, "file_name": "USA.pdf"}, {"id": 3, "file_name": "Globe.pdf"}, {"id": 4, "file_name": "WSJ.pdf"}, {"id": 5, "file_name": "Lost.pdf"}]

    def test_summary_parse_takes_the_last_json_line_and_tolerates_garbage(self):
        out = 'noise\n{"recovered": [{"id": 2}], "failed": []}\nOCR stage done\n{"recovered": [{"id": 9}], "failed": [{"id": 3, "reason": "r"}]}\n'
        s = da.parse_ocr_summary(out)
        self.assertEqual([r["id"] for r in s["recovered"]], [9])
        self.assertEqual(da.parse_ocr_summary("")["recovered"], [])
        self.assertEqual(da.parse_ocr_summary("{not json")["failed"], [])

    def test_recovered_join_screening_everything_else_is_kept_out_with_a_hold(self):
        summary = {"recovered": [{"id": 2}], "failed": [{"id": 3, "reason": "helper down"}], "unavailable": [{"id": 4, "reason": "German"}], "skipped": []}
        to_screen, excluded, holds = da.ocr_screening_plan(self.good, [], self.needs, summary)
        self.assertEqual([f["id"] for f in to_screen], [1, 2])
        self.assertEqual(sorted(f["id"] for f in excluded), [3, 4, 5])           # 5 is missing from the summary altogether
        self.assertEqual(sorted(h["id"] for h in holds), [3, 4, 5])
        self.assertTrue(all(h["reason"].startswith("OCR stage: ") for h in holds))

    def test_real_suspects_stay_excluded(self):
        to_screen, excluded, holds = da.ocr_screening_plan(self.good, [{"id": 9, "file_name": "bad.pdf", "reason": "x"}], [], {"recovered": []})
        self.assertEqual([f["id"] for f in excluded], [9])
        self.assertEqual(holds, [])

    def test_ocr_step_has_a_timeout_and_the_flag_is_read_from_config(self):
        self.assertIn("ocr", da.TIMEOUTS)
        self.assertLessEqual(da.TIMEOUTS["ocr"], 60 * 60)


if __name__ == "__main__":
    unittest.main()
