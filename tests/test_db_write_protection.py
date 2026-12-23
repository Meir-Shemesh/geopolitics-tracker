"""DB write protection added 2026-11-23 after 'database is locked' failed the extract of The Daily Telegraph (21.11):
commit_with_retry in db.py, and the extract child (a 60 s busy timeout, a clean RESULT line when the DB stays locked, a file left
'pending' instead of 'failed', no partial rows).

No real PDFs and no tracker.db: temporary SQLite files, a fake clock (sleep is injected)."""
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from src.common import db
from src.extraction import extract


class FakeConn:
    def __init__(self, *errors):
        self.errors = list(errors)
        self.commits = 0

    def commit(self):
        self.commits += 1
        if self.errors:
            err = self.errors.pop(0)
            if err is not None:
                raise err


LOCKED = sqlite3.OperationalError("database is locked")


class CommitWithRetryTest(unittest.TestCase):
    def run_commit(self, conn):
        sleeps, logs = [], []
        db.commit_with_retry(conn, sleep=sleeps.append, log=logs.append)
        return sleeps, logs

    def test_a_free_database_commits_once_without_waiting(self):
        conn = FakeConn()
        self.assertEqual(self.run_commit(conn), ([], []))
        self.assertEqual(conn.commits, 1)

    def test_a_lock_that_clears_is_retried_after_each_wait(self):
        conn = FakeConn(LOCKED, LOCKED)
        sleeps, logs = self.run_commit(conn)
        self.assertEqual((conn.commits, sleeps), (3, [5, 15]))
        self.assertEqual(len(logs), 2)
        self.assertIn("database is locked", logs[0])

    def test_a_lock_that_stays_is_raised_after_the_last_wait(self):
        conn = FakeConn(LOCKED, LOCKED, LOCKED, LOCKED)
        sleeps = []
        with self.assertRaises(sqlite3.OperationalError):
            db.commit_with_retry(conn, sleep=sleeps.append, log=lambda m: None)
        self.assertEqual((conn.commits, sleeps), (4, [5, 15, 30]))

    def test_another_error_is_raised_at_once(self):
        conn = FakeConn(sqlite3.OperationalError("disk I/O error"))
        sleeps = []
        with self.assertRaises(sqlite3.OperationalError):
            db.commit_with_retry(conn, sleep=sleeps.append, log=lambda m: None)
        self.assertEqual((conn.commits, sleeps), (1, []))

    def test_is_lock_error(self):
        self.assertTrue(db.is_lock_error(sqlite3.OperationalError("database is locked")))
        self.assertTrue(db.is_lock_error(sqlite3.OperationalError("database table is locked")))
        self.assertTrue(db.is_lock_error(sqlite3.OperationalError("database is busy")))
        self.assertFalse(db.is_lock_error(sqlite3.OperationalError("no such table: x")))
        self.assertFalse(db.is_lock_error(ValueError("database is locked")))

    def test_a_real_reader_holding_the_database_is_waited_out(self):
        """Two real connections on a temp file: a reader with an open statement blocks the writer's commit (rollback journal);
        the retry succeeds once the reader lets go."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = Path(tmp) / "t.db"
            setup = sqlite3.connect(path)
            setup.execute("CREATE TABLE t (x INTEGER)")
            setup.executemany("INSERT INTO t VALUES (?)", [(1,), (2,), (3,)])
            setup.commit()
            setup.close()
            reader = sqlite3.connect(path)
            cur = reader.execute("SELECT x FROM t")
            cur.fetchone()                      # the statement stays active: the reader holds a SHARED lock
            writer = sqlite3.connect(path, timeout=0.05)
            writer.execute("INSERT INTO t VALUES (4)")
            waits = []

            def release_reader(seconds):
                waits.append(seconds)
                cur.close()

            db.commit_with_retry(writer, sleep=release_reader, log=lambda m: None)
            self.assertEqual(waits, [5])        # blocked once, then the reader was gone
            self.assertEqual(sqlite3.connect(path).execute("SELECT COUNT(*) FROM t").fetchone()[0], 4)
            reader.close()
            writer.close()


def _make_db(tmp: str) -> Path:
    path = Path(tmp) / "t.db"
    conn = db.get_connection(path)
    db.init_db(conn)
    conn.execute(
        "INSERT INTO downloaded_files (id, channel, file_name, local_path, newspaper, downloaded_at, report_date, "
        "extraction_status, message_id, published_at) VALUES (7, 'c', 'a.pdf', 'x/a.pdf', 'Guardian', "
        "'2026-11-21T13:00:00+00:00', '2026-11-21', 'pending', 7, '2026-11-21T10:00:00+00:00')")
    conn.commit()
    conn.close()
    return path


class ExtractChildTest(unittest.TestCase):
    def run_child(self, path, process_file):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(extract, "get_connection", lambda: db.get_connection(path)), \
                mock.patch.object(extract, "process_file", process_file), \
                redirect_stdout(out), redirect_stderr(err):
            extract.run_single_file(7)
        result = json.loads([l for l in out.getvalue().splitlines() if l.startswith(extract.RESULT_PREFIX)][-1][len(extract.RESULT_PREFIX):])
        return result, err.getvalue()

    def state(self, path):
        conn = sqlite3.connect(path)
        row = conn.execute("SELECT extraction_status, extraction_error FROM downloaded_files WHERE id=7").fetchone()
        pages = conn.execute("SELECT COUNT(*) FROM extracted_pages WHERE file_id=7").fetchone()[0]
        conn.close()
        return row, pages

    def test_the_child_waits_up_to_60_seconds_for_the_database(self):
        seen = []

        def process(conn, row):
            seen.append(conn.execute("PRAGMA busy_timeout").fetchone()[0])
            return 3, 0

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            result, _ = self.run_child(_make_db(tmp), process)
        self.assertEqual(seen, [60000])
        self.assertEqual(extract.EXTRACT_DB_BUSY_TIMEOUT_SECONDS, 60)
        self.assertEqual(result["status"], "completed")

    def test_a_database_that_stays_locked_leaves_the_file_pending_with_no_partial_rows(self):
        def process(conn, row):
            db.insert_extracted_page(conn, 7, 1, "text", "2026-11-21T15:00:00+00:00", commit=False)   # inserted, not committed
            raise sqlite3.OperationalError("database is locked")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = _make_db(tmp)
            result, _ = self.run_child(path, process)
            (status, error), pages = self.state(path)
        self.assertEqual(result["status"], "failed")
        self.assertIn("left pending", result["error"])
        self.assertEqual((status, error, pages), ("pending", None, 0))

    def test_a_real_file_error_is_still_recorded_as_failed_without_partial_rows(self):
        def process(conn, row):
            db.insert_extracted_page(conn, 7, 1, "text", "2026-11-21T15:00:00+00:00", commit=False)
            raise RuntimeError("corrupt PDF")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = _make_db(tmp)
            result, _ = self.run_child(path, process)
            (status, error), pages = self.state(path)
        self.assertEqual(result, {"status": "failed", "error": "corrupt PDF"})
        self.assertEqual((status, error, pages), ("failed", "corrupt PDF", 0))

    def test_the_pages_of_a_file_are_committed_together_with_its_status(self):
        pages = [("one", False), ("two", False), ("three", False)]
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = _make_db(tmp)
            row = {"id": 7, "file_name": "a.pdf", "local_path": "x/a.pdf"}
            conn = db.get_connection(path)
            with mock.patch.object(extract, "extract_pdf_pages", return_value=pages), \
                    mock.patch.object(extract, "write_text_copy"):
                # the status commit fails: nothing of the file may stay in the DB
                with mock.patch.object(extract, "set_extraction_result", side_effect=sqlite3.OperationalError("database is locked")):
                    with self.assertRaises(sqlite3.OperationalError):
                        extract.process_file(conn, row)
                conn.rollback()
                self.assertEqual(self.state(path)[1], 0)
                # and when it works: all three pages and the status together
                self.assertEqual(extract.process_file(conn, row), (3, 0))
            conn.close()
            self.assertEqual(self.state(path), (("completed", None), 3))

    def test_a_page_insert_commits_by_default_for_every_other_caller(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = _make_db(tmp)
            conn = db.get_connection(path)
            db.insert_extracted_page(conn, 7, 1, "text", "2026-11-21T15:00:00+00:00")
            conn.close()
            self.assertEqual(self.state(path)[1], 1)

    def test_when_even_the_failure_cannot_be_recorded_the_parent_still_gets_a_result_line(self):
        def process(conn, row):
            raise RuntimeError("corrupt PDF")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = _make_db(tmp)
            with mock.patch.object(extract, "set_extraction_result", side_effect=sqlite3.OperationalError("database is locked")):
                result, err = self.run_child(path, process)
            (status, _), _pages = self.state(path)
        self.assertEqual(result, {"status": "failed", "error": "corrupt PDF"})
        self.assertIn("could not record the failure", err)
        self.assertEqual(status, "pending")


if __name__ == "__main__":
    unittest.main()
